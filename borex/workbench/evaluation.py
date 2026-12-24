"""Strategy evaluation runner — Workbench → Deborex → equity report.

Uses public Deborex APIs only (``run_scenario``, ``BrokerProfile``, quotes).
Does not import or modify Deborex engine internals beyond the public comparison façade.
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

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
from borex.workbench.eval_fixtures import quotes_fingerprint
from borex.workbench.multi_symbol import multi_symbol_input_fingerprint, run_strategy_multi_symbol
from borex.workbench.output import OUTPUT_SCHEMA_VERSION, StrategySignalRecord
from borex.workbench.protocol import StrategyPlugin
from borex.workbench.provenance import strategy_source_fingerprint
from borex.workbench.sizing import SizingPolicy, apply_sizing, get_sizing_policy, sizing_summary
from borex.workbench.validate import validate_records


class EvaluationError(ValueError):
    """Unsupported action or invalid evaluation configuration."""


SUPPORTED_ACTIONS = frozenset({"open_market_buy", "open_market_sell"})


def assert_supported_records(records: Sequence[StrategySignalRecord]) -> None:
    """Reject unsupported strategy actions explicitly (no silent conversion)."""
    for record in records:
        diag = record.diagnostics or {}
        requested = diag.get("requested_event_type") or diag.get("event_type")
        if requested and str(requested).lower() not in {"open", "none", ""}:
            raise EvaluationError(
                f"unsupported strategy action {requested!r} on {record.intent_id}; "
                f"V1 evaluation supports only OPEN market intents"
            )
        order_type = diag.get("order_type")
        if order_type and str(order_type).lower() not in {"market", ""}:
            raise EvaluationError(
                f"unsupported order_type {order_type!r} on {record.intent_id}; "
                f"pending orders are out of scope for evaluation V1"
            )
        if record.side not in {"buy", "sell"}:
            raise EvaluationError(f"unsupported side {record.side!r} on {record.intent_id}")


@dataclass
class EvaluationResult:
    run_id: str
    artifact_dir: str
    metrics: dict[str, Any]
    classification: dict[str, Any]
    scenario_normal: dict[str, Any]
    scenario_stressed: Optional[dict[str, Any]]
    result_fingerprint: str
    manifest: dict[str, Any] = field(default_factory=dict)


def _unique_dir(path: Path) -> Path:
    if not path.exists():
        return path
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return path.parent / f"{path.name}_{stamp}"


def _write_csv(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    # Union of keys, stable order from first row then extras.
    keys: list[str] = list(rows[0].keys())
    for row in rows[1:]:
        for k in row.keys():
            if k not in keys:
                keys.append(k)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=keys)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _scenario_public(result) -> dict[str, Any]:
    return {
        "name": result.name,
        "adversity_mode": result.adversity_mode,
        "starting_equity": result.starting_equity,
        "ending_balance": result.ending_balance,
        "ending_equity": result.ending_equity,
        "realized_pnl": result.realized_pnl,
        "floating_pnl": result.floating_pnl,
        "net_profit": result.net_profit,
        "profit_factor": result.profit_factor if result.profit_factor != float("inf") else "inf",
        "closed_trades": result.closed_trades,
        "open_positions": result.open_positions,
        "pending_entries": result.pending_entries,
        "pending_exits_count": result.pending_exits_count,
        "commission_total": result.commission_total,
        "commission_charged": result.commission_charged,
        "financing_total": result.financing_total,
        "financing_coverage": result.financing_coverage,
        "max_drawdown_abs": result.max_drawdown_abs,
        "max_drawdown_pct": result.max_drawdown_pct,
        "max_margin_utilization": result.max_margin_utilization,
        "wipeout": result.wipeout,
        "result_hash": result.result_hash,
        "economic_fingerprint": result.economic_fingerprint,
        "input_fingerprints": result.input_fingerprints,
        "metric_coverage": result.metric_coverage,
        "end_of_run_exposure": result.end_of_run_exposure,
        "equity_curve": result.equity_curve,
        "trades": result.trades,
        "cost_ledger": result.cost_ledger,
        "stress_config": result.stress_config,
    }


def evaluate_strategy(
    plugin: StrategyPlugin,
    series_by_symbol: Mapping[str, Sequence[Candle]],
    quote_events: Sequence[Any],
    *,
    config: Optional[Mapping[str, Any]] = None,
    starting_capital: float = 10_000.0,
    sizing_policy: Optional[SizingPolicy] = None,
    sizing_policy_id: str = "fixed_lot",
    lot_size: Optional[float] = None,
    adversity_modes: Sequence[str] = ("normal",),
    execution_mode: Optional[str] = None,
    session_id: Optional[str] = None,
    run_id: Optional[str] = None,
    artifact_dir: Optional[Path | str] = None,
    config_path: Optional[str] = None,
    advance_to: Optional[str] = None,
    observation_hour_utc: int = 0,
    commission_per_lot_per_side: Optional[float] = None,
) -> EvaluationResult:
    """Full evaluation pipeline using Deborex ``run_scenario`` (public API)."""
    from deborex import ENGINE_VERSION
    from deborex.comparison import fingerprint_quotes, run_scenario
    from deborex.cost_attribution import OCCUPANCY_ALLOW_MULTIPLE
    from deborex.execution_modes import ExecutionMode
    from deborex.marketdata import MarketDataService
    from deborex.profile import BrokerProfile
    from deborex.stress import ADVERSITY_NORMAL, ADVERSITY_STRESSED, stress_preset

    from borex.workbench.eval_fixtures import build_quote_provider

    sizing = sizing_policy or get_sizing_policy(sizing_policy_id, lot_size=lot_size)
    rid = run_id or datetime.now(timezone.utc).strftime("eval_%Y%m%d_%H%M%S_%f")
    sid = session_id or rid
    mode = execution_mode or ExecutionMode.QUOTE_REPLAY.value

    # 1) Multi-symbol causal strategy scan (occupancy-independent).
    strat_result = run_strategy_multi_symbol(
        plugin,
        series_by_symbol,
        config=config,
        run_id=f"{rid}_scan",
        config_path=config_path,
        build_intents=False,
    )
    records = list(strat_result.records)
    validate_records(records, allowed_symbols=set(series_by_symbol.keys()))
    assert_supported_records(records)

    # 2) Explicit sizing.
    sized = apply_sizing(records, sizing)
    sized_records = [s.record for s in sized]
    sizing_meta = sizing_summary(sized, starting_capital=starting_capital)

    # 3) Adapter → OrderIntent (OPEN market only).
    intents = records_to_order_intents(
        sized_records,
        session_id=sid,
        default_volume=sizing.lot_size,
        allowed_symbols=set(series_by_symbol.keys()),
    )
    # Ensure volumes are the sized ones (adapter already uses record.volume).
    for intent, sr in zip(intents, sized):
        intent.requested_quantity = sr.effective_volume
        intent.metadata = dict(intent.metadata or {})
        intent.metadata["sizing"] = {
            "policy_id": sr.policy_id,
            "policy_version": sr.policy_version,
            "effective_volume": sr.effective_volume,
            "volume_source": sr.volume_source,
        }

    # 4) Deborex portfolio replay via public run_scenario.
    profile = BrokerProfile(swap_model="zero")
    if commission_per_lot_per_side is not None:
        profile.commission_per_lot_per_side = float(commission_per_lot_per_side)
    quotes = build_quote_provider(list(quote_events))
    q_fp = fingerprint_quotes(quotes)
    local_q_fp = quotes_fingerprint(list(quote_events))
    market = MarketDataService(cache_root=".")

    end_ts = advance_to
    if end_ts is None and quote_events:
        import pandas as pd

        last = max(pd.Timestamp(q.timestamp) for q in quote_events)
        end_ts = (last + pd.Timedelta(seconds=1)).isoformat().replace("+00:00", "Z")

    scenarios: dict[str, Any] = {}
    for adv in adversity_modes:
        if adv == "normal":
            result = run_scenario(
                name="normal",
                adversity_mode=ADVERSITY_NORMAL,
                stress=None,
                profile=profile,
                market=market,
                quotes=quotes,
                intents=intents,
                starting_balance=float(starting_capital),
                execution_mode=mode,
                session_id=sid,
                advance_to=end_ts,
                occupancy_policy=OCCUPANCY_ALLOW_MULTIPLE,
                execution_path="workbench_evaluation_v1",
            )
        elif adv.startswith("stressed"):
            preset = adv.replace("stressed_", "") if adv.startswith("stressed_") else "mild"
            if adv == "stressed":
                preset = "mild"
            result = run_scenario(
                name=f"stressed_{preset}",
                adversity_mode=ADVERSITY_STRESSED,
                stress=stress_preset(preset),
                profile=profile,
                market=market,
                quotes=quotes,
                intents=intents,
                starting_balance=float(starting_capital),
                execution_mode=mode,
                session_id=f"{sid}_stress",
                advance_to=end_ts,
                occupancy_policy=OCCUPANCY_ALLOW_MULTIPLE,
                execution_path="workbench_evaluation_v1",
            )
        else:
            raise EvaluationError(f"unsupported adversity mode {adv!r}")
        scenarios[result.name] = result

    normal = scenarios.get("normal") or next(iter(scenarios.values()))
    stressed = None
    for name, sc in scenarios.items():
        if name.startswith("stressed"):
            stressed = sc
            break

    # 5) Equity metrics (equity-based capital comparison).
    identity = verify_equity_identity(normal.equity_curve)
    daily = daily_equity_observations(normal.equity_curve, observation_hour_utc=observation_hour_utc)
    capital = compute_equity_capital_stats(
        starting_capital=starting_capital,
        ending_balance=normal.ending_balance,
        ending_equity=normal.ending_equity,
        daily=daily,
        max_drawdown_abs=normal.max_drawdown_abs,
        max_drawdown_pct=normal.max_drawdown_pct,
    )
    margin_material = bool(
        normal.wipeout
        or (normal.max_margin_utilization is not None and normal.max_margin_utilization >= 0.9)
        or normal.ending_equity <= 0
    )
    classification = classify_evaluation(
        normal_ending_equity=normal.ending_equity,
        starting_capital=starting_capital,
        stressed_ending_equity=None if stressed is None else stressed.ending_equity,
        wipeout=normal.wipeout,
        financing_coverage=normal.financing_coverage,
        margin_material=margin_material,
    )

    metrics = {
        **capital.to_dict(),
        "trade_count": normal.closed_trades,
        "profit_factor": normal.profit_factor if normal.profit_factor != float("inf") else "inf",
        "commission_total": normal.commission_total,
        "commission_charged": normal.commission_charged,
        "financing_total": normal.financing_total,
        "financing_coverage": normal.financing_coverage,
        "max_margin_utilization": normal.max_margin_utilization,
        "open_positions_at_end": normal.open_positions,
        "unresolved_intents": {
            "pending_entries": normal.pending_entries,
            "pending_exits": normal.pending_exits_count,
            "exposure": normal.end_of_run_exposure,
        },
        "max_consecutive_losing_trades": max_consecutive_losing_trades(normal.trades),
        "equity_identity_check": identity,
        "daily_equity": daily,
        "data_coverage": {
            "quote_fingerprint": q_fp,
            "local_quote_fingerprint": local_q_fp,
            "quotes_synthetic": True,
            "historical_quote_csv_scanned": False,
            "metric_coverage": normal.metric_coverage,
            "missing_quote_policy": "never_invent; Deborex rejects/flags incomplete coverage",
        },
        "modeling_limitations": [
            "Financing/swap modeling incomplete (see financing_coverage).",
            "Margin call / forced liquidation not fully modeled.",
            "Stressed presets are illustrative sensitivity, not calibrated confidence intervals.",
            "Synthetic quotes only — not broker observations.",
            "Pending/CLOSE/MODIFY strategy actions unsupported in evaluation V1.",
        ],
    }

    source = strategy_source_fingerprint()
    result_fingerprint = config_hash(
        {
            "strategy_id": plugin.strategy_id,
            "strategy_version": plugin.strategy_version,
            "strategy_config_hash": strat_result.config_hash,
            "strategy_source_fingerprint": source["strategy_source_fingerprint"],
            "input_data_fingerprint": strat_result.input_data_fingerprint,
            "quote_fingerprint": q_fp,
            "sizing": sizing.to_dict(),
            "starting_capital": starting_capital,
            "normal_economic_fingerprint": normal.economic_fingerprint,
            "stressed_economic_fingerprint": None if stressed is None else stressed.economic_fingerprint,
            "output_schema_version": OUTPUT_SCHEMA_VERSION,
            "engine_version": ENGINE_VERSION,
            "profile_id": profile.profile_id,
            "profile_version": profile.profile_version,
            "execution_mode": mode,
        }
    )

    manifest = {
        "run_id": rid,
        "strategy_id": plugin.strategy_id,
        "strategy_version": plugin.strategy_version,
        "strategy_source_fingerprint": source["strategy_source_fingerprint"],
        "strategy_config_hash": strat_result.config_hash,
        "resolved_config": strat_result.resolved_config,
        "rule_versions": strat_result.manifest.get("rule_versions"),
        "feature_provider_versions": strat_result.resolved_config.get("feature_provider_versions"),
        "input_data_fingerprint": strat_result.input_data_fingerprint,
        "quote_data_fingerprint": q_fp,
        "symbol_universe": sorted(series_by_symbol.keys()),
        "time_range": strat_result.manifest.get("input_time_range"),
        "account_starting_capital": starting_capital,
        "sizing_policy": sizing.to_dict(),
        "sizing_resolved": sizing_meta,
        "deborex_engine_version": ENGINE_VERSION,
        "broker_profile_id": profile.profile_id,
        "broker_profile_version": profile.profile_version,
        "execution_mode": mode,
        "output_schema_version": OUTPUT_SCHEMA_VERSION,
        "output_fingerprint": strat_result.output_fingerprint,
        "result_fingerprint": result_fingerprint,
        "classification": classification,
        "n_signals": len(records),
        "n_intents": len(intents),
        "scanner_ignores_occupancy": True,
        "historical_quote_csv_scanned": False,
        "known_modeling_limitations": metrics["modeling_limitations"],
        "run_timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }

    # 6) Immutable artifacts.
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
                    "adversity_modes": list(adversity_modes),
                    "observation_hour_utc": observation_hour_utc,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (art_path / "STRATEGY_MANIFEST.json").write_text(
            json.dumps(strat_result.manifest, indent=2, default=str), encoding="utf-8"
        )
        intent_rows = [i.model_dump() for i in intents]
        (art_path / "INTENTS.json").write_text(json.dumps(intent_rows, indent=2, default=str), encoding="utf-8")
        (art_path / "EXECUTION_REPORT.json").write_text(
            json.dumps(
                {
                    "normal": _scenario_public(normal),
                    "stressed": None if stressed is None else _scenario_public(stressed),
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        _write_csv(art_path / "EQUITY_CURVE.csv", normal.equity_curve)
        _write_csv(art_path / "TRADES.csv", normal.trades)
        (art_path / "COST_ATTRIBUTION.json").write_text(
            json.dumps(
                {
                    "commission_total": normal.commission_total,
                    "commission_charged": normal.commission_charged,
                    "financing_total": normal.financing_total,
                    "financing_coverage": normal.financing_coverage,
                    "cost_ledger": normal.cost_ledger,
                    "metric_coverage": normal.metric_coverage,
                },
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        (art_path / "METRICS.json").write_text(json.dumps(metrics, indent=2, default=str), encoding="utf-8")
        (art_path / "EVALUATION_REPORT.md").write_text(
            _render_report(manifest, metrics, classification, normal, stressed),
            encoding="utf-8",
        )
        (art_path / "SOURCE_FINGERPRINT.json").write_text(json.dumps(source, indent=2), encoding="utf-8")
        _write_csv(art_path / "DAILY_EQUITY.csv", daily)
        art = str(art_path)

    return EvaluationResult(
        run_id=rid,
        artifact_dir=art or "",
        metrics=metrics,
        classification=classification,
        scenario_normal=_scenario_public(normal),
        scenario_stressed=None if stressed is None else _scenario_public(stressed),
        result_fingerprint=result_fingerprint,
        manifest=manifest,
    )


def compare_evaluations(
    results: Sequence[EvaluationResult],
) -> dict[str, Any]:
    """Compare evaluation runs; flag incompatible assumptions."""
    if len(results) < 2:
        raise EvaluationError("compare_evaluations requires at least two results")
    keys = [
        "input_data_fingerprint",
        "quote_data_fingerprint",
        "symbol_universe",
        "account_starting_capital",
        "execution_mode",
        "broker_profile_id",
        "broker_profile_version",
        "output_schema_version",
    ]
    base = results[0].manifest
    matches = []
    mismatches = []
    for key in keys:
        vals = [r.manifest.get(key) for r in results]
        # sizing compared separately for explicit declaration
        if all(v == vals[0] for v in vals):
            matches.append(key)
        else:
            mismatches.append({"key": key, "values": vals})

    sizing_ids = [r.manifest.get("sizing_policy", {}).get("policy_id") for r in results]
    sizing_same = all(s == sizing_ids[0] for s in sizing_ids)
    if sizing_same:
        matches.append("sizing_policy_id")
    else:
        mismatches.append({"key": "sizing_policy_id", "values": sizing_ids, "note": "comparison must declare sizing difference"})

    rows = []
    for r in results:
        m = r.metrics
        rows.append(
            {
                "run_id": r.run_id,
                "strategy_id": r.manifest.get("strategy_id"),
                "ending_equity": m.get("ending_equity"),
                "net_equity_pnl": m.get("net_equity_pnl"),
                "pct_return": m.get("pct_return"),
                "days_above_initial_equity": m.get("days_above_initial_equity"),
                "max_drawdown_abs": m.get("max_drawdown_abs"),
                "longest_period_below_initial_equity_days": m.get("longest_period_below_initial_equity_days"),
                "trade_count": m.get("trade_count"),
                "profit_factor": m.get("profit_factor"),
                "commission_total": m.get("commission_total"),
                "financing_total": m.get("financing_total"),
                "max_margin_utilization": m.get("max_margin_utilization"),
                "classification": r.classification.get("classification"),
                "result_fingerprint": r.result_fingerprint,
            }
        )
    return {
        "compatible": not mismatches,
        "matches": matches,
        "mismatches": mismatches,
        "sizing_identical": sizing_same,
        "rows": rows,
        "note": "Win rate alone is not a comparison metric; equity trajectory is primary.",
    }


def _render_report(manifest, metrics, classification, normal, stressed) -> str:
    lines = [
        f"# Evaluation Report — {manifest['run_id']}",
        "",
        f"- Strategy: `{manifest['strategy_id']}` v{manifest['strategy_version']}",
        f"- Starting capital: {metrics['starting_capital']}",
        f"- Ending balance: {metrics['ending_balance']}",
        f"- Ending equity: {metrics['ending_equity']}",
        f"- Net equity PnL: {metrics['net_equity_pnl']} ({100*metrics['pct_return']:.4f}%)",
        f"- Days above initial equity: {metrics['days_above_initial_equity']} / {metrics['n_trading_days']}",
        f"- Days below initial equity: {metrics['days_below_initial_equity']}",
        f"- Max drawdown (abs): {metrics['max_drawdown_abs']}",
        f"- Trade count: {metrics['trade_count']}",
        f"- Profit factor: {metrics['profit_factor']}",
        f"- Commission total: {metrics['commission_total']}",
        f"- Financing coverage: {metrics['financing_coverage']}",
        f"- Open positions at end: {metrics['open_positions_at_end']}",
        f"- Classification: **{classification['classification']}** ({classification['reason']})",
        "",
        "## Assumptions",
        "",
    ]
    for a in classification.get("assumptions") or []:
        lines.append(f"- {a}")
    lines.extend(["", "## Modeling limitations", ""])
    for lim in metrics.get("modeling_limitations") or []:
        lines.append(f"- {lim}")
    lines.extend(
        [
            "",
            "## Fingerprints",
            "",
            f"- result_fingerprint: `{manifest['result_fingerprint']}`",
            f"- input_data_fingerprint: `{manifest['input_data_fingerprint']}`",
            f"- quote_data_fingerprint: `{manifest['quote_data_fingerprint']}`",
            f"- normal economic_fingerprint: `{normal.economic_fingerprint}`",
        ]
    )
    if stressed is not None:
        lines.append(f"- stressed economic_fingerprint: `{stressed.economic_fingerprint}`")
    lines.append("")
    return "\n".join(lines)
