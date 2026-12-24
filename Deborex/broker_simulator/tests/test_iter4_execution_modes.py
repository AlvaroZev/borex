"""Iter4 synthetic acceptance: quote replay, causal bars, no double spread."""
from __future__ import annotations

import pandas as pd

from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import BarStore, MarketDataService
from deborex.profile import BrokerProfile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, OrderType, Side
from deborex.session import BrokerSession, SessionConfig


def _bars(rows):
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


def test_causal_never_fills_at_pre_intent_bar_open():
    mds = _bars(
        [
            {
                "timestamp": pd.Timestamp("2026-10-05T22:00:00Z"),
                "open": 1.1000,
                "high": 1.11,
                "low": 1.09,
                "close": 1.105,
            },
            {
                "timestamp": pd.Timestamp("2026-10-05T22:01:00Z"),
                "open": 1.1020,
                "high": 1.103,
                "low": 1.101,
                "close": 1.1025,
            },
        ]
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=mds,
        execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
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
            position_id="p",
        )
    )
    assert "p" in eng.positions
    # Must be next bar open 1.1020, NOT pre-intent 1.1000
    assert eng.positions["p"].open_price == 1.1020
    assert eng.positions["p"].fill_evidence == "bar_proxy_causal"


def test_quote_replay_buy_on_ask_sell_sl_on_ask():
    qp = QuoteProvider()
    qp.load_events(
        [
            QuoteEvent(
                timestamp=pd.Timestamp("2026-10-05T12:00:00Z"),
                symbol="EURUSD",
                bid=1.1000,
                ask=1.1002,
                source_id="fixture",
                sequence=1,
                observed=False,
            ),
            QuoteEvent(
                timestamp=pd.Timestamp("2026-10-05T12:00:01Z"),
                symbol="EURUSD",
                bid=1.0990,
                ask=1.0995,
                source_id="fixture",
                sequence=2,
                observed=False,
            ),
            # short SL above entry ask path
            QuoteEvent(
                timestamp=pd.Timestamp("2026-10-05T12:00:02Z"),
                symbol="EURUSD",
                bid=1.1010,
                ask=1.1015,
                source_id="fixture",
                sequence=3,
                observed=False,
            ),
        ],
        mark_synthetic=True,
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0, default_spread_price=0.05),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=qp,
    )
    # Sell opens on bid 1.1000 — must NOT add profile spread on top of observed quotes
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.SELL,
            requested_quantity=0.1,
            stop_loss=1.1012,
            take_profit=1.0900,
            position_id="p",
        )
    )
    assert eng.positions["p"].open_price == 1.1000
    eng.advance_to("2026-10-05T12:00:03Z")
    assert "p" not in eng.positions
    assert eng.trades[0].exit_reason == "sl"
    assert eng.trades[0].close_price == 1.1015  # ask through stop


def test_quote_mode_missing_quote_rejects_no_bar_fallback():
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=_bars(
            [
                {
                    "timestamp": pd.Timestamp("2026-10-05T12:00:00Z"),
                    "open": 1.1,
                    "high": 1.1,
                    "low": 1.1,
                    "close": 1.1,
                }
            ]
        ),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=QuoteProvider(),  # empty
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="p",
        )
    )
    assert "p" not in eng.positions
    assert any(e.reason_code == "missing_quote" for e in eng.events)


def test_modify_sl_tp_before_exit_on_quotes():
    qp = QuoteProvider()
    qp.load_events(
        [
            QuoteEvent(
                pd.Timestamp("2026-10-05T12:00:00Z"), "EURUSD", 1.10, 1.1002, "fix", 1, observed=False
            ),
            QuoteEvent(
                pd.Timestamp("2026-10-05T12:00:05Z"), "EURUSD", 1.095, 1.0952, "fix", 2, observed=False
            ),
        ],
        mark_synthetic=True,
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=qp,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.09,
            position_id="p",
        )
    )
    eng.submit_intent(
        OrderIntent(
            event_id="m",
            idempotency_key="m",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.MODIFY_SL_TP,
            event_time="2026-10-05T12:00:01Z",
            position_id="p",
            stop_loss=1.096,
        )
    )
    eng.advance_to("2026-10-05T12:00:06Z")
    assert eng.trades[0].exit_reason == "sl"
    assert eng.trades[0].close_price == 1.095
    assert eng.trades[0].sl == 1.096


def test_financing_rollover_schedule():
    mds = _bars(
        [
            {
                "timestamp": pd.Timestamp("2026-10-05T22:00:00Z"),
                "open": 1.1,
                "high": 1.1,
                "low": 1.1,
                "close": 1.1,
            },
            {
                "timestamp": pd.Timestamp("2026-10-06T22:00:00Z"),
                "open": 1.1,
                "high": 1.1,
                "low": 1.1,
                "close": 1.1,
            },
        ]
    )
    profile = BrokerProfile(
        commission_per_lot_per_side=0.0,
        swap_model="schedule",
        swap_schedule_usd_per_lot_night={"EURUSD": {"buy": -1.0, "sell": 0.5}},
        execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
    )
    eng = BrokerEngine(profile=profile, market=mds, execution_mode=profile.execution_mode)
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T21:59:00Z",
            side=Side.BUY,
            requested_quantity=1.0,
            position_id="p",
        )
    )
    # Causal fill at 22:00 bar; advance past midnight
    eng.advance_to("2026-10-06T00:00:00Z")
    assert any(e.event_type.value == "swap" for e in eng.events)
    eng.submit_intent(
        OrderIntent(
            event_id="c",
            idempotency_key="c",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.CLOSE,
            event_time="2026-10-06T21:59:00Z",
            side=Side.SELL,
            requested_quantity=1.0,
            position_id="p",
        )
    )
    assert eng.trades[0].swap == -1.0


def test_external_session_api_without_strategy_imports():
    mds_rows = [
        {
            "timestamp": pd.Timestamp("2026-10-05T10:00:00Z"),
            "open": 1.1,
            "high": 1.1,
            "low": 1.1,
            "close": 1.1,
        },
        {
            "timestamp": pd.Timestamp("2026-10-05T10:01:00Z"),
            "open": 1.101,
            "high": 1.101,
            "low": 1.101,
            "close": 1.101,
        },
    ]
    sess = BrokerSession.create(
        SessionConfig(
            session_id="demo",
            execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
            starting_balance=1000,
        )
    )
    # inject synthetic bars without strategy code
    store = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="unknown",
        source_path="synth",
        content_hash="x",
        frame=pd.DataFrame(mds_rows),
    )
    sess.engine.market.stores[("EURUSD", "1m")] = store
    ev = sess.submit_intent(
        OrderIntent(
            event_id="1",
            idempotency_key="1",
            session_id="demo",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T10:00:10Z",
            side=Side.BUY,
            order_type=OrderType.MARKET,
            requested_quantity=0.1,
            position_id="p1",
        )
    )
    assert any(e["event_type"] == "fill" for e in ev)
    snap = sess.advance_to("2026-10-05T10:02:00Z")
    assert snap["execution_mode"] == "BAR_ONLY_CAUSAL"
    assert sess.positions()[0]["open_price"] == 1.101
