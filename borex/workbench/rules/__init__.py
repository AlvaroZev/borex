"""Composable rule engine for strategies that want configuration-driven pipelines.

Semantics (deterministic):

mode=sequential
  - Rules are evaluated in declared list order.
  - With operator=AND: short-circuits on the first failing *enabled* rule;
    later rules are not evaluated.
  - With operator=OR: short-circuits on the first passing *enabled* rule among
    required rules once a pass is observed after evaluating in order; practically
    sequential OR still evaluates until a required rule passes, then stops.
  - With operator=WEIGHTED: no short-circuit; all enabled rules are evaluated
    (same as independent for scoring).

mode=independent
  - All enabled rules are always evaluated.
  - Operator then combines the collected results.

Disabled rules:
  - Skipped entirely; they do not appear in results and cannot satisfy required_rules.

required_rules:
  - If empty, defaults to all enabled rule ids in declaration order.
  - Required ids missing from results (disabled/unknown) do not count as passes.

WEIGHTED:
  - contribution = weight(rule) * (1 if passed else 0) * max(score, 0)
  - Missing/invalid scores are treated as 0.0 after coercion failure → 0.0
  - If all contributing weights are 0, total is 0 and the decision fails unless
    weight_threshold <= 0.
  - Weights are not renormalized; threshold is absolute against the raw total.

Ties:
  - Boolean operators have no score tie. WEIGHTED uses `total >= threshold`
    (inclusive). Equal totals are therefore passes when exactly at threshold.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable


@dataclass(frozen=True)
class RuleResult:
    passed: bool
    score: float = 0.0
    reason: str = ""
    diagnostics: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Rule(Protocol):
    rule_id: str
    rule_version: str

    def validate_config(self, config: Mapping[str, Any]) -> None:
        ...

    def evaluate(self, context: Mapping[str, Any], inputs: Mapping[str, Any], config: Mapping[str, Any]) -> RuleResult:
        ...


@dataclass
class RuleSpec:
    rule_id: str
    rule_type: str
    rule_version: str
    enabled: bool = True
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineConfig:
    mode: str = "sequential"  # sequential | independent
    operator: str = "AND"  # AND | OR | WEIGHTED
    required_rules: list[str] = field(default_factory=list)
    weight_threshold: float = 1.0
    weights: dict[str, float] = field(default_factory=dict)
    rules: list[RuleSpec] = field(default_factory=list)


class RuleRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Any] = {}

    def register(self, rule_type: str, factory) -> None:
        self._factories[rule_type] = factory

    def create(self, spec: RuleSpec) -> Rule:
        if spec.rule_type not in self._factories:
            raise KeyError(f"unknown rule_type: {spec.rule_type}")
        rule = self._factories[spec.rule_type](spec)
        rule.validate_config(spec.params)
        return rule


def _safe_score(value: Any) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    if score != score:  # NaN
        return 0.0
    return score


def evaluate_pipeline(
    pipeline: PipelineConfig,
    registry: RuleRegistry,
    context: Mapping[str, Any],
    inputs: Mapping[str, Any],
) -> RuleResult:
    results: dict[str, RuleResult] = {}
    required = pipeline.required_rules or [s.rule_id for s in pipeline.rules if s.enabled]
    required_set = set(required)

    for spec in pipeline.rules:
        if not spec.enabled:
            continue
        rule = registry.create(spec)
        result = rule.evaluate(context, inputs, spec.params)
        results[spec.rule_id] = result

        if pipeline.mode == "sequential":
            if pipeline.operator == "AND" and not result.passed:
                return RuleResult(
                    passed=False,
                    score=_safe_score(result.score),
                    reason=f"failed_at:{spec.rule_id}:{result.reason}",
                    diagnostics={
                        "results": {k: v.__dict__ for k, v in results.items()},
                        "short_circuit": True,
                        "mode": pipeline.mode,
                        "operator": pipeline.operator,
                    },
                )
            if pipeline.operator == "OR" and result.passed and spec.rule_id in required_set:
                return RuleResult(
                    passed=True,
                    score=_safe_score(result.score),
                    reason=f"passed_at:{spec.rule_id}:{result.reason}",
                    diagnostics={
                        "results": {k: v.__dict__ for k, v in results.items()},
                        "short_circuit": True,
                        "mode": pipeline.mode,
                        "operator": pipeline.operator,
                    },
                )

    if pipeline.operator == "AND":
        ok = all(rid in results and results[rid].passed for rid in required)
        reason = "all_required_passed" if ok else "and_failed"
    elif pipeline.operator == "OR":
        ok = any(rid in results and results[rid].passed for rid in required)
        reason = "any_required_passed" if ok else "or_failed"
    elif pipeline.operator == "WEIGHTED":
        total = 0.0
        weight_sum = 0.0
        for rid in required:
            if rid not in results:
                continue
            w = float(pipeline.weights.get(rid, 1.0))
            weight_sum += w
            if results[rid].passed:
                total += w * max(_safe_score(results[rid].score), 0.0)
        if weight_sum == 0.0 and float(pipeline.weight_threshold) > 0:
            ok = False
            reason = "weighted_all_zero_weights"
        else:
            ok = total >= float(pipeline.weight_threshold)
            reason = f"weighted_total={total}"
    else:
        raise ValueError(f"unsupported operator {pipeline.operator!r}")

    score = sum(_safe_score(results[r].score) for r in results) / max(len(results), 1)
    return RuleResult(
        passed=ok,
        score=score,
        reason=reason,
        diagnostics={
            "results": {k: v.__dict__ for k, v in results.items()},
            "short_circuit": False,
            "mode": pipeline.mode,
            "operator": pipeline.operator,
        },
    )
