"""Synthetic portfolio-interaction invariants. Not a strategy backtest."""
from __future__ import annotations

import math

import pandas as pd
import pytest

from deborex.instruments import get_instrument
from deborex.portfolio_fixture import (
    FixtureParams,
    RESULT_FINGERPRINT_SCHEMA,
    assert_result_identity_matches_classification,
    build_tier,
    chronology_ok,
    generate_intents,
    generate_quotes,
    ledger_hash,
    load_quotes,
    log_strength,
    pair_mid,
    replay,
    result_fingerprint,
    result_identity,
    summarize_engine,
)
from deborex.comparison import fingerprint_account, fingerprint_instruments, fingerprint_intents, fingerprint_quotes
from deborex.stress import stress_preset
from deborex.profile import BrokerProfile, default_icmarkets_demo_profile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    DelayStress,
    NearStopStress,
    SlippageStress,
    StressConfig,
)


def _qe(ts, symbol, bid, ask, seq):
    return QuoteEvent(
        timestamp=pd.Timestamp(ts),
        symbol=symbol,
        bid=bid,
        ask=ask,
        source_id="synthetic_portfolio_test",
        sequence=seq,
        observed=False,
    )


def _intent(eid, ts, symbol, side=Side.BUY, qty=0.1, sl=None, pid=None):
    return OrderIntent(
        event_id=eid,
        idempotency_key=eid,
        session_id="pi",
        symbol=symbol,
        event_type=IntentType.OPEN,
        event_time=ts,
        side=side,
        requested_quantity=qty,
        stop_loss=sl,
        position_id=pid or eid,
        metadata={"synthetic": True},
    )


def test_workload_intent_times_are_nondecreasing():
    for tier in ("small", "medium", "large"):
        built = build_tier(tier)
        times = [pd.Timestamp(item.event_time) for item in built["intents"]]
        assert times == sorted(times)
        assert built["n_quotes"] == {"small": 1000, "medium": 5000, "large": 10000}[tier]


def test_cross_mids_are_internally_consistent():
    params = FixtureParams()
    step = 25
    eurusd = pair_mid("EURUSD", step, params)
    usdjpy = pair_mid("USDJPY", step, params)
    eurjpy = pair_mid("EURJPY", step, params)
    assert eurjpy == pytest.approx(eurusd * usdjpy, rel=1e-12)
    eurgbp = pair_mid("EURGBP", step, params)
    gbpusd = pair_mid("GBPUSD", step, params)
    assert eurusd == pytest.approx(eurgbp * gbpusd, rel=1e-12)


def test_small_slice_is_chronological_and_repeatable():
    params = FixtureParams()
    symbols = ["EURUSD", "GBPUSD", "USDJPY", "EURGBP"]
    quotes = generate_quotes(symbols, 80, params)
    intents = generate_intents(symbols, 12, quotes, params)
    profile = BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero")
    a = replay(quotes, intents, profile=profile, occupancy="one_open_position_per_symbol_at_fill")
    b = replay(quotes, intents, profile=profile, occupancy="one_open_position_per_symbol_at_fill")
    assert summarize_engine(a)["chronology_ok"] is True
    assert ledger_hash(a) == ledger_hash(b)
    assert a.stress_diagnostics["financing_coverage"] == "FINANCING_COVERAGE_INCOMPLETE"
    times = [pd.Timestamp(e.event_time) for e in a.events]
    assert times == sorted(times)


def test_grouped_and_interleaved_quotes_match():
    params = FixtureParams()
    symbols = ["EURUSD", "USDJPY"]
    grouped = generate_quotes(symbols, 40, params)
    interleaved = sorted(grouped, key=lambda q: (q.timestamp, q.symbol, q.sequence or 0))
    # grouped generator already emits symbol-major within a step; shuffle order of the list
    reversed_groups = list(reversed(grouped))
    intents = generate_intents(symbols, 6, grouped, params)
    profile = BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero")
    a = replay(reversed_groups, intents, profile=profile)
    b = replay(interleaved, intents, profile=profile)
    assert ledger_hash(a) == ledger_hash(b)
    assert pytest.approx(a.balance) == b.balance


def test_equity_identity_and_usd_margin_sum():
    quotes = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1004, 1.1006, 2),
    ]
    intents = [_intent("a", "2026-11-03T10:00:00Z", "EURUSD", qty=0.10, sl=1.0, pid="a")]
    eng = replay(quotes, intents, profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"))
    risk = eng.risk.summary()
    assert risk["ending_equity"] == pytest.approx(risk["ending_balance"] + risk["ending_floating_pnl"])
    # Long mark is bid 1.1004. Notional = 0.1 * 100000 * 1.1004. Margin = notional * 0.002.
    spec = get_instrument("EURUSD")
    expected_margin = 0.10 * spec.contract_size * 1.1004 * spec.margin_rate
    assert risk["max_used_margin"] == pytest.approx(expected_margin, rel=1e-6)


def test_missing_conversion_is_incomplete_not_a_successful_zero_margin():
    quotes = [
        _qe("2026-11-03T10:00:00Z", "EURGBP", 0.8500, 0.8502, 1),
        _qe("2026-11-03T10:00:01Z", "EURGBP", 0.8501, 0.8503, 2),
    ]
    intents = [_intent("e", "2026-11-03T10:00:00Z", "EURGBP", qty=0.10, sl=0.80, pid="e")]
    eng = replay(quotes, intents, profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"))
    assert eng.risk.conversion_coverage == "CONVERSION_UNAVAILABLE"
    assert eng.risk.margin_coverage == "MARGIN_CONVERSION_INCOMPLETE"
    # Position contribution is null. The aggregate accumulator therefore has no
    # account-currency margin to add. A displayed 0 is not a measured margin.
    assert eng.risk.summary()["conversion_coverage"] == "CONVERSION_UNAVAILABLE"


def test_conversion_does_not_use_a_future_quote():
    quotes = [
        _qe("2026-11-03T10:00:00Z", "USDJPY", 150.000, 150.020, 1),
        _qe("2026-11-03T10:00:00Z", "EURJPY", 165.000, 165.020, 1),
        _qe("2026-11-03T10:00:05Z", "USDJPY", 200.000, 200.020, 2),
    ]
    intents = [_intent("j", "2026-11-03T10:00:00Z", "EURJPY", qty=0.10, sl=100.0, pid="j")]
    eng = replay(
        quotes,
        intents,
        profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
        advance_to="2026-11-03T10:00:01Z",
    )
    assert "j" in eng.positions
    assert all(pd.Timestamp(e.event_time) < pd.Timestamp("2026-11-03T10:00:05Z") for e in eng.events)
    # Conversion mid is the 10:00:00 USDJPY quote, not the 10:00:05 print.
    assert eng._conversion_mid("USDJPY", eng.clock) == pytest.approx((150.000 + 150.020) / 2.0)


def test_buy_stress_does_not_improve_entry_and_sell_is_symmetric():
    quotes = [_qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1)]
    stress = StressConfig(
        near_stop=NearStopStress(enabled=False),
        slippage=SlippageStress(entry_spreads=0.5),
        global_spread_multiplier=1.5,
    )
    normal_buy = replay(quotes, [_intent("b", "2026-11-03T10:00:00Z", "EURUSD", pid="b")], profile=BrokerProfile(commission_per_lot_per_side=0.0))
    stressed_buy = replay(
        quotes,
        [_intent("b", "2026-11-03T10:00:00Z", "EURUSD", pid="b")],
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        adversity=ADVERSITY_STRESSED,
        stress=stress,
    )
    normal_sell = replay(
        quotes,
        [_intent("s", "2026-11-03T10:00:00Z", "EURUSD", side=Side.SELL, pid="s")],
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
    )
    stressed_sell = replay(
        quotes,
        [_intent("s", "2026-11-03T10:00:00Z", "EURUSD", side=Side.SELL, pid="s")],
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        adversity=ADVERSITY_STRESSED,
        stress=stress,
    )
    buy_n = next(e for e in normal_buy.events if e.event_type.value == "fill").price
    buy_s = next(e for e in stressed_buy.events if e.event_type.value == "fill").price
    sell_n = next(e for e in normal_sell.events if e.event_type.value == "fill").price
    sell_s = next(e for e in stressed_sell.events if e.event_type.value == "fill").price
    assert buy_s >= buy_n
    assert sell_s <= sell_n


def test_occupancy_rechecked_at_fill_fifo():
    quotes = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1002, 1.1004, 3),
        _qe("2026-11-03T10:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
        _qe("2026-11-03T10:00:02Z", "GBPUSD", 1.2502, 1.2504, 2),
        _qe("2026-11-03T10:00:03Z", "GBPUSD", 1.2503, 1.2505, 3),
    ]
    stress = StressConfig(near_stop=NearStopStress(enabled=False), delay=DelayStress(entry_quote_events=1))
    intents = [
        _intent("a", "2026-11-03T10:00:00Z", "EURUSD", pid="a"),
        _intent("b", "2026-11-03T10:00:00Z", "EURUSD", pid="b"),
        _intent("g", "2026-11-03T10:00:00Z", "GBPUSD", pid="g"),
    ]
    eng = replay(
        quotes,
        intents,
        profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
        adversity=ADVERSITY_STRESSED,
        stress=stress,
        occupancy="one_open_position_per_symbol_at_fill",
    )
    assert "a" in eng.positions
    assert "b" not in eng.positions
    assert "g" in eng.positions
    assert any(e.reason_code == "symbol_already_occupied_at_fill" for e in eng.events)


def test_truncated_pending_is_not_fabricated_and_continuation_fills():
    quotes = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1001, 1.1003, 2),
    ]
    more = quotes + [_qe("2026-11-03T10:00:03Z", "EURUSD", 1.1002, 1.1004, 3)]
    stress = StressConfig(near_stop=NearStopStress(enabled=False), delay=DelayStress(entry_quote_events=1))
    intents = [_intent("p", "2026-11-03T10:00:00Z", "EURUSD", pid="p")]
    # Consume the t0 quote before the intent by advancing via a prior no-op? replay submits
    # the first intent before any advance, so the 10:00:00 quote can still arm it.
    # Force consumption by using an earlier dummy intent time after a manual pattern:
    # intent at 10:00:02, and the orchestrator advances to 10:00:02 only if a prior intent exists.
    prior = [_intent("z", "2026-11-03T10:00:00Z", "GBPUSD", pid="z"), _intent("p", "2026-11-03T10:00:02Z", "EURUSD", pid="p")]
    quotes2 = [
        _qe("2026-11-03T10:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
        _qe("2026-11-03T10:00:01Z", "GBPUSD", 1.2501, 1.2503, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:04Z", "EURUSD", 1.1001, 1.1003, 2),
    ]
    held = replay(
        quotes2,
        prior,
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        adversity=ADVERSITY_STRESSED,
        stress=stress,
        advance_to="2026-11-03T10:00:04Z",
    )
    assert "p" not in held.positions
    pending = held.pending_entry_snapshots()
    assert any(row["position_id"] == "p" and row["armed"] and row["remaining_quote_events"] == 1 for row in pending)
    continued = replay(
        quotes2 + [_qe("2026-11-03T10:00:05Z", "EURUSD", 1.1002, 1.1004, 3)],
        prior,
        profile=BrokerProfile(commission_per_lot_per_side=0.0),
        adversity=ADVERSITY_STRESSED,
        stress=stress,
        advance_to="2026-11-03T10:00:06Z",
    )
    assert "p" in continued.positions


def test_profile_commission_once_per_side_and_financing_incomplete():
    quotes = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.0900, 1.0902, 2),
    ]
    eng = replay(
        quotes,
        [_intent("c", "2026-11-03T10:00:00Z", "EURUSD", qty=0.10, sl=1.0990, pid="c")],
        profile=default_icmarkets_demo_profile(),
    )
    fills = [e for e in eng.events if e.event_type.value == "fill"]
    closes = [e for e in eng.events if (e.metadata or {}).get("accounting_effect") == "position_close"]
    assert len(fills) == 1 and fills[0].commission == pytest.approx(-0.35)
    assert len(closes) == 1 and closes[0].commission == pytest.approx(-0.35)
    assert eng.stress_diagnostics["financing_coverage"] == "FINANCING_COVERAGE_INCOMPLETE"
    reqs = [
        (e.metadata or {}).get("execution_request_id")
        for e in eng.events
        if (e.metadata or {}).get("accounting_effect") == "position_close"
    ]
    assert len(reqs) == len(set(reqs))


def test_unrelated_symbol_quotes_do_not_change_fill():
    base = [_qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1)]
    extra = base + [_qe("2026-11-03T10:00:00Z", "GBPUSD", 1.2500, 1.2502, 1)]
    intents = [_intent("e", "2026-11-03T10:00:00Z", "EURUSD", pid="e")]
    profile = BrokerProfile(commission_per_lot_per_side=0.0)
    a = replay(base, intents, profile=profile)
    b = replay(extra, intents, profile=profile)
    pa = next(e.price for e in a.events if e.event_type.value == "fill")
    pb = next(e.price for e in b.events if e.event_type.value == "fill")
    assert pa == pb


def test_between_quote_intent_does_not_fill_ahead_of_later_intent():
    """Smallest reproducer: a fill must not be stamped after an intent still in the queue.

    Before the deferral, the EURUSD intent at 10:00:00.500 filled on the 10:00:02
    quote inside submit_intent, and the GBPUSD intent at 10:00:01 was received
    afterwards. That was an engine ordering defect, not a price-formula defect.
    """
    quotes = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1010, 1.1012, 2),
        _qe("2026-11-03T10:00:01Z", "GBPUSD", 1.2500, 1.2502, 1),
    ]
    intents = [
        _intent("a", "2026-11-03T10:00:00.500Z", "EURUSD", pid="a"),
        _intent("b", "2026-11-03T10:00:01Z", "GBPUSD", pid="b"),
    ]
    eng = replay(quotes, intents, profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"))
    assert chronology_ok(eng)
    received = [e.event_time for e in eng.events if e.event_type.value == "intent_received"]
    assert received == ["2026-11-03T10:00:00.500000Z", "2026-11-03T10:00:01Z"] or [
        pd.Timestamp(t) for t in received
    ] == [pd.Timestamp("2026-11-03T10:00:00.500Z"), pd.Timestamp("2026-11-03T10:00:01Z")]
    fill_a = next(e for e in eng.events if e.position_id == "a" and e.event_type.value == "fill")
    recv_b = next(e for e in eng.events if e.event_type.value == "intent_received" and e.symbol == "GBPUSD")
    assert eng.events.index(recv_b) < eng.events.index(fill_a)
    assert pd.Timestamp(fill_a.event_time) == pd.Timestamp("2026-11-03T10:00:02Z")
    assert fill_a.price == pytest.approx(1.1012)
    assert "a" in eng.positions and "b" in eng.positions


def test_stop_cluster_one_accounting_effect_each():
    quotes = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.0900, 1.0902, 2),
        _qe("2026-11-03T10:00:01Z", "GBPUSD", 1.2400, 1.2402, 2),
    ]
    intents = [
        _intent("eu", "2026-11-03T10:00:00Z", "EURUSD", sl=1.0990, pid="eu"),
        _intent("gu", "2026-11-03T10:00:00Z", "GBPUSD", sl=1.2490, pid="gu"),
    ]
    eng = replay(quotes, intents, profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"))
    closes = [e for e in eng.events if (e.metadata or {}).get("accounting_effect") == "position_close"]
    assert {e.position_id for e in closes} == {"eu", "gu"}
    assert len(closes) == 2
    assert eng.positions == {}


def test_triangular_mids_and_quote_shape_are_deterministic():
    params = FixtureParams()
    for step in (0, 10, 40, 80, 120, 200):
        assert pair_mid("EURJPY", step, params) == pytest.approx(
            pair_mid("EURUSD", step, params) * pair_mid("USDJPY", step, params), rel=1e-12, abs=1e-9
        )
        assert pair_mid("GBPJPY", step, params) == pytest.approx(
            pair_mid("GBPUSD", step, params) * pair_mid("USDJPY", step, params), rel=1e-12, abs=1e-9
        )
        assert pair_mid("EURUSD", step, params) == pytest.approx(
            pair_mid("EURGBP", step, params) * pair_mid("GBPUSD", step, params), rel=1e-12, abs=1e-9
        )
        # Reciprocal orientation from the shared log-strength model.
        # The fixture emits EURUSD, not USDEUR, so this checks the model identity.
        assert 1.0 / pair_mid("EURUSD", step, params) == pytest.approx(
            math.exp(log_strength("USD", step, params) - log_strength("EUR", step, params)),
            rel=1e-12,
            abs=1e-12,
        )
        assert 1.0 / pair_mid("USDJPY", step, params) == pytest.approx(
            math.exp(log_strength("JPY", step, params) - log_strength("USD", step, params)),
            rel=1e-12,
            abs=1e-12,
        )
    first = build_tier("small")
    second = build_tier("small")
    assert [(q.symbol, str(q.timestamp), q.bid, q.ask, q.sequence) for q in first["quotes"]] == [
        (q.symbol, str(q.timestamp), q.bid, q.ask, q.sequence) for q in second["quotes"]
    ]
    for quote in first["quotes"]:
        assert quote.bid < quote.ask
        assert quote.ask - quote.bid > 0
        assert quote.bid <= quote.mid <= quote.ask


def _fingerprints(eng, quotes, intents, role, path, *, account=None, instruments=None, stress_hash="normal"):
    return result_fingerprint(
        eng,
        intent_fingerprint=fingerprint_intents(intents),
        quote_fingerprint=fingerprint_quotes(load_quotes(quotes)),
        instrument_fingerprint=instruments or fingerprint_instruments([item.symbol for item in intents]),
        account_fingerprint=account or fingerprint_account(100_000.0, "default"),
        stress_config_hash=stress_hash,
        scenario_role=role,
        execution_path=path,
    )


def test_result_fingerprint_is_not_just_the_ledger_hash():
    missing_quotes = [
        _qe("2026-11-03T12:00:00Z", "EURGBP", 0.8500, 0.8502, 1),
        _qe("2026-11-03T12:00:01Z", "EURGBP", 0.8501, 0.8503, 2),
    ]
    stale_quotes = [
        _qe("2026-11-03T12:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
        _qe("2026-11-03T12:00:00Z", "EURGBP", 0.8500, 0.8502, 1),
        _qe("2026-11-03T12:00:30Z", "EURGBP", 0.8510, 0.8512, 2),
        _qe("2026-11-03T13:00:00Z", "GBPUSD", 1.4000, 1.4002, 2),
    ]
    missing_intents = [_intent("eg", "2026-11-03T12:00:00Z", "EURGBP", sl=0.80)]
    stale_intents = [_intent("eg", "2026-11-03T12:00:00Z", "EURGBP", sl=0.50)]
    profile = BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero")
    missing = replay(missing_quotes, missing_intents, profile=profile, advance_to="2026-11-03T12:00:31Z")
    stale = replay(stale_quotes, stale_intents, profile=profile, advance_to="2026-11-03T12:00:31Z")
    missing_fp = _fingerprints(missing, missing_quotes, missing_intents, "candidate_execution_scenario", "conversion_missing")
    stale_fp = _fingerprints(stale, stale_quotes, stale_intents, "candidate_execution_scenario", "conversion_stale_causal")
    assert missing_fp != stale_fp
    assert missing.risk.conversion_coverage != stale.risk.conversion_coverage
    repeated = _fingerprints(missing, missing_quotes, missing_intents, "candidate_execution_scenario", "conversion_missing")
    assert repeated == missing_fp
    alias_fp = _fingerprints(missing, missing_quotes, missing_intents, "compatibility_alias", "conversion_missing")
    assert alias_fp != missing_fp
    assert ledger_hash(missing) == ledger_hash(stale)
    assert missing_fp != stale_fp
    identity = result_identity(
        missing,
        intent_fingerprint=fingerprint_intents(missing_intents),
        quote_fingerprint=fingerprint_quotes(load_quotes(missing_quotes)),
        instrument_fingerprint=fingerprint_instruments(["EURGBP"]),
        account_fingerprint=fingerprint_account(100_000.0, "default"),
        stress_config_hash="normal",
        scenario_role="candidate_execution_scenario",
        execution_path="conversion_missing",
    )
    assert identity["schema"] == RESULT_FINGERPRINT_SCHEMA
    assert_result_identity_matches_classification(identity)
    for key in (
        "commission_charged_on_balance",
        "commission_on_closed_trades",
        "financing_total",
        "commission_coverage",
        "financing_coverage",
        "ledger_hash",
        "closed_trades",
        "profit_factor",
        "max_gross_exposure",
        "n_stop_triggers",
        "n_delayed_exits_filled",
        "open_position_ids",
    ):
        assert key in identity
    # Input identity changes must move the complete fingerprint even when the engine result is reused.
    assert (
        _fingerprints(
            missing,
            missing_quotes,
            missing_intents,
            "candidate_execution_scenario",
            "conversion_missing",
            account=fingerprint_account(50_000.0, "default"),
        )
        != missing_fp
    )
    assert (
        _fingerprints(
            missing,
            missing_quotes,
            missing_intents,
            "candidate_execution_scenario",
            "conversion_missing",
            instruments=fingerprint_instruments(["EURUSD"]),
        )
        != missing_fp
    )
    assert (
        _fingerprints(
            missing,
            missing_quotes,
            missing_intents,
            "candidate_execution_scenario",
            "conversion_missing",
            stress_hash=stress_preset("moderate").config_hash(),
        )
        != missing_fp
    )
    other_profile = BrokerProfile(
        profile_id="audit_profile_other",
        profile_version="9.9.9",
        commission_per_lot_per_side=0.0,
        swap_model="zero",
    )
    other = replay(missing_quotes, missing_intents, profile=other_profile, advance_to="2026-11-03T12:00:31Z")
    assert ledger_hash(other) == ledger_hash(missing)
    assert (
        _fingerprints(other, missing_quotes, missing_intents, "candidate_execution_scenario", "conversion_missing")
        != missing_fp
    )


def test_equity_breach_is_not_a_forced_liquidation():
    quotes = [
        _qe("2026-11-03T12:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T12:00:01Z", "EURUSD", 0.0100, 0.0102, 2),
        _qe("2026-11-03T12:00:02Z", "EURUSD", 0.0090, 0.0092, 3),
        _qe("2026-11-03T12:00:03Z", "EURUSD", 0.0080, 0.0082, 4),
    ]
    eng = replay(
        quotes,
        [_intent("w", "2026-11-03T12:00:00Z", "EURUSD", qty=1.0)],
        profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
    )
    eng.advance_to("2026-11-03T12:00:04Z")
    summary = eng.risk.summary()
    assert summary["equity_breach_detected"] is True
    assert summary["equity_breach_count"] == 1
    assert summary["broker_margin_call"] == "NOT_MODELED"
    assert summary["forced_liquidation"] == "NOT_MODELED"
    assert summary["liquidation_events_deprecated"] is True
    assert len(summary["liquidation_events"]) == 1
    assert summary["liquidation_events"][0]["position_closed"] is False
    assert "w" in eng.positions
    assert not any(e.event_type.value == "stop_out" for e in eng.events)
    closes = [e for e in eng.events if (e.metadata or {}).get("accounting_effect") == "position_close"]
    assert closes == []
    eng.record_portfolio_state(eng.clock, reason="repeat_snapshot")
    eng.record_portfolio_state(eng.clock, reason="repeat_snapshot_2")
    assert eng.risk.summary()["equity_breach_count"] == 1
