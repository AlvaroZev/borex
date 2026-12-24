"""Public session façade for external strategy clients (no engine internals required)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from deborex import ENGINE_VERSION
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode, MODE_DESCRIPTIONS
from deborex.marketdata import MarketDataService
from deborex.profile import BrokerProfile, default_icmarkets_demo_profile
from deborex.quotes import QuoteProvider
from deborex.schemas import BrokerEvent, OrderIntent
from deborex.stress import ADVERSITY_NORMAL, StressConfig, validate_adversity_mode


@dataclass
class SessionConfig:
    session_id: str
    account_id: str = "default"
    execution_mode: str = ExecutionMode.BAR_ONLY_CAUSAL.value
    # Adverse overlay: independent of ExecutionMode (QUOTE_REPLAY / BAR_*).
    adversity_mode: str = ADVERSITY_NORMAL
    stress_config: Optional[StressConfig] = None
    starting_balance: float = 1000.0
    cache_root: Optional[str] = None
    quotes_csv: Optional[str] = None
    quotes_are_synthetic: bool = False
    profile: Optional[BrokerProfile] = None


@dataclass
class BrokerSession:
    """Versioned client boundary around BrokerEngine."""

    config: SessionConfig
    engine: BrokerEngine
    created_events: list[BrokerEvent] = field(default_factory=list)

    @classmethod
    def create(cls, config: SessionConfig) -> "BrokerSession":
        profile = config.profile or default_icmarkets_demo_profile()
        profile.execution_mode = config.execution_mode
        cache = Path(config.cache_root) if config.cache_root else Path(".")
        market = MarketDataService(cache_root=cache, price_basis=profile.bar_price_basis)
        if cache.exists():
            try:
                market.discover()
            except Exception:
                pass
        quotes = None
        if config.execution_mode == ExecutionMode.QUOTE_REPLAY.value:
            quotes = QuoteProvider()
            if config.quotes_csv:
                quotes.load_csv(
                    Path(config.quotes_csv), mark_synthetic=config.quotes_are_synthetic
                )
        adversity = validate_adversity_mode(config.adversity_mode)
        eng = BrokerEngine(
            profile=profile,
            market=market,
            session_id=config.session_id,
            account_id=config.account_id,
            starting_balance=config.starting_balance,
            execution_mode=config.execution_mode,
            quotes=quotes,
            adversity_mode=adversity,
            stress_config=config.stress_config,
        )
        return cls(config=config, engine=eng)

    def submit_intent(self, intent: OrderIntent) -> list[dict[str, Any]]:
        evs = self.engine.submit_intent(intent)
        self.created_events.extend(evs)
        return [e.model_dump() for e in evs]

    def advance_to(self, until_ts: str) -> dict[str, Any]:
        self.engine.advance_to(until_ts)
        return self.snapshot()

    def positions(self) -> list[dict[str, Any]]:
        out = []
        for p in self.engine.positions.values():
            out.append(
                {
                    "position_id": p.position_id,
                    "symbol": p.symbol,
                    "side": p.side.value,
                    "volume": p.volume,
                    "open_price": p.open_price,
                    "open_time": str(p.open_time),
                    "sl": p.sl,
                    "tp": p.tp,
                    "fill_evidence": p.fill_evidence,
                    "exit_pending": None if p.exit_pending is None else p.exit_pending.to_dict(),
                }
            )
        return out

    def events(self) -> list[dict[str, Any]]:
        return [e.model_dump() for e in self.engine.events]

    def trades(self) -> list[dict[str, Any]]:
        return [t.__dict__ for t in self.engine.trades]

    def snapshot(self) -> dict[str, Any]:
        snap = self.engine.snapshot()
        snap["mode_description"] = MODE_DESCRIPTIONS.get(
            ExecutionMode(self.config.execution_mode), ""
        )
        snap["engine_version"] = ENGINE_VERSION
        snap["adversity_mode"] = self.config.adversity_mode
        return snap

    def attach_quotes(self, provider: QuoteProvider) -> None:
        if self.config.execution_mode != ExecutionMode.QUOTE_REPLAY.value:
            raise RuntimeError("attach_quotes only valid in QUOTE_REPLAY mode")
        self.engine.quotes = provider
