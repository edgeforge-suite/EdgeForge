from __future__ import annotations

from importlib import metadata as importlib_metadata
from pathlib import Path

import pytest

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
    monkeypatch.setattr(importlib_metadata, "distribution", lambda name: distribution)

    assert schema_baseline._engine_version() == "9.8.7"


def test_engine_version_prefers_source_over_non_owning_distribution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _use_fake_source_tree(monkeypatch, tmp_path)
    distribution = _FakeDistribution("9.8.7", tmp_path / "other" / "appbuilder")
    monkeypatch.setattr(importlib_metadata, "distribution", lambda name: distribution)

    assert schema_baseline._engine_version() == "5.1.0"


def test_engine_version_prefers_source_over_stale_build_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    package_root = _use_fake_source_tree(monkeypatch, tmp_path)
    distribution = _FakeDistribution("5.0.0", package_root, installed_wheel=False)
    monkeypatch.setattr(importlib_metadata, "distribution", lambda name: distribution)

    assert schema_baseline._engine_version() == "5.1.0"


def test_engine_version_uses_source_when_distribution_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _use_fake_source_tree(monkeypatch, tmp_path)

    def missing_distribution(name: str) -> object:
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "distribution", missing_distribution)

    assert schema_baseline._engine_version() == "5.1.0"


def test_engine_version_ignores_unrelated_project_pyproject(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _use_fake_source_tree(monkeypatch, tmp_path, project_name="host-project", version="1.0.0")

    def missing_distribution(name: str) -> object:
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "distribution", missing_distribution)

    assert schema_baseline._engine_version() == "unknown"
