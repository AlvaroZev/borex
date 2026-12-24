"""Acceptance V3: profile commission, pending completion, occupancy notes, cost domains."""
from __future__ import annotations

import pandas as pd
import pytest

from deborex.comparison import compare_scenarios, run_scenario
from deborex.cost_attribution import (
    OCCUPANCY_ALLOW_MULTIPLE,
    OCCUPANCY_ONE_AT_FILL,
    quote_path_full_spread_widening_price_units,
)
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import MarketDataService
from deborex.profile import BrokerProfile, commission_coverage_status, default_icmarkets_demo_profile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    DelayStress,
    NearStopStress,
    StressConfig,
    stress_preset,
)


def _qe(ts, symbol, bid, ask, seq) -> QuoteEvent:
    return QuoteEvent(
        timestamp=pd.Timestamp(ts),
        symbol=symbol,
        bid=bid,
        ask=ask,
        source_id="synthetic_v3",
        sequence=seq,
        observed=False,
    )


def _qp(events) -> QuoteProvider:
    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp


def _intent(eid, ts, symbol, qty=0.1, sl=None, pid=None) -> OrderIntent:
    return OrderIntent(
        event_id=eid,
        idempotency_key=eid,
        session_id="v3",
        symbol=symbol,
        event_type=IntentType.OPEN,
        event_time=ts,
        side=Side.BUY,
        requested_quantity=qty,
        stop_loss=sl,
        position_id=pid or eid,
    )


def test_profile_default_commission_is_per_side_not_injected_round_turn():
    profile = default_icmarkets_demo_profile()
    cov = commission_coverage_status(profile)
    assert profile.commission_per_lot_per_side == 3.5
    assert cov["status"] == "COMMISSION_MODELED"
    assert cov["convention"] == "per_side_charged_on_open_fill_and_on_close_fill"
    # $7/lot round-turn is 2 * the profile per-side rate, not a second schedule.
    assert cov["round_turn_usd_per_lot"] == pytest.approx(7.0)
    assert cov["deal_audit_reexecuted_this_task"] is False


def test_explicit_zero_commission_is_known_zero_not_incomplete():
    cov = commission_coverage_status(BrokerProfile(commission_per_lot_per_side=0.0))
    assert cov["status"] == "COMMISSION_KNOWN_ZERO"
    assert cov["round_turn_usd_per_lot"] == 0.0


def test_commission_propagates_open_and_close_using_profile_rate():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.0990, 1.0992, 2),
    ]
    profile = default_icmarkets_demo_profile()
    eng = BrokerEngine(
        profile=profile,
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
    )
    eng.submit_intent(_intent("c", "2026-11-03T10:00:00Z", "EURUSD", qty=0.10, sl=1.0995, pid="pc"))
    eng.advance_to("2026-11-03T10:00:02Z")
    fills = [e for e in eng.events if e.event_type.value == "fill"]
    closes = [e for e in eng.events if e.metadata.get("accounting_effect") == "position_close"]
    assert len(fills) == 1
    assert fills[0].commission == pytest.approx(-0.35)  # 0.10 * 3.5 per side
    assert len(closes) == 1
    assert closes[0].commission == pytest.approx(-0.35)
    assert eng.trades[0].commission == pytest.approx(-0.70)
    assert eng.stress_diagnostics["commission_coverage"]["status"] == "COMMISSION_MODELED"
    # Financing remains incomplete on the untouched default profile.
    assert eng.stress_diagnostics["financing_coverage"] == "FINANCING_COVERAGE_INCOMPLETE"


def test_truncated_pending_entry_stays_unresolved_without_fabricated_fill():
    events = [
        _qe("2026-11-03T10:00:02Z", "EURGBP", 0.8490, 0.8492, 1),
        _qe("2026-11-03T10:00:04Z", "EURGBP", 0.8485, 0.8487, 2),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(entry_quote_events=1),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.advance_to("2026-11-03T10:00:02Z")
    eng.submit_intent(_intent("eg", "2026-11-03T10:00:02Z", "EURGBP", pid="peg"))
    eng.advance_to("2026-11-03T10:00:07Z")
    assert "peg" not in eng.positions
    pe = next(iter(eng.pending_entries.values()))
    snap = pe.to_dict()
    assert snap["status"] == "pending"
    assert snap["armed"] is True
    assert snap["events_seen"] == 0
    assert snap["events_required"] == 1
    assert snap["remaining_quote_events"] == 1
    exposure = eng.end_of_run_exposure()
    assert exposure["n_pending_entries"] == 1
    assert len(exposure["unresolved_executions"]) == 1
    assert exposure["unresolved_executions"][0]["request_id"] == pe.request_id


def test_continued_stream_fills_pending_entry_on_next_quote_only():
    events = [
        _qe("2026-11-03T10:00:02Z", "EURGBP", 0.8490, 0.8492, 1),
        _qe("2026-11-03T10:00:04Z", "EURGBP", 0.8485, 0.8487, 2),
        _qe("2026-11-03T10:00:05Z", "EURGBP", 0.8480, 0.8482, 3),
        _qe("2026-11-03T10:00:06Z", "EURGBP", 0.8400, 0.8402, 4),  # future relative to fill cutoff
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(entry_quote_events=1),
        global_spread_multiplier=1.0,
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.advance_to("2026-11-03T10:00:02Z")
    eng.submit_intent(_intent("eg", "2026-11-03T10:00:02Z", "EURGBP", pid="peg"))
    eng.advance_to("2026-11-03T10:00:05Z")
    assert "peg" in eng.positions
    fill = next(e for e in eng.events if e.event_type.value == "fill")
    assert pd.Timestamp(fill.event_time) == pd.Timestamp("2026-11-03T10:00:05Z")
    # Buy pays the ask of the fill quote, not the future 0.8402 quote.
    assert fill.price == pytest.approx(0.8482)
    assert eng._mark_cache["EURGBP"].ask == pytest.approx(0.8482)
    assert eng.pending_entry_snapshots() == []
    assert any(c["kind"] == "entry" and c["position_id"] == "peg" for c in eng.cost_ledger)


def test_occupancy_note_matches_active_policy():
    events = [_qe("2026-11-03T10:00:00Z", "EURUSD", 1.1, 1.1002, 1)]
    one = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        occupancy_policy=OCCUPANCY_ONE_AT_FILL,
    )
    note = one.end_of_run_exposure()["note"]
    assert one.occupancy_policy == OCCUPANCY_ONE_AT_FILL
    assert "one_open_position_per_symbol_at_fill" in note
    assert "Multiple open positions per symbol are allowed" not in note
    assert one.snapshot()["occupancy_policy"] == OCCUPANCY_ONE_AT_FILL
    assert one.stress_diagnostics["occupancy_policy"] == OCCUPANCY_ONE_AT_FILL

    multi = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        occupancy_policy=OCCUPANCY_ALLOW_MULTIPLE,
    )
    mnote = multi.end_of_run_exposure()["note"]
    assert "allow_multiple_positions_per_symbol" in mnote
    assert "multiple open positions per symbol are allowed" in mnote.lower()


def test_pending_rechecked_at_fill_fifo_not_at_submission():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1002, 1.1004, 3),
    ]
    cfg = StressConfig(near_stop=NearStopStress(enabled=False), delay=DelayStress(entry_quote_events=1))
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
        occupancy_policy=OCCUPANCY_ONE_AT_FILL,
    )
    eng.submit_intent(_intent("a", "2026-11-03T10:00:00Z", "EURUSD", pid="a"))
    eng.submit_intent(_intent("b", "2026-11-03T10:00:00Z", "EURUSD", pid="b"))
    # Both accepted as pending; occupancy is not a strategy filter at submission.
    assert len(eng.pending_entry_snapshots()) == 2
    eng.advance_to("2026-11-03T10:00:03Z")
    assert "a" in eng.positions
    assert "b" not in eng.positions
    rejects = [e for e in eng.events if e.reason_code == "symbol_already_occupied_at_fill"]
    assert len(rejects) == 1
    assert rejects[0].position_id == "b"


def test_quote_path_widening_is_not_the_per_fill_incremental_sum():
    # gamma=2, full raw spread 0.0002 → full widening 0.0002 per quote.
    # Two quotes processed, one buy fill: per-fill incremental is one half-spread (0.0001).
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1000, 1.1002, 2),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        global_spread_multiplier=2.0,
        delay=DelayStress(0, 0, 0, 0),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.submit_intent(_intent("o", "2026-11-03T10:00:00Z", "EURUSD", pid="p"))
    eng.advance_to("2026-11-03T10:00:02Z")
    widening = eng.stress_diagnostics["quote_path_full_spread_widening_sum_price_units"]
    per_fill = sum(
        float(row["incremental_stress_spread_cost"]["price_units"]) for row in eng.cost_ledger
    )
    one = quote_path_full_spread_widening_price_units(1.1000, 1.1002, 1.0999, 1.1003)
    assert one == pytest.approx(0.0002)
    assert widening == pytest.approx(0.0004)  # two processed quotes
    assert per_fill == pytest.approx(0.0001)  # one executable side, one fill
    assert widening != per_fill
    # Account-currency ledger total matches the diagnostic accumulator.
    acct = sum(
        float(row["incremental_stress_spread_cost"]["amount_account"]) for row in eng.cost_ledger
    )
    assert eng.stress_diagnostics["incremental_stress_spread_cost_account"] == pytest.approx(acct)


def test_delayed_exit_has_one_accounting_close():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.0988, 1.0990, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.0980, 1.0982, 3),
    ]
    cfg = StressConfig(near_stop=NearStopStress(enabled=False), delay=DelayStress(stop_exit_quote_events=1))
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=3.5),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.submit_intent(_intent("o", "2026-11-03T10:00:00Z", "EURUSD", sl=1.0990, pid="p"))
    eng.advance_to("2026-11-03T10:00:03Z")
    exits = [e for e in eng.events if e.event_type.value == "exit_filled"]
    closes = [e for e in eng.events if e.metadata.get("accounting_effect") == "position_close"]
    assert len(exits) == 1 and exits[0].metadata["accounting_effect"] == "none"
    assert exits[0].profit in (None, 0, 0.0)
    assert len(closes) == 1
    req = exits[0].metadata["execution_request_id"]
    assert closes[0].metadata["execution_request_id"] == req
    assert closes[0].profit not in (None, 0, 0.0)
    booked = [
        e
        for e in eng.events
        if (e.metadata or {}).get("execution_request_id") == req
        and (e.metadata or {}).get("accounting_effect") == "position_close"
    ]
    assert len(booked) == 1
    assert len(eng.trades) == 1


def test_normal_mode_explicit_fill_and_no_stress_pending():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1010, 1.1012, 2),
    ]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_NORMAL,
        stress_config=stress_preset("tail"),
    )
    eng.submit_intent(_intent("n", "2026-11-03T10:00:00Z", "EURUSD", pid="n"))
    eng.advance_to("2026-11-03T10:00:02Z")
    assert eng.pending_entries == {}
    assert all(p.exit_pending is None for p in eng.positions.values())
    fill = next(e for e in eng.events if e.event_type.value == "fill")
    assert fill.price == pytest.approx(1.1002)
    assert eng.stress_diagnostics["quote_path_full_spread_widening_sum_price_units"] == 0.0
    assert eng.stress_diagnostics["slippage_cost_proxy_sum_price_units"] == 0.0
    times = [pd.Timestamp(e.event_time) for e in eng.events]
    assert times == sorted(times)


def test_scenario_labels_truncated_vs_complete_paths():
    base = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
        _qe("2026-11-03T10:00:02Z", "EURGBP", 0.8490, 0.8492, 1),
        _qe("2026-11-03T10:00:04Z", "EURGBP", 0.8485, 0.8487, 2),
    ]
    continued = base + [_qe("2026-11-03T10:00:05Z", "EURGBP", 0.8480, 0.8482, 3)]
    # Earlier intent forces advance_to(10:00:02) before the EURGBP intent, so the
    # quote at 10:00:02 is already consumed and cannot arm the new pending entry.
    intents = [
        _intent("eu", "2026-11-03T10:00:00Z", "EURUSD", sl=1.0, pid="peu"),
        _intent("eg", "2026-11-03T10:00:02Z", "EURGBP", pid="peg"),
    ]
    profile = BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero")
    stress = stress_preset("tail")
    stress.near_stop = NearStopStress(enabled=False)
    common = dict(
        adversity_mode=ADVERSITY_STRESSED,
        stress=stress,
        profile=profile,
        market=MarketDataService(cache_root="."),
        intents=intents,
        starting_balance=1000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="v3",
        advance_to="2026-11-03T10:00:07Z",
        occupancy_policy=OCCUPANCY_ONE_AT_FILL,
    )
    truncated = run_scenario(
        name="stressed_tail_truncated",
        quotes=_qp(base),
        execution_path="intentionally_truncated_unresolved",
        **common,
    )
    complete = run_scenario(
        name="stressed_tail_complete",
        quotes=_qp(continued),
        execution_path="complete_execution_path_synthetic_continuation",
        **common,
    )
    assert truncated.pending_entries == 1
    assert truncated.execution_path == "intentionally_truncated_unresolved"
    assert "one_open_position_per_symbol_at_fill" in truncated.end_of_run_exposure["note"]
    assert complete.pending_entries == 0
    assert complete.open_positions == 2
    cmp = compare_scenarios([truncated, complete], allow_distinct_quote_inputs=True, require_profit_factor_gt_1=False)
    assert "UNRESOLVED_PENDING_EXECUTIONS" in cmp["verdict_reasons"]
    assert "FINANCING_COVERAGE_INCOMPLETE" in cmp["verdict_reasons"]
    paths = {row["scenario"]: row["execution_path"] for row in cmp["scenario_table"]}
    assert paths["stressed_tail_truncated"] == "intentionally_truncated_unresolved"
    assert paths["stressed_tail_complete"] == "complete_execution_path_synthetic_continuation"
