"""Stateful custom strategy used for V1.1 Variant C demonstration.

Tracks per-symbol consecutive closes and can emit multiple independent
decisions on one bar (buy breakout + optional trailing diagnostic sell
hedge marker) without using the rule engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from borex.models.candle import Signal, SignalAction
from borex.workbench.market import CausalBarView
from borex.workbench.output import StrategySignalRecord, signal_to_record
from borex.workbench.protocol import BarOutput, StrategyRunContext


@dataclass
class StatefulMomentumStrategy:
    strategy_id: str = "example_stateful_momentum"
    strategy_version: str = "1.0.0"
    config: Mapping[str, Any] = field(default_factory=dict)
    streak_need: int = 3
    emit_secondary: bool = False

    def resolved_config_defaults(self) -> Mapping[str, Any]:
        return {"streak_need": 3, "emit_secondary": False, "sl_pips": 12.0, "tp_pips": 24.0, "pip_size": 0.0001}

    def validate_config(self, config: Mapping[str, Any]) -> None:
        if int(config.get("streak_need", 3)) < 2:
            raise ValueError("streak_need must be >= 2")

    def initialize(self, context: StrategyRunContext, config: Mapping[str, Any]) -> None:
        self.streak_need = int(config.get("streak_need", 3))
        self.emit_secondary = bool(config.get("emit_secondary", False))
        self._sl_pips = float(config.get("sl_pips", 12.0))
        self._tp_pips = float(config.get("tp_pips", 24.0))
        self._pip = float(config.get("pip_size", 0.0001))
        st = context.symbol_state()
        st["up_streak"] = 0
        st["signals"] = 0

    def on_bar(self, context: StrategyRunContext, view: CausalBarView) -> BarOutput:
        index = view.index
        if index <= 0:
            return None
        st = context.symbol_state()
        candle = view.current
        prev = view[index - 1]
        if float(candle.close) > float(prev.close):
            st["up_streak"] = int(st.get("up_streak", 0)) + 1
        else:
            st["up_streak"] = 0
            return None
        if int(st["up_streak"]) < self.streak_need:
            return None
        entry = float(candle.close)
        buy = Signal(
            action=SignalAction.BUY,
            pattern=f"{self.strategy_id}|up_streak_{st['up_streak']}",
            index=index,
            price=entry,
            timestamp=candle.timestamp,
            stop_loss=entry - self._sl_pips * self._pip,
            take_profit=entry + self._tp_pips * self._pip,
            score=float(st["up_streak"]),
        )
        st["signals"] = int(st.get("signals", 0)) + 1
        primary = signal_to_record(
            buy,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            symbol=context.symbol,
            diagnostics={"up_streak": st["up_streak"], "signals": st["signals"]},
        )
        if not self.emit_secondary:
            # Reset streak so we do not spam every subsequent up bar.
            st["up_streak"] = 0
            return primary
        # Second independent decision on the same bar (still OPEN buy/sell only).
        sell = Signal(
            action=SignalAction.SELL,
            pattern=f"{self.strategy_id}|counter_mark",
            index=index,
            price=entry,
            timestamp=candle.timestamp,
            stop_loss=entry + self._sl_pips * self._pip,
            take_profit=entry - self._tp_pips * self._pip,
            score=0.1,
        )
        secondary = signal_to_record(
            sell,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            symbol=context.symbol,
            intent_id=f"{primary.intent_id}:secondary",
            diagnostics={"role": "secondary_same_bar"},
        )
        st["up_streak"] = 0
        return [primary, secondary]

    def finalize(self, context: StrategyRunContext) -> Sequence[StrategySignalRecord]:
        return []
