"""Iter7: MT5 journal SL/TP modification parsing and no-lookahead alignment."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from deborex.evidence.mt5_journal_sltp import (
    DEFAULT_JOURNAL_TO_REPORT_OFFSET,
    iter_journal_sltp_modifications,
    read_mt5_journal_text,
)
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import MarketDataService
from deborex.profile import BrokerProfile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
import pandas as pd


def _write_utf16_journal(path: Path, lines: list[str]) -> None:
    text = "\r\n".join(lines) + "\r\n"
    path.write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))


def test_read_utf16_journal_and_parse_accepted_modify(tmp_path: Path):
    p = tmp_path / "20261009.log"
    _write_utf16_journal(
        p,
        [
            "GE\t0\t09:00:35.824\tTrades\t'53074439': modify #1999367214 buy 0.07 USDHUF "
            "sl: 326.015, tp: 330.617 -> sl: 326.043, tp: 330.477",
            "LP\t0\t09:00:35.934\tTrades\t'53074439': accepted modify #1999367214 buy 0.07 USDHUF "
            "sl: 326.015, tp: 330.617 -> sl: 326.043, tp: 330.477",
            "PE\t0\t09:00:36.186\tTrades\t'53074439': modify #1999367214 buy 0.07 USDHUF "
            "-> sl: 326.043, tp: 330.477 done in 362.724 ms",
        ],
    )
    assert "accepted modify #1999367214" in read_mt5_journal_text(p)
    rows = list(iter_journal_sltp_modifications(p))
    assert len(rows) == 3
    acc = [r for r in rows if r.record_kind == "accepted_modify"][0]
    assert acc.ticket == "1999367214"
    assert acc.old_sl == 326.015
    assert abs(acc.new_sl - 326.043) < 1e-9
    # +8h alignment: 09:00:35.934 → 17:00:35.934
    assert acc.aligned_report_clock_timestamp.startswith("2026-10-09T17:00:35.934")
    assert acc.alignment_offset_hours == 8.0


def test_eurnzd_class_modify_then_sl_hit_closes():
    """After accepted modify raises SL, bid at final SL must close the long."""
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
    # Modification effective shortly after open (aligned clock)
    eng.advance_to("2026-10-09T02:00:27Z")
    eng.submit_intent(
        OrderIntent(
            event_id="m1",
            idempotency_key="m1",
            session_id="t",
            symbol="EURNZD",
            event_type=IntentType.MODIFY_SL_TP,
            event_time="2026-10-09T02:00:27.246Z",
            side=Side.BUY,
            requested_quantity=0.09,
            stop_loss=1.99738,
            take_profit=2.02143,
            position_id="1997593134",
        )
    )
    eng.advance_to("2026-10-09T08:05:00Z")
    assert "1997593134" not in eng.positions
    assert len(eng.trades) == 1
    assert abs(eng.trades[0].close_price - 1.99738) < 1e-9


def test_default_offset_constant():
    assert DEFAULT_JOURNAL_TO_REPORT_OFFSET == timedelta(hours=8)
