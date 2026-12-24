"""Minimal regression: multi-position BAR_ONLY advance must be globally chronological."""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from deborex.cost_attribution import OCCUPANCY_ALLOW_MULTIPLE
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import BarStore, MarketDataService
from deborex.profile import BrokerProfile
from deborex.schemas import IntentType, OrderIntent, Side


def test_advance_to_closes_positions_in_bar_time_order_not_pid_order(tmp_path: Path):
    mds = MarketDataService(cache_root=tmp_path)
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                [
                    "2026-06-02T10:00:00Z",
                    "2026-06-02T10:01:00Z",
                    "2026-06-02T10:03:00Z",
                    "2026-06-02T10:05:00Z",
                ],
                utc=True,
            ),
            "open": [1.1000, 1.1005, 1.0900, 1.0800],
            "high": [1.1010, 1.1015, 1.0910, 1.0810],
            "low": [1.0990, 1.0995, 1.0850, 1.0700],
            "close": [1.1005, 1.1010, 1.0860, 1.0710],
        }
    )
    mds.stores[("EURUSD", "1m")] = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="unknown",
        source_path="mem",
        content_hash="t",
        frame=frame,
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
        market=mds,
        session_id="t",
        starting_balance=10_000.0,
        execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
        occupancy_policy=OCCUPANCY_ALLOW_MULTIPLE,
    )
    # Lexicographic pid order is late-then-early; wall-clock exit order must be early-then-late.
    for pid, sl in (("z_late", 1.0750), ("a_early", 1.0870)):
        eng.submit_intent(
            OrderIntent(
                event_id=pid,
                idempotency_key=pid,
                session_id="t",
                symbol="EURUSD",
                event_type=IntentType.OPEN,
                event_time="2026-06-02T10:00:30Z",
                side=Side.BUY,
                requested_quantity=0.1,
                stop_loss=sl,
                take_profit=1.2000,
                position_id=pid,
            )
        )
    eng.advance_to("2026-06-02T10:05:00Z")
    assert [t.position_id for t in eng.trades] == ["a_early", "z_late"]
    assert eng.trades[0].close_time.startswith("2026-06-02T10:03:00")
    assert eng.trades[1].close_time.startswith("2026-06-02T10:05:00")
    prev = None
    for obs in eng.risk.observations:
        raw = str(obs.event_time)
        if "T" not in raw:
            continue
        ts = pd.Timestamp(raw)
        if prev is not None:
            assert ts >= prev, (prev, ts, obs.reason)
        prev = ts
