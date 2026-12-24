#!/usr/bin/env python3
"""Generate Iter5 offline artifacts (no MT5)."""
from __future__ import annotations

import csv
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from deborex import ENGINE_VERSION  # noqa: E402
from deborex.ticks.evidence_pack import create_evidence_pack_skeleton  # noqa: E402
from deborex.ticks.export_core import plan_chunks  # noqa: E402
from deborex.ticks.intervals import build_interval_plan  # noqa: E402
from deborex.timeutil import to_iso  # noqa: E402
import pandas as pd  # noqa: E402

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else None
if OUT is None:
    raise SystemExit("usage: _gen_iter5_artifacts.py <out_dir>")

IMPORTS = ROOT / "data" / "imports" / "report_53074439"
REPO = ROOT.parents[1]
OPEN_B = (
    REPO
    / "data"
    / "runs"
    / "research"
    / "broker_simulator_fidelity_iter2_20261010_035839"
    / "OPEN_POSITIONS_AT_BOUNDARY.csv"
)
ITER4 = REPO / "data" / "runs" / "research" / "broker_simulator_iter4_20261010_063632"


def sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    plan = build_interval_plan(
        IMPORTS / "positions_from_cutoff.csv",
        open_boundary_csv=OPEN_B if OPEN_B.is_file() else None,
        pad_seconds=60,
        floor_start_utc="2026-10-05T00:00:00Z",
        ceil_end_utc="2026-10-10T00:00:00Z",
    )
    sym_dicts = [
        {"symbol": s.symbol, "start_utc": s.start_utc, "end_utc": s.end_utc} for s in plan.symbols
    ]
    chunks = plan_chunks(sym_dicts)

    with (OUT / "TICK_EXPORT_INTERVALS.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "symbol",
                "start_utc",
                "end_utc",
                "n_closed_positions",
                "n_open_boundary",
                "censored_open_at_boundary",
                "n_day_chunks",
            ],
        )
        w.writeheader()
        for s in plan.symbols:
            nch = sum(1 for c in chunks if c.symbol == s.symbol)
            w.writerow(
                {
                    "symbol": s.symbol,
                    "start_utc": s.start_utc,
                    "end_utc": s.end_utc,
                    "n_closed_positions": s.n_closed_positions,
                    "n_open_boundary": s.n_open_boundary,
                    "censored_open_at_boundary": s.censored_open_at_boundary,
                    "n_day_chunks": nch,
                }
            )

    preflight = {
        "generated_utc": to_iso(pd.Timestamp.now(tz="UTC")),
        "export_executed": False,
        "mt5_initialized": False,
        "network_used": False,
        "engine_version": ENGINE_VERSION,
        "intended_period_utc": ["2026-10-05T00:00:00Z", "2026-10-10T00:00:00Z"],
        "cohort_source": {
            "positions_csv": str(IMPORTS / "positions_from_cutoff.csv"),
            "positions_sha256": sha(IMPORTS / "positions_from_cutoff.csv"),
            "open_boundary_csv": str(OPEN_B) if OPEN_B.is_file() else None,
            "open_boundary_sha256": sha(OPEN_B) if OPEN_B.is_file() else None,
            "n_closed_positions": sum(s.n_closed_positions for s in plan.symbols),
            "n_symbols": len(plan.symbols),
            "n_open_boundary_rows": sum(s.n_open_boundary for s in plan.symbols),
            "parse_summary": str(IMPORTS / "PARSE_SUMMARY.json"),
            "note": "Account identifier is operator-supplied at export time; not embedded in exporter source.",
        },
        "expected_server_at_export": "ICMarketsSC-Demo",
        "expected_login_at_export": "OPERATOR_SUPPLIED_RUNTIME_ONLY",
        "n_planned_chunks": len(chunks),
        "pad_seconds": 60,
        "max_total_bytes_default": 8_000_000_000,
        "max_chunk_ticks_default": 5_000_000,
        "api_operation": "MetaTrader5.copy_ticks_range(..., COPY_TICKS_ALL)",
        "gates": [
            "--confirm-readonly-market-data-export",
            "--expected-server",
            "--expected-login",
            "--start-utc",
            "--end-utc",
            "--positions-csv or --symbols",
            "--dest",
            "--max-total-bytes",
        ],
        "operator_command_template": (
            "python Deborex/broker_simulator/tools/export_historical_ticks.py "
            "--confirm-readonly-market-data-export "
            "--expected-server ICMarketsSC-Demo "
            "--expected-login <RUNTIME_ACCOUNT_LOGIN> "
            "--positions-csv Deborex/broker_simulator/data/imports/report_53074439/positions_from_cutoff.csv "
            "--open-boundary-csv data/runs/research/broker_simulator_fidelity_iter2_20261010_035839/OPEN_POSITIONS_AT_BOUNDARY.csv "
            "--start-utc 2026-10-05T00:00:00Z "
            "--end-utc 2026-10-10T00:00:00Z "
            "--dest data/evidence_packs/icmarkets_sc_demo_ticks_20261005_20261010/quotes "
            "--max-total-bytes 8000000000"
        ),
    }
    (OUT / "TICK_EXPORT_PREFLIGHT.json").write_text(json.dumps(preflight, indent=2), encoding="utf-8")
    (OUT / "TICK_EXPORT_INTERVAL_PLAN.json").write_text(
        json.dumps(
            {
                "interval_plan": plan.to_dict(),
                "n_chunks": len(chunks),
                "chunks": [
                    {
                        "chunk_id": c.chunk_id,
                        "symbol": c.symbol,
                        "start_utc": c.start_utc,
                        "end_utc": c.end_utc,
                    }
                    for c in chunks
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    pack = create_evidence_pack_skeleton(OUT / "evidence_pack_skeleton", pack_id="iter5_prep_skeleton")
    iter4_inv = {}
    if (ITER4 / "LOCAL_EVIDENCE_INVENTORY.json").is_file():
        iter4_inv = json.loads((ITER4 / "LOCAL_EVIDENCE_INVENTORY.json").read_text(encoding="utf-8"))

    inv = {
        "generated_utc": to_iso(pd.Timestamp.now(tz="UTC")),
        "iteration": "iter5",
        "suitable_for_oct5_2026_icmarkets_quote_replay": False,
        "new_local_tick_data_found": False,
        "candidates": iter4_inv.get("candidates", []),
        "missing_for_quote_replay_gate": [
            "ICMarketsSC-Demo bid/ask ticks covering 2026-10-05..2026-10-09 for traded symbols (export pending operator authorization)",
            "measured spread schedule with known price basis",
            "SL/TP modification event log",
            "independent financing rate card",
        ],
        "pipeline_prepared": {
            "exporter": "Deborex/broker_simulator/tools/export_historical_ticks.py",
            "validator": "Deborex/broker_simulator/tools/validate_tick_export.py",
            "import_for_replay": "Deborex/broker_simulator/tools/import_quotes_for_replay.py",
            "evidence_pack_skeleton": str(pack),
        },
    }
    (OUT / "LOCAL_EVIDENCE_INVENTORY.json").write_text(json.dumps(inv, indent=2), encoding="utf-8")
    print("ok", OUT, "symbols", len(plan.symbols), "chunks", len(chunks))


if __name__ == "__main__":
    main()
