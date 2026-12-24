"""Iter8: ISO timestamp lexicographic sort vs chronology; early MODIFY must apply after OPEN."""
from __future__ import annotations

from deborex.timeutil import intent_sort_key, to_iso, parse_ts
from deborex.schemas import IntentType, OrderIntent, OrderType, Side
from deborex.engine import BrokerEngine
from deborex.profile import default_icmarkets_demo_profile
from deborex.marketdata import MarketDataService
from deborex.execution_modes import ExecutionMode
from deborex.quotes import QuoteProvider, QuoteEvent
from pathlib import Path
import pandas as pd


def test_to_iso_always_emits_milliseconds():
    assert to_iso("2026.10.06 04:00:18").endswith(".000Z")
    assert to_iso("2026-10-06T04:00:18.953Z").endswith(".953Z")
    # Lexicographic order matches chronology when both have ms
    a = to_iso("2026.10.06 04:00:18")
    b = to_iso("2026-10-06T04:00:18.953Z")
    assert a < b
    assert parse_ts(a) < parse_ts(b)


def test_intent_sort_key_open_before_later_modify_despite_raw_string_trap():
    """Historical trap: '…18.953Z' < '…18Z' as strings; parsed order must win."""
    open_i = OrderIntent(
        event_id="open_1",
        idempotency_key="open_1",
        session_id="s",
        account_id="a",
        symbol="SGDJPY",
        event_type=IntentType.OPEN,
        event_time="2026-10-06T04:00:18Z",  # no ms (legacy form)
        side=Side.BUY,
        order_type=OrderType.MARKET,
        requested_quantity=0.33,
        stop_loss=123.111,
        take_profit=124.743,
        position_id="1988536982",
    )
    mod_i = OrderIntent(
        event_id="mod_1",
        idempotency_key="mod_1",
        session_id="s",
        account_id="a",
        symbol="SGDJPY",
        event_type=IntentType.MODIFY_SL_TP,
        event_time="2026-10-06T04:00:18.953Z",
        side=Side.BUY,
        order_type=OrderType.MARKET,
        requested_quantity=0.33,
        stop_loss=123.109,
        take_profit=124.753,
        position_id="1988536982",
    )
    # Demonstrate the string trap still exists on raw fields
    assert mod_i.event_time < open_i.event_time
    # Correct sort key orders OPEN first
    ordered = sorted([mod_i, open_i], key=intent_sort_key)
    assert [x.event_id for x in ordered] == ["open_1", "mod_1"]


def test_early_modify_applies_when_sorted_with_intent_sort_key(tmp_path: Path):
    """Synthetic: OPEN then MODIFY 0.9s later must modify, not reject."""
    profile = default_icmarkets_demo_profile()
    profile.execution_mode = ExecutionMode.QUOTE_REPLAY.value
    quotes = QuoteProvider()
    # Minimal quote stream: stay above SL until after the modify timestamp
    # so the test isolates ordering (not an intervening stop-out).
    t0 = pd.Timestamp("2026-10-06T04:00:18.077Z")
    evs = []
    for i, mid in enumerate([123.384, 123.380, 123.370, 123.360, 123.350]):
        ts = t0 + pd.Timedelta(milliseconds=i * 200)
        spread = 0.01
        evs.append(
            QuoteEvent(
                timestamp=ts,
                symbol="SGDJPY",
                bid=mid - spread / 2,
                ask=mid + spread / 2,
                source_id="synthetic_fixture_iter8",
                sequence=i,
                observed=False,
            )
        )
    quotes.load_events(evs, mark_synthetic=True)

    mds = MarketDataService(cache_root=tmp_path / "cache")
    engine = BrokerEngine(
        profile=profile,
        market=mds,
        session_id="t",
        account_id="a",
        starting_balance=6000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=quotes,
    )
    open_i = OrderIntent(
        event_id="open_1",
        idempotency_key="open_1",
        session_id="t",
        account_id="a",
        symbol="SGDJPY",
        event_type=IntentType.OPEN,
        event_time=to_iso("2026.10.06 04:00:18"),
        side=Side.BUY,
        order_type=OrderType.MARKET,
        requested_quantity=0.33,
        stop_loss=123.111,
        take_profit=124.743,
        position_id="1988536982",
    )
    mod_i = OrderIntent(
        event_id="mod_1",
        idempotency_key="mod_1",
        session_id="t",
        account_id="a",
        symbol="SGDJPY",
        event_type=IntentType.MODIFY_SL_TP,
        event_time="2026-10-06T04:00:18.953Z",
        side=Side.BUY,
        order_type=OrderType.MARKET,
        requested_quantity=0.33,
        stop_loss=123.109,
        take_profit=124.753,
        position_id="1988536982",
    )
    # Deliberately reverse list to prove sort key, not input order, wins
    for intent in sorted([mod_i, open_i], key=intent_sort_key):
        engine.advance_to(intent.event_time)
        engine.submit_intent(intent)

    types = [e.event_type.value for e in engine.events]
    assert "intent_rejected" not in types
    assert "sl_tp_modified" in types
    pos = engine.positions.get("1988536982") or (
        engine.trades[-1] if engine.trades else None
    )
    # Still open or closed; if open, SL should be modified
    if "1988536982" in engine.positions:
        assert engine.positions["1988536982"].sl == 123.109
        assert engine.positions["1988536982"].tp == 124.753
