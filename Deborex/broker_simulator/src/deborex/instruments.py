"""Instrument specifications — explicit, no silent FX assumptions."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class InstrumentSpec:
    symbol: str
    base: str
    quote: str
    contract_size: float = 100_000.0
    min_lot: float = 0.01
    lot_step: float = 0.01
    tick_size: float = 0.00001
    digits: int = 5
    pip_size: float = 0.0001
    margin_rate: float = 0.002  # 1:500 → 0.002 of notional in account ccy approx
    known: bool = True
    notes: str = ""


# Common FX defaults. JPY pairs use 0.001 pip / 3 digits display typically.
_JPY = {"tick_size": 0.001, "digits": 3, "pip_size": 0.01}


def _split(sym: str) -> tuple[str, str]:
    # Must NOT strip every "X" — that corrupts USDMXN → USDMN, etc.
    s = normalize_symbol(sym)
    if len(s) == 6 and s.isalpha():
        return s[:3], s[3:]
    raise ValueError(f"Cannot parse base/quote from symbol {sym}")


def normalize_symbol(symbol: str) -> str:
    """Canonical for Deborex: bare 6-letter FX (EURUSD), no =X / trailing X."""
    s = symbol.strip().upper().replace("=X", "")
    if s.endswith("X") and len(s) == 7:
        s = s[:-1]
    return s


def get_instrument(symbol: str) -> InstrumentSpec:
    sym = normalize_symbol(symbol)
    try:
        base, quote = _split(sym)
    except ValueError:
        return InstrumentSpec(
            symbol=sym, base="???", quote="???", known=False, notes="unparsed symbol"
        )
    kwargs: dict = {}
    if "JPY" in (base, quote):
        kwargs.update(_JPY)
    # Exotic high-price quotes still 5 digits usually
    return InstrumentSpec(symbol=sym, base=base, quote=quote, **kwargs)


def round_to_tick(price: float, spec: InstrumentSpec) -> float:
    if spec.tick_size <= 0:
        return price
    ticks = round(price / spec.tick_size)
    return round(ticks * spec.tick_size, spec.digits)
