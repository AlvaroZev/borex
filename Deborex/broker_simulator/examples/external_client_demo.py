#!/usr/bin/env python3
"""Minimal external client — uses only the public session API.

Synthetic signals + synthetic bars. Does NOT validate historical broker fidelity.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from deborex.marketdata import BarStore  # noqa: E402
from deborex.schemas import IntentType, OrderIntent, OrderType, Side  # noqa: E402
from deborex.session import BrokerSession, SessionConfig  # noqa: E402


def main() -> int:
    sess = BrokerSession.create(
        SessionConfig(
            session_id="external_demo",
            execution_mode="BAR_ONLY_CAUSAL",
            starting_balance=10_000.0,
        )
    )
    # External program injects its own market fixture (or points cache_root at local files).
    frame = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp("2026-10-05T10:00:00Z"),
                "open": 1.1000,
                "high": 1.1005,
                "low": 1.0995,
                "close": 1.1002,
            },
            {
                "timestamp": pd.Timestamp("2026-10-05T10:01:00Z"),
                "open": 1.1002,
                "high": 1.1010,
                "low": 1.1000,
                "close": 1.1008,
            },
            {
                "timestamp": pd.Timestamp("2026-10-05T10:02:00Z"),
                "open": 1.1008,
                "high": 1.1009,
                "low": 1.0940,
                "close": 1.0945,
            },
        ]
    )
    sess.engine.market.stores[("EURUSD", "1m")] = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="unknown",
        source_path="synthetic_demo",
        content_hash="demo",
        frame=frame,
    )

    # Synthetic strategy signal → intent (no strategy package imported into engine)
    sess.submit_intent(
        OrderIntent(
            event_id="sig_1",
            idempotency_key="sig_1",
            session_id="external_demo",
            strategy_id="demo_external",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T10:00:15Z",
            side=Side.BUY,
            order_type=OrderType.MARKET,
            requested_quantity=0.10,
            stop_loss=1.0950,
            take_profit=1.1100,
            position_id="demo_pos",
        )
    )
    snap = sess.advance_to("2026-10-05T10:03:00Z")
    print({"snapshot": snap, "trades": sess.trades(), "positions": sess.positions()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
