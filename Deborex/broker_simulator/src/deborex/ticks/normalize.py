"""Normalize raw MT5-style ticks into quote events without inventing observations."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional

import pandas as pd

from deborex.instruments import normalize_symbol
from deborex.timeutil import parse_ts, to_iso


# MetaTrader tick flags (common bits)
FLAG_BID = 2
FLAG_ASK = 4
FLAG_LAST = 8
FLAG_VOLUME = 16
FLAG_BUY = 32
FLAG_SELL = 64


@dataclass
class NormalizedQuote:
    timestamp_utc: str
    symbol: str
    bid: Optional[float]
    ask: Optional[float]
    source_id: str
    sequence: int
    quality_flag: str  # ok | crossed | incomplete | reconstructed_ok | reconstructed_crossed
    observed_snapshot: bool
    reconstructed: bool
    raw_bid: Optional[float]
    raw_ask: Optional[float]
    flags: int
    time_msc: Optional[int]
    dataset_version: str = ""
    dataset_hash: str = ""

    def to_quote_provider_row(self) -> Optional[dict[str, Any]]:
        """Only complete bid+ask rows are loadable into QuoteProvider for QUOTE_REPLAY."""
        if self.bid is None or self.ask is None:
            return None
        if self.quality_flag in ("incomplete",):
            return None
        return {
            "timestamp_utc": self.timestamp_utc,
            "symbol": self.symbol,
            "bid": self.bid,
            "ask": self.ask,
            "source_id": self.source_id,
            "sequence": self.sequence,
            "quality_flag": "crossed" if "crossed" in self.quality_flag else "ok",
            "dataset_version": self.dataset_version,
            "dataset_hash": self.dataset_hash,
        }


def _pos_price(x) -> Optional[float]:
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    return v


def normalize_raw_ticks(
    rows: list[dict[str, Any]],
    *,
    symbol: str,
    source_id: str,
    allow_stateful_reconstruction: bool = True,
    dataset_version: str = "",
    dataset_hash: str = "",
) -> list[NormalizedQuote]:
    """Convert raw tick dicts into normalized quotes.

    Rules:
    - Preserve raw bid/ask fields.
    - A complete observed snapshot requires both bid>0 and ask>0 on the same record
      (or flags indicating both sides present with valid prices).
    - If only one side updates and reconstruction is enabled, carry forward the last
      known opposite side and mark `reconstructed=True`.
    - Never invent an initial bid/ask; until both sides have been seen, incomplete.
    - Crossed bid>ask → quality crossed*.
    """
    sym = normalize_symbol(symbol)
    out: list[NormalizedQuote] = []
    last_bid: Optional[float] = None
    last_ask: Optional[float] = None
    seq = 0
    for r in rows:
        seq += 1
        flags = int(r.get("flags") or r.get("Flags") or 0)
        raw_bid = _pos_price(r.get("bid", r.get("Bid")))
        raw_ask = _pos_price(r.get("ask", r.get("Ask")))
        # timestamp preference: time_msc → time
        if r.get("time_msc") not in (None, ""):
            t = pd.Timestamp(int(r["time_msc"]), unit="ms", tz="UTC")
            time_msc = int(r["time_msc"])
        elif r.get("time") not in (None, ""):
            # MT5 often returns seconds epoch
            tv = r["time"]
            if isinstance(tv, (int, float)) or str(tv).isdigit():
                t = pd.Timestamp(int(tv), unit="s", tz="UTC")
            else:
                t = parse_ts(tv)
            time_msc = int(t.timestamp() * 1000)
        else:
            continue

        bid_upd = raw_bid is not None and (flags == 0 or (flags & FLAG_BID) or raw_bid)
        ask_upd = raw_ask is not None and (flags == 0 or (flags & FLAG_ASK) or raw_ask)
        # If flags absent (0) but both prices present → treat as full snapshot
        both_present = raw_bid is not None and raw_ask is not None

        observed_snapshot = both_present
        reconstructed = False
        bid = raw_bid
        ask = raw_ask

        if both_present:
            last_bid, last_ask = raw_bid, raw_ask
        elif allow_stateful_reconstruction:
            if raw_bid is not None and last_ask is not None:
                bid = raw_bid
                ask = last_ask
                last_bid = raw_bid
                reconstructed = True
            elif raw_ask is not None and last_bid is not None:
                ask = raw_ask
                bid = last_bid
                last_ask = raw_ask
                reconstructed = True
            else:
                # cannot form a complete quote yet
                if raw_bid is not None:
                    last_bid = raw_bid
                if raw_ask is not None:
                    last_ask = raw_ask
                out.append(
                    NormalizedQuote(
                        timestamp_utc=to_iso(t),
                        symbol=sym,
                        bid=None,
                        ask=None,
                        source_id=source_id,
                        sequence=seq,
                        quality_flag="incomplete",
                        observed_snapshot=False,
                        reconstructed=False,
                        raw_bid=raw_bid,
                        raw_ask=raw_ask,
                        flags=flags,
                        time_msc=time_msc,
                        dataset_version=dataset_version,
                        dataset_hash=dataset_hash,
                    )
                )
                continue
        else:
            if raw_bid is not None:
                last_bid = raw_bid
            if raw_ask is not None:
                last_ask = raw_ask
            out.append(
                NormalizedQuote(
                    timestamp_utc=to_iso(t),
                    symbol=sym,
                    bid=None,
                    ask=None,
                    source_id=source_id,
                    sequence=seq,
                    quality_flag="incomplete",
                    observed_snapshot=False,
                    reconstructed=False,
                    raw_bid=raw_bid,
                    raw_ask=raw_ask,
                    flags=flags,
                    time_msc=time_msc,
                    dataset_version=dataset_version,
                    dataset_hash=dataset_hash,
                )
            )
            continue

        assert bid is not None and ask is not None
        if bid > ask:
            qf = "reconstructed_crossed" if reconstructed else "crossed"
        else:
            qf = "reconstructed_ok" if reconstructed else "ok"
        out.append(
            NormalizedQuote(
                timestamp_utc=to_iso(t),
                symbol=sym,
                bid=bid,
                ask=ask,
                source_id=source_id,
                sequence=seq,
                quality_flag=qf,
                observed_snapshot=observed_snapshot and not reconstructed,
                reconstructed=reconstructed,
                raw_bid=raw_bid,
                raw_ask=raw_ask,
                flags=flags,
                time_msc=time_msc,
                dataset_version=dataset_version,
                dataset_hash=dataset_hash,
            )
        )
    return out


def normalized_to_dicts(rows: list[NormalizedQuote]) -> list[dict]:
    return [asdict(r) for r in rows]
