"""Run-scoped global quote merge.

Per-symbol frames are already sorted by (timestamp, sequence). A replay cursor
binary-searches each stream once, then advances with a heap. Later advance_to
calls continue from that cursor instead of masking and sorting the whole frame
again.

Ordering key, matching the previous materializing sort:

    (timestamp ASC, symbol ASC, sequence ASC, row index ASC)

sequence None sorts as -1. Row index preserves mergesort stability when the
other keys tie. The cursor lives on the engine, not on the shared provider.
"""
from __future__ import annotations

import bisect
import heapq
from typing import Iterator, Optional

from deborex.instruments import normalize_symbol
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.timeutil import parse_ts


def sequence_sort_key(sequence) -> int:
    if sequence is None:
        return -1
    return int(sequence)


def invalidate_quote_index(provider: QuoteProvider) -> None:
    provider._index_generation = int(getattr(provider, "_index_generation", 0)) + 1
    provider._symbol_quote_index = None


def quote_streams(provider: QuoteProvider) -> dict[str, tuple[list, list[QuoteEvent]]]:
    """Immutable (timestamps, events) per symbol. Rebuilt only after a load."""
    generation = int(getattr(provider, "_index_generation", 0))
    cached = getattr(provider, "_symbol_quote_index", None)
    if cached is not None and cached[0] == generation:
        return cached[1]
    streams: dict[str, tuple[list, list[QuoteEvent]]] = {}
    for sym, df in (provider.frames or {}).items():
        if df is None or len(df) == 0:
            continue
        events = [provider._row(sym, df.iloc[i]) for i in range(len(df))]
        streams[sym] = ([event.timestamp for event in events], events)
    provider._symbol_quote_index = (generation, streams)
    return streams


def _first_index(timestamps: list, start, *, inclusive_start: bool) -> int:
    if inclusive_start:
        return bisect.bisect_left(timestamps, start)
    return bisect.bisect_right(timestamps, start)


def iter_merged(
    provider: QuoteProvider,
    start,
    end,
    *,
    inclusive_start: bool = False,
    symbols: Optional[list[str]] = None,
    indexes: Optional[dict[str, int]] = None,
) -> Iterator[QuoteEvent]:
    """Yield quotes in the global order.

    If indexes is provided, it is the next unconsumed row per symbol and is
    updated in place. Otherwise each call seeks independently.
    """
    t0, t1 = parse_ts(start), parse_ts(end)
    streams = quote_streams(provider)
    if symbols is None:
        selected = sorted(streams)
    else:
        selected = [normalize_symbol(sym) for sym in symbols]
    if indexes is None:
        positions = {
            sym: _first_index(streams[sym][0], t0, inclusive_start=inclusive_start)
            for sym in selected
            if sym in streams
        }
    else:
        positions = indexes
    heap: list[tuple] = []
    for sym in selected:
        pair = streams.get(sym)
        if pair is None:
            continue
        timestamps, events = pair
        idx = positions.get(sym, 0)
        if idx < len(timestamps) and timestamps[idx] <= t1:
            event = events[idx]
            heapq.heappush(heap, (event.timestamp, event.symbol, sequence_sort_key(event.sequence), idx, sym))
    while heap:
        _ts, _sym, _seq, idx, sym = heapq.heappop(heap)
        timestamps, events = streams[sym]
        yield events[idx]
        nxt = idx + 1
        positions[sym] = nxt
        if nxt < len(timestamps) and timestamps[nxt] <= t1:
            event = events[nxt]
            heapq.heappush(
                heap,
                (event.timestamp, event.symbol, sequence_sort_key(event.sequence), nxt, sym),
            )


class GlobalQuoteCursor:
    """Per-replay cursor. Not stored on QuoteProvider."""

    def __init__(self, provider: QuoteProvider):
        self.provider = provider
        self.generation = int(getattr(provider, "_index_generation", 0))
        self.indexes: dict[str, int] = {}
        self.resume_start = None

    def _reset_if_reloaded(self) -> None:
        generation = int(getattr(self.provider, "_index_generation", 0))
        if generation != self.generation:
            self.generation = generation
            self.indexes = {}
            self.resume_start = None

    def iter_between(self, start, end, *, inclusive_start: bool = False) -> Iterator[QuoteEvent]:
        self._reset_if_reloaded()
        t0 = parse_ts(start)
        resume = (not inclusive_start) and self.resume_start is not None and t0 == self.resume_start
        if not resume:
            streams = quote_streams(self.provider)
            t0 = parse_ts(start)
            self.indexes = {
                sym: _first_index(timestamps, t0, inclusive_start=inclusive_start)
                for sym, (timestamps, _events) in streams.items()
            }
        yield from iter_merged(
            self.provider,
            start,
            end,
            inclusive_start=inclusive_start,
            indexes=self.indexes,
        )
        self.resume_start = parse_ts(end)
