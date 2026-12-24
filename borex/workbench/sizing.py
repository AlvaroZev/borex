"""Explicit, reproducible position-sizing policies for strategy evaluation.

Sizing is resolved before Deborex execution and recorded in run artifacts.
Strategies may still set ``StrategySignalRecord.volume``; policies decide how
missing volumes are filled and whether strategy-supplied volumes are honored.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from borex.workbench.output import StrategySignalRecord


class SizingError(ValueError):
    """Invalid or unsupported sizing configuration."""


@dataclass(frozen=True)
class SizingPolicy:
    policy_id: str
    policy_version: str
    lot_size: float
    quantity_unit: str = "lots"
    honor_strategy_volume: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "lot_size": self.lot_size,
            "quantity_unit": self.quantity_unit,
            "honor_strategy_volume": self.honor_strategy_volume,
            "description": self.description,
        }


FIXED_LOT_010 = SizingPolicy(
    policy_id="fixed_lot",
    policy_version="1.0.0",
    lot_size=0.10,
    honor_strategy_volume=False,
    description="Fixed 0.10 lots for every OPEN intent; strategy volume ignored.",
)

SESSION_DEFAULT_010 = SizingPolicy(
    policy_id="session_default_lot",
    policy_version="1.0.0",
    lot_size=0.10,
    honor_strategy_volume=True,
    description="Use strategy volume when present; otherwise session-default 0.10 lots.",
)


SIZING_REGISTRY: dict[str, SizingPolicy] = {
    FIXED_LOT_010.policy_id: FIXED_LOT_010,
    SESSION_DEFAULT_010.policy_id: SESSION_DEFAULT_010,
}


def get_sizing_policy(policy_id: str, *, lot_size: Optional[float] = None) -> SizingPolicy:
    if policy_id not in SIZING_REGISTRY:
        raise SizingError(f"unknown sizing policy_id: {policy_id!r}; known={sorted(SIZING_REGISTRY)}")
    base = SIZING_REGISTRY[policy_id]
    if lot_size is None:
        return base
    if float(lot_size) <= 0:
        raise SizingError("lot_size must be > 0")
    return SizingPolicy(
        policy_id=base.policy_id,
        policy_version=base.policy_version,
        lot_size=float(lot_size),
        quantity_unit=base.quantity_unit,
        honor_strategy_volume=base.honor_strategy_volume,
        description=base.description + f" (lot_size override={lot_size})",
    )


@dataclass
class SizedRecord:
    record: StrategySignalRecord
    effective_volume: float
    volume_source: str  # strategy | policy_default
    policy_id: str
    policy_version: str
    quantity_unit: str


def apply_sizing(
    records: Sequence[StrategySignalRecord],
    policy: SizingPolicy,
) -> list[SizedRecord]:
    out: list[SizedRecord] = []
    for record in records:
        if policy.honor_strategy_volume and record.volume is not None:
            vol = float(record.volume)
            source = "strategy"
        else:
            vol = float(policy.lot_size)
            source = "policy_default" if record.volume is None else "policy_override"
        if vol <= 0:
            raise SizingError(f"effective volume must be > 0 for {record.intent_id}")
        # Materialize volume onto a new record for downstream adapter.
        sized = StrategySignalRecord(
            intent_id=record.intent_id,
            strategy_id=record.strategy_id,
            strategy_version=record.strategy_version,
            output_schema_version=record.output_schema_version,
            symbol=record.symbol,
            signal_time=record.signal_time,
            side=record.side,
            bar_index=record.bar_index,
            entry_price=record.entry_price,
            stop_loss=record.stop_loss,
            take_profit=record.take_profit,
            volume=vol,
            quantity_unit=policy.quantity_unit,
            pattern=record.pattern,
            score=record.score,
            time_unix=record.time_unix,
            diagnostics={
                **dict(record.diagnostics or {}),
                "sizing": {
                    "policy_id": policy.policy_id,
                    "policy_version": policy.policy_version,
                    "effective_volume": vol,
                    "volume_source": source,
                    "quantity_unit": policy.quantity_unit,
                },
            },
        )
        out.append(
            SizedRecord(
                record=sized,
                effective_volume=vol,
                volume_source=source,
                policy_id=policy.policy_id,
                policy_version=policy.policy_version,
                quantity_unit=policy.quantity_unit,
            )
        )
    return out


def sizing_summary(sized: Sequence[SizedRecord], *, starting_capital: float) -> dict[str, Any]:
    return {
        "starting_capital": float(starting_capital),
        "policy_id": sized[0].policy_id if sized else None,
        "policy_version": sized[0].policy_version if sized else None,
        "n_intents": len(sized),
        "volumes": [
            {
                "intent_id": s.record.intent_id,
                "symbol": s.record.symbol,
                "effective_volume": s.effective_volume,
                "volume_source": s.volume_source,
                "quantity_unit": s.quantity_unit,
            }
            for s in sized
        ],
    }
