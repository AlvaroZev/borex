"""Derive per-symbol UTC export intervals from frozen cohort CSVs (offline)."""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from deborex.instruments import normalize_symbol
from deborex.timeutil import parse_ts, to_iso


@dataclass
class SymbolInterval:
    symbol: str
    start_utc: str
    end_utc: str
    n_closed_positions: int = 0
    n_open_boundary: int = 0
    position_ids: list[str] = field(default_factory=list)
    censored_open_at_boundary: bool = False
    source: str = "positions_from_cutoff"


@dataclass
class IntervalPlan:
    cohort_root: str
    default_pad_seconds: int
    symbols: list[SymbolInterval]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "cohort_root": self.cohort_root,
            "default_pad_seconds": self.default_pad_seconds,
            "n_symbols": len(self.symbols),
            "symbols": [asdict(s) for s in self.symbols],
            "notes": self.notes,
        }


def _f_time(s: str):
    return parse_ts(s)


def build_interval_plan(
    positions_csv: Path,
    *,
    open_boundary_csv: Optional[Path] = None,
    pad_seconds: int = 60,
    floor_start_utc: Optional[str] = "2026-10-05T00:00:00Z",
    ceil_end_utc: Optional[str] = "2026-10-10T00:00:00Z",
) -> IntervalPlan:
    """Union open→close intervals per symbol from closed positions (+ open boundary entries).

    Pads each side by `pad_seconds` so entry/exit/SL path context is retained.
    Does not invent closes for open-at-boundary positions.
    """
    with Path(positions_csv).open(encoding="utf-8", newline="") as f:
        positions = list(csv.DictReader(f))

    by_sym: dict[str, dict] = {}
    for p in positions:
        sym = normalize_symbol(p.get("symbol") or "")
        if not sym:
            continue
        o = _f_time(p["open_time"])
        c = _f_time(p["close_time"])
        rec = by_sym.setdefault(
            sym,
            {
                "start": o,
                "end": c,
                "n_closed": 0,
                "n_open": 0,
                "ids": [],
                "censored": False,
            },
        )
        rec["start"] = min(rec["start"], o)
        rec["end"] = max(rec["end"], c)
        rec["n_closed"] += 1
        rec["ids"].append(str(p["position_id"]))

    if open_boundary_csv and Path(open_boundary_csv).is_file():
        with Path(open_boundary_csv).open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                sym = normalize_symbol(r.get("symbol") or "")
                if not sym:
                    continue
                t = _f_time(r.get("time") or r.get("open_time") or "")
                # open through report boundary ceiling
                end = _f_time(ceil_end_utc) if ceil_end_utc else t
                rec = by_sym.setdefault(
                    sym,
                    {
                        "start": t,
                        "end": end,
                        "n_closed": 0,
                        "n_open": 0,
                        "ids": [],
                        "censored": True,
                    },
                )
                rec["start"] = min(rec["start"], t)
                rec["end"] = max(rec["end"], end)
                rec["n_open"] += 1
                rec["censored"] = True
                if r.get("order_id"):
                    rec["ids"].append(str(r["order_id"]))

    floor = _f_time(floor_start_utc) if floor_start_utc else None
    ceil = _f_time(ceil_end_utc) if ceil_end_utc else None
    pad = pd_timedelta_seconds(pad_seconds)

    symbols: list[SymbolInterval] = []
    for sym in sorted(by_sym):
        rec = by_sym[sym]
        start = rec["start"] - pad
        end = rec["end"] + pad
        if floor is not None and start < floor:
            start = floor
        if ceil is not None and end > ceil:
            end = ceil
        symbols.append(
            SymbolInterval(
                symbol=sym,
                start_utc=to_iso(start),
                end_utc=to_iso(end),
                n_closed_positions=rec["n_closed"],
                n_open_boundary=rec["n_open"],
                position_ids=rec["ids"],
                censored_open_at_boundary=bool(rec["censored"]),
            )
        )

    return IntervalPlan(
        cohort_root=str(Path(positions_csv).resolve().parent),
        default_pad_seconds=pad_seconds,
        symbols=symbols,
        notes=[
            "Intervals derived from frozen local CSVs only.",
            "Open-boundary positions are censored; export ends at ceil_end_utc.",
            "Account identifiers are not embedded; operator supplies expected login at export time.",
        ],
    )


def pd_timedelta_seconds(n: int):
    import pandas as pd

    return pd.Timedelta(seconds=int(n))


def day_chunks(start_utc: str, end_utc: str) -> list[tuple[str, str]]:
    """Split [start, end) into UTC calendar-day chunks (DST-safe via aware UTC)."""
    import pandas as pd

    t0 = parse_ts(start_utc)
    t1 = parse_ts(end_utc)
    if t1 <= t0:
        return []
    chunks: list[tuple[str, str]] = []
    cur = t0
    while cur < t1:
        # Next UTC midnight after cur (or t1)
        day_end = min(cur.normalize() + pd.Timedelta(days=1), t1)
        if day_end <= cur:
            # cur already on a midnight boundary equal to normalize(); advance one day
            day_end = min(cur + pd.Timedelta(days=1), t1)
        chunks.append((to_iso(cur), to_iso(day_end)))
        cur = day_end
    return chunks
