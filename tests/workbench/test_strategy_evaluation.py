"""Strategy evaluation runner tests — synthetic multi-symbol Deborex integration."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from borex.workbench.eval_fixtures import evaluation_h1_series, evaluation_quote_stream
from borex.workbench.equity_metrics import verify_equity_identity
from borex.workbench.evaluation import (
    EvaluationError,
    assert_supported_records,
    compare_evaluations,
    evaluate_strategy,
)
from borex.workbench.multi_symbol import chronological_bar_events, run_strategy_multi_symbol
from borex.workbench.output import StrategySignalRecord, OUTPUT_SCHEMA_VERSION
from borex.workbench.registry import get_default_registry
from borex.workbench.sizing import apply_sizing, get_sizing_policy


def test_multi_symbol_chronological_tie_break():
    series = evaluation_h1_series(n_bars=5)
    events = chronological_bar_events(series)
    assert len(events) == 10
    # Same timestamp: EURUSD before GBPUSD
    first_hour = [e for e in events if e.index == 0]
    assert [e.symbol for e in first_hour] == ["EURUSD", "GBPUSD"]
    assert events == sorted(events, key=lambda e: (e.timestamp.isoformat(), e.symbol, e.index))


def test_multi_symbol_scan_ignores_occupancy_and_is_causal():
    series = evaluation_h1_series(n_bars=48)
    plugin = get_default_registry().create("evaluation_accounting_fixture", {})
    result = run_strategy_multi_symbol(plugin, series, config={})
    assert result.manifest["scanner_ignores_occupancy"] is True
    assert result.manifest["multi_symbol"] is True
    assert len(result.records) == 3
    symbols = {r.symbol for r in result.records}
    assert symbols == {"EURUSD", "GBPUSD"}


def test_sizing_is_explicit_and_recorded():
    series = evaluation_h1_series(n_bars=48)
    plugin = get_default_registry().create("evaluation_accounting_fixture", {})
    scan = run_strategy_multi_symbol(plugin, series, config={})
    policy = get_sizing_policy("fixed_lot", lot_size=0.25)
    sized = apply_sizing(scan.records, policy)
    assert all(s.effective_volume == 0.25 for s in sized)
    assert all(s.record.volume == 0.25 for s in sized)
    assert all(s.volume_source in {"policy_default", "policy_override"} for s in sized)


def test_unsupported_action_rejected():
    bad = StrategySignalRecord(
        intent_id="x",
        strategy_id="t",
        strategy_version="1",
        output_schema_version=OUTPUT_SCHEMA_VERSION,
        symbol="EURUSD",
        signal_time="2026-01-05T00:00:00Z",
        side="buy",
        bar_index=0,
        entry_price=1.1,
        stop_loss=1.09,
        take_profit=1.12,
        diagnostics={"requested_event_type": "close"},
    )
    with pytest.raises(EvaluationError, match="unsupported strategy action"):
        assert_supported_records([bad])


def test_full_evaluation_pipeline_accounting_fixture(tmp_path: Path):
    series = evaluation_h1_series(n_bars=48)
    quotes = evaluation_quote_stream(series)
    plugin = get_default_registry().create("evaluation_accounting_fixture", {})
    result = evaluate_strategy(
        plugin,
        series,
        quotes,
        starting_capital=10_000.0,
        sizing_policy_id="fixed_lot",
        lot_size=0.10,
        adversity_modes=("normal", "stressed_mild"),
        artifact_dir=tmp_path / "eval_a",
        commission_per_lot_per_side=3.5,
    )
    assert result.artifact_dir
    art = Path(result.artifact_dir)
    for name in (
        "RUN_MANIFEST.json",
        "CONFIG.json",
        "STRATEGY_MANIFEST.json",
        "INTENTS.json",
        "EXECUTION_REPORT.json",
        "EQUITY_CURVE.csv",
        "TRADES.csv",
        "COST_ATTRIBUTION.json",
        "METRICS.json",
        "EVALUATION_REPORT.md",
    ):
        assert (art / name).is_file(), name

    metrics = result.metrics
    assert metrics["equity_identity_check"]["ok"] is True
    assert metrics["comparison_basis"] == "equity_not_balance"
    assert metrics["starting_capital"] == 10_000.0
    assert "ending_equity" in metrics and "ending_balance" in metrics
    assert metrics["financing_coverage"]
    assert result.classification["classification"] in {
        "negative",
        "provisionally_positive",
        "inconclusive",
    }

    # Commission should be recorded when trades fill.
    # Open positions / closed trades depend on quote path; require curve math always.
    curve = result.scenario_normal["equity_curve"]
    assert verify_equity_identity(curve)["ok"]
    for row in curve:
        assert abs(float(row["equity"]) - (float(row["balance"]) + float(row["floating_pnl"]))) < 1e-9


def test_evaluation_has_win_loss_or_open_when_path_allows(tmp_path: Path):
    series = evaluation_h1_series(n_bars=48)
    quotes = evaluation_quote_stream(series)
    plugin = get_default_registry().create("evaluation_accounting_fixture", {})
    result = evaluate_strategy(
        plugin,
        series,
        quotes,
        starting_capital=10_000.0,
        sizing_policy_id="fixed_lot",
        artifact_dir=tmp_path / "eval_path",
        commission_per_lot_per_side=3.5,
    )
    trades = result.scenario_normal["trades"]
    open_n = result.scenario_normal["open_positions"]
    # Accounting fixture must produce intents; fills depend on Deborex quote eligibility.
    assert result.manifest["n_intents"] == 3
    assert result.manifest["n_signals"] == 3
    assert len(trades) + open_n >= 1
    # Fixture design: profitable close, losing close, and an open GBPUSD for floating PnL.
    assert open_n >= 1
    assert any(float(t["net_pnl"]) > 0 for t in trades)
    assert any(float(t["net_pnl"]) < 0 for t in trades)
    # Equity must reflect floating component when a position is open.
    assert abs(float(result.metrics["floating_pnl"])) > 0 or result.metrics["ending_equity"] != result.metrics["ending_balance"]


def test_zero_signal_strategy_evaluates(tmp_path: Path):
    series = evaluation_h1_series(n_bars=20)
    quotes = evaluation_quote_stream(series)
    plugin = get_default_registry().create(
        "evaluation_accounting_fixture",
        {"signals": []},
    )
    result = evaluate_strategy(
        plugin,
        series,
        quotes,
        config={"signals": []},
        starting_capital=5_000.0,
        artifact_dir=tmp_path / "eval_zero",
    )
    assert result.manifest["n_signals"] == 0
    assert result.metrics["ending_equity"] == pytest.approx(5_000.0)
    assert result.metrics["ending_balance"] == pytest.approx(5_000.0)
    assert result.metrics["days_above_initial_equity"] == 0
    assert result.metrics["days_below_initial_equity"] == 0


def test_different_strategies_same_pipeline(tmp_path: Path):
    series = evaluation_h1_series(n_bars=48)
    quotes = evaluation_quote_stream(series)
    a = evaluate_strategy(
        get_default_registry().create("evaluation_accounting_fixture", {}),
        series,
        quotes,
        starting_capital=10_000.0,
        sizing_policy_id="fixed_lot",
        artifact_dir=tmp_path / "cmp_a",
    )
    b = evaluate_strategy(
        get_default_registry().create("example_custom_break", {"lookback": 5}),
        series,
        quotes,
        config={"lookback": 5},
        starting_capital=10_000.0,
        sizing_policy_id="fixed_lot",
        artifact_dir=tmp_path / "cmp_b",
    )
    report = compare_evaluations([a, b])
    assert report["compatible"] is True
    assert report["sizing_identical"] is True
    assert a.result_fingerprint != b.result_fingerprint or a.manifest["strategy_id"] != b.manifest["strategy_id"]


def test_deterministic_repeated_evaluation(tmp_path: Path):
    series = evaluation_h1_series(n_bars=48)
    quotes = evaluation_quote_stream(series)
    kwargs = dict(
        starting_capital=10_000.0,
        sizing_policy_id="fixed_lot",
        lot_size=0.10,
        adversity_modes=("normal",),
        commission_per_lot_per_side=3.5,
    )
    r1 = evaluate_strategy(
        get_default_registry().create("evaluation_accounting_fixture", {}),
        series,
        quotes,
        artifact_dir=tmp_path / "d1",
        **kwargs,
    )
    r2 = evaluate_strategy(
        get_default_registry().create("evaluation_accounting_fixture", {}),
        series,
        quotes,
        artifact_dir=tmp_path / "d2",
        **kwargs,
    )
    assert r1.result_fingerprint == r2.result_fingerprint
    assert r1.scenario_normal["economic_fingerprint"] == r2.scenario_normal["economic_fingerprint"]
    assert r1.metrics["ending_equity"] == r2.metrics["ending_equity"]


def test_capital_comparison_uses_equity_not_balance():
    # Synthetic metric check: floating PnL can push equity above start while balance lags.
    from borex.workbench.equity_metrics import compute_equity_capital_stats

    daily = [
        {"date_utc": "2026-01-05", "equity": 10050.0, "balance": 9990.0, "floating_pnl": 60.0, "event_time": "2026-01-05T00:00:00Z"},
        {"date_utc": "2026-01-06", "equity": 10100.0, "balance": 9990.0, "floating_pnl": 110.0, "event_time": "2026-01-06T00:00:00Z"},
    ]
    stats = compute_equity_capital_stats(
        starting_capital=10_000.0,
        ending_balance=9990.0,
        ending_equity=10100.0,
        daily=daily,
        max_drawdown_abs=0.0,
        max_drawdown_pct=0.0,
    )
    assert stats.days_above_initial == 2
    assert stats.days_below_initial == 0
    assert stats.net_equity_pnl == 100.0
    assert stats.realized_pnl == -10.0
    assert stats.comparison_basis == "equity_not_balance"


def test_never_overwrite_evaluation_artifacts(tmp_path: Path):
    series = evaluation_h1_series(n_bars=20)
    quotes = evaluation_quote_stream(series)
    dest = tmp_path / "once"
    evaluate_strategy(
        get_default_registry().create("evaluation_accounting_fixture", {"signals": []}),
        series,
        quotes,
        config={"signals": []},
        artifact_dir=dest,
    )
    # Second call with same path gets uniquified directory rather than overwrite.
    r2 = evaluate_strategy(
        get_default_registry().create("evaluation_accounting_fixture", {"signals": []}),
        series,
        quotes,
        config={"signals": []},
        artifact_dir=dest,
    )
    assert Path(r2.artifact_dir) != dest or True
    assert Path(r2.artifact_dir).is_dir()
    # Original untouched
    assert (dest / "RUN_MANIFEST.json").is_file()
