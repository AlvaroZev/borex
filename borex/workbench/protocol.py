"""Strategy plugin protocol and run context."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol, Sequence, Union, runtime_checkable

from borex.workbench.market import CausalBarView
from borex.workbench.output import StrategySignalRecord

BarOutput = Union[None, StrategySignalRecord, Sequence[StrategySignalRecord]]


@dataclass
class StrategyRunContext:
    """Per-run context. Owned by one strategy run; never shared across runs."""

    run_id: str
    symbol: str
    timeframe: str = "1h"
    metadata: dict[str, Any] = field(default_factory=dict)
    # Mutable strategy-owned state (isolated per plugin instance / run).
    # Prefer per-symbol nesting: state["by_symbol"][symbol] = {...}
    state: dict[str, Any] = field(default_factory=dict)

    def symbol_state(self, symbol: str | None = None) -> dict[str, Any]:
        sym = symbol or self.symbol
        by_symbol = self.state.setdefault("by_symbol", {})
        if sym not in by_symbol:
            by_symbol[sym] = {}
        return by_symbol[sym]


@runtime_checkable
class StrategyPlugin(Protocol):
    strategy_id: str
    strategy_version: str

    def validate_config(self, config: Mapping[str, Any]) -> None:
        """Raise ValueError on invalid configuration."""

    def initialize(self, context: StrategyRunContext, config: Mapping[str, Any]) -> None:
        ...

    def on_bar(
        self,
        context: StrategyRunContext,
        view: CausalBarView,
    ) -> BarOutput:
        """Evaluate the completed bar at view.index using only causal history.

        May return None, one StrategySignalRecord, or a sequence of records
        (multiple independent decisions on the same bar). Must not mutate bars.
        """

    def finalize(self, context: StrategyRunContext) -> Sequence[StrategySignalRecord]:
        """Optional trailing signals at end of series."""
        ...

    def resolved_config_defaults(self) -> Mapping[str, Any]:
        """Optional defaults merged under caller config for provenance."""
        return {}
