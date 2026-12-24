"""Scheduler order parity against the previous materialize-and-sort algorithm."""
from __future__ import annotations

import pandas as pd

from deborex.portfolio_fixture import build_tier
from deborex.quote_scheduler import GlobalQuoteCursor
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.timeutil import parse_ts


def _reference_iter(provider: QuoteProvider, start, end, *, inclusive_start: bool = False):
    """Previous QuoteProvider.iter_global_between body, kept only as an oracle."""
    t0, t1 = parse_ts(start), parse_ts(end)
    rows = []
    for sym in sorted(provider.frames):
        df = provider.frames.get(sym)
        if df is None or df.empty:
            continue
        if inclusive_start:
            mask = (df["timestamp"] >= t0) & (df["timestamp"] <= t1)
        else:
            mask = (df["timestamp"] > t0) & (df["timestamp"] <= t1)
        for _, record in df.loc[mask].iterrows():
            rows.append(provider._row(sym, record))
    rows.sort(key=lambda q: (q.timestamp, q.symbol, -1 if q.sequence is None else int(q.sequence)))
    return rows


def _identity(quotes):
    return [(q.timestamp, q.symbol, q.sequence, q.bid, q.ask) for q in quotes]


def test_merged_order_matches_materializing_reference_on_each_tier():
    for tier in ("small", "medium", "large"):
        built = build_tier(tier)
        provider = QuoteProvider()
        provider.load_events(built["quotes"], mark_synthetic=True)
        start = "1970-01-01T00:00:00Z"
        end = pd.Timestamp(built["quotes"][-1].timestamp) + pd.Timedelta(seconds=1)
        assert _identity(provider.iter_global_between(start, end)) == _identity(
            _reference_iter(provider, start, end)
        )
        midpoint = built["quotes"][len(built["quotes"]) // 2].timestamp
        assert _identity(provider.iter_global_between(start, midpoint)) == _identity(
            _reference_iter(provider, start, midpoint)
        )


def test_run_cursor_matches_stateless_windows_and_does_not_reuse_another_cursor():
    built = build_tier("small")
    provider = QuoteProvider()
    provider.load_events(built["quotes"], mark_synthetic=True)
    times = sorted({q.timestamp for q in built["quotes"]})
    bounds = [times[0], times[len(times) // 3], times[(2 * len(times)) // 3], times[-1]]
    cursor = GlobalQuoteCursor(provider)
    other = GlobalQuoteCursor(provider)
    merged = []
    previous = parse_ts("1970-01-01T00:00:00Z")
    for bound in bounds:
        merged.extend(cursor.iter_between(previous, bound, inclusive_start=False))
        previous = bound
    direct = list(provider.iter_global_between("1970-01-01T00:00:00Z", bounds[-1], inclusive_start=False))
    assert _identity(merged) == _identity(direct)
    # A second cursor has not consumed the provider and can still read the full span.
    fresh = list(other.iter_between("1970-01-01T00:00:00Z", bounds[-1], inclusive_start=False))
    assert _identity(fresh) == _identity(direct)


def test_none_sequence_and_same_timestamp_ties_match_reference():
    provider = QuoteProvider()
    provider.load_events(
        [
            QuoteEvent(pd.Timestamp("2026-11-03T00:00:00Z"), "GBPUSD", 1.2, 1.2002, "s", sequence=None, observed=False),
            QuoteEvent(pd.Timestamp("2026-11-03T00:00:00Z"), "EURUSD", 1.1, 1.1002, "s", sequence=2, observed=False),
            QuoteEvent(pd.Timestamp("2026-11-03T00:00:00Z"), "EURUSD", 1.1, 1.1003, "s", sequence=1, observed=False),
            QuoteEvent(pd.Timestamp("2026-11-03T00:00:01Z"), "EURUSD", 1.2, 1.2002, "s", sequence=1, observed=False),
        ],
        mark_synthetic=True,
    )
    end = "2026-11-03T00:00:02Z"
    assert _identity(provider.iter_global_between("1970-01-01T00:00:00Z", end)) == _identity(
        _reference_iter(provider, "1970-01-01T00:00:00Z", end)
    )
