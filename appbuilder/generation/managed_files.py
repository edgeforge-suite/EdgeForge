"""CRUD platform-file preflight, writes, and last-successful provenance."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from appbuilder.metadata.models import MetadataProject
from appbuilder.target_profiles.catalog import TargetProfile

from .audit import safe_source_manifest_label
from .audit_emitter import _render_audit_config, audit_config_path
from .build_emitter import CRUD_POM, crud_build_renderers
from .durable_json import _unique_object
from .framework_provenance import (
    PROVENANCE_PATH,
    has_framework_markers,
    require_compatible_package,
)
from .package_fs import package_fs
from .utils import base_package

RECORD_PATH = ".edgeforge/managed-files-v1.json"
RECORD_VERSION = 1
SHA256 = re.compile(r"[0-9a-f]{64}")
AUDIT_PATH = re.compile(
    r"src/main/java/(?:[a-zA-Z_$][a-zA-Z0-9_$]*/)+config/AuditConfig\.java"
)

MISSING_POM = (
    "Engine stopped before writing anything: pom.xml is missing from this managed "
    "package, and Engine does not recreate it. If only pom.xml was lost, restore "
    "this package's own copy from version control or a trusted backup, then make "
    "a fresh plan. If the package was wiped, restore the whole package from a "
    "backup, or generate into a separate empty directory. Leave this folder as it is."
)


@dataclass(frozen=True)
class FileState:
    content: bytes
    mode: int


@dataclass(frozen=True)
class FileImpact:
    path: str
    action: str
    state: str
    requires_acknowledgement: bool
    recorded_sha256: str | None
    current_sha256: str | None
    proposed_sha256: str


@dataclass
class ManagedFiles:
    package: Path
    observed: dict[str, FileState | None]
    record: FileState | None
    recorded: dict[str, str]
    recognized: bool
    impacts: list[FileImpact] = field(default_factory=list)
    installed: dict[str, FileState] = field(default_factory=dict)

    @property
    def required(self) -> set[tuple[str, str]]:
        return {
            (impact.path, impact.action)
            for impact in self.impacts
            if impact.requires_acknowledgement
        }

    @property
    def warnings(self) -> list[str]:
        messages = {
            "missing": "Engine would recreate missing file",
            "collision": "Engine would replace content at an occupied destination",
            "unverified": "Engine could not verify previous output and would replace",
            "differs": "Engine would replace content that differs",
        }
        return [
            f"{messages[impact.state]}: {impact.path}."
            for impact in self.impacts
            if impact.requires_acknowledgement
        ]

    def check_acknowledgements(
        self, acknowledgements: Sequence[tuple[str, str]]
    ) -> None:
        provided = set(acknowledgements)
        required = self.required
        if provided == required and len(provided) == len(acknowledgements):
            return
        details = []
        for label, pairs in (("missing", required - provided), ("unexpected", provided - required)):
            if pairs:
                details.append(f"{label}: " + ", ".join(
                    f"{action} {path}" for path, action in sorted(pairs)
                ))
        if len(provided) != len(acknowledgements):
            details.append("duplicate acknowledgements")
        raise ValueError(
            "File acknowledgements must match the approved plan exactly. "
            + "; ".join(details)
        )

    def refuse_direct_replacement(self) -> None:
        if self.required:
            raise ValueError(
                "Generation stopped during preflight before writing anything. "
                + " ".join(self.warnings)
                + " Keep the current output. To generate a separate copy in Studio, "
                "save the project, open it in a fresh isolated workspace, and export "
                "and generate there. Save Project preserves authoring decisions. "
                "Preserve the generated source and edits separately. Ask the operator "
                "to review a copy through Engine plan/apply or provide a separate workspace."
            )

    def record_identity(self) -> dict[str, Any]:
        return {
            "present": self.record is not None,
            "version": RECORD_VERSION if self.record else None,
            "sha256": _sha256(self.record.content) if self.record else None,
        }

    def raw_file_digests(self) -> dict[str, str | None]:
        # Include unmarked and missing covered paths in the approved plan hash.
        return {
            path: _sha256(observed.content) if observed else None
            for path, observed in self.observed.items()
        }

    def _check_observed(self, relative: str, expected: FileState | None) -> None:
        diagnostic = (
            f"Covered path changed during generation: {relative}. "
            "Stop concurrent writers and review the package before retrying. "
            "Earlier output may be partial."
        )
        try:
            current = _read_file(self.package, relative)
        except ValueError as exc:
            raise ValueError(diagnostic) from exc
        if current != expected:
            raise ValueError(diagnostic)

    def write(self, path: Path, content: str) -> None:
        if package_fs(path, root=self.package).preflight:
            # inspect_managed_files already validated all covered destinations.
            return
        relative = path.relative_to(self.package).as_posix()
        previous = self.observed[relative]
        data = content.encode("utf-8")
        self._check_observed(relative, previous)
        # Concurrent writers are unsupported. This last check narrows the interval
        # between observing a path and replacing it, without locking the package.
        self.installed[relative] = _atomic_write(
            path, data, previous.mode if previous else None,
            lambda: self._check_observed(relative, previous),
        )

    def rollback(self) -> list[str]:
        unresolved = []
        for relative, previous in self.observed.items():
            written = self.installed.get(relative)
            path = self.package / relative
            try:
                current = _read_file(self.package, relative)
                if current == previous:
                    continue
                if written is None or current != written:
                    unresolved.append(relative)
                    continue
                if previous is None:
                    path.unlink()
                else:
                    _atomic_write(
                        path, previous.content, previous.mode,
                        lambda relative=relative, written=written: self._check_observed(relative, written),
                    )
            except (OSError, ValueError):
                unresolved.append(relative)
        return sorted(unresolved)

    def commit(self) -> Path:
        def verify() -> None:
            for relative in self.observed:
                self._check_observed(relative, self.installed[relative])
            self._check_observed(RECORD_PATH, self.record)

        verify()
        contents = {
            "version": RECORD_VERSION,
            "files": [
                {"path": relative, "sha256": _sha256(_normalize(state.content))}
                for relative, state in sorted(self.installed.items())
            ],
        }
        path = self.package / RECORD_PATH
        path.parent.mkdir(exist_ok=True)
        _atomic_write(
            path, (json.dumps(contents, indent=2) + "\n").encode("utf-8"),
            self.record.mode if self.record else None, verify,
        )
        return path


_apply_managed_files: ContextVar[ManagedFiles | None] = ContextVar(
    "_apply_managed_files", default=None
)


@contextmanager
def _approved_apply_context(managed_files: ManagedFiles | None) -> Iterator[None]:
    token = _apply_managed_files.set(managed_files)
    try:
        yield
    finally:
        _apply_managed_files.reset(token)


def inspect_managed_files(
    metadata: MetadataProject, profile: TargetProfile, package: Path
) -> ManagedFiles:
    """Read and validate the record, POM, framework, and covered destinations."""

    # The caller selects the package root. Retain its target for this operation
    # and keep checking every segment underneath it without following links.
    if package.is_symlink():
        package = package.resolve(strict=True)
    build_renderers = crud_build_renderers()
    record = _read_file(package, RECORD_PATH)
    recorded = _parse_record(record, build_renderers.keys()) if record else {}
    pom_mode = _file_mode(package, CRUD_POM)
    recognized = record is not None or has_framework_markers(package)
    if pom_mode is None and recognized:
        raise ValueError(MISSING_POM)

    require_compatible_package(package, profile)
    paths = set(build_renderers)
    if profile.emit_audit:
        paths.add(audit_config_path(base_package(metadata)).as_posix())
    removed = sorted(recorded.keys() - paths)
    if removed:
        raise ValueError(
            "Unsupported managed-file move or removal: " + ", ".join(removed)
            + ". Keep this package and use a separate output directory."
        )
    observed = {
        relative: _read_file(package, relative)
        for relative in sorted(paths)
    }
    if recognized and observed[CRUD_POM] is None:
        raise ValueError(MISSING_POM)
    return ManagedFiles(package, observed, record, recorded, recognized)


def classify_managed_files(
    managed: ManagedFiles,
    metadata: MetadataProject,
    profile: TargetProfile,
    baseline: dict[str, Any] | None,
) -> None:
    """Compare observed destinations with retained digests or the real render."""

    renderers = crud_build_renderers()
    expected = set(managed.recorded)
    if managed.record is None and (managed.package / PROVENANCE_PATH).is_file():
        expected.update(renderers)
        if baseline and baseline.get("emit_audit"):
            expected.update(_baseline_audit_paths(baseline, metadata))
        removed = expected - managed.observed.keys()
        if removed:
            raise ValueError(
                "Unsupported managed-file move or removal: " + ", ".join(sorted(removed))
                + ". Keep this package and use a separate output directory."
            )

    for relative, observed in managed.observed.items():
        previous = managed.recorded.get(relative)
        live = _sha256(_normalize(observed.content)) if observed else None
        render_args = {
            "target_profile": profile,
            "source_manifest": "metadata-project",
            "generation_run_id": "plan",
        }
        render = (
            renderers[relative](metadata=metadata, **render_args)
            if relative in renderers
            else _render_audit_config(root_package=base_package(metadata), **render_args)
        ).encode("utf-8")
        required = False
        if observed is None:
            action, state = "create", "new"
            if relative in expected:
                action, state, required = "recreate", "missing", True
        else:
            action = "replace"
            if previous == live:
                state = "recorded_match"
            elif managed.recognized and _matches_render(relative, observed.content, render):
                state = "matches_proposed_output"
            else:
                state = (
                    "differs" if previous else
                    "unverified" if relative in expected else "collision"
                )
                required = True
        managed.impacts.append(FileImpact(
            relative, action, state, required, previous, live,
            _sha256(_normalize(render)),
        ))


def _baseline_audit_paths(
    baseline: dict[str, Any], metadata: MetadataProject
) -> set[str]:
    paths = set()
    for entity in baseline.get("entities", []):
        for relative in entity.get("generated_source_files", []):
            if not isinstance(relative, str):
                continue
            root, match, _ = relative.rpartition("/domain/")
            candidate = root + "/config/AuditConfig.java"
            if match and AUDIT_PATH.fullmatch(candidate):
                paths.add(candidate)
    return paths or {audit_config_path(base_package(metadata)).as_posix()}


def _parse_record(record: FileState, build_paths: Collection[str]) -> dict[str, str]:
    invalid = "Invalid managed-file record at " + RECORD_PATH
    recovery = ". Restore a known-good record or inspect a separate copy."
    try:
        value = json.loads(record.content.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"{invalid}: malformed JSON or duplicate key{recovery}") from exc
    if (
        not isinstance(value, dict) or set(value) != {"version", "files"}
        or type(value["version"]) is not int or value["version"] != RECORD_VERSION
        or not isinstance(value["files"], list)
    ):
        raise ValueError(f"{invalid}: unsupported format or version{recovery}")
    files = {}
    for item in value["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise ValueError(f"{invalid}: invalid entry{recovery}")
        path, digest = item["path"], item["sha256"]
        if not isinstance(path, str) or (
            path not in build_paths and not AUDIT_PATH.fullmatch(path)
        ):
            raise ValueError(f"{invalid}: unsafe or unsupported relative path{recovery}")
        if path in files:
            raise ValueError(f"{invalid}: duplicate path{recovery}")
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            raise ValueError(f"{invalid}: invalid SHA-256 digest{recovery}")
        files[path] = digest
    if not set(build_paths) <= files.keys() or len(files) > len(build_paths) + 1:
        raise ValueError(f"{invalid}: incomplete or unsupported file inventory{recovery}")
    return files


def _file_mode(package: Path, relative: str) -> int | None:
    parts = Path(relative).parts
    location = package
    diagnostic = (
        f"Unsafe managed-file path: {relative}. Expected regular files and "
        "directories inside the package. Restore a trusted copy or inspect a separate folder."
    )
    try:
        if not stat.S_ISDIR(location.lstat().st_mode):
            raise ValueError(diagnostic)
        for segment in parts[:-1]:
            location /= segment
            if not stat.S_ISDIR(location.lstat().st_mode):
                raise ValueError(diagnostic)
        path = location / parts[-1]
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(diagnostic)
        return stat.S_IMODE(mode)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(diagnostic) from exc


def _read_file(package: Path, relative: str) -> FileState | None:
    mode = _file_mode(package, relative)
    if mode is None:
        return None
    try:
        return FileState((package / relative).read_bytes(), mode)
    except OSError as exc:
        raise ValueError(f"Cannot read managed-file path: {relative}.") from exc


def _normalize(content: bytes) -> bytes:
    return content.replace(b"\r\n", b"\n")


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _matches_render(relative: str, current: bytes, proposed: bytes) -> bool:
    try:
        actual = _normalize(current).decode("utf-8").split("\n")
    except UnicodeError:
        return False
    expected = _normalize(proposed).decode("utf-8").split("\n")
    start = 1 if expected[0].startswith("<?xml ") else 0
    manifest_index = start + 2
    run_index = start + 5
    if len(actual) != len(expected) or (
        actual[:manifest_index] != expected[:manifest_index]
        or actual[manifest_index + 1:run_index] != expected[manifest_index + 1:run_index]
        or actual[run_index + 1:] != expected[run_index + 1:]
    ):
        return False

    style = ("<!-- ", " -->") if relative == CRUD_POM else (
        ("// ", "") if relative.endswith(".java") else ("# ", "")
    )
    source = _header_value(actual[manifest_index], *style, "Source manifest")
    run = _header_value(actual[run_index], *style, "Generation run")
    return (
        source is not None and run is not None
        and safe_source_manifest_label("/" + source) == source
    )


def _header_value(line: str, prefix: str, suffix: str, label: str) -> str | None:
    start = prefix + label + ": "
    if not line.startswith(start) or not line.endswith(suffix):
        return None
    value = line[len(start):-len(suffix)] if suffix else line[len(start):]
    if not value or not value.isprintable() or (suffix and ("--" in value or value.endswith("-"))):
        return None
    return value


def _atomic_write(
    path: Path, data: bytes, mode: int | None, verify: Callable[[], None]
) -> FileState:
    staging = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            actual_mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
        verify()
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)
    return FileState(data, actual_mode)
