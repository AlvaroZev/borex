"""Scenario acceptance: pending-entry causality, margin FX conversion, directional stress."""
from __future__ import annotations

import pandas as pd
import pytest

from deborex.comparison import compare_scenarios, default_scenario_suite, run_scenario
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import BarStore, MarketDataService
from deborex.portfolio_risk import compute_position_floating_and_margin, MarkQuote
from deborex.profile import BrokerProfile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    DelayStress,
    NearStopStress,
    SlippageStress,
    StressConfig,
    stress_preset,
    widen_quote,
)


def _qe(ts: str, symbol: str, bid: float, ask: float, seq: int) -> QuoteEvent:
    return QuoteEvent(
        timestamp=pd.Timestamp(ts),
        symbol=symbol,
        bid=bid,
        ask=ask,
        source_id="synthetic",
        sequence=seq,
        observed=False,
    )


def _qp(events: list[QuoteEvent]) -> QuoteProvider:
    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp


def _bars(symbol: str, rows: list[dict]) -> BarStore:
    return BarStore(
        symbol=symbol,
        interval="1m",
        price_basis="unknown",
        source_path="synthetic",
        content_hash="synth",
        frame=pd.DataFrame(rows),
    )


# --- Priority A: pending entry causality ------------------------------------


def test_entry_delay_does_not_block_other_symbol_or_sl():
    """Intent A delayed on EURUSD; GBPUSD intent and EURUSD SL of prior pos proceed."""
    events = [
        # Pre-open for existing long that will SL
        _qe("2026-10-05T12:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-10-05T12:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
        # T0-ish quotes after intents
        _qe("2026-10-05T12:00:01Z", "EURUSD", 1.0995, 1.0997, 2),
        _qe("2026-10-05T12:00:01Z", "GBPUSD", 1.2501, 1.2503, 2),
        # T2: EURUSD gaps through old SL
        _qe("2026-10-05T12:00:02Z", "EURUSD", 1.0970, 1.0972, 3),
        _qe("2026-10-05T12:00:02Z", "GBPUSD", 1.2502, 1.2504, 3),
        # T3: second subsequent EURUSD quote after A armed → A fills (delay=2)
        _qe("2026-10-05T12:00:03Z", "EURUSD", 1.0980, 1.0982, 4),
        _qe("2026-10-05T12:00:03Z", "GBPUSD", 1.2503, 1.2505, 4),
        _qe("2026-10-05T12:00:04Z", "EURUSD", 1.0985, 1.0987, 5),
        _qe("2026-10-05T12:00:04Z", "GBPUSD", 1.2504, 1.2506, 5),
        _qe("2026-10-05T12:00:05Z", "GBPUSD", 1.2505, 1.2507, 6),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(entry_quote_events=0, stop_exit_quote_events=0),
        slippage=SlippageStress(),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
        starting_balance=10_000.0,
    )
    # Existing position (immediate entry) that will hit SL at 12:00:02
    eng.submit_intent(
        OrderIntent(
            event_id="pre",
            idempotency_key="pre",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.0980,
            position_id="pre1",
        )
    )
    assert "pre1" in eng.positions
    # Enable entry delay for subsequent intents only (adversarial chronology probe).
    cfg.delay.entry_quote_events = 2
    eng.submit_intent(
        OrderIntent(
            event_id="A",
            idempotency_key="A",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00.5Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="A",
        )
    )
    assert any(pe.status == "pending" and pe.position_id == "A" for pe in eng.pending_entries.values())
    assert "A" not in eng.positions
    # T1: other-symbol intent while A pending — B also delayed, must still be accepted pending
    eng.advance_to("2026-10-05T12:00:01Z")
    eng.submit_intent(
        OrderIntent(
            event_id="B",
            idempotency_key="B",
            session_id="s",
            symbol="GBPUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:01Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="B",
        )
    )
    assert any(pe.status == "pending" and pe.position_id == "B" for pe in eng.pending_entries.values())
    assert "A" not in eng.positions
    # T2: SL of pre1 fires while A/B still pending — proves SL not blocked by entry delay
    eng.advance_to("2026-10-05T12:00:02.5Z")
    assert "pre1" not in eng.positions
    assert any(t.position_id == "pre1" and t.exit_reason.startswith("sl") for t in eng.trades)
    assert "A" not in eng.positions
    assert any(pe.status == "pending" and pe.position_id == "A" for pe in eng.pending_entries.values())
    # T3+: delayed entries fill after independent same-symbol countdown
    eng.advance_to("2026-10-05T12:00:05Z")
    assert "A" in eng.positions
    assert "B" in eng.positions
    fill_ev = [
        e
        for e in eng.events
        if e.event_type.value == "fill" and e.position_id == "A"
    ]
    assert fill_ev
    assert pd.Timestamp(fill_ev[0].event_time) >= pd.Timestamp("2026-10-05T12:00:02Z")


def test_pending_entry_end_of_run_unresolved():
    events = [
        _qe("2026-10-05T12:00:00Z", "EURUSD", 1.1, 1.1002, 1),
        _qe("2026-10-05T12:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(entry_quote_events=5),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="A",
            idempotency_key="A",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="A",
        )
    )
    eng.advance_to("2026-10-05T12:00:02Z")
    exp = eng.end_of_run_exposure()
    assert exp["n_pending_entries"] == 1
    assert exp["unresolved_executions"]
    assert "A" not in eng.positions


def test_two_pending_same_symbol_fifo_both_can_fill():
    """Existing engine allows multiple positions per symbol — both pending fill FIFO."""
    events = [
        _qe("2026-10-05T12:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-10-05T12:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
        _qe("2026-10-05T12:00:02Z", "EURUSD", 1.1002, 1.1004, 3),
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(entry_quote_events=1),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_STRESSED,
        stress_config=cfg,
    )
    for pid in ("A", "B"):
        eng.submit_intent(
            OrderIntent(
                event_id=pid,
                idempotency_key=pid,
                session_id="s",
                symbol="EURUSD",
                event_type=IntentType.OPEN,
                event_time="2026-10-05T12:00:00Z",
                side=Side.BUY,
                requested_quantity=0.1,
                position_id=pid,
            )
        )
    eng.advance_to("2026-10-05T12:00:03Z")
    assert "A" in eng.positions and "B" in eng.positions
    fills = [e for e in eng.events if e.event_type.value == "fill"]
    assert fills[0].position_id == "A"
    assert fills[1].position_id == "B"


def test_normal_mode_no_pending_entry_machinery():
    events = [_qe("2026-10-05T12:00:00Z", "EURUSD", 1.1, 1.1002, 1)]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        adversity_mode=ADVERSITY_NORMAL,
        stress_config=stress_preset("tail"),
    )
    eng.submit_intent(
        OrderIntent(
            event_id="A",
            idempotency_key="A",
            session_id="s",
            symbol="EURUSD",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="A",
        )
    )
    assert eng.pending_entries == {}
    assert "A" in eng.positions


# --- Priority B: margin account currency ------------------------------------


def test_margin_usd_quoted_identity():
    def qta(quote, amount, when=None, pair_exit=None, pair_base=None):
        assert quote == "USD"
        return amount, True, {"conversion": "identity"}

    c = compute_position_floating_and_margin(
        symbol="EURUSD",
        side=Side.BUY,
        volume=0.1,
        open_price=1.10,
        mark=MarkQuote(1.10, 1.1002, "executable"),
        quote_to_account=qta,
        when=None,
        account_currency="USD",
    )
    assert c.conversion_ok
    assert c.used_margin_account == pytest.approx(0.1 * 100_000 * 1.10 * 0.002)


def test_margin_inverse_usdxxx_conversion():
    # USDJPY: quote=JPY, base=USD → divide by pair_exit
    def qta(quote, amount, when=None, pair_exit=None, pair_base=None):
        assert quote == "JPY"
        assert pair_base == "USD"
        return amount / pair_exit, True, {"conversion": "divide_by_usdxxx_pair_exit"}

    c = compute_position_floating_and_margin(
        symbol="USDJPY",
        side=Side.BUY,
        volume=0.1,
        open_price=150.0,
        mark=MarkQuote(150.0, 150.02, "executable"),
        quote_to_account=qta,
        when=None,
        account_currency="USD",
    )
    assert c.conversion_ok
    notional_usd = 0.1 * 100_000 * 150.0 / 150.0
    assert c.used_margin_account == pytest.approx(notional_usd * 0.002)


def test_margin_missing_conversion_is_null_not_zero():
    def qta(quote, amount, when=None, pair_exit=None, pair_base=None):
        return amount, False, {"reason": "no_conversion_rate"}

    c = compute_position_floating_and_margin(
        symbol="EURGBP",
        side=Side.BUY,
        volume=0.1,
        open_price=0.85,
        mark=MarkQuote(0.85, 0.8502, "executable"),
        quote_to_account=qta,
        when=None,
        account_currency="USD",
    )
    assert c.used_margin_account is None
    assert c.coverage == "MARGIN_CONVERSION_UNAVAILABLE"
    assert c.conversion_ok is False


def test_engine_margin_uses_gbp_usd_cross_from_quotes():
    events = [
        _qe("2026-10-05T12:00:00Z", "EURGBP", 0.8500, 0.8502, 1),
        _qe("2026-10-05T12:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
    ]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0, account_currency="USD"),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        starting_balance=10_000.0,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="eg",
            idempotency_key="eg",
            session_id="s",
            symbol="EURGBP",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="eg1",
        )
    )
    s = eng.risk.summary()
    assert s["max_used_margin"] > 0
    assert s["conversion_coverage"] in {"CONVERSION_OK", "CONVERSION_PENDING"}
    # notional GBP = 0.1*100000*0.85 = 8500; *1.25 ≈ 10625 USD; *0.002 ≈ 21.25
    assert s["max_used_margin"] == pytest.approx(21.25, rel=1e-3)


def test_engine_margin_unavailable_without_cross_blocks_coverage():
    events = [_qe("2026-10-05T12:00:00Z", "EURGBP", 0.85, 0.8502, 1)]
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
        starting_balance=10_000.0,
    )
    eng.submit_intent(
        OrderIntent(
            event_id="eg",
            idempotency_key="eg",
            session_id="s",
            symbol="EURGBP",
            event_type=IntentType.OPEN,
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            position_id="eg1",
        )
    )
    s = eng.risk.summary()
    # used margin must not invent conversion — either 0 open contribution with incomplete flag
    assert s["conversion_coverage"] == "CONVERSION_UNAVAILABLE" or s["margin_coverage"] == (
        "MARGIN_CONVERSION_INCOMPLETE"
    )


# --- Directional stress / no monotonic portfolio claim ----------------------


def test_higher_gamma_worsens_executable_sides():
    raw = _qe("2026-10-05T12:00:00Z", "EURUSD", 1.1000, 1.1002, 1)
    mid = (raw.bid + raw.ask) / 2
    w = widen_quote(raw, 2.0)
    assert w.bid < raw.bid and w.ask > raw.ask
    assert abs((w.bid + w.ask) / 2 - mid) < 1e-12


def test_buy_slippage_never_improves():
    from deborex.stress import adverse_slippage_delta, apply_adverse_price

    d = adverse_slippage_delta(side=Side.BUY, stressed_full_spread=0.0002, spreads_fraction=0.5)
    assert d > 0
    assert apply_adverse_price(Side.BUY, 1.1, d) > 1.1
    d2 = adverse_slippage_delta(side=Side.SELL, stressed_full_spread=0.0002, spreads_fraction=0.5)
    assert d2 < 0
    assert apply_adverse_price(Side.SELL, 1.1, d2) < 1.1


def test_exit_delay_never_before_configured_events():
    events = [
        _qe("2026-10-05T12:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-10-05T12:00:01Z", "EURUSD", 1.0988, 1.0990, 2),  # trigger
        _qe("2026-10-05T12:00:02Z", "EURUSD", 1.0980, 1.0982, 3),  # fill if delay=1
    ]
    cfg = StressConfig(
        near_stop=NearStopStress(enabled=False),
        delay=DelayStress(stop_exit_quote_events=1),
    )
    eng = BrokerEngine(
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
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
            event_time="2026-10-05T12:00:00Z",
            side=Side.BUY,
            requested_quantity=0.1,
            stop_loss=1.0990,
            position_id="p",
        )
    )
    eng.advance_to("2026-10-05T12:00:01.5Z")
    assert "p" in eng.positions
    eng.advance_to("2026-10-05T12:00:03Z")
    assert eng.trades[0].close_time.startswith("2026-10-05T12:00:02")


def test_financing_incomplete_blocks_robust_pass_in_suite():
    events = [
        _qe("2026-10-05T12:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-10-05T12:00:01Z", "EURUSD", 1.1010, 1.1012, 2),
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
            take_profit=1.1009,
            position_id="p",
        )
    ]
    results = []
    for spec in default_scenario_suite(["mild"]):
        results.append(
            run_scenario(
                name=spec.name,
                adversity_mode=spec.adversity_mode,
                stress=spec.stress,
                profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
                market=MarketDataService(cache_root="."),
                quotes=_qp(events),
                intents=intents,
                starting_balance=1000.0,
                execution_mode=ExecutionMode.QUOTE_REPLAY.value,
                session_id="acc",
                advance_to="2026-10-05T12:00:02Z",
            )
        )
    cmp = compare_scenarios(results)
    assert cmp["verdict"] == "INCOMPLETE_EVIDENCE"
