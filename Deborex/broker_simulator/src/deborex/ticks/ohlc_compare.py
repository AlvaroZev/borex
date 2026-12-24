"""Cross-validate tick-derived OHLC against cached M1 bars (price-basis audit)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Optional

import pandas as pd

from deborex.instruments import normalize_symbol
from deborex.timeutil import parse_ts


@dataclass
class PriceBasisAudit:
    symbol: str
    n_m1_bars: int
    n_intervals_with_bid_ohlc: int
    n_intervals_with_ask_ohlc: int
    n_exact_bid_match: int
    n_near_bid_match: int
    n_exact_ask_match: int
    n_near_ask_match: int
    n_exact_mid_match: int
    n_near_mid_match: int
    n_mismatch: int
    n_insufficient_tick_coverage: int
    conclusion: str
    unresolved_cases: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _floor_minute(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    else:
        t = t.tz_convert("UTC")
    return t.floor("min")


def tick_derived_m1_ohlc(
    quotes: list[dict],
    *,
    side: str,
) -> pd.DataFrame:
    """
    Build M1 OHLC from quote events for bid or ask.
    Only uses rows with a non-null price on that side.
    Deterministic: groups by UTC minute floor of timestamp.
    """
    rows = []
    for q in quotes:
        px = q.get(side)
        if px is None:
            continue
        try:
            px = float(px)
        except (TypeError, ValueError):
            continue
        if px <= 0:
            continue
        ts = parse_ts(q["timestamp_utc"] if "timestamp_utc" in q else q.get("time") or q.get("time_msc"))
        rows.append({"minute": _floor_minute(ts), "px": px})
    if not rows:
        return pd.DataFrame(columns=["open", "high", "low", "close"])
    df = pd.DataFrame(rows)
    g = df.groupby("minute")["px"]
    out = pd.DataFrame(
        {
            "open": g.first(),
            "high": g.max(),
            "low": g.min(),
            "close": g.last(),
        }
    )
    return out.sort_index()


def compare_ticks_to_m1(
    quotes: list[dict],
    m1_bars: pd.DataFrame,
    *,
    symbol: str,
    near_tol: float = 1e-8,
) -> PriceBasisAudit:
    """
    Compare tick-derived bid/ask/mid OHLC to cached M1 bars.
    Does not claim price basis from P&L; only from OHLC field agreement.
    """
    sym = normalize_symbol(symbol)
    bars = m1_bars.copy()
    if "timestamp" in bars.columns:
        bars["minute"] = bars["timestamp"].map(_floor_minute)
        bars = bars.set_index("minute")
    elif not isinstance(bars.index, pd.DatetimeIndex):
        raise ValueError("m1_bars need timestamp column or DatetimeIndex")

    bid_ohlc = tick_derived_m1_ohlc(quotes, side="bid")
    ask_ohlc = tick_derived_m1_ohlc(quotes, side="ask")

    exact_bid = near_bid = exact_ask = near_ask = exact_mid = near_mid = mismatch = insuff = 0
    unresolved: list[dict] = []

    def _ohlc_eq(a: pd.Series, b: pd.Series, tol: float) -> bool:
        for k in ("open", "high", "low", "close"):
            if abs(float(a[k]) - float(b[k])) > tol:
                return False
        return True

    for minute, bar in bars.iterrows():
        has_bid = minute in bid_ohlc.index
        has_ask = minute in ask_ohlc.index
        if not has_bid and not has_ask:
            insuff += 1
            unresolved.append({"minute": str(minute), "reason": "no_tick_coverage"})
            continue
        # only evaluate sides that have evidence
        matched_any = False
        if has_bid and _ohlc_eq(bid_ohlc.loc[minute], bar, 0.0):
            exact_bid += 1
            matched_any = True
        elif has_bid and _ohlc_eq(bid_ohlc.loc[minute], bar, near_tol):
            near_bid += 1
            matched_any = True
        if has_ask and _ohlc_eq(ask_ohlc.loc[minute], bar, 0.0):
            exact_ask += 1
            matched_any = True
        elif has_ask and _ohlc_eq(ask_ohlc.loc[minute], bar, near_tol):
            near_ask += 1
            matched_any = True
        if has_bid and has_ask:
            mid = (bid_ohlc.loc[minute] + ask_ohlc.loc[minute]) / 2.0
            if _ohlc_eq(mid, bar, 0.0):
                exact_mid += 1
                matched_any = True
            elif _ohlc_eq(mid, bar, near_tol):
                near_mid += 1
                matched_any = True
        if not matched_any:
            mismatch += 1
            unresolved.append(
                {
                    "minute": str(minute),
                    "reason": "ohlc_mismatch",
                    "bar": {k: float(bar[k]) for k in ("open", "high", "low", "close") if k in bar},
                }
            )

    # Conclusion: do not overstate
    conclusion = "AMBIGUOUS"
    notes = [
        "Price basis classified only from OHLC field agreement, not from P&L.",
        "Sparse ticks may lack a full snapshot every event; sides evaluated independently.",
    ]
    total_eval = exact_bid + near_bid + exact_ask + near_ask + exact_mid + near_mid + mismatch
    if total_eval == 0:
        conclusion = "INSUFFICIENT_TICK_COVERAGE"
    else:
        bid_score = exact_bid + near_bid
        ask_score = exact_ask + near_ask
        mid_score = exact_mid + near_mid
        # Require strong dominance and low mismatch to claim
        best = max(bid_score, ask_score, mid_score)
        if mismatch > 0.2 * max(total_eval, 1):
            conclusion = "AMBIGUOUS_HIGH_MISMATCH"
        elif best == 0:
            conclusion = "AMBIGUOUS"
        elif bid_score == best and bid_score > ask_score and bid_score > mid_score and exact_bid >= near_bid:
            conclusion = "CONSISTENT_WITH_BID"
        elif ask_score == best and ask_score > bid_score and ask_score > mid_score and exact_ask >= near_ask:
            conclusion = "CONSISTENT_WITH_ASK"
        elif mid_score == best and mid_score > bid_score and mid_score > ask_score:
            conclusion = "CONSISTENT_WITH_MIDPOINT"
        else:
            conclusion = "AMBIGUOUS"
            notes.append("No unique dominant price-basis match under exact/near OHLC criteria.")

    return PriceBasisAudit(
        symbol=sym,
        n_m1_bars=len(bars),
        n_intervals_with_bid_ohlc=len(bid_ohlc),
        n_intervals_with_ask_ohlc=len(ask_ohlc),
        n_exact_bid_match=exact_bid,
        n_near_bid_match=near_bid,
        n_exact_ask_match=exact_ask,
        n_near_ask_match=near_ask,
        n_exact_mid_match=exact_mid,
        n_near_mid_match=near_mid,
        n_mismatch=mismatch,
        n_insufficient_tick_coverage=insuff,
        conclusion=conclusion,
        unresolved_cases=unresolved[:200],
        notes=notes,
    )
