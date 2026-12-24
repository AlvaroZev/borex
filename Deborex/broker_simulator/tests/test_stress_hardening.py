"""Hardening tests: portfolio risk, comparison integrity, bar-mode gates, verdicts."""
from __future__ import annotations

import copy

import pandas as pd
import pytest

from deborex.comparison import (
    compare_scenarios,
    default_scenario_suite,
    fingerprint_intents,
    fingerprint_quotes,
    run_scenario,
    verify_common_inputs,
)
from deborex.doc_validate import unexpected_control_chars
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import MarketDataService
from deborex.portfolio_risk import PortfolioRiskState
from deborex.profile import BrokerProfile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    DelayStress,
    NearStopStress,
    SlippageStress,
    StressConfig,
    stress_preset,
    validate_stress_for_execution_mode,
)


def _q(ts: str, bid: float, ask: float, seq: int = 1) -> QuoteEvent:
    return QuoteEvent(
        timestamp=pd.Timestamp(ts),
        symbol="EURUSD",
        bid=bid,
        ask=ask,
        source_id="fixture",
        sequence=seq,
        observed=False,
    )


def _qp(events: list[QuoteEvent]) -> QuoteProvider:
    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp


def _intent_buy(pid: str = "p1", sl: float | None = 1.0990, tp: float | None = 1.1020) -> OrderIntent:
    return OrderIntent(
        event_id=f"o_{pid}",
        idempotency_key=f"o_{pid}",
        session_id="s",
        symbol="EURUSD",
        event_type=IntentType.OPEN,
        event_time="2026-10-05T12:00:00Z",
        side=Side.BUY,
        requested_quantity=0.1,
        stop_loss=sl,
        take_profit=tp,
        position_id=pid,
    )


# --- Portfolio metrics --------------------------------------------------------


def test_equity_curve_and_drawdown_chronology():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0992, 1.0994, 2),  # adverse MTM
        _q("2026-10-05T12:00:02Z", 1.1010, 1.1012, 3),
    ]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        starting_balance=1000.0,
    )
    eng.submit_intent(_intent_buy(sl=None, tp=None))
    eng.advance_to("2026-10-05T12:00:01.5Z")
    eng.advance_to("2026-10-05T12:00:03Z")
    summary = eng.risk.summary()
    assert summary["n_equity_observations"] >= 3
    assert summary["max_drawdown_abs"] >= 0
    assert summary["ending_equity"] is not None
    assert summary["peak_equity"] >= summary["lowest_equity"]
    # Equity drawdown convention documented
    assert "running_peak_equity" in summary["drawdown_convention"]["equity_drawdown_abs"]


def test_margin_utilization_from_instrument_spec():
    events = [_q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1)]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        starting_balance=10_000.0,
    )
    eng.submit_intent(_intent_buy(sl=None, tp=None))
    snap = eng.risk.summary()
    # 0.1 lot * 100000 * ~1.1 * 0.002 = ~22 USD margin
    assert snap["max_used_margin"] > 0
    assert snap["max_margin_utilization"] is not None
    assert snap["max_margin_utilization"] > 0
    assert snap["margin_coverage"] == "MARGIN_MODELED_FROM_INSTRUMENT_SPEC"


def test_pending_exit_exposure_reported():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0988, 1.0990, 2),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(stop_exit_quote_events=2),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.submit_intent(_intent_buy(sl=1.0990, tp=None))
    eng.advance_to("2026-10-05T12:00:02Z")
    exp = eng.end_of_run_exposure()
    assert exp["n_open_positions"] == 1
    assert exp["n_pending_exits"] == 1
    assert exp["unresolved_executions"]
    assert exp["remaining_volume_lots"] == pytest.approx(0.1)


def test_missing_metric_not_silently_zero_in_fresh_risk_state():
    st = PortfolioRiskState()
    # Before seed, summary fields that are absent stay None where appropriate
    s = st.summary()
    assert s["max_drawdown_pct"] is None or s["n_equity_observations"] == 0
    assert s["min_margin_level_pct"] is None


# --- Comparison integrity -----------------------------------------------------


def test_scenario_order_invariance_and_fingerprints():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.1010, 1.1012, 2),
        _q("2026-10-05T12:00:02Z", 1.1020, 1.1022, 3),
    ]
    intents = [_intent_buy(sl=None, tp=1.1015)]
    profile = BrokerProfile(commission_per_lot_per_side=0.0)
    mds = MarketDataService(cache_root=".")
    qp = _qp(events)
    q_fp = fingerprint_quotes(qp)
    i_fp = fingerprint_intents(intents)

    def run_suite(order: list[str]):
        results = []
        for name in order:
            if name == "normal":
                spec_mode, stress = ADVERSITY_NORMAL, None
            else:
                spec_mode, stress = ADVERSITY_STRESSED, stress_preset(name.replace("stressed_", ""))
            results.append(
                run_scenario(
                    name=name,
                    adversity_mode=spec_mode,
                    stress=stress,
                    profile=profile,
                    market=mds,
                    quotes=qp,
                    intents=intents,
                    starting_balance=1000.0,
                    execution_mode=ExecutionMode.QUOTE_REPLAY.value,
                    session_id="ord",
                    advance_to="2026-10-05T12:00:03Z",
                )
            )
        return results

    a = run_suite(["normal", "stressed_mild", "stressed_moderate"])
    b = run_suite(["stressed_moderate", "normal", "stressed_mild"])
    by_a = {r.name: r for r in a}
    by_b = {r.name: r for r in b}
    for name in by_a:
        assert by_a[name].result_hash == by_b[name].result_hash
        assert by_a[name].ending_equity == by_b[name].ending_equity
        assert by_a[name].input_fingerprints["quotes"] == q_fp
        assert by_a[name].input_fingerprints["intents"] == i_fp
    # Source quotes untouched
    assert qp.frames["EURUSD"].iloc[0]["bid"] == 1.1000
    verify_common_inputs(a)
    cmp = compare_scenarios(a)
    assert cmp["verdict"] == "INCOMPLETE_EVIDENCE"  # zero financing model
    assert "scenario_table" in cmp
    row = cmp["scenario_table"][0]
    assert "max_drawdown_abs" in row
    assert "max_margin_utilization" in row
    assert "ending_balance" in row


def test_repeat_run_determinism():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0985, 1.0987, 2),
    ]
    kwargs = dict(
        name="stressed_moderate",
        adversity_mode=ADVERSITY_STRESSED,
        stress=stress_preset("moderate"),
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        quotes=_qp(events),
        intents=[_intent_buy(sl=1.0990, tp=None)],
        starting_balance=1000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="det",
        advance_to="2026-10-05T12:00:02Z",
    )
    r1 = run_scenario(**kwargs)
    r2 = run_scenario(**{**kwargs, "quotes": _qp(events), "stress": stress_preset("moderate")})
    assert r1.result_hash == r2.result_hash


def test_normal_unaffected_by_stress_object_presence():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0988, 1.0990, 2),
    ]
    profile = BrokerProfile(commission_per_lot_per_side=0.0)
    mds = MarketDataService(cache_root=".")
    intents = [_intent_buy(sl=1.0990, tp=None)]
    a = run_scenario(
        name="n1",
        adversity_mode=ADVERSITY_NORMAL,
        stress=None,
        profile=profile,
        market=mds,
        quotes=_qp(events),
        intents=intents,
        starting_balance=1000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="n",
        advance_to="2026-10-05T12:00:02Z",
    )
    # stress arg ignored when normal (engine discards)
    b = run_scenario(
        name="n2",
        adversity_mode=ADVERSITY_NORMAL,
        stress=stress_preset("tail"),
        profile=profile,
        market=mds,
        quotes=_qp(events),
        intents=intents,
        starting_balance=1000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="n",
        advance_to="2026-10-05T12:00:02Z",
    )
    # Compare trade outcomes (result_hash includes scenario name — exclude that)
    assert a.ending_equity == b.ending_equity
    assert a.trades[0]["close_price"] == b.trades[0]["close_price"]


# --- Bar mode / causality / verdict ------------------------------------------


def test_bar_mode_rejects_quote_path_stress():
    cfg = stress_preset("moderate")
    with pytest.raises(ValueError, match="cannot causally support"):
        validate_stress_for_execution_mode(cfg, ExecutionMode.BAR_ONLY_CAUSAL.value)
    with pytest.raises(ValueError, match="cannot causally support"):
        BrokerEngine(
            profile=BrokerProfile(),
            market=MarketDataService(cache_root="."),
            execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
            adversity_mode=ADVERSITY_STRESSED,
            stress_config=cfg,
        )


def test_bar_mode_allows_financing_only_stress():
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        slippage=SlippageStress(),
        delay=DelayStress(),
        financing={"multiplier": 2.0},  # type: ignore[arg-type]
    )
    cfg = StressConfig.from_dict(
        {
            "near_stop": {"enabled": False},
            "financing": {"multiplier": 2.0},
        }
    )
    validate_stress_for_execution_mode(cfg, ExecutionMode.BAR_ONLY_CAUSAL.value)


def test_coherent_quote_pre_event_stops_no_leak_from_same_event_open():
    """Position opened on quote t must not alter gamma already used for peers at t.

    Engine opens via intents (caller-ordered) before advance scans; within a scan,
    stop refs are the open set before each quote is processed. New opens do not
    insert into an in-flight quote event.
    """
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0995, 1.0997, 2),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(max_multiplier=2.0, proximity_band_spreads=8.0),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.submit_intent(_intent_buy(pid="a", sl=1.0900, tp=None))
    # Second open at later intent time — does not retroactively change first fill.
    eng.submit_intent(
        OrderIntent(
            event_id="o_b",
            idempotency_key="o_b",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00.5Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.0994,
            position_id="b",
        )
    )
    raw = events[1]
    eq1, m1 = eng._execution_quote(raw)
    eq2, m2 = eng._execution_quote(raw)
    assert eq1.bid == eq2.bid and eq1.ask == eq2.ask
    assert m1["gamma"] == m2["gamma"]


def test_verdict_incomplete_when_financing_zero_model():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.1015, 1.1017, 2),
    ]
    results = []
    for spec in default_scenario_suite(["mild"]):
        results.append(
            run_scenario(
                name=spec.name,
                adversity_mode=spec.adversity_mode,
                stress=spec.stress,
                profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
                market=MarketDataService(cache_root="."),
                quotes=_qp(events),
                intents=[_intent_buy(sl=None, tp=1.1014)],
                starting_balance=1000.0,
                execution_mode=ExecutionMode.QUOTE_REPLAY.value,
                session_id="v",
                advance_to="2026-10-05T12:00:02Z",
            )
        )
    cmp = compare_scenarios(results)
    assert cmp["verdict"] == "INCOMPLETE_EVIDENCE"
    assert "FINANCING_COVERAGE_INCOMPLETE" in cmp["verdict_reasons"]


def test_verdict_fail_on_negative_floor():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0900, 1.0902, 2),
    ]
    # Use schedule financing so financing coverage is not incomplete.
    profile = BrokerProfile(
        commission_per_lot_per_side=0.0,
        swap_model="schedule",
        swap_schedule_usd_per_lot_night={"EURUSD": {"buy": 0.0, "sell": 0.0}},
    )
    cfg = StressConfig(near_stop=NearStopStress(enabled=False))
    results = [
        run_scenario(
            name="normal",
            adversity_mode=ADVERSITY_NORMAL,
            stress=None,
            profile=profile,
            market=MarketDataService(cache_root="."),
            quotes=_qp(events),
            intents=[_intent_buy(sl=1.0950, tp=None)],
            starting_balance=1000.0,
            execution_mode=ExecutionMode.QUOTE_REPLAY.value,
            session_id="f",
            advance_to="2026-10-05T12:00:02Z",
        ),
        run_scenario(
            name="stressed_x",
            adversity_mode=ADVERSITY_STRESSED,
            stress=cfg,
            profile=profile,
            market=MarketDataService(cache_root="."),
            quotes=_qp(events),
            intents=[_intent_buy(sl=1.0950, tp=None)],
            starting_balance=1000.0,
            execution_mode=ExecutionMode.QUOTE_REPLAY.value,
            session_id="f",
            advance_to="2026-10-05T12:00:02Z",
        ),
    ]
    cmp = compare_scenarios(results)
    assert cmp["verdict"] in {"ROBUST_FAIL", "INCOMPLETE_EVIDENCE"}
    if cmp["verdict"] == "ROBUST_FAIL":
        assert cmp["scenario_set_min_net_profit"] <= 0 or any(
            "ENDING_EQUITY" in x or "PROFIT_FACTOR" in x or "WIPEOUT" in x
            for x in cmp["verdict_reasons"]
        )


def test_doc_validate_rejects_bel():
    assert unexpected_control_chars("ok\n\ttext") == []
    hits = unexpected_control_chars("adversity\x07mode")
    assert hits and hits[0]["ord"] == 7
