"""Atomic checkpoint helpers."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


CHECKPOINT_SCHEMA = "campaign55_checkpoint_v1"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write_json(path: Path, obj: Any) -> str:
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    data = json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n"
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    # OneDrive / Windows antivirus can briefly lock the destination
    last_err: Exception | None = None
    for attempt in range(8):
        try:
            os.replace(tmp, path)
            last_err = None
            break
        except PermissionError as e:
            last_err = e
            time.sleep(0.05 * (2 ** attempt))
    if last_err is not None:
        # Fallback: direct write if replace remains locked
        try:
            path.write_text(data, encoding="utf-8", newline="\n")
            if tmp.exists():
                tmp.unlink(missing_ok=True)
        except Exception:
            raise last_err
    return hashlib.sha256(data.encode()).hexdigest()


def write_checkpoint(path: Path, payload: dict) -> str:
    body = {
        "checkpoint_schema_version": CHECKPOINT_SCHEMA,
        **payload,
    }
    return atomic_write_json(path, body)


def load_checkpoint(path: Path) -> dict:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if obj.get("checkpoint_schema_version") != CHECKPOINT_SCHEMA:
        raise ValueError(f"incompatible checkpoint schema: {obj.get('checkpoint_schema_version')}")
    return obj
