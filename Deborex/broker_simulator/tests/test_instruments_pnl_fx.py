"""Instrument parse + quote→USD PnL conversion regressions."""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from deborex.engine import BrokerEngine
from deborex.instruments import get_instrument, normalize_symbol
from deborex.marketdata import MarketDataService
from deborex.profile import default_icmarkets_demo_profile
from deborex.schemas import Side


def test_usdmxn_not_corrupted_by_x_strip():
    assert normalize_symbol("USDMXN=X") == "USDMXN"
    spec = get_instrument("USDMXN=X")
    assert spec.base == "USD"
    assert spec.quote == "MXN"
    assert spec.known is True


def test_usdxxx_pnl_divides_by_exit(tmp_path: Path):
    # Minimal empty market — USD base path uses pair exit, no USDXXX lookup needed
    cache = tmp_path / "mt5" / "utc_v2"
    (cache / "USDMXNX").mkdir(parents=True)
    # empty frame ok; engine only needs MarketDataService constructed
    mds = MarketDataService(cache_root=tmp_path / "mt5")
    eng = BrokerEngine(profile=default_icmarkets_demo_profile(), market=mds)
    # buy 0.25 lot USDMXN: entry 18.08 → exit 18.036 → ~ -61 USD
    gross = eng._gross_pnl("USDMXN", Side.BUY, 0.25, 18.08, 18.036)
    expected_quote = (18.036 - 18.08) * 100_000 * 0.25
    expected_usd = expected_quote / 18.036
    assert abs(gross - expected_usd) < 1e-6
    assert abs(gross) < 100  # must not leave raw MXN (~-1100)


def test_cross_pnl_uses_usd_quote_mid(tmp_path: Path):
    root = tmp_path / "mt5" / "utc_v2"
    for sym, px in (("NOKSEKX", 1.05), ("USDSEKX", 10.5)):
        d = root / sym
        d.mkdir(parents=True)
        ts = pd.Timestamp("2026-10-07", tz="UTC")
        pd.DataFrame(
            {
                "timestamp": [ts],
                "open": [px],
                "high": [px],
                "low": [px],
                "close": [px],
                "volume": [0],
            }
        ).to_parquet(d / "1m.parquet")
    mds = MarketDataService(cache_root=tmp_path / "mt5")
    mds.discover()
    eng = BrokerEngine(profile=default_icmarkets_demo_profile(), market=mds)
    # sell 1.0 lot NOKSEK: entry 1.05 exit 1.06 → loss 0.01 * 100k = -1000 SEK / 10.5 ≈ -95.24 USD
    when = pd.Timestamp("2026-10-07", tz="UTC")
    gross = eng._gross_pnl("NOKSEK", Side.SELL, 1.0, 1.05, 1.06, when=when)
    assert abs(gross - (-1000.0 / 10.5)) < 1e-6
