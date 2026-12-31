from __future__ import annotations

import tomllib
from importlib import metadata as importlib_metadata
from pathlib import Path

import pytest

from appbuilder.generation import schema_baseline


def test_engine_version_prefers_installed_distribution_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    def installed_version(name: str) -> str:
        assert name == "appbuilder"
        return "9.8.7"

    monkeypatch.setattr(importlib_metadata, "version", installed_version)

    assert schema_baseline._engine_version() == "9.8.7"


def test_engine_version_falls_back_to_source_pyproject(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing_distribution(name: str) -> str:
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib_metadata, "version", missing_distribution)
    repo_root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))

    assert schema_baseline._engine_version() == project["project"]["version"]
