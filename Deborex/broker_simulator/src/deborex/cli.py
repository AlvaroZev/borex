#!/usr/bin/env python3
"""Deborex CLI — inventory, replay, reconcile (offline)."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from deborex import ENGINE_VERSION
from deborex.comparison import (
    compare_scenarios,
    default_scenario_suite,
    run_scenario,
    write_comparison_report,
)
from deborex.engine import BrokerEngine
from deborex.intents_from_report import intents_from_orders_csv
from deborex.marketdata import MarketDataService
from deborex.profile import default_icmarkets_demo_profile
from deborex.reconcile import (
    load_actual_positions_csv,
    match_trades,
    metrics,
    write_csv,
)
from deborex.schemas import IntentType, OrderIntent
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    StressConfig,
    stress_preset,
    validate_adversity_mode,
)
from deborex.timeutil import mt5_export_to_iso, parse_ts, to_iso


ROOT = Path(__file__).resolve().parents[2]  # broker_simulator/


def cmd_inventory(args: argparse.Namespace) -> int:
    mds = MarketDataService(cache_root=Path(args.cache_root))
    rows = mds.discover()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    mds.write_inventory(out / "DATA_INVENTORY.json")
    # coverage vs oct5
    cov = {
        "cache_root": str(args.cache_root),
        "n_entries": len(rows),
        "n_1m": sum(1 for r in rows if r.get("interval") == "1m" and "error" not in r),
        "n_1h": sum(1 for r in rows if r.get("interval") == "1h" and "error" not in r),
        "max_1m": max((r.get("max") or "") for r in rows if r.get("interval") == "1m"),
        "max_1h": max((r.get("max") or "") for r in rows if r.get("interval") == "1h"),
        "covers_2026_10_05": any(
            (r.get("max") or "") >= "2026-10-05" for r in rows if r.get("interval") == "1m"
        ),
    }
    (out / "COVERAGE_REPORT.json").write_text(json.dumps(cov, indent=2), encoding="utf-8")
    print(json.dumps(cov, indent=2))
    return 0


def _apply_position_sltp(engine: BrokerEngine, positions_csv: Path) -> None:
    """After opens, align SL/TP to final observed position levels (modifications)."""
    import csv

    with positions_csv.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            pid = str(r["position_id"])
            if pid not in engine.positions:
                continue
            sl = r.get("sl") or None
            tp = r.get("tp") or None
            intent = OrderIntent(
                event_id=f"mod_{pid}",
                idempotency_key=f"mod_{pid}",
                session_id=engine.session_id,
                account_id=engine.account_id,
                symbol=r["symbol"],
                event_type=IntentType.MODIFY_SL_TP,
                event_time=mt5_export_to_iso(r["open_time"]),
                position_id=pid,
                stop_loss=float(sl) if sl not in (None, "") else None,
                take_profit=float(tp) if tp not in (None, "") else None,
            )
            engine.submit_intent(intent)


def cmd_replay(args: argparse.Namespace) -> int:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out = Path(args.out) / f"broker_simulator_{run_id}"
    out.mkdir(parents=True, exist_ok=True)

    profile = default_icmarkets_demo_profile()
    exec_mode = getattr(args, "execution_mode", None) or "LEGACY_BAR_RECONCILIATION"
    profile.execution_mode = exec_mode
    profile.save(out / "BROKER_PROFILE.json")

    mds = MarketDataService(cache_root=Path(args.cache_root), price_basis=profile.bar_price_basis)
    inv = mds.discover()
    mds.write_inventory(out / "DATA_INVENTORY.json")

    deals_csv = Path(args.deals_csv) if getattr(args, "deals_csv", None) else None
    positions_path = Path(args.positions_csv) if args.positions_csv else None
    intents = intents_from_orders_csv(
        Path(args.orders_csv),
        session_id=run_id,
        account_id=args.account_id,
        deals_csv=deals_csv,
        positions_csv=positions_path,
    )
    quotes = None
    if exec_mode == "QUOTE_REPLAY":
        from deborex.quotes import QuoteProvider

        quotes = QuoteProvider()
        qpath = getattr(args, "quotes_csv", None)
        if qpath:
            quotes.load_csv(Path(qpath), mark_synthetic=bool(getattr(args, "quotes_synthetic", False)))
    adversity = validate_adversity_mode(getattr(args, "adversity_mode", None) or ADVERSITY_NORMAL)
    stress_cfg = None
    if adversity == ADVERSITY_STRESSED:
        preset_name = getattr(args, "stress_preset", None) or "moderate"
        if getattr(args, "stress_config_json", None):
            stress_cfg = StressConfig.from_dict(
                json.loads(Path(args.stress_config_json).read_text(encoding="utf-8"))
            )
        else:
            stress_cfg = stress_preset(preset_name)
        stress_cfg.validate()
    engine = BrokerEngine(
        profile=profile,
        market=mds,
        session_id=run_id,
        account_id=args.account_id,
        starting_balance=float(args.starting_balance),
        execution_mode=exec_mode,
        quotes=quotes,
        adversity_mode=adversity,
        stress_config=stress_cfg,
    )

    # Chronological submit with M1 advance between events.
    # SL/TP come from entry-order intents only. Do NOT inject final Positions
    # SL/TP at open (that leaks/modifies unobserved history). Optional explicit
    # --apply-final-sltp remains available for sensitivity experiments only.
    apply_final = bool(getattr(args, "apply_final_sltp", False))
    for i, intent in enumerate(intents):
        if i > 0:
            engine.advance_to(intent.event_time)
        engine.submit_intent(intent)
        if (
            apply_final
            and intent.event_type == IntentType.OPEN
            and positions_path is not None
        ):
            _apply_one_position_sltp(engine, positions_path, intent.position_id)

    # Final advance to end of available data or explicit end
    end = args.end_time or "2026-10-10T00:00:00Z"
    engine.advance_to(end)

    # Persist simulated trades
    sim_rows = [t.__dict__ for t in engine.trades]
    write_csv(out / "SIMULATED_TRADES.csv", sim_rows)
    (out / "SIM_SNAPSHOT.json").write_text(
        json.dumps(engine.snapshot(), indent=2), encoding="utf-8"
    )
    (out / "ENGINE_EVENTS.json").write_text(
        json.dumps([e.model_dump() for e in engine.events], indent=2), encoding="utf-8"
    )

    # Reconcile if actuals provided
    verdict = {
        "engine_version": ENGINE_VERSION,
        "run_id": run_id,
        "n_intents": len(intents),
        "n_sim_trades": len(engine.trades),
        "market_covers_oct5": any(
            (r.get("max") or "") >= "2026-10-05" for r in inv if r.get("interval") == "1m"
        ),
    }
    if args.positions_csv:
        actual = load_actual_positions_csv(Path(args.positions_csv))
        matched, ua, us = match_trades(actual, engine.trades)
        write_csv(out / "ACTUAL_VS_SIMULATED_TRADES.csv", matched)
        write_csv(
            out / "UNMATCHED_EVENTS.csv",
            [{"kind": "actual", **a.__dict__} for a in ua]
            + [{"kind": "sim", **s.__dict__} for s in us],
        )
        m_all = metrics(matched, strict_only=False)
        m_strict = metrics(matched, strict_only=True)
        pnl = {"all": m_all, "strict": m_strict}
        (out / "PNL_RECONCILIATION.json").write_text(json.dumps(pnl, indent=2), encoding="utf-8")
        verdict.update(
            {
                "n_actual": len(actual),
                "n_matched": len(matched),
                "n_unmatched_actual": len(ua),
                "n_unmatched_sim": len(us),
                "metrics_strict": m_strict,
                "metrics_all": m_all,
            }
        )
        if not verdict["market_covers_oct5"]:
            status = "INSUFFICIENT_GROUND_TRUTH"
            detail = (
                "Local MT5 utc_v2 M1/H1 cache ends before 2026-10-05; "
                "Oct5+ broker outcomes cannot be M1-replayed offline without newer bars."
            )
        elif m_strict.get("pass_0_1pct"):
            status = "PROVISIONAL_PASS"
            detail = "Strict metrics pass on matched cohort; review coverage before full PASS."
        else:
            status = "FAIL_FIDELITY"
            detail = "Matched cohort exceeds 0.1% divergence and/or matching incomplete."
        verdict["status"] = status
        verdict["detail"] = detail
    else:
        verdict["status"] = "NO_ACTUALS"
        verdict["detail"] = "Replay only; no positions CSV for reconciliation."

    (out / "FINAL_VERDICT.json").write_text(json.dumps(verdict, indent=2), encoding="utf-8")
    (out / "RUN_MANIFEST.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "engine_version": ENGINE_VERSION,
                "orders_csv": str(args.orders_csv),
                "positions_csv": str(args.positions_csv),
                "cache_root": str(args.cache_root),
                "starting_balance": args.starting_balance,
                "execution_mode": exec_mode,
                "adversity_mode": adversity,
                "stress_config": None if stress_cfg is None else stress_cfg.to_dict(),
                "stress_config_hash": None if stress_cfg is None else stress_cfg.config_hash(),
                "quotes_csv": getattr(args, "quotes_csv", None),
                "created_utc": datetime.now(timezone.utc).isoformat(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    _write_exec_summary(out, verdict)
    print(json.dumps(verdict, indent=2))
    print(f"OUT={out}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    """Run normal + stressed scenario suite on identical intents/quotes (offline)."""
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out = Path(args.out) / f"deborex_compare_{run_id}"
    out.mkdir(parents=True, exist_ok=True)

    profile = default_icmarkets_demo_profile()
    exec_mode = getattr(args, "execution_mode", None) or "QUOTE_REPLAY"
    profile.execution_mode = exec_mode
    profile.save(out / "BROKER_PROFILE.json")

    mds = MarketDataService(cache_root=Path(args.cache_root), price_basis=profile.bar_price_basis)
    if Path(args.cache_root).exists():
        try:
            mds.discover()
        except Exception:
            pass

    deals_csv = Path(args.deals_csv) if getattr(args, "deals_csv", None) else None
    positions_path = Path(args.positions_csv) if args.positions_csv else None
    intents = intents_from_orders_csv(
        Path(args.orders_csv),
        session_id=run_id,
        account_id=args.account_id,
        deals_csv=deals_csv,
        positions_csv=positions_path,
    )
    quotes = None
    if exec_mode == "QUOTE_REPLAY":
        from deborex.quotes import QuoteProvider

        quotes = QuoteProvider()
        qpath = getattr(args, "quotes_csv", None)
        if qpath:
            quotes.load_csv(Path(qpath), mark_synthetic=bool(getattr(args, "quotes_synthetic", False)))

    preset_arg = getattr(args, "presets", None) or "mild,moderate,severe,tail"
    preset_names = [p.strip() for p in preset_arg.split(",") if p.strip()]
    suite = default_scenario_suite(preset_names)
    results = []
    for spec in suite:
        results.append(
            run_scenario(
                name=spec.name,
                adversity_mode=spec.adversity_mode,
                stress=spec.stress,
                profile=profile,
                market=mds,
                quotes=quotes,
                intents=intents,
                starting_balance=float(args.starting_balance),
                execution_mode=exec_mode,
                session_id=run_id,
                account_id=args.account_id,
                advance_to=args.end_time,
            )
        )
    comparison = compare_scenarios(results)
    write_comparison_report(out / "SCENARIO_COMPARISON.json", comparison, results)
    (out / "RUN_MANIFEST.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "engine_version": ENGINE_VERSION,
                "operation": "compare_scenarios",
                "execution_mode": exec_mode,
                "presets": preset_names,
                "orders_csv": str(args.orders_csv),
                "quotes_csv": getattr(args, "quotes_csv", None),
                "verdict": comparison["verdict"],
                "scenario_set_min_net_profit": comparison["scenario_set_min_net_profit"],
                "created_utc": datetime.now(timezone.utc).isoformat(),
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print(json.dumps(comparison, indent=2, default=str))
    print(f"OUT={out}")
    return 0


def _apply_one_position_sltp(engine: BrokerEngine, positions_csv: Path, position_id: str | None) -> None:
    if not position_id:
        return
    import csv

    with positions_csv.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if str(r["position_id"]) != str(position_id):
                continue
            sl = r.get("sl") or None
            tp = r.get("tp") or None
            engine.submit_intent(
                OrderIntent(
                    event_id=f"mod_{position_id}",
                    idempotency_key=f"mod_{position_id}",
                    session_id=engine.session_id,
                    account_id=engine.account_id,
                    symbol=r["symbol"],
                    event_type=IntentType.MODIFY_SL_TP,
                    event_time=mt5_export_to_iso(r["open_time"]),
                    position_id=position_id,
                    stop_loss=float(sl) if sl not in (None, "") else None,
                    take_profit=float(tp) if tp not in (None, "") else None,
                )
            )
            return


def _write_exec_summary(out: Path, verdict: dict) -> None:
    lines = [
        "# Deborex Broker Simulator — Executive Summary",
        "",
        f"- run_id: `{verdict.get('run_id')}`",
        f"- engine: `{verdict.get('engine_version')}`",
        f"- status: **{verdict.get('status')}**",
        f"- detail: {verdict.get('detail')}",
        f"- intents: {verdict.get('n_intents')}",
        f"- sim trades: {verdict.get('n_sim_trades')}",
        f"- market covers Oct5+: {verdict.get('market_covers_oct5')}",
    ]
    if "metrics_strict" in verdict:
        m = verdict["metrics_strict"]
        lines += [
            "",
            "## Strict matched metrics",
            f"- n: {m.get('n')}",
            f"- D_net: {m.get('D_net')} ({m.get('D_net_pct')}%)",
            f"- D_trade: {m.get('D_trade')} ({m.get('D_trade_pct')}%)",
            f"- pass_0_1pct: {m.get('pass_0_1pct')}",
        ]
    lines += [
        "",
        "## Notes",
        "- Oct5+ broker HTML report is the independent outcome source.",
        "- Local `data/cache/mt5/utc_v2` M1/H1 cover through ~2026-10-09 after explicit MT5 extend.",
    ]
    (out / "EXECUTIVE_SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deborex")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p0 = sub.add_parser("inventory", help="Inventory local H1/M1 parquet caches")
    p0.add_argument("--cache-root", default=str(Path(__file__).resolve().parents[4] / "data/cache/mt5"))
    p0.add_argument("--out", default=str(ROOT / "data" / "inventory"))
    p0.set_defaults(func=cmd_inventory)

    p1 = sub.add_parser("replay", help="Replay imported orders against local bars")
    p1.add_argument("--orders-csv", required=True)
    p1.add_argument("--positions-csv", default=None)
    p1.add_argument("--deals-csv", default=None, help="Deals CSV for close-order→position linking")
    p1.add_argument(
        "--apply-final-sltp",
        action="store_true",
        help="SENSITIVITY ONLY: overwrite entry SL/TP with final Positions levels at open time",
    )
    p1.add_argument("--cache-root", default=str(Path(__file__).resolve().parents[4] / "data/cache/mt5"))
    p1.add_argument("--out", default=str(Path(__file__).resolve().parents[4] / "data/runs/research"))
    p1.add_argument("--account-id", default="53074439")
    p1.add_argument("--starting-balance", default="5993.29")  # balance before first Oct5 deal
    p1.add_argument("--end-time", default="2026-10-10T00:00:00Z")
    p1.add_argument(
        "--execution-mode",
        default="LEGACY_BAR_RECONCILIATION",
        choices=["QUOTE_REPLAY", "BAR_ONLY_CAUSAL", "LEGACY_BAR_RECONCILIATION"],
        help="Execution mode (historical CLI default=LEGACY for Iter2/3 reproducibility)",
    )
    p1.add_argument("--quotes-csv", default=None, help="Optional quotes CSV for QUOTE_REPLAY")
    p1.add_argument(
        "--quotes-synthetic",
        action="store_true",
        help="Mark quotes CSV as synthetic fixtures (not observed broker evidence)",
    )
    p1.add_argument(
        "--adversity-mode",
        default=ADVERSITY_NORMAL,
        choices=[ADVERSITY_NORMAL, ADVERSITY_STRESSED],
        help="Adverse execution overlay (default=normal; stress params ignored in normal)",
    )
    p1.add_argument(
        "--stress-preset",
        default="moderate",
        choices=["mild", "moderate", "severe", "tail"],
        help="Illustrative stress preset when --adversity-mode=stressed",
    )
    p1.add_argument(
        "--stress-config-json",
        default=None,
        help="Optional StressConfig JSON file (overrides --stress-preset)",
    )
    p1.set_defaults(func=cmd_replay)

    p2 = sub.add_parser(
        "compare",
        help="Compare normal vs stressed scenarios on identical intents/quotes",
    )
    p2.add_argument("--orders-csv", required=True)
    p2.add_argument("--positions-csv", default=None)
    p2.add_argument("--deals-csv", default=None)
    p2.add_argument("--cache-root", default=str(Path(__file__).resolve().parents[4] / "data/cache/mt5"))
    p2.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parents[4] / "data/runs/engineering"),
    )
    p2.add_argument("--account-id", default="53074439")
    p2.add_argument("--starting-balance", default="5993.29")
    p2.add_argument("--end-time", default="2026-10-10T00:00:00Z")
    p2.add_argument(
        "--execution-mode",
        default="QUOTE_REPLAY",
        choices=["QUOTE_REPLAY", "BAR_ONLY_CAUSAL", "LEGACY_BAR_RECONCILIATION"],
    )
    p2.add_argument("--quotes-csv", default=None)
    p2.add_argument("--quotes-synthetic", action="store_true")
    p2.add_argument(
        "--presets",
        default="mild,moderate,severe,tail",
        help="Comma-separated stress presets to compare against normal",
    )
    p2.set_defaults(func=cmd_compare)

    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
