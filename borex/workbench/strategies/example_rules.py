"""Example configuration-driven rule pipeline strategy."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from borex.models.candle import Signal, SignalAction
from borex.workbench.market import CausalBarView
from borex.workbench.output import StrategySignalRecord, signal_to_record
from borex.workbench.protocol import StrategyRunContext
from borex.workbench.rules import PipelineConfig, RuleSpec, evaluate_pipeline
from borex.workbench.rules.builtins import default_rule_registry


DEFAULT_PIPELINE = {
    "mode": "sequential",
    "operator": "AND",
    "required_rules": ["trend_body", "body_size", "momentum"],
    "rules": [
        {"id": "trend_body", "type": "close_above_open", "version": "1.0.0", "enabled": True, "params": {}},
        {
            "id": "body_size",
            "type": "min_body_fraction",
            "version": "1.0.0",
            "enabled": True,
            "params": {"min_fraction": 0.20},
        },
        {"id": "momentum", "type": "prior_close_higher", "version": "1.0.0", "enabled": True, "params": {}},
    ],
    "decision": {"side": "buy", "sl_pips": 10.0, "tp_pips": 20.0, "pip_size": 0.0001},
}


@dataclass
class ConfigurableRuleStrategy:
    strategy_id: str = "example_rule_pipeline"
    strategy_version: str = "1.0.0"
    config: Mapping[str, Any] = field(default_factory=dict)
    _pipeline: PipelineConfig = field(init=False, repr=False)
    _decision: dict[str, Any] = field(default_factory=dict, repr=False)
    _cooldown: int = 1

    def resolved_config_defaults(self) -> Mapping[str, Any]:
        return {"pipeline": DEFAULT_PIPELINE, "signal_cooldown": 1}

    def validate_config(self, config: Mapping[str, Any]) -> None:
        pipe = config.get("pipeline") or DEFAULT_PIPELINE
        if pipe.get("operator") not in {"AND", "OR", "WEIGHTED"}:
            raise ValueError("pipeline.operator must be AND|OR|WEIGHTED")
        if pipe.get("mode") not in {"sequential", "independent"}:
            raise ValueError("pipeline.mode must be sequential|independent")
        for rule in pipe.get("rules") or []:
            if "type" not in rule or "id" not in rule or "version" not in rule:
                raise ValueError("each rule requires id, type, version")

    def initialize(self, context: StrategyRunContext, config: Mapping[str, Any]) -> None:
        raw = dict(config.get("pipeline") or DEFAULT_PIPELINE)
        self._decision = dict(raw.get("decision") or DEFAULT_PIPELINE["decision"])
        self._cooldown = int(config.get("signal_cooldown", 1))
        st = context.symbol_state()
        st["last_index"] = -10**9
        self._pipeline = PipelineConfig(
            mode=str(raw.get("mode", "sequential")),
            operator=str(raw.get("operator", "AND")),
            required_rules=list(raw.get("required_rules") or []),
            weight_threshold=float(raw.get("weight_threshold", 1.0)),
            weights=dict(raw.get("weights") or {}),
            rules=[
                RuleSpec(
                    rule_id=r["id"],
                    rule_type=r["type"],
                    rule_version=str(r["version"]),
                    enabled=bool(r.get("enabled", True)),
                    params=dict(r.get("params") or {}),
                )
                for r in raw.get("rules") or []
            ],
        )
        context.state["rule_versions"] = {r.rule_id: r.rule_version for r in self._pipeline.rules}

    def on_bar(self, context: StrategyRunContext, view: CausalBarView) -> Optional[StrategySignalRecord]:
        index = view.index
        if index <= 0:
            return None
        st = context.symbol_state()
        last = int(st.get("last_index", -10**9))
        if index - last < self._cooldown:
            return None
        candle = view.current
        prev = view[index - 1]
        result = evaluate_pipeline(
            self._pipeline,
            default_rule_registry(),
            {"symbol": context.symbol, "index": index},
            {"candle": candle, "prev_close": prev.close},
        )
        if not result.passed:
            return None
        side = str(self._decision.get("side", "buy")).lower()
        pip = float(self._decision.get("pip_size", 0.0001))
        sl_pips = float(self._decision.get("sl_pips", 10.0))
        tp_pips = float(self._decision.get("tp_pips", 20.0))
        entry = float(candle.close)
        if side == "buy":
            action = SignalAction.BUY
            sl = entry - sl_pips * pip
            tp = entry + tp_pips * pip
        else:
            action = SignalAction.SELL
            sl = entry + sl_pips * pip
            tp = entry - tp_pips * pip
        signal = Signal(
            action=action,
            pattern=f"{self.strategy_id}|{result.reason}",
            index=index,
            price=entry,
            timestamp=candle.timestamp,
            stop_loss=sl,
            take_profit=tp,
            score=float(result.score),
        )
        st["last_index"] = index
        return signal_to_record(
            signal,
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            symbol=context.symbol,
            diagnostics={"rule_pipeline": result.diagnostics, "rule_versions": context.state.get("rule_versions")},
        )

    def finalize(self, context: StrategyRunContext) -> Sequence[StrategySignalRecord]:
        return []
