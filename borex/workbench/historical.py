"""Historical bar-replay evaluation via Deborex BAR_ONLY_CAUSAL (no fabricated quotes).

H1 bars drive the causal strategy scanner.
M1 bars from the same MarketDataService drive execution fills/exits.
Price basis remains ``unknown``; spread is not invented.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import pandas as pd

from borex.models.candle import Candle
from borex.workbench.adapter import records_to_order_intents
from borex.workbench.config import canonical_json, config_hash
from borex.workbench.equity_metrics import (
    classify_evaluation,
    compute_equity_capital_stats,
    daily_equity_observations,
    max_consecutive_losing_trades,
    verify_equity_identity,
)
from borex.workbench.evaluation import (
    EvaluationError,
    EvaluationResult,
    assert_supported_records,
    _unique_dir,
    _write_csv,
)
from borex.workbench.multi_symbol import run_strategy_multi_symbol
from borex.workbench.output import OUTPUT_SCHEMA_VERSION
from borex.workbench.protocol import StrategyPlugin
from borex.workbench.provenance import strategy_implementation_fingerprint, strategy_source_fingerprint
from borex.workbench.sizing import apply_sizing, get_sizing_policy, sizing_summary
from borex.workbench.temporal import (
    assert_fills_after_availability,
    ensure_utc_ts,
    equity_chronology_check,
    filter_signals_for_m1_coverage,
)
from borex.workbench.validate import validate_records


def run_bar_replay_chronological(
    *,
    profile,
    market,
    intents: Sequence,
    starting_balance: float,
    execution_mode: str,
    session_id: str,
    advance_to: str,
    occupancy_policy: str,
    adversity_mode: str = "normal",
    stress=None,
):
    """Workbench chronological BAR_ONLY_CAUSAL orchestration (fill-time order).

    Multi-symbol M1 gaps make fill order differ from eligibility order. Submitting
    in eligibility order can open at a historical M1 before the engine clock and
    backdate equity. This scheduler precomputes expected fills and submits in
    ascending fill timestamp order.

    Uses Deborex ``_advance_bars_global`` so multi-position SL/TP exits inside one
    ``advance_to`` are applied in ascending M1 time order.
    """
    import importlib

    from deborex.instruments import normalize_symbol
    from deborex.timeutil import parse_ts, to_iso

    # Avoid a static ``from deborex.engine`` import (Workbench boundary check).
    BrokerEngine = importlib.import_module("deborex.engine").BrokerEngine

    eng = BrokerEngine(
        profile=profile,
        market=market,
        session_id=session_id,
        starting_balance=starting_balance,
        execution_mode=execution_mode,
        quotes=None,
        adversity_mode=adversity_mode,
        stress_config=stress,
        occupancy_policy=occupancy_policy,
        defer_market_fills_after_eligibility=True,
    )

    scheduled: list[tuple[pd.Timestamp, Any]] = []
    skipped_no_fill: list[Any] = []
    for intent in intents:
        eligible = eng._eligible_at(intent.event_time)
        fill_ts = eng._next_m1_bar_open_after(normalize_symbol(intent.symbol), eligible)
        if fill_ts is None:
            skipped_no_fill.append(intent)
            continue
        scheduled.append((pd.Timestamp(fill_ts), intent))

    scheduled.sort(
        key=lambda row: (
            row[0],
            parse_ts(row[1].event_time),
            str(row[1].symbol),
            str(row[1].event_id),
        )
    )

    skipped_backdated = 0
    for fill_ts, intent in scheduled:
        fill_ts = ensure_utc_ts(fill_ts)
        if eng.clock is not None and fill_ts < eng.clock:
            skipped_backdated += 1
            continue
        if eng.clock is None or fill_ts > eng.clock:
            eng.advance_to(to_iso(fill_ts))
        eng.submit_intent(intent)

    for intent in skipped_no_fill:
        intent_ts = parse_ts(intent.event_time)
        target = intent_ts if eng.clock is None else max(eng.clock, intent_ts)
        if eng.clock is None or target > eng.clock:
            eng.advance_to(to_iso(target))
        eng.submit_intent(intent)

    end = parse_ts(advance_to)
    if eng.clock is None or end > eng.clock:
        eng.advance_to(advance_to)
    elif eng.clock is not None:
        eng.advance_to(to_iso(eng.clock))

    eng.stress_diagnostics = dict(eng.stress_diagnostics or {})
    eng.stress_diagnostics["workbench_chronology"] = {
        "scheduler": "fill_time_order_v1_1",
        "n_scheduled": len(scheduled),
        "n_skipped_no_fill": len(skipped_no_fill),
        "n_skipped_backdated": skipped_backdated,
        "deborex_bar_advance": "global_m1_time_order",
    }
    return eng


def candles_from_bar_frame(frame: pd.DataFrame) -> list[Candle]:
    out: list[Candle] = []
    for _, row in frame.iterrows():
        ts = row["timestamp"]
        if isinstance(ts, str):
            ts = pd.Timestamp(ts)
        if getattr(ts, "tzinfo", None) is None:
            ts = pd.Timestamp(ts).tz_localize("UTC")
        else:
            ts = pd.Timestamp(ts).tz_convert("UTC")
        vol = float(row["volume"]) if "volume" in row and pd.notna(row.get("volume")) else 0.0
        out.append(
            Candle(
                timestamp=ts.to_pydatetime(),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=vol,
            )
        )
    return out


def filter_records_to_window(
    records: Sequence,
    *,
    start: str,
    end_exclusive: str,
) -> list:
    t0 = pd.Timestamp(start)
    t1 = pd.Timestamp(end_exclusive)
    if t0.tzinfo is None:
        t0 = t0.tz_localize("UTC")
    if t1.tzinfo is None:
        t1 = t1.tz_localize("UTC")
    kept = []
    for r in records:
        ts = pd.Timestamp(r.signal_time)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        if t0 <= ts < t1:
            kept.append(r)
    return kept


def _package_engine_scenario(eng, *, name: str, starting_balance: float, mode: str, occupancy: str) -> dict[str, Any]:
    """Build a public scenario dict from a BrokerEngine after chronological replay."""
    from deborex import ENGINE_VERSION
    from deborex.comparison import economic_fingerprint
    from deborex.stress import financing_coverage_status

    trades = [t.__dict__ for t in eng.trades]
    pending = eng.pending_exit_snapshots()
    exposure = eng.end_of_run_exposure()
    risk = eng.risk.summary()
    end_balance = float(eng.balance)
    end_equity = float(risk.get("ending_equity") if risk.get("ending_equity") is not None else end_balance)
    gains = sum(float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) > 0)
    losses = sum(float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) < 0)
    if losses == 0:
        pf = float("inf") if gains > 0 else 0.0
    else:
        pf = gains / abs(losses)
    commission = sum(float(t["commission"]) for t in trades)
    financing = sum(float(t["swap"]) for t in trades)
    coverage = financing_coverage_status(swap_model=eng.profile.swap_model, stress_multiplier=1.0)
    equity_curve = [o.to_dict() for o in eng.risk.observations]
    payload = {
        "name": name,
        "adversity_mode": eng.adversity_mode,
        "starting_equity": float(starting_balance),
        "ending_balance": end_balance,
        "ending_equity": end_equity,
        "realized_pnl": end_balance - float(starting_balance),
        "floating_pnl": end_equity - end_balance,
        "net_profit": end_equity - float(starting_balance),
        "profit_factor": pf if pf != float("inf") else "inf",
        "closed_trades": len(trades),
        "open_positions": len(eng.positions),
        "pending_entries": int(exposure.get("n_pending_entries") or 0),
        "pending_exits_count": len(pending),
        "commission_total": commission,
        "commission_charged": float(sum(float(e.commission or 0.0) for e in eng.events)),
        "financing_total": financing,
        "financing_coverage": coverage,
        "max_drawdown_abs": risk.get("max_drawdown_abs"),
        "max_drawdown_pct": risk.get("max_drawdown_pct"),
        "max_margin_utilization": risk.get("max_margin_utilization"),
        "wipeout": bool(risk.get("wipeout_detected")) or end_equity <= 0,
        "result_hash": None,
        "economic_fingerprint": None,
        "input_fingerprints": {
            "engine_version": ENGINE_VERSION,
            "profile_id": eng.profile.profile_id,
            "profile_version": eng.profile.profile_version,
            "execution_mode": mode,
            "occupancy_policy": occupancy,
        },
        "metric_coverage": {
            "financing": coverage,
            "occupancy_policy": occupancy,
            "mark_model": risk.get("mark_coverage"),
            "margin_model": risk.get("margin_coverage"),
        },
        "end_of_run_exposure": exposure,
        "equity_curve": equity_curve,
        "trades": trades,
        "cost_ledger": list(eng.cost_ledger),
        "stress_config": None,
        "portfolio_risk": risk,
    }
    # Lightweight economic fingerprint without ScenarioResult dataclass.
    payload["economic_fingerprint"] = config_hash(
        {
            "ending_equity": end_equity,
            "ending_balance": end_balance,
            "trades": [
                {
                    "position_id": t["position_id"],
                    "open_price": t["open_price"],
                    "close_price": t["close_price"],
                    "net_pnl": t["net_pnl"],
                    "exit_reason": t["exit_reason"],
                }
                for t in trades
            ],
        }
    )
    payload["result_hash"] = payload["economic_fingerprint"]
    return payload


def evaluate_strategy_bar_replay(
    plugin: StrategyPlugin,
    series_by_symbol: Mapping[str, Sequence[Candle]],
    *,
    market,  # deborex.marketdata.MarketDataService (already discovered)
    m1_frames: Optional[Mapping[str, pd.DataFrame]] = None,
    common_m1_start: Optional[str] = None,
    config: Optional[Mapping[str, Any]] = None,
    starting_capital: float = 10_000.0,
    sizing_policy_id: str = "fixed_lot",
    lot_size: float = 0.10,
    signal_window_start: str = "2026-06-01T00:00:00Z",
    signal_window_end_exclusive: str = "2026-09-01T00:00:00Z",
    advance_to: Optional[str] = None,
    session_id: Optional[str] = None,
    run_id: Optional[str] = None,
    artifact_dir: Optional[Path | str] = None,
    config_path: Optional[str] = None,
    occupancy_policy: Optional[str] = None,
    adversity_modes: Sequence[str] = ("normal",),
) -> EvaluationResult:
    """Evaluate using actual H1 signals + actual M1 bars (BAR_ONLY_CAUSAL).

    Does not construct bid/ask quotes from OHLC.
    Applies H1 availability correction and excludes pre-M1-coverage signals.
    Uses Workbench chronological orchestration (never advance_to backward).
    """
    from deborex import ENGINE_VERSION
    from deborex.cost_attribution import OCCUPANCY_ALLOW_MULTIPLE
    from deborex.execution_modes import ExecutionMode
    from deborex.instruments import normalize_symbol
    from deborex.profile import default_icmarkets_demo_profile
    from deborex.stress import ADVERSITY_NORMAL

    sizing = get_sizing_policy(sizing_policy_id, lot_size=lot_size)
    rid = run_id or datetime.now(timezone.utc).strftime("hist_%Y%m%d_%H%M%S_%f")
    sid = session_id or rid
    mode = ExecutionMode.BAR_ONLY_CAUSAL.value
    occ = occupancy_policy or OCCUPANCY_ALLOW_MULTIPLE

    strat_result = run_strategy_multi_symbol(
        plugin,
        series_by_symbol,
        config=config,
        run_id=f"{rid}_scan",
        config_path=config_path,
        build_intents=False,
    )
    all_records = list(strat_result.records)
    validate_records(all_records, allowed_symbols=set(series_by_symbol.keys()))
    assert_supported_records(all_records)

    # Window filter on raw bar-open signal_time first (H1 open labels).
    window_records = filter_records_to_window(
        all_records, start=signal_window_start, end_exclusive=signal_window_end_exclusive
    )

    # Build M1 frames if not provided.
    frames: dict[str, pd.DataFrame] = {}
    if m1_frames is not None:
        frames = {normalize_symbol(k): v for k, v in m1_frames.items()}
    else:
        for sym in series_by_symbol:
            store = market.get(normalize_symbol(sym), "1m")
            if store is not None:
                frames[normalize_symbol(sym)] = store.frame

    if common_m1_start is None:
        firsts = []
        for fr in frames.values():
            if fr is not None and not fr.empty:
                firsts.append(pd.Timestamp(fr["timestamp"].iloc[0]))
        if not firsts:
            raise EvaluationError("no M1 frames available for coverage filtering")
        common_start = max(firsts)
        if common_start.tzinfo is None:
            common_start = common_start.tz_localize("UTC")
    else:
        common_start = pd.Timestamp(common_m1_start)
        if common_start.tzinfo is None:
            common_start = common_start.tz_localize("UTC")

    adjusted, exclusions, latency_rows = filter_signals_for_m1_coverage(
        window_records,
        m1_frames=frames,
        common_start=common_start,
        require_common_start=True,
        window_end_exclusive=pd.Timestamp(signal_window_end_exclusive),
    )

    sized = apply_sizing(adjusted, sizing)
    sized_records = [s.record for s in sized]
    sizing_meta = sizing_summary(sized, starting_capital=starting_capital)

    intents = records_to_order_intents(
        sized_records,
        session_id=sid,
        default_volume=sizing.lot_size,
        allowed_symbols=set(series_by_symbol.keys()),
    )
    for intent, sr in zip(intents, sized):
        intent.requested_quantity = sr.effective_volume
        intent.metadata = dict(intent.metadata or {})
        intent.metadata["sizing"] = {
            "policy_id": sr.policy_id,
            "policy_version": sr.policy_version,
            "effective_volume": sr.effective_volume,
            "volume_source": sr.volume_source,
        }
        intent.metadata["temporal"] = {
            "h1_bar_open_time": (sr.record.diagnostics or {}).get("h1_bar_open_time"),
            "signal_availability_time": sr.record.signal_time,
            "h1_timestamp_convention": "bar_open",
        }

    # Sort intents by corrected availability time for chronological submit.
    intents = sorted(intents, key=lambda it: (it.event_time, it.symbol, it.event_id))

    profile = default_icmarkets_demo_profile()
    end_ts = advance_to or signal_window_end_exclusive

    if adversity_modes != ("normal",) and list(adversity_modes) != ["normal"]:
        # V1.1 revalidation isolates temporal correctness; stressed path unchanged API-wise
        # but chronological runner currently packages normal only unless extended.
        pass

    eng = run_bar_replay_chronological(
        profile=profile,
        market=market,
        intents=intents,
        starting_balance=float(starting_capital),
        execution_mode=mode,
        session_id=sid,
        advance_to=end_ts,
        occupancy_policy=occ,
        adversity_mode=ADVERSITY_NORMAL,
        stress=None,
    )
    normal = _package_engine_scenario(eng, name="normal", starting_balance=starting_capital, mode=mode, occupancy=occ)
    stressed = None

    identity = verify_equity_identity(normal["equity_curve"])
    chrono = equity_chronology_check(normal["equity_curve"])
    by_id = {r.intent_id: r for r in sized_records}
    fill_check = assert_fills_after_availability(normal["trades"], by_id)
    # Also map position_id == intent_id in our adapter.
    for t in normal["trades"]:
        pid = t.get("position_id")
        if pid and pid not in by_id:
            # intents use position_id = intent_id
            pass
    if not chrono["ok"]:
        raise EvaluationError(f"equity chronology violated: {chrono['n_reversals']} reversals")
    if not fill_check["ok"]:
        raise EvaluationError(f"fill-before-availability violations: {fill_check['violations'][:3]}")
    daily = daily_equity_observations(normal["equity_curve"], observation_hour_utc=0)
    capital = compute_equity_capital_stats(
        starting_capital=starting_capital,
        ending_balance=normal["ending_balance"],
        ending_equity=normal["ending_equity"],
        daily=daily,
        max_drawdown_abs=normal["max_drawdown_abs"],
        max_drawdown_pct=normal["max_drawdown_pct"],
    )
    margin_material = bool(
        normal["wipeout"]
        or (normal["max_margin_utilization"] is not None and normal["max_margin_utilization"] >= 0.9)
        or normal["ending_equity"] <= 0
    )
    classification = classify_evaluation(
        normal_ending_equity=normal["ending_equity"],
        starting_capital=starting_capital,
        stressed_ending_equity=None if stressed is None else stressed["ending_equity"],
        wipeout=normal["wipeout"],
        financing_coverage=normal["financing_coverage"],
        margin_material=margin_material,
    )
    mapped = {
        "provisionally_positive": "provisionally_positive",
        "negative": "provisionally_negative",
        "inconclusive": "inconclusive",
    }.get(classification["classification"], classification["classification"])
    classification = {**classification, "classification": mapped, "pilot_schema": "historical_pilot_v1_1"}

    wins = sum(1 for t in normal["trades"] if float(t.get("net_pnl") or 0) > 0)
    losses = sum(1 for t in normal["trades"] if float(t.get("net_pnl") or 0) < 0)
    gross_profit = sum(float(t["net_pnl"]) for t in normal["trades"] if float(t["net_pnl"]) > 0)
    gross_loss = sum(float(t["net_pnl"]) for t in normal["trades"] if float(t["net_pnl"]) < 0)
    closed = len(normal["trades"])
    win_rate = (wins / closed) if closed else None
    impl_fp = strategy_implementation_fingerprint(plugin)

    metrics = {
        **capital.to_dict(),
        "trade_count": closed,
        "win_rate": win_rate,
        "wins": wins,
        "losses": losses,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": normal["profit_factor"],
        "commission_total": normal["commission_total"],
        "commission_charged": normal["commission_charged"],
        "financing_total": normal["financing_total"],
        "financing_coverage": normal["financing_coverage"],
        "max_margin_utilization": normal["max_margin_utilization"],
        "open_positions_at_end": normal["open_positions"],
        "unresolved_intents": {
            "pending_entries": normal["pending_entries"],
            "pending_exits": normal["pending_exits_count"],
            "exposure": normal["end_of_run_exposure"],
        },
        "max_consecutive_losing_trades": max_consecutive_losing_trades(normal["trades"]),
        "equity_identity_check": identity,
        "equity_chronology_check": chrono,
        "fill_after_availability_check": fill_check,
        "daily_equity": daily,
        "n_signals_scanned_total": len(all_records),
        "n_signals_in_window_raw": len(window_records),
        "n_signals_excluded_pre_m1": len(exclusions),
        "n_signals_executable": len(adjusted),
        "n_intents": len(intents),
        "common_m1_start": str(common_start),
        "signal_exclusions": exclusions,
        "signal_fill_latency": latency_rows,
        "execution_mode": mode,
        "price_basis": profile.bar_price_basis,
        "spread_model": "profile_default_zero_until_evidenced",
        "quotes_fabricated": False,
        "orchestration": "workbench_run_bar_replay_chronological_v1_1",
        "data_coverage": {
            "signal_window_start": signal_window_start,
            "signal_window_end_exclusive": signal_window_end_exclusive,
            "common_m1_start": str(common_start),
            "historical_quote_csv_scanned": False,
            "metric_coverage": normal["metric_coverage"],
        },
        "modeling_limitations": [
            "utc_v2 OHLC price basis is UNKNOWN — not established as bid/ask/mid.",
            "BAR_ONLY_CAUSAL fills use next eligible M1 open as OHLC proxy (not reconstructed bid/ask).",
            "Spread defaults to 0; do not treat as measured broker spread.",
            "Financing/swap modeling incomplete.",
            "Margin call / forced liquidation incomplete.",
            "H1 timestamps treated as bar-open; signal availability = open+1h for close decisions.",
            "Not a broker-fidelity or profitability claim.",
        ],
    }

    source = strategy_source_fingerprint()
    market_fp = config_hash(
        [
            {
                "symbol": r.get("symbol"),
                "interval": r.get("interval"),
                "hash": r.get("hash"),
                "n": r.get("n"),
                "min": r.get("min"),
                "max": r.get("max"),
            }
            for r in (market.inventory or [])
            if r.get("symbol") in set(series_by_symbol.keys())
        ]
    )
    result_fingerprint = config_hash(
        {
            "strategy_id": plugin.strategy_id,
            "strategy_version": plugin.strategy_version,
            "strategy_config_hash": strat_result.config_hash,
            "strategy_implementation_fingerprint": impl_fp.get("strategy_implementation_fingerprint"),
            "workbench_framework_fingerprint": source["strategy_source_fingerprint"],
            "input_data_fingerprint": strat_result.input_data_fingerprint,
            "market_bar_fingerprint": market_fp,
            "sizing": sizing.to_dict(),
            "starting_capital": starting_capital,
            "normal_economic_fingerprint": normal["economic_fingerprint"],
            "output_schema_version": OUTPUT_SCHEMA_VERSION,
            "engine_version": ENGINE_VERSION,
            "profile_id": profile.profile_id,
            "profile_version": profile.profile_version,
            "execution_mode": mode,
            "common_m1_start": str(common_start),
            "signal_window": [signal_window_start, signal_window_end_exclusive],
        }
    )

    manifest = {
        "run_id": rid,
        "strategy_id": plugin.strategy_id,
        "strategy_version": plugin.strategy_version,
        "strategy_source_fingerprint": impl_fp.get("strategy_implementation_fingerprint"),
        "workbench_framework_fingerprint": source["strategy_source_fingerprint"],
        "strategy_implementation": impl_fp,
        "strategy_config_hash": strat_result.config_hash,
        "resolved_config": strat_result.resolved_config,
        "input_data_fingerprint": strat_result.input_data_fingerprint,
        "market_bar_fingerprint": market_fp,
        "quote_data_fingerprint": None,
        "quotes_fabricated": False,
        "symbol_universe": sorted(series_by_symbol.keys()),
        "time_range": {
            "signal_window_start": signal_window_start,
            "signal_window_end_exclusive": signal_window_end_exclusive,
            "common_m1_start": str(common_start),
            "advance_to": end_ts,
        },
        "account_starting_capital": starting_capital,
        "sizing_policy": sizing.to_dict(),
        "sizing_resolved": sizing_meta,
        "deborex_engine_version": ENGINE_VERSION,
        "broker_profile_id": profile.profile_id,
        "broker_profile_version": profile.profile_version,
        "execution_mode": mode,
        "occupancy_policy": occ,
        "output_schema_version": OUTPUT_SCHEMA_VERSION,
        "output_fingerprint": strat_result.output_fingerprint,
        "result_fingerprint": result_fingerprint,
        "classification": classification,
        "n_signals_raw_window": len(window_records),
        "n_signals_excluded_pre_m1": len(exclusions),
        "n_signals_executable": len(adjusted),
        "n_signals_scanned_including_warmup": len(all_records),
        "n_intents": len(intents),
        "equity_chronology_ok": chrono["ok"],
        "scanner_ignores_occupancy": True,
        "historical_quote_csv_scanned": False,
        "known_modeling_limitations": metrics["modeling_limitations"],
        "run_timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }

    art = None
    if artifact_dir is not None:
        art_path = _unique_dir(Path(artifact_dir))
        if art_path.exists() and any(art_path.iterdir()):
            raise FileExistsError(f"refusing to overwrite non-empty artifact dir: {art_path}")
        art_path.mkdir(parents=True, exist_ok=True)
        (art_path / "RUN_MANIFEST.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
        (art_path / "CONFIG.json").write_text(
            canonical_json(
                {
                    "strategy_config": strat_result.resolved_config,
                    "sizing": sizing.to_dict(),
                    "starting_capital": starting_capital,
                    "execution_mode": mode,
                    "signal_window": [signal_window_start, signal_window_end_exclusive],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (art_path / "STRATEGY_MANIFEST.json").write_text(
            json.dumps(strat_result.manifest, indent=2, default=str), encoding="utf-8"
        )
        (art_path / "INTENTS.json").write_text(
            json.dumps([i.model_dump() for i in intents], indent=2, default=str), encoding="utf-8"
        )
        (art_path / "SIGNALS.json").write_text(
            json.dumps([r.to_canonical_dict() for r in adjusted], indent=2, default=str),
            encoding="utf-8",
        )
        (art_path / "SIGNALS_EXCLUDED.json").write_text(
            json.dumps(exclusions, indent=2, default=str), encoding="utf-8"
        )
        (art_path / "EXECUTION_REPORT.json").write_text(
            json.dumps({"normal": normal, "stressed": stressed}, indent=2, default=str),
            encoding="utf-8",
        )
        _write_csv(art_path / "EQUITY_CURVE.csv", normal["equity_curve"])
        _write_csv(art_path / "DAILY_EQUITY.csv", daily)
        _write_csv(art_path / "TRADES.csv", normal["trades"])
        (art_path / "EQUITY_CHRONOLOGY_CHECK.json").write_text(
            json.dumps(chrono, indent=2, default=str), encoding="utf-8"
        )
        (art_path / "COST_ATTRIBUTION.json").write_text(
            json.dumps(
                {
                    "commission_total": normal["commission_total"],
                    "financing_total": normal["financing_total"],
                    "financing_coverage": normal["financing_coverage"],
                    "spread_model": "zero_until_evidenced",
                    "slippage_model": "profile_default",
                    "cost_ledger": normal["cost_ledger"],
                    "metric_coverage": normal["metric_coverage"],
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        (art_path / "METRICS.json").write_text(json.dumps(metrics, indent=2, default=str), encoding="utf-8")
        (art_path / "SOURCE_FINGERPRINT.json").write_text(
            json.dumps({"framework": source, "implementation": impl_fp}, indent=2), encoding="utf-8"
        )
        report = [
            f"# Evaluation Report — {manifest['run_id']}",
            "",
            f"- Strategy: `{manifest['strategy_id']}` v{manifest['strategy_version']}",
            f"- Common M1 start: {common_start}",
            f"- Executable signals: {len(adjusted)} (excluded pre-M1: {len(exclusions)})",
            f"- Ending equity: {metrics['ending_equity']}",
            f"- Ending balance: {metrics['ending_balance']}",
            f"- Equity chronology ok: {chrono['ok']}",
            f"- Classification: **{classification['classification']}**",
            f"- Implementation fingerprint: `{impl_fp.get('strategy_implementation_fingerprint')}`",
            "",
        ]
        (art_path / "EVALUATION_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
        art = str(art_path)

    return EvaluationResult(
        run_id=rid,
        artifact_dir=art or "",
        metrics=metrics,
        classification=classification,
        scenario_normal=normal,
        scenario_stressed=stressed,
        result_fingerprint=result_fingerprint,
        manifest=manifest,
    )
