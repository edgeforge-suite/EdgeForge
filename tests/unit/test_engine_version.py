from __future__ import annotations

import os
from importlib import metadata as importlib_metadata
from pathlib import Path

import pytest

import appbuilder
from appbuilder.generation import schema_baseline


class _FakeDistribution:
    def __init__(self, version: str, package_root: Path, *, installed_wheel: bool = True) -> None:
        self.version = version
        self.package_root = package_root
        self.installed_wheel = installed_wheel

    def locate_file(self, path: str) -> Path:
        assert path == "appbuilder"
        return self.package_root

    def read_text(self, path: str) -> str | None:
        assert path == "WHEEL"
        return "Wheel-Version: 1.0\n" if self.installed_wheel else None


def _patch_distributions(
    monkeypatch: pytest.MonkeyPatch,
    distributions: list[_FakeDistribution],
) -> None:
    monkeypatch.setattr(
        importlib_metadata,
        "distributions",
        lambda *args, **kwargs: iter(distributions),
    )


def _use_fake_source_tree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    project_name: str = "appbuilder",
    version: str = "5.1.0",
) -> Path:
    source_root = tmp_path / "source"
    package_root = source_root / "appbuilder"
    generation_dir = package_root / "generation"
    generation_dir.mkdir(parents=True)
    module_file = generation_dir / "schema_baseline.py"
    module_file.write_text("", encoding="utf-8")
    (source_root / "pyproject.toml").write_text(
        f'[project]\nname = "{project_name}"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(schema_baseline, "__file__", str(module_file))
    return package_root


def test_engine_version_uses_metadata_for_owning_distribution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    package_root = _use_fake_source_tree(monkeypatch, tmp_path)
    distribution = _FakeDistribution("9.8.7", package_root)
    _patch_distributions(monkeypatch, [distribution])

    assert schema_baseline._engine_version() == "9.8.7"


def test_engine_version_prefers_source_over_non_owning_distribution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _use_fake_source_tree(monkeypatch, tmp_path)
    distribution = _FakeDistribution("9.8.7", tmp_path / "other" / "appbuilder")
    _patch_distributions(monkeypatch, [distribution])

    assert schema_baseline._engine_version() == "5.1.0"


def test_engine_version_prefers_source_over_stale_build_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    package_root = _use_fake_source_tree(monkeypatch, tmp_path)
    distribution = _FakeDistribution("5.0.0", package_root, installed_wheel=False)
    _patch_distributions(monkeypatch, [distribution])

    assert schema_baseline._engine_version() == "5.1.0"


def test_engine_version_selects_running_version_when_old_metadata_is_found_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    package_root = _use_fake_source_tree(monkeypatch, tmp_path, version="5.2.0")
    running_version = "5.1.0"
    monkeypatch.setattr(appbuilder, "__version__", running_version)
    old_distribution = _FakeDistribution("5.0.0", package_root)
    running_distribution = _FakeDistribution(running_version, package_root)
    _patch_distributions(monkeypatch, [old_distribution, running_distribution])

    assert schema_baseline._engine_version() == running_version


def test_engine_version_selects_running_version_with_metadata_dirs_old_found_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    target = tmp_path / "target"
    package_root = target / "appbuilder"
    generation_dir = package_root / "generation"
    generation_dir.mkdir(parents=True)
    module_file = generation_dir / "schema_baseline.py"
    module_file.write_text("", encoding="utf-8")
    (target / "pyproject.toml").write_text(
        '[project]\nname = "appbuilder"\nversion = "5.2.0"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(schema_baseline, "__file__", str(module_file))
    running_version = "5.1.0"
    monkeypatch.setattr(appbuilder, "__version__", running_version)

    for version in ("5.0.0", running_version):
        dist_info = target / f"appbuilder-{version}.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: appbuilder\nVersion: {version}\n",
            encoding="utf-8",
        )
        (dist_info / "WHEEL").write_text("Wheel-Version: 1.0\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(target))
    real_listdir = os.listdir

    def old_metadata_first(path: object) -> list[str]:
        entries = list(real_listdir(path))
        if Path(path) == target:
            entries.sort(
                key=lambda entry: {
                    "appbuilder-5.0.0.dist-info": 0,
                    "appbuilder-5.1.0.dist-info": 1,
                }.get(entry, 2)
            )
        return entries

    monkeypatch.setattr(os, "listdir", old_metadata_first)

    owning_versions = [
        distribution.version
        for distribution in importlib_metadata.distributions(name="appbuilder")
        if Path(distribution.locate_file("appbuilder")).resolve() == package_root.resolve()
    ]
    assert owning_versions[:2] == ["5.0.0", running_version]
    assert schema_baseline._engine_version() == running_version


def test_engine_version_uses_source_when_distribution_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _use_fake_source_tree(monkeypatch, tmp_path)

    _patch_distributions(monkeypatch, [])

    assert schema_baseline._engine_version() == "5.1.0"


def test_engine_version_ignores_unrelated_project_pyproject(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _use_fake_source_tree(monkeypatch, tmp_path, project_name="host-project", version="1.0.0")

    _patch_distributions(monkeypatch, [])

    assert schema_baseline._engine_version() == "unknown"
