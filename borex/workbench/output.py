"""Canonical strategy output contract (stable across strategy implementations).

Maps onto the existing Borex decision serialization and Deborex OrderIntent fields
without inventing conflicting names or units.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from borex.models.candle import Signal, SignalAction

# Separate from strategy_version. Changing strategy logic does not change this.
OUTPUT_SCHEMA_VERSION = "1.0.0"


def _as_utc_iso(ts: object) -> str:
    if isinstance(ts, datetime):
        t = ts
    else:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    else:
        t = t.astimezone(timezone.utc)
    return t.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class StrategySignalRecord:
    """Normalized strategy intent before Deborex adaptation.

    Field semantics mirror ``decision_from_signal`` plus provenance needed by
    OrderIntent. Diagnostics are optional and never required by consumers.
    """

    intent_id: str
    strategy_id: str
    strategy_version: str
    output_schema_version: str
    symbol: str
    signal_time: str
    side: str  # buy | sell
    bar_index: int
    entry_price: float
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    volume: Optional[float] = None  # lots when strategy sizes explicitly
    quantity_unit: str = "lots"
    pattern: str = ""
    score: float = 0.0
    time_unix: int = 0
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_decision_dict(self) -> dict[str, Any]:
        """Compatibility with borex.backtest.multi_market_engine.decision_from_signal."""
        return {
            "symbol": self.symbol,
            "index": int(self.bar_index),
            "action": self.side,
            "pattern": self.pattern or "",
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "price": float(self.entry_price or 0.0),
            "time_unix": int(self.time_unix),
            "score": float(self.score or 0.0),
        }

    def to_canonical_dict(self) -> dict[str, Any]:
        return asdict(self)


def signal_to_record(
    signal: Signal,
    *,
    strategy_id: str,
    strategy_version: str,
    symbol: str,
    intent_id: Optional[str] = None,
    volume: Optional[float] = None,
    diagnostics: Optional[dict[str, Any]] = None,
) -> StrategySignalRecord:
    action = signal.action.value if isinstance(signal.action, SignalAction) else str(signal.action)
    if action not in {"buy", "sell"}:
        raise ValueError(f"unsupported signal action {action!r}")
    iso = _as_utc_iso(signal.timestamp)
    try:
        unix = int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
    except Exception:
        unix = 0
    eid = intent_id or f"{strategy_id}:{symbol}:{unix}:{signal.index}:{action}"
    return StrategySignalRecord(
        intent_id=eid,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        output_schema_version=OUTPUT_SCHEMA_VERSION,
        symbol=symbol,
        signal_time=iso,
        side=action,
        bar_index=int(signal.index),
        entry_price=float(signal.price),
        stop_loss=None if signal.stop_loss is None else float(signal.stop_loss),
        take_profit=None if signal.take_profit is None else float(signal.take_profit),
        volume=volume,
        pattern=signal.pattern or "",
        score=float(signal.score or 0.0),
        time_unix=unix,
        diagnostics=dict(diagnostics or {}),
    )


def fingerprint_records(records: list[StrategySignalRecord]) -> str:
    payload = [r.to_canonical_dict() for r in records]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
