"""Deterministic multi-symbol strategy used only for evaluation accounting fixtures.

Emits known OPEN buy/sell signals so Deborex can demonstrate:
- one profitable closed trade,
- one losing closed trade,
- one open position with floating PnL,
without tuning for attractive overall performance.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from borex.models.candle import Signal, SignalAction
from borex.workbench.market import CausalBarView
from borex.workbench.output import StrategySignalRecord, signal_to_record
from borex.workbench.protocol import StrategyRunContext


@dataclass
class EvaluationAccountingStrategy:
    strategy_id: str = "evaluation_accounting_fixture"
    strategy_version: str = "1.0.0"
    config: Mapping[str, Any] = field(default_factory=dict)

    def resolved_config_defaults(self) -> Mapping[str, Any]:
        return {
            "signals": [
                # Intended TP win on EURUSD rise path.
                {"symbol": "EURUSD", "index": 10, "side": "buy", "sl_pips": 15, "tp_pips": 25},
                # Intended SL loss on EURUSD drop path.
                {"symbol": "EURUSD", "index": 22, "side": "sell", "sl_pips": 15, "tp_pips": 25},
                # Stays open through end of window (wide stops) for floating PnL.
                {"symbol": "GBPUSD", "index": 18, "side": "buy", "sl_pips": 500, "tp_pips": 500},
            ],
            "pip_size": 0.0001,
        }

    def validate_config(self, config: Mapping[str, Any]) -> None:
        if "signals" in config and not isinstance(config["signals"], list):
            raise ValueError("signals must be a list")

    def initialize(self, context: StrategyRunContext, config: Mapping[str, Any]) -> None:
        defaults = self.resolved_config_defaults()
        if "signals" in config:
            self._signals = list(config["signals"])
        else:
            self._signals = list(defaults["signals"])
        self._pip = float(config.get("pip_size", defaults.get("pip_size", 0.0001)))
        self._fired: set[tuple[str, int]] = set()

    def on_bar(self, context: StrategyRunContext, view: CausalBarView) -> Optional[StrategySignalRecord]:
        key = (context.symbol, view.index)
        for spec in self._signals:
            if spec["symbol"] != context.symbol or int(spec["index"]) != view.index:
                continue
            if key in self._fired:
                return None
            self._fired.add(key)
            side = str(spec["side"]).lower()
            entry = float(view.current.close)
            sl_pips = float(spec.get("sl_pips", 15))
            tp_pips = float(spec.get("tp_pips", 25))
            if side == "buy":
                action = SignalAction.BUY
                sl = entry - sl_pips * self._pip
                tp = entry + tp_pips * self._pip
            else:
                action = SignalAction.SELL
                sl = entry + sl_pips * self._pip
                tp = entry - tp_pips * self._pip
            signal = Signal(
                action=action,
                pattern=f"{self.strategy_id}|{side}|{context.symbol}|{view.index}",
                index=view.index,
                price=entry,
                timestamp=view.current.timestamp,
                stop_loss=sl,
                take_profit=tp,
                score=1.0,
            )
            return signal_to_record(
                signal,
                strategy_id=self.strategy_id,
                strategy_version=self.strategy_version,
                symbol=context.symbol,
                diagnostics={"fixture_role": "accounting"},
            )
        return None

    def finalize(self, context: StrategyRunContext) -> Sequence[StrategySignalRecord]:
        return []
