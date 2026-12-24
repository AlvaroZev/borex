"""Versioned campaign signal contract (distinct from Deborex ground-truth claims)."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Optional


CONTRACT_SCHEMA_VERSION = "campaign55_signal_v1"


@dataclass(frozen=True)
class CampaignSignal:
    strategy_id: str
    strategy_version: str
    config_hash: str
    symbol: str
    timeframe: str
    signal_id: str
    signal_time: str
    available_at: str
    direction: str  # buy|sell
    entry_type: str  # market|limit|stop|close_reference
    entry_price: Optional[float]
    stop_loss: Optional[float]
    take_profit: Optional[float]
    expiry_time: Optional[str]
    invalidation_condition: str
    position_size: Optional[float]
    sizing_metadata: Mapping[str, Any] = field(default_factory=dict)
    signal_reason: str = ""
    source_bar_ids: tuple[str, ...] = ()
    data_provenance: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
    contract_schema_version: str = CONTRACT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["source_bar_ids"] = list(self.source_bar_ids)
        return d

    def fingerprint(self) -> str:
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(payload.encode()).hexdigest()


def config_hash(config: Mapping[str, Any]) -> str:
    payload = json.dumps(dict(config), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def validate_signal_dict(d: Mapping[str, Any]) -> list[str]:
    required = [
        "strategy_id", "strategy_version", "config_hash", "symbol", "timeframe",
        "signal_id", "signal_time", "available_at", "direction", "entry_type",
        "invalidation_condition", "signal_reason", "contract_schema_version",
    ]
    errs = [f"missing:{k}" for k in required if k not in d or d[k] in ("", None)]
    if d.get("direction") not in (None, "buy", "sell"):
        errs.append("direction_invalid")
    if d.get("entry_type") not in (
        None, "market", "limit", "stop", "close_reference", "stop_limit",
    ):
        errs.append("entry_type_invalid")
    if d.get("contract_schema_version") not in (None, CONTRACT_SCHEMA_VERSION):
        errs.append("schema_mismatch")
    return errs
