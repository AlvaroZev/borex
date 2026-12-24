#!/usr/bin/env python3
"""Extend utc_v2 M1/H1 caches through Oct 2026 for Deborex fidelity.

Uses existing MT5 copy_rates path (Mirror preferred). No orders.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "borex_live"))

from dotenv import load_dotenv

load_dotenv(ROOT.parent / "borex_live" / ".env")

from borex.viewerMT5.mt5_feed import _cache_path, fetch_mt5_candles  # noqa: E402
from scripts.extend_mt5_historical_coverage import (  # noqa: E402
    connect_mirror_readonly,
    snapshot_cache,
)


def universe() -> list[str]:
    idx = ROOT / "data/runs/mt5_1m_n1_oos_jun2026/index.json"
    if idx.is_file():
        d = json.loads(idx.read_text(encoding="utf-8"))
        syms = sorted((d.get("spread_pips_by_symbol") or {}).keys())
        if len(syms) >= 50:
            return syms
    # fallback: utc_v2 dirs
    v2 = ROOT / "data/cache/mt5/utc_v2"
    out = []
    for p in sorted(v2.iterdir()):
        if p.is_dir() and (p / "1m.parquet").is_file():
            name = p.name
            if not name.endswith("=X") and len(name) == 7 and name.endswith("X"):
                name = name[:-1] + "=X"
            elif not name.endswith("=X") and len(name) == 6:
                name = name + "=X"
            out.append(name)
    return out


def main() -> int:
    symbols = universe()
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    end = datetime.now(timezone.utc) + timedelta(hours=1)
    print(f"symbols={len(symbols)} window=[{start}, {end})", flush=True)

    before = {
        "1m": snapshot_cache(symbols, "1m"),
        "1h": snapshot_cache(symbols, "1h"),
    }
    client, meta = connect_mirror_readonly()
    print(
        f"Connected login={meta['login']} server={meta['server']} "
        f"(copy_rates only, no orders)",
        flush=True,
    )
    log = []
    try:
        for interval in ("1m", "1h"):
            t0 = time.time()
            ok = fail = 0
            for i, sym in enumerate(symbols, 1):
                try:
                    bars = fetch_mt5_candles(
                        sym,
                        interval,
                        start,
                        end,
                        client=client,
                        use_cache=False,
                        write_cache=True,
                    )
                    ok += 1
                    path = _cache_path(sym, interval)
                    print(
                        f"  [{interval}] {i}/{len(symbols)} {sym} bars={len(bars)} "
                        f"cache={path.name}",
                        flush=True,
                    )
                    log.append(
                        {
                            "symbol": sym,
                            "interval": interval,
                            "n": len(bars),
                            "ok": True,
                            "path": str(path),
                        }
                    )
                except Exception as e:
                    fail += 1
                    print(f"  [{interval}] FAIL {sym}: {e}", flush=True)
                    log.append(
                        {
                            "symbol": sym,
                            "interval": interval,
                            "ok": False,
                            "error": str(e),
                        }
                    )
            print(
                f"=== {interval} done ok={ok} fail={fail} elapsed={time.time()-t0:.1f}s ===",
                flush=True,
            )
    finally:
        client._connected = False
        client._mt5 = None
        print("Disconnected.", flush=True)

    after = {
        "1m": snapshot_cache(symbols, "1m"),
        "1h": snapshot_cache(symbols, "1h"),
    }
    # summarize coverage past Oct5
    summary = {"connection": meta, "start": str(start), "end": str(end), "log": log}
    for iv in ("1m", "1h"):
        ends = []
        n_oct5 = 0
        for sym, snap in after[iv].items():
            if not snap.get("exists"):
                continue
            ends.append(snap.get("end"))
            if (snap.get("end") or "") >= "2026-10-05":
                n_oct5 += 1
        summary[iv] = {
            "n_files": sum(1 for s in after[iv].values() if s.get("exists")),
            "n_covering_oct5": n_oct5,
            "max_end": max((e for e in ends if e), default=None),
            "min_end": min((e for e in ends if e), default=None),
            "before_sample_EURUSD": before[iv].get("EURUSD=X") or before[iv].get("EURUSDX"),
            "after_sample_EURUSD": after[iv].get("EURUSD=X") or after[iv].get("EURUSDX"),
        }

    out = (
        ROOT
        / "Deborex/broker_simulator/data/inventory"
        / f"MT5_EXTEND_OCT2026_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("1m", "1h", "connection")}, indent=2), flush=True)
    print(f"OUT={out}", flush=True)
    return 0 if summary["1m"]["n_covering_oct5"] >= 50 else 2


if __name__ == "__main__":
    raise SystemExit(main())
