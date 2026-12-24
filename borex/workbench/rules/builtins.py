"""Built-in deterministic demo rules (not trading advice)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from borex.workbench.rules import RuleRegistry, RuleResult, RuleSpec


@dataclass
class CloseAboveOpenRule:
    rule_id: str = "close_above_open"
    rule_version: str = "1.0.0"

    def validate_config(self, config: Mapping[str, Any]) -> None:
        return None

    def evaluate(self, context: Mapping[str, Any], inputs: Mapping[str, Any], config: Mapping[str, Any]) -> RuleResult:
        candle = inputs["candle"]
        passed = float(candle.close) > float(candle.open)
        return RuleResult(passed=passed, score=1.0 if passed else 0.0, reason="bullish_body" if passed else "not_bullish")


@dataclass
class MinBodyFractionRule:
    rule_id: str = "min_body_fraction"
    rule_version: str = "1.0.0"

    def validate_config(self, config: Mapping[str, Any]) -> None:
        if float(config.get("min_fraction", 0.0)) < 0:
            raise ValueError("min_fraction must be >= 0")

    def evaluate(self, context: Mapping[str, Any], inputs: Mapping[str, Any], config: Mapping[str, Any]) -> RuleResult:
        candle = inputs["candle"]
        rng = max(float(candle.high) - float(candle.low), 1e-12)
        body = abs(float(candle.close) - float(candle.open))
        frac = body / rng
        need = float(config.get("min_fraction", 0.25))
        passed = frac >= need
        return RuleResult(
            passed=passed,
            score=frac,
            reason="body_ok" if passed else "body_too_small",
            diagnostics={"body_fraction": frac, "required": need},
        )


@dataclass
class PriorCloseHigherRule:
    """Stateful-friendly: uses previous close from inputs/context."""

    rule_id: str = "prior_close_higher"
    rule_version: str = "1.0.0"

    def validate_config(self, config: Mapping[str, Any]) -> None:
        return None

    def evaluate(self, context: Mapping[str, Any], inputs: Mapping[str, Any], config: Mapping[str, Any]) -> RuleResult:
        candle = inputs["candle"]
        prev = inputs.get("prev_close")
        if prev is None:
            return RuleResult(passed=False, score=0.0, reason="no_prev_close")
        passed = float(candle.close) > float(prev)
        return RuleResult(passed=passed, score=1.0 if passed else 0.0, reason="higher_close" if passed else "not_higher")


def register_builtin_rules(registry: RuleRegistry) -> None:
    registry.register("close_above_open", lambda spec: CloseAboveOpenRule(rule_id=spec.rule_id))
    registry.register("min_body_fraction", lambda spec: MinBodyFractionRule(rule_id=spec.rule_id))
    registry.register("prior_close_higher", lambda spec: PriorCloseHigherRule(rule_id=spec.rule_id))


def default_rule_registry() -> RuleRegistry:
    reg = RuleRegistry()
    register_builtin_rules(reg)
    return reg
