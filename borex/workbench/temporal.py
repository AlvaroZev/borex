"""Temporal semantics helpers for historical H1→M1 evaluation.

Frozen utc_v2 H1 timestamps are bar-OPEN labels (verified: consecutive hour opens;
each bar's close equals the next bar's open). Strategies that decide on
``candle.close`` become knowable only at bar close = open + 1h.

BAR_ONLY_CAUSAL fills at the earliest M1 open strictly after eligibility.
Signals whose eligibility precedes a symbol's first M1 must be excluded — not
queued until that M1 appears.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

import pandas as pd

from borex.workbench.output import StrategySignalRecord


H1_INTERVAL = pd.Timedelta(hours=1)


def ensure_utc_ts(value) -> pd.Timestamp:
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def h1_bar_open_time(record_or_ts) -> pd.Timestamp:
    if isinstance(record_or_ts, StrategySignalRecord):
        # Prefer explicit diagnostic if present.
        diag = record_or_ts.diagnostics or {}
        if diag.get("h1_bar_open_time"):
            return ensure_utc_ts(diag["h1_bar_open_time"])
        return ensure_utc_ts(record_or_ts.signal_time)
    return ensure_utc_ts(record_or_ts)


def h1_signal_availability_time(bar_open_ts) -> pd.Timestamp:
    """Completed H1 close is knowable at open + 1 hour for bar-open labeled series."""
    return ensure_utc_ts(bar_open_ts) + H1_INTERVAL


def first_m1_after(frame: pd.DataFrame, ts) -> Optional[pd.Timestamp]:
    t = ensure_utc_ts(ts)
    sub = frame[frame["timestamp"] > t]
    if sub.empty:
        return None
    return pd.Timestamp(sub["timestamp"].iloc[0])


def symbol_first_m1(frame: pd.DataFrame) -> Optional[pd.Timestamp]:
    if frame is None or frame.empty:
        return None
    return ensure_utc_ts(frame["timestamp"].iloc[0])


@dataclass
class FilteredSignal:
    record: StrategySignalRecord
    bar_open_time: str
    availability_time: str
    eligible: bool
    exclude_reason: Optional[str]
    expected_fill_m1: Optional[str]
    signal_to_fill_delay_sec: Optional[float]


def filter_signals_for_m1_coverage(
    records: Sequence[StrategySignalRecord],
    *,
    m1_frames: dict[str, pd.DataFrame],
    common_start: pd.Timestamp,
    require_common_start: bool = True,
    window_end_exclusive: Optional[pd.Timestamp] = None,
) -> tuple[list[StrategySignalRecord], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (kept_records_adjusted, exclusions, latency_rows).

    Kept records have ``signal_time`` rewritten to availability time (bar close)
    so Deborex intent.event_time matches knowability. Original bar open is stored
    in diagnostics.
    """
    kept: list[StrategySignalRecord] = []
    exclusions: list[dict[str, Any]] = []
    latency: list[dict[str, Any]] = []
    common_start = ensure_utc_ts(common_start)
    end_excl = ensure_utc_ts(window_end_exclusive) if window_end_exclusive is not None else None

    for rec in records:
        bar_open = h1_bar_open_time(rec)
        avail = h1_signal_availability_time(bar_open)
        frame = m1_frames.get(rec.symbol)
        first = symbol_first_m1(frame) if frame is not None else None
        reason = None
        fill = None
        if end_excl is not None and avail >= end_excl:
            reason = "availability_outside_window_end"
        elif frame is None or frame.empty or first is None:
            reason = "missing_m1_store"
        elif avail < first:
            reason = "eligibility_before_symbol_first_m1"
        elif require_common_start and avail < common_start:
            reason = "eligibility_before_common_m1_start"
        else:
            fill = first_m1_after(frame, avail)
            if fill is None:
                reason = "no_m1_after_eligibility"
            elif end_excl is not None and fill >= end_excl:
                reason = "expected_fill_outside_window_end"

        def _iso(ts: pd.Timestamp) -> str:
            return ensure_utc_ts(ts).isoformat().replace("+00:00", "Z")

        delay = None if fill is None else float((fill - avail).total_seconds())
        row = {
            "intent_id": rec.intent_id,
            "symbol": rec.symbol,
            "bar_open_time": _iso(bar_open),
            "availability_time": _iso(avail),
            "symbol_first_m1": None if first is None else _iso(first),
            "expected_fill_m1": None if fill is None else _iso(fill),
            "signal_to_fill_delay_sec": delay,
            "exclude_reason": reason,
            "pattern": rec.pattern,
            "bar_index": rec.bar_index,
        }
        if reason:
            exclusions.append(row)
            continue
        latency.append(row)
        diag = dict(rec.diagnostics or {})
        diag.update(
            {
                "h1_bar_open_time": bar_open.isoformat().replace("+00:00", "Z"),
                "h1_timestamp_convention": "bar_open",
                "signal_availability_time": avail.isoformat().replace("+00:00", "Z"),
                "signal_availability_rule": "bar_open_plus_1h_for_close_decision",
                "expected_fill_m1": fill.isoformat().replace("+00:00", "Z") if fill is not None else None,
                "original_signal_time": rec.signal_time,
            }
        )
        # Rewrite signal_time to availability for intent.event_time correctness.
        adj = StrategySignalRecord(
            intent_id=rec.intent_id,
            strategy_id=rec.strategy_id,
            strategy_version=rec.strategy_version,
            output_schema_version=rec.output_schema_version,
            symbol=rec.symbol,
            signal_time=avail.isoformat().replace("+00:00", "Z"),
            side=rec.side,
            bar_index=rec.bar_index,
            entry_price=rec.entry_price,
            stop_loss=rec.stop_loss,
            take_profit=rec.take_profit,
            volume=rec.volume,
            quantity_unit=rec.quantity_unit,
            pattern=rec.pattern,
            score=rec.score,
            time_unix=int(avail.timestamp()),
            diagnostics=diag,
        )
        kept.append(adj)
    return kept, exclusions, latency


def equity_chronology_check(equity_curve: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Validate monotonic equity event times (skip non-ISO sentinels)."""
    prev = None
    reversals = []
    iso_rows = 0
    for i, row in enumerate(equity_curve):
        raw = str(row.get("event_time") or "")
        if "T" not in raw:
            continue
        iso_rows += 1
        ts = ensure_utc_ts(raw)
        if prev is not None and ts < prev:
            reversals.append(
                {
                    "index": i,
                    "previous": str(prev),
                    "current": str(ts),
                    "reason": row.get("reason"),
                    "n_open": row.get("n_open"),
                }
            )
        prev = ts if prev is None else max(prev, ts)
    return {
        "ok": len(reversals) == 0,
        "n_iso_events": iso_rows,
        "n_reversals": len(reversals),
        "reversal_samples": reversals[:20],
    }


def assert_fills_after_availability(
    trades: Sequence[dict[str, Any]],
    records_by_id: dict[str, StrategySignalRecord],
) -> dict[str, Any]:
    violations = []
    for t in trades:
        pid = t.get("position_id") or ""
        rec = records_by_id.get(pid)
        if rec is None:
            continue
        avail = ensure_utc_ts(rec.signal_time)
        open_t = ensure_utc_ts(t["open_time"])
        if not (open_t > avail):
            violations.append(
                {
                    "position_id": pid,
                    "availability": str(avail),
                    "open_time": str(open_t),
                }
            )
    return {"ok": not violations, "n_checked": len(trades), "violations": violations[:20]}
