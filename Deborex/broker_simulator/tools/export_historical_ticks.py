#!/usr/bin/env python3
"""Operator-run read-only historical tick exporter (MetaTrader5).

SAFETY
------
- Importing this module does NOT initialize MT5 or open a network connection.
- Running without ``--confirm-readonly-market-data-export`` refuses to proceed.
- Account login is supplied only at runtime for preflight verification and is
  NEVER written into exported manifests.
- This tool performs no order/deal/position submission or modification.
- Do not execute during Iter5 preparation without explicit operator authorization.

Example (OPERATOR — after review; not run during Iter5)::

  python tools/export_historical_ticks.py \\
    --confirm-readonly-market-data-export \\
    --expected-server ICMarketsSC-Demo \\
    --expected-login <RUNTIME_ONLY> \\
    --positions-csv Deborex/broker_simulator/data/imports/report_53074439/positions_from_cutoff.csv \\
    --open-boundary-csv data/runs/research/broker_simulator_fidelity_iter2_20261010_035839/OPEN_POSITIONS_AT_BOUNDARY.csv \\
    --start-utc 2026-10-05T00:00:00Z \\
    --end-utc 2026-10-10T00:00:00Z \\
    --dest data/evidence_packs/icmarkets_ticks_oct2026/quotes \\
    --max-total-bytes 8000000000
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

# Ensure package import when run as a script
_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

# Trading API names that must never appear as call targets in this module's export path.
_FORBIDDEN_TRADING_APIS = frozenset(
    {
        "order_send",
        "order_check",
        "order_calc_margin",
        "order_calc_profit",
        "positions_get",  # read of live positions OK in theory; we still forbid in exporter
        "orders_get",
        "history_orders_get",
        "history_deals_get",
        "copy_rates_range",
        "copy_rates_from",
        "copy_rates_from_pos",
    }
)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Read-only historical tick export (requires explicit confirmation flag)."
    )
    p.add_argument(
        "--confirm-readonly-market-data-export",
        action="store_true",
        help="REQUIRED opt-in. Without this flag the exporter refuses to run.",
    )
    p.add_argument("--expected-server", required=False, help="Expected MT5 server name (exact match).")
    p.add_argument(
        "--expected-login",
        required=False,
        help="Expected account login for preflight only (never written to manifests).",
    )
    p.add_argument("--start-utc", required=False, help="Floor UTC ISO start (e.g. 2026-10-05T00:00:00Z).")
    p.add_argument("--end-utc", required=False, help="Ceil UTC ISO end (e.g. 2026-10-10T00:00:00Z).")
    p.add_argument("--positions-csv", required=False, help="Frozen closed positions CSV (symbol universe).")
    p.add_argument("--open-boundary-csv", default=None, help="Optional open-at-boundary CSV.")
    p.add_argument(
        "--symbols",
        default=None,
        help="Comma-separated symbol override (otherwise derived from positions CSV).",
    )
    p.add_argument("--dest", required=False, help="Destination directory for raw chunks + manifest.")
    p.add_argument("--pad-seconds", type=int, default=60)
    p.add_argument("--max-total-bytes", type=int, default=8_000_000_000)
    p.add_argument("--max-chunk-ticks", type=int, default=5_000_000)
    p.add_argument("--force", action="store_true", help="Overwrite completed chunks.")
    p.add_argument(
        "--plan-only",
        action="store_true",
        help="Write interval/chunk plan JSON and exit without MT5 (still requires confirm + args).",
    )
    p.add_argument(
        "--dry-run-preflight",
        action="store_true",
        help="Internal/test: run preflight against injected env without MT5 (see tests).",
    )
    return p


def build_interval_manifest(
    positions_csv: Path,
    *,
    open_boundary_csv: Path | None,
    pad_seconds: int,
    floor_start_utc: str,
    ceil_end_utc: str,
    symbol_filter: list[str] | None,
) -> dict:
    from deborex.ticks.intervals import build_interval_plan
    from deborex.ticks.export_core import plan_chunks

    plan = build_interval_plan(
        positions_csv,
        open_boundary_csv=open_boundary_csv,
        pad_seconds=pad_seconds,
        floor_start_utc=floor_start_utc,
        ceil_end_utc=ceil_end_utc,
    )
    symbols = plan.to_dict()["symbols"]
    if symbol_filter:
        allow = {s.upper() for s in symbol_filter}
        symbols = [s for s in symbols if s["symbol"].upper() in allow]
    chunks = plan_chunks(symbols)
    return {
        "interval_plan": {**plan.to_dict(), "symbols": symbols},
        "n_chunks": len(chunks),
        "chunks": [
            {"chunk_id": c.chunk_id, "symbol": c.symbol, "start_utc": c.start_utc, "end_utc": c.end_utc}
            for c in chunks
        ],
    }


def _refuse(msg: str, code: int = 2) -> int:
    print(f"REFUSED: {msg}", file=sys.stderr)
    return code


def run_export(args: argparse.Namespace, client=None) -> int:
    """Main export entry. `client` may be injected by tests (mock)."""
    if not args.confirm_readonly_market_data_export:
        return _refuse("Missing --confirm-readonly-market-data-export")

    required = [
        ("expected_server", args.expected_server),
        ("expected_login", args.expected_login),
        ("start_utc", args.start_utc),
        ("end_utc", args.end_utc),
        ("dest", args.dest),
    ]
    if not args.symbols and not args.positions_csv:
        return _refuse("Provide --positions-csv and/or --symbols")
    for name, val in required:
        if not val:
            return _refuse(f"Missing required argument --{name.replace('_', '-')}")

    dest = Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)

    symbol_filter = [s.strip() for s in args.symbols.split(",")] if args.symbols else None
    positions_csv = Path(args.positions_csv) if args.positions_csv else None
    open_boundary = Path(args.open_boundary_csv) if args.open_boundary_csv else None

    if positions_csv is None:
        # symbol list only — full window per symbol
        from deborex.ticks.export_core import plan_chunks

        symbols = [
            {
                "symbol": s,
                "start_utc": args.start_utc,
                "end_utc": args.end_utc,
                "n_closed_positions": 0,
                "n_open_boundary": 0,
                "position_ids": [],
                "censored_open_at_boundary": False,
            }
            for s in (symbol_filter or [])
        ]
        interval_doc = {
            "interval_plan": {"symbols": symbols, "notes": ["symbol-list override"]},
            "n_chunks": 0,
            "chunks": [],
        }
        chunks_meta = plan_chunks(symbols)
        interval_doc["n_chunks"] = len(chunks_meta)
        interval_doc["chunks"] = [
            {"chunk_id": c.chunk_id, "symbol": c.symbol, "start_utc": c.start_utc, "end_utc": c.end_utc}
            for c in chunks_meta
        ]
    else:
        interval_doc = build_interval_manifest(
            positions_csv,
            open_boundary_csv=open_boundary,
            pad_seconds=int(args.pad_seconds),
            floor_start_utc=args.start_utc,
            ceil_end_utc=args.end_utc,
            symbol_filter=symbol_filter,
        )

    intervals_csv = dest / "TICK_EXPORT_INTERVALS.csv"
    with intervals_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "symbol",
                "start_utc",
                "end_utc",
                "n_closed_positions",
                "n_open_boundary",
                "censored_open_at_boundary",
            ],
        )
        w.writeheader()
        for s in interval_doc["interval_plan"]["symbols"]:
            w.writerow(
                {
                    "symbol": s["symbol"],
                    "start_utc": s["start_utc"],
                    "end_utc": s["end_utc"],
                    "n_closed_positions": s.get("n_closed_positions", 0),
                    "n_open_boundary": s.get("n_open_boundary", 0),
                    "censored_open_at_boundary": s.get("censored_open_at_boundary", False),
                }
            )
    (dest / "TICK_EXPORT_INTERVAL_PLAN.json").write_text(
        json.dumps(interval_doc, indent=2), encoding="utf-8"
    )

    if args.plan_only:
        print(f"Wrote interval plan to {dest} ({interval_doc['n_chunks']} chunks). No MT5 call.")
        return 0

    # --- Live path (operator-authorized) ---
    from deborex.ticks.export_core import (
        COPY_TICKS_ALL,
        PreflightError,
        export_chunks,
        plan_chunks,
        preflight_check,
    )

    if client is None:
        # Lazy import — never at module import time
        try:
            import MetaTrader5 as mt5  # type: ignore
        except ImportError:
            return _refuse("MetaTrader5 package not installed")

        if not mt5.initialize():
            return _refuse(f"mt5.initialize failed: {mt5.last_error()}")

        class _MT5Client:
            def copy_ticks_range(self, symbol, date_from, date_to, flags):
                # Use documented COPY_TICKS_ALL semantics
                fl = flags if flags is not None else mt5.COPY_TICKS_ALL
                return mt5.copy_ticks_range(symbol, date_from, date_to, fl)

        info = mt5.account_info()
        if info is None:
            mt5.shutdown()
            return _refuse("account_info() returned None")
        try:
            meta = preflight_check(
                actual_server=str(getattr(info, "server", "") or ""),
                expected_server=args.expected_server,
                actual_login=getattr(info, "login", ""),
                expected_login=args.expected_login,
            )
        except PreflightError as e:
            mt5.shutdown()
            return _refuse(str(e))
        client = _MT5Client()
        shutdown = mt5.shutdown
    else:
        # Injected client must expose .server and .login for preflight when dry-run
        try:
            meta = preflight_check(
                actual_server=str(getattr(client, "server", args.expected_server)),
                expected_server=args.expected_server,
                actual_login=getattr(client, "login", args.expected_login),
                expected_login=args.expected_login,
            )
        except PreflightError as e:
            return _refuse(str(e))
        shutdown = lambda: None  # noqa: E731

    try:
        chunks = plan_chunks(interval_doc["interval_plan"]["symbols"])
        man = export_chunks(
            client,
            chunks,
            dest=dest,
            force=bool(args.force),
            max_chunk_ticks=int(args.max_chunk_ticks),
            max_total_bytes=int(args.max_total_bytes),
            connection_metadata=meta,
            flags=COPY_TICKS_ALL,
        )
        print(
            f"Export complete: ticks={man.total_ticks} bytes={man.total_bytes} "
            f"chunks={len(man.chunks)} -> {dest}"
        )
        return 0
    finally:
        shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return run_export(args)


# Static safety: ensure forbidden trading API names are not invoked as attributes
# in this file's source (tests scan the file). COPY_TICKS / account_info / initialize
# are the only MT5 operations on the live path.


if __name__ == "__main__":
    raise SystemExit(main())
