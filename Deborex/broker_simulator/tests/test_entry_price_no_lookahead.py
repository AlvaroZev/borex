"""Entry fills must not use an incomplete bar's close."""
from __future__ import annotations

import pandas as pd

from deborex.engine import BrokerEngine
from deborex.marketdata import BarStore, MarketDataService
from deborex.profile import BrokerProfile
from deborex.schemas import IntentType, OrderIntent, Side


def _eng(rows):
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
    return BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0, bar_price_basis="unknown"),
        market=mds,
        starting_balance=1000.0,
        execution_mode="LEGACY_BAR_RECONCILIATION",
    )


def test_intrabar_order_uses_current_open_not_incomplete_close():
    # Bar 22:00 open=1.10 high=1.20 low=1.05 close=1.15 — close not known at 22:00:30
    # Prior bar 21:59 close=1.11
    eng = _eng(
        [
            {
                "timestamp": pd.Timestamp("2026-10-05T21:59:00Z"),
                "open": 1.10,
                "high": 1.12,
                "low": 1.09,
                "close": 1.11,
            },
            {
                "timestamp": pd.Timestamp("2026-10-05T22:00:00Z"),
                "open": 1.102,
                "high": 1.20,
                "low": 1.05,
                "close": 1.15,
            },
        ]
    )
    eng.submit_intent(
        OrderIntent(
            event_id="e1",
            idempotency_key="e1",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T22:00:30Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="p1",
        )
    )
    assert "p1" in eng.positions
    # Current bar open is known; incomplete close 1.15 must not be used
    assert eng.positions["p1"].open_price == 1.102


def test_exact_bar_close_boundary_can_use_that_close():
    eng = _eng(
        [
            {
                "timestamp": pd.Timestamp("2026-10-05T22:00:00Z"),
                "open": 1.10,
                "high": 1.20,
                "low": 1.05,
                "close": 1.15,
            },
            {
                "timestamp": pd.Timestamp("2026-10-05T22:01:00Z"),
                "open": 1.15,
                "high": 1.16,
                "low": 1.14,
                "close": 1.155,
            },
        ]
    )
    # At 22:01:00 the 22:00 bar has just completed → close 1.15 is observable
    eng.submit_intent(
        OrderIntent(
            event_id="e2",
            idempotency_key="e2",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T22:01:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="p2",
        )
    )
    assert eng.positions["p2"].open_price == 1.15
