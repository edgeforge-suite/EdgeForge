"""Parse retained generation evidence without discarding contradictory keys."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .package_fs import package_fs


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate key in durable generation evidence: {key}")
        value[key] = item
    return value


def load_durable_json(path: Path, *, package: Path | None = None) -> Any:
    return json.loads(package_fs(path, root=package).read_text(path), object_pairs_hook=_unique_object)
