"""Temporal integrity regression tests for historical H1→M1 evaluation."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from borex.models.candle import Candle
from borex.workbench.output import OUTPUT_SCHEMA_VERSION, StrategySignalRecord
from borex.workbench.provenance import strategy_implementation_fingerprint
from borex.workbench.registry import get_default_registry
from borex.workbench.historical import run_bar_replay_chronological
from borex.workbench.temporal import (
    equity_chronology_check,
    filter_signals_for_m1_coverage,
    h1_signal_availability_time,
)


def test_h1_availability_is_open_plus_one_hour():
    open_ts = pd.Timestamp("2026-06-01T00:00:00Z")
    avail = h1_signal_availability_time(open_ts)
    assert avail == pd.Timestamp("2026-06-01T01:00:00Z")


def test_filter_excludes_eligibility_before_first_m1():
    rec = StrategySignalRecord(
        intent_id="t1",
        strategy_id="s",
        strategy_version="1",
        output_schema_version=OUTPUT_SCHEMA_VERSION,
        symbol="EURUSD",
        signal_time="2026-06-01T00:00:00Z",
        side="buy",
        bar_index=0,
        entry_price=1.1,
        stop_loss=1.09,
        take_profit=1.12,
    )
    m1 = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-06-02T05:23:00Z", "2026-06-02T05:24:00Z"], utc=True
            ),
            "open": [1.1, 1.101],
            "high": [1.102, 1.103],
            "low": [1.099, 1.1],
            "close": [1.101, 1.102],
        }
    )
    kept, excl, _ = filter_signals_for_m1_coverage(
        [rec],
        m1_frames={"EURUSD": m1},
        common_start=pd.Timestamp("2026-06-02T05:23:00Z"),
    )
    assert kept == []
    assert excl[0]["exclude_reason"] in {
        "eligibility_before_symbol_first_m1",
        "eligibility_before_common_m1_start",
    }


def test_kept_signal_rewrites_availability_and_fill_after():
    rec = StrategySignalRecord(
        intent_id="t2",
        strategy_id="s",
        strategy_version="1",
        output_schema_version=OUTPUT_SCHEMA_VERSION,
        symbol="EURUSD",
        signal_time="2026-06-02T06:00:00Z",
        side="buy",
        bar_index=10,
        entry_price=1.1,
        stop_loss=1.09,
        take_profit=1.12,
    )
    m1 = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-06-02T05:23:00Z", "2026-06-02T07:01:00Z", "2026-06-02T07:02:00Z"], utc=True
            ),
            "open": [1.1, 1.101, 1.102],
            "high": [1.11, 1.11, 1.11],
            "low": [1.09, 1.09, 1.09],
            "close": [1.1, 1.101, 1.102],
        }
    )
    kept, excl, lat = filter_signals_for_m1_coverage(
        [rec],
        m1_frames={"EURUSD": m1},
        common_start=pd.Timestamp("2026-06-02T05:23:00Z"),
        window_end_exclusive=pd.Timestamp("2026-09-01T00:00:00Z"),
    )
    assert excl == []
    assert len(kept) == 1
    assert kept[0].signal_time.startswith("2026-06-02T07:00:00")
    assert lat[0]["expected_fill_m1"].startswith("2026-06-02T07:01:00")
    assert float(lat[0]["signal_to_fill_delay_sec"]) == 60.0


def test_equity_chronology_detects_reversal():
    curve = [
        {"event_time": "2026-06-02T03:18:00Z", "balance": 1, "floating_pnl": 0, "equity": 1},
        {"event_time": "2026-06-01T01:00:00Z", "balance": 1, "floating_pnl": 0, "equity": 1},
    ]
    chk = equity_chronology_check(curve)
    assert chk["ok"] is False
    assert chk["n_reversals"] == 1


def test_chronological_runner_never_records_backward_equity(tmp_path: Path):
    from deborex.cost_attribution import OCCUPANCY_ALLOW_MULTIPLE
    from deborex.execution_modes import ExecutionMode
    from deborex.marketdata import BarStore, MarketDataService
    from deborex.profile import BrokerProfile
    from deborex.schemas import IntentType, OrderIntent, Side

    mds = MarketDataService(cache_root=tmp_path)
    # EURUSD has an internal gap: after 06:00 eligibility the next M1 is 08:00.
    # GBPUSD fills promptly at 07:01. Eligibility order would open EUR at 08:00
    # then backdate a GBP open at 07:01; fill-time order must prevent that.
    eurusd = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                [
                    "2026-06-02T05:23:00Z",
                    "2026-06-02T05:24:00Z",
                    "2026-06-02T08:00:00Z",
                    "2026-06-02T08:01:00Z",
                    "2026-06-02T09:00:00Z",
                ],
                utc=True,
            ),
            "open": [1.10, 1.101, 1.102, 1.103, 1.104],
            "high": [1.11, 1.11, 1.11, 1.11, 1.11],
            "low": [1.09, 1.09, 1.09, 1.09, 1.09],
            "close": [1.101, 1.102, 1.103, 1.104, 1.105],
        }
    )
    gbpusd = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                [
                    "2026-06-02T05:23:00Z",
                    "2026-06-02T07:01:00Z",
                    "2026-06-02T07:02:00Z",
                    "2026-06-02T08:00:00Z",
                    "2026-06-02T09:00:00Z",
                ],
                utc=True,
            ),
            "open": [1.25, 1.251, 1.252, 1.253, 1.254],
            "high": [1.26, 1.26, 1.26, 1.26, 1.26],
            "low": [1.24, 1.24, 1.24, 1.24, 1.24],
            "close": [1.251, 1.252, 1.253, 1.254, 1.255],
        }
    )
    mds.stores[("EURUSD", "1m")] = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="unknown",
        source_path="mem",
        content_hash="x",
        frame=eurusd,
    )
    mds.stores[("GBPUSD", "1m")] = BarStore(
        symbol="GBPUSD",
        interval="1m",
        price_basis="unknown",
        source_path="mem",
        content_hash="y",
        frame=gbpusd,
    )
    intents = [
        OrderIntent(
            event_id="eur_gap",
            idempotency_key="eur_gap",
            session_id="t",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-06-02T06:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.05,
            take_profit=1.20,
            position_id="eur_gap",
        ),
        OrderIntent(
            event_id="gbp_prompt",
            idempotency_key="gbp_prompt",
            session_id="t",
            symbol="GBPUSD",
            event_type=IntentType.OPEN,
            event_time="2026-06-02T07:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.20,
            take_profit=1.40,
            position_id="gbp_prompt",
        ),
    ]
    # Deliberately eligibility-sorted (the V1 orchestration order).
    intents = sorted(intents, key=lambda x: x.event_time)
    eng = run_bar_replay_chronological(
        profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
        market=mds,
        intents=intents,
        starting_balance=10_000.0,
        execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
        session_id="t",
        advance_to="2026-06-02T10:00:00Z",
        occupancy_policy=OCCUPANCY_ALLOW_MULTIPLE,
    )
    from deborex.timeutil import to_iso

    curve = [o.to_dict() for o in eng.risk.observations]
    chk = equity_chronology_check(curve)
    assert chk["ok"] is True, chk
    fills = [to_iso(p.open_time) for p in eng.positions.values()]
    fills.extend(t.open_time if isinstance(t.open_time, str) else to_iso(t.open_time) for t in eng.trades)
    assert any(f.startswith("2026-06-02T07:01:00") for f in fills)
    assert any(f.startswith("2026-06-02T08:00:00") for f in fills)


def test_multi_position_exits_are_chronological_after_engine_global_scan(tmp_path: Path):
    """Deborex global bar advance must not reverse equity when two SLs fire in one advance_to."""
    from deborex.cost_attribution import OCCUPANCY_ALLOW_MULTIPLE
    from deborex.engine import BrokerEngine
    from deborex.execution_modes import ExecutionMode
    from deborex.marketdata import BarStore, MarketDataService
    from deborex.profile import BrokerProfile
    from deborex.schemas import IntentType, OrderIntent, Side

    mds = MarketDataService(cache_root=tmp_path)
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                [
                    "2026-06-02T10:00:00Z",
                    "2026-06-02T10:01:00Z",
                    "2026-06-02T10:02:00Z",
                    "2026-06-02T10:03:00Z",
                    "2026-06-02T10:04:00Z",
                    "2026-06-02T10:05:00Z",
                ],
                utc=True,
            ),
            "open": [1.1000, 1.1005, 1.1010, 1.0900, 1.0890, 1.0800],
            "high": [1.1010, 1.1015, 1.1020, 1.0910, 1.0900, 1.0810],
            "low": [1.0990, 1.0995, 1.1000, 1.0850, 1.0880, 1.0700],
            "close": [1.1005, 1.1010, 1.1015, 1.0860, 1.0885, 1.0710],
        }
    )
    mds.stores[("EURUSD", "1m")] = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="unknown",
        source_path="mem",
        content_hash="z",
        frame=frame,
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
        market=mds,
        session_id="t",
        starting_balance=10_000.0,
        execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
        occupancy_policy=OCCUPANCY_ALLOW_MULTIPLE,
    )
    # pid "pos_b_late" sorts before "pos_a_early"; independent scan would close late first.
    for pid, sl in (("pos_b_late", 1.0750), ("pos_a_early", 1.0870)):
        eng.submit_intent(
            OrderIntent(
                event_id=pid,
                idempotency_key=pid,
                session_id="t",
                symbol="EURUSD",
                event_type=IntentType.OPEN,
                event_time="2026-06-02T10:00:30Z",
                side=Side.BUY,
                requested_quantity=0.1,
                stop_loss=sl,
                take_profit=1.2000,
                position_id=pid,
            )
        )
    eng.advance_to("2026-06-02T10:05:00Z")
    curve = [o.to_dict() for o in eng.risk.observations]
    chk = equity_chronology_check(curve)
    assert chk["ok"] is True, chk
    close_times = [t.close_time for t in eng.trades]
    assert len(close_times) == 2
    assert close_times[0].startswith("2026-06-02T10:03:00")
    assert close_times[1].startswith("2026-06-02T10:05:00")


def test_alexg8_alexg9_implementation_fingerprints_differ_from_custom():
    reg = get_default_registry()
    a8 = strategy_implementation_fingerprint(reg.create("alexg8", {}))
    a9 = strategy_implementation_fingerprint(reg.create("alexg9", {}))
    custom = strategy_implementation_fingerprint(reg.create("example_custom_break", {"lookback": 5}))
    assert a8["provenance_complete"] is True
    assert custom["provenance_complete"] is True
    assert a8["strategy_implementation_fingerprint"] != custom["strategy_implementation_fingerprint"]
    assert a8["implementation_class"] != a9["implementation_class"]
    assert any("strategy8" in f["path"] for f in a8["files"])


def test_future_candle_mutation_still_causal_via_workbench():
    from borex.workbench.fixtures import synthetic_h1_candles
    from borex.workbench.market import CausalBarView

    candles = synthetic_h1_candles(20)
    view = CausalBarView.from_series(candles, 5, symbol="EURUSD")
    with pytest.raises(IndexError):
        _ = view[6]
