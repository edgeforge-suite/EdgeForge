"""Plan-hash-gated additive regeneration apply support."""

from __future__ import annotations

import os
import stat
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from appbuilder.core import AppArchetype
from appbuilder.metadata.models import CanonicalEntity, MetadataProject
from appbuilder.target_profiles.catalog import TARGET_PROFILES

from . import schema_baseline
from .audit import render_generated_file_header
from .batch_metadata import (
    BATCH_METADATA_SCHEMA_ID,
    batch_metadata_internal_schema,
    batch_metadata_schema_sql,
)
from .change_plan import _build_change_plan, _require_crud_managed_regeneration
from .engine import (
    GenerationReport,
    _generate_application,
    generate_application,
    require_supported_preview_input,
)
from .file_writer import write_generated_file
from .java_emitter import _validate_computed_read_runtime_support
from .managed_files import _approved_apply_context
from .package_fs import PackageFS, package_fs, package_scope
from .schema_baseline import (
    build_schema_baseline,
    emit_schema_baseline,
    flyway_high_water_mark_from_paths,
    load_schema_baseline,
)
from .sql_emitter import (
    _ordered_entities,
    _relationships_for_entity,
    _render_migration,
)
from .staging_idempotency import staging_unique_constraint_sql
from .utils import to_snake_case


@dataclass
class ApplyReport:
    """Summary of one approved additive apply run."""

    package_dir: Path
    plan_hash: str
    migrations_created: list[Path]
    baseline_path: Path
    generation_report: GenerationReport
    plan: dict[str, Any]


def apply_change_plan(
    *,
    metadata: MetadataProject,
    package_dir: str | Path,
    approved_plan_hash: str,
    source_manifest: str = "metadata-project",
    generation_run_id: str = "apply",
    file_acknowledgements: Sequence[tuple[str, str]] = (),
) -> ApplyReport:
    """Apply an approved additive Change Plan to an existing generated CRUD package.

    The method intentionally recomputes the Change Plan from the current manifest,
    committed baseline, and package state before touching files. Any hash drift,
    destructive delta, or unsafe delta fails closed. Non-CRUD archetypes are
    rejected before that plan is built or its hash is compared.
    """

    _require_crud_managed_regeneration(metadata, command="apply")
    require_supported_preview_input(metadata)
    if metadata.app_archetype == AppArchetype.CRUD:
        _validate_computed_read_runtime_support(metadata)
    package_path = Path(package_dir)
    plan, managed_files = _build_change_plan(metadata=metadata, package_dir=package_path)
    if plan["plan_hash"] != approved_plan_hash:
        raise ValueError(
            "Approved Change Plan hash does not match the current package state. "
            f"approved={approved_plan_hash} current={plan['plan_hash']}. "
            "Re-run appbuilder plan and approve the refreshed plan before applying."
        )
    if plan.get("mode") != "regenerate":
        raise ValueError(
            "appbuilder apply requires an existing generated package with a committed "
            "db/schema-baseline.json baseline."
        )

    blocking = [
        delta
        for delta in plan.get("deltas", [])
        if delta.get("classification") in {"unsafe", "destructive"}
    ]
    if blocking:
        summary = "; ".join(
            f"{delta.get('classification')} {delta.get('kind')} "
            f"{delta.get('entity') or ''}.{delta.get('field') or ''}: {delta.get('message')}"
            for delta in blocking[:5]
        )
        raise ValueError(
            "appbuilder apply supports additive-only Change Plans. "
            f"Unsafe/destructive changes must be handled manually: {summary}"
        )

    target_profile = TARGET_PROFILES[metadata.target_profile]
    if plan.get("db_migration_deltas") and not target_profile.emit_flyway:
        raise ValueError(
            "appbuilder apply requires Flyway-enabled target profiles for DB migration deltas."
        )
    if managed_files is not None:
        managed_files.check_acknowledgements(file_acknowledgements)
    elif file_acknowledgements:
        raise ValueError("File acknowledgements must match the approved plan exactly.")

    covered = managed_files.observed.keys() if managed_files is not None else ()
    new_baseline = build_schema_baseline(
        metadata=metadata,
        target_profile=target_profile,
        previous_baseline=load_schema_baseline(package_path),
    )
    migration_dir = package_path / "src/main/resources/db/migration"

    def apply_files(
        current_metadata: MetadataProject, filesystem: PackageFS,
    ) -> tuple[list[Path], GenerationReport, Path]:
        migrations_created = _emit_additive_migrations(
            metadata=current_metadata,
            target_profile_name=target_profile.name,
            package_dir=package_path,
            plan=plan,
            new_baseline=new_baseline,
            source_manifest=source_manifest,
            generation_run_id=generation_run_id,
        )

        # The projection runs the emitters directly. The real pass still calls
        # the entry points where runtime failures exercise rollback.
        emit_baseline = schema_baseline.emit_schema_baseline if filesystem.preflight else emit_schema_baseline
        generate = _generate_application if filesystem.preflight else generate_application
        # Commit the approved schema projection inside the rollback boundary so
        # regeneration cannot get ahead of its uniqueness migration.
        emit_baseline(
            metadata=current_metadata,
            target_profile=target_profile,
            output_dir=package_path,
            flyway_high_water_mark=flyway_high_water_mark_from_paths(
                filesystem.glob(migration_dir, "V*.sql")
            ),
            previous_baseline=load_schema_baseline(package_path),
        )

        with _approved_apply_context(managed_files):
            generation_report = generate(
                current_metadata,
                managed_files.package if managed_files is not None else package_path,
                source_manifest=source_manifest,
                generation_run_id=generation_run_id,
            )
        if (
            generation_report.harness_report is not None
            and not generation_report.harness_report.passed
        ):
            errors = "; ".join(
                f"{check.name}: {check.message}"
                for check in generation_report.harness_report.errors[:5]
            )
            raise ValueError(
                "Generated package failed compatibility harness after additive apply"
                + (f": {errors}" if errors else ".")
            )
        high_water_mark = flyway_high_water_mark_from_paths(
            filesystem.glob(migration_dir, "V*.sql")
        )
        baseline_path = emit_baseline(
            metadata=current_metadata,
            target_profile=target_profile,
            output_dir=package_path,
            flyway_high_water_mark=high_water_mark,
            previous_baseline=load_schema_baseline(package_path),
        )
        if managed_files is not None and not filesystem.preflight:
            generation_report.managed_file_record = managed_files.commit()
        return migrations_created, generation_report, baseline_path

    with package_scope(package_path) as filesystem:
        # Discover paths using the same emitters and migration allocation.
        # The projected baseline and SQL stay in memory.
        with filesystem.project_changes():
            apply_files(metadata.model_copy(deep=True), filesystem)

        rollback_snapshot = _capture_package_snapshot(package_path, excluded=covered)
        try:
            migrations_created, generation_report, baseline_path = apply_files(metadata, filesystem)
        except Exception as exc:
            unresolved = managed_files.rollback() if managed_files is not None else []
            _restore_package_snapshot(package_path, rollback_snapshot, excluded=covered)
            if unresolved:
                raise ValueError(
                    f"{exc} Covered paths preserved for manual reconciliation: "
                    + ", ".join(unresolved)
                ) from exc
            raise

    return ApplyReport(
        package_dir=package_path,
        plan_hash=plan["plan_hash"],
        migrations_created=migrations_created,
        baseline_path=baseline_path,
        generation_report=generation_report,
        plan=plan,
    )


def _emit_additive_migrations(
    *,
    metadata: MetadataProject,
    target_profile_name: str,
    package_dir: Path,
    plan: dict[str, Any],
    new_baseline: dict[str, Any],
    source_manifest: str,
    generation_run_id: str,
) -> list[Path]:
    deltas = [
        delta
        for delta in plan.get("db_migration_deltas", [])
        if delta.get("classification") == "additive"
    ]
    if not deltas:
        return []

    migration_dir = package_dir / "src" / "main" / "resources" / "db" / "migration"
    filesystem = package_fs(migration_dir, root=package_dir)
    filesystem.mkdir(migration_dir)
    next_version = flyway_high_water_mark_from_paths(filesystem.glob(migration_dir, "V*.sql")) + 1
    created: list[Path] = []
    for delta in sorted(deltas, key=_delta_sort_key):
        migration_path, content = _render_additive_migration(
            metadata=metadata,
            target_profile_name=target_profile_name,
            migration_dir=migration_dir,
            version=next_version,
            delta=delta,
            new_baseline=new_baseline,
            source_manifest=source_manifest,
            generation_run_id=generation_run_id,
        )
        if filesystem.file_mode(migration_path) is not None:
            raise ValueError(
                f"Refusing to overwrite existing Flyway migration {migration_path.name}."
            )
        created.append(write_generated_file(migration_path, content, ownership="generated"))
        next_version += 1
    return created


def _render_additive_migration(
    *,
    metadata: MetadataProject,
    target_profile_name: str,
    migration_dir: Path,
    version: int,
    delta: dict[str, Any],
    new_baseline: dict[str, Any],
    source_manifest: str,
    generation_run_id: str,
) -> tuple[Path, str]:
    kind = delta.get("kind")
    change = delta.get("change")
    if kind == "entity" and change == "added":
        entity_name = _required_delta_value(delta, "entity")
        entity = _entity_by_name(metadata, entity_name)
        path = migration_dir / f"V{version}__create_{to_snake_case(entity.name)}_table.sql"
        content = _render_migration(
            metadata=metadata,
            entity=entity,
            relationships=_relationships_for_entity(metadata, entity.name),
            target_profile=TARGET_PROFILES[metadata.target_profile],
            source_manifest=source_manifest,
            generation_run_id=generation_run_id,
        )
        return path, content

    if kind == "field" and change == "added":
        entity_name = _required_delta_value(delta, "entity")
        field_name = _required_delta_value(delta, "field")
        path = (
            migration_dir
            / f"V{version}__alter_{to_snake_case(entity_name)}_add_{to_snake_case(field_name)}.sql"
        )
        content = _render_add_column_migration(
            delta=delta,
            new_baseline=new_baseline,
            source_manifest=source_manifest,
            target_profile_name=target_profile_name,
            generation_run_id=generation_run_id,
        )
        return path, content

    if kind == "staging_table" and change == "added":
        table_name = _required_delta_value(delta, "details").get("current", {}).get("name")
        if not table_name or table_name not in metadata.staging_table_ddls:
            raise ValueError(
                "Additive staging-table apply requires the new staging DDL to be present "
                f"in metadata for delta: {delta.get('message')}"
            )
        path = migration_dir / f"V{version}__create_{table_name}_table.sql"
        header = render_generated_file_header(
            source_manifest=source_manifest,
            target_profile=target_profile_name,
            generation_run_id=generation_run_id,
            comment_style="sql",
        )
        return path, header + "\n" + metadata.staging_table_ddls[table_name]

    if kind == "internal_schema" and change == "added":
        details = _required_delta_value(delta, "details")
        internal_schema = details.get("current") or {}
        schema_id = internal_schema.get("id")
        if schema_id == BATCH_METADATA_SCHEMA_ID:
            target_profile = TARGET_PROFILES[target_profile_name]
            expected = batch_metadata_internal_schema(target_profile)
            if internal_schema != expected:
                raise ValueError(
                    "Internal schema fingerprint does not match the pinned Spring Batch metadata "
                    "contract; refusing to emit an unverified migration."
                )
            path = migration_dir / f"V{version}__create_pkg_batch_metadata.sql"
            sql = batch_metadata_schema_sql(target_profile)
        elif isinstance(schema_id, str) and schema_id.startswith("m5a-staging-"):
            baseline_entry = next(
                (
                    entry
                    for entry in new_baseline.get("internal_schemas", [])
                    if entry.get("id") == schema_id
                ),
                None,
            )
            if internal_schema != baseline_entry:
                raise ValueError(
                    f"Internal schema '{schema_id}' does not match the projected baseline."
                )
            path = migration_dir / f"V{version}__add_{schema_id.replace('-', '_')}_unique.sql"
            sql = staging_unique_constraint_sql(internal_schema)
        else:
            raise ValueError(
                "Additive apply recognizes only package Batch metadata and M5a staging "
                f"internal schemas; got {schema_id!r}."
            )
        header = render_generated_file_header(
            source_manifest=source_manifest,
            target_profile=target_profile_name,
            generation_run_id=generation_run_id,
            comment_style="sql",
        )
        return path, header + "\n" + sql + "\n"

    if kind == "foreign_key" and change == "added":
        entity_name = _required_delta_value(delta, "entity")
        details = _required_delta_value(delta, "details")
        foreign_key = details.get("current") or {}
        constraint_name = foreign_key.get("name")
        if not constraint_name:
            raise ValueError(
                f"Additive foreign-key apply requires a constraint name: {delta.get('message')}"
            )
        path = (
            migration_dir
            / f"V{version}__alter_{to_snake_case(entity_name)}_add_{constraint_name}.sql"
        )
        content = _render_add_foreign_key_migration(
            delta=delta,
            source_manifest=source_manifest,
            target_profile_name=target_profile_name,
            generation_run_id=generation_run_id,
        )
        return path, content

    raise ValueError(
        "Additive apply currently supports new entities, new nullable/defaulted fields, "
        "new foreign keys, new staging tables, and M5a internal schemas. "
        f"Unsupported additive delta: {delta.get('message')}"
    )


def _render_add_column_migration(
    *,
    delta: dict[str, Any],
    new_baseline: dict[str, Any],
    source_manifest: str,
    target_profile_name: str,
    generation_run_id: str,
) -> str:
    entity_name = _required_delta_value(delta, "entity")
    field_name = _required_delta_value(delta, "field")
    entity_snapshot = _baseline_entity(new_baseline, entity_name)
    column = _baseline_column(entity_snapshot, field_name)
    header = render_generated_file_header(
        source_manifest=source_manifest,
        target_profile=target_profile_name,
        generation_run_id=generation_run_id,
        comment_style="sql",
    )
    return "\n".join(
        [
            header,
            "",
            f"ALTER TABLE {entity_snapshot['table']} ADD COLUMN {_column_definition(column)};",
            "",
        ]
    )


def _render_add_foreign_key_migration(
    *,
    delta: dict[str, Any],
    source_manifest: str,
    target_profile_name: str,
    generation_run_id: str,
) -> str:
    details = _required_delta_value(delta, "details")
    foreign_key = details.get("current") or {}
    required_keys = ["name", "column", "target_table", "target_column"]
    missing = [key for key in required_keys if not foreign_key.get(key)]
    if missing:
        raise ValueError(
            f"Additive foreign-key delta is missing {', '.join(missing)}: {delta.get('message')}"
        )
    entity_table = to_snake_case(_required_delta_value(delta, "entity"))
    header = render_generated_file_header(
        source_manifest=source_manifest,
        target_profile=target_profile_name,
        generation_run_id=generation_run_id,
        comment_style="sql",
    )
    return "\n".join(
        [
            header,
            "",
            "ALTER TABLE "
            f"{entity_table} ADD CONSTRAINT {foreign_key['name']} "
            f"FOREIGN KEY ({foreign_key['column']}) "
            f"REFERENCES {foreign_key['target_table']}({foreign_key['target_column']});",
            "",
        ]
    )


def _column_definition(column: dict[str, Any]) -> str:
    parts = [f"{column['name']} {column['sql_type']}"]
    if column.get("default") is not None:
        parts.append(f"DEFAULT {column['default']}")
    if column.get("nullable") is False:
        parts.append("NOT NULL")
    parts.extend(column.get("check_constraints") or [])
    return " ".join(parts)


def _baseline_entity(baseline: dict[str, Any], entity_name: str) -> dict[str, Any]:
    for entity in baseline.get("entities", []):
        if entity.get("entity") == entity_name:
            return entity
    raise ValueError(f"New baseline does not contain entity '{entity_name}'.")


def _baseline_column(entity_snapshot: dict[str, Any], field_name: str) -> dict[str, Any]:
    for column in entity_snapshot.get("columns", []):
        if column.get("field") == field_name:
            return column
    raise ValueError(
        f"New baseline does not contain field "
        f"'{entity_snapshot.get('entity')}.{field_name}'."
    )


def _entity_by_name(metadata: MetadataProject, entity_name: str) -> CanonicalEntity:
    for entity in _ordered_entities(metadata):
        if entity.name == entity_name:
            return entity
    raise ValueError(f"Metadata does not contain entity '{entity_name}'.")


def _required_delta_value(delta: dict[str, Any], key: str) -> Any:
    value = delta.get(key)
    if value is None or value == "":
        raise ValueError(f"Change Plan delta is missing required key '{key}': {delta}")
    return value


def _delta_sort_key(delta: dict[str, Any]) -> tuple[str, str, str, str]:
    kind = str(delta.get("kind") or "")
    details = delta.get("details") or {}
    schema_id = (details.get("current") or {}).get("id", "")
    internal_order = ""
    if kind == "internal_schema":
        internal_order = "0" if schema_id == BATCH_METADATA_SCHEMA_ID else f"1:{schema_id}"
    return (
        "1:internal_schema" if kind == "internal_schema" else f"0:{kind}",
        internal_order or str(delta.get("entity") or ""),
        str(delta.get("field") or ""),
        str(delta.get("message") or ""),
    )


@dataclass(frozen=True)
class _Snapshot:
    files: dict[str, tuple[bytes, int]]
    links: dict[str, str]


def _capture_package_snapshot(
    package_dir: Path, *, excluded: Collection[str] = ()
) -> _Snapshot:
    filesystem = package_fs(package_dir, root=package_dir)
    files: dict[str, tuple[bytes, int]] = {}
    links: dict[str, str] = {}
    for path in sorted(package_dir.rglob("*")):
        relative = path.relative_to(package_dir).as_posix()
        if relative in excluded or _skip_apply_rollback_path(path):
            continue
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            links[relative] = os.readlink(path)
        elif stat.S_ISREG(mode):
            files[relative] = (filesystem.read_bytes(path), stat.S_IMODE(mode))
    return _Snapshot(files, links)


def _restore_package_snapshot(
    package_dir: Path, snapshot: _Snapshot, *, excluded: Collection[str] = ()
) -> None:
    filesystem = package_fs(package_dir, root=package_dir)
    for path in sorted(package_dir.rglob("*"), reverse=True):
        relative = path.relative_to(package_dir).as_posix()
        if (
            relative in excluded or relative in snapshot.links
            or _skip_apply_rollback_path(path) or not stat.S_ISREG(path.lstat().st_mode)
        ):
            continue
        if relative not in snapshot.files:
            filesystem.unlink(path)
    for relative, (content, mode) in snapshot.files.items():
        if relative in excluded or any(parent.as_posix() in snapshot.links for parent in Path(relative).parents):
            continue
        path = package_dir / relative
        current = filesystem.file_mode(path)
        if current is None or stat.S_IMODE(current) != mode or filesystem.read_bytes(path) != content:
            filesystem.write_bytes(path, content, mode=mode)


def _skip_apply_rollback_path(path: Path) -> bool:
    skipped_parts = {".git", ".gradle", ".idea", ".mvn", "target", "build", "node_modules"}
    return any(part in skipped_parts for part in path.parts)
