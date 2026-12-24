"""Acceptance V2: global chronology, occupancy, cost attribution, exit lifecycle."""
from __future__ import annotations

import pandas as pd
import pytest

from deborex.comparison import compare_scenarios, run_scenario
from deborex.cost_attribution import (
    OCCUPANCY_ALLOW_MULTIPLE,
    OCCUPANCY_ONE_AT_FILL,
    attribute_fill_costs,
)
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import MarketDataService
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
)


def _qe(ts: str, symbol: str, bid: float, ask: float, seq: int) -> QuoteEvent:
    return QuoteEvent(
        timestamp=pd.Timestamp(ts),
        symbol=symbol,
        bid=bid,
        ask=ask,
        source_id="synthetic",
        sequence=seq,
        observed=False,
    )


def _qp(events: list[QuoteEvent]) -> QuoteProvider:
    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp


def test_global_quote_order_not_symbol_grouped():
    # Intentionally symbol-grouped input order
    events = [
        _qe("2026-11-03T10:00:04Z", "EURGBP", 0.85, 0.8502, 1),
        _qe("2026-11-03T10:00:03Z", "EURUSD", 1.10, 1.1002, 1),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.101, 1.1012, 2),
        _qe("2026-11-03T10:00:02Z", "EURGBP", 0.851, 0.8512, 2),
    ]
    qp = _qp(events)
    ordered = list(qp.iter_global_between("2026-11-03T10:00:00Z", "2026-11-03T10:00:05Z"))
    times = [q.timestamp for q in ordered]
    assert times == sorted(times)
    # At equal timestamps, symbol ASC: EURGBP before EURUSD at 10:00:02
    at2 = [q for q in ordered if q.timestamp == pd.Timestamp("2026-11-03T10:00:02Z")]
    assert [q.symbol for q in at2] == ["EURGBP", "EURUSD"]


def test_engine_processes_quotes_globally_not_by_symbol_batch():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:00Z", "EURGBP", 0.8500, 0.8502, 1),
        _qe("2026-11-03T10:00:03Z", "EURUSD", 1.0990, 1.0992, 2),
        _qe("2026-11-03T10:00:04Z", "EURGBP", 0.8490, 0.8492, 2),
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
    eng.submit_intent(
        OrderIntent(
            event_id="eg",
            idempotency_key="eg",
            session_id="s",
            symbol="EURGBP",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="peg",
        )
    )
    eng.submit_intent(
        OrderIntent(
            event_id="eu",
            idempotency_key="eu",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="peu",
        )
    )
    eng.advance_to("2026-11-03T10:00:05Z")
    fills = [e for e in eng.events if e.event_type.value == "fill"]
    fill_times = [pd.Timestamp(e.event_time) for e in fills]
    assert fill_times == sorted(fill_times)
    # EURUSD fill at 10:00:03 must not appear after EURGBP fill at 10:00:04 in ledger
    by_pos = {e.position_id: pd.Timestamp(e.event_time) for e in fills}
    if "peu" in by_pos and "peg" in by_pos:
        assert by_pos["peu"] <= by_pos["peg"]


def test_event_ledger_nondecreasing_timestamps():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "GBPUSD", 1.25, 1.2502, 1),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.099, 1.0992, 2),
    ]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.0985,
            position_id="p",
        )
    )
    eng.advance_to("2026-11-03T10:00:03Z")
    times = [pd.Timestamp(e.event_time) for e in eng.events]
    assert times == sorted(times)


def test_intent_at_quote_timestamp_cannot_reuse_consumed_quote():
    """Quotes at T processed in advance_to(T) before intent at T; next quote arms."""
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1002, 1.1004, 3),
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
    # Consume quote at T=10:00:00 first
    eng.advance_to("2026-11-03T10:00:00Z")
    eng.submit_intent(
        OrderIntent(
            event_id="a",
            idempotency_key="a",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="a",
        )
    )
    pe = next(iter(eng.pending_entries.values()))
    assert pe.armed is False
    eng.advance_to("2026-11-03T10:00:01Z")
    pe = eng.pending_entries[pe.request_id]
    assert pe.armed is True
    assert pe.events_seen == 0  # arming quote does not count
    eng.advance_to("2026-11-03T10:00:03Z")
    assert "a" in eng.positions
    fill = next(e for e in eng.events if e.event_type.value == "fill" and e.position_id == "a")
    assert pd.Timestamp(fill.event_time) == pd.Timestamp("2026-11-03T10:00:02Z")


def test_no_future_quote_in_marks():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.10, 1.1002, 1),
        _qe("2026-11-03T10:00:05Z", "EURUSD", 1.20, 1.2002, 2),  # future relative to T=1
    ]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="p",
        )
    )
    eng.advance_to("2026-11-03T10:00:01Z")
    mark = eng._mark_cache["EURUSD"]
    assert mark.bid < 1.15  # must not have applied 10:00:05 quote yet


def test_delayed_exit_lifecycle_stop_pending_fill():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.0988, 1.0990, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.0980, 1.0982, 3),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(stop_exit_quote_events=1),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.0990,
            position_id="p",
        )
    )
    eng.advance_to("2026-11-03T10:00:03Z")
    types = [e.event_type.value for e in eng.events]
    assert "stop_triggered" in types
    assert "exit_pending" in types
    assert "exit_filled" in types or "sl_hit" in types
    assert eng.stress_diagnostics["n_stop_triggers"] == 1
    assert eng.stress_diagnostics["n_delayed_stop_exits"] == 1
    assert len(eng.exit_lifecycle) == 1
    assert eng.exit_lifecycle[0]["execution_request_id"]
    assert eng.exit_lifecycle[0]["status"] == "filled"


def test_occupancy_one_open_rejects_second_at_fill():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1002, 1.1004, 3),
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
        occupancy_policy=OCCUPANCY_ONE_AT_FILL,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="a",
            idempotency_key="a",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="a",
        )
    )
    # Force immediate first fill by setting delay 0 temporarily then restore — open a with delay path:
    # With delay=1, both pending; first fill occupies; second rejected at fill.
    eng.submit_intent(
        OrderIntent(
            event_id="b",
            idempotency_key="b",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="b",
        )
    )
    eng.advance_to("2026-11-03T10:00:03Z")
    assert "a" in eng.positions
    assert "b" not in eng.positions
    assert any(e.reason_code == "symbol_already_occupied_at_fill" for e in eng.events)


def test_cost_attribution_account_currency_and_no_double_debit_identity():
    def qta(quote, amount, when=None, pair_exit=None, pair_base=None):
        return float(amount), True, {"conversion": "identity"}

    attr = attribute_fill_costs(
        symbol="EURUSD",
        side=Side.BUY,
        volume=0.1,
        raw_bid=1.1000,
        raw_ask=1.1002,
        exec_bid=1.0999,
        exec_ask=1.1003,
        fill_price=1.1003,
        kind="entry",
        when=None,
        quote_to_account=qta,
        account_currency="USD",
        slippage_price_delta=0.0,
    )
    # baseline half spread = 0.0001; cash = 0.0001 * 0.1 * 100000 = 1.0
    assert attr["baseline_half_spread_cost"]["amount_account"] == pytest.approx(1.0)
    # incremental ask 1.1003 - 1.1002 = 0.0001 → another $1
    assert attr["incremental_stress_spread_cost"]["amount_account"] == pytest.approx(1.0)
    assert attr["coverage"] == "OK"


def test_grouped_vs_interleaved_input_equivalence():
    grouped = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.10, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.101, 1.1012, 2),
        _qe("2026-11-03T10:00:00Z", "GBPUSD", 1.25, 1.2502, 1),
        _qe("2026-11-03T10:00:01Z", "GBPUSD", 1.251, 1.2512, 2),
    ]
    interleaved = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.10, 1.1002, 1),
        _qe("2026-11-03T10:00:00Z", "GBPUSD", 1.25, 1.2502, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.101, 1.1012, 2),
        _qe("2026-11-03T10:00:01Z", "GBPUSD", 1.251, 1.2512, 2),
    ]
    intents = [
        OrderIntent(
            event_id="e",
            idempotency_key="e",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            take_profit=1.1009,
            position_id="p",
        )
    ]
    r1 = run_scenario(
        name="g",
        adversity_mode=ADVERSITY_NORMAL,
        stress=None,
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        quotes=_qp(grouped),
        intents=intents,
        starting_balance=1000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="eq",
        advance_to="2026-11-03T10:00:02Z",
    )
    r2 = run_scenario(
        name="i",
        adversity_mode=ADVERSITY_NORMAL,
        stress=None,
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        quotes=_qp(interleaved),
        intents=intents,
        starting_balance=1000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="eq",
        advance_to="2026-11-03T10:00:02Z",
    )
    assert r1.ending_equity == r2.ending_equity
    assert r1.trades[0]["close_price"] == r2.trades[0]["close_price"]


def test_normal_mode_unaffected_by_occupancy_machinery_default():
    events = [_qe("2026-11-03T10:00:00Z", "EURUSD", 1.1, 1.1002, 1)]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_NORMAL,
        stress_config=stress_preset("tail"),
        occupancy_policy=OCCUPANCY_ALLOW_MULTIPLE,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-11-03T10:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="p",
        )
    )
    assert eng.pending_entries == {}
    assert "p" in eng.positions
