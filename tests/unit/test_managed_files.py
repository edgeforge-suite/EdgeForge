"""P-1 acceptance tests against synthetic Workspace/Item packages."""

from __future__ import annotations

import io
import json
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from appbuilder.cli import main
from appbuilder.core.path_safety import ALLOWED_ROOTS_ENV
from appbuilder.generation import apply as apply_module
from appbuilder.generation import engine, generate_application, managed_files
from appbuilder.generation.apply import apply_change_plan
from appbuilder.generation.change_plan import build_change_plan, validate_change_plan
from appbuilder.harness.models import HarnessCheck, HarnessCheckSeverity, HarnessReport
from appbuilder.mcp.tools.generation import generate_app
from appbuilder.metadata import build_metadata_project
from appbuilder.metadata.models import CanonicalField, CanonicalFieldType
from appbuilder.target_profiles.catalog import TARGET_PROFILES

EXAMPLE = Path("examples/input-projects/workspace-items")
RELEASE = "57a59759e968887177e51043a2620ba08bb6858e"
PROFILES = (
    "springboot-legacy-compatible",
    "springboot-enterprise-postgres-java17",
    "springboot-standard-enterprise",
)
AUDIT_PROFILES = tuple(p for p in PROFILES if TARGET_PROFILES[p].emit_audit)
POM = "pom.xml"
DOCKERFILE = "Dockerfile"
YAML = "src/main/resources/application.yaml"
AUDIT = "src/main/java/com/appbuilder/workspace/config/AuditConfig.java"
RECORD = ".edgeforge/managed-files-v1.json"
RUN = "20261208000001"
MISSING = r"pom\.xml is missing from this managed package"
UNSAFE = "Unsafe managed-file path"


def manifest_at(root, profile=PROFILES[0]):
    shutil.copytree(EXAMPLE, root)
    path = root / "app-definition.yaml"
    manifest = yaml.safe_load(path.read_text())
    manifest["target_profile"] = profile
    path.write_text(yaml.safe_dump(manifest, sort_keys=False))
    return path


def generate(metadata, app, **kwargs):
    report = generate_application(metadata, app, generation_run_id=RUN, **kwargs)
    assert report.harness_report.passed
    return report


def plan_for(metadata, app):
    return build_change_plan(metadata=metadata, package_dir=app)


def flagged(plan):
    return {
        (item["path"], item["action"])
        for item in plan["file_impacts"] if item["requires_acknowledgement"]
    }


def apply(metadata, app, plan, acknowledgements=()):
    return apply_change_plan(
        metadata=metadata, package_dir=app, approved_plan_hash=plan["plan_hash"],
        generation_run_id=RUN, file_acknowledgements=acknowledgements,
    )


def snapshot(app, *, directory_times=True):
    entries = {}
    for path in (app, *sorted(app.rglob("*"))):
        if not path.exists() and not path.is_symlink():
            continue
        info = path.lstat()
        value = None
        if stat.S_ISLNK(info.st_mode):
            value = path.readlink()
        elif stat.S_ISREG(info.st_mode):
            value = path.read_bytes()
        elif stat.S_ISDIR(info.st_mode) and directory_times:
            value = info.st_mtime_ns
        entries[path.relative_to(app).as_posix()] = (info.st_mode, value)
    return entries


def refuse_without_writes(app, reason, operation):
    before = snapshot(app)
    with pytest.raises(ValueError, match=reason):
        operation()
    assert snapshot(app) == before


def edit_file(path, change):
    data = path.read_bytes()
    prefix = b"//" if path.suffix == ".java" else b"#"
    if change == "delete":
        path.unlink()
        return
    if change == "edit":
        if path.name == POM:
            data = data.replace(
                b"    <dependencies>\n",
                b"    <dependencies>\n        <dependency>"
                b"<groupId>test.fixture</groupId><artifactId>synthetic</artifactId>"
                b"<version>1.0</version></dependency>\n", 1,
            )
        else:
            data += prefix + b" adopter body\n"
    elif change == "marker":
        data = data.replace(b"EdgeForge-ownership: generated", b"EdgeForge-ownership: developer", 1)
    elif change == "remove-marker":
        data = b"".join(
            line for line in data.splitlines(keepends=True) if b"EdgeForge-ownership:" not in line
        )
    elif change == "comment":
        data += b"<!-- adopter comment -->\n" if path.name == POM else prefix + b" adopter comment\n"
    elif change == "bom":
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)


@pytest.fixture
def example(tmp_path):
    return manifest_at(tmp_path / "input", AUDIT_PROFILES[0])


@pytest.fixture(scope="session")
def released_apps(tmp_path_factory):
    root = tmp_path_factory.mktemp("engine-v5.0.0")
    detected = subprocess.run(
        ["git", "rev-parse", "v5.0.0^{commit}"], capture_output=True, text=True, check=True
    )
    assert detected.stdout.strip() == RELEASE
    archive = subprocess.check_output(["git", "archive", RELEASE, "appbuilder", "templates"])
    old = root / "source"
    old.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(old, filter="data")
    apps = {}
    for profile in PROFILES:
        manifest = manifest_at(root / f"{profile}-input", profile)
        app = root / profile
        subprocess.run([
            sys.executable, "-m", "appbuilder.cli", "generate", "--manifest", str(manifest),
            "--output", str(app), "--generation-run-id", RUN,
        ], check=True, cwd=old, capture_output=True, text=True)
        assert not (app / RECORD).exists()
        apps[profile] = (manifest, app)
    return apps


@pytest.mark.parametrize("kind", ["absent", "empty", "git-only"])
def test_fresh_generate_and_clean_repeat(example, tmp_path, kind):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    if kind == "empty":
        app.mkdir()
    elif kind == "git-only":
        (app / ".git").mkdir(parents=True)

    generate(metadata, app)
    assert (app / RECORD).is_file()
    expected = snapshot(app, directory_times=False)
    generate(metadata, app)
    assert snapshot(app, directory_times=False) == expected

    plan = plan_for(metadata, app)
    assert flagged(plan) == set()
    assert plan["plan_hash"] == plan_for(metadata, app)["plan_hash"]
    validate_change_plan(plan)
    assert plan["change_plan_schema_version"] == "1.1"
    paths = [item["path"] for item in plan["file_impacts"]]
    assert paths == sorted((POM, DOCKERFILE, YAML, AUDIT))
    apply(metadata, app, plan)
    assert snapshot(app, directory_times=False) == expected


def test_cli_generate_plan_and_acknowledged_apply_through_symlinked_root(
    example, tmp_path, capsys, monkeypatch,
):
    monkeypatch.delenv(ALLOWED_ROOTS_ENV, raising=False)
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    app.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(app, target_is_directory=True)

    generation = [
        "generate", "--manifest", str(example), "--output", str(alias),
        "--generation-run-id", RUN,
    ]
    assert main(generation) == 0, capsys.readouterr().err
    original = snapshot(app, directory_times=False)
    assert (app / RECORD).is_file()
    assert main(generation) == 0, capsys.readouterr().err
    assert snapshot(app, directory_times=False) == original
    capsys.readouterr()

    edit_file(app / DOCKERFILE, "edit")
    before_plan = snapshot(app)
    assert main(["plan", "--manifest", str(example), "--package", str(alias)]) == 0
    approved = json.loads(capsys.readouterr().out)
    assert snapshot(app) == before_plan
    assert flagged(approved) == {(DOCKERFILE, "replace")}
    assert approved["plan_hash"] == plan_for(metadata, app)["plan_hash"]

    assert main([
        "apply", "--manifest", str(example), "--package", str(alias),
        "--approved-plan-hash", approved["plan_hash"], "--generation-run-id", RUN,
        "--acknowledge-file", "replace", DOCKERFILE,
    ]) == 0, capsys.readouterr().err
    assert snapshot(app, directory_times=False) == original
    assert alias.readlink() == app


def test_unrecognized_directory_with_dockerfile_collision(example, tmp_path):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    app.mkdir()
    (app / DOCKERFILE).write_text("FROM adopter-image\n")
    before = snapshot(app)
    plan = plan_for(metadata, app)
    assert plan["mode"] == "manifest-only"
    assert flagged(plan) == {(DOCKERFILE, "replace")}
    assert snapshot(app) == before
    refuse_without_writes(app, DOCKERFILE, lambda: generate(metadata, app))
    refuse_without_writes(app, "existing generated package", lambda: apply(
        metadata, app, plan, ((DOCKERFILE, "replace"),)
    ))


@pytest.mark.parametrize("profile", PROFILES)
def test_v5_release_onboarding_and_render_parity(released_apps, tmp_path, profile):
    manifest, old = released_apps[profile]
    app = tmp_path / "app"
    shutil.copytree(old, app)
    metadata = build_metadata_project(manifest)
    plan = plan_for(metadata, app)
    assert flagged(plan) == set()
    assert all(item["state"] == "matches_proposed_output" for item in plan["file_impacts"])
    assert not (app / RECORD).exists()
    generate(metadata, app, source_manifest="another-app-definition.yaml")
    assert (app / RECORD).is_file()
    expected_paths = {POM, DOCKERFILE, YAML}
    if profile in AUDIT_PROFILES:
        expected_paths.add(AUDIT)
    assert {item["path"] for item in plan["file_impacts"]} == expected_paths
    for relative in (POM, DOCKERFILE, YAML, AUDIT):
        if relative not in expected_paths:
            assert not (app / relative).exists()
            continue
        # Identical run ID fixes all provenance except for the valid source label.
        expected = (old / relative).read_bytes().replace(
            b"Source manifest: app-definition.yaml",
            b"Source manifest: another-app-definition.yaml",
            1,
        )
        assert (app / relative).read_bytes() == expected
    assert flagged(plan_for(metadata, app)) == set()


@pytest.mark.parametrize("relative", [POM, DOCKERFILE, YAML, AUDIT])
@pytest.mark.parametrize("change", ["edit", "marker", "remove-marker", "comment", "bom"])
def test_covered_edits_need_exact_replace_acknowledgement(example, tmp_path, relative, change):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    original = (app / relative).read_bytes()
    edit_file(app / relative, change)
    before = snapshot(app)
    plan = plan_for(metadata, app)
    assert snapshot(app) == before
    assert flagged(plan) == {(relative, "replace")}
    assert any(relative in warning for warning in plan["warnings"])
    refuse_without_writes(app, "acknowledgements", lambda: apply(metadata, app, plan))
    refuse_without_writes(app, relative, lambda: generate(metadata, app))
    apply(metadata, app, plan, ((relative, "replace"),))
    assert (app / relative).read_bytes() == original


@pytest.mark.parametrize(
    "profile,relative",
    [(PROFILES[0], DOCKERFILE), (PROFILES[0], YAML), *((p, AUDIT) for p in AUDIT_PROFILES)],
)
def test_missing_non_pom_can_be_recreated_with_acknowledgement(tmp_path, profile, relative):
    manifest = manifest_at(tmp_path / "input", profile)
    metadata = build_metadata_project(manifest)
    app = tmp_path / "app"
    generate(metadata, app)
    original = snapshot(app, directory_times=False)
    (app / relative).unlink()
    before = snapshot(app)
    plan = plan_for(metadata, app)
    assert flagged(plan) == {(relative, "recreate")}
    assert snapshot(app) == before
    refuse_without_writes(app, "acknowledgements", lambda: apply(metadata, app, plan))
    refuse_without_writes(app, relative, lambda: generate(metadata, app))
    apply(metadata, app, plan, ((relative, "recreate"),))
    assert snapshot(app, directory_times=False) == original


def test_exact_acknowledgements_and_plan_hash_bind_unmarked_bytes_and_record(example, tmp_path, capsys):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    edit_file(app / POM, "edit")
    edit_file(app / YAML, "remove-marker")
    plan = plan_for(metadata, app)
    acknowledgements = ((POM, "replace"), (YAML, "replace"))
    assert flagged(plan) == set(acknowledgements)
    for wrong in (
        acknowledgements[:1], acknowledgements + ((DOCKERFILE, "replace"),),
        acknowledgements + acknowledgements[:1], ((POM, "replace"), (YAML, "recreate")),
    ):
        refuse_without_writes(app, "match the approved plan", lambda wrong=wrong: apply(metadata, app, plan, wrong))

    (app / YAML).write_bytes((app / YAML).read_bytes() + b"# further edit\n")
    refuse_without_writes(app, "hash does not match", lambda: apply(metadata, app, plan, acknowledgements))
    updated = plan_for(metadata, app)
    record = app / RECORD
    record.write_bytes(record.read_bytes() + b"\n")
    refuse_without_writes(app, "hash does not match", lambda: apply(metadata, app, updated, acknowledgements))

    updated = plan_for(metadata, app)
    command = [
        "apply", "--manifest", str(example), "--package", str(app),
        "--approved-plan-hash", updated["plan_hash"], "--generation-run-id", RUN,
        "--acknowledge-file", "replace", POM, "--acknowledge-file", "replace", YAML,
    ]
    assert main(command) == 0, capsys.readouterr().err
    assert flagged(plan_for(metadata, app)) == set()


def test_line_endings_on_unmarked_covered_file_invalidate_approved_plan(example, tmp_path):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    dockerfile = app / DOCKERFILE
    edit_file(dockerfile, "remove-marker")
    approved = plan_for(metadata, app)
    acknowledgements = ((DOCKERFILE, "replace"),)
    assert flagged(approved) == set(acknowledgements)

    dockerfile.write_bytes(dockerfile.read_bytes().replace(b"\n", b"\r\n"))
    refreshed = plan_for(metadata, app)
    assert refreshed["package_state_hash"] == approved["package_state_hash"]
    assert refreshed["file_impacts"] == approved["file_impacts"]
    assert refreshed["plan_hash"] != approved["plan_hash"]
    refuse_without_writes(
        app, "hash does not match", lambda: apply(metadata, app, approved, acknowledgements),
    )


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("folder", ["recorded", "released", "record-only"])
def test_missing_pom_refuses_every_transport_and_recovers(
    tmp_path, monkeypatch, capsys, released_apps, profile, folder
):
    monkeypatch.setenv(ALLOWED_ROOTS_ENV, str(tmp_path))
    manifest = manifest_at(tmp_path / "input", profile)
    metadata = build_metadata_project(manifest)
    app = tmp_path / "app"
    if folder == "released":
        shutil.copytree(released_apps[profile][1], app)
    else:
        generate(metadata, app)
    approved = plan_for(metadata, app)
    assert flagged(approved) == set()
    original = (app / POM).read_bytes()
    if folder == "record-only":
        record = (app / RECORD).read_bytes()
        backup = tmp_path / "backup"
        shutil.copytree(app, backup)
        for path in app.iterdir():
            if not path.name.startswith("."):
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
        assert set(p.name for p in app.iterdir()) == {".gitignore", ".dockerignore", ".edgeforge"}
        assert (app / RECORD).read_bytes() == record
    else:
        (app / POM).unlink()

    before = snapshot(app)

    def assert_refusal(message):
        assert "pom.xml is missing from this managed package" in message
        assert "restore this package's own copy" in message
        assert "restore the whole package" in message
        assert "separate empty directory" in message
        assert "before writing anything" in message
        assert "Leave this folder as it is" in message
        assert UNSAFE not in message
        assert '"recreate"' not in message
        assert snapshot(app) == before

    for command, destination in (("plan", "--package"), ("generate", "--output")):
        assert main([command, "--manifest", str(manifest), destination, str(app)]) == 1
        output = capsys.readouterr()
        assert not output.out
        assert_refusal(output.err)
    result = generate_app(str(manifest), str(app))
    assert not result.success and not result.files_written
    assert_refusal(" ".join(result.errors))
    with pytest.raises(ValueError, match=MISSING) as exc:
        generate(metadata, app)
    assert_refusal(str(exc.value))
    for extra in ([], ["--acknowledge-file", "recreate", POM]):
        assert main([
            "apply", "--manifest", str(manifest), "--package", str(app),
            "--approved-plan-hash", approved["plan_hash"], *extra,
        ]) == 1
        output = capsys.readouterr()
        assert not output.out
        assert_refusal(output.err)
    if folder == "record-only":
        separate = tmp_path / "separate"
        separate.mkdir()
        generate(metadata, separate)
        assert flagged(plan_for(metadata, separate)) == set()
        assert flagged(plan_for(metadata, backup)) == set()
        assert snapshot(app) == before
    else:
        (app / POM).write_bytes(original)
        assert flagged(plan_for(metadata, app)) == set()
        if folder == "recorded":
            edit_file(app / POM, "edit")
            assert flagged(plan_for(metadata, app)) == {(POM, "replace")}


def test_approved_pom_replacement_cannot_recreate_deleted_pom(example, tmp_path):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    edit_file(app / POM, "edit")
    plan = plan_for(metadata, app)
    assert flagged(plan) == {(POM, "replace")}
    (app / POM).unlink()
    refuse_without_writes(app, MISSING, lambda: apply(metadata, app, plan, ((POM, "replace"),)))


@pytest.mark.parametrize("kind", ["directory", "dangling", "valid-symlink", "lone-dangling"])
def test_unsafe_pom_has_its_own_refusal(example, tmp_path, capsys, monkeypatch, kind):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    if kind == "lone-dangling":
        app.mkdir()
        approved_hash = "0" * 64
    else:
        generate(metadata, app)
        approved_hash = plan_for(metadata, app)["plan_hash"]
        (app / POM).rename(tmp_path / "valid.xml")
    if kind == "directory":
        (app / POM).mkdir()
    else:
        name = "valid.xml" if kind == "valid-symlink" else "missing.xml"
        (app / POM).symlink_to(tmp_path / name)
    before = snapshot(tmp_path)

    def assert_unsafe_refusal(message):
        assert "Unsafe managed-file path: pom.xml" in message
        assert "is missing from this managed package" not in message
        assert "Unsupported existing package transition" not in message
        assert snapshot(tmp_path) == before

    for operation in (lambda: generate(metadata, app), lambda: plan_for(metadata, app)):
        with pytest.raises(ValueError, match=r"Unsafe managed-file path: pom\.xml") as exc:
            operation()
        assert_unsafe_refusal(str(exc.value))
    for command in (
        ["plan", "--package", str(app)],
        ["generate", "--output", str(app)],
        ["apply", "--package", str(app), "--approved-plan-hash", approved_hash],
    ):
        assert main([*command, "--manifest", str(example)]) == 1
        captured = capsys.readouterr()
        assert not captured.out
        assert_unsafe_refusal(captured.err)

    monkeypatch.setenv(ALLOWED_ROOTS_ENV, str(tmp_path))
    result = generate_app(str(example), str(app))
    assert not result.success
    assert not result.files_written
    assert_unsafe_refusal(" ".join(result.errors))


def test_text_fidelity_and_raw_staleness(example, tmp_path):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app, source_manifest="original.yaml")
    approved = plan_for(metadata, app)
    for relative in (POM, DOCKERFILE, YAML, AUDIT):
        path = app / relative
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert flagged(plan_for(metadata, app)) == set()
    refuse_without_writes(app, "hash does not match", lambda: apply(metadata, app, approved))
    assert all(
        item["state"] == "recorded_match"
        for item in plan_for(metadata, app)["file_impacts"]
    )
    (app / YAML).write_bytes((app / YAML).read_bytes() + b"\r")
    assert flagged(plan_for(metadata, app)) == {(YAML, "replace")}

    (app / RECORD).unlink()
    for relative in (POM, DOCKERFILE, YAML, AUDIT):
        path = app / relative
        data = (
            path.read_bytes().removesuffix(b"\r")
            .replace(b"Source manifest: original.yaml", b"Source manifest: another.yaml")
            .replace(RUN.encode(), b"20261209000001")
        )
        path.write_bytes(data)
    assert flagged(plan_for(metadata, app)) == set()
    path = app / DOCKERFILE
    valid = path.read_bytes()
    for bad in (
        valid.replace(b"Source manifest: another.yaml", b"Source manifest: dir/another.yaml"),
        valid.replace(b"# EdgeForge-ownership: generated", b"# EdgeForge-ownership: "),
        b"# arbitrary leading comment\n" + valid,
        valid + b"# preserve body difference\n",
    ):
        path.write_bytes(bad)
        assert flagged(plan_for(metadata, app)) == {(DOCKERFILE, "replace")}


@pytest.mark.parametrize("transport", ["cli", "mcp"])
def test_retry_after_partial_output_and_actionable_refusal(example, tmp_path, monkeypatch, capsys, transport):
    monkeypatch.setenv(ALLOWED_ROOTS_ENV, str(tmp_path))
    app = tmp_path / "app"
    metadata = build_metadata_project(example)
    generate(metadata, app)
    record = (app / RECORD).read_bytes()
    saved_pom = (app / POM).read_bytes()

    def set_name(name):
        manifest = yaml.safe_load(example.read_text())
        manifest["app_name"] = name
        example.write_text(yaml.safe_dump(manifest, sort_keys=False))

    set_name("Workspace Items Plus")
    contract = example.parent / "contracts/workspace-openapi.yaml"
    spec = yaml.safe_load(contract.read_text())
    spec["components"]["schemas"]["Item"]["properties"]["notes"] = {"type": "string", "maxLength": 200}
    contract.write_text(yaml.safe_dump(spec, sort_keys=False))
    item_mapping = example.parent / "upstream/item-mapping.yaml"
    with item_mapping.open("a") as handle:
        handle.write("      - {source: notes, target: Item.notes}\n")
    sample = example.parent / "upstream/item-response.json"
    response = json.loads(sample.read_bytes())
    response["notes"] = "Synthetic response note"
    sample.write_text(json.dumps(response))

    def invoke(expect_refusal):
        if transport == "cli":
            assert main(["generate", "--manifest", str(example), "--output", str(app)]) == 1
            output = capsys.readouterr()
            return output.err if expect_refusal else output.out
        result = generate_app(str(example), str(app))
        assert result.success is not expect_refusal
        return " ".join(result.errors if expect_refusal else result.warnings)

    for _ in range(2):
        result = invoke(expect_refusal=False)
        assert "missing columns: notes" in result
        assert "would replace content that differs" not in result
        assert (app / POM).read_bytes() != saved_pom
        assert b"<name>Workspace Items Plus</name>" in (app / POM).read_bytes()
        assert (app / RECORD).read_bytes() == record
        assert flagged(plan_for(build_metadata_project(example), app)) == set()

    set_name("Workspace Items Further")
    before = snapshot(app)
    result = invoke(expect_refusal=True)
    assert "Engine would replace content that differs: pom.xml" in result
    assert "fresh isolated workspace" in result
    assert "Preserve the generated source and edits separately" in result
    assert "operator" in result
    assert snapshot(app) == before


@pytest.mark.parametrize("state", ["version", "duplicate", "absolute", "parent", "malformed"])
def test_refuses_invalid_managed_record(example, tmp_path, state):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    record = app / RECORD
    value = json.loads(record.read_bytes())
    if state == "version":
        value["version"] = 470
    elif state == "duplicate":
        value["files"].append(value["files"][0])
    elif state in ("absolute", "parent"):
        value["files"][0]["path"] = "/pom.xml" if state == "absolute" else "src/../pom.xml"
    record.write_text("{" if state == "malformed" else json.dumps(value))
    for command in (
        lambda: generate(metadata, app),
        lambda: plan_for(metadata, app),
        lambda: apply_change_plan(metadata=metadata, package_dir=app, approved_plan_hash="unused"),
    ):
        refuse_without_writes(app, "Invalid managed-file record", command)


@pytest.mark.parametrize(
    ("relative", "kind"),
    [(relative, kind) for relative in (YAML, DOCKERFILE, AUDIT)
     for kind in ("dangling", "directory")] + [(YAML, "linked-parent")],
)
def test_refuses_other_unsafe_destinations(example, tmp_path, relative, kind):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    destination = app / relative
    if kind == "linked-parent":
        retained = tmp_path / "retained-resources"
        destination.parent.rename(retained)
        destination.parent.symlink_to(retained, target_is_directory=True)
    else:
        destination.unlink()
        if kind == "directory":
            destination.mkdir()
        else:
            destination.symlink_to(tmp_path / "unused")
    refuse_without_writes(tmp_path, UNSAFE, lambda: plan_for(metadata, app))
    refuse_without_writes(tmp_path, UNSAFE, lambda: generate(metadata, app))


def evolved_metadata(metadata):
    proposed = metadata.model_copy(deep=True)
    item = next(entity for entity in proposed.entities if entity.name == "Item")
    item.fields.append(CanonicalField(
        name="newNote", type=CanonicalFieldType.STRING, required=False
    ))
    return proposed


def migrations(app):
    return {
        path.name: path.read_bytes()
        for path in app.glob("src/main/resources/db/migration/V*.sql")
    }


@pytest.mark.parametrize("scenario", ["stale-plan", "failed-apply"])
def test_symlinked_build_destination_preserves_plan_and_rollback(
    example, tmp_path, monkeypatch, scenario,
):
    metadata = build_metadata_project(example)
    app = tmp_path / "build" / "app"
    generate(metadata, app)
    alias = tmp_path / "alias"
    alias.symlink_to(app, target_is_directory=True)
    proposed = evolved_metadata(metadata)
    approved = plan_for(proposed, alias)
    readme = app / "README.md"
    baseline = app / "db/schema-baseline.json"

    if scenario == "stale-plan":
        readme.write_bytes(readme.read_bytes() + b"\nAdopter note.\n")
        refreshed = plan_for(proposed, alias)
        assert refreshed["file_impacts"] == approved["file_impacts"]
        assert refreshed["package_state_hash"] != approved["package_state_hash"]
        refuse_without_writes(app, "hash does not match", lambda: apply(proposed, alias, approved))
        return

    before = snapshot(app, directory_times=False)
    generate_application = apply_module.generate_application

    def fail_after_generation(*args, **kwargs):
        report = generate_application(*args, **kwargs)
        assert report.harness_report.passed
        assert report.output_dir == app.resolve()
        assert readme.read_bytes() != before["README.md"][1]
        assert baseline.read_bytes() != before["db/schema-baseline.json"][1]
        raise RuntimeError("injected failure after generation")

    monkeypatch.setattr(apply_module, "generate_application", fail_after_generation)
    with pytest.raises(RuntimeError, match="injected failure after generation"):
        apply_change_plan(
            metadata=proposed, package_dir=alias, approved_plan_hash=approved["plan_hash"],
            generation_run_id="failed-apply",
        )
    assert snapshot(app, directory_times=False) == before


@pytest.mark.parametrize(
    "relative,scenario", [(p, "edit") for p in (POM, DOCKERFILE, YAML, AUDIT)]
    + [(POM, "delete"), (DOCKERFILE, "create")],
)
def test_apply_rollback_preserves_change_just_before_install(
    example, tmp_path, monkeypatch, relative, scenario
):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    # Verify rollback compares and restores raw bytes, including CRLF.
    (app / POM).write_bytes((app / POM).read_bytes().replace(b"\n", b"\r\n"))
    acknowledgements = ()
    if scenario == "create":
        (app / relative).unlink()
        acknowledgements = ((relative, "recreate"),)
    before = snapshot(app, directory_times=False)
    proposed = evolved_metadata(metadata)
    plan = plan_for(proposed, app)
    atomic_write = managed_files._atomic_write
    external = b"external change\r\n"

    def interfere(path, data, mode, verify):
        if path != app / relative:
            return atomic_write(path, data, mode, verify)

        def before_install():
            if scenario == "delete":
                path.unlink()
            else:
                path.write_bytes(external)
            verify()

        return atomic_write(path, data, mode, before_install)

    monkeypatch.setattr(managed_files, "_atomic_write", interfere)
    with pytest.raises(ValueError, match="Covered path changed during generation: " + relative):
        apply(metadata=proposed, app=app, plan=plan, acknowledgements=acknowledgements)

    after = snapshot(app, directory_times=False)
    if scenario == "delete":
        assert relative not in after
        del before[relative]
        refuse_without_writes(app, MISSING, lambda: generate(metadata, app))
    else:
        assert after[relative][1] == external
        after.pop(relative)
        before.pop(relative, None)
    assert after == before


@pytest.mark.parametrize("relative", [POM, DOCKERFILE, YAML, AUDIT])
def test_apply_rollback_preserves_change_after_install(example, tmp_path, monkeypatch, relative):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    created = YAML if relative == DOCKERFILE else DOCKERFILE
    (app / created).unlink()
    for path in (app / POM, app / AUDIT):
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    previous = snapshot(app, directory_times=False)
    proposed = evolved_metadata(metadata)
    plan = plan_for(proposed, app)
    external = b"external change\r\n"

    def fail_after_writes(*_args, **_kwargs):
        assert (app / created).exists()
        assert len(migrations(app)) > 2
        (app / relative).write_bytes(external)
        next((app / "src/main/resources/db/migration").glob("V1__*.sql")).write_text("synthetic failure")
        (app / "README.md").write_text("partially generated")
        raise RuntimeError("injected final record failure")

    monkeypatch.setattr(managed_files.ManagedFiles, "commit", fail_after_writes)
    with pytest.raises(ValueError, match="manual reconciliation: " + relative):
        apply(proposed, app, plan, ((created, "recreate"),))
    read_back = snapshot(app, directory_times=False)
    assert read_back[relative][1] == external
    read_back.pop(relative)
    previous.pop(relative)
    assert read_back == previous


@pytest.mark.parametrize("operation,stage", [
    ("fresh", "harness"), ("fresh", "provenance"), ("fresh", "record"),
    ("fresh", "baseline"), ("repeat", "harness"), ("repeat", "provenance"),
    ("repeat", "record"), ("apply", "harness"), ("apply", "provenance"),
    ("apply", "baseline"), ("apply", "record"),
])
def test_record_commits_only_after_success(example, tmp_path, monkeypatch, operation, stage):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    if operation == "fresh":
        previous_record = None
    else:
        generate(metadata, app)
        previous_record = (app / RECORD).read_bytes()
    previous = snapshot(app, directory_times=False)
    previous_migrations = migrations(app)
    proposed = evolved_metadata(metadata)
    if operation == "apply":
        approved = plan_for(proposed, app)

    def fail(*_args, **_kwargs):
        raise RuntimeError("Injected " + stage)

    def fail_harness(_metadata, output):
        return HarnessReport(output_dir=output, checks=[HarnessCheck(
            name="injected", severity=HarnessCheckSeverity.ERROR, passed=False,
            message="Injected harness",
        )])

    if stage == "harness":
        monkeypatch.setattr(engine, "run_compatibility_harness", fail_harness)
    elif stage == "provenance":
        monkeypatch.setattr(engine, "emit_framework_provenance", fail)
    elif stage == "baseline" and operation == "apply":
        original = apply_module.emit_schema_baseline
        calls = 0

        def fail_final(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                assert len(migrations(app)) > len(previous_migrations)
                fail()
            return original(**kwargs)

        monkeypatch.setattr(apply_module, "emit_schema_baseline", fail_final)
    elif stage == "baseline":
        monkeypatch.setattr(engine, "emit_schema_baseline", fail)
    else:
        install = Path.replace

        def fail_record_rename(path, target):
            if Path(target) == app / RECORD:
                assert path.exists()
                fail()
            return install(path, target)

        monkeypatch.setattr(Path, "replace", fail_record_rename)

    if operation == "apply":
        with pytest.raises((RuntimeError, ValueError), match="Injected " + stage):
            apply(proposed, app, approved)
    elif stage == "harness":
        assert not generate_application(metadata, app, generation_run_id=RUN).harness_report.passed
    else:
        with pytest.raises(RuntimeError, match="Injected " + stage):
            generate(metadata, app)

    assert not list(app.rglob("*.tmp"))
    if previous_record is None:
        assert not (app / RECORD).exists()
        assert len(migrations(app)) == 2
    else:
        assert (app / RECORD).read_bytes() == previous_record
        assert migrations(app) == previous_migrations
        if operation == "apply":
            assert snapshot(app, directory_times=False) == previous


def test_additive_apply_preservation_and_existing_gates(example, tmp_path):
    metadata = build_metadata_project(example)
    app = tmp_path / "app"
    generate(metadata, app)
    source = app / "src/main/java/com/appbuilder/workspace"
    service = next(source.rglob("ItemService.java"))
    service.write_bytes(service.read_bytes() + b"// adopter\n")
    other = source / "Other.java"
    other.write_text("package com.appbuilder.workspace; public class Other {}\n")
    former = migrations(app)
    preserved = {
        path: path.read_bytes()
        for path in (service, other, app / ".gitignore", app / ".dockerignore")
    }
    generated = next(source.rglob("ItemServiceBase.java"))
    generated.write_bytes(generated.read_bytes() + b"// overwritten outside P-1\n")
    proposed = evolved_metadata(metadata)
    plan = plan_for(proposed, app)
    assert flagged(plan) == set()
    report = apply(proposed, app, plan)
    assert len(report.migrations_created) == 1
    assert {key: migrations(app)[key] for key in former} == former
    assert all(path.read_bytes() == data for path, data in preserved.items())
    assert b"overwritten outside P-1" not in generated.read_bytes()

    destructive = metadata.model_copy(deep=True)
    item = next(entity for entity in destructive.entities if entity.name == "Item")
    item.fields = [field for field in item.fields if field.name != "label"]
    plan = plan_for(destructive, app)
    refuse_without_writes(app, "additive-only", lambda: apply(destructive, app, plan))

    pom = app / POM
    pom.write_bytes(pom.read_bytes().replace(b"4.1.1</version>", b"4.1.2</version>", 1))
    refuse_without_writes(app, "Unsupported existing package transition", lambda: plan_for(proposed, app))
    refuse_without_writes(app, "Unsupported existing package transition", lambda: generate(proposed, app))


def test_previous_minor_plan_cannot_authorize_apply(released_apps, tmp_path):
    manifest, old = released_apps[PROFILES[0]]
    archived = tmp_path / "release"
    archived.mkdir()
    archive = subprocess.check_output(["git", "archive", RELEASE, "appbuilder", "templates"])
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(archived, filter="data")
    app = tmp_path / "app"
    shutil.copytree(old, app)
    result = subprocess.check_output([
        sys.executable, "-m", "appbuilder.cli", "plan", "--manifest", str(manifest),
        "--package", str(app),
    ], cwd=archived, text=True)
    old_plan = json.loads(result)
    assert old_plan["change_plan_schema_version"] == "1.0"
    validate_change_plan(old_plan)
    refuse_without_writes(app, "hash does not match", lambda: apply(
        build_metadata_project(manifest), app, old_plan
    ))


def test_occupied_new_destination_compares_real_render(tmp_path):
    manifest = manifest_at(tmp_path / "input")
    metadata = build_metadata_project(manifest)
    app = tmp_path / "app"
    generate(metadata, app)
    proposed = metadata.model_copy(update={"target_profile": AUDIT_PROFILES[0]})
    candidate = tmp_path / "candidate"
    generate(proposed, candidate)
    audit = app / AUDIT
    audit.parent.mkdir(parents=True, exist_ok=True)
    audit.write_bytes((candidate / AUDIT).read_bytes())
    clean = plan_for(proposed, app)
    impact = next(item for item in clean["file_impacts"] if item["path"] == AUDIT)
    assert impact["state"] == "matches_proposed_output"
    assert flagged(clean) == set()
    edit_file(audit, "comment")
    assert flagged(plan_for(proposed, app)) == {(AUDIT, "replace")}
    refuse_without_writes(app, "occupied destination", lambda: generate(proposed, app))
    refuse_without_writes(
        candidate, "Unsupported managed-file move or removal",
        lambda: plan_for(metadata, candidate),
    )


def test_released_package_only_enrolls_after_harness_success(released_apps, tmp_path, monkeypatch):
    manifest, old = released_apps[PROFILES[0]]
    app = tmp_path / "app"
    shutil.copytree(old, app)
    metadata = build_metadata_project(manifest)
    with monkeypatch.context() as m:
        m.setattr(engine, "run_compatibility_harness", lambda _m, p: HarnessReport(
            output_dir=p, checks=[HarnessCheck(
                name="injected", severity=HarnessCheckSeverity.ERROR, passed=False,
                message="Injected harness",
            )],
        ))
        assert not generate_application(metadata, app, generation_run_id="partial").harness_report.passed
        assert not (app / RECORD).exists()
        assert flagged(plan_for(metadata, app)) == set()
    generate(metadata, app)
    assert (app / RECORD).is_file()


def test_mcp_clean_repeat_and_local_edit_refusal(example, tmp_path, monkeypatch):
    monkeypatch.setenv(ALLOWED_ROOTS_ENV, str(tmp_path))
    app = tmp_path / "app"
    for _ in range(2):
        result = generate_app(str(example), str(app))
        assert result.success and not result.errors
    edit_file(app / POM, "edit")
    before = snapshot(app)
    result = generate_app(str(example), str(app))
    assert not result.success and not result.files_written
    assert "Engine would replace content that differs: pom.xml" in result.errors[0]
    assert snapshot(app) == before
