"""Deterministic synthetic multi-currency portfolio fixtures.

Prices are formula-generated. They are not historical observations and not
broker quotes. Scale anchors exist only to keep crosses internally consistent.

    pair_mid(BASE/QUOTE, t) = exp(log_strength(BASE, t) - log_strength(QUOTE, t))

Bid/ask are placed around that mid with an explicit synthetic full spread.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.instruments import get_instrument
from deborex.marketdata import MarketDataService
from deborex.profile import BrokerProfile
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.stress import ADVERSITY_NORMAL, StressConfig

# Synthetic scale anchors vs USD. Not market observations.
SYNTHETIC_USD_LEVEL = {
    "EUR": 1.10,
    "GBP": 1.25,
    "AUD": 0.70,
    "NZD": 0.60,
    "JPY": 150.0,  # USDJPY
    "CAD": 1.30,  # USDCAD
    "CHF": 0.90,  # USDCHF
}

SYMBOLS_8 = [
    "EURUSD",
    "GBPUSD",
    "USDJPY",
    "EURGBP",
    "AUDUSD",
    "USDCAD",
    "EURJPY",
    "USDCHF",
]
SYMBOLS_12 = SYMBOLS_8 + ["GBPJPY", "AUDJPY", "NZDUSD", "GBPCHF"]
SYMBOLS_20 = SYMBOLS_12 + [
    "EURCAD",
    "EURAUD",
    "GBPAUD",
    "AUDCAD",
    "NZDJPY",
    "CADJPY",
    "CHFJPY",
    "EURCHF",
]
CONVERSION_LEGS = {"EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDJPY", "USDCAD", "USDCHF"}

TIERS = {
    "small": {"symbols": SYMBOLS_8, "n_intents": 100, "n_quotes": 1000},
    "medium": {"symbols": SYMBOLS_12, "n_intents": 500, "n_quotes": 5000},
    "large": {"symbols": SYMBOLS_20, "n_intents": 1000, "n_quotes": 10000},
}

ORIGIN = pd.Timestamp("2026-11-03T00:00:00Z")


def _anchor(ccy: str) -> float:
    if ccy == "USD":
        return 0.0
    level = SYNTHETIC_USD_LEVEL[ccy]
    if ccy in {"JPY", "CAD", "CHF"}:
        return -math.log(level)
    return math.log(level)


def _coeff(ccy: str, salt: str, scale: float) -> float:
    digest = hashlib.sha256(f"{ccy}:{salt}".encode("utf-8")).hexdigest()
    unit = (int(digest[:8], 16) % 1000) / 999.0  # 0..1
    return (unit - 0.5) * 2.0 * scale


@dataclass
class FixtureParams:
    label: str = "synthetic_portfolio_v1"
    trend_scale: float = 0.004
    mr_scale: float = 0.003
    mr_period: int = 40
    vol_scale: float = 0.008
    vol_start: int = 60
    vol_end: int = 90
    shock_step: int = 120
    usd_shock: float = 0.01
    isolated_step: int = 80
    isolated_ccy: str = "EUR"
    isolated_log: float = -0.015
    sparse_modulus: int = 17
    non_jpy_full_spread: float = 0.00020
    jpy_full_spread: float = 0.020
    synthetic: bool = True
    historical_prices_used: bool = False

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "formula": "pair_mid=exp(log_strength(base)-log_strength(quote))",
            "synthetic_usd_level_anchors": dict(SYNTHETIC_USD_LEVEL),
            "anchor_note": "synthetic_scale_parameters_not_market_observations",
            "trend_scale": self.trend_scale,
            "mr_scale": self.mr_scale,
            "mr_period": self.mr_period,
            "vol_scale": self.vol_scale,
            "vol_window_steps": [self.vol_start, self.vol_end],
            "shock_step": self.shock_step,
            "usd_shock_log": self.usd_shock,
            "isolated": {
                "step": self.isolated_step,
                "currency": self.isolated_ccy,
                "log_jump": self.isolated_log,
            },
            "spreads": {
                "non_jpy_full": self.non_jpy_full_spread,
                "jpy_full": self.jpy_full_spread,
                "note": "synthetic_spread_assumption_not_a_broker_schedule",
            },
            "sparse_modulus": self.sparse_modulus,
            "historical_prices_used": self.historical_prices_used,
            "rng_seed": None,
            "intent_timing": (
                "Intents are placed on quote timestamps. Every 7th intent is moved "
                "500ms later only when that still leaves the series nondecreasing."
            ),
        }


def log_strength(ccy: str, step: int, params: FixtureParams) -> float:
    value = _anchor(ccy)
    value += _coeff(ccy, "trend", params.trend_scale) * (step / 200.0)
    value += _coeff(ccy, "mr", params.mr_scale) * math.sin(2.0 * math.pi * step / params.mr_period)
    if params.vol_start <= step <= params.vol_end:
        value += _coeff(ccy, "vol", params.vol_scale) * math.sin(2.0 * math.pi * step / 7.0)
    if ccy == "USD" and step >= params.shock_step:
        value += params.usd_shock
    if ccy == params.isolated_ccy and step >= params.isolated_step:
        value += params.isolated_log
    return value


def pair_mid(symbol: str, step: int, params: FixtureParams) -> float:
    spec = get_instrument(symbol)
    return math.exp(log_strength(spec.base, step, params) - log_strength(spec.quote, step, params))


def full_spread(symbol: str, params: FixtureParams) -> float:
    spec = get_instrument(symbol)
    if "JPY" in (spec.base, spec.quote):
        return params.jpy_full_spread
    return params.non_jpy_full_spread


def _emit_symbol(symbol: str, step: int, params: FixtureParams) -> bool:
    if symbol in CONVERSION_LEGS:
        return True
    return (step % params.sparse_modulus) != (sum(ord(c) for c in symbol) % params.sparse_modulus)


def generate_quotes(
    symbols: list[str],
    n_quotes: int,
    params: Optional[FixtureParams] = None,
    *,
    source_id: str = "synthetic_portfolio_fixture",
) -> list[QuoteEvent]:
    params = params or FixtureParams()
    events: list[QuoteEvent] = []
    step = 0
    seq = {s: 0 for s in symbols}
    while len(events) < n_quotes:
        ts = ORIGIN + pd.Timedelta(seconds=step)
        for symbol in symbols:
            if len(events) >= n_quotes:
                break
            if not _emit_symbol(symbol, step, params):
                continue
            mid = pair_mid(symbol, step, params)
            half = full_spread(symbol, params) / 2.0
            spec = get_instrument(symbol)
            from deborex.instruments import round_to_tick

            bid = round_to_tick(mid - half, spec)
            ask = round_to_tick(mid + half, spec)
            if ask <= bid:
                ask = round_to_tick(bid + spec.tick_size, spec)
            seq[symbol] += 1
            events.append(
                QuoteEvent(
                    timestamp=ts,
                    symbol=symbol,
                    bid=bid,
                    ask=ask,
                    source_id=source_id,
                    sequence=seq[symbol],
                    observed=False,
                    quality_flag="ok",
                    dataset_version="synthetic_portfolio_v1",
                    dataset_hash="synthetic_not_historical",
                )
            )
        step += 1
        if step > n_quotes * 5:
            raise RuntimeError("quote generator failed to reach n_quotes")
    return events


def _iso(ts: pd.Timestamp) -> str:
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    return t.isoformat().replace("+00:00", "Z")


def generate_intents(
    symbols: list[str],
    n_intents: int,
    quotes: list[QuoteEvent],
    params: Optional[FixtureParams] = None,
    *,
    session_id: str = "synthetic_portfolio",
) -> list[OrderIntent]:
    """External synthetic intents. Not strategy signals."""
    params = params or FixtureParams()
    times = sorted({q.timestamp for q in quotes})
    if len(times) < 3:
        raise ValueError("need at least 3 quote timestamps to place intents")
    # Keep intents inside the quote span, leaving a tail of quotes after the last intent.
    usable = times[: max(2, len(times) - 2)]
    intents: list[OrderIntent] = []
    previous: Optional[pd.Timestamp] = None
    for i in range(n_intents):
        symbol = symbols[i % len(symbols)]
        slot = usable[min(len(usable) - 1, int(i * len(usable) / n_intents))]
        when = slot
        if i % 7 == 0 and i > 0:
            when = slot + pd.Timedelta(milliseconds=500)
        # Several intents can share one quote timestamp. A +500ms offset must not
        # jump past the next submission, or the runner would advance past that intent.
        if previous is not None and when < previous:
            when = previous
        previous = when
        step = int((slot - ORIGIN).total_seconds())
        mid = pair_mid(symbol, step, params)
        spread = full_spread(symbol, params)
        side = Side.BUY if i % 2 == 0 else Side.SELL
        sl_mult = 0.5 if i % 11 == 0 else float(2 + (i % 6))
        tp_mult = float(3 + (i % 5))
        if side == Side.BUY:
            sl = mid - sl_mult * spread
            tp = mid + tp_mult * spread
        else:
            sl = mid + sl_mult * spread
            tp = mid - tp_mult * spread
        spec = get_instrument(symbol)
        from deborex.instruments import round_to_tick

        qty = round(0.01 * (1 + (i % 10)), 2)
        intents.append(
            OrderIntent(
                event_id=f"syn_i_{i:04d}",
                idempotency_key=f"syn_i_{i:04d}",
                session_id=session_id,
                symbol=symbol,
                event_type=IntentType.OPEN,
                event_time=_iso(when),
                side=side,
                requested_quantity=qty,
                stop_loss=round_to_tick(sl, spec),
                take_profit=round_to_tick(tp, spec),
                position_id=f"syn_pos_{i:04d}",
                client_order_id=f"syn_ord_{i:04d}",
                metadata={"synthetic": True, "generator": params.label, "not_a_strategy_signal": True},
            )
        )
    return intents


def load_quotes(events: list[QuoteEvent]) -> QuoteProvider:
    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp


def build_tier(tier: str, params: Optional[FixtureParams] = None) -> dict:
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier}")
    spec = TIERS[tier]
    params = params or FixtureParams()
    quotes = generate_quotes(list(spec["symbols"]), int(spec["n_quotes"]), params)
    intents = generate_intents(list(spec["symbols"]), int(spec["n_intents"]), quotes, params)
    return {
        "tier": tier,
        "symbols": list(spec["symbols"]),
        "n_quotes": len(quotes),
        "n_intents": len(intents),
        "quotes": quotes,
        "intents": intents,
        "params": params.to_dict(),
        "synthetic": True,
    }


def replay(
    quotes: list[QuoteEvent],
    intents: list[OrderIntent],
    *,
    profile: Optional[BrokerProfile] = None,
    adversity: str = ADVERSITY_NORMAL,
    stress: Optional[StressConfig] = None,
    occupancy: str = "one_open_position_per_symbol_at_fill",
    advance_to: Optional[str] = None,
    session_id: str = "synthetic_portfolio",
) -> BrokerEngine:
    """Same advance-then-submit order as run_scenario. Does not alter the engine."""
    profile = profile or BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero")
    eng = BrokerEngine(
        profile=profile,
        market=MarketDataService(cache_root="."),
        session_id=session_id,
        starting_balance=100_000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=load_quotes(quotes),
        adversity_mode=adversity,
        stress_config=stress,
        occupancy_policy=occupancy,
        defer_market_fills_after_eligibility=True,
    )
    for i, intent in enumerate(intents):
        if i > 0:
            eng.advance_to(intent.event_time)
        eng.submit_intent(intent)
    end = advance_to or _iso(max(q.timestamp for q in quotes) + pd.Timedelta(seconds=1))
    eng.advance_to(end)
    return eng


def ledger_rows(eng: BrokerEngine) -> list[tuple]:
    rows = []
    for e in eng.events:
        md = e.metadata or {}
        rows.append(
            (
                e.event_time,
                e.event_type.value,
                e.symbol,
                e.position_id,
                e.price,
                e.reason_code,
                md.get("global_sequence"),
                md.get("accounting_effect"),
            )
        )
    return rows


RESULT_FINGERPRINT_SCHEMA = "deborex_result_fingerprint_v2"
RESULT_FINGERPRINT_SCHEMA_V1 = "deborex_result_fingerprint_v1"
# V1 used format(x, ".12g"), which is deterministic but lossy for distinct binary64 values.
# V2 uses float.hex() so every finite binary64 value, including +0.0 and -0.0, is exact.
RESULT_FINGERPRINT_NUMERIC_ENCODING = "float.hex"
RESULT_FINGERPRINT_V1_NUMERIC_FORMAT = ".12g"


def _canonical_float_v1(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return format(value, RESULT_FINGERPRINT_V1_NUMERIC_FORMAT)


def _canonical_float(value: float) -> str:
    """Exact binary64 identity for finite floats; explicit tokens for non-finite."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    # float.hex() distinguishes +0.0 from -0.0 and every other binary64 value.
    return value.hex()


def _canonical_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return _canonical_float(value)
    if isinstance(value, dict):
        return {str(k): _canonical_value(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    return str(value)


# Principled identity over material inputs/outputs. Presentation-only or already-covered
# series are classified rather than silently omitted.
MATERIAL_RESULT_FIELD_CLASSIFICATION: dict[str, dict[str, str]] = {
    # Inputs / provenance
    "schema": {"class": "included", "reason": "fingerprint schema version"},
    "ledger_hash": {"class": "included", "reason": "event-ledger identity component"},
    "intent_fingerprint": {"class": "included", "reason": "input identity"},
    "quote_fingerprint": {"class": "included", "reason": "input identity"},
    "instrument_fingerprint": {"class": "included", "reason": "input identity"},
    "account_fingerprint": {"class": "included", "reason": "input identity"},
    "stress_config_hash": {"class": "included", "reason": "input identity"},
    "engine_version": {"class": "included", "reason": "engine identity"},
    "profile_id": {"class": "included", "reason": "profile identity"},
    "profile_version": {"class": "included", "reason": "profile identity"},
    "scenario_role": {"class": "included", "reason": "scenario-role identity"},
    "execution_path": {"class": "included", "reason": "execution-path identity"},
    "occupancy_policy": {"class": "included", "reason": "execution occupancy configuration"},
    # Valuation / PnL
    "starting_balance": {"class": "included", "reason": "account starting cash"},
    "ending_balance": {"class": "included", "reason": "ending realized cash"},
    "ending_equity": {"class": "included", "reason": "ending mark-to-market equity"},
    "realized_pnl": {"class": "included", "reason": "ending_balance - starting_balance"},
    "ending_floating_pnl": {"class": "included", "reason": "open mark-to-market PnL"},
    "closed_trades": {"class": "included", "reason": "closed trade count"},
    "profit_factor": {"class": "included", "reason": "trade-level economic screen metric"},
    # Drawdown / margin
    "max_drawdown_abs": {"class": "included", "reason": "equity drawdown absolute"},
    "max_drawdown_pct": {"class": "included", "reason": "equity drawdown percent"},
    "max_balance_drawdown_abs": {"class": "included", "reason": "balance drawdown absolute"},
    "max_balance_drawdown_pct": {"class": "included", "reason": "balance drawdown percent"},
    "max_used_margin": {"class": "included", "reason": "peak used margin"},
    "max_margin_utilization": {"class": "included", "reason": "peak margin utilization"},
    "min_margin_level_pct": {"class": "included", "reason": "minimum margin level"},
    "max_gross_exposure": {"class": "included", "reason": "peak gross exposure"},
    "max_open_positions": {"class": "included", "reason": "peak simultaneous positions"},
    # Coverage
    "conversion_coverage": {"class": "included", "reason": "FX conversion coverage state"},
    "margin_coverage": {"class": "included", "reason": "margin model coverage state"},
    "mark_coverage": {"class": "included", "reason": "mark/source coverage state"},
    "cost_attribution_coverage": {"class": "included", "reason": "cost attribution coverage"},
    "commission_coverage": {"class": "included", "reason": "commission coverage state"},
    "financing_coverage": {"class": "included", "reason": "financing coverage state"},
    # Costs
    "baseline_spread_cost_account": {"class": "included", "reason": "baseline spread attribution"},
    "incremental_stress_spread_cost_account": {"class": "included", "reason": "incremental stress spread attribution"},
    "slippage_cost_account": {"class": "included", "reason": "slippage attribution"},
    "quote_path_full_spread_widening_sum_price_units": {
        "class": "included",
        "reason": "quote-path full-spread widening diagnostic",
    },
    "commission_charged_on_balance": {"class": "included", "reason": "commission cash sum from events"},
    "commission_on_closed_trades": {"class": "included", "reason": "commission sum on closed trades"},
    "financing_total": {"class": "included", "reason": "financing/swap sum on closed trades"},
    # Positions / pending / breach
    "open_position_ids": {"class": "included", "reason": "sorted open position identities"},
    "pending_entries": {"class": "included", "reason": "pending entry count"},
    "pending_exits": {"class": "included", "reason": "pending exit count"},
    "unresolved_request_ids": {"class": "included", "reason": "unresolved execution identities"},
    "n_stop_triggers": {"class": "included", "reason": "stop-trigger count"},
    "n_delayed_exits_filled": {"class": "included", "reason": "delayed exit fill count"},
    "equity_breach_detected": {"class": "included", "reason": "nonpositive equity observed"},
    "equity_breach_count": {"class": "included", "reason": "equity-breach transition count"},
    "broker_margin_call": {"class": "included", "reason": "margin-call modeling status"},
    "forced_liquidation": {"class": "included", "reason": "forced-liquidation modeling status"},
    # Derived from included fields
    "net_profit": {
        "class": "derived",
        "reason": "ending_equity - starting_balance",
    },
    "open_positions_count": {
        "class": "derived",
        "reason": "len(open_position_ids)",
    },
    "wipeout_detected": {
        "class": "derived",
        "reason": "implied by equity_breach_detected / ending_equity <= 0",
    },
    # Intentionally excluded
    "name": {"class": "excluded", "reason": "scenario label; role/path identify the result; result_hash covers name"},
    "result_hash": {"class": "excluded", "reason": "includes scenario name; separate from complete result identity"},
    "economic_fingerprint": {"class": "excluded", "reason": "comparison helper over a subset of economic outputs"},
    "trades": {"class": "excluded", "reason": "full trade list; ledger_hash + closed_trades + PnL/costs cover material identity"},
    "cost_ledger": {"class": "excluded", "reason": "row-level attribution; aggregate cost fields are included"},
    "exit_lifecycle": {"class": "excluded", "reason": "row-level lifecycle; counts and ledger_hash cover material identity"},
    "equity_curve": {"class": "excluded", "reason": "full observation series; drawdown/margin peaks are included"},
    "liquidation_events": {
        "class": "excluded",
        "reason": "deprecated alias of equity-breach observations; counts and flags are included",
    },
    "pending_exit_snapshots": {
        "class": "excluded",
        "reason": "full pending-exit payloads; pending_exits count and unresolved ids are included",
    },
    "metric_coverage": {
        "class": "excluded",
        "reason": "presentation map; individual coverage fields are included",
    },
    "n_events": {"class": "excluded", "reason": "presentation count; event identity is ledger_hash"},
    "chronology_ok": {"class": "excluded", "reason": "derived check over ledger order; ledger_hash is included"},
    "synthetic": {"class": "excluded", "reason": "applicability label, not an economic output"},
    "applicability": {"class": "excluded", "reason": "reporting label, not an economic output"},
}


def material_result_field_classes() -> dict[str, str]:
    return {name: row["class"] for name, row in MATERIAL_RESULT_FIELD_CLASSIFICATION.items()}


def result_fingerprint(
    eng: BrokerEngine,
    *,
    intent_fingerprint: str,
    quote_fingerprint: str,
    instrument_fingerprint: str,
    account_fingerprint: str,
    stress_config_hash: str,
    scenario_role: str,
    execution_path: str,
) -> str:
    """Complete result identity. Distinct from ledger_hash.

    Two replays can share an event ledger and still differ in valuation,
    coverage, or scenario role. Those differences change this fingerprint.
    """
    identity = result_identity(
        eng,
        intent_fingerprint=intent_fingerprint,
        quote_fingerprint=quote_fingerprint,
        instrument_fingerprint=instrument_fingerprint,
        account_fingerprint=account_fingerprint,
        stress_config_hash=stress_config_hash,
        scenario_role=scenario_role,
        execution_path=execution_path,
    )
    blob = json.dumps(_canonical_value(identity), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _profit_factor_from_trades(trades) -> float:
    gains = sum(float(t.net_pnl) for t in trades if float(t.net_pnl) > 0)
    losses = sum(float(t.net_pnl) for t in trades if float(t.net_pnl) < 0)
    if losses == 0:
        return float("inf") if gains > 0 else 0.0
    return gains / abs(losses)


def result_identity(
    eng: BrokerEngine,
    *,
    intent_fingerprint: str,
    quote_fingerprint: str,
    instrument_fingerprint: str,
    account_fingerprint: str,
    stress_config_hash: str,
    scenario_role: str,
    execution_path: str,
) -> dict:
    """Canonical complete-result identity. Distinct from ledger_rows / ledger_hash."""
    summary = summarize_engine(eng)
    risk = eng.risk.summary()
    commission_on_closed = float(sum(float(t.commission) for t in eng.trades))
    financing_total = float(sum(float(t.swap) for t in eng.trades))
    commission_charged = float(sum(float(e.commission or 0.0) for e in eng.events))
    return {
        "schema": RESULT_FINGERPRINT_SCHEMA,
        "ledger_hash": summary["ledger_hash"],
        "intent_fingerprint": intent_fingerprint,
        "quote_fingerprint": quote_fingerprint,
        "instrument_fingerprint": instrument_fingerprint,
        "account_fingerprint": account_fingerprint,
        "stress_config_hash": stress_config_hash,
        "engine_version": __import__("deborex", fromlist=["ENGINE_VERSION"]).ENGINE_VERSION,
        "profile_id": eng.profile.profile_id,
        "profile_version": eng.profile.profile_version,
        "scenario_role": scenario_role,
        "execution_path": execution_path,
        "occupancy_policy": summary["occupancy_policy"],
        "starting_balance": summary["starting_balance"],
        "ending_balance": summary["ending_balance"],
        "ending_equity": summary["ending_equity"],
        "realized_pnl": summary["realized_pnl"],
        "ending_floating_pnl": summary["ending_floating_pnl"],
        "closed_trades": summary["closed_trades"],
        "profit_factor": _profit_factor_from_trades(eng.trades),
        "max_drawdown_abs": summary["max_drawdown_abs"],
        "max_drawdown_pct": summary["max_drawdown_pct"],
        "max_balance_drawdown_abs": summary["max_balance_drawdown_abs"],
        "max_balance_drawdown_pct": risk.get("max_balance_drawdown_pct"),
        "max_used_margin": summary["max_used_margin"],
        "max_margin_utilization": summary["max_margin_utilization"],
        "min_margin_level_pct": summary["min_margin_level_pct"],
        "max_gross_exposure": summary["max_gross_exposure"],
        "max_open_positions": summary["max_open_positions"],
        "conversion_coverage": summary["conversion_coverage"],
        "margin_coverage": summary["margin_coverage"],
        "mark_coverage": risk.get("mark_coverage"),
        "cost_attribution_coverage": eng.stress_diagnostics.get("cost_attribution_coverage"),
        "baseline_spread_cost_account": summary["baseline_spread_cost_account"],
        "incremental_stress_spread_cost_account": summary["incremental_stress_spread_cost_account"],
        "slippage_cost_account": summary["slippage_cost_account"],
        "quote_path_full_spread_widening_sum_price_units": summary["quote_path_widening"],
        "commission_coverage": summary["commission_coverage"],
        "commission_charged_on_balance": commission_charged,
        "commission_on_closed_trades": commission_on_closed,
        "financing_coverage": summary["financing_coverage"],
        "financing_total": financing_total,
        "open_position_ids": sorted(eng.positions),
        "pending_entries": summary["pending_entries"],
        "pending_exits": summary["pending_exits"],
        "unresolved_request_ids": summary["unresolved_request_ids"],
        "n_stop_triggers": summary["n_stop_triggers"],
        "n_delayed_exits_filled": summary["n_delayed_exits"],
        "equity_breach_detected": summary.get("equity_breach_detected"),
        "equity_breach_count": summary.get("equity_breach_count"),
        "broker_margin_call": summary.get("broker_margin_call"),
        "forced_liquidation": summary.get("forced_liquidation"),
    }


def assert_result_identity_matches_classification(identity: dict) -> None:
    """Fail when an included material field is missing or an unknown key appears."""
    included = {name for name, row in MATERIAL_RESULT_FIELD_CLASSIFICATION.items() if row["class"] == "included"}
    keys = set(identity)
    missing = sorted(included - keys)
    unexpected = sorted(keys - included)
    if missing or unexpected:
        raise AssertionError(f"result identity classification mismatch missing={missing} unexpected={unexpected}")


def ledger_hash(eng: BrokerEngine) -> str:
    blob = repr(ledger_rows(eng)).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def chronology_ok(eng: BrokerEngine) -> bool:
    times = [pd.Timestamp(e.event_time) for e in eng.events]
    return times == sorted(times)


def summarize_engine(eng: BrokerEngine) -> dict:
    risk = eng.risk.summary()
    exposure = eng.end_of_run_exposure()
    unresolved = exposure.get("unresolved_executions") or []
    return {
        "starting_balance": eng.starting_balance,
        "ending_balance": eng.balance,
        "ending_equity": risk.get("ending_equity"),
        "ending_floating_pnl": risk.get("ending_floating_pnl"),
        "realized_pnl": float(eng.balance) - float(eng.starting_balance),
        "closed_trades": len(eng.trades),
        "open_positions": len(eng.positions),
        "max_open_positions": risk.get("max_open_positions"),
        "max_drawdown_abs": risk.get("max_drawdown_abs"),
        "max_drawdown_pct": risk.get("max_drawdown_pct"),
        "max_balance_drawdown_abs": risk.get("max_balance_drawdown_abs"),
        "max_used_margin": risk.get("max_used_margin"),
        "max_margin_utilization": risk.get("max_margin_utilization"),
        "min_margin_level_pct": risk.get("min_margin_level_pct"),
        "max_gross_exposure": risk.get("max_gross_exposure"),
        "conversion_coverage": risk.get("conversion_coverage"),
        "margin_coverage": risk.get("margin_coverage"),
        "n_events": len(eng.events),
        "n_stop_triggers": eng.stress_diagnostics.get("n_stop_triggers"),
        "n_delayed_exits": eng.stress_diagnostics.get("n_delayed_stop_exits"),
        "pending_entries": exposure.get("n_pending_entries"),
        "pending_exits": exposure.get("n_pending_exits"),
        "unresolved_request_ids": [row.get("request_id") for row in unresolved],
        "commission_coverage": (eng.stress_diagnostics.get("commission_coverage") or {}).get("status"),
        "financing_coverage": eng.stress_diagnostics.get("financing_coverage"),
        "baseline_spread_cost_account": eng.stress_diagnostics.get("baseline_spread_cost_account"),
        "incremental_stress_spread_cost_account": eng.stress_diagnostics.get(
            "incremental_stress_spread_cost_account"
        ),
        "slippage_cost_account": eng.stress_diagnostics.get("slippage_cost_account"),
        "quote_path_widening": eng.stress_diagnostics.get("quote_path_full_spread_widening_sum_price_units"),
        "occupancy_policy": eng.occupancy_policy,
        "liquidation_events": risk.get("liquidation_events"),
        "liquidation_events_deprecated": risk.get("liquidation_events_deprecated"),
        "liquidation_events_note": risk.get("liquidation_events_note"),
        "equity_breach_detected": risk.get("equity_breach_detected"),
        "equity_breach_count": risk.get("equity_breach_count"),
        "broker_margin_call": risk.get("broker_margin_call"),
        "forced_liquidation": risk.get("forced_liquidation"),
        "ledger_hash": ledger_hash(eng),
        "chronology_ok": chronology_ok(eng),
        "synthetic": True,
        "applicability": "SYNTHETIC_NOT_STRATEGY_EVIDENCE",
    }
