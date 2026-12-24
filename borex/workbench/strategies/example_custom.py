"""Example fully custom strategy — not expressed as a rule pipeline."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from borex.models.candle import Signal, SignalAction
from borex.workbench.market import CausalBarView
from borex.workbench.output import StrategySignalRecord, signal_to_record
from borex.workbench.protocol import StrategyRunContext


@dataclass
class CustomBreakStrategy:
    """Break N-bar high with a stateful lookback window (per symbol)."""

    strategy_id: str = "example_custom_break"
    strategy_version: str = "1.0.0"
    config: Mapping[str, Any] = field(default_factory=dict)
    lookback: int = 5

    def resolved_config_defaults(self) -> Mapping[str, Any]:
        return {"lookback": 5}

    def validate_config(self, config: Mapping[str, Any]) -> None:
        if int(config.get("lookback", 5)) < 2:
            raise ValueError("lookback must be >= 2")

    def initialize(self, context: StrategyRunContext, config: Mapping[str, Any]) -> None:
        self.lookback = int(config.get("lookback", 5))
        st = context.symbol_state()
        st["lookback"] = self.lookback
        st["breaks"] = 0

    def on_bar(self, context: StrategyRunContext, view: CausalBarView) -> Optional[StrategySignalRecord]:
        index = view.index
        if index < self.lookback:
            return None
        window = view[index - self.lookback : index]
        prior_high = max(float(c.high) for c in window)
        candle = view.current
        if float(candle.close) <= prior_high:
            return None
        entry = float(candle.close)
        risk = entry - prior_high
        if risk <= 0:
            risk = max(entry * 0.0005, 1e-6)
        signal = Signal(
            action=SignalAction.BUY,
            pattern=f"{self.strategy_id}|break_{self.lookback}",
            index=index,
            price=entry,
            timestamp=candle.timestamp,
            stop_loss=prior_high,
            take_profit=entry + 2.0 * risk,
            score=float(risk),
        )
        st = context.symbol_state()
        st["breaks"] = int(st.get("breaks", 0)) + 1
        return signal_to_record(
            signal,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            symbol=context.symbol,
            diagnostics={"prior_high": prior_high, "breaks": st["breaks"]},
        )

    def finalize(self, context: StrategyRunContext) -> Sequence[StrategySignalRecord]:
        return []
