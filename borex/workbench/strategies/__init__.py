"""Strategy plugins for the workbench."""
from __future__ import annotations

from borex.workbench.registry import StrategyRegistry, StrategySpec
from borex.workbench.strategies.evaluation_accounting import EvaluationAccountingStrategy
from borex.workbench.strategies.example_custom import CustomBreakStrategy
from borex.workbench.strategies.example_rules import ConfigurableRuleStrategy
from borex.workbench.strategies.example_stateful import StatefulMomentumStrategy
from borex.workbench.strategies.legacy_adapter import LegacyOnBarAdapter, wrap_legacy_strategy
from borex.workbench.strategies.legacy_fixture import DeterministicLegacyFixture


def register_builtin_strategies(registry: StrategyRegistry) -> None:
    registry.register(
        StrategySpec(
            strategy_id="example_rule_pipeline",
            strategy_version="1.0.0",
            factory=lambda cfg: ConfigurableRuleStrategy(config=cfg),
            description="YAML/JSON-configurable sequential/AND/OR/weighted demo pipeline",
            kind="rule_pipeline",
        )
    )
    registry.register(
        StrategySpec(
            strategy_id="example_custom_break",
            strategy_version="1.0.0",
            factory=lambda cfg: CustomBreakStrategy(config=cfg),
            description="Custom-code strategy that does not use the rule engine",
            kind="custom",
        )
    )
    registry.register(
        StrategySpec(
            strategy_id="example_stateful_momentum",
            strategy_version="1.0.0",
            factory=lambda cfg: StatefulMomentumStrategy(config=cfg),
            description="Stateful custom strategy; optional multi-decision same-bar outputs",
            kind="custom",
        )
    )
    registry.register(
        StrategySpec(
            strategy_id="evaluation_accounting_fixture",
            strategy_version="1.0.0",
            factory=lambda cfg: EvaluationAccountingStrategy(config=cfg),
            description="Deterministic multi-symbol signals for evaluation accounting fixtures",
            kind="custom",
        )
    )
    registry.register(
        StrategySpec(
            strategy_id="deterministic_legacy_fixture",
            strategy_version="1.0.0",
            factory=lambda cfg: wrap_legacy_strategy(
                DeterministicLegacyFixture(),
                strategy_id="deterministic_legacy_fixture",
                strategy_version="1.0.0",
            ),
            description="Legacy on_bar fixture with known non-empty buy/sell signals",
            kind="legacy",
        )
    )

    def _alexg8_factory(cfg):
        from borex.alexg import AlexG8Strategy
        from borex.workbench.strategies.legacy_adapter import wrap_legacy_strategy

        params = {k: v for k, v in cfg.items() if k != "min_bars_override"}
        strat = AlexG8Strategy(**params) if params else AlexG8Strategy()
        if "min_bars_override" in cfg:
            strat.min_bars = int(cfg["min_bars_override"])
        return wrap_legacy_strategy(strat, strategy_id="alexg8", strategy_version="8.0.0-workbench")

    registry.register(
        StrategySpec(
            strategy_id="alexg8",
            strategy_version="8.0.0-workbench",
            factory=_alexg8_factory,
            description="AlexG8 wrapped without changing its trading rules",
            kind="legacy",
        )
    )

    def _alexg9_factory(cfg):
        from borex.alexg import AlexG9Strategy
        from borex.workbench.strategies.legacy_adapter import wrap_legacy_strategy

        params = {k: v for k, v in cfg.items() if k != "min_bars_override"}
        strat = AlexG9Strategy(**params) if params else AlexG9Strategy()
        if "min_bars_override" in cfg:
            strat.min_bars = int(cfg["min_bars_override"])
        return wrap_legacy_strategy(strat, strategy_id="alexg9", strategy_version="9.0.0-workbench")

    registry.register(
        StrategySpec(
            strategy_id="alexg9",
            strategy_version="9.0.0-workbench",
            factory=_alexg9_factory,
            description="AlexG9 wrapped without changing its trading rules",
            kind="legacy",
        )
    )


__all__ = [
    "register_builtin_strategies",
    "LegacyOnBarAdapter",
    "ConfigurableRuleStrategy",
    "CustomBreakStrategy",
    "StatefulMomentumStrategy",
]
