"""Deterministic source-tree provenance for acceptance runs.

Hashes only the simulator source, tests, project manifests, and explicit builder
scripts. Does not walk historical market-data files.
"""
from __future__ import annotations

import hashlib
import json
import platform
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Optional


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _role_for(rel: str) -> str:
    norm = rel.replace("\\", "/")
    if norm.endswith("pyproject.toml") or norm.endswith("requirements.txt") or "requirements" in Path(norm).name:
        return "dependency_manifest"
    if "/tests/" in f"/{norm}" or norm.startswith("tests/"):
        return "test"
    if norm.endswith(".py"):
        return "runtime_source"
    return "configuration"


def iter_acceptance_files(simulator_root: Path) -> list[tuple[Path, str]]:
    """Files that define the acceptance code under a broker_simulator root."""
    root = simulator_root.resolve()
    found: list[tuple[Path, str]] = []
    src = root / "src"
    tests = root / "tests"
    if src.is_dir():
        for p in sorted(src.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            found.append((p, "runtime_source"))
    if tests.is_dir():
        for p in sorted(tests.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            found.append((p, "test"))
    for name in ("pyproject.toml", "setup.cfg", "setup.py", "requirements.txt", "requirements-dev.txt"):
        p = root / name
        if p.is_file():
            found.append((p, _role_for(name)))
    return found


def source_tree_fingerprint(records: list[dict[str, Any]]) -> str:
    payload = [
        {
            "path": r["path"],
            "sha256": r["sha256"],
            "size": r["size"],
            "role": r["role"],
        }
        for r in sorted(records, key=lambda x: x["path"])
    ]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def build_source_tree_manifest(
    simulator_root: Path,
    *,
    repo_root: Optional[Path] = None,
    extra_files: Optional[list[tuple[Path, str]]] = None,
) -> dict[str, Any]:
    repo = (repo_root or simulator_root).resolve()
    sim = simulator_root.resolve()
    records = []
    for path, role in iter_acceptance_files(sim):
        rel = path.resolve().relative_to(repo).as_posix()
        records.append(
            {
                "path": rel,
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
                "role": role,
            }
        )
    for path, role in extra_files or []:
        path = path.resolve()
        rel = path.relative_to(repo).as_posix() if path.is_relative_to(repo) else path.as_posix()
        records.append(
            {
                "path": rel,
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
                "role": role,
            }
        )
    records = sorted(records, key=lambda r: (r["path"], r["role"]))
    # Drop duplicate paths keeping the first role after sort (stable).
    deduped: list[dict[str, Any]] = []
    seen = set()
    for r in records:
        if r["path"] in seen:
            continue
        seen.add(r["path"])
        deduped.append(r)
    packages = {}
    for name in ("pandas", "pyarrow", "pydantic", "pytest"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    return {
        "records": deduped,
        "file_count": len(deduped),
        "source_tree_fingerprint": source_tree_fingerprint(deduped),
        "python_version": sys.version,
        "platform": platform.platform(),
        "package_versions": packages,
        "historical_quote_dataset_hashed": False,
    }
