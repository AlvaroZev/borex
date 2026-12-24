"""Configuration loading, canonicalization, and hashing."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Optional


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)


def config_hash(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def load_config_file(path: Path | str) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"strategy config not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"strategy config must be a JSON object: {p}")
    return data


def resolve_strategy_config(
    strategy_id: str,
    raw: Optional[Mapping[str, Any]],
    *,
    defaults: Optional[Mapping[str, Any]] = None,
    require_nonempty: bool = False,
    config_path: Optional[str] = None,
) -> dict[str, Any]:
    """Return the configuration that will actually execute.

    ``raw`` is caller-supplied. ``defaults`` are strategy-owned defaults merged
    underneath (raw wins). The result is deep-copied and suitable for hashing.
    """
    if raw is None:
        raw = {}
    if require_nonempty and not raw and defaults is None:
        raise ValueError(
            f"strategy {strategy_id!r} requires a configuration; received empty {{}} "
            f"(config_path={config_path!r})"
        )
    merged: dict[str, Any] = {}
    if defaults:
        merged = copy.deepcopy(dict(defaults))
    for key, value in dict(raw).items():
        merged[key] = copy.deepcopy(value)
    return merged
