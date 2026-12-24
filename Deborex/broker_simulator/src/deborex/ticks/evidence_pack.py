"""Local evidence-pack layout for quotes / spreads / SLTP / financing / metadata."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from deborex.timeutil import to_iso
import pandas as pd


EVIDENCE_PACK_DIRS = (
    "quotes",
    "spreads",
    "sltp_modifications",
    "financing",
    "metadata",
)


@dataclass
class EvidenceItemManifest:
    kind: str
    source: str
    collection_window_start_utc: Optional[str]
    collection_window_end_utc: Optional[str]
    symbols: list[str] = field(default_factory=list)
    timestamp_convention: str = "UTC"
    price_basis: str = "unknown"
    sha256: Optional[str] = None
    path: Optional[str] = None
    notes: list[str] = field(default_factory=list)
    # Forbidden: trade-specific outcome overrides
    allows_trade_outcome_overrides: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


def create_evidence_pack_skeleton(
    root: Path,
    *,
    pack_id: str,
    notes: Optional[list[str]] = None,
) -> Path:
    """Create independent directories and a pack-level MANIFEST.json."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for d in EVIDENCE_PACK_DIRS:
        (root / d).mkdir(parents=True, exist_ok=True)
        readme = root / d / "README.md"
        if not readme.is_file():
            readme.write_text(_readme_for(d), encoding="utf-8")
    man = {
        "schema_version": "1.0.0",
        "pack_id": pack_id,
        "created_utc": to_iso(pd.Timestamp.now(tz="UTC")),
        "directories": list(EVIDENCE_PACK_DIRS),
        "items": [],
        "rules": [
            "No trade-specific outcome overrides.",
            "SL/TP modification log must use actual modification event times — not open-time reconstruction from final position state.",
            "Financing must be an independently evidenced rate schedule — not realized per-position swap from the validation cohort.",
            "Quotes must retain observed vs reconstructed provenance.",
        ],
        "notes": notes
        or [
            "Skeleton only — populate after authorized export / independent collection.",
        ],
    }
    (root / "MANIFEST.json").write_text(json.dumps(man, indent=2), encoding="utf-8")
    return root


def register_item(root: Path, item: EvidenceItemManifest) -> None:
    path = Path(root) / "MANIFEST.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    if item.allows_trade_outcome_overrides:
        raise ValueError("Trade-specific outcome overrides are forbidden in evidence packs")
    doc.setdefault("items", []).append(item.to_dict())
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _readme_for(kind: str) -> str:
    texts = {
        "quotes": (
            "# quotes/\n\nRaw and normalized bid/ask tick exports.\n"
            "Require source, collection window, symbols, UTC timestamps, price-side provenance, hashes.\n"
        ),
        "spreads": (
            "# spreads/\n\nMeasured spread observations (not fitted from cohort P&L).\n"
            "Declare sampling frequency and price basis.\n"
        ),
        "sltp_modifications": (
            "# sltp_modifications/\n\nActual modification event times and requested/accepted levels.\n"
            "Do not reconstruct a modification at open from the final Positions SL/TP.\n"
        ),
        "financing": (
            "# financing/\n\nIndependent rate schedule (usd_per_lot_per_night or equivalent).\n"
            "Do not substitute realized cohort swap amounts as a predictive model.\n"
        ),
        "metadata": (
            "# metadata/\n\nPack-level provenance, server verification results (no raw account ids), "
            "interval manifests, hashes.\n"
        ),
    }
    return texts.get(kind, f"# {kind}/\n")
