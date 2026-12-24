"""Deterministic multi-symbol synthetic fixtures for evaluation accounting tests.

These prices are formula-generated for integration mechanics. They are not
market observations and are not tuned for attractive performance reports.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from borex.models.candle import Candle
from borex.workbench.config import config_hash


def evaluation_h1_series(
    *,
    n_bars: int = 48,
    start: str = "2026-01-05T00:00:00Z",
) -> dict[str, list[Candle]]:
    """Two-symbol H1 series with deterministic paths for win/loss/open fixtures."""
    t0 = datetime.fromisoformat(start.replace("Z", "+00:00"))
    eurusd: list[Candle] = []
    gbpusd: list[Candle] = []
    e = 1.1000
    g = 1.2500
    for i in range(n_bars):
        ts = t0 + timedelta(hours=i)
        # EURUSD: mild drift, then a rise after bar 10, dip after bar 20.
        if i < 10:
            o, c = e, e + 0.0002
        elif i < 20:
            o, c = e, e + 0.0010
        else:
            o, c = e, e - 0.0005
        h, l = max(o, c) + 0.0003, min(o, c) - 0.0003
        eurusd.append(Candle(timestamp=ts, open=o, high=h, low=l, close=c, volume=100 + i))
        e = c

        if i < 15:
            o2, c2 = g, g + 0.0001
        else:
            o2, c2 = g, g + 0.0006
        h2, l2 = max(o2, c2) + 0.0004, min(o2, c2) - 0.0004
        gbpusd.append(Candle(timestamp=ts, open=o2, high=h2, low=l2, close=c2, volume=100 + i))
        g = c2
    return {"EURUSD": eurusd, "GBPUSD": gbpusd}


def evaluation_quote_stream(
    series_by_symbol: dict[str, list[Candle]],
    *,
    spread: float = 0.00020,
    steps_per_bar: int = 6,
) -> list[Any]:
    """Dense synthetic bid/ask quotes spanning the H1 window (labeled synthetic)."""
    from deborex.quotes import QuoteEvent

    events: list[QuoteEvent] = []
    seq = {s: 0 for s in series_by_symbol}
    # Extend one bar past the last candle for end-of-window marks / exits.
    symbols = sorted(series_by_symbol.keys())
    max_len = max(len(v) for v in series_by_symbol.values())
    for i in range(max_len + 1):
        for symbol in symbols:
            series = series_by_symbol[symbol]
            if i < len(series):
                c = series[i]
                mid = float(c.close)
                ts0 = pd.Timestamp(c.timestamp)
            else:
                c = series[-1]
                mid = float(c.close)
                ts0 = pd.Timestamp(c.timestamp) + pd.Timedelta(hours=1)
            for step in range(steps_per_bar):
                ts = ts0 + pd.Timedelta(minutes=step * (60 // steps_per_bar))
                # Path shaping for accounting fixtures (not performance tuning):
                # after bar 12 on EURUSD push up (TP path); after bar 24 push down (SL path).
                adj = 0.0
                if symbol == "EURUSD":
                    if i >= 12:
                        adj += 0.0020
                    if i >= 24:
                        adj -= 0.0040
                if symbol == "GBPUSD" and i >= 16:
                    adj += 0.0015
                px = mid + adj
                half = spread / 2.0
                seq[symbol] += 1
                events.append(
                    QuoteEvent(
                        timestamp=ts,
                        symbol=symbol,
                        bid=px - half,
                        ask=px + half,
                        source_id="workbench_eval_synthetic",
                        sequence=seq[symbol],
                        observed=False,
                    )
                )
    events.sort(key=lambda q: (q.timestamp, q.symbol, q.sequence or 0))
    return events


def quotes_fingerprint(events: list) -> str:
    rows = [
        (str(q.timestamp), q.symbol, float(q.bid), float(q.ask), int(q.sequence or 0))
        for q in events
    ]
    return config_hash(rows)


def build_quote_provider(events: list):
    from deborex.quotes import QuoteProvider

    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp
