"""Deterministic M1 SL/TP and ambiguity tests (synthetic bars)."""
from __future__ import annotations

import pandas as pd
import pytest

from deborex.engine import BrokerEngine
from deborex.marketdata import BarStore, MarketDataService
from deborex.profile import BrokerProfile
from deborex.schemas import IntentType, OrderIntent, Side


def _store(symbol: str, rows: list[dict]) -> BarStore:
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    return BarStore(
        symbol=symbol,
        interval="1m",
        price_basis="mid",
        source_path="synthetic",
        content_hash="synth",
        frame=df,
    )


def _engine(store: BarStore, policy: str = "sl_first") -> BrokerEngine:
    mds = MarketDataService(cache_root=".")
    mds.stores[(store.symbol, "1m")] = store
    profile = BrokerProfile(
        commission_per_lot_per_side=0.0,
        default_spread_price=0.0,
        both_touch_policy=policy,
        bar_price_basis="mid",
    )
    return BrokerEngine(
        profile=profile,
        market=mds,
        starting_balance=10_000.0,
        execution_mode="LEGACY_BAR_RECONCILIATION",
    )


def test_buy_sl_hit():
    store = _store(
        "EURUSD",
        [
            {"timestamp": "2026-10-06T10:00:00Z", "open": 1.10, "high": 1.101, "low": 1.099, "close": 1.1005},
            {"timestamp": "2026-10-06T10:01:00Z", "open": 1.1005, "high": 1.1006, "low": 1.094, "close": 1.095},
        ],
    )
    eng = _engine(store)
    eng.submit_intent(
        OrderIntent(
            event_id="o1",
            idempotency_key="o1",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-06T10:00:30Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.095,
            take_profit=1.12,
            position_id="p1",
            client_order_id="p1",
        ),
        market_mid=1.10,
    )
    eng.advance_to("2026-10-06T10:02:00Z")
    assert len(eng.trades) == 1
    assert eng.trades[0].exit_reason == "sl"
    assert eng.trades[0].close_price == pytest.approx(1.095)


def test_both_touch_sl_first_flags_ambiguity():
    store = _store(
        "EURUSD",
        [
            {"timestamp": "2026-10-06T10:00:00Z", "open": 1.10, "high": 1.101, "low": 1.099, "close": 1.10},
            {"timestamp": "2026-10-06T10:01:00Z", "open": 1.10, "high": 1.12, "low": 1.09, "close": 1.10},
        ],
    )
    eng = _engine(store, policy="sl_first")
    eng.submit_intent(
        OrderIntent(
            event_id="o1",
            idempotency_key="o1",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-06T10:00:30Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.095,
            take_profit=1.115,
            position_id="p1",
            client_order_id="p1",
        ),
        market_mid=1.10,
    )
    eng.advance_to("2026-10-06T10:02:00Z")
    assert len(eng.trades) == 1
    assert eng.trades[0].exit_reason == "sl"
    assert eng.trades[0].ambiguity == "both_sl_tp_touched_same_m1"
    assert any(e.ambiguity == "both_sl_tp_touched_same_m1" for e in eng.events)


def test_idempotent_open():
    store = _store(
        "EURUSD",
        [{"timestamp": "2026-10-06T10:00:00Z", "open": 1.1, "high": 1.1, "low": 1.1, "close": 1.1}],
    )
    eng = _engine(store)
    intent = OrderIntent(
        event_id="o1",
        idempotency_key="same",
        session_id="s",
        symbol="EURUSD",
        event_type=IntentType.OPEN,
        event_time="2026-10-06T10:00:00Z",
        side=Side.BUY,
        requested_quantity=0.1,
        position_id="p1",
        client_order_id="p1",
    )
    eng.submit_intent(intent, market_mid=1.1)
    eng.submit_intent(intent, market_mid=1.1)
    assert len(eng.positions) == 1
