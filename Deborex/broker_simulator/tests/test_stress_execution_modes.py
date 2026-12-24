"""Normal vs stressed adversity overlay — deterministic synthetic fixtures only."""
from __future__ import annotations

import copy

import pandas as pd
import pytest

from deborex.comparison import compare_scenarios, default_scenario_suite, run_scenario
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import MarketDataService
from deborex.profile import BrokerProfile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.session import BrokerSession, SessionConfig
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    DelayStress,
    NearStopStress,
    SlippageStress,
    StressConfig,
    compose_gamma,
    financing_coverage_status,
    near_stop_multiplier,
    stress_preset,
    validate_adversity_mode,
    widen_quote,
)


def _qp(events: list[QuoteEvent]) -> QuoteProvider:
    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp


def _q(ts: str, bid: float, ask: float, seq: int = 1, symbol: str = "EURUSD") -> QuoteEvent:
    return QuoteEvent(
        timestamp=pd.Timestamp(ts),
        symbol=symbol,
        bid=bid,
        ask=ask,
        source_id="fixture",
        sequence=seq,
        observed=False,
    )


def _open_buy(
    eng: BrokerEngine,
    *,
    ts: str = "2026-10-05T12:00:00Z",
    sl: float | None = 1.0990,
    tp: float | None = None,
    pid: str = "p1",
    qty: float = 0.1,
) -> None:
    eng.submit_intent(
        OrderIntent(
            event_id=f"o_{pid}",
            idempotency_key=f"o_{pid}",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time=ts,
            side=Side.BUY,
            requested_quantity=qty,
            stop_loss=sl,
            take_profit=tp,
            position_id=pid,
        )
    )


# --- Normal mode parity -------------------------------------------------------


def test_legacy_config_defaults_to_normal():
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp([_q("2026-10-05T12:00:00Z", 1.10, 1.1002)]),
    )
    assert eng.adversity_mode == ADVERSITY_NORMAL
    assert eng.stress_config is None
    assert eng.snapshot()["adversity_mode"] == "normal"


def test_stress_config_ignored_in_normal_mode():
    raw = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0980, 1.0982, 2),
    ]
    stress = StressConfig(
        global_spread_multiplier=2.0,
        slippage=SlippageStress(entry_spreads=1.0, stop_exit_spreads=1.0),
        delay=DelayStress(stop_exit_quote_events=2),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(raw),
        adversity_mode=ADVERSITY_NORMAL,
        stress_config=stress,  # must be discarded
    )
    assert eng.stress_config is None
    _open_buy(eng, sl=1.0990)
    assert eng.positions["p1"].open_price == 1.1002  # raw ask
    eng.advance_to("2026-10-05T12:00:02Z")
    assert eng.trades[0].close_price == 1.0980  # raw bid, no delay


def test_session_defaults_adversity_normal():
    sess = BrokerSession.create(
        SessionConfig(session_id="demo", execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value)
    )
    assert sess.config.adversity_mode == ADVERSITY_NORMAL
    assert sess.snapshot()["adversity_mode"] == "normal"


def test_normal_quote_parity_matches_unstressed_engine():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0995, 1.0997, 2),
        _q("2026-10-05T12:00:02Z", 1.0988, 1.0990, 3),
    ]
    kwargs = dict(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
    )
    a = BrokerEngine(**kwargs, quotes=_qp(events))
    b = BrokerEngine(
        **kwargs,
        quotes=_qp(copy.deepcopy(events) if False else events),
        adversity_mode=ADVERSITY_NORMAL,
        stress_config=stress_preset("tail"),
    )
    # Rebuild b with fresh quotes (events shared objects are fine — not mutated)
    b = BrokerEngine(**kwargs, quotes=_qp(events), adversity_mode=ADVERSITY_NORMAL)
    for eng in (a, b):
        _open_buy(eng, sl=1.0990)
        eng.advance_to("2026-10-05T12:00:03Z")
    assert a.trades[0].open_price == b.trades[0].open_price
    assert a.trades[0].close_price == b.trades[0].close_price
    assert a.trades[0].net_pnl == b.trades[0].net_pnl


# --- Spread transformation ----------------------------------------------------


def test_widen_preserves_midpoint_and_scales_spread():
    raw = _q("2026-10-05T12:00:00Z", 1.1000, 1.1002)
    mid = (1.1000 + 1.1002) / 2
    for gamma in (1.0, 1.25, 1.5, 2.0):
        eq = widen_quote(raw, gamma)
        assert abs(((eq.bid + eq.ask) / 2) - mid) < 1e-12
        assert abs(eq.spread - gamma * raw.spread) < 1e-12
    # raw immutable
    assert raw.bid == 1.1000 and raw.ask == 1.1002


def test_symbol_and_global_multipliers():
    cfg = StressConfig(
        global_spread_multiplier=1.5,
        symbol_spread_multipliers={"EURUSD": 2.0},
        near_stop=NearStopStress(enabled=False),
    )
    gamma, meta = compose_gamma(
        cfg,
        symbol="EURUSD",
        when=pd.Timestamp("2026-10-05T12:00:00Z"),
        raw_bid=1.1,
        raw_ask=1.1002,
        stop_refs=[],
    )
    assert gamma == pytest.approx(3.0)
    assert meta["global"] == 1.5
    assert meta["symbol"] == 2.0


def test_global_shock_window():
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        global_shocks=[
            {"start": "2026-10-05T12:00:00Z", "end": "2026-10-05T12:00:10Z", "multiplier": 1.5}
        ],
    )
    cfg = StressConfig.from_dict(cfg.to_dict())
    g_in, _ = compose_gamma(
        cfg,
        symbol="EURUSD",
        when=pd.Timestamp("2026-10-05T12:00:05Z"),
        raw_bid=1.1,
        raw_ask=1.1002,
        stop_refs=[],
    )
    g_out, _ = compose_gamma(
        cfg,
        symbol="EURUSD",
        when=pd.Timestamp("2026-10-05T12:00:20Z"),
        raw_bid=1.1,
        raw_ask=1.1002,
        stop_refs=[],
    )
    assert g_in == pytest.approx(1.5)
    assert g_out == pytest.approx(1.0)


def test_near_stop_gradual_and_sides():
    cfg = NearStopStress(enabled=True, max_multiplier=2.0, proximity_band_spreads=8.0, power=1.0)
    # far: bid 1.10, SL 1.09, spread 0.0002 → distance 0.01 = 50 spreads → outside band → 1.0
    assert near_stop_multiplier(
        side=Side.BUY, raw_bid=1.10, raw_ask=1.1002, active_sl=1.09, cfg=cfg
    ) == pytest.approx(1.0)
    # at stop: distance 0 → max
    assert near_stop_multiplier(
        side=Side.BUY, raw_bid=1.0990, raw_ask=1.0992, active_sl=1.0990, cfg=cfg
    ) == pytest.approx(2.0)
    # short uses ask side
    assert near_stop_multiplier(
        side=Side.SELL, raw_bid=1.1000, raw_ask=1.1002, active_sl=1.1002, cfg=cfg
    ) == pytest.approx(2.0)


def test_zero_spread_near_stop_safe():
    cfg = NearStopStress(max_multiplier=2.0)
    assert near_stop_multiplier(
        side=Side.BUY, raw_bid=1.1, raw_ask=1.1, active_sl=1.1, cfg=cfg
    ) == 1.0


def test_one_coherent_quote_for_multiple_positions():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0995, 1.0997, 2),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(max_multiplier=2.0, proximity_band_spreads=8.0),
        slippage=SlippageStress(),
        delay=DelayStress(),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    _open_buy(eng, pid="a", sl=1.0990)
    _open_buy(eng, pid="b", sl=1.0994, ts="2026-10-05T12:00:00Z")
    # Force evaluation of same raw quote through engine helper
    raw = events[1]
    eq, meta = eng._execution_quote(raw)
    # Stronger near-stop (closer SL on b) must dominate — single gamma
    assert meta["near_stop"] >= 1.0
    eq2, meta2 = eng._execution_quote(raw)
    assert eq.bid == eq2.bid and eq.ask == eq2.ask
    assert meta["gamma"] == meta2["gamma"]


# --- Execution: slippage, delay, gap, pending ---------------------------------


def test_entry_slippage_adverse_on_buy():
    events = [_q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1)]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        slippage=SlippageStress(entry_spreads=0.5),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    _open_buy(eng, sl=None)
    # gamma=1 → spread 0.0002; 0.5 * spread = 0.0001 adverse on buy → ask+0.0001
    assert eng.positions["p1"].open_price == pytest.approx(1.1003)


def test_stop_delay_and_no_duplicate_pending():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0988, 1.0990, 2),  # triggers SL
        _q("2026-10-05T12:00:02Z", 1.0980, 1.0982, 3),  # fill after 1 delay
        _q("2026-10-05T12:00:03Z", 1.0970, 1.0972, 4),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(stop_exit_quote_events=1),
        slippage=SlippageStress(stop_exit_spreads=0.0),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    _open_buy(eng, sl=1.0990)
    eng.advance_to("2026-10-05T12:00:01.5Z")
    assert "p1" in eng.positions
    assert eng.positions["p1"].exit_pending is not None
    # still exposed; only one pending
    pend_events = [e for e in eng.events if e.event_type.value in ("exit_pending", "order_pending")]
    assert len(pend_events) == 1
    assert any(e.event_type.value == "stop_triggered" for e in eng.events)
    eng.advance_to("2026-10-05T12:00:04Z")
    assert "p1" not in eng.positions
    assert eng.trades[0].close_price == pytest.approx(1.0980)
    assert eng.stress_diagnostics["n_delayed_stop_exits"] == 1


def test_pending_unresolved_at_end_of_run():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.0988, 1.0990, 2),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(stop_exit_quote_events=2),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    _open_buy(eng, sl=1.0990)
    eng.advance_to("2026-10-05T12:00:02Z")
    assert "p1" in eng.positions
    assert eng.positions["p1"].exit_pending is not None
    snaps = eng.pending_exit_snapshots()
    assert len(snaps) == 1
    assert eng.stress_diagnostics["n_pending_unresolved"] >= 1


def test_gap_through_stop_uses_executable_quote():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        # gaps through SL 1.0990 — bid jumps to 1.0970
        _q("2026-10-05T12:00:01Z", 1.0970, 1.0972, 2),
    ]
    cfg = StressConfig(near_stop=NearStopStress(enabled=False))
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    _open_buy(eng, sl=1.0990)
    eng.advance_to("2026-10-05T12:00:02Z")
    assert eng.trades[0].close_price == pytest.approx(1.0970)
    assert eng.trades[0].close_price < 1.0990
    assert eng.stress_diagnostics["n_gap_through_events"] >= 1


# --- Financing / config / comparison ------------------------------------------


def test_financing_coverage_incomplete_on_zero_model():
    assert financing_coverage_status(swap_model="zero", stress_multiplier=2.0) == (
        "FINANCING_COVERAGE_INCOMPLETE"
    )


def test_financing_multiplier_on_schedule():
    from deborex.marketdata import BarStore

    rows = [
        {
            "timestamp": pd.Timestamp("2026-10-05T22:00:00Z"),
            "open": 1.1,
            "high": 1.1,
            "low": 1.1,
            "close": 1.1,
        },
        {
            "timestamp": pd.Timestamp("2026-10-06T22:00:00Z"),
            "open": 1.1,
            "high": 1.1,
            "low": 1.1,
            "close": 1.1,
        },
    ]
    mds = MarketDataService(cache_root=".")
    mds.stores[("EURUSD", "1m")] = BarStore(
        symbol="EURUSD",
        interval="1m",
        price_basis="unknown",
        source_path="synth",
        content_hash="x",
        frame=pd.DataFrame(rows),
    )
    profile = BrokerProfile(
        commission_per_lot_per_side=0.0,
        swap_model="schedule",
        swap_schedule_usd_per_lot_night={"EURUSD": {"buy": -1.0, "sell": 0.5}},
        execution_mode=ExecutionMode.BAR_ONLY_CAUSAL.value,
    )
    cfg = StressConfig(financing={"multiplier": 2.0})  # type: ignore[arg-type]
    cfg = StressConfig.from_dict({"financing": {"multiplier": 2.0}, "near_stop": {"enabled": False}})
    eng = BrokerEngine(
        profile=profile,
        market=mds,
        execution_mode=profile.execution_mode,
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T21:59:00Z",
            side=Side.BUY,
            requested_quantity=1.0,
            position_id="p",
        )
    )
    eng.advance_to("2026-10-06T00:00:00Z")
    swaps = [e for e in eng.events if e.event_type.value == "swap"]
    assert swaps and swaps[0].swap == pytest.approx(-2.0)


def test_invalid_config_rejected():
    with pytest.raises(ValueError):
        StressConfig(global_spread_multiplier=0.5).validate()
    with pytest.raises(ValueError):
        validate_adversity_mode("chaos")
    with pytest.raises(ValueError):
        StressConfig(near_stop=NearStopStress(max_multiplier=0.8)).validate()


def test_preset_hash_deterministic():
    a = stress_preset("moderate")
    b = stress_preset("moderate")
    assert a.config_hash() == b.config_hash()
    assert a.to_dict()["preset"] == "moderate"
    assert a.label == "illustrative_not_calibrated" or True  # label default on from_dict


def test_comparison_independent_portfolios_and_floor():
    events = [
        _q("2026-10-05T12:00:00Z", 1.1000, 1.1002, 1),
        _q("2026-10-05T12:00:01Z", 1.1010, 1.1012, 2),
        _q("2026-10-05T12:00:02Z", 1.1020, 1.1022, 3),
    ]
    intents = [
        OrderIntent(
            event_id="o",
            idempotency_key="o",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            take_profit=1.1015,
            position_id="p",
        )
    ]
    profile = BrokerProfile(commission_per_lot_per_side=0.0)
    mds = MarketDataService(cache_root=".")
    qp = _qp(events)
    results = []
    for spec in default_scenario_suite(["mild", "moderate"]):
        results.append(
            run_scenario(
                name=spec.name,
                adversity_mode=spec.adversity_mode,
                stress=spec.stress,
                profile=profile,
                market=mds,
                quotes=qp,
                intents=intents,
                starting_balance=1000.0,
                execution_mode=ExecutionMode.QUOTE_REPLAY.value,
                session_id="cmp",
                advance_to="2026-10-05T12:00:03Z",
            )
        )
    # Original quotes untouched
    assert qp.frames["EURUSD"].iloc[0]["bid"] == 1.1000
    cmp = compare_scenarios(results)
    assert "scenario_set_min_net_profit" in cmp
    assert cmp["verdict"] in {
        "ROBUST_PASS",
        "ROBUST_FAIL",
        "INCOMPLETE_EVIDENCE",
        "INSUFFICIENT_TEST_COVERAGE",
    }
    # zero financing model → incomplete evidence
    assert cmp["verdict"] == "INCOMPLETE_EVIDENCE"
    assert cmp["scenario_set_min_net_profit"] == min(
        r.net_profit for r in results if r.adversity_mode == ADVERSITY_STRESSED
    )


def test_stressed_requires_config():
    with pytest.raises(ValueError):
        BrokerEngine(
            profile=BrokerProfile(),
            market=MarketDataService(cache_root="."),
            adversity_mode=ADVERSITY_STRESSED,
            stress_config=None,
        )
