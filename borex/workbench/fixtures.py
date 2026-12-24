"""Synthetic market fixtures for workbench tests (not real market data)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from borex.models.candle import Candle


def synthetic_h1_candles(n: int = 40, *, start: str = "2026-01-05T00:00:00Z", seed_mid: float = 1.1000) -> list[Candle]:
    """Deterministic H1 bars with a mid-series breakout pattern."""
    t0 = datetime.fromisoformat(start.replace("Z", "+00:00"))
    out: list[Candle] = []
    px = seed_mid
    for i in range(n):
        # Mostly range-bound, then a rising impulse after bar 20.
        if i < 20:
            o = px
            c = px + (0.0001 if i % 2 == 0 else -0.0001)
            h = max(o, c) + 0.0003
            l = min(o, c) - 0.0003
        else:
            o = px
            c = px + 0.0008
            h = c + 0.0002
            l = o - 0.0001
            px = c
        if i < 20:
            px = c
        ts = t0 + timedelta(hours=i)
        out.append(Candle(timestamp=ts, open=o, high=h, low=l, close=c, volume=100.0 + i))
    return out
