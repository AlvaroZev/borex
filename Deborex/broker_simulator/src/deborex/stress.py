"""Adverse execution stress overlay — independent of ExecutionMode (quote/bar).

Normal mode bypasses every transform. Parameters are hypothetical engineering
assumptions, not measured broker rules. Raw quotes are never mutated.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Optional, Sequence

import pandas as pd

from deborex.quotes import QuoteEvent
from deborex.schemas import Side
from deborex.timeutil import parse_ts, to_iso


ADVERSITY_NORMAL = "normal"
ADVERSITY_STRESSED = "stressed"
VALID_ADVERSITY = {ADVERSITY_NORMAL, ADVERSITY_STRESSED}

ILLUSTRATIVE = "illustrative_not_calibrated"


@dataclass
class NearStopStress:
    enabled: bool = True
    max_multiplier: float = 1.5
    proximity_band_spreads: float = 8.0
    power: float = 1.0

    def validate(self) -> None:
        if self.max_multiplier < 1.0:
            raise ValueError(
                f"near_stop.max_multiplier must be >= 1.0 (adverse-only); got {self.max_multiplier}"
            )
        if self.proximity_band_spreads <= 0:
            raise ValueError("near_stop.proximity_band_spreads must be > 0")
        if self.power <= 0:
            raise ValueError("near_stop.power must be > 0")


@dataclass
class GlobalSpreadShock:
    start: str
    end: str
    multiplier: float

    def validate(self) -> None:
        if self.multiplier < 1.0:
            raise ValueError(
                f"global_shocks.multiplier must be >= 1.0 (adverse-only); got {self.multiplier}"
            )
        if parse_ts(self.end) < parse_ts(self.start):
            raise ValueError(f"global_shocks end before start: {self.start} > {self.end}")


@dataclass
class SlippageStress:
    entry_spreads: float = 0.0
    stop_exit_spreads: float = 0.0
    take_profit_exit_spreads: float = 0.0
    other_exit_spreads: float = 0.0

    def validate(self) -> None:
        for name, val in asdict(self).items():
            if float(val) < 0:
                raise ValueError(f"slippage.{name} must be >= 0; got {val}")


@dataclass
class DelayStress:
    entry_quote_events: int = 0
    stop_exit_quote_events: int = 0
    take_profit_exit_quote_events: int = 0
    other_exit_quote_events: int = 0

    def validate(self) -> None:
        for name, val in asdict(self).items():
            if int(val) < 0:
                raise ValueError(f"delay.{name} must be >= 0; got {val}")


@dataclass
class FinancingStress:
    multiplier: float = 1.0

    def validate(self) -> None:
        if self.multiplier < 0:
            raise ValueError(f"financing.multiplier must be >= 0; got {self.multiplier}")


@dataclass
class StressConfig:
    """Full stressed-mode parameter set. Ignored when adversity_mode=normal."""

    preset: Optional[str] = None
    label: str = ILLUSTRATIVE
    global_spread_multiplier: float = 1.0
    symbol_spread_multipliers: dict[str, float] = field(default_factory=dict)
    near_stop: NearStopStress = field(default_factory=NearStopStress)
    global_shocks: list[GlobalSpreadShock] = field(default_factory=list)
    slippage: SlippageStress = field(default_factory=SlippageStress)
    delay: DelayStress = field(default_factory=DelayStress)
    financing: FinancingStress = field(default_factory=FinancingStress)

    def validate(self, *, known_symbols: Optional[Iterable[str]] = None) -> None:
        if self.global_spread_multiplier < 1.0:
            raise ValueError(
                f"global_spread_multiplier must be >= 1.0 (adverse-only); got {self.global_spread_multiplier}"
            )
        for sym, mult in self.symbol_spread_multipliers.items():
            if float(mult) < 1.0:
                raise ValueError(
                    f"symbol_spread_multipliers[{sym}] must be >= 1.0; got {mult}"
                )
            if known_symbols is not None and sym not in set(known_symbols):
                raise ValueError(
                    f"symbol_spread_multipliers references unknown symbol {sym!r}; "
                    f"known={sorted(known_symbols)}"
                )
        self.near_stop.validate()
        self.slippage.validate()
        self.delay.validate()
        self.financing.validate()
        for shock in self.global_shocks:
            shock.validate()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    def config_hash(self) -> str:
        blob = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StressConfig":
        d = dict(data)
        near = d.pop("near_stop", None) or {}
        slip = d.pop("slippage", None) or {}
        delay = d.pop("delay", None) or {}
        fin = d.pop("financing", None) or {}
        shocks = d.pop("global_shocks", None) or []
        # accept nested spread block from conceptual YAML
        spread = d.pop("spread", None) or {}
        if spread:
            if "global_multiplier" in spread:
                d["global_spread_multiplier"] = spread["global_multiplier"]
            if "symbol_multipliers" in spread:
                d["symbol_spread_multipliers"] = spread["symbol_multipliers"]
            if "near_stop" in spread:
                near = spread["near_stop"]
            if "global_shocks" in spread:
                shocks = spread["global_shocks"]
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        base = {k: v for k, v in d.items() if k in known}
        return cls(
            **base,
            near_stop=NearStopStress(**{k: v for k, v in near.items() if k in NearStopStress.__dataclass_fields__}),
            slippage=SlippageStress(**{k: v for k, v in slip.items() if k in SlippageStress.__dataclass_fields__}),
            delay=DelayStress(**{k: v for k, v in delay.items() if k in DelayStress.__dataclass_fields__}),
            financing=FinancingStress(**{k: v for k, v in fin.items() if k in FinancingStress.__dataclass_fields__}),
            global_shocks=[
                GlobalSpreadShock(**s) if isinstance(s, dict) else s for s in shocks
            ],
        )


# Starter presets — explicitly uncalibrated.
PRESETS: dict[str, StressConfig] = {
    "mild": StressConfig(
        preset="mild",
        near_stop=NearStopStress(max_multiplier=1.25, proximity_band_spreads=8.0, power=1.0),
        slippage=SlippageStress(0.0, 0.0, 0.0, 0.0),
        delay=DelayStress(0, 0, 0, 0),
    ),
    "moderate": StressConfig(
        preset="moderate",
        near_stop=NearStopStress(max_multiplier=1.50, proximity_band_spreads=8.0, power=1.0),
        slippage=SlippageStress(0.10, 0.25, 0.25, 0.25),
        delay=DelayStress(0, 1, 0, 0),
    ),
    "severe": StressConfig(
        preset="severe",
        near_stop=NearStopStress(max_multiplier=2.00, proximity_band_spreads=8.0, power=1.0),
        slippage=SlippageStress(0.25, 0.50, 0.50, 0.50),
        delay=DelayStress(0, 1, 1, 1),
    ),
    "tail": StressConfig(
        preset="tail",
        near_stop=NearStopStress(max_multiplier=2.00, proximity_band_spreads=8.0, power=1.0),
        slippage=SlippageStress(0.50, 1.00, 1.00, 1.00),
        delay=DelayStress(1, 2, 2, 2),
    ),
}


def stress_preset(name: str) -> StressConfig:
    key = name.strip().lower()
    if key not in PRESETS:
        raise ValueError(f"Unknown stress preset {name!r}; known={sorted(PRESETS)}")
    # return a copy via from_dict so callers can mutate safely
    return StressConfig.from_dict(PRESETS[key].to_dict())


def validate_adversity_mode(mode: str) -> str:
    m = (mode or ADVERSITY_NORMAL).strip().lower()
    if m not in VALID_ADVERSITY:
        raise ValueError(f"adversity_mode must be one of {sorted(VALID_ADVERSITY)}; got {mode!r}")
    return m


# Stress dimensions causally supported per ExecutionMode (data methodology axis).
# adversity_mode is independent; this map only says which stress knobs are meaningful.
STRESS_SUPPORT_BY_EXECUTION_MODE: dict[str, dict[str, bool]] = {
    "QUOTE_REPLAY": {
        "spread_global": True,
        "spread_symbol": True,
        "near_stop": True,
        "global_shocks": True,
        "slippage": True,
        "delay_quote_events": True,
        "gap_through": True,
        "financing_multiplier": True,
    },
    "BAR_ONLY_CAUSAL": {
        "spread_global": False,
        "spread_symbol": False,
        "near_stop": False,
        "global_shocks": False,
        "slippage": False,
        "delay_quote_events": False,
        "gap_through": False,
        "financing_multiplier": True,
    },
    "LEGACY_BAR_RECONCILIATION": {
        "spread_global": False,
        "spread_symbol": False,
        "near_stop": False,
        "global_shocks": False,
        "slippage": False,
        "delay_quote_events": False,
        "gap_through": False,
        "financing_multiplier": True,
    },
}


def stress_support_matrix(execution_mode: str) -> dict[str, bool]:
    mode = str(execution_mode)
    if mode not in STRESS_SUPPORT_BY_EXECUTION_MODE:
        raise ValueError(f"Unknown execution_mode for stress support: {execution_mode!r}")
    return dict(STRESS_SUPPORT_BY_EXECUTION_MODE[mode])


def unsupported_stress_dimensions(cfg: StressConfig, execution_mode: str) -> list[str]:
    """Return requested nonzero/enabled stress dims that the execution mode cannot support."""
    support = stress_support_matrix(execution_mode)
    bad: list[str] = []
    if cfg.global_spread_multiplier != 1.0 and not support["spread_global"]:
        bad.append("spread_global")
    if cfg.symbol_spread_multipliers and not support["spread_symbol"]:
        bad.append("spread_symbol")
    if cfg.near_stop.enabled and cfg.near_stop.max_multiplier > 1.0 and not support["near_stop"]:
        bad.append("near_stop")
    if cfg.global_shocks and not support["global_shocks"]:
        bad.append("global_shocks")
    slip = cfg.slippage
    if (
        slip.entry_spreads
        or slip.stop_exit_spreads
        or slip.take_profit_exit_spreads
        or slip.other_exit_spreads
    ) and not support["slippage"]:
        bad.append("slippage")
    delay = cfg.delay
    if (
        delay.entry_quote_events
        or delay.stop_exit_quote_events
        or delay.take_profit_exit_quote_events
        or delay.other_exit_quote_events
    ) and not support["delay_quote_events"]:
        bad.append("delay_quote_events")
    return bad


def validate_stress_for_execution_mode(cfg: StressConfig, execution_mode: str) -> None:
    """Reject silently-unsupported stress requests on bar-only modes.

    QUOTE_REPLAY supports the full overlay. Bar modes only allow financing_multiplier
    among execution-path stresses; requesting tick-level delay/slippage/spread on bars
    raises rather than silently skipping.
    """
    bad = unsupported_stress_dimensions(cfg, execution_mode)
    if bad:
        raise ValueError(
            f"execution_mode={execution_mode} cannot causally support stressed dimensions "
            f"{bad}. Use QUOTE_REPLAY for spread/near_stop/slippage/delay stress, "
            f"or set those parameters to inactive defaults. "
            f"support_matrix={stress_support_matrix(execution_mode)}"
        )


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def near_stop_multiplier(
    *,
    side: Side,
    raw_bid: float,
    raw_ask: float,
    active_sl: Optional[float],
    cfg: NearStopStress,
) -> float:
    """Causal near-stop gamma contribution using the raw (unwidened) quote."""
    if not cfg.enabled or active_sl is None:
        return 1.0
    spread = float(raw_ask) - float(raw_bid)
    if spread <= 0:
        return 1.0
    if side == Side.BUY:
        distance = max(0.0, float(raw_bid) - float(active_sl))
    else:
        distance = max(0.0, float(active_sl) - float(raw_ask))
    normalized = distance / spread
    proximity = clamp(1.0 - normalized / float(cfg.proximity_band_spreads), 0.0, 1.0)
    proximity = proximity ** float(cfg.power)
    return 1.0 + (float(cfg.max_multiplier) - 1.0) * proximity


@dataclass(frozen=True)
class StopRef:
    side: Side
    active_sl: Optional[float]


def shock_multiplier(cfg: StressConfig, when: pd.Timestamp) -> float:
    m = 1.0
    for shock in cfg.global_shocks:
        t0, t1 = parse_ts(shock.start), parse_ts(shock.end)
        if t0 <= when <= t1:
            m = max(m, float(shock.multiplier))
    return m


def compose_gamma(
    cfg: StressConfig,
    *,
    symbol: str,
    when: pd.Timestamp,
    raw_bid: float,
    raw_ask: float,
    stop_refs: Sequence[StopRef],
) -> tuple[float, dict[str, Any]]:
    """Compose total spread multiplier for one symbol/event. One coherent quote."""
    g_global = float(cfg.global_spread_multiplier)
    g_sym = float(cfg.symbol_spread_multipliers.get(symbol, 1.0))
    g_shock = shock_multiplier(cfg, when)
    g_near = 1.0
    for ref in stop_refs:
        g_near = max(
            g_near,
            near_stop_multiplier(
                side=ref.side,
                raw_bid=raw_bid,
                raw_ask=raw_ask,
                active_sl=ref.active_sl,
                cfg=cfg.near_stop,
            ),
        )
    # Multiplicative composition of independent adverse dimensions.
    gamma = g_global * g_sym * g_shock * g_near
    meta = {
        "gamma": gamma,
        "global": g_global,
        "symbol": g_sym,
        "shock": g_shock,
        "near_stop": g_near,
        "n_stop_refs": len(stop_refs),
    }
    return gamma, meta


def widen_quote(raw: QuoteEvent, gamma: float) -> QuoteEvent:
    """Preserve midpoint; widen half-spread by gamma. Does not mutate raw."""
    mid = (float(raw.bid) + float(raw.ask)) / 2.0
    half = (float(raw.ask) - float(raw.bid)) / 2.0
    if half < 0:
        # crossed raw: leave as-is (caller may reject)
        bid, ask = float(raw.bid), float(raw.ask)
    else:
        bid = mid - float(gamma) * half
        ask = mid + float(gamma) * half
    return QuoteEvent(
        timestamp=raw.timestamp,
        symbol=raw.symbol,
        bid=bid,
        ask=ask,
        source_id=raw.source_id,
        sequence=raw.sequence,
        quality_flag=raw.quality_flag,
        dataset_version=raw.dataset_version,
        dataset_hash=raw.dataset_hash,
        observed=raw.observed,
    )


def adverse_slippage_delta(
    *,
    side: Side,
    stressed_full_spread: float,
    spreads_fraction: float,
) -> float:
    """Signed price delta: positive for buys, negative for sells."""
    if spreads_fraction <= 0 or stressed_full_spread <= 0:
        return 0.0
    mag = float(spreads_fraction) * float(stressed_full_spread)
    return mag if side == Side.BUY else -mag


def apply_adverse_price(side: Side, px: float, delta: float) -> float:
    return float(px) + float(delta)


def financing_coverage_status(*, swap_model: str, stress_multiplier: float) -> str:
    if swap_model == "zero":
        return "FINANCING_COVERAGE_INCOMPLETE"
    if stress_multiplier != 1.0:
        return "FINANCING_STRESS_APPLIED"
    return "FINANCING_MODELED"


@dataclass
class PendingExit:
    reason: str  # sl | tp | market_close ...
    trigger_time: pd.Timestamp
    trigger_bid: float
    trigger_ask: float
    trigger_sl: Optional[float]
    events_required: int
    execution_request_id: str = ""
    trigger_global_seq: Optional[int] = None
    trigger_raw_bid: Optional[float] = None
    trigger_raw_ask: Optional[float] = None
    trigger_exec_side: Optional[str] = None  # bid|ask
    events_seen: int = 0
    ambiguity: Optional[str] = None
    gamma_meta: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"  # pending | filled | unresolved

    def to_dict(self) -> dict[str, Any]:
        return {
            "execution_request_id": self.execution_request_id,
            "reason": self.reason,
            "trigger_time": to_iso(self.trigger_time),
            "trigger_global_seq": self.trigger_global_seq,
            "trigger_bid": self.trigger_bid,
            "trigger_ask": self.trigger_ask,
            "trigger_raw_bid": self.trigger_raw_bid,
            "trigger_raw_ask": self.trigger_raw_ask,
            "trigger_exec_side": self.trigger_exec_side,
            "trigger_sl": self.trigger_sl,
            "events_required": self.events_required,
            "events_seen": self.events_seen,
            "remaining_quote_events": max(0, self.events_required - self.events_seen),
            "ambiguity": self.ambiguity,
            "gamma_meta": self.gamma_meta,
            "status": self.status,
        }


@dataclass
class PendingEntry:
    """Async delayed market entry — advances only on subsequent same-symbol quotes.

    Semantics match former nth-quote-at-open:
    - First quote at/after eligible time arms the request (does not count as a delay event).
    - Each subsequent same-symbol quote increments events_seen.
    - Fill when events_seen >= events_required using that quote's stressed executable side.
    """

    request_id: str
    intent_id: str
    intent_time: pd.Timestamp
    eligible_time: pd.Timestamp
    symbol: str
    side: Side
    volume: float
    stop_loss: Optional[float]
    take_profit: Optional[float]
    position_id: str
    client_order_id: str
    submission_seq: int
    events_required: int
    events_seen: int = 0
    armed: bool = False
    status: str = "pending"  # pending | filled | rejected | unresolved
    correlation_id: Optional[str] = None
    comment: str = ""
    scenario_config_hash: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "intent_id": self.intent_id,
            "intent_time": to_iso(self.intent_time),
            "eligible_time": to_iso(self.eligible_time),
            "symbol": self.symbol,
            "side": self.side.value if hasattr(self.side, "value") else str(self.side),
            "volume": self.volume,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "position_id": self.position_id,
            "client_order_id": self.client_order_id,
            "submission_seq": self.submission_seq,
            "events_required": self.events_required,
            "events_seen": self.events_seen,
            "armed": self.armed,
            "status": self.status,
            "remaining_quote_events": max(0, self.events_required - self.events_seen),
            "correlation_id": self.correlation_id,
            "comment": self.comment,
            "scenario_config_hash": self.scenario_config_hash,
        }
