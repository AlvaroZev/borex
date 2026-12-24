"""Local CSV ingest for optional evidence packs — no network."""
from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence, Type, TypeVar

from pydantic import BaseModel, ValidationError

from deborex.evidence.schemas import (
    EVIDENCE_SCHEMA_VERSION,
    FinancingRateRow,
    QuoteTick,
    SLTPModificationEvent,
    SpreadObservation,
)
from deborex.instruments import normalize_symbol
from deborex.timeutil import parse_ts, to_iso

T = TypeVar("T", bound=BaseModel)


@dataclass
class EvidenceManifest:
    schema_version: str
    kind: str
    source_path: str
    source_sha256: str
    n_rows: int
    n_rejected: int
    n_duplicates: int
    n_crossed_quotes: int = 0
    time_min: Optional[str] = None
    time_max: Optional[str] = None
    symbols: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_dicts(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def ingest_quotes_csv(path: Path) -> tuple[list[QuoteTick], EvidenceManifest]:
    """Parse quote ticks. Rejects invalid rows; flags crossed quotes; drops exact dupes."""
    raw = _read_dicts(path)
    rows: list[QuoteTick] = []
    rejected = 0
    dupes = 0
    seen: set[tuple] = set()
    crossed = 0
    for r in raw:
        try:
            q = QuoteTick(
                timestamp_utc=to_iso(r.get("timestamp_utc") or r.get("timestamp") or ""),
                symbol=normalize_symbol(r.get("symbol") or ""),
                bid=float(r["bid"]),
                ask=float(r["ask"]),
                source_id=str(r.get("source_id") or "unknown"),
                source_timestamp_precision=str(r.get("source_timestamp_precision") or "unknown"),
                sequence=int(r["sequence"]) if r.get("sequence") not in (None, "") else None,
                quality_flag=str(r.get("quality_flag") or "ok"),
                dataset_version=str(r.get("dataset_version") or ""),
                dataset_hash=str(r.get("dataset_hash") or ""),
            )
        except (ValidationError, KeyError, ValueError, TypeError):
            rejected += 1
            continue
        if not q.symbol:
            rejected += 1
            continue
        key = (q.timestamp_utc, q.symbol, q.bid, q.ask, q.sequence)
        if key in seen:
            dupes += 1
            continue
        seen.add(key)
        if q.quality_flag == "crossed" or q.bid > q.ask:
            crossed += 1
        rows.append(q)
    rows.sort(key=lambda x: (x.timestamp_utc, x.symbol, x.sequence or -1))
    times = [r.timestamp_utc for r in rows]
    manifest = EvidenceManifest(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        kind="quotes",
        source_path=str(path),
        source_sha256=_sha256(path),
        n_rows=len(rows),
        n_rejected=rejected,
        n_duplicates=dupes,
        n_crossed_quotes=crossed,
        time_min=min(times) if times else None,
        time_max=max(times) if times else None,
        symbols=sorted({r.symbol for r in rows}),
        notes=["Bid/ask are never synthesized from OHLC close in this importer."],
    )
    return rows, manifest


def ingest_spreads_csv(path: Path) -> tuple[list[SpreadObservation], EvidenceManifest]:
    raw = _read_dicts(path)
    rows: list[SpreadObservation] = []
    rejected = 0
    for r in raw:
        try:
            kind = str(r.get("kind") or "measured")
            if kind not in ("measured", "model_assumption"):
                rejected += 1
                continue
            ts = r.get("timestamp_utc") or r.get("timestamp") or None
            row = SpreadObservation(
                symbol=normalize_symbol(r.get("symbol") or ""),
                timestamp_utc=to_iso(ts) if ts else None,
                session=r.get("session") or None,
                bid=float(r["bid"]) if r.get("bid") not in (None, "") else None,
                ask=float(r["ask"]) if r.get("ask") not in (None, "") else None,
                spread=float(r["spread"]),
                source_id=str(r.get("source_id") or "unknown"),
                sampling_frequency=str(r.get("sampling_frequency") or "unknown"),
                price_basis=str(r.get("price_basis") or "unknown"),
                confidence=str(r.get("confidence") or "medium"),
                coverage_note=str(r.get("coverage_note") or ""),
                kind=kind,
            )
        except (ValidationError, KeyError, ValueError, TypeError):
            rejected += 1
            continue
        if not row.symbol:
            rejected += 1
            continue
        rows.append(row)
    manifest = EvidenceManifest(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        kind="spreads",
        source_path=str(path),
        source_sha256=_sha256(path),
        n_rows=len(rows),
        n_rejected=rejected,
        n_duplicates=0,
        symbols=sorted({r.symbol for r in rows}),
        notes=["measured vs model_assumption kept distinct."],
    )
    return rows, manifest


def ingest_sltp_mods_csv(path: Path) -> tuple[list[SLTPModificationEvent], EvidenceManifest]:
    raw = _read_dicts(path)
    rows: list[SLTPModificationEvent] = []
    rejected = 0
    for r in raw:
        try:
            def optf(k):
                v = r.get(k)
                return float(v) if v not in (None, "") else None

            row = SLTPModificationEvent(
                position_id=str(r["position_id"]),
                order_id=str(r["order_id"]) if r.get("order_id") else None,
                event_time_utc=to_iso(r.get("event_time_utc") or r.get("timestamp") or ""),
                event_type=str(r.get("event_type") or "unknown"),
                previous_sl=optf("previous_sl"),
                previous_tp=optf("previous_tp"),
                requested_sl=optf("requested_sl"),
                requested_tp=optf("requested_tp"),
                accepted_sl=optf("accepted_sl"),
                accepted_tp=optf("accepted_tp"),
                source_id=str(r.get("source_id") or "unknown"),
                confidence=str(r.get("confidence") or "medium"),
                is_broker_outcome=str(r.get("is_broker_outcome") or "").lower() in ("1", "true", "yes"),
            )
        except (ValidationError, KeyError, ValueError, TypeError):
            rejected += 1
            continue
        rows.append(row)
    rows.sort(key=lambda x: (x.event_time_utc, x.position_id))
    times = [r.event_time_utc for r in rows]
    manifest = EvidenceManifest(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        kind="sltp_modifications",
        source_path=str(path),
        source_sha256=_sha256(path),
        n_rows=len(rows),
        n_rejected=rejected,
        n_duplicates=0,
        time_min=min(times) if times else None,
        time_max=max(times) if times else None,
        notes=["Requests and broker outcomes are separate fields; do not collapse."],
    )
    return rows, manifest


def ingest_financing_csv(path: Path) -> tuple[list[FinancingRateRow], EvidenceManifest]:
    raw = _read_dicts(path)
    rows: list[FinancingRateRow] = []
    rejected = 0
    for r in raw:
        try:
            side = str(r.get("side") or "").lower()
            if side in ("long",):
                side = "buy"
            if side in ("short",):
                side = "sell"
            if side not in ("buy", "sell"):
                rejected += 1
                continue
            row = FinancingRateRow(
                symbol=normalize_symbol(r.get("symbol") or ""),
                side=side,
                applicable_date=str(r.get("applicable_date") or r.get("date") or ""),
                rate=float(r["rate"]),
                rate_unit=str(r.get("rate_unit") or "usd_per_lot_per_night"),
                currency=str(r.get("currency") or "USD"),
                rollover_multiplier=float(r.get("rollover_multiplier") or 1.0),
                conversion_method=str(r.get("conversion_method") or "account_currency"),
                source_id=str(r.get("source_id") or "unknown"),
                dataset_version=str(r.get("dataset_version") or ""),
            )
        except (ValidationError, KeyError, ValueError, TypeError):
            rejected += 1
            continue
        if not row.symbol or not row.applicable_date:
            rejected += 1
            continue
        rows.append(row)
    manifest = EvidenceManifest(
        schema_version=EVIDENCE_SCHEMA_VERSION,
        kind="financing",
        source_path=str(path),
        source_sha256=_sha256(path),
        n_rows=len(rows),
        n_rejected=rejected,
        n_duplicates=0,
        symbols=sorted({r.symbol for r in rows}),
        notes=[
            "Do not fit per-trade swap from the validation cohort into rates used to claim predictive accuracy."
        ],
    )
    return rows, manifest
