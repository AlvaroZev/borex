#!/usr/bin/env python3
"""Offline validator for locally stored tick exports — no MT5 / no network."""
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
    p = argparse.ArgumentParser(description="Validate local tick export files (offline).")
    p.add_argument("--raw-dir", required=True, help="Directory of raw chunk JSON files")
    p.add_argument("--positions-csv", default=None)
    p.add_argument("--out", required=True, help="Output directory for validation reports")
    p.add_argument("--symbol", default=None, help="Limit to one symbol")
    args = p.parse_args(argv)

    from deborex.ticks.validate import validate_tick_store

    raw_dir = Path(args.raw_dir)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    positions = []
    if args.positions_csv:
        with Path(args.positions_csv).open(encoding="utf-8", newline="") as f:
            positions = list(csv.DictReader(f))

    reports = []
    for path in sorted(raw_dir.glob("*.json")):
        if path.name.upper().startswith("EXPORT") or "MANIFEST" in path.name.upper():
            continue
        # infer symbol from payload or filename
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            sym = doc.get("symbol") or path.name.split("_")[0]
        except (json.JSONDecodeError, OSError):
            sym = path.name.split("_")[0]
        if args.symbol and sym.upper() != args.symbol.upper():
            continue
        # Write a temporary combined? Validate each chunk file
        rep = validate_tick_store(path, symbol=sym, positions=positions)
        reports.append(rep.to_dict())

    (out / "TICK_VALIDATION_REPORT.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
    # summary CSV
    keys = [
        "symbol",
        "source_path",
        "n_raw",
        "n_normalized_complete",
        "n_duplicates_exact",
        "n_out_of_order",
        "n_crossed",
        "status",
        "time_min",
        "time_max",
        "max_gap_seconds",
    ]
    with (out / "TICK_VALIDATION_SUMMARY.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for r in reports:
            w.writerow(r)
    print(f"Validated {len(reports)} files → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
