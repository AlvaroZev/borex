"""Chronological multi-symbol strategy scanning (causal, occupancy-independent)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional, Sequence

from borex.models.candle import Candle
from borex.workbench.config import config_hash, resolve_strategy_config
from borex.workbench.market import CausalBarView
from borex.workbench.output import OUTPUT_SCHEMA_VERSION, StrategySignalRecord, fingerprint_records
from borex.workbench.protocol import StrategyPlugin, StrategyRunContext
from borex.workbench.provenance import strategy_source_fingerprint
from borex.workbench.runner import StrategyRunResult, candles_fingerprint, normalize_bar_output
from borex.workbench.validate import validate_records


@dataclass(frozen=True)
class BarEvent:
    """One completed H1 (or other) bar eligible for scanning."""

    timestamp: datetime
    symbol: str
    index: int  # per-symbol bar index


def chronological_bar_events(
    series_by_symbol: Mapping[str, Sequence[Candle]],
) -> list[BarEvent]:
    """Sort completed bars by timestamp, then symbol (deterministic tie-break)."""
    events: list[BarEvent] = []
    for symbol in sorted(series_by_symbol.keys()):
        series = series_by_symbol[symbol]
        for index, candle in enumerate(series):
            ts = candle.timestamp
            if isinstance(ts, str):
                ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            events.append(BarEvent(timestamp=ts, symbol=symbol, index=index))
    events.sort(key=lambda e: (e.timestamp.isoformat(), e.symbol, e.index))
    return events


def multi_symbol_input_fingerprint(series_by_symbol: Mapping[str, Sequence[Candle]]) -> str:
    payload = {
        sym: [(str(c.timestamp), c.open, c.high, c.low, c.close, c.volume) for c in series]
        for sym, series in sorted(series_by_symbol.items())
    }
    return config_hash(payload)


def run_strategy_multi_symbol(
    plugin: StrategyPlugin,
    series_by_symbol: Mapping[str, Sequence[Candle]],
    *,
    config: Optional[Mapping[str, Any]] = None,
    run_id: Optional[str] = None,
    timeframe: str = "1h",
    session_id: str = "workbench",
    default_volume: float = 0.10,
    build_intents: bool = False,
    config_path: Optional[str] = None,
) -> StrategyRunResult:
    """Scan every eligible symbol/bar chronologically; never mute by occupancy.

    Cross-symbol strategies may read other symbols' causal prefixes via
    ``context.metadata['series_by_symbol']`` and per-symbol views built only
    through the current global event time (future bars remain inaccessible).
    """
    from datetime import datetime, timezone

    from borex.workbench.adapter import records_to_intent_dicts

    if not series_by_symbol:
        raise ValueError("series_by_symbol must not be empty")

    defaults = {}
    if hasattr(plugin, "resolved_config_defaults"):
        defaults = dict(plugin.resolved_config_defaults() or {})
    resolved = resolve_strategy_config(
        plugin.strategy_id,
        config,
        defaults=defaults,
        config_path=config_path,
    )
    plugin.validate_config(resolved)

    symbols = sorted(series_by_symbol.keys())
    rid = run_id or datetime.now(timezone.utc).strftime("ms_%Y%m%d_%H%M%S_%f")
    context = StrategyRunContext(run_id=rid, symbol=symbols[0], timeframe=timeframe)
    context.state = {"by_symbol": {}}
    context.metadata["series_by_symbol"] = {
        sym: list(series) for sym, series in series_by_symbol.items()
    }
    plugin.initialize(context, resolved)

    events = chronological_bar_events(series_by_symbol)
    records: list[StrategySignalRecord] = []
    for event in events:
        context.symbol = event.symbol
        series = series_by_symbol[event.symbol]
        view = CausalBarView.from_series(series, event.index, symbol=event.symbol, timeframe=timeframe)
        # Expose causal peers: only bars with timestamp <= current event time.
        peers: dict[str, list[Candle]] = {}
        for sym, other in series_by_symbol.items():
            peers[sym] = [c for c in other if _ts(c.timestamp) <= event.timestamp]
        context.metadata["causal_peers"] = peers
        records.extend(normalize_bar_output(plugin.on_bar(context, view)))

    records.extend(list(plugin.finalize(context) or []))
    validate_records(records, allowed_symbols=set(symbols))

    intents = (
        records_to_intent_dicts(
            records, session_id=session_id, default_volume=default_volume, allowed_symbols=set(symbols)
        )
        if build_intents
        else []
    )
    out_fp = fingerprint_records(records)
    in_fp = multi_symbol_input_fingerprint(series_by_symbol)
    cfg_hash = config_hash(resolved)
    source = strategy_source_fingerprint()
    time_range = None
    if events:
        time_range = {
            "start": events[0].timestamp.isoformat().replace("+00:00", "Z"),
            "end": events[-1].timestamp.isoformat().replace("+00:00", "Z"),
        }

    manifest = {
        "run_id": rid,
        "strategy_id": plugin.strategy_id,
        "strategy_version": plugin.strategy_version,
        "strategy_config_hash": cfg_hash,
        "resolved_config": resolved,
        "config_path": config_path,
        "strategy_source_fingerprint": source["strategy_source_fingerprint"],
        "output_schema_version": OUTPUT_SCHEMA_VERSION,
        "input_data_fingerprint": in_fp,
        "symbol_universe": symbols,
        "bar_timeframe": timeframe,
        "input_time_range": time_range,
        "n_bars_total": len(events),
        "n_bars_by_symbol": {s: len(series_by_symbol[s]) for s in symbols},
        "n_signals": len(records),
        "output_fingerprint": out_fp,
        "scanner_ignores_occupancy": True,
        "causal_market_view": True,
        "multi_symbol": True,
        "tie_break": "timestamp_asc,symbol_asc,index_asc",
        "historical_quote_csv_scanned": False,
    }
    return StrategyRunResult(
        run_id=rid,
        strategy_id=plugin.strategy_id,
        strategy_version=plugin.strategy_version,
        records=records,
        output_fingerprint=out_fp,
        input_data_fingerprint=in_fp,
        config_hash=cfg_hash,
        resolved_config=resolved,
        manifest=manifest,
        intent_dicts=intents,
    )


def _ts(value) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
