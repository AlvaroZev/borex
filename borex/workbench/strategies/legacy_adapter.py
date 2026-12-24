"""Wrap existing borex.strategy.base.Strategy on_bar implementations."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from borex.strategy.base import Strategy as LegacyStrategy
from borex.workbench.market import CausalBarView
from borex.workbench.output import StrategySignalRecord, signal_to_record
from borex.workbench.protocol import StrategyRunContext


@dataclass
class LegacyOnBarAdapter:
    """Adapter around an existing on_bar strategy. Does not alter its rules."""

    inner: LegacyStrategy
    strategy_id: str
    strategy_version: str
    _config: dict[str, Any] = field(default_factory=dict, repr=False)

    def validate_config(self, config: Mapping[str, Any]) -> None:
        return None

    def resolved_config_defaults(self) -> Mapping[str, Any]:
        return {}

    def initialize(self, context: StrategyRunContext, config: Mapping[str, Any]) -> None:
        self._config = dict(config)
        # Fresh pending/state by replacing mutable dict fields (do not share across runs).
        for attr in ("_pending", "_last_signal_index", "_pending_retest", "_htf_cache"):
            if hasattr(self.inner, attr):
                current = getattr(self.inner, attr)
                setattr(self.inner, attr, copy.deepcopy(current) if current else {})
        if hasattr(self.inner, "set_context"):
            self.inner.set_context(context.symbol, None)
        elif hasattr(self.inner, "_current_symbol"):
            self.inner._current_symbol = context.symbol

    def on_bar(
        self,
        context: StrategyRunContext,
        view: CausalBarView,
    ) -> Optional[StrategySignalRecord]:
        if hasattr(self.inner, "set_context"):
            self.inner.set_context(context.symbol, None)
        # Causal prefixes allocate a new list each bar. AlexG's _quantized cache
        # keys by id(candles); recycled ids can return a stale shorter series.
        # Invalidate that cache only — do not alter trading rules.
        if hasattr(self.inner, "_quant_candles"):
            self.inner._quant_candles = None
        if hasattr(self.inner, "_quant_id"):
            self.inner._quant_id = None
        # Legacy API receives a list; pass only the causal prefix.
        signal = self.inner.on_bar(view.index, list(view.history), None)
        if signal is None:
            return None
        return signal_to_record(
            signal,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            symbol=context.symbol,
        )

    def finalize(self, context: StrategyRunContext) -> Sequence[StrategySignalRecord]:
        return []


def wrap_legacy_strategy(
    inner: LegacyStrategy,
    *,
    strategy_id: str,
    strategy_version: str,
) -> LegacyOnBarAdapter:
    return LegacyOnBarAdapter(inner=inner, strategy_id=strategy_id, strategy_version=strategy_version)
