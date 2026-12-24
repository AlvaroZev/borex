"""Validate generated Markdown/text for unexpected ASCII control characters."""
from __future__ import annotations

from pathlib import Path
from typing import Iterable


# Permit ordinary newline (10) and tab (9). Reject BEL (7), NUL, and other C0 controls.
_ALLOWED_CONTROLS = {9, 10, 13}  # tab, LF, CR


def unexpected_control_chars(text: str) -> list[dict]:
    hits = []
    for i, ch in enumerate(text):
        o = ord(ch)
        if o < 32 and o not in _ALLOWED_CONTROLS:
            hits.append({"index": i, "ord": o, "repr": repr(ch)})
        elif o == 127:
            hits.append({"index": i, "ord": o, "repr": repr(ch)})
    return hits


def validate_text_file(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    return unexpected_control_chars(text)


def validate_paths(paths: Iterable[Path]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for p in paths:
        hits = validate_text_file(Path(p))
        if hits:
            out[str(p)] = hits
    return out
