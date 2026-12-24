"""Modular strategy workbench — replaceable strategies, stable output contract.

Boundaries:
- Strategies and rules never import Deborex engine internals.
- Deborex remains the execution simulator and is strategy-agnostic.
- The adapter converts validated strategy outputs into OrderIntent-shaped payloads.
"""

from __future__ import annotations

from borex.workbench.output import OUTPUT_SCHEMA_VERSION, StrategySignalRecord
from borex.workbench.protocol import StrategyPlugin, StrategyRunContext
from borex.workbench.registry import StrategyRegistry, get_default_registry

__all__ = [
    "OUTPUT_SCHEMA_VERSION",
    "StrategyPlugin",
    "StrategyRunContext",
    "StrategySignalRecord",
    "StrategyRegistry",
    "get_default_registry",
]
