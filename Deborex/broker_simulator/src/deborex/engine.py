"""Broker simulation engine — chronological, deterministic, strategy-agnostic."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Optional  # Any used by stress diagnostics / snapshots

import pandas as pd

from deborex import ENGINE_VERSION
from deborex.execution_modes import ExecutionMode
from deborex.instruments import get_instrument, normalize_symbol, round_to_tick
from deborex.marketdata import MarketDataService
from deborex.profile import BrokerProfile, commission_coverage_status
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.quote_scheduler import GlobalQuoteCursor
from deborex.schemas import (
    BrokerEvent,
    BrokerEventType,
    IntentType,
    OrderIntent,
    OrderType,
    Side,
)
from deborex.cost_attribution import (
    OCCUPANCY_ALLOW_MULTIPLE,
    OCCUPANCY_ONE_AT_FILL,
    attribute_fill_costs,
    validate_occupancy_policy,
)
from deborex.portfolio_risk import (
    MarkQuote,
    PortfolioRiskState,
    compute_position_floating_and_margin,
    observation_time,
)
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    PendingEntry,
    PendingExit,
    StopRef,
    StressConfig,
    adverse_slippage_delta,
    apply_adverse_price,
    compose_gamma,
    financing_coverage_status,
    validate_adversity_mode,
    validate_stress_for_execution_mode,
    widen_quote,
)
from deborex.timeutil import parse_ts, to_iso


def _eid(prefix: str = "ev") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


@dataclass
class Position:
    position_id: str
    symbol: str
    side: Side
    volume: float
    open_price: float
    open_time: pd.Timestamp
    sl: Optional[float] = None
    tp: Optional[float] = None
    client_order_id: Optional[str] = None
    correlation_id: Optional[str] = None
    comment: str = ""
    partial_entry_flagged: bool = False
    fill_evidence: str = ""  # observed_quote | bar_proxy_causal | bar_proxy_legacy | rule
    last_scanned_to: Optional[pd.Timestamp] = None
    financing_accrued: float = 0.0
    exit_pending: Optional[PendingExit] = None


@dataclass
class SimTrade:
    position_id: str
    symbol: str
    side: str
    volume: float
    open_time: str
    open_price: float
    close_time: str
    close_price: float
    sl: Optional[float]
    tp: Optional[float]
    exit_reason: str
    commission: float
    swap: float
    gross_pnl: float
    net_pnl: float
    ambiguity: Optional[str] = None


@dataclass
class BrokerEngine:
    profile: BrokerProfile
    market: MarketDataService
    session_id: str = "session"
    account_id: str = "default"
    starting_balance: float = 1000.0
    execution_mode: str = ""  # empty → profile.execution_mode
    quotes: Optional[QuoteProvider] = None
    # Adverse overlay (independent of ExecutionMode quote/bar selection).
    adversity_mode: str = ADVERSITY_NORMAL
    stress_config: Optional[StressConfig] = None
    # Execution occupancy policy (strategy-independent). Default preserves prior behavior.
    occupancy_policy: str = OCCUPANCY_ALLOW_MULTIPLE
    # When True, a market entry whose next quote is strictly after eligibility is
    # left pending until advance_to. Default False keeps the historical immediate
    # next-quote fill used by direct submit_intent callers.
    defer_market_fills_after_eligibility: bool = False

    balance: float = 0.0
    events: list[BrokerEvent] = field(default_factory=list)
    positions: dict[str, Position] = field(default_factory=dict)
    trades: list[SimTrade] = field(default_factory=list)
    seen_idempotency: set[str] = field(default_factory=set)
    _order_seq: int = 0
    clock: Optional[pd.Timestamp] = None
    stress_diagnostics: dict[str, Any] = field(default_factory=dict)
    risk: PortfolioRiskState = field(default_factory=PortfolioRiskState)
    # Last executable/mid marks per symbol for MTM (never mutates source quotes).
    _mark_cache: dict[str, MarkQuote] = field(default_factory=dict)
    pending_entries: dict[str, PendingEntry] = field(default_factory=dict)
    _symbol_quote_cursor: dict[str, pd.Timestamp] = field(default_factory=dict)
    _global_quote_cursor: Optional[pd.Timestamp] = None
    # Incremental merge state for this engine only. Never shared across replays.
    _quote_run_cursor: Optional[GlobalQuoteCursor] = None
    _entry_seq: int = 0
    _exit_req_seq: int = 0
    _global_event_seq: int = 0
    _symbol_event_seq: dict[str, int] = field(default_factory=dict)
    exit_lifecycle: list[dict[str, Any]] = field(default_factory=list)
    cost_ledger: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self):
        self.balance = float(self.starting_balance)
        if not self.execution_mode:
            self.execution_mode = self.profile.execution_mode or ExecutionMode.BAR_ONLY_CAUSAL.value
        self.execution_mode = str(self.execution_mode)
        self.adversity_mode = validate_adversity_mode(self.adversity_mode)
        if self.adversity_mode == ADVERSITY_NORMAL:
            # Stress parameters must never affect normal mode.
            self.stress_config = None
        elif self.stress_config is None:
            raise ValueError("adversity_mode=stressed requires stress_config")
        else:
            self.stress_config.validate()
            validate_stress_for_execution_mode(self.stress_config, self.execution_mode)
        self.occupancy_policy = validate_occupancy_policy(self.occupancy_policy)
        self.stress_diagnostics = {
            # Quote-path diagnostic: sum of full (bid+ask) spread widening over
            # processed execution quotes. Not the per-fill executable-side sum.
            "quote_path_full_spread_widening_sum_price_units": 0.0,
            "slippage_cost_proxy_sum_price_units": 0.0,
            "baseline_spread_cost_account": 0.0,
            "incremental_stress_spread_cost_account": 0.0,
            "slippage_cost_account": 0.0,
            "cost_attribution_coverage": "OK",
            "n_stop_triggers": 0,
            "n_delayed_stop_exits": 0,
            "n_gap_through_events": 0,
            "n_pending_unresolved": 0,
            "entry_delay_model": "async_pending_entry_same_symbol_quote_events",
            "same_timestamp_policy": (
                "quotes_at_T_processed_before_intents_at_T; "
                "intent_submitted_after_advance_to_T_cannot_arm_on_already_consumed_quote_at_T; "
                "next_eligible_quote_after_T_arms_pending_entry"
            ),
            "global_quote_order": "timestamp_asc_then_symbol_asc_then_sequence_asc",
            "occupancy_policy": self.occupancy_policy,
            "pending_entries": [],
            "commission_coverage": commission_coverage_status(self.profile),
            "financing_coverage": financing_coverage_status(
                swap_model=self.profile.swap_model,
                stress_multiplier=(
                    float(self.stress_config.financing.multiplier) if self.stress_config else 1.0
                ),
            ),
            "quote_event_phases": [
                "raw_quote_receipt_global_order",
                "compose_gamma_from_pre_event_stops_and_raw_bid_ask",
                "construct_one_execution_quote",
                "process_pending_exits",
                "advance_pending_entries_and_fill_when_due",
                "evaluate_sl_tp_on_execution_quote",
                "portfolio_risk_snapshot",
                "intents_at_T_submitted_by_orchestrator_after_advance_to_T",
            ],
        }
        self.risk = PortfolioRiskState()
        self._mark_cache = {}
        self.pending_entries = {}
        self._symbol_quote_cursor = {}
        self._global_quote_cursor = None
        self._entry_seq = 0
        self._exit_req_seq = 0
        self._global_event_seq = 0
        self._symbol_event_seq = {}
        self.exit_lifecycle = []
        self.cost_ledger = []
        self._last_slippage_price_units = 0.0
        self.risk.seed(when="session_start", starting_balance=self.starting_balance)

    def stressed(self) -> bool:
        return self.adversity_mode == ADVERSITY_STRESSED and self.stress_config is not None

    def pending_exit_snapshots(self) -> list[dict[str, Any]]:
        out = []
        for pos in self.positions.values():
            if pos.exit_pending is not None:
                d = pos.exit_pending.to_dict()
                d["position_id"] = pos.position_id
                d["symbol"] = pos.symbol
                d["volume"] = pos.volume
                d["side"] = pos.side.value
                out.append(d)
        return out

    def pending_entry_snapshots(self) -> list[dict[str, Any]]:
        rows = [pe.to_dict() for pe in self.pending_entries.values() if pe.status == "pending"]
        rows.sort(key=lambda r: int(r["submission_seq"]))
        return rows

    def end_of_run_exposure(self) -> dict[str, Any]:
        open_rows = []
        remaining_volume = 0.0
        for pos in self.positions.values():
            remaining_volume += float(pos.volume)
            open_rows.append(
                {
                    "position_id": pos.position_id,
                    "symbol": pos.symbol,
                    "side": pos.side.value,
                    "volume": pos.volume,
                    "open_price": pos.open_price,
                    "sl": pos.sl,
                    "tp": pos.tp,
                    "exit_pending": None
                    if pos.exit_pending is None
                    else pos.exit_pending.to_dict(),
                }
            )
        pending_exits = self.pending_exit_snapshots()
        pending_entries = self.pending_entry_snapshots()
        # Still-pending entries are unresolved exposures — never fabricate fills here.
        for row in pending_entries:
            row = dict(row)
            row["report_status"] = "unresolved_pending_entry"
        unresolved = pending_exits + pending_entries
        self.stress_diagnostics["pending_entries"] = list(pending_entries)
        self.stress_diagnostics["n_pending_unresolved"] = len(unresolved)
        return {
            "open_positions": open_rows,
            "n_open_positions": len(open_rows),
            "pending_entries": pending_entries,
            "pending_exits": pending_exits,
            "n_pending_exits": len(pending_exits),
            "n_pending_entries": len(pending_entries),
            "unresolved_executions": unresolved,
            "remaining_volume_lots": remaining_volume,
            "entry_delay_model": self.stress_diagnostics.get("entry_delay_model"),
            "occupancy_policy": self.occupancy_policy,
            "note": self._occupancy_note(),
        }

    def _occupancy_note(self) -> str:
        fifo = (
            "Competing pending entries on a symbol are filled FIFO by submission_seq. "
            "This is a configuration assumption, not evidenced IC Markets account mode. "
            "Strategy signal generation is outside Deborex and is not filtered by occupancy."
        )
        if self.occupancy_policy == OCCUPANCY_ONE_AT_FILL:
            return (
                "Occupancy policy one_open_position_per_symbol_at_fill: an intent may "
                "still become pending; at fill eligibility an already-open symbol is "
                "rejected with symbol_already_occupied_at_fill and no fill is fabricated. "
                + fifo
            )
        return (
            "Occupancy policy allow_multiple_positions_per_symbol: multiple open "
            "positions per symbol are allowed. " + fifo
        )

    def _update_mark_from_quote(self, q: QuoteEvent, *, source: str = "executable") -> None:
        sym = normalize_symbol(q.symbol)
        self._mark_cache[sym] = MarkQuote(bid=float(q.bid), ask=float(q.ask), source=source)

    def _update_mark_from_mid(self, symbol: str, mid: float) -> None:
        sym = normalize_symbol(symbol)
        # Unknown basis: treat mid as both sides only for valuation, not execution.
        self._mark_cache[sym] = MarkQuote(bid=float(mid), ask=float(mid), source="mid")

    def _portfolio_marks(self) -> tuple[float, float, float, bool]:
        """Aggregate floating PnL, used margin, gross exposure in account currency."""
        floating = 0.0
        used = 0.0
        gross = 0.0
        marks_ok = True
        when = self.clock
        any_conversion_fail = False
        for pos in self.positions.values():
            sym = normalize_symbol(pos.symbol)
            mark = self._mark_cache.get(sym)
            if mark is None:
                mid = self._mid_at(pos.symbol, when or pos.open_time)
                if mid is not None:
                    mark = MarkQuote(bid=float(mid), ask=float(mid), source="mid")
                    self._mark_cache[sym] = mark
            contrib = compute_position_floating_and_margin(
                symbol=pos.symbol,
                side=pos.side,
                volume=pos.volume,
                open_price=pos.open_price,
                mark=mark,
                quote_to_account=self._quote_to_account,
                when=when,
                account_currency=self.profile.account_currency,
            )
            if contrib.floating_pnl_account is not None:
                floating += contrib.floating_pnl_account
            if contrib.used_margin_account is not None:
                used += contrib.used_margin_account
            if contrib.gross_exposure_account is not None:
                gross += contrib.gross_exposure_account
            if not contrib.mark_ok:
                marks_ok = False
            if not contrib.conversion_ok:
                any_conversion_fail = True
                self.risk.conversion_missing_count += 1
            if not contrib.instrument_known:
                self.risk.margin_coverage = "MARGIN_PARTIAL_UNKNOWN_INSTRUMENTS"
            elif contrib.coverage == "MARGIN_CONVERSION_UNAVAILABLE":
                self.risk.margin_coverage = "MARGIN_CONVERSION_INCOMPLETE"
                self.risk.conversion_coverage = "CONVERSION_UNAVAILABLE"
        if not any_conversion_fail and self.risk.conversion_coverage == "CONVERSION_PENDING":
            self.risk.conversion_coverage = "CONVERSION_OK"
        return floating, used, gross, marks_ok

    def record_portfolio_state(self, when, *, reason: str) -> None:
        floating, used, gross, marks_ok = self._portfolio_marks()
        self.risk.record(
            when=observation_time(when),
            balance=float(self.balance),
            floating_pnl=floating,
            used_margin=used,
            gross_exposure=gross,
            n_open=len(self.positions),
            reason=reason,
            marks_complete=marks_ok,
        )

    def _stop_refs_for_symbol(self, symbol: str) -> list[StopRef]:
        """Active stops known before processing the current quote event."""
        sym = normalize_symbol(symbol)
        return [
            StopRef(side=p.side, active_sl=p.sl)
            for p in self.positions.values()
            if normalize_symbol(p.symbol) == sym
        ]

    def _execution_quote(self, raw: QuoteEvent) -> tuple[QuoteEvent, dict[str, Any]]:
        """Map immutable raw quote → execution quote. Identity in normal mode.

        Near-stop gamma uses raw bid/ask + pre-event stop refs (no recursive widen).
        One coherent quote per symbol/event for all positions on that symbol.
        """
        if not self.stressed():
            self._update_mark_from_quote(raw, source="executable")
            return raw, {"gamma": 1.0, "mode": ADVERSITY_NORMAL}
        assert self.stress_config is not None
        gamma, meta = compose_gamma(
            self.stress_config,
            symbol=normalize_symbol(raw.symbol),
            when=parse_ts(raw.timestamp),
            raw_bid=float(raw.bid),
            raw_ask=float(raw.ask),
            stop_refs=self._stop_refs_for_symbol(raw.symbol),
        )
        eq = widen_quote(raw, gamma)
        extra = float(eq.spread - raw.spread)
        if extra > 0:
            # Both sides of the quote (full spread), every processed quote event.
            self.stress_diagnostics["quote_path_full_spread_widening_sum_price_units"] += extra
        meta = {**meta, "mode": ADVERSITY_STRESSED, "raw_bid": raw.bid, "raw_ask": raw.ask}
        self._update_mark_from_quote(eq, source="executable")
        return eq, meta

    def _nth_quote_at_or_after(
        self, symbol: str, ts, n_skip: int
    ) -> Optional[QuoteEvent]:
        """n_skip=0 → first at/after; n_skip=1 → one subsequent event after that, etc."""
        if self.quotes is None:
            return None
        q0 = self.quotes.first_at_or_after(symbol, ts)
        if q0 is None:
            return None
        if n_skip <= 0:
            return q0
        # Iterate forward, counting events after q0.
        seen = 0
        for q in self.quotes.iter_between(
            symbol, q0.timestamp, parse_ts("2099-01-01T00:00:00Z"), inclusive_start=False
        ):
            seen += 1
            if seen >= n_skip:
                return q
        return None

    def _slippage_fraction(self, kind: str) -> float:
        if not self.stressed() or self.stress_config is None:
            return 0.0
        s = self.stress_config.slippage
        if kind == "entry":
            return float(s.entry_spreads)
        if kind == "stop_exit":
            return float(s.stop_exit_spreads)
        if kind == "take_profit_exit":
            return float(s.take_profit_exit_spreads)
        return float(s.other_exit_spreads)

    def _delay_events(self, kind: str) -> int:
        if not self.stressed() or self.stress_config is None:
            return 0
        d = self.stress_config.delay
        if kind == "entry":
            return int(d.entry_quote_events)
        if kind == "stop_exit":
            return int(d.stop_exit_quote_events)
        if kind == "take_profit_exit":
            return int(d.take_profit_exit_quote_events)
        return int(d.other_exit_quote_events)

    def mode(self) -> ExecutionMode:
        return ExecutionMode(self.execution_mode)

    def _latency(self) -> pd.Timedelta:
        return pd.Timedelta(milliseconds=int(self.profile.latency_ms or 0))

    def _eligible_at(self, intent_time) -> pd.Timestamp:
        return parse_ts(intent_time) + self._latency()

    # --- pricing helpers -------------------------------------------------
    def _side_prices(self, symbol: str, mid: float) -> tuple[float, float]:
        """Return (bid, ask). If basis unknown and spread configured, apply it."""
        spread = self.profile.spread_for(normalize_symbol(symbol))
        if self.profile.bar_price_basis == "bid":
            bid = mid
            ask = mid + spread
        elif self.profile.bar_price_basis == "ask":
            ask = mid
            bid = mid - spread
        else:
            # unknown / mid: center the spread
            half = spread / 2.0
            bid = mid - half
            ask = mid + half
        spec = get_instrument(symbol)
        return round_to_tick(bid, spec), round_to_tick(ask, spec)

    def _fill_price_market(self, symbol: str, side: Side, mid: float) -> float:
        bid, ask = self._side_prices(symbol, mid)
        return self._fill_from_bid_ask(symbol, side, bid, ask)

    def _fill_from_bid_ask(
        self,
        symbol: str,
        side: Side,
        bid: float,
        ask: float,
        *,
        stress_kind: Optional[str] = None,
    ) -> float:
        px = ask if side == Side.BUY else bid
        # Profile slippage (legacy absolute price units) — unchanged for normal mode.
        slip = self.profile.slippage_price
        slip_price_units = 0.0
        if slip:
            px = px + slip if side == Side.BUY else px - slip
            slip_price_units += abs(float(slip))
        # Stressed adverse slippage in units of the stressed full spread (once).
        if stress_kind and self.stressed():
            frac = self._slippage_fraction(stress_kind)
            full = max(0.0, float(ask) - float(bid))
            delta = adverse_slippage_delta(
                side=side, stressed_full_spread=full, spreads_fraction=frac
            )
            if delta:
                px = apply_adverse_price(side, px, delta)
                slip_price_units += abs(float(delta))
                self.stress_diagnostics["slippage_cost_proxy_sum_price_units"] += abs(
                    float(delta)
                )
        self._last_slippage_price_units = float(slip_price_units)
        return round_to_tick(px, get_instrument(symbol))

    def _next_m1_bar_open_after(self, symbol: str, ts) -> Optional[pd.Timestamp]:
        """Earliest M1 bar open strictly after ts."""
        store = self.market.get(symbol, "1m")
        if store is None or store.frame.empty:
            return None
        t = parse_ts(ts)
        sub = store.frame[store.frame["timestamp"] > t]
        if sub.empty:
            return None
        return sub["timestamp"].iloc[0]

    def _bar_open_price(self, symbol: str, bar_open_ts) -> Optional[float]:
        store = self.market.get(symbol, "1m")
        if store is None or store.frame.empty:
            return None
        t = parse_ts(bar_open_ts)
        sub = store.frame[store.frame["timestamp"] == t]
        if sub.empty:
            return None
        return float(sub["open"].iloc[0])

    def _resolve_market_fill(
        self, symbol: str, side: Side, intent_time
    ) -> tuple[Optional[float], Optional[pd.Timestamp], str, dict]:
        """Return (price, fill_time, evidence_tag, metadata)."""
        eligible = self._eligible_at(intent_time)
        mode = self.mode()
        meta: dict = {
            "execution_mode": mode.value,
            "intent_time": to_iso(intent_time),
            "eligible_time": to_iso(eligible),
            "latency_ms": int(self.profile.latency_ms or 0),
        }

        if mode == ExecutionMode.QUOTE_REPLAY:
            if self.quotes is None:
                return None, None, "missing_quote_provider", {**meta, "reason": "quotes_required"}
            # Entry delay is handled by async PendingEntry — immediate resolve uses delay=0.
            q_raw = self._nth_quote_at_or_after(symbol, eligible, 0)
            if q_raw is None:
                return None, None, "missing_quote", {**meta, "reason": "no_quote_at_or_after_eligible"}
            if q_raw.quality_flag == "crossed":
                return None, None, "crossed_quote", {**meta, "reason": "crossed_bid_ask"}
            q, gmeta = self._execution_quote(q_raw)
            px = self._fill_from_bid_ask(
                symbol, side, q.bid, q.ask, stress_kind="entry" if self.stressed() else None
            )
            meta.update(
                {
                    "quote_time": to_iso(q.timestamp),
                    "bid": q.bid,
                    "ask": q.ask,
                    "raw_bid": q_raw.bid,
                    "raw_ask": q_raw.ask,
                    "source_id": q.source_id,
                    "observed": q.observed,
                    "entry_delay_quote_events": 0,
                    "stress_gamma_meta": gmeta,
                    "adversity_mode": self.adversity_mode,
                    "fill_determination": "observed_quote" if q.observed else "synthetic_fixture_quote",
                }
            )
            return px, q.timestamp, "observed_quote" if q.observed else "synthetic_quote", meta

        if mode == ExecutionMode.BAR_ONLY_CAUSAL:
            bar_ts = self._next_m1_bar_open_after(symbol, eligible)
            if bar_ts is None:
                return None, None, "no_future_bar", {**meta, "reason": "no_eligible_future_m1_open"}
            opn = self._bar_open_price(symbol, bar_ts)
            if opn is None:
                return None, None, "no_future_bar", {**meta, "reason": "missing_bar_open"}
            px = self._fill_price_market(symbol, side, float(opn))
            meta.update(
                {
                    "fill_bar_open": to_iso(bar_ts),
                    "bar_open_price": opn,
                    "fill_determination": "bar_proxy_next_open_after_eligible",
                    "note": "OHLC-derived proxy — not a reconstructed bid/ask quote",
                }
            )
            return px, bar_ts, "bar_proxy_causal", meta

        # LEGACY_BAR_RECONCILIATION — Iter2/3 policy
        mid = self._mid_at(symbol, intent_time)
        if mid is None:
            return None, None, "no_market_data", {**meta, "reason": "legacy_no_bar"}
        px = self._fill_price_market(symbol, side, float(mid))
        meta.update(
            {
                "fill_determination": "bar_proxy_legacy_incomplete_open_or_completed_close",
                "proxy_mid": mid,
                "note": "May use a price that occurred before intent; legacy reconciliation only",
            }
        )
        return px, parse_ts(intent_time), "bar_proxy_legacy", meta

    def _commission(self, volume_lots: float) -> float:
        # Deterministic half-cent rounding toward broker-style 2dp money.
        raw = -abs(float(volume_lots) * self.profile.commission_per_lot_per_side)
        return round(raw, 2)

    def _swap_charge(self, pos: Position, when: pd.Timestamp) -> float:
        """Financing in account currency. Default model is explicit zero.

        Never copies per-trade observed swap. Optional schedule is
        symbol/side → USD per lot per night from independent evidence only.
        """
        if self.profile.swap_model == "zero" or not self.profile.swap_schedule_usd_per_lot_night:
            return 0.0
        sched = self.profile.swap_schedule_usd_per_lot_night.get(normalize_symbol(pos.symbol))
        if not sched:
            return 0.0
        rate = float(sched.get(pos.side.value, 0.0))
        # Count midnights crossed in UTC between open and close (simple IC-like night).
        t0 = parse_ts(pos.open_time)
        t1 = parse_ts(when)
        if t1 <= t0:
            return 0.0
        nights = int((t1.normalize() - t0.normalize()).days)
        if nights <= 0:
            return 0.0
        return round(rate * float(pos.volume) * nights, 2)

    def _gross_pnl(
        self,
        symbol: str,
        side: Side,
        volume: float,
        entry: float,
        exit: float,
        when: Optional[pd.Timestamp] = None,
    ) -> float:
        """PnL in account currency (USD). Convert quote-ccy PnL via USDXXX / XXXUSD mids."""
        spec = get_instrument(symbol)
        diff = (exit - entry) if side == Side.BUY else (entry - exit)
        pnl_quote = diff * spec.contract_size * float(volume)
        return self._quote_to_usd(spec.quote, pnl_quote, when=when, pair_exit=exit, pair_base=spec.base)

    def _bar_length(self, interval: str) -> pd.Timedelta:
        return pd.Timedelta(minutes=1) if interval == "1m" else pd.Timedelta(hours=1)

    def _last_completed_close(
        self, symbol: str, ts, *, prefer: tuple[str, ...] = ("1m", "1h")
    ) -> Optional[float]:
        """Close of the last bar whose close boundary is <= ts (no lookahead)."""
        t = parse_ts(ts)
        max_lag = {"1m": pd.Timedelta(minutes=5), "1h": pd.Timedelta(hours=2)}
        for interval in prefer:
            store = self.market.get(symbol, interval)
            if store is None or store.frame.empty:
                continue
            bar_len = self._bar_length(interval)
            # bar timestamp = open; close observable at open+bar_len
            done = store.frame[store.frame["timestamp"] + bar_len <= t]
            if done.empty:
                continue
            bar_ts = done["timestamp"].iloc[-1]
            close_at = bar_ts + bar_len
            if t - close_at > max_lag[interval]:
                # also reject if dataset itself ended long before t
                last_close = store.frame["timestamp"].iloc[-1] + bar_len
                if last_close < t - max_lag[interval]:
                    continue
            return float(done["close"].iloc[-1])
        return None

    def _mid_pair_at(self, symbol: str, when: Optional[pd.Timestamp]) -> Optional[float]:
        """FX conversion reference rate (not an execution fill).

        Uses last bar with open timestamp <= when. This is a rate proxy for
        quote→USD conversion, distinct from `_last_completed_close` used for
        executable entry/exit fills (which forbid incomplete-bar closes).
        """
        store = self.market.get(symbol, "1m") or self.market.get(symbol, "1h")
        if store is None or store.frame.empty:
            return None
        if when is None:
            return float(store.frame["close"].iloc[-1])
        t = parse_ts(when)
        sub = store.frame[store.frame["timestamp"] <= t]
        if sub.empty:
            return float(store.frame["close"].iloc[0])
        return float(sub["close"].iloc[-1])

    def _conversion_mid(self, symbol: str, when: Optional[pd.Timestamp]) -> Optional[float]:
        """Causal mid for conversion instrument: quote stream preferred, else bars."""
        if self.quotes is not None and when is not None:
            q = self.quotes.last_at_or_before(symbol, when)
            if q is not None:
                return (float(q.bid) + float(q.ask)) / 2.0
        return self._mid_pair_at(symbol, when)

    def _quote_to_account(
        self,
        quote: str,
        amount_quote: float,
        when: Optional[pd.Timestamp] = None,
        pair_exit: Optional[float] = None,
        pair_base: Optional[str] = None,
    ) -> tuple[float, bool, dict[str, Any]]:
        """Convert an amount in `quote` currency into account currency.

        Returns (converted_amount, ok, meta). Never pretends an unconverted
        quote-currency amount is already in account currency.
        """
        q = (quote or "").upper()
        acct = (self.profile.account_currency or "USD").upper()
        meta: dict[str, Any] = {"quote_ccy": q, "account_ccy": acct}
        if q in ("", "???"):
            return float(amount_quote), False, {**meta, "reason": "unknown_quote_currency"}
        if q == acct:
            return float(amount_quote), True, {**meta, "conversion": "identity"}
        if acct != "USD":
            return float(amount_quote), False, {**meta, "reason": "non_usd_account_not_implemented"}
        # USDXXX traded pair: quote amount is in XXX; divide by pair price (XXX per USD).
        if (pair_base or "").upper() == "USD" and pair_exit and float(pair_exit) > 0:
            return (
                float(amount_quote) / float(pair_exit),
                True,
                {**meta, "conversion": "divide_by_usdxxx_pair_exit", "rate": float(pair_exit)},
            )
        usd_xxx = self._conversion_mid(f"USD{q}", when)
        if usd_xxx and usd_xxx > 0:
            return (
                float(amount_quote) / float(usd_xxx),
                True,
                {**meta, "conversion": "divide_by_usd_quote", "instrument": f"USD{q}", "rate": float(usd_xxx)},
            )
        xxx_usd = self._conversion_mid(f"{q}USD", when)
        if xxx_usd and xxx_usd > 0:
            return (
                float(amount_quote) * float(xxx_usd),
                True,
                {**meta, "conversion": "multiply_by_quote_usd", "instrument": f"{q}USD", "rate": float(xxx_usd)},
            )
        return (
            float(amount_quote),
            False,
            {**meta, "reason": "no_conversion_rate", "tried": [f"USD{q}", f"{q}USD"]},
        )

    def _quote_to_usd(
        self,
        quote: str,
        pnl_quote: float,
        when: Optional[pd.Timestamp] = None,
        pair_exit: Optional[float] = None,
        pair_base: Optional[str] = None,
    ) -> float:
        """Convert PnL denominated in `quote` into USD (account currency for this profile)."""
        amt, ok, meta = self._quote_to_account(
            quote, pnl_quote, when=when, pair_exit=pair_exit, pair_base=pair_base
        )
        if not ok:
            # Do not silently treat quote-ccy as USD; record ambiguity and return 0.
            self._emit(
                event_id=_eid("amb"),
                event_type=BrokerEventType.AMBIGUITY_FLAG,
                event_time=to_iso(when) if when is not None else to_iso(self.clock or parse_ts("1970-01-01T00:00:00Z")),
                symbol=None,
                ambiguity="fx_conversion_unavailable",
                reason_code="no_conversion_rate",
                metadata=meta,
            )
            return 0.0
        return float(amt)

    def _emit(self, **kwargs) -> BrokerEvent:
        self._global_event_seq += 1
        sym = kwargs.get("symbol")
        sym_seq = None
        if sym:
            s = normalize_symbol(str(sym))
            self._symbol_event_seq[s] = int(self._symbol_event_seq.get(s, 0)) + 1
            sym_seq = self._symbol_event_seq[s]
        meta = dict(kwargs.pop("metadata", None) or {})
        if "accounting_effect" not in meta:
            meta["accounting_effect"] = "none"
            meta["canonical_accounting_event"] = False
        phase = meta.get("event_phase") or kwargs.get("reason_code") or kwargs.get("event_type")
        if hasattr(phase, "value"):
            phase = phase.value
        phase_rank = {
            "raw_quote": 10,
            "stop_triggered": 20,
            "exit_pending": 30,
            "delayed_entry": 35,
            "exit_filled": 40,
            "market_open": 40,
            "sl": 40,
            "tp": 40,
            "portfolio_snapshot": 90,
        }.get(str(phase), 50)
        meta.update(
            {
                "global_sequence": self._global_event_seq,
                "symbol_sequence": sym_seq,
                "event_phase": meta.get("event_phase") or phase,
                "event_phase_rank": meta.get("event_phase_rank", phase_rank),
                "occupancy_policy": self.occupancy_policy,
            }
        )
        kwargs["metadata"] = meta
        ev = BrokerEvent(
            session_id=self.session_id,
            account_id=self.account_id,
            balance=self.balance,
            **kwargs,
        )
        self.events.append(ev)
        return ev

    def _symbol_occupied(self, symbol: str, *, excluding_position_id: Optional[str] = None) -> bool:
        sym = normalize_symbol(symbol)
        for pos in self.positions.values():
            if excluding_position_id and pos.position_id == excluding_position_id:
                continue
            if normalize_symbol(pos.symbol) == sym:
                return True
        return False

    def _record_fill_costs(
        self,
        *,
        symbol: str,
        side: Side,
        volume: float,
        raw_bid: float,
        raw_ask: float,
        exec_bid: float,
        exec_ask: float,
        fill_price: float,
        kind: str,
        when: pd.Timestamp,
        position_id: Optional[str] = None,
        execution_request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        attr = attribute_fill_costs(
            symbol=symbol,
            side=side,
            volume=volume,
            raw_bid=raw_bid,
            raw_ask=raw_ask,
            exec_bid=exec_bid,
            exec_ask=exec_ask,
            fill_price=fill_price,
            kind=kind,
            when=when,
            quote_to_account=self._quote_to_account,
            account_currency=self.profile.account_currency,
            slippage_price_delta=float(getattr(self, "_last_slippage_price_units", 0.0) or 0.0),
        )
        attr["position_id"] = position_id
        attr["execution_request_id"] = execution_request_id
        self.cost_ledger.append(attr)
        if attr["coverage"] != "OK":
            self.stress_diagnostics["cost_attribution_coverage"] = "COST_CONVERSION_INCOMPLETE"
        for key, diag in (
            ("baseline_half_spread_cost", "baseline_spread_cost_account"),
            ("incremental_stress_spread_cost", "incremental_stress_spread_cost_account"),
            ("additional_slippage_cost", "slippage_cost_account"),
        ):
            amt = (attr.get(key) or {}).get("amount_account")
            if amt is not None:
                self.stress_diagnostics[diag] = float(self.stress_diagnostics.get(diag, 0.0)) + float(
                    amt
                )
        return attr

    # --- intent API ------------------------------------------------------
    def submit_intent(self, intent: OrderIntent, market_mid: Optional[float] = None) -> list[BrokerEvent]:
        before = len(self.events)
        self._emit(
            event_id=_eid("recv"),
            event_type=BrokerEventType.INTENT_RECEIVED,
            event_time=intent.event_time,
            symbol=intent.symbol,
            side=intent.side,
            originating_intent_id=intent.event_id,
            client_order_id=intent.client_order_id,
            correlation_id=intent.correlation_id,
        )
        if intent.idempotency_key in self.seen_idempotency:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=intent.symbol,
                originating_intent_id=intent.event_id,
                reason_code="duplicate_idempotency_key",
            )
            return self.events[before:]
        self.seen_idempotency.add(intent.idempotency_key)

        if intent.event_type == IntentType.OPEN:
            self._open(intent, market_mid)
        elif intent.event_type == IntentType.CLOSE:
            self._close_intent(intent, market_mid)
        elif intent.event_type in (IntentType.MODIFY_SL_TP, IntentType.SET_SL_TP):
            self._modify_sl_tp(intent)
        elif intent.event_type == IntentType.CANCEL:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=intent.symbol,
                originating_intent_id=intent.event_id,
                reason_code="cancel_without_pending_not_supported_yet",
            )
        else:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=intent.symbol,
                originating_intent_id=intent.event_id,
                reason_code="unsupported_intent",
            )
        return self.events[before:]

    def _open(self, intent: OrderIntent, market_mid: Optional[float]) -> None:
        if intent.side is None or intent.requested_quantity is None:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=intent.symbol,
                originating_intent_id=intent.event_id,
                reason_code="missing_side_or_quantity",
            )
            return
        if intent.order_type != OrderType.MARKET:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=intent.symbol,
                originating_intent_id=intent.event_id,
                reason_code="unsupported_order_type",
            )
            return
        sym = normalize_symbol(intent.symbol)
        self._order_seq += 1
        self._entry_seq += 1
        oid = intent.client_order_id or f"ord_{self._order_seq}"
        pid = intent.position_id or f"pos_{self._order_seq}"
        n_delay = (
            self._delay_events("entry")
            if self.stressed() and self.mode() == ExecutionMode.QUOTE_REPLAY
            else 0
        )
        # A quote strictly after eligibility is not an immediate fill. Emitting it
        # inside submit_intent would timestamp the fill after later intents that
        # have not been submitted yet. Leave it pending so advance_to applies it
        # on the global timeline. A quote at the eligible timestamp still fills
        # immediately, which is the Normal-mode same-timestamp path.
        defer_future_quote = False
        if (
            self.defer_market_fills_after_eligibility
            and n_delay <= 0
            and self.mode() == ExecutionMode.QUOTE_REPLAY
            and self.quotes is not None
        ):
            eligible = self._eligible_at(intent.event_time)
            q_next = self._nth_quote_at_or_after(sym, eligible, 0)
            if (
                q_next is not None
                and q_next.quality_flag != "crossed"
                and parse_ts(q_next.timestamp) > eligible
            ):
                defer_future_quote = True
        # Async pending entry: do not look ahead into future quotes.
        if n_delay > 0 or defer_future_quote:
            pe = PendingEntry(
                request_id=f"pe_{self._entry_seq}",
                intent_id=intent.event_id,
                intent_time=parse_ts(intent.event_time),
                eligible_time=self._eligible_at(intent.event_time),
                symbol=sym,
                side=intent.side,
                volume=float(intent.requested_quantity),
                stop_loss=intent.stop_loss,
                take_profit=intent.take_profit,
                position_id=pid,
                client_order_id=oid,
                submission_seq=self._entry_seq,
                events_required=n_delay,
                correlation_id=intent.correlation_id,
                comment=(intent.metadata or {}).get("comment", ""),
                scenario_config_hash=(
                    None if self.stress_config is None else self.stress_config.config_hash()
                ),
            )
            self.pending_entries[pe.request_id] = pe
            self._emit(
                event_id=_eid("acc"),
                event_type=BrokerEventType.INTENT_ACCEPTED,
                event_time=intent.event_time,
                symbol=sym,
                side=intent.side,
                order_id=oid,
                position_id=pid,
                originating_intent_id=intent.event_id,
                quantity=intent.requested_quantity,
                metadata={
                    "pending_entry": True,
                    "entry_delay_quote_events": n_delay,
                    "request_id": pe.request_id,
                },
            )
            self._emit(
                event_id=_eid("pend"),
                event_type=BrokerEventType.ORDER_PENDING,
                event_time=intent.event_time,
                symbol=sym,
                side=intent.side,
                order_id=oid,
                position_id=pid,
                originating_intent_id=intent.event_id,
                reason_code="delayed_entry" if n_delay > 0 else "awaiting_quote_at_or_after_eligible",
                metadata={
                    **pe.to_dict(),
                    "deferred_until_global_quote": defer_future_quote,
                },
            )
            self.clock = parse_ts(intent.event_time) if self.clock is None else max(
                self.clock, parse_ts(intent.event_time)
            )
            self.record_portfolio_state(intent.event_time, reason="pending_entry_created")
            return

        # Immediate open path (normal mode, or stressed with entry delay 0).
        if self.occupancy_policy == OCCUPANCY_ONE_AT_FILL and self._symbol_occupied(sym):
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=sym,
                side=intent.side,
                order_id=oid,
                position_id=pid,
                originating_intent_id=intent.event_id,
                reason_code="symbol_already_occupied_at_fill",
                metadata={"occupancy_policy": self.occupancy_policy},
            )
            return
        if market_mid is not None and self.mode() == ExecutionMode.LEGACY_BAR_RECONCILIATION:
            fill = self._fill_price_market(sym, intent.side, float(market_mid))
            fill_time = parse_ts(intent.event_time)
            evidence = "bar_proxy_legacy"
            fill_meta = {"execution_mode": self.execution_mode, "injected_mid": True}
        else:
            fill, fill_time, evidence, fill_meta = self._resolve_market_fill(
                sym, intent.side, intent.event_time
            )
        if fill is None or fill_time is None:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=sym,
                originating_intent_id=intent.event_id,
                reason_code=evidence or "no_market_data",
                metadata=fill_meta if isinstance(fill_meta, dict) else {},
            )
            return
        self._finalize_open_fill(
            intent=intent,
            sym=sym,
            oid=oid,
            pid=pid,
            fill=fill,
            fill_time=fill_time,
            evidence=evidence,
            fill_meta=fill_meta if isinstance(fill_meta, dict) else {},
        )

    def _finalize_open_fill(
        self,
        *,
        intent: Optional[OrderIntent],
        sym: str,
        oid: str,
        pid: str,
        fill: float,
        fill_time: pd.Timestamp,
        evidence: str,
        fill_meta: dict[str, Any],
        side: Optional[Side] = None,
        volume: Optional[float] = None,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        correlation_id: Optional[str] = None,
        comment: str = "",
        originating_intent_id: Optional[str] = None,
        intent_time: Optional[str] = None,
    ) -> None:
        side = side or (intent.side if intent else None)
        volume = float(volume if volume is not None else (intent.requested_quantity if intent else 0.0))
        stop_loss = stop_loss if stop_loss is not None else (intent.stop_loss if intent else None)
        take_profit = take_profit if take_profit is not None else (intent.take_profit if intent else None)
        correlation_id = correlation_id or (intent.correlation_id if intent else None)
        if intent and not comment:
            comment = (intent.metadata or {}).get("comment", "")
        originating_intent_id = originating_intent_id or (intent.event_id if intent else None)
        event_time = intent_time or (intent.event_time if intent else to_iso(fill_time))
        assert side is not None
        # Attribute embedded costs when quote sides are available (immediate or pending path).
        if (
            "cost_attribution" not in fill_meta
            and fill_meta.get("raw_bid") is not None
            and fill_meta.get("raw_ask") is not None
        ):
            rb = float(fill_meta["raw_bid"])
            ra = float(fill_meta["raw_ask"])
            eb = float(fill_meta.get("bid") if fill_meta.get("bid") is not None else fill_meta.get("execution_bid") or rb)
            ea = float(fill_meta.get("ask") if fill_meta.get("ask") is not None else fill_meta.get("execution_ask") or ra)
            costs = self._record_fill_costs(
                symbol=sym,
                side=side,
                volume=volume,
                raw_bid=rb,
                raw_ask=ra,
                exec_bid=eb,
                exec_ask=ea,
                fill_price=float(fill),
                kind="entry",
                when=fill_time,
                position_id=pid,
                execution_request_id=fill_meta.get("request_id"),
            )
            fill_meta = {**fill_meta, "cost_attribution": costs}
        commission = self._commission(volume)
        self.balance += commission
        fill_iso = to_iso(fill_time)
        if intent is not None:
            self._emit(
                event_id=_eid("acc"),
                event_type=BrokerEventType.INTENT_ACCEPTED,
                event_time=event_time,
                symbol=sym,
                side=side,
                order_id=oid,
                position_id=pid,
                originating_intent_id=originating_intent_id,
                price=fill,
                quantity=volume,
                metadata=fill_meta,
            )
        self._emit(
            event_id=_eid("fill"),
            event_type=BrokerEventType.FILL,
            event_time=fill_iso,
            symbol=sym,
            side=side,
            order_id=oid,
            position_id=pid,
            originating_intent_id=originating_intent_id,
            price=fill,
            quantity=volume,
            commission=commission,
            reason_code="market_open",
            metadata={
                **fill_meta,
                "fill_evidence": evidence,
                "accounting_effect": "open_commission",
                "canonical_accounting_event": True,
            },
        )
        pos = Position(
            position_id=pid,
            symbol=sym,
            side=side,
            volume=volume,
            open_price=fill,
            open_time=fill_time,
            sl=stop_loss,
            tp=take_profit,
            client_order_id=oid,
            correlation_id=correlation_id,
            comment=comment,
            fill_evidence=evidence,
            last_scanned_to=fill_time,
        )
        self.positions[pid] = pos
        self.clock = fill_time if self.clock is None else max(self.clock, fill_time)
        self._mark_cache[sym] = MarkQuote(bid=float(fill), ask=float(fill), source="mid")
        self.record_portfolio_state(fill_time, reason="position_opened")
        if pos.sl is not None or pos.tp is not None:
            self._emit(
                event_id=_eid("sltp"),
                event_type=BrokerEventType.SL_TP_SET,
                event_time=fill_iso,
                symbol=sym,
                position_id=pid,
                metadata={"sl": pos.sl, "tp": pos.tp},
            )

    def _modify_sl_tp(self, intent: OrderIntent) -> None:
        pid = intent.position_id
        pos = None
        if pid and pid in self.positions:
            pos = self.positions[pid]
        elif intent.symbol:
            sym = normalize_symbol(intent.symbol)
            for p in self.positions.values():
                if p.symbol == sym:
                    pos = p
                    break
        if pos is None:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=intent.symbol,
                side=intent.side,
                position_id=intent.position_id,
                originating_intent_id=intent.event_id,
                reason_code="position_not_found",
                metadata={
                    "requested_sl": intent.stop_loss,
                    "requested_tp": intent.take_profit,
                },
            )
            return
        if intent.stop_loss is not None:
            pos.sl = intent.stop_loss
        if intent.take_profit is not None:
            pos.tp = intent.take_profit
        self._emit(
            event_id=_eid("mod"),
            event_type=BrokerEventType.SL_TP_MODIFIED,
            event_time=intent.event_time,
            symbol=pos.symbol,
            position_id=pos.position_id,
            originating_intent_id=intent.event_id,
            metadata={"sl": pos.sl, "tp": pos.tp},
        )

    def _close_intent(self, intent: OrderIntent, market_mid: Optional[float]) -> None:
        pos = None
        if intent.position_id and intent.position_id in self.positions:
            pos = self.positions[intent.position_id]
        elif intent.symbol:
            sym = normalize_symbol(intent.symbol)
            for p in self.positions.values():
                if p.symbol == sym:
                    pos = p
                    break
        if pos is None:
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=intent.event_time,
                symbol=intent.symbol,
                originating_intent_id=intent.event_id,
                reason_code="position_not_found",
            )
            return
        exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
        if market_mid is not None and self.mode() == ExecutionMode.LEGACY_BAR_RECONCILIATION:
            px = self._fill_price_market(pos.symbol, exit_side, float(market_mid))
            when = parse_ts(intent.event_time)
        else:
            px, when, evidence, meta = self._resolve_market_fill(
                pos.symbol, exit_side, intent.event_time
            )
            if px is None or when is None:
                self._emit(
                    event_id=_eid("rej"),
                    event_type=BrokerEventType.INTENT_REJECTED,
                    event_time=intent.event_time,
                    symbol=pos.symbol,
                    originating_intent_id=intent.event_id,
                    reason_code=evidence or "no_market_data",
                    metadata=meta if isinstance(meta, dict) else {},
                )
                return
        self._close_position(pos, when, px, "market_close", None)

    def _mid_at(self, symbol: str, ts) -> Optional[float]:
        """Observable mid at event time (no lookahead on incomplete closes).

        Bar timestamps are open times. Inside bar [T, T+dt):
        - the open at T is known
        - the close at T+dt is not yet known
        Policy: use current bar open if the bar has started but not completed;
        otherwise use the last completed bar's close.
        """
        t = parse_ts(ts)
        max_lag = {"1m": pd.Timedelta(minutes=5), "1h": pd.Timedelta(hours=2)}
        for interval in ("1m", "1h"):
            store = self.market.get(symbol, interval)
            if store is None or store.frame.empty:
                continue
            bar_len = self._bar_length(interval)
            last_open = store.frame["timestamp"].iloc[-1]
            if last_open + bar_len < t - max_lag[interval]:
                continue
            started = store.frame[store.frame["timestamp"] <= t]
            if started.empty:
                continue
            bar_ts = started["timestamp"].iloc[-1]
            if t - bar_ts > max_lag[interval] and interval == "1m":
                # try h1 below
                continue
            if bar_ts + bar_len <= t:
                # bar completed → close is observable
                return float(started["close"].iloc[-1])
            # bar in progress → only open is observable
            return float(started["open"].iloc[-1])
        return None

    # --- path advance ----------------------------------------------------
    def advance_to(self, until_ts) -> None:
        """Process market/portfolio on a globally causal multi-symbol timeline."""
        until = parse_ts(until_ts)
        self._accrue_financing_to(until)
        if self.mode() == ExecutionMode.QUOTE_REPLAY:
            self._advance_quotes_global(until)
        else:
            # Multi-position BAR/LEGACY path: merge M1 bars in global time order.
            # Scanning each position independently to ``until`` can close a later
            # SL/TP before an earlier one (pid sort), backdating equity observations.
            self._advance_bars_global(until)
        self.clock = until if self.clock is None else max(self.clock, until)
        self.record_portfolio_state(until, reason="advance_to")
        self.stress_diagnostics["n_pending_unresolved"] = (
            len(self.pending_exit_snapshots()) + len(self.pending_entry_snapshots())
        )
        self.stress_diagnostics["pending_entries"] = self.pending_entry_snapshots()

    def _bar_scan_from(self, pos: Position) -> pd.Timestamp:
        """First M1 timestamp to consider for SL/TP on ``pos`` (inclusive)."""
        bar_len = self._bar_length("1m")
        entry = parse_ts(pos.open_time)
        mode = self.mode()
        if mode == ExecutionMode.BAR_ONLY_CAUSAL:
            scan_from = entry
        else:
            entry_bar_open = entry.floor("min")
            if entry > entry_bar_open:
                if not pos.partial_entry_flagged:
                    pos.partial_entry_flagged = True
                    self._emit(
                        event_id=_eid("amb"),
                        event_type=BrokerEventType.AMBIGUITY_FLAG,
                        event_time=to_iso(entry),
                        symbol=pos.symbol,
                        position_id=pos.position_id,
                        ambiguity="partial_entry_bar_unobservable",
                        reason_code="partial_entry_bar_unobservable",
                        metadata={
                            "entry_time": to_iso(entry),
                            "entry_bar_open": to_iso(entry_bar_open),
                            "policy": "skip_partial_entry_bar",
                            "execution_mode": mode.value,
                        },
                    )
                scan_from = entry_bar_open + bar_len
            else:
                scan_from = entry_bar_open
        if pos.last_scanned_to is not None and pos.last_scanned_to > scan_from:
            scan_from = pos.last_scanned_to
        return scan_from

    def _advance_bars_global(self, until: pd.Timestamp) -> None:
        """Apply M1 SL/TP across open positions in ascending bar timestamp order."""
        events: list[tuple[pd.Timestamp, str, Any]] = []
        for pid, pos in list(self.positions.items()):
            store = self.market.get(pos.symbol, "1m")
            if store is None:
                self._emit(
                    event_id=_eid("amb"),
                    event_type=BrokerEventType.AMBIGUITY_FLAG,
                    event_time=to_iso(until),
                    symbol=pos.symbol,
                    position_id=pos.position_id,
                    ambiguity="missing_m1_store",
                    reason_code="no_m1_data",
                )
                continue
            scan_from = self._bar_scan_from(pos)
            bars = store.frame[
                (store.frame["timestamp"] >= scan_from) & (store.frame["timestamp"] <= until)
            ]
            if bars.empty:
                pos.last_scanned_to = until
                continue
            for _, bar in bars.iterrows():
                events.append((pd.Timestamp(bar["timestamp"]), pid, bar))
        events.sort(key=lambda row: (row[0], row[1]))
        for ts, pid, bar in events:
            pos = self.positions.get(pid)
            if pos is None:
                continue
            if pos.last_scanned_to is not None and pos.last_scanned_to > ts:
                continue
            hit = self._bar_exit(pos, bar)
            if hit is not None:
                reason, px, amb = hit
                self._close_position(pos, bar["timestamp"], px, reason, amb)
            else:
                pos.last_scanned_to = ts if pos.last_scanned_to is None else max(pos.last_scanned_to, ts)
        for pos in list(self.positions.values()):
            if pos.last_scanned_to is None or pos.last_scanned_to < until:
                pos.last_scanned_to = until

    def _global_scan_start(self) -> pd.Timestamp:
        if self._global_quote_cursor is not None:
            return self._global_quote_cursor
        candidates: list[pd.Timestamp] = []
        for pos in self.positions.values():
            candidates.append(pos.last_scanned_to or pos.open_time)
        for pe in self.pending_entries.values():
            if pe.status == "pending":
                candidates.append(pe.eligible_time - pd.Timedelta(microseconds=1))
        if candidates:
            return min(candidates)
        return parse_ts("1970-01-01T00:00:00Z")

    def _quote_cursor_for_run(self) -> GlobalQuoteCursor:
        generation = int(getattr(self.quotes, "_index_generation", 0))
        cursor = self._quote_run_cursor
        if cursor is None or cursor.provider is not self.quotes or cursor.generation != generation:
            cursor = GlobalQuoteCursor(self.quotes)
            self._quote_run_cursor = cursor
        return cursor

    def _advance_quotes_global(self, until: pd.Timestamp) -> None:
        """Merge all symbol quotes in global timestamp order; process each once."""
        if self.quotes is None:
            return
        start = self._global_scan_start()
        last_ts: Optional[pd.Timestamp] = None
        for q_raw in self._quote_cursor_for_run().iter_between(start, until, inclusive_start=False):
            # Snapshot as-of: when timestamp advances, record portfolio using marks
            # already applied for prior quotes (never future quotes).
            if last_ts is not None and q_raw.timestamp != last_ts:
                self.record_portfolio_state(last_ts, reason="asof_before_next_timestamp")
            sym = normalize_symbol(q_raw.symbol)
            q, gmeta = self._execution_quote(q_raw)
            self._process_pending_exits_on_quote(sym, q_raw, q, gmeta)
            self._process_pending_entries_on_quote(sym, q_raw, q, gmeta)
            self._process_sl_tp_on_quote(sym, q_raw, q, gmeta)
            for pos in self.positions.values():
                if normalize_symbol(pos.symbol) == sym:
                    pos.last_scanned_to = q.timestamp
            self._symbol_quote_cursor[sym] = q.timestamp
            self.clock = q.timestamp if self.clock is None else max(self.clock, q.timestamp)
            self.record_portfolio_state(q.timestamp, reason="quote_event")
            last_ts = q.timestamp
        self._global_quote_cursor = until

    def _process_pending_exits_on_quote(
        self, sym: str, q_raw: QuoteEvent, q: QuoteEvent, gmeta: dict[str, Any]
    ) -> None:
        for pid in sorted(list(self.positions.keys())):
            pos = self.positions.get(pid)
            if pos is None or normalize_symbol(pos.symbol) != sym:
                continue
            if pos.exit_pending is None:
                continue
            pend = pos.exit_pending
            pend.events_seen += 1
            if pend.events_seen < pend.events_required:
                continue
            kind = (
                "stop_exit"
                if pend.reason.startswith("sl")
                else "take_profit_exit"
                if pend.reason.startswith("tp")
                else "other_exit"
            )
            exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
            px = self._fill_from_bid_ask(pos.symbol, exit_side, q.bid, q.ask, stress_kind=kind)
            amb = pend.ambiguity
            gap = False
            if pend.reason.startswith("sl"):
                if (pos.side == Side.BUY and q.bid < (pend.trigger_sl or q.bid)) or (
                    pos.side == Side.SELL and q.ask > (pend.trigger_sl or q.ask)
                ):
                    amb = amb or "gap_through_sl"
                    gap = True
                    self.stress_diagnostics["n_gap_through_events"] += 1
            self.stress_diagnostics["n_delayed_stop_exits"] += 1
            costs = self._record_fill_costs(
                symbol=pos.symbol,
                side=exit_side,
                volume=pos.volume,
                raw_bid=float(q_raw.bid),
                raw_ask=float(q_raw.ask),
                exec_bid=float(q.bid),
                exec_ask=float(q.ask),
                fill_price=px,
                kind=kind,
                when=q.timestamp,
                position_id=pos.position_id,
                execution_request_id=pend.execution_request_id,
            )
            life = {
                "execution_request_id": pend.execution_request_id,
                "position_id": pos.position_id,
                "symbol": pos.symbol,
                "side": pos.side.value,
                "reason": pend.reason,
                "trigger_time": to_iso(pend.trigger_time),
                "trigger_global_seq": pend.trigger_global_seq,
                "trigger_raw_bid": pend.trigger_raw_bid,
                "trigger_raw_ask": pend.trigger_raw_ask,
                "trigger_exec_bid": pend.trigger_bid,
                "trigger_exec_ask": pend.trigger_ask,
                "trigger_sl": pend.trigger_sl,
                "delay_quote_events": pend.events_required,
                "events_seen": pend.events_seen,
                "fill_time": to_iso(q.timestamp),
                "fill_price": px,
                "fill_raw_bid": q_raw.bid,
                "fill_raw_ask": q_raw.ask,
                "fill_exec_bid": q.bid,
                "fill_exec_ask": q.ask,
                "gap_through": gap,
                "status": "filled",
                "cost_attribution": costs,
            }
            self.exit_lifecycle.append(life)
            pend.status = "filled"
            pos.exit_pending = None
            self._emit(
                event_id=_eid("exf"),
                event_type=BrokerEventType.EXIT_FILLED,
                event_time=to_iso(q.timestamp),
                symbol=pos.symbol,
                side=exit_side,
                position_id=pos.position_id,
                price=px,
                quantity=pos.volume,
                reason_code="exit_filled",
                metadata={
                    "event_phase": "exit_filled",
                    "execution_request_id": pend.execution_request_id,
                    "delayed_exit": True,
                    "accounting_effect": "none",
                    "canonical_accounting_event": False,
                    "accounting_note": (
                        "Lifecycle transition only. Cash, commission, and PnL are booked "
                        "on the subsequent canonical close event sharing this execution_request_id."
                    ),
                },
            )
            self._close_position(
                pos,
                q.timestamp,
                px,
                pend.reason,
                amb,
                extra_meta={
                    "delayed_exit": True,
                    "event_phase": "exit_filled",
                    "execution_request_id": pend.execution_request_id,
                    "trigger_time": to_iso(pend.trigger_time),
                    "delay_quote_events": pend.events_required,
                    "execution_bid": q.bid,
                    "execution_ask": q.ask,
                    "raw_bid": q_raw.bid,
                    "raw_ask": q_raw.ask,
                    "stress_gamma_meta": gmeta,
                    "trigger_gamma_meta": pend.gamma_meta,
                    "cost_attribution": costs,
                },
            )

    def _process_pending_entries_on_quote(
        self, sym: str, q_raw: QuoteEvent, q: QuoteEvent, gmeta: dict[str, Any]
    ) -> None:
        due = sorted(
            [
                pe
                for pe in self.pending_entries.values()
                if pe.status == "pending" and normalize_symbol(pe.symbol) == sym
            ],
            key=lambda x: x.submission_seq,
        )
        for pe in due:
            if q.timestamp < pe.eligible_time:
                continue
            if not pe.armed:
                # First eligible quote arms; does not count toward delay (matches nth-skip).
                pe.armed = True
                if pe.events_required <= 0:
                    self._fill_pending_entry(pe, q_raw, q, gmeta)
                continue
            pe.events_seen += 1
            if pe.events_seen >= pe.events_required:
                self._fill_pending_entry(pe, q_raw, q, gmeta)

    def _fill_pending_entry(
        self, pe: PendingEntry, q_raw: QuoteEvent, q: QuoteEvent, gmeta: dict[str, Any]
    ) -> None:
        if q_raw.quality_flag == "crossed":
            pe.status = "rejected"
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=to_iso(q.timestamp),
                symbol=pe.symbol,
                side=pe.side,
                order_id=pe.client_order_id,
                position_id=pe.position_id,
                originating_intent_id=pe.intent_id,
                reason_code="crossed_quote",
                metadata={"request_id": pe.request_id},
            )
            return
        if self.occupancy_policy == OCCUPANCY_ONE_AT_FILL and self._symbol_occupied(pe.symbol):
            pe.status = "rejected"
            self._emit(
                event_id=_eid("rej"),
                event_type=BrokerEventType.INTENT_REJECTED,
                event_time=to_iso(q.timestamp),
                symbol=pe.symbol,
                side=pe.side,
                order_id=pe.client_order_id,
                position_id=pe.position_id,
                originating_intent_id=pe.intent_id,
                reason_code="symbol_already_occupied_at_fill",
                metadata={
                    "request_id": pe.request_id,
                    "occupancy_policy": self.occupancy_policy,
                    "event_phase": "pending_entry_rejected_occupancy",
                },
            )
            return
        px = self._fill_from_bid_ask(
            pe.symbol, pe.side, q.bid, q.ask, stress_kind="entry" if self.stressed() else None
        )
        costs = self._record_fill_costs(
            symbol=pe.symbol,
            side=pe.side,
            volume=pe.volume,
            raw_bid=float(q_raw.bid),
            raw_ask=float(q_raw.ask),
            exec_bid=float(q.bid),
            exec_ask=float(q.ask),
            fill_price=px,
            kind="entry",
            when=q.timestamp,
            position_id=pe.position_id,
            execution_request_id=pe.request_id,
        )
        pe.status = "filled"
        self._finalize_open_fill(
            intent=None,
            sym=pe.symbol,
            oid=pe.client_order_id,
            pid=pe.position_id,
            fill=px,
            fill_time=q.timestamp,
            evidence="synthetic_quote" if not q.observed else "observed_quote",
            fill_meta={
                "pending_entry_fill": True,
                "request_id": pe.request_id,
                "entry_delay_quote_events": pe.events_required,
                "events_seen": pe.events_seen,
                "raw_bid": q_raw.bid,
                "raw_ask": q_raw.ask,
                "execution_bid": q.bid,
                "execution_ask": q.ask,
                "stress_gamma_meta": gmeta,
                "adversity_mode": self.adversity_mode,
                "cost_attribution": costs,
            },
            side=pe.side,
            volume=pe.volume,
            stop_loss=pe.stop_loss,
            take_profit=pe.take_profit,
            correlation_id=pe.correlation_id,
            comment=pe.comment,
            originating_intent_id=pe.intent_id,
            intent_time=to_iso(pe.intent_time),
        )

    def _process_sl_tp_on_quote(
        self, sym: str, q_raw: QuoteEvent, q: QuoteEvent, gmeta: dict[str, Any]
    ) -> None:
        for pid in sorted(list(self.positions.keys())):
            pos = self.positions.get(pid)
            if pos is None or normalize_symbol(pos.symbol) != sym:
                continue
            if pos.exit_pending is not None:
                continue
            hit = self._quote_exit(pos, q)
            if hit is None:
                continue
            reason, px, amb = hit
            delay_kind = (
                "stop_exit"
                if reason.startswith("sl")
                else "take_profit_exit"
                if reason.startswith("tp")
                else "other_exit"
            )
            n_delay = self._delay_events(delay_kind)
            exec_side = "bid" if pos.side == Side.BUY else "ask"
            if n_delay > 0 and self.stressed():
                self._exit_req_seq += 1
                req_id = f"ex_{self._exit_req_seq}"
                self.stress_diagnostics["n_stop_triggers"] = int(
                    self.stress_diagnostics.get("n_stop_triggers", 0)
                ) + 1
                self._emit(
                    event_id=_eid("strig"),
                    event_type=BrokerEventType.STOP_TRIGGERED,
                    event_time=to_iso(q.timestamp),
                    symbol=pos.symbol,
                    position_id=pos.position_id,
                    reason_code="stop_triggered",
                    metadata={
                        "event_phase": "stop_triggered",
                        "execution_request_id": req_id,
                        "trigger_sl": pos.sl,
                        "trigger_bid": q.bid,
                        "trigger_ask": q.ask,
                        "raw_bid": q_raw.bid,
                        "raw_ask": q_raw.ask,
                        "trigger_exec_side": exec_side,
                        "stress_gamma_meta": gmeta,
                    },
                )
                pos.exit_pending = PendingExit(
                    reason=reason,
                    trigger_time=q.timestamp,
                    trigger_bid=float(q.bid),
                    trigger_ask=float(q.ask),
                    trigger_sl=pos.sl,
                    events_required=n_delay,
                    execution_request_id=req_id,
                    trigger_global_seq=self._global_event_seq,
                    trigger_raw_bid=float(q_raw.bid),
                    trigger_raw_ask=float(q_raw.ask),
                    trigger_exec_side=exec_side,
                    events_seen=0,
                    ambiguity=amb,
                    gamma_meta=gmeta,
                )
                self._emit(
                    event_id=_eid("epend"),
                    event_type=BrokerEventType.EXIT_PENDING,
                    event_time=to_iso(q.timestamp),
                    symbol=pos.symbol,
                    position_id=pos.position_id,
                    reason_code="exit_pending",
                    metadata={
                        "event_phase": "exit_pending",
                        "execution_request_id": req_id,
                        "events_required": n_delay,
                        "trigger_bid": q.bid,
                        "trigger_ask": q.ask,
                        "stress_gamma_meta": gmeta,
                    },
                )
                continue
            exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
            if self.stressed():
                px = self._fill_from_bid_ask(
                    pos.symbol, exit_side, q.bid, q.ask, stress_kind=delay_kind
                )
                if amb == "gap_through_sl":
                    self.stress_diagnostics["n_gap_through_events"] += 1
            costs = self._record_fill_costs(
                symbol=pos.symbol,
                side=exit_side,
                volume=pos.volume,
                raw_bid=float(q_raw.bid),
                raw_ask=float(q_raw.ask),
                exec_bid=float(q.bid),
                exec_ask=float(q.ask),
                fill_price=px,
                kind=delay_kind,
                when=q.timestamp,
                position_id=pos.position_id,
            )
            self._close_position(
                pos,
                q.timestamp,
                px,
                reason,
                amb,
                extra_meta={
                    "raw_bid": q_raw.bid,
                    "raw_ask": q_raw.ask,
                    "execution_bid": q.bid,
                    "execution_ask": q.ask,
                    "stress_gamma_meta": gmeta,
                    "cost_attribution": costs,
                },
            )

    def _accrue_financing_to(
        self, until: pd.Timestamp, *, only_position_id: Optional[str] = None
    ) -> None:
        if self.profile.swap_model != "schedule" or not self.profile.swap_schedule_usd_per_lot_night:
            return
        for pos in list(self.positions.values()):
            if only_position_id and pos.position_id != only_position_id:
                continue
            # Track last financing midnight via last_scanned_to for simplicity: use open_time
            # and financing_accrued count. Recompute nights charged from open to avoid drift.
            t0 = parse_ts(pos.open_time)
            if until <= t0:
                continue
            # First rollover at next UTC midnight after open
            cursor = t0.normalize() + pd.Timedelta(days=1)
            nights_due = 0
            c = cursor
            while c <= until:
                nights_due += 1
                c = c + pd.Timedelta(days=1)
            # How many night charges already reflected in financing_accrued? Use event count.
            already = sum(
                1
                for e in self.events
                if e.position_id == pos.position_id and e.event_type == BrokerEventType.SWAP
            )
            c = cursor + pd.Timedelta(days=already)
            while already < nights_due and c <= until:
                sched = self.profile.swap_schedule_usd_per_lot_night.get(normalize_symbol(pos.symbol))
                if sched:
                    rate = float(sched.get(pos.side.value, 0.0))
                    mult = float(
                        self.profile.swap_rollover_multiplier_weekdays.get(int(c.dayofweek), 1.0)
                    )
                    charge = round(rate * float(pos.volume) * mult, 2)
                    if charge and self.stressed() and self.stress_config is not None:
                        charge = round(
                            charge * float(self.stress_config.financing.multiplier), 2
                        )
                    if charge:
                        pos.financing_accrued += charge
                        self.balance += charge
                        self._emit(
                            event_id=_eid("swap"),
                            event_type=BrokerEventType.SWAP,
                            event_time=to_iso(c),
                            symbol=pos.symbol,
                            position_id=pos.position_id,
                            swap=charge,
                            reason_code="rollover",
                            metadata={"rate": rate, "multiplier": mult},
                        )
                already += 1
                c = c + pd.Timedelta(days=1)

    def _scan_position_quotes(self, pos: Position, until: pd.Timestamp) -> None:
        if self.quotes is None:
            self._emit(
                event_id=_eid("amb"),
                event_type=BrokerEventType.AMBIGUITY_FLAG,
                event_time=to_iso(until),
                symbol=pos.symbol,
                position_id=pos.position_id,
                ambiguity="missing_quote_provider",
                reason_code="quotes_required",
            )
            return
        start = pos.last_scanned_to or pos.open_time
        for q_raw in self.quotes.iter_between(pos.symbol, start, until, inclusive_start=False):
            if pos.position_id not in self.positions:
                return
            q, gmeta = self._execution_quote(q_raw)

            # Complete a pending delayed exit on subsequent quote events.
            if pos.exit_pending is not None:
                pend = pos.exit_pending
                pend.events_seen += 1
                if pend.events_seen >= pend.events_required:
                    kind = (
                        "stop_exit"
                        if pend.reason.startswith("sl")
                        else "take_profit_exit"
                        if pend.reason.startswith("tp")
                        else "other_exit"
                    )
                    exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
                    px = self._fill_from_bid_ask(
                        pos.symbol, exit_side, q.bid, q.ask, stress_kind=kind
                    )
                    amb = pend.ambiguity
                    if pend.reason.startswith("sl"):
                        if (pos.side == Side.BUY and q.bid < (pend.trigger_sl or q.bid)) or (
                            pos.side == Side.SELL and q.ask > (pend.trigger_sl or q.ask)
                        ):
                            amb = amb or "gap_through_sl"
                            self.stress_diagnostics["n_gap_through_events"] += 1
                    reason = pend.reason
                    self.stress_diagnostics["n_delayed_stop_exits"] += 1
                    pos.exit_pending = None
                    self._close_position(
                        pos,
                        q.timestamp,
                        px,
                        reason,
                        amb,
                        extra_meta={
                            "delayed_exit": True,
                            "trigger_time": to_iso(pend.trigger_time),
                            "delay_quote_events": pend.events_required,
                            "execution_bid": q.bid,
                            "execution_ask": q.ask,
                            "raw_bid": q_raw.bid,
                            "raw_ask": q_raw.ask,
                            "stress_gamma_meta": gmeta,
                            "trigger_gamma_meta": pend.gamma_meta,
                        },
                    )
                    return
                continue

            hit = self._quote_exit(pos, q)
            if hit is None:
                continue
            reason, px, amb = hit
            delay_kind = (
                "stop_exit"
                if reason.startswith("sl")
                else "take_profit_exit"
                if reason.startswith("tp")
                else "other_exit"
            )
            n_delay = self._delay_events(delay_kind)
            if n_delay > 0 and self.stressed():
                # Hold pending; position remains exposed. Do not duplicate.
                pos.exit_pending = PendingExit(
                    reason=reason,
                    trigger_time=q.timestamp,
                    trigger_bid=float(q.bid),
                    trigger_ask=float(q.ask),
                    trigger_sl=pos.sl,
                    events_required=n_delay,
                    events_seen=0,
                    ambiguity=amb,
                    gamma_meta=gmeta,
                )
                self._emit(
                    event_id=_eid("pend"),
                    event_type=BrokerEventType.ORDER_PENDING,
                    event_time=to_iso(q.timestamp),
                    symbol=pos.symbol,
                    position_id=pos.position_id,
                    reason_code=f"delayed_{reason}",
                    metadata={
                        "events_required": n_delay,
                        "trigger_bid": q.bid,
                        "trigger_ask": q.ask,
                        "stress_gamma_meta": gmeta,
                    },
                )
                continue
            # Immediate exit path (normal mode, or stressed with 0 delay).
            if self.stressed():
                exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
                kind = delay_kind
                px = self._fill_from_bid_ask(
                    pos.symbol, exit_side, q.bid, q.ask, stress_kind=kind
                )
                if amb == "gap_through_sl":
                    self.stress_diagnostics["n_gap_through_events"] += 1
            self._close_position(
                pos,
                q.timestamp,
                px,
                reason,
                amb,
                extra_meta={
                    "raw_bid": q_raw.bid,
                    "raw_ask": q_raw.ask,
                    "execution_bid": q.bid,
                    "execution_ask": q.ask,
                    "stress_gamma_meta": gmeta,
                },
            )
            return
        pos.last_scanned_to = until
        if pos.exit_pending is not None:
            self.stress_diagnostics["n_pending_unresolved"] = len(self.pending_exit_snapshots())

    def _quote_exit(
        self, pos: Position, q: QuoteEvent
    ) -> Optional[tuple[str, float, Optional[str]]]:
        """SL/TP on executable bid/ask. Long exits on bid; short exits on ask.

        Stop level is the trigger; fill uses the executable quote (may gap through).
        In normal mode this is the raw quote; in stressed mode the caller passes the
        already-transformed execution quote.
        """
        sl, tp = pos.sl, pos.tp
        if pos.side == Side.BUY:
            bid = q.bid
            sl_hit = sl is not None and bid <= sl
            tp_hit = tp is not None and bid >= tp
            if sl_hit and tp_hit:
                amb = "both_sl_tp_on_same_quote"
                if self.profile.both_touch_policy == "tp_first":
                    # Normal mode preserves level fill; stressed uses executable side.
                    return "tp", float(bid if self.stressed() else tp), amb
                return "sl", float(bid if self.stressed() else sl), amb
            if sl_hit:
                return "sl", float(bid), "gap_through_sl" if bid < sl else None
            if tp_hit:
                return "tp", float(bid), None
        else:
            ask = q.ask
            sl_hit = sl is not None and ask >= sl
            tp_hit = tp is not None and ask <= tp
            if sl_hit and tp_hit:
                amb = "both_sl_tp_on_same_quote"
                if self.profile.both_touch_policy == "tp_first":
                    return "tp", float(ask if self.stressed() else tp), amb
                return "sl", float(ask if self.stressed() else sl), amb
            if sl_hit:
                return "sl", float(ask), "gap_through_sl" if ask > sl else None
            if tp_hit:
                return "tp", float(ask), None
        return None

    def _scan_position_bars(self, pos: Position, until: pd.Timestamp) -> None:
        store = self.market.get(pos.symbol, "1m")
        if store is None:
            self._emit(
                event_id=_eid("amb"),
                event_type=BrokerEventType.AMBIGUITY_FLAG,
                event_time=to_iso(until),
                symbol=pos.symbol,
                position_id=pos.position_id,
                ambiguity="missing_m1_store",
                reason_code="no_m1_data",
            )
            return
        bar_len = self._bar_length("1m")
        entry = parse_ts(pos.open_time)
        mode = self.mode()
        if mode == ExecutionMode.BAR_ONLY_CAUSAL:
            # Fill is at a bar open (≥ next after intent). Scan from that bar inclusive.
            scan_from = entry
        else:
            # LEGACY: skip partial entry minute when intent was inside the bar.
            entry_bar_open = entry.floor("min")
            if entry > entry_bar_open:
                if not pos.partial_entry_flagged:
                    pos.partial_entry_flagged = True
                    self._emit(
                        event_id=_eid("amb"),
                        event_type=BrokerEventType.AMBIGUITY_FLAG,
                        event_time=to_iso(entry),
                        symbol=pos.symbol,
                        position_id=pos.position_id,
                        ambiguity="partial_entry_bar_unobservable",
                        reason_code="partial_entry_bar_unobservable",
                        metadata={
                            "entry_time": to_iso(entry),
                            "entry_bar_open": to_iso(entry_bar_open),
                            "policy": "skip_partial_entry_bar",
                            "execution_mode": mode.value,
                        },
                    )
                scan_from = entry_bar_open + bar_len
            else:
                scan_from = entry_bar_open
        # Avoid re-scanning already processed bars
        if pos.last_scanned_to is not None and pos.last_scanned_to > scan_from:
            scan_from = pos.last_scanned_to
        bars = store.frame[
            (store.frame["timestamp"] >= scan_from) & (store.frame["timestamp"] <= until)
        ]
        if bars.empty:
            pos.last_scanned_to = until
            return
        for _, bar in bars.iterrows():
            if pos.position_id not in self.positions:
                return
            # For causal fills at bar open, do not treat the fill bar's full OHLC as
            # post-entry path if we somehow opened mid-bar (should not happen).
            hit = self._bar_exit(pos, bar)
            if hit is not None:
                reason, px, amb = hit
                self._close_position(pos, bar["timestamp"], px, reason, amb)
                return
        pos.last_scanned_to = until

    def _trigger_ohlc(self, pos: Position, bar: pd.Series) -> tuple[float, float, float, float]:
        """Map bar OHLC into trigger-side high/low/open/close given price basis + spread.

        Buy exits (SL/TP) trigger on bid; sell exits trigger on ask.
        """
        high, low, opn, close = (
            float(bar["high"]),
            float(bar["low"]),
            float(bar["open"]),
            float(bar["close"]),
        )
        spread = float(self.profile.spread_for(pos.symbol))
        basis = self.profile.bar_price_basis
        if basis == "unknown" and not self.profile.apply_spread_when_basis_unknown:
            return high, low, opn, close
        if pos.side == Side.BUY:
            # exit on bid
            if basis == "ask":
                return high - spread, low - spread, opn - spread, close - spread
            if basis == "mid":
                half = spread / 2.0
                return high - half, low - half, opn - half, close - half
            # bid or unknown-with-spread-as-mid-centered: for BUY bid≈bar when basis bid;
            # unknown + spread>0 uses mid-centered already in _side_prices; for triggers
            # with unknown and spread 0, identity.
            if basis == "unknown" and spread:
                half = spread / 2.0
                return high - half, low - half, opn - half, close - half
            return high, low, opn, close
        # SELL exits on ask
        if basis == "bid":
            return high + spread, low + spread, opn + spread, close + spread
        if basis == "mid" or (basis == "unknown" and spread):
            half = spread / 2.0
            return high + half, low + half, opn + half, close + half
        # ask basis (or unknown with zero spread): identity for sell triggers
        return high, low, opn, close

    def _bar_exit(
        self, pos: Position, bar: pd.Series
    ) -> Optional[tuple[str, float, Optional[str]]]:
        high, low, opn, close = self._trigger_ohlc(pos, bar)
        sl, tp = pos.sl, pos.tp
        sl_hit = tp_hit = False
        if pos.side == Side.BUY:
            if sl is not None and low <= sl:
                sl_hit = True
            if tp is not None and high >= tp:
                tp_hit = True
        else:
            if sl is not None and high >= sl:
                sl_hit = True
            if tp is not None and low <= tp:
                tp_hit = True

        if sl_hit and tp_hit:
            amb = "both_sl_tp_touched_same_m1"
            self._emit(
                event_id=_eid("amb"),
                event_type=BrokerEventType.AMBIGUITY_FLAG,
                event_time=to_iso(bar["timestamp"]),
                symbol=pos.symbol,
                position_id=pos.position_id,
                ambiguity=amb,
                metadata={
                    "policy": self.profile.both_touch_policy,
                    "bar_price_basis": self.profile.bar_price_basis,
                },
            )
            if self.profile.both_touch_policy == "tp_first":
                return "tp", float(tp), amb
            if self.profile.both_touch_policy == "flag_only":
                return None
            return "sl", float(sl), amb

        # gap through level at open (trigger-side open)
        if self.profile.gap_fill_at_open:
            if pos.side == Side.BUY and sl is not None and opn < sl:
                return "sl_gap", opn, "gap_through_sl"
            if pos.side == Side.SELL and sl is not None and opn > sl:
                return "sl_gap", opn, "gap_through_sl"
            if pos.side == Side.BUY and tp is not None and opn > tp:
                return "tp_gap", opn, "gap_through_tp"
            if pos.side == Side.SELL and tp is not None and opn < tp:
                return "tp_gap", opn, "gap_through_tp"

        if sl_hit:
            return "sl", float(sl), None
        if tp_hit:
            return "tp", float(tp), None
        return None

    def _close_position(
        self,
        pos: Position,
        when: pd.Timestamp,
        exit_price: float,
        reason: str,
        ambiguity: Optional[str],
        extra_meta: Optional[dict[str, Any]] = None,
    ) -> None:
        exit_side = Side.SELL if pos.side == Side.BUY else Side.BUY
        # For SL/TP level fills, use the level (already passed); still apply side for market_close
        px = float(exit_price)
        commission = self._commission(pos.volume)
        gross = self._gross_pnl(pos.symbol, pos.side, pos.volume, pos.open_price, px, when=when)
        if self.profile.swap_model == "schedule" and self.profile.swap_schedule_usd_per_lot_night:
            # Accrue any remaining midnights; charges already applied to balance via SWAP events.
            self._accrue_financing_to(when, only_position_id=pos.position_id)
            # Financing multiplier already applied at accrual time for schedule model.
            swap = float(pos.financing_accrued)
            self.balance += commission + gross
        else:
            swap = self._swap_charge(pos, when)
            if self.stressed() and self.stress_config is not None and swap:
                swap = round(swap * float(self.stress_config.financing.multiplier), 2)
            # zero model → swap 0; label unmodeled at report layer
            self.balance += commission + gross + swap
        # Find opening commission from events for trade record
        open_comm = 0.0
        for ev in self.events:
            if ev.position_id == pos.position_id and ev.event_type == BrokerEventType.FILL:
                open_comm = float(ev.commission or 0.0)
                break
        total_comm = open_comm + commission
        net = gross + total_comm + swap  # commissions/swap typically negative
        etype = (
            BrokerEventType.SL_HIT
            if reason.startswith("sl")
            else BrokerEventType.TP_HIT
            if reason.startswith("tp")
            else BrokerEventType.POSITION_CLOSED
        )
        meta = {
            "fill_evidence": pos.fill_evidence,
            "execution_mode": self.execution_mode,
            "adversity_mode": self.adversity_mode,
            "financing_model": self.profile.swap_model,
            "financing_coverage": self.stress_diagnostics.get("financing_coverage"),
        }
        if extra_meta:
            meta.update(extra_meta)
        meta["accounting_effect"] = "position_close"
        meta["canonical_accounting_event"] = True
        meta["accounting_note"] = (
            "Canonical position-close event. Exactly one balance/PnL booking per close. "
            "A preceding exit_filled event, if any, does not book PnL."
        )
        self._emit(
            event_id=_eid("x"),
            event_type=etype,
            event_time=to_iso(when),
            symbol=pos.symbol,
            side=exit_side,
            position_id=pos.position_id,
            price=px,
            quantity=pos.volume,
            commission=commission,
            swap=swap,
            profit=gross,
            reason_code=reason,
            ambiguity=ambiguity,
            metadata=meta,
        )
        self.trades.append(
            SimTrade(
                position_id=pos.position_id,
                symbol=pos.symbol,
                side=pos.side.value,
                volume=pos.volume,
                open_time=to_iso(pos.open_time),
                open_price=pos.open_price,
                close_time=to_iso(when),
                close_price=px,
                sl=pos.sl,
                tp=pos.tp,
                exit_reason=reason,
                commission=total_comm,
                swap=swap,
                gross_pnl=gross,
                net_pnl=net,
                ambiguity=ambiguity,
            )
        )
        del self.positions[pos.position_id]
        self.clock = when if self.clock is None else max(self.clock, when)
        self.record_portfolio_state(when, reason=f"position_closed:{reason}")

    def snapshot(self) -> dict[str, Any]:
        risk_summary = self.risk.summary()
        exposure = self.end_of_run_exposure()
        return {
            "engine_version": ENGINE_VERSION,
            "session_id": self.session_id,
            "execution_mode": self.execution_mode,
            "adversity_mode": self.adversity_mode,
            "stress_config": None if self.stress_config is None else self.stress_config.to_dict(),
            "stress_config_hash": None if self.stress_config is None else self.stress_config.config_hash(),
            "stress_diagnostics": dict(self.stress_diagnostics),
            "pending_exits": self.pending_exit_snapshots(),
            "exit_lifecycle": list(self.exit_lifecycle),
            "cost_ledger": list(self.cost_ledger),
            "end_of_run_exposure": exposure,
            "portfolio_risk": risk_summary,
            "equity_curve": [o.to_dict() for o in self.risk.observations],
            "occupancy_policy": self.occupancy_policy,
            "same_timestamp_policy": self.stress_diagnostics.get("same_timestamp_policy"),
            "global_quote_order": self.stress_diagnostics.get("global_quote_order"),
            "balance": self.balance,
            "ending_equity": risk_summary.get("ending_equity"),
            "n_open": len(self.positions),
            "n_closed_trades": len(self.trades),
            "n_events": len(self.events),
            "profile_id": self.profile.profile_id,
            "profile_version": self.profile.profile_version,
            "quotes_loaded": self.quotes is not None,
            "quote_manifests": list(self.quotes.manifests) if self.quotes else [],
            "clock": to_iso(self.clock) if self.clock is not None else None,
        }
