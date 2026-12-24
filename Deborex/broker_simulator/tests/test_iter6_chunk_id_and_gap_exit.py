"""Iter6 regressions: chunk_id must preserve Z in symbols; quote gap fill semantics."""
from __future__ import annotations

import pandas as pd

from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import MarketDataService
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.ticks.export_core import ChunkSpec


def test_chunk_id_preserves_z_in_symbol():
    for sym in ("EURZAR", "NZDUSD", "USDCZK", "EURNZD", "USDJPY"):
        cid = ChunkSpec.make(sym, "2026-10-06T06:59:13Z", "2026-10-07T00:00:00Z").chunk_id
        assert cid.startswith(f"{sym}_"), cid
        assert cid.endswith("0659"), cid
    # Explicit guards against the pre-0.3.1 corruption patterns
    assert not ChunkSpec.make("EURZAR", "2026-10-06T06:59:13Z", "2026-10-07T00:00:00Z").chunk_id.startswith(
        "EURAR_"
    )
    assert not ChunkSpec.make("NZDUSD", "2026-10-06T06:59:13Z", "2026-10-07T00:00:00Z").chunk_id.startswith(
        "NDUSD_"
    )
    assert not ChunkSpec.make("USDCZK", "2026-10-06T06:59:13Z", "2026-10-07T00:00:00Z").chunk_id.startswith(
        "USDCK_"
    )
    assert not ChunkSpec.make("EURNZD", "2026-10-06T06:59:13Z", "2026-10-07T00:00:00Z").chunk_id.startswith(
        "EURND_"
    )


def test_quote_gap_through_sl_fills_at_executable_ask_not_stop_level():
    """Sell SL: first ask beyond stop fills at that ask (gap), tagged gap_through_sl."""
    from deborex.profile import BrokerProfile

    qp = QuoteProvider()
    qp.load_events(
        [
            QuoteEvent(
                timestamp=pd.Timestamp("2026-10-08T00:00:00Z"),
                symbol="EURUSD",
                bid=1.1000,
                ask=1.1002,
                source_id="t",
                sequence=1,
            ),
            QuoteEvent(
                timestamp=pd.Timestamp("2026-10-08T00:00:01Z"),
                symbol="EURUSD",
                bid=1.1005,
                ask=1.1020,
                source_id="t",
                sequence=2,
            ),
        ]
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0, gap_fill_at_open=True),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=qp,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o1",
            idempotency_key="o1",
            session_id="t",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-08T00:00:00Z",
            side=Side.SELL,
            requested_quantity=0.1,
            stop_loss=1.1010,
            take_profit=1.0900,
            position_id="p1",
        )
    )
    eng.advance_to("2026-10-08T00:00:02Z")
    assert len(eng.trades) == 1
    tr = eng.trades[0]
    assert tr.ambiguity == "gap_through_sl"
    assert tr.close_price == 1.1020  # executable ask, not SL 1.1010


def test_buy_sl_not_hit_when_bid_stays_above_entry_sl():
    """EURNZD-class: bid reaches final_sl but not lower entry_sl → remains open."""
    from deborex.profile import BrokerProfile

    qp = QuoteProvider()
    qp.load_events(
        [
            QuoteEvent(
                timestamp=pd.Timestamp("2026-10-09T02:00:30Z"),
                symbol="EURNZD",
                bid=2.0010,
                ask=2.0012,
                source_id="t",
                sequence=1,
            ),
            QuoteEvent(
                timestamp=pd.Timestamp("2026-10-09T08:04:19.274Z"),
                symbol="EURNZD",
                bid=1.99738,
                ask=1.99761,
                source_id="t",
                sequence=2,
            ),
        ]
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=qp,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o1",
            idempotency_key="o1",
            session_id="t",
            symbol="EURNZD",
            event_type=IntentType.OPEN,
            event_time="2026-10-09T02:00:23Z",
            side=Side.BUY,
            requested_quantity=0.09,
            stop_loss=1.99731,
            take_profit=2.02179,
            position_id="1997593134",
        )
    )
    eng.advance_to("2026-10-09T08:05:00Z")
    assert "1997593134" in eng.positions
    assert len(eng.trades) == 0
