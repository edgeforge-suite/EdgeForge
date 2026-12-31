from __future__ import annotations

import tomllib
from importlib import metadata as importlib_metadata
from pathlib import Path

import pytest

from appbuilder.generation import schema_baseline


def _source_version() -> str:
    repo_root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    return project["project"]["version"]


def test_engine_version_prefers_source_pyproject_over_distribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def installed_version(name: str) -> str:
        assert name == "appbuilder"
        return "9.8.7"

    monkeypatch.setattr(importlib_metadata, "version", installed_version)

    assert schema_baseline._engine_version() == _source_version()


def test_engine_version_uses_distribution_when_pyproject_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable(self: Path, *args: object, **kwargs: object) -> str:
        raise OSError("pyproject unavailable")

    def installed_version(name: str) -> str:
        assert name == "appbuilder"
        return "9.8.7"

    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setattr(importlib_metadata, "version", installed_version)

    assert schema_baseline._engine_version() == "9.8.7"


def test_engine_version_is_unknown_without_source_or_distribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable(self: Path, *args: object, **kwargs: object) -> str:
        raise OSError("pyproject unavailable")

    def missing_distribution(name: str) -> str:
        raise importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setattr(importlib_metadata, "version", missing_distribution)

    assert schema_baseline._engine_version() == "unknown"
