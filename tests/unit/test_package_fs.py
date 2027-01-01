"""Defensive tests use disposable packages and package-local link targets."""

from __future__ import annotations

import ast
import os
import shutil
import stat
from pathlib import Path

import pytest

from appbuilder.cli import main
from appbuilder.core.path_safety import ALLOWED_ROOTS_ENV
from appbuilder.generation import engine, generate_application
from appbuilder.generation.apply import _capture_package_snapshot, apply_change_plan
from appbuilder.generation.change_plan import build_change_plan
from appbuilder.generation.file_writer import write_generated_file
from appbuilder.generation.package_fs import PackageFS, UnsafePackagePath
from appbuilder.generation.regeneration import (
    protect_legacy_generated_files,
    prune_generated_artifacts,
    prune_orphaned_generated_sources,
    prune_stale_generated_java_sources,
    prune_stale_test_console_build_output,
)
from appbuilder.generation.sql_emitter import emit_sql_files
from appbuilder.harness.models import HarnessCheck, HarnessCheckSeverity, HarnessReport
from appbuilder.mcp.tools.generation import generate_app
from appbuilder.metadata import build_metadata_project
from appbuilder.metadata.models import CanonicalField, CanonicalFieldType
from appbuilder.target_profiles.catalog import TARGET_PROFILES

ROOT = Path(__file__).resolve().parents[2]
CRUD = ROOT / "examples/input-projects/workspace-items/app-definition.yaml"
ROUTER = ROOT / "examples/input-projects/country-router/app-definition.yaml"
KAFKA = ROOT / "tests/fixtures/kafka-integration/manifest.yaml"
SOAP = ROOT / "tests/fixtures/edgecontracts/soap-wsdl/basic-inbound-customer-service/app-definition.yaml"
XML = ROOT / "tests/fixtures/edgecontracts/xml-xsd/basic-customer/app-definition.yaml"


def _tree(path, *, directory_times=True):
    entries = {}
    for entry in (path, *sorted(path.rglob("*"))):
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode):
            value = (entry.readlink(), info.st_mtime_ns)
        elif stat.S_ISREG(info.st_mode):
            value = (entry.read_bytes(), info.st_mtime_ns)
        else:
            value = info.st_mtime_ns if directory_times else None
        entries[entry.relative_to(path)] = (info.st_mode, value)
    return entries


def _generate(manifest, app):
    return generate_application(
        build_metadata_project(manifest), app,
        source_manifest=str(manifest), generation_run_id="package-fs",
    )


def _replace_with_link(path, destination):
    path.unlink(missing_ok=True)
    path.symlink_to(destination)


@pytest.mark.parametrize(("manifest", "relative"), [
    (CRUD, "README.md"), (ROUTER, "README.md"), (KAFKA, "README.md"),
    (CRUD, "agent-context.md"), (CRUD, "src/main/resources/static/index.html"),
    (CRUD, "src/main/java/com/appbuilder/workspace/domain/Item.java"),
])
@pytest.mark.parametrize("transport", ["cli", "mcp", "library"])
def test_generate_refuses_link_at_destination(manifest, relative, transport, tmp_path, monkeypatch, capsys):
    app = tmp_path / "app"
    _generate(manifest, app)
    retained = app / "retained"
    retained.write_bytes(b"keep")
    _replace_with_link(app / relative, retained)
    before = _tree(retained)
    diagnostic = f"{relative}: symbolic link"
    if transport == "cli":
        assert main(["generate", "--manifest", str(manifest), "--output", str(app)]) == 1
        assert diagnostic in capsys.readouterr().err
    elif transport == "mcp":
        monkeypatch.setenv(ALLOWED_ROOTS_ENV, os.pathsep.join((str(ROOT), str(tmp_path))))
        result = generate_app(str(manifest), str(app))
        assert not result.success
        assert diagnostic in " ".join(result.errors)
    else:
        with pytest.raises(UnsafePackagePath, match=diagnostic):
            _generate(manifest, app)
    assert _tree(retained) == before


@pytest.mark.parametrize("relative", [
    "README.md", "agent-context.md", "src/main/resources/static/index.html",
    "src/main/java/com/appbuilder/workspace/domain/Item.java",
])
def test_apply_preflight_refuses_before_any_package_write(tmp_path, relative, capsys):
    app = tmp_path / "app"
    metadata = build_metadata_project(CRUD)
    _generate(CRUD, app)
    retained = app / "retained"
    retained.write_text("keep")
    _replace_with_link(app / relative, retained)
    plan = build_change_plan(metadata=metadata, package_dir=app)
    before = _tree(app)
    assert main([
        "apply", "--manifest", str(CRUD), "--package", str(app),
        "--approved-plan-hash", plan["plan_hash"],
    ]) == 1
    assert f"{relative}: symbolic link" in capsys.readouterr().err
    assert _tree(app) == before


@pytest.mark.parametrize("relative", [
    "src/main/java/com/appbuilder/workspace", "src/main/resources/static",
])
def test_directory_creation_checks_linked_parent(tmp_path, relative):
    app = tmp_path / "app"
    _generate(CRUD, app)
    retained = app / "retained"
    retained.mkdir()
    destination = app / relative
    shutil.rmtree(destination)
    destination.symlink_to(retained, target_is_directory=True)
    before = _tree(retained)
    with pytest.raises(UnsafePackagePath, match=relative):
        _generate(CRUD, app)
    assert _tree(retained) == before


@pytest.mark.parametrize("relative", ["README.md", ".gitignore", ".dockerignore"])
def test_dangling_output_link_is_not_an_absent_file(tmp_path, relative):
    app = tmp_path / "app"
    app.mkdir()
    absent = app / "absent"
    (app / relative).symlink_to(absent)
    with pytest.raises(UnsafePackagePath, match=relative):
        _generate(CRUD, app)
    assert not absent.exists()
    assert (app / relative).readlink() == absent


def test_regeneration_replaces_directory_entry_and_preserves_file_mode(tmp_path):
    app = tmp_path / "app"
    _generate(CRUD, app)
    destination = app / "README.md"
    retained = app / "retained"
    retained.write_bytes(b"keep")
    retained.chmod(0o640)
    destination.unlink()
    destination.hardlink_to(retained)
    old = retained.stat()
    _generate(CRUD, app)
    new = retained.stat()
    assert retained.read_bytes() == b"keep"
    assert (new.st_ino, new.st_mtime_ns, new.st_mode) == (old.st_ino, old.st_mtime_ns, old.st_mode)
    assert new.st_nlink == old.st_nlink - 1
    assert destination.stat().st_ino != new.st_ino
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640
    assert b"keep" != destination.read_bytes()


def test_apply_snapshot_records_links_without_opening_them(tmp_path, monkeypatch):
    retained = tmp_path / "retained"
    retained.write_bytes(b"data")
    link = tmp_path / "link"
    link.symlink_to(retained)
    opened = []
    original = os.open

    def record(path, *args, **kwargs):
        opened.append(Path(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", record)
    snapshot = _capture_package_snapshot(tmp_path)
    assert snapshot.links == {"link": str(retained)}
    assert snapshot.files["retained"][0] == b"data"
    assert opened == [retained]


@pytest.mark.parametrize("fail_harness", [False, True])
def test_untouched_link_survives_apply_and_rollback(tmp_path, monkeypatch, fail_harness):
    app = tmp_path / "app"
    metadata = build_metadata_project(CRUD)
    _generate(CRUD, app)
    extras = app / "docs"
    extras.mkdir()
    retained = extras / "retained"
    retained.write_bytes(b"keep")
    (extras / "shared.md").symlink_to(retained)
    before = _tree(extras)
    plan = build_change_plan(metadata=metadata, package_dir=app)
    if fail_harness:
        def fail(_metadata, output):
            return HarnessReport(output_dir=output, checks=[
                HarnessCheck(name="injected", severity=HarnessCheckSeverity.ERROR,
                             passed=False, message="forced rollback")
            ])
        monkeypatch.setattr(engine, "run_compatibility_harness", fail)
        with pytest.raises(ValueError, match="forced rollback"):
            apply_change_plan(metadata=metadata, package_dir=app, approved_plan_hash=plan["plan_hash"])
    else:
        apply_change_plan(metadata=metadata, package_dir=app, approved_plan_hash=plan["plan_hash"])
    assert _tree(extras) == before


@pytest.mark.parametrize("kind", [".wsdl", ".xsd", ".xml"])
def test_contract_copies_refuse_link_at_destination(tmp_path, kind):
    app = tmp_path / "app"
    manifest = XML if kind == ".xml" else SOAP
    report = _generate(manifest, app)
    matches = [file for file in report.files_created if file.suffix == kind]
    if kind == ".xml":
        matches = [file for file in matches if "xml-contract-samples" in file.parts]
    assert matches
    destination = matches[0]
    retained = app / "retained"
    retained.write_bytes(b"keep")
    _replace_with_link(destination, retained)
    before = _tree(retained)
    with pytest.raises(UnsafePackagePath, match=destination.name):
        _generate(manifest, app)
    assert _tree(retained) == before


def test_prune_checks_linked_artifact_and_leaves_target(tmp_path):
    retained = tmp_path / "retained"
    retained.write_text("Generated by EdgeForge\n")
    path = tmp_path / "artifact"
    path.symlink_to(retained)
    before = _tree(tmp_path)
    with pytest.raises(UnsafePackagePath, match="artifact: symbolic link"):
        prune_generated_artifacts(
            output_dir=tmp_path, relative_paths=("artifact",), artifact_label="test",
        )
    assert _tree(tmp_path) == before


def test_remove_tree_refuses_link_when_cleanup_selected(tmp_path):
    retained = tmp_path / "retained"
    retained.mkdir()
    (retained / "part").write_bytes(b"keep")
    (tmp_path / "target").symlink_to(retained, target_is_directory=True)
    before = _tree(tmp_path)
    with pytest.raises(UnsafePackagePath, match="target: symbolic link"):
        prune_stale_test_console_build_output(output_dir=tmp_path, source_artifacts_pruned=True)
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("kind", ["leaf", "parent"])
def test_orphan_archive_refuses_link_before_unlink(tmp_path, kind):
    backup = tmp_path / "retained"
    backup.mkdir()
    retired = tmp_path / "old" / "Retired.java"
    retired.parent.mkdir()
    owner = retired if kind == "leaf" else backup / retired.name
    owner.write_text("// EdgeForge-ownership: developer\n")
    if kind == "leaf":
        (retired.with_name("Retired.java.orphaned.bak")).symlink_to(backup / "missing")
    else:
        retired.parent.rmdir()
        retired.parent.symlink_to(backup, target_is_directory=True)
    baseline = {"entities": [{"entity": "Retired", "generated_source_files": ["old/Retired.java"]}]}
    before = _tree(tmp_path)
    with pytest.raises(UnsafePackagePath, match="old"):
        prune_orphaned_generated_sources(
            metadata=build_metadata_project(CRUD), output_dir=tmp_path, previous_baseline=baseline,
        )
    assert _tree(tmp_path) == before


def test_stale_java_probe_refuses_a_linked_scan_root(tmp_path):
    backup = tmp_path / "retained"
    backup.mkdir()
    (backup / "Retired.java").write_text("// EdgeForge-ownership: generated\n")
    java = tmp_path / "src/main/java"
    java.parent.mkdir(parents=True)
    java.symlink_to(backup, target_is_directory=True)
    before = _tree(tmp_path)
    with pytest.raises(UnsafePackagePath, match="src/main/java"):
        prune_stale_generated_java_sources(output_dir=tmp_path, current_files=[])
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("kind", ["leaf", "parent"])
def test_seed_migration_cleanup_checks_destinations(tmp_path, kind):
    app = tmp_path / "app"
    metadata = build_metadata_project(CRUD)
    _generate(CRUD, app)
    migrations = app / "src/main/resources/db/migration"
    retained = app / "retained"
    if kind == "leaf":
        destination = sorted(migrations.glob("V*.sql"))[0]
        destination.rename(retained)
        destination.symlink_to(retained)
    else:
        migrations.rename(retained)
        migrations.symlink_to(retained, target_is_directory=True)
    before = _tree(retained)
    with pytest.raises(UnsafePackagePath, match="src/main/resources/db/migration"):
        emit_sql_files(
            metadata=metadata, target_profile=TARGET_PROFILES[metadata.target_profile],
            output_dir=app, source_manifest=str(CRUD), generation_run_id="seed",
        )
    assert _tree(retained) == before


def test_additive_apply_refuses_linked_migration_directory(tmp_path):
    app = tmp_path / "app"
    metadata = build_metadata_project(CRUD)
    _generate(CRUD, app)
    migrations = app / "src/main/resources/db/migration"
    retained = app / "retained"
    migrations.rename(retained)
    migrations.symlink_to(retained, target_is_directory=True)
    metadata.entities[0].fields.append(CanonicalField(
        name="ContainmentNote", type=CanonicalFieldType.STRING, nullable=True,
    ))
    plan = build_change_plan(metadata=metadata, package_dir=app)
    assert plan["db_migration_deltas"]
    before = _tree(app)
    with pytest.raises(UnsafePackagePath, match="src/main/resources/db/migration"):
        apply_change_plan(
            metadata=metadata, package_dir=app, approved_plan_hash=plan["plan_hash"],
        )
    assert _tree(app) == before


def test_write_once_does_not_accept_an_existing_special_path(tmp_path):
    destination = tmp_path / "file"
    destination.mkdir()
    with pytest.raises(UnsafePackagePath, match="file: expected a regular file"):
        write_generated_file(destination, "scaffold", ownership="developer")


def test_preflight_leaves_directories_and_files_uncreated(tmp_path):
    app = tmp_path / "app"
    filesystem = PackageFS(app, preflight=True)
    destination = app / "one" / "two" / "file"
    filesystem.mkdir(destination.parent)
    filesystem.write_bytes(destination, b"data")
    assert filesystem.read_bytes(destination) == b"data"
    assert not app.exists()


@pytest.mark.parametrize("kind", ["leaf", "parent"])
def test_legacy_resource_backup_refuses_links(tmp_path, kind):
    source = tmp_path / "src/main/resources/legacy.sql"
    source.parent.mkdir(parents=True)
    source.write_text("-- Generated by EdgeForge\n")
    archive = tmp_path / ".edgeforge-backups"
    retained = tmp_path / "kept"
    retained.mkdir()
    if kind == "leaf":
        destination = archive / "src/main/resources/legacy.sql.legacy.bak"
        destination.parent.mkdir(parents=True)
        destination.symlink_to(retained / "missing")
    else:
        archive.symlink_to(retained, target_is_directory=True)
    before = _tree(tmp_path)
    with pytest.raises(UnsafePackagePath, match="edgeforge-backups"):
        protect_legacy_generated_files(tmp_path)
    assert _tree(tmp_path) == before


def test_stale_prune_preserves_a_link_without_owned_source_evidence(tmp_path):
    old_java = tmp_path / "src/main/java/Retired.java"
    old_java.parent.mkdir(parents=True)
    kept = tmp_path / "kept"
    kept.write_text("// EdgeForge-ownership: generated\n")
    old_java.symlink_to(kept)
    before = _tree(tmp_path)
    assert prune_stale_generated_java_sources(output_dir=tmp_path, current_files=[]) == []
    assert _tree(tmp_path) == before


def test_selected_artifact_prune_refuses_linked_parent(tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "index.html").write_text("Generated by EdgeForge\n")
    (tmp_path / "static").symlink_to(kept, target_is_directory=True)
    before = _tree(tmp_path)
    with pytest.raises(UnsafePackagePath, match="static"):
        prune_generated_artifacts(
            output_dir=tmp_path, relative_paths=("static/index.html",), artifact_label="console",
        )
    assert _tree(tmp_path) == before


def test_selected_target_cleanup_refuses_link_inside_tree(tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (target / "classes").symlink_to(kept, target_is_directory=True)
    before = _tree(tmp_path)
    with pytest.raises(UnsafePackagePath, match="target/classes"):
        prune_stale_test_console_build_output(output_dir=tmp_path, source_artifacts_pruned=True)
    assert _tree(tmp_path) == before


def test_dangling_developer_service_destination(tmp_path):
    metadata = build_metadata_project(CRUD)
    app = tmp_path / "package"
    generate_application(metadata, app, generation_run_id="baseline")
    service = app / "src/main/java/com/appbuilder/workspace/service/ItemService.java"
    assert service.is_file()
    absent = app / "kept"
    service.unlink()
    service.symlink_to(absent)
    with pytest.raises(UnsafePackagePath, match="ItemService.java"):
        generate_application(metadata, app, generation_run_id="repeat")
    assert not absent.exists()
    assert service.readlink() == absent


def test_skip_list_links_survive_clean_repeat_and_apply(tmp_path):
    metadata = build_metadata_project(CRUD)
    app = tmp_path / "package"
    generate_application(metadata, app, generation_run_id="baseline")
    kept = app / "retained"
    kept.write_bytes(b"keep")
    names = ".git", ".gradle", ".idea", ".mvn", "target", "build", "node_modules"
    for name in names:
        folder = app / name
        folder.mkdir(exist_ok=True)
        (folder / "untouched").symlink_to(kept)

    before = {name: _tree(app / name) for name in names}
    generate_application(metadata, app, generation_run_id="repeat")
    plan = build_change_plan(metadata=metadata, package_dir=app)
    apply_change_plan(metadata=metadata, package_dir=app, approved_plan_hash=plan["plan_hash"])
    assert {name: _tree(app / name) for name in names} == before
    assert kept.read_bytes() == b"keep"

def test_linked_ancestor_of_created_directory(tmp_path):
    app = tmp_path / "app"
    _generate(CRUD, app)
    retained = app / "retained"
    retained.mkdir()
    ancestor = app / "src/main/java/com/appbuilder"
    shutil.rmtree(ancestor)
    ancestor.symlink_to(retained, target_is_directory=True)

    before = _tree(retained)
    with pytest.raises(UnsafePackagePath, match="src/main/java/com/appbuilder"):
        _generate(CRUD, app)
    assert _tree(retained) == before


def test_live_link_at_developer_owned_destination_is_refused(tmp_path):
    app = tmp_path / "app"
    _generate(CRUD, app)
    retained = app / "retained"
    retained.write_text("keep\n")
    ignore_file = app / ".gitignore"
    _replace_with_link(ignore_file, retained)

    before = _tree(retained)
    with pytest.raises(UnsafePackagePath, match=r"\.gitignore"):
        _generate(CRUD, app)
    assert _tree(retained) == before
    assert ignore_file.readlink() == retained


@pytest.mark.parametrize("operation", ["generate", "apply"])
def test_read_only_generated_destination_is_preserved(tmp_path, operation):
    app = tmp_path / "app"
    metadata = build_metadata_project(CRUD)
    _generate(CRUD, app)
    readme = app / "README.md"
    readme.chmod(0o444)
    if os.access(readme, os.W_OK):
        pytest.skip("this account can write to a file with mode 0444")

    plan = build_change_plan(metadata=metadata, package_dir=app)
    before = _tree(app)
    retained = _tree(readme)
    with pytest.raises(PermissionError, match="read-only generated file.*README.md"):
        if operation == "generate":
            _generate(CRUD, app)
        else:
            apply_change_plan(
                metadata=metadata, package_dir=app, approved_plan_hash=plan["plan_hash"],
            )
    assert _tree(readme) == retained
    if operation == "apply":
        assert _tree(app) == before


def test_seed_migration_cleanup_preserves_linked_developer_sql(tmp_path):
    metadata = build_metadata_project(CRUD)
    migrations = tmp_path / "src/main/resources/db/migration"
    migrations.mkdir(parents=True)
    retained = tmp_path / "retained.sql"
    retained.write_text("-- Developer-owned migration\n")
    migration = migrations / "V900__create_developer_table.sql"
    migration.symlink_to(retained)

    before = _tree(retained)
    generated = emit_sql_files(
        metadata=metadata, target_profile=TARGET_PROFILES[metadata.target_profile],
        output_dir=tmp_path, source_manifest=str(CRUD), generation_run_id="seed",
    )
    assert generated
    assert migration.readlink() == retained
    assert _tree(retained) == before


_NO_RAW_OPERATIONS = {
    "write_bytes", "write_text", "mkdir", "makedirs", "unlink", "rmdir",
    "remove_tree", "rmtree", "rename", "copy", "copy2", "copyfile", "copytree",
    "move", "touch",
}


def _raw_operations(text):
    tree = ast.parse(text)
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            owner = func.value
            if (
                isinstance(owner, ast.Name) and owner.id == "filesystem"
                or isinstance(owner, ast.Call) and isinstance(owner.func, ast.Name)
                and owner.func.id == "package_fs"
            ):
                continue
            if func.attr in _NO_RAW_OPERATIONS:
                lines.append(node.lineno)
            elif func.attr in {"replace", "remove"} and (
                isinstance(owner, ast.Name)
                and (owner.id in {"os", "shutil"} or owner.id.endswith(("path", "file", "dir")))
            ):
                lines.append(node.lineno)
            elif func.attr == "open":
                lines.append(node.lineno)
        elif isinstance(func, ast.Name) and func.id in _NO_RAW_OPERATIONS | {"open"}:
            lines.append(node.lineno)
    return lines


def test_generation_mutations_use_package_layer():
    # The package primitive owns the OS calls. P-1 retains its separate atomic
    # install and rollback comparison so acknowledgements keep their semantics.
    allowed = {"package_fs.py", "managed_files.py"}
    violations = []
    for file in sorted((ROOT / "appbuilder/generation").rglob("*.py")):
        if file.name not in allowed:
            violations.extend(f"{file.name}:{line}" for line in _raw_operations(file.read_text()))
    assert not violations, violations


def test_static_guard_detects_a_raw_emitter_write_without_running_it():
    source = (ROOT / "appbuilder/generation/build_emitter.py").read_text()
    retained = source.rstrip()
    assert not _raw_operations(retained)
    candidate = retained + "\n\nif False:\n    destination.write_text(contents)\n"
    assert _raw_operations(candidate) == [retained.count("\n") + 4]
