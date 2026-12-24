"""Deterministic legacy Strategy that emits known non-empty buy/sell signals."""
from __future__ import annotations

from dataclasses import dataclass

from borex.models.candle import Candle, Signal, SignalAction
from borex.strategy.base import Strategy


@dataclass
class DeterministicLegacyFixture(Strategy):
    """Minimal legacy on_bar strategy for adapter-path contract tests."""

    name: str = "deterministic_legacy_fixture"

    def on_bar(self, index: int, candles: list[Candle], mtf=None) -> Signal | None:
        if index == 2:
            c = candles[index]
            return Signal(
                action=SignalAction.BUY,
                pattern="fixture_buy",
                index=index,
                price=float(c.close),
                timestamp=c.timestamp,
                stop_loss=float(c.close) - 0.0010,
                take_profit=float(c.close) + 0.0020,
                score=1.0,
            )
        if index == 5:
            c = candles[index]
            return Signal(
                action=SignalAction.SELL,
                pattern="fixture_sell",
                index=index,
                price=float(c.close),
                timestamp=c.timestamp,
                stop_loss=float(c.close) + 0.0010,
                take_profit=float(c.close) - 0.0020,
                score=0.75,
            )
        return None
