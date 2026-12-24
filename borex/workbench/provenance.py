"""Per-run strategy source fingerprints (dirty-tree aware)."""
from __future__ import annotations

import hashlib
import inspect
from pathlib import Path
from typing import Any, Iterable

from borex.workbench.config import config_hash


WORKBENCH_ROOT = Path(__file__).resolve().parent
REPO_ROOT = WORKBENCH_ROOT.parent.parent


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def iter_workbench_modules() -> list[Path]:
    return sorted(p for p in WORKBENCH_ROOT.rglob("*.py") if "__pycache__" not in p.parts)


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT)).replace("\\", "/")
    except Exception:
        return str(path.resolve())


def strategy_source_fingerprint(extra_files: Iterable[Path] | None = None) -> dict:
    """Framework fingerprint (shared Workbench modules + optional extras)."""
    files = list(iter_workbench_modules())
    for path in extra_files or []:
        path = Path(path)
        if path.is_file() and path not in files:
            files.append(path)
    records = []
    for path in sorted(files, key=lambda p: str(p)):
        records.append({"path": _rel(path), "sha256": sha256_file(path), "size": path.stat().st_size})
    return {
        "strategy_source_fingerprint": config_hash(records),
        "fingerprint_scope": "workbench_framework",
        "files": records,
        "note": "Framework fingerprint only. Use strategy_implementation_fingerprint for the loaded strategy code.",
    }


def _module_file(obj: Any) -> Path | None:
    try:
        mod = inspect.getmodule(obj)
        if mod is None or not getattr(mod, "__file__", None):
            return None
        return Path(mod.__file__).resolve()
    except Exception:
        return None


def strategy_implementation_fingerprint(plugin: Any, *, extra_files: Iterable[Path] | None = None) -> dict:
    """Fingerprint the actual loaded strategy implementation and local dependencies.

    Distinct from the shared Workbench framework fingerprint.
    """
    files: list[Path] = []
    notes: list[str] = []
    wrapper_cls = plugin if isinstance(plugin, type) else plugin.__class__
    # Prefer inner strategy class when wrapped by LegacyOnBarAdapter.
    inner = getattr(plugin, "inner", None)
    impl_cls = type(inner) if inner is not None else wrapper_cls
    primary = _module_file(impl_cls)
    if primary and primary.is_file():
        files.append(primary)
    else:
        notes.append("primary_implementation_module_unresolved")

    if inner is not None:
        for base in type(inner).__mro__[1:8]:
            bf = _module_file(base)
            if bf and bf.is_file() and "site-packages" not in str(bf):
                files.append(bf)
        adapter_file = _module_file(wrapper_cls)
        if adapter_file and adapter_file.is_file():
            files.append(adapter_file)
        notes.append("legacy_on_bar_adapter_wrapper")
    else:
        # Include direct bases for custom strategies.
        for base in wrapper_cls.__mro__[1:4]:
            bf = _module_file(base)
            if bf and bf.is_file() and "site-packages" not in str(bf) and "typing" not in str(bf):
                files.append(bf)

    for path in extra_files or []:
        path = Path(path)
        if path.is_file():
            files.append(path.resolve())

    uniq: list[Path] = []
    seen: set[str] = set()
    for f in files:
        key = str(f)
        if key not in seen:
            seen.add(key)
            uniq.append(f)

    records = [{"path": _rel(p), "sha256": sha256_file(p), "size": p.stat().st_size} for p in sorted(uniq, key=str)]
    incomplete = not records or any("unresolved" in n for n in notes)
    return {
        "strategy_implementation_fingerprint": config_hash(records) if records else None,
        "fingerprint_scope": "strategy_implementation",
        "strategy_id": getattr(plugin, "strategy_id", None),
        "strategy_version": getattr(plugin, "strategy_version", None),
        "implementation_class": f"{impl_cls.__module__}.{impl_cls.__qualname__}",
        "wrapper_class": f"{wrapper_cls.__module__}.{wrapper_cls.__qualname__}",
        "files": records,
        "notes": notes,
        "provenance_complete": not incomplete,
        "workbench_framework_fingerprint": strategy_source_fingerprint()["strategy_source_fingerprint"],
    }
