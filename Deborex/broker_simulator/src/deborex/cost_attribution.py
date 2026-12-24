"""Account-currency execution cost attribution (diagnostic; not a second PnL debit).

Costs are already embedded in fill prices / commissions / financing. This module
attributes those effects for reporting — it does not charge them again.

Formulas (conceptual):
  half_spread_price = (ask - bid) / 2
  baseline long entry cost_price = ask - mid = half_spread
  baseline long exit cost_price = mid - bid = half_spread
  incremental stress cost_price = stressed_executable - original_executable (signed adverse)
  slippage cost_price = adverse slippage delta magnitude

  cash_account = abs(price_diff) * volume * contract_size * conversion_to_account
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import pandas as pd

from deborex.instruments import get_instrument
from deborex.schemas import Side


OCCUPANCY_ALLOW_MULTIPLE = "allow_multiple_positions_per_symbol"
OCCUPANCY_ONE_AT_FILL = "one_open_position_per_symbol_at_fill"
VALID_OCCUPANCY = {OCCUPANCY_ALLOW_MULTIPLE, OCCUPANCY_ONE_AT_FILL}


def validate_occupancy_policy(policy: str) -> str:
    p = (policy or OCCUPANCY_ALLOW_MULTIPLE).strip()
    if p not in VALID_OCCUPANCY:
        raise ValueError(f"occupancy_policy must be one of {sorted(VALID_OCCUPANCY)}; got {policy!r}")
    return p


@dataclass
class CostComponent:
    name: str
    price_units: float
    source_currency: str
    account_currency: str
    amount_account: Optional[float]
    conversion_ok: bool
    conversion_meta: dict[str, Any] = field(default_factory=dict)
    unit_note: str = "account_currency_cash_equivalent_attribution"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "price_units": self.price_units,
            "source_currency": self.source_currency,
            "account_currency": self.account_currency,
            "amount_account": self.amount_account,
            "conversion_ok": self.conversion_ok,
            "conversion_meta": self.conversion_meta,
            "unit_note": self.unit_note,
        }


def _price_to_account_cash(
    *,
    symbol: str,
    price_diff: float,
    volume: float,
    when: Optional[pd.Timestamp],
    quote_to_account: Callable,
    account_currency: str,
    pair_exit: Optional[float],
) -> tuple[Optional[float], bool, dict[str, Any], str]:
    spec = get_instrument(symbol)
    quote_ccy = spec.quote
    cash_quote = abs(float(price_diff)) * float(volume) * float(spec.contract_size)
    amt, ok, meta = quote_to_account(
        quote_ccy,
        cash_quote,
        when=when,
        pair_exit=pair_exit,
        pair_base=spec.base,
    )
    if not ok:
        return None, False, meta, quote_ccy
    return float(amt), True, meta, quote_ccy


def quote_path_full_spread_widening_price_units(
    raw_bid: float, raw_ask: float, exec_bid: float, exec_ask: float
) -> float:
    """Full-spread widening on one processed quote (both sides).

    ``max(0, (exec_ask-exec_bid) - (raw_ask-raw_bid))``.

    This is a quote-path diagnostic. It is not the per-fill executable-side
    incremental cost, which is ``max(0, stressed_executable - raw_executable)``
    on the side actually traded and only on fills.
    """
    raw_full = float(raw_ask) - float(raw_bid)
    exec_full = float(exec_ask) - float(exec_bid)
    return max(0.0, exec_full - raw_full)


def attribute_fill_costs(
    *,
    symbol: str,
    side: Side,
    volume: float,
    raw_bid: float,
    raw_ask: float,
    exec_bid: float,
    exec_ask: float,
    fill_price: float,
    kind: str,  # entry | stop_exit | take_profit_exit | other_exit
    when: Optional[pd.Timestamp],
    quote_to_account: Callable,
    account_currency: str = "USD",
    slippage_price_delta: float = 0.0,
) -> dict[str, Any]:
    """Decompose fill into baseline spread / incremental stress / slippage (account ccy)."""
    mid = (float(raw_bid) + float(raw_ask)) / 2.0
    is_buy = side == Side.BUY
    raw_exec = float(raw_ask if is_buy else raw_bid)
    stressed_exec = float(exec_ask if is_buy else exec_bid)
    # Baseline half-spread vs mid (always non-negative attribution of market spread).
    baseline_price = abs(raw_exec - mid)
    # Incremental stress: how much worse than original executable side.
    if is_buy:
        incr_price = max(0.0, stressed_exec - raw_exec)
    else:
        incr_price = max(0.0, raw_exec - stressed_exec)
    slip_price = abs(float(slippage_price_delta))

    pair_exit = float(fill_price)
    base_amt, base_ok, base_meta, src = _price_to_account_cash(
        symbol=symbol,
        price_diff=baseline_price,
        volume=volume,
        when=when,
        quote_to_account=quote_to_account,
        account_currency=account_currency,
        pair_exit=pair_exit,
    )
    incr_amt, incr_ok, incr_meta, _ = _price_to_account_cash(
        symbol=symbol,
        price_diff=incr_price,
        volume=volume,
        when=when,
        quote_to_account=quote_to_account,
        account_currency=account_currency,
        pair_exit=pair_exit,
    )
    slip_amt, slip_ok, slip_meta, _ = _price_to_account_cash(
        symbol=symbol,
        price_diff=slip_price,
        volume=volume,
        when=when,
        quote_to_account=quote_to_account,
        account_currency=account_currency,
        pair_exit=pair_exit,
    )
    coverage = "OK" if (base_ok and incr_ok and slip_ok) else "COST_CONVERSION_INCOMPLETE"
    return {
        "kind": kind,
        "symbol": symbol,
        "side": side.value if hasattr(side, "value") else str(side),
        "volume": volume,
        "raw_mid": mid,
        "raw_executable": raw_exec,
        "stressed_executable": stressed_exec,
        "fill_price": fill_price,
        "account_currency": account_currency,
        "coverage": coverage,
        "baseline_half_spread_cost": CostComponent(
            "baseline_half_spread_cost",
            baseline_price,
            src,
            account_currency,
            base_amt,
            base_ok,
            base_meta,
        ).to_dict(),
        "incremental_stress_spread_cost": CostComponent(
            "incremental_stress_spread_cost",
            incr_price,
            src,
            account_currency,
            incr_amt,
            incr_ok,
            incr_meta,
        ).to_dict(),
        "additional_slippage_cost": CostComponent(
            "additional_slippage_cost",
            slip_price,
            src,
            account_currency,
            slip_amt,
            slip_ok,
            slip_meta,
        ).to_dict(),
        "note": (
            "Attribution of costs already embedded in fill prices; "
            "not an additional cash debit on top of execution PnL."
        ),
    }
