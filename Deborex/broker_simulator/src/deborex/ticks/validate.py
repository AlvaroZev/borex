"""Validate locally stored tick/quote exports (offline)."""
from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from deborex.instruments import normalize_symbol
from deborex.ticks.normalize import normalize_raw_ticks
from deborex.timeutil import parse_ts, to_iso


@dataclass
class TickValidationReport:
    source_path: str
    source_sha256: str
    symbol: str
    n_raw: int
    n_normalized_complete: int
    n_incomplete: int
    n_duplicates_exact: int
    n_out_of_order: int
    n_zero_or_missing_bid: int
    n_zero_or_missing_ask: int
    n_crossed: int
    n_reconstructed: int
    time_min: Optional[str]
    time_max: Optional[str]
    timestamp_precision: str
    max_gap_seconds: Optional[float]
    gap_p50_seconds: Optional[float]
    gap_p95_seconds: Optional[float]
    position_coverage: list[dict] = field(default_factory=list)
    status: str = "OK"
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_raw(path: Path) -> list[dict]:
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "ticks" in data:
            return list(data["ticks"])
        if isinstance(data, list):
            return data
        raise ValueError(f"Unsupported JSON tick shape in {path}")
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    if path.suffix.lower() == ".parquet":
        return pd.read_parquet(path).to_dict(orient="records")
    raise ValueError(f"Unsupported tick file type: {path.suffix}")


def validate_tick_store(
    path: Path,
    *,
    symbol: str,
    source_id: str = "export",
    positions: Optional[list[dict]] = None,
) -> TickValidationReport:
    raw = _load_raw(path)
    sym = normalize_symbol(symbol)
    # exact duplicate identity on full record subset
    seen = set()
    n_dup = 0
    deduped = []
    for r in raw:
        key = (
            r.get("time_msc") or r.get("time"),
            r.get("bid"),
            r.get("ask"),
            r.get("flags"),
            r.get("volume"),
            r.get("last"),
        )
        if key in seen:
            n_dup += 1
            continue
        seen.add(key)
        deduped.append(r)

    norm = normalize_raw_ticks(deduped, symbol=sym, source_id=source_id)
    complete = [n for n in norm if n.bid is not None and n.ask is not None]
    incomplete = [n for n in norm if n.quality_flag == "incomplete"]
    crossed = [n for n in norm if "crossed" in n.quality_flag]
    reconstructed = [n for n in norm if n.reconstructed]

    times = [parse_ts(n.timestamp_utc) for n in complete]
    n_ooo = 0
    for i in range(1, len(times)):
        if times[i] < times[i - 1]:
            n_ooo += 1

    gaps = []
    for i in range(1, len(times)):
        gaps.append((times[i] - times[i - 1]).total_seconds())

    zero_bid = sum(1 for r in deduped if not r.get("bid") or float(r.get("bid") or 0) <= 0)
    zero_ask = sum(1 for r in deduped if not r.get("ask") or float(r.get("ask") or 0) <= 0)

    # precision heuristic
    has_msc = any(r.get("time_msc") not in (None, "") for r in deduped[:50] or deduped)
    precision = "ms" if has_msc else "s"

    pos_cov = []
    if positions:
        for p in positions:
            if normalize_symbol(p.get("symbol") or "") != sym:
                continue
            o = parse_ts(p["open_time"])
            c = parse_ts(p.get("close_time") or p["open_time"])
            in_win = [t for t in times if o <= t <= c]
            # also proximity to entry/exit (±2s)
            near_entry = any(abs((t - o).total_seconds()) <= 2 for t in times)
            near_exit = any(abs((t - c).total_seconds()) <= 2 for t in times)
            sufficient = len(in_win) >= 2 and near_entry and near_exit
            pos_cov.append(
                {
                    "position_id": p.get("position_id"),
                    "open_time": p.get("open_time"),
                    "close_time": p.get("close_time"),
                    "n_quotes_in_open_close": len(in_win),
                    "near_entry_2s": near_entry,
                    "near_exit_2s": near_exit,
                    "sufficient_for_quote_path": sufficient,
                }
            )

    status = "OK"
    notes = []
    if not complete:
        status = "INSUFFICIENT"
        notes.append("No complete bid/ask quotes after normalization")
    if positions and pos_cov and not any(x["sufficient_for_quote_path"] for x in pos_cov):
        status = "INSUFFICIENT_FOR_POSITIONS"
        notes.append("No position has adequate open-to-close quote coverage")
    elif positions and pos_cov and not all(x["sufficient_for_quote_path"] for x in pos_cov):
        status = "PARTIAL"
        notes.append("Some positions lack adequate quote path coverage")

    return TickValidationReport(
        source_path=str(path),
        source_sha256=_sha256(path),
        symbol=sym,
        n_raw=len(raw),
        n_normalized_complete=len(complete),
        n_incomplete=len(incomplete),
        n_duplicates_exact=n_dup,
        n_out_of_order=n_ooo,
        n_zero_or_missing_bid=zero_bid,
        n_zero_or_missing_ask=zero_ask,
        n_crossed=len(crossed),
        n_reconstructed=len(reconstructed),
        time_min=to_iso(times[0]) if times else None,
        time_max=to_iso(times[-1]) if times else None,
        timestamp_precision=precision,
        max_gap_seconds=max(gaps) if gaps else None,
        gap_p50_seconds=float(pd.Series(gaps).median()) if gaps else None,
        gap_p95_seconds=float(pd.Series(gaps).quantile(0.95)) if gaps else None,
        position_coverage=pos_cov,
        status=status,
        notes=notes,
    )


def write_quotes_csv_for_provider(normalized_path: Path, out_csv: Path) -> int:
    """Convert normalized JSONL/CSV of NormalizedQuote rows into QuoteProvider CSV."""
    if normalized_path.suffix.lower() == ".json":
        rows = json.loads(normalized_path.read_text(encoding="utf-8"))
    else:
        with normalized_path.open(encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
    from deborex.ticks.normalize import NormalizedQuote

    out_rows = []
    for r in rows:
        if isinstance(r, dict) and "bid" in r:
            nq = NormalizedQuote(
                timestamp_utc=r["timestamp_utc"],
                symbol=r["symbol"],
                bid=float(r["bid"]) if r.get("bid") not in (None, "") else None,
                ask=float(r["ask"]) if r.get("ask") not in (None, "") else None,
                source_id=r.get("source_id") or "export",
                sequence=int(r.get("sequence") or 0),
                quality_flag=r.get("quality_flag") or "ok",
                observed_snapshot=str(r.get("observed_snapshot", True)).lower() in ("1", "true"),
                reconstructed=str(r.get("reconstructed", False)).lower() in ("1", "true"),
                raw_bid=None,
                raw_ask=None,
                flags=int(r.get("flags") or 0),
                time_msc=None,
                dataset_version=r.get("dataset_version") or "",
                dataset_hash=r.get("dataset_hash") or "",
            )
            row = nq.to_quote_provider_row()
            if row:
                out_rows.append(row)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    if not out_rows:
        out_csv.write_text("", encoding="utf-8")
        return 0
    keys = list(out_rows[0].keys())
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(out_rows)
    return len(out_rows)
