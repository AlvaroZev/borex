"""Validate strategy outputs before they reach Deborex."""
from __future__ import annotations

import math
from typing import Iterable, Sequence

from borex.workbench.output import OUTPUT_SCHEMA_VERSION, StrategySignalRecord


class StrategyOutputError(ValueError):
    """Invalid strategy output; never silently repaired."""


def _finite(name: str, value: float | None, *, allow_none: bool = False) -> None:
    if value is None:
        if allow_none:
            return
        raise StrategyOutputError(f"{name} is required")
    if not math.isfinite(float(value)):
        raise StrategyOutputError(f"{name} must be finite; got {value!r}")


def validate_record(record: StrategySignalRecord, *, allowed_symbols: set[str] | None = None) -> None:
    loc = f"{record.strategy_id}@{record.symbol}@{record.signal_time}"
    if not record.intent_id:
        raise StrategyOutputError(f"{loc}: intent_id is required")
    if record.output_schema_version != OUTPUT_SCHEMA_VERSION:
        raise StrategyOutputError(
            f"{loc}: output_schema_version {record.output_schema_version!r} != {OUTPUT_SCHEMA_VERSION!r}"
        )
    if record.side not in {"buy", "sell"}:
        raise StrategyOutputError(f"{loc}: side must be buy|sell; got {record.side!r}")
    if not record.symbol:
        raise StrategyOutputError(f"{loc}: symbol is required")
    if allowed_symbols is not None and record.symbol not in allowed_symbols:
        raise StrategyOutputError(f"{loc}: unsupported symbol {record.symbol!r}")
    if "T" not in record.signal_time:
        raise StrategyOutputError(f"{loc}: signal_time must be ISO-8601; got {record.signal_time!r}")
    _finite(f"{loc}.entry_price", record.entry_price)
    _finite(f"{loc}.stop_loss", record.stop_loss, allow_none=True)
    _finite(f"{loc}.take_profit", record.take_profit, allow_none=True)
    _finite(f"{loc}.volume", record.volume, allow_none=True)
    if record.volume is not None and float(record.volume) <= 0:
        raise StrategyOutputError(f"{loc}: volume must be > 0 when provided")
    if record.stop_loss is not None:
        if record.side == "buy" and not (record.stop_loss < record.entry_price):
            raise StrategyOutputError(f"{loc}: buy stop_loss must be below entry")
        if record.side == "sell" and not (record.stop_loss > record.entry_price):
            raise StrategyOutputError(f"{loc}: sell stop_loss must be above entry")
    if record.take_profit is not None:
        if record.side == "buy" and not (record.take_profit > record.entry_price):
            raise StrategyOutputError(f"{loc}: buy take_profit must be above entry")
        if record.side == "sell" and not (record.take_profit < record.entry_price):
            raise StrategyOutputError(f"{loc}: sell take_profit must be below entry")


def validate_records(
    records: Sequence[StrategySignalRecord],
    *,
    allowed_symbols: set[str] | None = None,
) -> list[StrategySignalRecord]:
    seen: set[str] = set()
    out: list[StrategySignalRecord] = []
    for record in records:
        validate_record(record, allowed_symbols=allowed_symbols)
        if record.intent_id in seen:
            raise StrategyOutputError(f"duplicate intent_id {record.intent_id!r}")
        seen.add(record.intent_id)
        out.append(record)
    return out


def assert_no_engine_imports(module_name: str, source: str) -> None:
    import re

    patterns = (
        r"(?m)^\s*from\s+deborex\.engine\b",
        r"(?m)^\s*import\s+deborex\.engine\b",
    )
    for pattern in patterns:
        if re.search(pattern, source):
            raise StrategyOutputError(f"{module_name} must not import Deborex engine internals ({pattern})")
