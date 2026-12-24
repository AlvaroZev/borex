"""Explicit strategy registry — no eval, no silent discovery of random modules."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from borex.workbench.protocol import StrategyPlugin


Factory = Callable[[Mapping[str, Any]], StrategyPlugin]


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    strategy_version: str
    factory: Factory
    description: str = ""
    kind: str = "custom"  # custom | legacy | rule_pipeline


class StrategyRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, StrategySpec] = {}

    def register(self, spec: StrategySpec, *, replace: bool = False) -> None:
        if not replace and spec.strategy_id in self._specs:
            raise ValueError(f"strategy already registered: {spec.strategy_id}")
        self._specs[spec.strategy_id] = spec

    def get(self, strategy_id: str) -> StrategySpec:
        if strategy_id not in self._specs:
            raise KeyError(f"unknown strategy_id: {strategy_id}")
        return self._specs[strategy_id]

    def create(self, strategy_id: str, config: Optional[Mapping[str, Any]] = None) -> StrategyPlugin:
        spec = self.get(strategy_id)
        plugin = spec.factory(dict(config or {}))
        if plugin.strategy_id != spec.strategy_id:
            raise ValueError(
                f"factory returned strategy_id {plugin.strategy_id!r} != registered {spec.strategy_id!r}"
            )
        plugin.validate_config(dict(config or {}))
        return plugin

    def list(self) -> list[StrategySpec]:
        return [self._specs[k] for k in sorted(self._specs)]


_DEFAULT: StrategyRegistry | None = None


def get_default_registry() -> StrategyRegistry:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = StrategyRegistry()
        from borex.workbench.strategies import register_builtin_strategies

        register_builtin_strategies(_DEFAULT)
    return _DEFAULT
