"""Regression: do not fill using stale last close when bars end before intent."""
from __future__ import annotations

import pandas as pd

from deborex.engine import BrokerEngine
from deborex.marketdata import BarStore, MarketDataService
from deborex.profile import BrokerProfile
from deborex.schemas import BrokerEventType, IntentType, OrderIntent, Side


def test_reject_when_bars_end_before_intent():
    store = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="mid",
        source_path="synthetic",
        content_hash="synth",
        frame=pd.DataFrame(
            [
                {
                    "timestamp": pd.Timestamp("2026-10-02T23:56:00Z"),
                    "open": 1.1,
                    "high": 1.1,
                    "low": 1.1,
                    "close": 1.1,
                }
            ]
        ),
    )
    mds = MarketDataService(cache_root=".")
    mds.stores[("EURUSD", "1m")] = store
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=mds,
        starting_balance=1000.0,
        execution_mode="LEGACY_BAR_RECONCILIATION",
    )
    eng.submit_intent(
        OrderIntent(
            event_id="late",
            idempotency_key="late",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-06T01:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="p1",
            client_order_id="p1",
        )
    )
    assert len(eng.positions) == 0
    assert any(
        e.event_type == BrokerEventType.INTENT_REJECTED and e.reason_code == "no_market_data"
        for e in eng.events
    )
