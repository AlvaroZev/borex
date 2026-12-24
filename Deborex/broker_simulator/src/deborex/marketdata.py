"""Market Data Service — load/normalize H1/M1, never fabricate bars."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from deborex.instruments import normalize_symbol
from deborex.timeutil import parse_ts


@dataclass
class BarStore:
    """In-memory OHLCV for one symbol/interval."""

    symbol: str
    interval: str
    price_basis: str  # bid | ask | mid | unknown
    source_path: str
    content_hash: str
    frame: pd.DataFrame  # columns: timestamp, open, high, low, close [,volume]

    def bars_between(self, start, end) -> pd.DataFrame:
        t0, t1 = parse_ts(start), parse_ts(end)
        ts = self.frame["timestamp"]
        return self.frame[(ts >= t0) & (ts <= t1)].copy()

    def coverage(self) -> dict[str, Any]:
        if self.frame.empty:
            return {"n": 0, "min": None, "max": None}
        return {
            "n": int(len(self.frame)),
            "min": str(self.frame["timestamp"].iloc[0]),
            "max": str(self.frame["timestamp"].iloc[-1]),
        }


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_frame(df: pd.DataFrame) -> pd.DataFrame:
    cols = {c.lower(): c for c in df.columns}
    rename = {}
    for need in ("timestamp", "time", "datetime", "date"):
        if need in cols:
            rename[cols[need]] = "timestamp"
            break
    for ohlc in ("open", "high", "low", "close"):
        if ohlc in cols:
            rename[cols[ohlc]] = ohlc
    out = df.rename(columns=rename).copy()
    if "timestamp" not in out.columns:
        raise ValueError(f"No timestamp column in {list(df.columns)}")
    out["timestamp"] = out["timestamp"].map(parse_ts)
    for c in ("open", "high", "low", "close"):
        if c not in out.columns:
            raise ValueError(f"Missing {c}")
        out[c] = out[c].astype(float)
    out = out.sort_values("timestamp").drop_duplicates("timestamp", keep="last")
    return out.reset_index(drop=True)


def load_parquet_bars(
    path: Path,
    symbol: str,
    interval: str,
    price_basis: str = "unknown",
) -> BarStore:
    df = _normalize_frame(pd.read_parquet(path))
    return BarStore(
        symbol=normalize_symbol(symbol),
        interval=interval,
        price_basis=price_basis,
        source_path=str(path),
        content_hash=_hash_file(path),
        frame=df,
    )


@dataclass
class MarketDataService:
    """Loads Borex utc_v2 MT5 parquet caches (offline files only)."""

    cache_root: Path
    price_basis: str = "unknown"  # utc_v2 basis not explicitly labeled → unknown
    stores: dict[tuple[str, str], BarStore] = field(default_factory=dict)
    inventory: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        self.cache_root = Path(self.cache_root)

    def discover(self) -> list[dict[str, Any]]:
        rows = []
        # Prefer utc_v2 layout: cache_root/utc_v2/{SYM}/{interval}.parquet
        v2 = self.cache_root / "utc_v2"
        roots = [v2] if v2.is_dir() else [self.cache_root]
        for root in roots:
            for sym_dir in sorted(p for p in root.iterdir() if p.is_dir()):
                for interval in ("1m", "1h"):
                    f = sym_dir / f"{interval}.parquet"
                    if not f.is_file():
                        continue
                    try:
                        store = load_parquet_bars(
                            f, sym_dir.name, interval, price_basis=self.price_basis
                        )
                    except Exception as e:
                        rows.append(
                            {
                                "symbol": sym_dir.name,
                                "interval": interval,
                                "path": str(f),
                                "error": str(e),
                            }
                        )
                        continue
                    key = (store.symbol, interval)
                    self.stores[key] = store
                    cov = store.coverage()
                    rows.append(
                        {
                            "symbol": store.symbol,
                            "interval": interval,
                            "path": str(f),
                            "hash": store.content_hash,
                            "price_basis": store.price_basis,
                            **cov,
                        }
                    )
        self.inventory = rows
        return rows

    def get(self, symbol: str, interval: str) -> Optional[BarStore]:
        return self.stores.get((normalize_symbol(symbol), interval))

    def require(self, symbol: str, interval: str) -> BarStore:
        s = self.get(symbol, interval)
        if s is None:
            raise KeyError(f"No {interval} bars for {symbol}")
        return s

    def write_inventory(self, path: Path) -> None:
        path.write_text(json.dumps(self.inventory, indent=2), encoding="utf-8")
