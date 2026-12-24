"""Versioned evidence row schemas — offline import only."""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, model_validator

EVIDENCE_SCHEMA_VERSION = "1.0.0"


class QuoteTick(BaseModel):
    schema_version: str = EVIDENCE_SCHEMA_VERSION
    timestamp_utc: str  # ISO-8601 UTC
    symbol: str
    bid: float
    ask: float
    source_id: str
    source_timestamp_precision: str = "unknown"  # ms | us | ns | unknown
    sequence: Optional[int] = None
    quality_flag: str = "ok"  # ok | suspect | crossed | gap
    dataset_version: str = ""
    dataset_hash: str = ""

    @model_validator(mode="after")
    def _check_cross(self):
        if self.bid > self.ask:
            object.__setattr__(self, "quality_flag", "crossed")
        return self


class SpreadObservation(BaseModel):
    schema_version: str = EVIDENCE_SCHEMA_VERSION
    symbol: str
    timestamp_utc: Optional[str] = None
    session: Optional[str] = None  # e.g. london | ny | asia | rollover
    bid: Optional[float] = None
    ask: Optional[float] = None
    spread: float
    source_id: str
    sampling_frequency: str = "unknown"
    price_basis: str = "unknown"  # bid | ask | mid | unknown
    confidence: str = "medium"
    coverage_note: str = ""
    kind: str = "measured"  # measured | model_assumption


class SLTPModificationEvent(BaseModel):
    schema_version: str = EVIDENCE_SCHEMA_VERSION
    position_id: str
    order_id: Optional[str] = None
    event_time_utc: str
    event_type: str  # request | accepted | rejected | unknown
    previous_sl: Optional[float] = None
    previous_tp: Optional[float] = None
    requested_sl: Optional[float] = None
    requested_tp: Optional[float] = None
    accepted_sl: Optional[float] = None
    accepted_tp: Optional[float] = None
    source_id: str
    confidence: str = "medium"
    # Distinguishes strategy request from broker outcome
    is_broker_outcome: bool = False


class FinancingRateRow(BaseModel):
    schema_version: str = EVIDENCE_SCHEMA_VERSION
    symbol: str
    side: str  # buy | sell | long | short
    applicable_date: str  # YYYY-MM-DD or rollover session id
    rate: float
    rate_unit: str  # usd_per_lot_per_night | points | percent
    currency: str = "USD"
    rollover_multiplier: float = 1.0
    conversion_method: str = "account_currency"
    source_id: str
    dataset_version: str = ""
