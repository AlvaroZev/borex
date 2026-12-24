"""Versioned broker execution profile — global rules only, no per-trade tuning."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class BrokerProfile:
    profile_id: str = "icmarkets_raw_demo_v1"
    profile_version: str = "1.1.0"
    account_currency: str = "USD"
    # Evidence from Oct5+ deals: ~$3.5 per lot per side (0.26 lot → $0.91)
    commission_per_lot_per_side: float = 3.5
    # Spread model when bars are bid-only / unknown: apply half-spread in price units
    # Default 0 until calibrated — do not invent spread to fit P&L.
    # Never stack on top of observed bid/ask quotes.
    default_spread_price: float = 0.0
    spread_by_symbol: dict[str, float] = field(default_factory=dict)
    spread_source_kind: str = "none"  # none | measured | model_assumption
    spread_source_id: str = ""
    # Intrabar policy when both SL and TP touched in same M1 bar
    both_touch_policy: str = "sl_first"  # sl_first | tp_first | flag_only
    # Gap policy: if bar opens beyond SL/TP, fill at open (broker gap fill)
    gap_fill_at_open: bool = True
    # Slippage in price units (0 = none); do not tune per trade
    slippage_price: float = 0.0
    # Order eligibility latency after intent timestamp
    latency_ms: int = 0
    leverage: float = 500.0
    contract_size: float = 100_000.0
    # Price basis assumption for utc_v2 bars: bid | ask | mid | unknown
    bar_price_basis: str = "unknown"
    # If basis unknown: treat OHLC as tradeable mid and apply spread_by_symbol
    apply_spread_when_basis_unknown: bool = True
    # Financing: explicit model. "zero" until a schedule is evidenced; "schedule" uses card.
    # Never passthrough per-trade observed swap from validation outcomes.
    swap_model: str = "zero"
    # Optional instrument/side schedule: symbol -> {"buy": usd_per_lot_per_night, "sell": ...}
    swap_schedule_usd_per_lot_night: dict[str, dict[str, float]] = field(default_factory=dict)
    # Triple-witching / weekend multiplier applied on configured weekdays (0=Mon..6=Sun)
    swap_rollover_multiplier_weekdays: dict[int, float] = field(default_factory=dict)
    # Execution mode default for new sessions (CLI may override)
    execution_mode: str = "BAR_ONLY_CAUSAL"
    notes: list[str] = field(default_factory=list)

    def spread_for(self, symbol: str) -> float:
        return float(self.spread_by_symbol.get(symbol, self.default_spread_price))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "BrokerProfile":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def commission_coverage_status(profile: "BrokerProfile") -> dict[str, Any]:
    """Classify the commission model actually configured on a profile instance.

    Semantics established in this repository (not re-measured from deal files here):
    - ``commission_per_lot_per_side`` is USD per lot **per side**.
    - The engine charges it once on the opening fill and once on the closing fill.
    - Round-turn cash per lot is therefore ``2 * commission_per_lot_per_side``.
      A remembered "$7/lot" figure is that identity when the profile rate is 3.5;
      it is not a separate configured round-turn schedule.

    Status:
    - COMMISSION_COVERAGE_INCOMPLETE: rate missing (None).
    - COMMISSION_KNOWN_ZERO: rate is explicitly 0 (deliberate zero, including test fixtures).
    - COMMISSION_MODELED: a nonzero per-side rate is configured on the profile object.
    """
    rate = profile.commission_per_lot_per_side
    if rate is None:
        return {
            "status": "COMMISSION_COVERAGE_INCOMPLETE",
            "commission_per_lot_per_side": None,
            "convention": "unknown",
            "round_turn_usd_per_lot": None,
            "source": "BrokerProfile.commission_per_lot_per_side",
            "deal_audit_reexecuted_this_task": False,
        }
    rate_f = float(rate)
    if rate_f == 0.0:
        status = "COMMISSION_KNOWN_ZERO"
    else:
        status = "COMMISSION_MODELED"
    return {
        "status": status,
        "commission_per_lot_per_side": rate_f,
        "convention": "per_side_charged_on_open_fill_and_on_close_fill",
        "round_turn_usd_per_lot": 2.0 * rate_f,
        "currency": profile.account_currency,
        "source": "BrokerProfile.commission_per_lot_per_side",
        "profile_id": profile.profile_id,
        "profile_version": profile.profile_version,
        "deal_audit_reexecuted_this_task": False,
        "note": (
            "Rate and per-side convention come from the loaded profile object and engine "
            "accounting. This task does not re-open historical deal imports."
        ),
    }


def default_icmarkets_demo_profile() -> BrokerProfile:
    return BrokerProfile(
        execution_mode="BAR_ONLY_CAUSAL",
        notes=[
            "Commission ~3.5 USD/lot/side from deal-level median (see COMMISSION_AUDIT); rounded to 2dp.",
            "Bar price basis for utc_v2 parquet is UNKNOWN — spread defaults to 0 until evidenced.",
            "both_touch_policy=sl_first is a documented baseline, not proven universal broker law.",
            "swap_model=zero until an instrument/side schedule is evidenced independently (not per-trade).",
            "Entry SL/TP from entry orders only; final Positions SL/TP are not auto-injected.",
            "Default execution_mode=BAR_ONLY_CAUSAL for new research; use LEGACY_BAR_RECONCILIATION only to reproduce Iter2/3.",
        ]
    )
