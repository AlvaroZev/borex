"""Partial entry-minute OHLC must not drive SL/TP; exact bar-open entries may."""
from __future__ import annotations

import pandas as pd

from deborex.engine import BrokerEngine
from deborex.marketdata import BarStore, MarketDataService
from deborex.profile import BrokerProfile
from deborex.schemas import BrokerEventType, IntentType, OrderIntent, Side


def _mds(rows):
    store = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="unknown",
        source_path="synthetic",
        content_hash="synth",
        frame=pd.DataFrame(rows),
    )
    mds = MarketDataService(cache_root=".")
    mds.stores[("EURUSD", "1m")] = store
    return mds


def test_partial_entry_skips_entry_bar_even_if_sl_in_ohlc():
    # Entry at 22:00:30. Entry bar dips to SL but must be ignored.
    rows = [
        {
            "timestamp": pd.Timestamp("2026-10-05T21:59:00Z"),
            "open": 1.10,
            "high": 1.10,
            "low": 1.10,
            "close": 1.10,
        },
        {
            "timestamp": pd.Timestamp("2026-10-05T22:00:00Z"),
            "open": 1.10,
            "high": 1.11,
            "low": 1.05,  # would hit SL 1.06 if scanned
            "close": 1.09,
        },
        {
            "timestamp": pd.Timestamp("2026-10-05T22:01:00Z"),
            "open": 1.09,
            "high": 1.09,
            "low": 1.09,
            "close": 1.09,
        },
    ]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=_mds(rows),
        starting_balance=1000.0,
        execution_mode="LEGACY_BAR_RECONCILIATION",
    )
    eng.submit_intent(
        OrderIntent(
            event_id="e",
            idempotency_key="e",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T22:00:30Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.06,
            take_profit=1.20,
            position_id="p",
        )
    )
    eng.advance_to("2026-10-05T22:02:00Z")
    assert "p" in eng.positions  # not closed on partial bar
    assert any(
        e.reason_code == "partial_entry_bar_unobservable" for e in eng.events
    )


def test_entry_at_bar_open_can_hit_sl_same_bar():
    rows = [
        {
            "timestamp": pd.Timestamp("2026-10-05T21:59:00Z"),
            "open": 1.10,
            "high": 1.10,
            "low": 1.10,
            "close": 1.10,
        },
        {
            "timestamp": pd.Timestamp("2026-10-05T22:00:00Z"),
            "open": 1.10,
            "high": 1.11,
            "low": 1.05,
            "close": 1.09,
        },
    ]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=_mds(rows),
        starting_balance=1000.0,
        execution_mode="LEGACY_BAR_RECONCILIATION",
    )
    eng.submit_intent(
        OrderIntent(
            event_id="e",
            idempotency_key="e",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T22:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.06,
            position_id="p",
        )
    )
    eng.advance_to("2026-10-05T22:01:00Z")
    assert "p" not in eng.positions
    assert eng.trades[0].exit_reason == "sl"
