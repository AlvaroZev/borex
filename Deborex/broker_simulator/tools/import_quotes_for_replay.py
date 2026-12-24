#!/usr/bin/env python3
"""Normalize exported raw ticks → QuoteProvider CSV for QUOTE_REPLAY (offline).

Rejects incomplete coverage without silently falling back to OHLC.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Import raw tick export into quotes CSV for QUOTE_REPLAY.")
    p.add_argument("--raw-dir", required=True)
    p.add_argument("--out-csv", required=True)
    p.add_argument("--allow-reconstructed", action="store_true", default=True)
    p.add_argument("--no-reconstructed", action="store_true")
    p.add_argument("--require-complete-positions-csv", default=None)
    p.add_argument("--manifest-out", default=None)
    args = p.parse_args(argv)

    from deborex.ticks.export_core import sha256_file
    from deborex.ticks.normalize import normalize_raw_ticks, normalized_to_dicts
    from deborex.ticks.validate import validate_tick_store

    allow_recon = not args.no_reconstructed
    raw_dir = Path(args.raw_dir)
    all_provider_rows = []
    per_file = []
    for path in sorted(raw_dir.glob("*.json")):
        if "MANIFEST" in path.name.upper() or path.name.startswith("TICK_EXPORT"):
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        sym = doc.get("symbol") or "UNKNOWN"
        ticks = doc.get("ticks") or []
        # stamp provenance on each tick
        for t in ticks:
            t.setdefault("symbol", sym)
        ds_hash = sha256_file(path)
        norm = normalize_raw_ticks(
            ticks,
            symbol=sym,
            source_id=f"export:{path.name}",
            allow_stateful_reconstruction=allow_recon,
            dataset_version="tick_export_v1",
            dataset_hash=ds_hash,
        )
        n_complete = 0
        for nq in norm:
            row = nq.to_quote_provider_row()
            if row:
                all_provider_rows.append(row)
                n_complete += 1
        val = validate_tick_store(path, symbol=sym)
        per_file.append(
            {
                "path": str(path),
                "sha256": ds_hash,
                "symbol": sym,
                "n_raw": len(ticks),
                "n_provider_rows": n_complete,
                "validation_status": val.status,
            }
        )

    out_csv = Path(args.out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if not all_provider_rows:
        out_csv.write_text("", encoding="utf-8")
        print("WARNING: no complete bid/ask rows — QUOTE_REPLAY will reject fills", file=sys.stderr)
    else:
        keys = list(all_provider_rows[0].keys())
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=keys)
            w.writeheader()
            w.writerows(all_provider_rows)

    # Optional position coverage gate
    coverage_ok = True
    if args.require_complete_positions_csv:
        with Path(args.require_complete_positions_csv).open(encoding="utf-8", newline="") as f:
            positions = list(csv.DictReader(f))
        # re-validate combined? per-symbol files already done; aggregate check
        for path in sorted(raw_dir.glob("*.json")):
            if "MANIFEST" in path.name.upper():
                continue
            doc = json.loads(path.read_text(encoding="utf-8"))
            sym = doc.get("symbol") or "UNKNOWN"
            val = validate_tick_store(path, symbol=sym, positions=positions)
            if val.status in ("INSUFFICIENT", "INSUFFICIENT_FOR_POSITIONS"):
                coverage_ok = False

    man = {
        "n_provider_rows": len(all_provider_rows),
        "files": per_file,
        "out_csv": str(out_csv),
        "coverage_ok_for_positions": coverage_ok if args.require_complete_positions_csv else None,
        "notes": [
            "Incomplete/missing quote intervals cause QUOTE_REPLAY rejects — no OHLC fallback.",
            "Do not claim historical fidelity from synthetic fixtures.",
        ],
    }
    if args.manifest_out:
        Path(args.manifest_out).write_text(json.dumps(man, indent=2), encoding="utf-8")
    print(json.dumps({"n_provider_rows": len(all_provider_rows), "coverage_ok": coverage_ok}, indent=2))
    return 0 if (coverage_ok or not args.require_complete_positions_csv) else 3


if __name__ == "__main__":
    raise SystemExit(main())
