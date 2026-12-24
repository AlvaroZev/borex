"""Chronological portfolio risk metrics — equity drawdown and margin utilization.

Conventions (explicit):
- balance: realized cash (commissions/financing/closed PnL applied).
- equity: balance + mark-to-market floating PnL on open positions.
- Floating mark uses executable exit side when a bid/ask mark is available
  (long → bid, short → ask); otherwise mid/last mark; else open_price (coverage flagged).
- drawdown_abs_t = running_peak_equity_t - equity_t
- drawdown_pct_t = drawdown_abs_t / running_peak_equity_t  (null if peak <= 0)
- used_margin = sum(volume * contract_size * mark_price * margin_rate) converted to account ccy
  using InstrumentSpec.margin_rate already in the repo (not invented leverage tables).
- margin_utilization = used_margin / equity when equity > 0; else null.
- margin_level_pct = 100 * equity / used_margin when used_margin > 0; else null.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd

from deborex.instruments import get_instrument, normalize_symbol
from deborex.schemas import Side
from deborex.timeutil import to_iso


@dataclass
class EquityObservation:
    event_time: str
    balance: float
    floating_pnl: float
    equity: float
    used_margin: float
    margin_utilization: Optional[float]
    margin_level_pct: Optional[float]
    n_open: int
    gross_exposure: Optional[float]
    reason: str = "snapshot"

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_time": self.event_time,
            "balance": self.balance,
            "floating_pnl": self.floating_pnl,
            "equity": self.equity,
            "used_margin": self.used_margin,
            "margin_utilization": self.margin_utilization,
            "margin_level_pct": self.margin_level_pct,
            "n_open": self.n_open,
            "gross_exposure": self.gross_exposure,
            "reason": self.reason,
        }


@dataclass
class PortfolioRiskState:
    """Mutable chronological risk accumulator owned by BrokerEngine."""

    observations: list[EquityObservation] = field(default_factory=list)
    # Equity (MTM) drawdown
    peak_equity: float = 0.0
    peak_equity_time: Optional[str] = None
    trough_equity: float = 0.0
    trough_equity_time: Optional[str] = None
    max_drawdown_abs: float = 0.0
    max_drawdown_pct: Optional[float] = None
    max_drawdown_peak_time: Optional[str] = None
    max_drawdown_trough_time: Optional[str] = None
    # Balance-only drawdown (realized)
    peak_balance: float = 0.0
    peak_balance_time: Optional[str] = None
    max_balance_drawdown_abs: float = 0.0
    max_balance_drawdown_pct: Optional[float] = None
    # Margin
    max_used_margin: float = 0.0
    max_margin_utilization: Optional[float] = None
    min_margin_level_pct: Optional[float] = None
    max_open_positions: int = 0
    max_gross_exposure: Optional[float] = None
    liquidation_events: list[dict[str, Any]] = field(default_factory=list)
    equity_breach_observations: list[dict[str, Any]] = field(default_factory=list)
    equity_breach_detected: bool = False
    _equity_breach_open: bool = False
    wipeout_detected: bool = False
    # Coverage
    margin_coverage: str = "MARGIN_MODELED_FROM_INSTRUMENT_SPEC"
    conversion_coverage: str = "CONVERSION_PENDING"
    mark_coverage: str = "MARK_PENDING"
    marks_missing_count: int = 0
    conversion_missing_count: int = 0

    def seed(self, *, when: str, starting_balance: float) -> None:
        bal = float(starting_balance)
        self.peak_equity = bal
        self.peak_equity_time = when
        self.trough_equity = bal
        self.trough_equity_time = when
        self.peak_balance = bal
        self.peak_balance_time = when
        self.record(
            when=when,
            balance=bal,
            floating_pnl=0.0,
            used_margin=0.0,
            gross_exposure=0.0,
            n_open=0,
            reason="initial",
            marks_complete=True,
        )

    def record(
        self,
        *,
        when: str,
        balance: float,
        floating_pnl: float,
        used_margin: float,
        gross_exposure: Optional[float],
        n_open: int,
        reason: str,
        marks_complete: bool,
    ) -> EquityObservation:
        equity = float(balance) + float(floating_pnl)
        util: Optional[float]
        level: Optional[float]
        if used_margin < 0:
            used_margin = 0.0
        if equity > 0 and used_margin > 0:
            util = float(used_margin) / float(equity)
            level = 100.0 * float(equity) / float(used_margin)
        elif used_margin == 0:
            util = 0.0 if n_open == 0 else None
            level = None if n_open > 0 else None
        else:
            # equity <= 0 with open risk
            util = None
            level = 0.0 if used_margin > 0 else None

        if not marks_complete:
            self.marks_missing_count += 1
            self.mark_coverage = "MARK_PARTIAL_OR_MISSING"
        elif self.mark_coverage == "MARK_PENDING":
            self.mark_coverage = "MARK_FROM_EXECUTABLE_OR_MID"

        obs = EquityObservation(
            event_time=when,
            balance=float(balance),
            floating_pnl=float(floating_pnl),
            equity=equity,
            used_margin=float(used_margin),
            margin_utilization=util,
            margin_level_pct=level,
            n_open=int(n_open),
            gross_exposure=None if gross_exposure is None else float(gross_exposure),
            reason=reason,
        )
        self.observations.append(obs)

        # Equity peak / trough / drawdown
        if equity > self.peak_equity:
            self.peak_equity = equity
            self.peak_equity_time = when
        if equity < self.trough_equity:
            self.trough_equity = equity
            self.trough_equity_time = when
        dd = self.peak_equity - equity
        if dd > self.max_drawdown_abs:
            self.max_drawdown_abs = dd
            self.max_drawdown_peak_time = self.peak_equity_time
            self.max_drawdown_trough_time = when
            self.max_drawdown_pct = (
                None if self.peak_equity <= 0 else dd / self.peak_equity
            )

        # Balance drawdown
        if balance > self.peak_balance:
            self.peak_balance = balance
            self.peak_balance_time = when
        bdd = self.peak_balance - balance
        if bdd > self.max_balance_drawdown_abs:
            self.max_balance_drawdown_abs = bdd
            self.max_balance_drawdown_pct = (
                None if self.peak_balance <= 0 else bdd / self.peak_balance
            )

        # Margin peaks
        if used_margin > self.max_used_margin:
            self.max_used_margin = used_margin
        if util is not None:
            if self.max_margin_utilization is None or util > self.max_margin_utilization:
                self.max_margin_utilization = util
        if level is not None:
            if self.min_margin_level_pct is None or level < self.min_margin_level_pct:
                self.min_margin_level_pct = level
        if n_open > self.max_open_positions:
            self.max_open_positions = n_open
        if gross_exposure is not None:
            if self.max_gross_exposure is None or gross_exposure > self.max_gross_exposure:
                self.max_gross_exposure = gross_exposure

        if equity <= 0:
            self.wipeout_detected = True
            self.equity_breach_detected = True
            if not self._equity_breach_open:
                # One observation per transition into nonpositive equity.
                # Later snapshots of the same breach are not additional liquidations.
                self._equity_breach_open = True
                self.equity_breach_observations.append(
                    {
                        "event_time": when,
                        "equity": equity,
                        "balance": balance,
                        "used_margin": used_margin,
                        "reason": reason,
                        "kind": "account_wipeout_equity_nonpositive",
                        "equity_breach_detected": True,
                        "broker_margin_call": "NOT_MODELED",
                        "forced_liquidation": "NOT_MODELED",
                        "position_closed": False,
                    }
                )
        else:
            self._equity_breach_open = False
        return obs

    def summary(self) -> dict[str, Any]:
        last = self.observations[-1] if self.observations else None
        return {
            "drawdown_convention": {
                "equity_drawdown_abs": "running_peak_equity - equity",
                "equity_drawdown_pct": "equity_drawdown_abs / running_peak_equity",
                "balance_drawdown_abs": "running_peak_balance - balance",
                "note": "Equity MTM drawdown is distinct from realized balance drawdown.",
            },
            "margin_convention": {
                "notional_quote_ccy": "volume * contract_size * mark  (quote currency)",
                "used_margin_quote_ccy": "notional_quote_ccy * margin_rate",
                "used_margin_account_ccy": "convert(used_margin_quote_ccy → account currency)",
                "margin_utilization": "used_margin_account / equity (null if undefined)",
                "margin_level_pct": "100 * equity / used_margin_account (null if used_margin==0)",
                "source": "InstrumentSpec.margin_rate / contract_size; conversion via USD cross or USD-quoted pair",
                "missing_conversion_policy": "do not invent rates; do not report zero margin; flag CONVERSION_UNAVAILABLE",
            },
            "initial_equity": None if not self.observations else self.observations[0].equity,
            "ending_balance": None if last is None else last.balance,
            "ending_equity": None if last is None else last.equity,
            "ending_floating_pnl": None if last is None else last.floating_pnl,
            "peak_equity": self.peak_equity,
            "peak_equity_time": self.peak_equity_time,
            "lowest_equity": self.trough_equity,
            "lowest_equity_time": self.trough_equity_time,
            "max_drawdown_abs": self.max_drawdown_abs,
            "max_drawdown_pct": self.max_drawdown_pct,
            "max_drawdown_peak_time": self.max_drawdown_peak_time,
            "max_drawdown_trough_time": self.max_drawdown_trough_time,
            "max_balance_drawdown_abs": self.max_balance_drawdown_abs,
            "max_balance_drawdown_pct": self.max_balance_drawdown_pct,
            "max_used_margin": self.max_used_margin,
            "max_margin_utilization": self.max_margin_utilization,
            "min_margin_level_pct": self.min_margin_level_pct,
            "max_open_positions": self.max_open_positions,
            "max_gross_exposure": self.max_gross_exposure,
            "equity_breach_detected": self.equity_breach_detected,
            "equity_breach_observations": list(self.equity_breach_observations),
            "equity_breach_count": len(self.equity_breach_observations),
            "broker_margin_call": "NOT_MODELED",
            "forced_liquidation": "NOT_MODELED",
            "liquidation_events_deprecated": True,
            "liquidation_events_note": (
                "Deprecated alias of equity_breach_observations. These rows record that equity "
                "was nonpositive. They are not broker margin calls, forced liquidations, or "
                "canonical position closes. Repeated snapshots of the same breach are not repeated rows."
            ),
            "liquidation_events": list(self.equity_breach_observations),
            "wipeout_detected": self.wipeout_detected,
            "n_equity_observations": len(self.observations),
            "margin_coverage": self.margin_coverage,
            "conversion_coverage": self.conversion_coverage,
            "mark_coverage": self.mark_coverage,
            "marks_missing_count": self.marks_missing_count,
            "conversion_missing_count": self.conversion_missing_count,
        }


@dataclass
class MarkQuote:
    bid: float
    ask: float
    source: str  # executable | mid | open_price_fallback


def position_mark_price(side: Side, mark: MarkQuote) -> float:
    if side == Side.BUY:
        return float(mark.bid)
    return float(mark.ask)


@dataclass
class PositionRiskContribution:
    floating_pnl_account: Optional[float]
    used_margin_account: Optional[float]
    gross_exposure_account: Optional[float]
    mark_ok: bool
    conversion_ok: bool
    instrument_known: bool
    quote_currency: str
    account_currency: str
    notional_quote_ccy: float
    conversion_meta: dict[str, Any] = field(default_factory=dict)
    coverage: str = "OK"


def compute_position_floating_and_margin(
    *,
    symbol: str,
    side: Side,
    volume: float,
    open_price: float,
    mark: Optional[MarkQuote],
    quote_to_account,
    when: Optional[pd.Timestamp],
    account_currency: str = "USD",
) -> PositionRiskContribution:
    """Compute floating PnL and margin in *account currency*.

    Formula units:
    - mark price: quote currency units per base unit
    - notional_quote = volume * contract_size * mark  → denominated in quote currency
    - used_margin_quote = notional_quote * margin_rate → still quote currency
    - conversion via quote_to_account → account currency

    quote_to_account must return (converted_amount, ok, meta). Never silently
    treat an unconverted quote-currency amount as account currency.
    """
    spec = get_instrument(symbol)
    acct = (account_currency or "USD").upper()
    mark_ok = mark is not None and mark.source != "open_price_fallback"
    if mark is None:
        mq = MarkQuote(bid=open_price, ask=open_price, source="open_price_fallback")
        mark_ok = False
    else:
        mq = mark
    px = position_mark_price(side, mq)
    diff = (px - open_price) if side == Side.BUY else (open_price - px)
    pnl_quote = diff * spec.contract_size * float(volume)
    notional_quote = abs(spec.contract_size * float(volume) * float(px))

    if not spec.known:
        return PositionRiskContribution(
            floating_pnl_account=None,
            used_margin_account=None,
            gross_exposure_account=None,
            mark_ok=mark_ok,
            conversion_ok=False,
            instrument_known=False,
            quote_currency=spec.quote,
            account_currency=acct,
            notional_quote_ccy=notional_quote,
            coverage="INSTRUMENT_SPEC_UNKNOWN",
        )

    floating_amt, floating_ok, floating_meta = quote_to_account(
        spec.quote, pnl_quote, when=when, pair_exit=px, pair_base=spec.base
    )
    notional_amt, notional_ok, notional_meta = quote_to_account(
        spec.quote, notional_quote, when=when, pair_exit=px, pair_base=spec.base
    )
    conversion_ok = bool(floating_ok and notional_ok)
    if not conversion_ok:
        return PositionRiskContribution(
            floating_pnl_account=None if not floating_ok else float(floating_amt),
            used_margin_account=None,
            gross_exposure_account=None if not notional_ok else abs(float(notional_amt)),
            mark_ok=mark_ok,
            conversion_ok=False,
            instrument_known=True,
            quote_currency=spec.quote,
            account_currency=acct,
            notional_quote_ccy=notional_quote,
            conversion_meta={"floating": floating_meta, "notional": notional_meta},
            coverage="MARGIN_CONVERSION_UNAVAILABLE",
        )
    used = abs(float(notional_amt)) * float(spec.margin_rate)
    return PositionRiskContribution(
        floating_pnl_account=float(floating_amt),
        used_margin_account=used,
        gross_exposure_account=abs(float(notional_amt)),
        mark_ok=mark_ok,
        conversion_ok=True,
        instrument_known=True,
        quote_currency=spec.quote,
        account_currency=acct,
        notional_quote_ccy=notional_quote,
        conversion_meta={"floating": floating_meta, "notional": notional_meta},
        coverage="OK",
    )


def normalize_symbol_key(symbol: str) -> str:
    return normalize_symbol(symbol)


def observation_time(ts) -> str:
    if isinstance(ts, str):
        return ts
    return to_iso(ts)
