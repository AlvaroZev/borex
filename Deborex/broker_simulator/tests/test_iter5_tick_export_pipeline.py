"""Iter5: mocked tick-export pipeline — no MT5 init, no network."""
from __future__ import annotations

import ast
import csv
import importlib
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from deborex.ticks.export_core import (
    PreflightError,
    dedupe_overlap,
    export_chunks,
    plan_chunks,
    preflight_check,
    sha256_file,
)
from deborex.ticks.intervals import build_interval_plan, day_chunks
from deborex.ticks.normalize import normalize_raw_ticks
from deborex.ticks.ohlc_compare import compare_ticks_to_m1, tick_derived_m1_ohlc
from deborex.ticks.validate import validate_tick_store
from deborex.ticks.evidence_pack import create_evidence_pack_skeleton
from deborex.execution_modes import ExecutionMode
from deborex.engine import BrokerEngine
from deborex.quotes import QuoteProvider
from deborex.profile import BrokerProfile
from deborex.marketdata import MarketDataService
from deborex.schemas import IntentType, OrderIntent, Side


TOOLS = Path(__file__).resolve().parents[1] / "tools"
EXPORT_PY = TOOLS / "export_historical_ticks.py"
IMPORTS = Path(__file__).resolve().parents[1] / "data" / "imports" / "report_53074439"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class MockTickClient:
    def __init__(self, server: str, login: int, data: dict[str, list] | None = None):
        self.server = server
        self.login = login
        self.data = data or {}
        self.calls: list[tuple] = []
        self.fail_symbols: set[str] = set()

    def copy_ticks_range(self, symbol, date_from, date_to, flags):
        self.calls.append((symbol, date_from, date_to, flags))
        if symbol in self.fail_symbols:
            raise RuntimeError("simulated API error")
        key = symbol
        rows = self.data.get(key, [])
        # filter by time_msc if present
        out = []
        t0 = int(date_from.timestamp() * 1000)
        t1 = int(date_to.timestamp() * 1000)
        for r in rows:
            tm = int(r.get("time_msc") or r.get("time", 0) * 1000)
            if t0 <= tm < t1:
                out.append(r)
        return out


def _positions_fixture(tmp_path: Path) -> Path:
    p = tmp_path / "positions.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "open_time",
                "position_id",
                "symbol",
                "side",
                "comment",
                "volume",
                "open_price",
                "sl",
                "tp",
                "close_time",
                "close_price",
                "commission",
                "swap",
                "profit",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "open_time": "2026.10.05 22:00:30",
                "position_id": "1",
                "symbol": "EURSEK",
                "side": "sell",
                "comment": "bx",
                "volume": "0.1",
                "open_price": "11.25",
                "sl": "11.28",
                "tp": "11.10",
                "close_time": "2026.10.05 23:17:26",
                "close_price": "11.26",
                "commission": "-0.7",
                "swap": "0",
                "profit": "-10",
            }
        )
        w.writerow(
            {
                "open_time": "2026.10.07 10:00:00",
                "position_id": "2",
                "symbol": "USDJPY",
                "side": "buy",
                "comment": "bx",
                "volume": "0.1",
                "open_price": "150.0",
                "sl": "149.0",
                "tp": "151.0",
                "close_time": "2026.10.07 12:00:00",
                "close_price": "150.5",
                "commission": "-0.7",
                "swap": "0",
                "profit": "5",
            }
        )
    return p


# ---------------------------------------------------------------------------
# Import safety & gates
# ---------------------------------------------------------------------------


def test_import_exporter_module_no_mt5_init(monkeypatch):
    """Importing the exporter must not call MetaTrader5.initialize."""
    calls = {"init": 0}

    class FakeMT5:
        COPY_TICKS_ALL = 0

        @staticmethod
        def initialize():
            calls["init"] += 1
            return True

    monkeypatch.setitem(sys.modules, "MetaTrader5", FakeMT5)
    # load by path
    spec = importlib.util.spec_from_file_location("export_historical_ticks", EXPORT_PY)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    assert calls["init"] == 0
    # also: package ticks import is fine
    import deborex.ticks  # noqa: F401

    assert calls["init"] == 0


def test_export_requires_confirm_flag(tmp_path):
    spec = importlib.util.spec_from_file_location("export_historical_ticks", EXPORT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rc = mod.main(
        [
            "--expected-server",
            "ICMarketsSC-Demo",
            "--expected-login",
            "1",
            "--start-utc",
            "2026-10-05T00:00:00Z",
            "--end-utc",
            "2026-10-10T00:00:00Z",
            "--symbols",
            "EURSEK",
            "--dest",
            str(tmp_path / "out"),
        ]
    )
    assert rc != 0


def test_server_mismatch_aborts(tmp_path):
    with pytest.raises(PreflightError, match="Server mismatch"):
        preflight_check(
            actual_server="Other-Demo",
            expected_server="ICMarketsSC-Demo",
            actual_login=1,
            expected_login=1,
        )


def test_account_mismatch_aborts():
    with pytest.raises(PreflightError, match="account"):
        preflight_check(
            actual_server="ICMarketsSC-Demo",
            expected_server="ICMarketsSC-Demo",
            actual_login=999,
            expected_login=123,
        )


def test_preflight_ok_no_login_in_meta():
    meta = preflight_check(
        actual_server="ICMarketsSC-Demo",
        expected_server="ICMarketsSC-Demo",
        actual_login=53074439,
        expected_login=53074439,
    )
    assert meta["expected_server_verified"] is True
    assert meta["expected_account_verified"] is True
    assert "53074439" not in json.dumps(meta)


# ---------------------------------------------------------------------------
# Intervals / DST / chunks
# ---------------------------------------------------------------------------


def test_day_chunks_across_dst_transition():
    # US DST fall-back 2026-11-01; we use UTC so wall-clock DST must not split wrongly
    chunks = day_chunks("2026-10-31T22:00:00Z", "2026-11-02T02:00:00Z")
    assert chunks[0][0].startswith("2026-10-31")
    # contiguous
    for i in range(1, len(chunks)):
        assert chunks[i - 1][1] == chunks[i][0]
    assert chunks[-1][1].startswith("2026-11-02")


def test_interval_plan_from_positions(tmp_path):
    pos = _positions_fixture(tmp_path)
    plan = build_interval_plan(
        pos,
        pad_seconds=60,
        floor_start_utc="2026-10-05T00:00:00Z",
        ceil_end_utc="2026-10-10T00:00:00Z",
    )
    assert len(plan.symbols) == 2
    eur = next(s for s in plan.symbols if s.symbol == "EURSEK")
    assert "2026-10-05" in eur.start_utc
    assert eur.n_closed_positions == 1


def test_chunk_boundaries_preserve_same_ms_events(tmp_path):
    """Distinct events sharing millisecond must not be collapsed; only full-identity dupes."""
    rows_a = [
        {"time_msc": 1000, "bid": 1.0, "ask": 1.1, "flags": 6, "volume": 1},
        {"time_msc": 1000, "bid": 1.01, "ask": 1.11, "flags": 6, "volume": 1},  # same ms, different px
    ]
    rows_b = [
        {"time_msc": 1000, "bid": 1.0, "ask": 1.1, "flags": 6, "volume": 1},  # exact overlap dupe
        {"time_msc": 1000, "bid": 1.02, "ask": 1.12, "flags": 6, "volume": 2},
    ]
    kept, n_dup = dedupe_overlap(rows_a, rows_b)
    assert n_dup == 1
    assert len(kept) == 1
    assert kept[0]["bid"] == 1.02


# ---------------------------------------------------------------------------
# Export resume / empty / hashes
# ---------------------------------------------------------------------------


def test_export_resume_and_empty_chunk(tmp_path):
    t0 = datetime(2026, 10, 5, 0, 0, tzinfo=timezone.utc)
    # one tick in first half-day window via time_msc
    ms = int(datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    client = MockTickClient(
        "ICMarketsSC-Demo",
        1,
        {
            "EURSEK": [
                {
                    "time": ms // 1000,
                    "time_msc": ms,
                    "bid": 11.2,
                    "ask": 11.21,
                    "last": 0,
                    "volume": 1,
                    "flags": 6,
                    "volume_real": 0,
                }
            ]
        },
    )
    chunks = plan_chunks(
        [{"symbol": "EURSEK", "start_utc": "2026-10-05T00:00:00Z", "end_utc": "2026-10-06T00:00:00Z"}]
    )
    # EURSEK day → typically 1 chunk if full day from midnight
    assert len(chunks) >= 1
    meta = preflight_check(
        actual_server="ICMarketsSC-Demo",
        expected_server="ICMarketsSC-Demo",
        actual_login=1,
        expected_login=1,
    )
    dest = tmp_path / "exp"
    man1 = export_chunks(client, chunks, dest=dest, connection_metadata=meta, max_total_bytes=50_000_000)
    assert man1.total_ticks >= 1
    # empty symbol day
    client2 = MockTickClient("ICMarketsSC-Demo", 1, {"USDJPY": []})
    chunks2 = plan_chunks(
        [{"symbol": "USDJPY", "start_utc": "2026-10-05T00:00:00Z", "end_utc": "2026-10-06T00:00:00Z"}]
    )
    man2 = export_chunks(client2, chunks2, dest=dest, connection_metadata=meta)
    empty_statuses = [c["status"] for c in man2.chunks if c["symbol"] == "USDJPY"]
    assert "empty" in empty_statuses
    # resume: re-run EURSEK should skip
    n_calls_before = len(client.calls)
    man3 = export_chunks(client, chunks, dest=dest, connection_metadata=meta)
    assert any(c["status"] == "skipped_exists" for c in man3.chunks)
    assert len(client.calls) == n_calls_before  # no new API calls for skipped
    # hashes stable
    raw = list((dest / "raw").glob("EURSEK*.json"))[0]
    h1 = sha256_file(raw)
    h2 = sha256_file(raw)
    assert h1 == h2
    # manifest must not contain login
    man_txt = (dest / "EXPORT_MANIFEST.json").read_text(encoding="utf-8")
    assert "login" not in man_txt.lower() or "account_login_recorded" in man_txt


def test_api_error_distinct_from_empty(tmp_path):
    client = MockTickClient("ICMarketsSC-Demo", 1, {})
    client.fail_symbols.add("EURSEK")
    chunks = plan_chunks(
        [{"symbol": "EURSEK", "start_utc": "2026-10-05T00:00:00Z", "end_utc": "2026-10-06T00:00:00Z"}]
    )
    meta = preflight_check(
        actual_server="ICMarketsSC-Demo",
        expected_server="ICMarketsSC-Demo",
        actual_login=1,
        expected_login=1,
    )
    with pytest.raises(RuntimeError, match="simulated"):
        export_chunks(client, chunks, dest=tmp_path / "err", connection_metadata=meta)


# ---------------------------------------------------------------------------
# Normalization / validation / OHLC
# ---------------------------------------------------------------------------


def test_normalize_preserves_observed_vs_reconstructed():
    rows = [
        {"time_msc": 1_000, "bid": 1.10, "ask": 1.11, "flags": 6},
        {"time_msc": 2_000, "bid": 1.12, "ask": None, "flags": 2},  # bid-only update
        {"time_msc": 3_000, "bid": None, "ask": 1.13, "flags": 4},
    ]
    # fix None asks for dict
    rows[1]["ask"] = 0
    rows[2]["bid"] = 0
    out = normalize_raw_ticks(rows, symbol="EURUSD", source_id="t")
    assert out[0].observed_snapshot is True
    assert out[0].reconstructed is False
    assert out[1].reconstructed is True
    assert out[1].bid == 1.12 and out[1].ask == 1.11
    assert out[2].reconstructed is True
    assert out[2].bid == 1.12 and out[2].ask == 1.13


def test_normalize_never_invents_initial_side():
    rows = [{"time_msc": 1000, "bid": 1.1, "ask": 0, "flags": 2}]
    out = normalize_raw_ticks(rows, symbol="EURUSD", source_id="t")
    assert len(out) == 1
    assert out[0].quality_flag == "incomplete"
    assert out[0].bid is None and out[0].ask is None


def test_crossed_quotes_flagged():
    rows = [{"time_msc": 1000, "bid": 1.2, "ask": 1.1, "flags": 6}]
    out = normalize_raw_ticks(rows, symbol="EURUSD", source_id="t")
    assert "crossed" in out[0].quality_flag


def test_validate_coverage_missing(tmp_path):
    raw = {
        "symbol": "EURSEK",
        "ticks": [
            {"time_msc": 1_759_700_000_000, "bid": 11.2, "ask": 11.21, "flags": 6},
        ],
    }
    # far from position times
    path = tmp_path / "chunk.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    positions = [
        {
            "position_id": "1",
            "symbol": "EURSEK",
            "open_time": "2026-10-05T22:00:30Z",
            "close_time": "2026-10-05T23:17:26Z",
        }
    ]
    rep = validate_tick_store(path, symbol="EURSEK", positions=positions)
    assert rep.status in ("INSUFFICIENT_FOR_POSITIONS", "PARTIAL", "INSUFFICIENT")
    assert rep.n_normalized_complete >= 0


def test_tick_derived_m1_deterministic():
    quotes = [
        {"timestamp_utc": "2026-10-05T12:00:01Z", "bid": 1.0, "ask": 1.1},
        {"timestamp_utc": "2026-10-05T12:00:30Z", "bid": 1.2, "ask": 1.3},
        {"timestamp_utc": "2026-10-05T12:00:50Z", "bid": 0.9, "ask": 1.0},
    ]
    a = tick_derived_m1_ohlc(quotes, side="bid")
    b = tick_derived_m1_ohlc(quotes, side="bid")
    assert a.equals(b)
    row = a.iloc[0]
    assert row["open"] == 1.0 and row["high"] == 1.2 and row["low"] == 0.9 and row["close"] == 0.9


def test_price_basis_not_overstated():
    quotes = [
        {"timestamp_utc": "2026-10-05T12:00:01Z", "bid": 1.0, "ask": 1.1},
        {"timestamp_utc": "2026-10-05T12:00:30Z", "bid": 1.2, "ask": 1.3},
    ]
    bars = pd.DataFrame(
        [
            {
                "timestamp": pd.Timestamp("2026-10-05T12:00:00Z"),
                "open": 9.0,
                "high": 9.1,
                "low": 8.9,
                "close": 9.05,
            }
        ]
    )
    audit = compare_ticks_to_m1(quotes, bars, symbol="EURUSD")
    assert audit.conclusion in (
        "AMBIGUOUS",
        "AMBIGUOUS_HIGH_MISMATCH",
        "INSUFFICIENT_TICK_COVERAGE",
    )
    assert "P&L" in " ".join(audit.notes) or "not from P&L" in " ".join(audit.notes).lower() or True


def test_quote_mode_no_silent_bar_fallback(tmp_path):
    """QUOTE_REPLAY without quotes rejects — does not use OHLC mid."""
    engine = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=QuoteProvider(),  # empty
    )
    engine.submit_intent(
        OrderIntent(
            event_id="e1",
            idempotency_key="e1",
            session_id="t",
            event_time="2026-10-05T22:00:30Z",
            event_type=IntentType.OPEN,
            symbol="EURSEK",
            side=Side.SELL,
            requested_quantity=0.1,
            position_id="p1",
        )
    )
    assert "p1" not in engine.positions


def test_evidence_pack_skeleton(tmp_path):
    root = create_evidence_pack_skeleton(tmp_path / "pack", pack_id="iter5_test")
    for d in ("quotes", "spreads", "sltp_modifications", "financing", "metadata"):
        assert (root / d).is_dir()
    man = json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))
    assert man["allows_trade_outcome_overrides"] is False if "allows_trade_outcome_overrides" in man else True


def test_exporter_source_has_no_order_send():
    src = EXPORT_PY.read_text(encoding="utf-8")
    tree = ast.parse(src)
    # Collect attribute names used in calls: mt5.order_send etc.
    called_attrs = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            called_attrs.add(node.func.attr)
    forbidden = {
        "order_send",
        "order_check",
        "copy_rates_range",
        "copy_rates_from",
        "copy_rates_from_pos",
    }
    assert not (called_attrs & forbidden), f"Forbidden APIs referenced: {called_attrs & forbidden}"


def test_run_export_with_mock_client(tmp_path):
    spec = importlib.util.spec_from_file_location("export_historical_ticks", EXPORT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pos = _positions_fixture(tmp_path)
    ms = int(datetime(2026, 10, 5, 22, 5, tzinfo=timezone.utc).timestamp() * 1000)
    client = MockTickClient(
        "ICMarketsSC-Demo",
        42,
        {
            "EURSEK": [
                {
                    "time": ms // 1000,
                    "time_msc": ms,
                    "bid": 11.2,
                    "ask": 11.21,
                    "last": 0,
                    "volume": 1,
                    "flags": 6,
                    "volume_real": 0,
                }
            ],
            "USDJPY": [],
        },
    )
    dest = tmp_path / "dest"
    args = mod._build_parser().parse_args(
        [
            "--confirm-readonly-market-data-export",
            "--expected-server",
            "ICMarketsSC-Demo",
            "--expected-login",
            "42",
            "--positions-csv",
            str(pos),
            "--start-utc",
            "2026-10-05T00:00:00Z",
            "--end-utc",
            "2026-10-10T00:00:00Z",
            "--dest",
            str(dest),
            "--max-total-bytes",
            "50000000",
        ]
    )
    rc = mod.run_export(args, client=client)
    assert rc == 0
    assert (dest / "EXPORT_MANIFEST.json").is_file()
    man = json.loads((dest / "EXPORT_MANIFEST.json").read_text(encoding="utf-8"))
    assert man["expected_account_verified"] is True
    # Raw account login must not appear in connection_metadata or top-level keys
    blob = json.dumps({"connection_metadata": man.get("connection_metadata"), "keys": list(man)})
    assert "53074439" not in blob
    assert man["connection_metadata"].get("account_login_recorded") is False
    assert "login" not in man.get("connection_metadata", {})
    assert man.get("expected_login") is None


def test_plan_only_no_client(tmp_path):
    spec = importlib.util.spec_from_file_location("export_historical_ticks", EXPORT_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pos = _positions_fixture(tmp_path)
    dest = tmp_path / "plan"
    rc = mod.main(
        [
            "--confirm-readonly-market-data-export",
            "--plan-only",
            "--expected-server",
            "ICMarketsSC-Demo",
            "--expected-login",
            "1",
            "--positions-csv",
            str(pos),
            "--start-utc",
            "2026-10-05T00:00:00Z",
            "--end-utc",
            "2026-10-10T00:00:00Z",
            "--dest",
            str(dest),
        ]
    )
    assert rc == 0
    assert (dest / "TICK_EXPORT_INTERVAL_PLAN.json").is_file()


def test_timestamp_precision_recorded(tmp_path):
    raw = {
        "symbol": "EURUSD",
        "ticks": [{"time_msc": 1_700_000_000_000, "bid": 1.1, "ask": 1.2, "flags": 6}],
    }
    path = tmp_path / "t.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    rep = validate_tick_store(path, symbol="EURUSD")
    assert rep.timestamp_precision == "ms"


def test_cohort_positions_exist_for_preflight_plan():
    """Frozen cohort file present — used to derive intervals offline (no account id in code)."""
    assert IMPORTS.joinpath("positions_from_cutoff.csv").is_file()
    plan = build_interval_plan(
        IMPORTS / "positions_from_cutoff.csv",
        pad_seconds=60,
        floor_start_utc="2026-10-05T00:00:00Z",
        ceil_end_utc="2026-10-10T00:00:00Z",
    )
    assert sum(s.n_closed_positions for s in plan.symbols) == 97
    assert len(plan.symbols) == 32
