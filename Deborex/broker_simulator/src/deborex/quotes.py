"""Quote evidence provider — observed bid/ask only, never synthesized from OHLC."""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

import pandas as pd

from deborex.evidence.ingest import ingest_quotes_csv
from deborex.instruments import normalize_symbol
from deborex.timeutil import parse_ts, to_iso


@dataclass(frozen=True)
class QuoteEvent:
    timestamp: pd.Timestamp
    symbol: str
    bid: float
    ask: float
    source_id: str
    sequence: Optional[int] = None
    quality_flag: str = "ok"
    dataset_version: str = ""
    dataset_hash: str = ""
    observed: bool = True  # False only for labeled synthetic fixtures

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid


@dataclass
class QuoteProvider:
    """In-memory chronological quote store."""

    frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    manifests: list[dict] = field(default_factory=list)
    synthetic: bool = False
    # Bumped when frames are replaced. The merge index is rebuilt lazily.
    _index_generation: int = 0
    _symbol_quote_index: Optional[tuple] = None

    def load_csv(self, path: Path, *, mark_synthetic: bool = False) -> None:
        rows, man = ingest_quotes_csv(path)
        self.manifests.append(
            {
                **{
                    "source_path": man.source_path,
                    "source_sha256": man.source_sha256,
                    "n_rows": man.n_rows,
                    "n_rejected": man.n_rejected,
                    "n_duplicates": man.n_duplicates,
                    "n_crossed_quotes": man.n_crossed_quotes,
                    "time_min": man.time_min,
                    "time_max": man.time_max,
                    "symbols": man.symbols,
                },
                "synthetic": mark_synthetic,
            }
        )
        if mark_synthetic:
            self.synthetic = True
        by_sym: dict[str, list] = {}
        for q in rows:
            by_sym.setdefault(q.symbol, []).append(
                {
                    "timestamp": parse_ts(q.timestamp_utc),
                    "bid": q.bid,
                    "ask": q.ask,
                    "source_id": q.source_id,
                    "sequence": q.sequence,
                    "quality_flag": q.quality_flag,
                    "dataset_version": q.dataset_version,
                    "dataset_hash": q.dataset_hash,
                    "observed": not mark_synthetic,
                }
            )
        for sym, recs in by_sym.items():
            df = pd.DataFrame(recs).sort_values(["timestamp", "sequence"], kind="mergesort")
            df = df.drop_duplicates(["timestamp", "bid", "ask", "sequence"], keep="first")
            if sym in self.frames:
                self.frames[sym] = (
                    pd.concat([self.frames[sym], df], ignore_index=True)
                    .sort_values(["timestamp", "sequence"], kind="mergesort")
                    .drop_duplicates(["timestamp", "bid", "ask", "sequence"], keep="first")
                    .reset_index(drop=True)
                )
            else:
                self.frames[sym] = df.reset_index(drop=True)
        self.invalidate_quote_index()

    def invalidate_quote_index(self) -> None:
        self._index_generation = int(self._index_generation) + 1
        self._symbol_quote_index = None

    def load_events(self, events: list[QuoteEvent], *, mark_synthetic: bool = False) -> None:
        """Load in-memory events (tests / fixtures)."""
        if mark_synthetic:
            self.synthetic = True
        by_sym: dict[str, list] = {}
        for q in events:
            sym = normalize_symbol(q.symbol)
            by_sym.setdefault(sym, []).append(
                {
                    "timestamp": parse_ts(q.timestamp),
                    "bid": q.bid,
                    "ask": q.ask,
                    "source_id": q.source_id,
                    "sequence": q.sequence,
                    "quality_flag": q.quality_flag,
                    "dataset_version": q.dataset_version,
                    "dataset_hash": q.dataset_hash,
                    "observed": q.observed and not mark_synthetic,
                }
            )
        for sym, recs in by_sym.items():
            df = pd.DataFrame(recs).sort_values(["timestamp", "sequence"], kind="mergesort")
            if sym in self.frames:
                self.frames[sym] = (
                    pd.concat([self.frames[sym], df], ignore_index=True)
                    .sort_values(["timestamp", "sequence"], kind="mergesort")
                    .reset_index(drop=True)
                )
            else:
                self.frames[sym] = df.reset_index(drop=True)
        self.manifests.append(
            {
                "source_path": "in_memory",
                "n_rows": sum(len(v) for v in by_sym.values()),
                "synthetic": mark_synthetic,
                "symbols": sorted(by_sym),
            }
        )
        self.invalidate_quote_index()

    def _streams(self) -> dict:
        from deborex.quote_scheduler import quote_streams

        return quote_streams(self)

    def symbols(self) -> list[str]:
        return sorted(self.frames)

    def coverage(self, symbol: str) -> dict:
        sym = normalize_symbol(symbol)
        df = self.frames.get(sym)
        if df is None or df.empty:
            return {"symbol": sym, "n": 0, "min": None, "max": None}
        return {
            "symbol": sym,
            "n": int(len(df)),
            "min": to_iso(df["timestamp"].iloc[0]),
            "max": to_iso(df["timestamp"].iloc[-1]),
        }

    def first_at_or_after(self, symbol: str, ts) -> Optional[QuoteEvent]:
        sym = normalize_symbol(symbol)
        pair = self._streams().get(sym)
        if not pair:
            return None
        timestamps, events = pair
        idx = bisect.bisect_left(timestamps, parse_ts(ts))
        if idx >= len(events):
            return None
        return events[idx]

    def last_at_or_before(self, symbol: str, ts) -> Optional[QuoteEvent]:
        """Latest quote with timestamp <= ts (causal conversion/valuation)."""
        sym = normalize_symbol(symbol)
        pair = self._streams().get(sym)
        if not pair:
            return None
        timestamps, events = pair
        idx = bisect.bisect_right(timestamps, parse_ts(ts)) - 1
        if idx < 0:
            return None
        return events[idx]

    def iter_between(
        self, symbol: str, start, end, *, inclusive_start: bool = False
    ) -> Iterator[QuoteEvent]:
        sym = normalize_symbol(symbol)
        pair = self._streams().get(sym)
        if not pair:
            return iter(())
        timestamps, events = pair
        t0, t1 = parse_ts(start), parse_ts(end)
        left = bisect.bisect_left(timestamps, t0) if inclusive_start else bisect.bisect_right(timestamps, t0)
        right = bisect.bisect_right(timestamps, t1)
        return iter(events[left:right])

    def iter_global_between(
        self,
        start,
        end,
        *,
        inclusive_start: bool = False,
        symbols: Optional[list[str]] = None,
    ) -> Iterator[QuoteEvent]:
        """Merge quotes across symbols in globally nondecreasing timestamp order.

        Tie-break: timestamp ASC, symbol ASC, sequence ASC, then frame row index.
        A k-way heap reads the per-symbol sorted streams. It does not rebuild or
        sort a remaining-window copy.
        """
        from deborex.quote_scheduler import iter_merged

        return iter_merged(
            self,
            start,
            end,
            inclusive_start=inclusive_start,
            symbols=symbols,
        )

    def _row(self, sym: str, r) -> QuoteEvent:
        return QuoteEvent(
            timestamp=r["timestamp"],
            symbol=sym,
            bid=float(r["bid"]),
            ask=float(r["ask"]),
            source_id=str(r.get("source_id") or ""),
            sequence=None if pd.isna(r.get("sequence")) else int(r["sequence"]),
            quality_flag=str(r.get("quality_flag") or "ok"),
            dataset_version=str(r.get("dataset_version") or ""),
            dataset_hash=str(r.get("dataset_hash") or ""),
            observed=bool(r.get("observed", True)),
        )
