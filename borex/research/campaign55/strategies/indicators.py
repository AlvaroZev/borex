"""Causal indicator helpers (no look-ahead)."""
from __future__ import annotations

from typing import Sequence


def sma(closes: Sequence[float], period: int, i: int) -> float | None:
    if i + 1 < period or period <= 0:
        return None
    w = closes[i + 1 - period : i + 1]
    return sum(w) / period


def ema_series(closes: Sequence[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if period <= 0 or not closes:
        return out
    k = 2.0 / (period + 1)
    s = 0.0
    for i, c in enumerate(closes):
        if i + 1 < period:
            s += c
            if i + 1 == period:
                out[i] = s / period
            continue
        prev = out[i - 1]
        if prev is None:
            continue
        out[i] = c * k + prev * (1 - k)
    return out


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], period: int, i: int) -> float | None:
    if i < 1 or i + 1 < period + 1:
        return None
    trs = []
    for j in range(i - period + 1, i + 1):
        tr = max(
            highs[j] - lows[j],
            abs(highs[j] - closes[j - 1]),
            abs(lows[j] - closes[j - 1]),
        )
        trs.append(tr)
    return sum(trs) / period


def rsi(closes: Sequence[float], period: int, i: int) -> float | None:
    if i < period:
        return None
    gains = losses = 0.0
    for j in range(i - period + 1, i + 1):
        d = closes[j] - closes[j - 1]
        if d >= 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - (100.0 / (1.0 + rs))


def donchian_high(highs: Sequence[float], n: int, i: int) -> float | None:
    if i < n:  # need prior n bars excluding current for classic breakout
        return None
    return max(highs[i - n : i])


def donchian_low(lows: Sequence[float], n: int, i: int) -> float | None:
    if i < n:
        return None
    return min(lows[i - n : i])


def stdev(closes: Sequence[float], period: int, i: int) -> float | None:
    m = sma(closes, period, i)
    if m is None:
        return None
    w = closes[i + 1 - period : i + 1]
    var = sum((x - m) ** 2 for x in w) / period
    return var ** 0.5
