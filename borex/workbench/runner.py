"""Chronological strategy runner with isolation, causality, and manifests."""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from borex.models.candle import Candle
from borex.workbench.adapter import records_to_intent_dicts
from borex.workbench.config import canonical_json, config_hash, resolve_strategy_config
from borex.workbench.market import CausalBarView
from borex.workbench.output import OUTPUT_SCHEMA_VERSION, StrategySignalRecord, fingerprint_records
from borex.workbench.protocol import BarOutput, StrategyPlugin, StrategyRunContext
from borex.workbench.provenance import strategy_source_fingerprint
from borex.workbench.validate import validate_records


def candles_fingerprint(candles: Sequence[Candle]) -> str:
    rows = [(str(c.timestamp), c.open, c.high, c.low, c.close, c.volume) for c in candles]
    return config_hash(rows)


def normalize_bar_output(output: BarOutput) -> list[StrategySignalRecord]:
    if output is None:
        return []
    if isinstance(output, StrategySignalRecord):
        return [output]
    return list(output)


@dataclass
class StrategyRunResult:
    run_id: str
    strategy_id: str
    strategy_version: str
    records: list[StrategySignalRecord]
    output_fingerprint: str
    input_data_fingerprint: str
    config_hash: str
    resolved_config: dict[str, Any] = field(default_factory=dict)
    manifest: dict[str, Any] = field(default_factory=dict)
    intent_dicts: list[dict[str, Any]] = field(default_factory=list)
    artifact_dir: Optional[str] = None


def run_strategy_on_candles(
    plugin: StrategyPlugin,
    candles: Sequence[Candle],
    *,
    symbol: str,
    config: Optional[Mapping[str, Any]] = None,
    run_id: Optional[str] = None,
    timeframe: str = "1h",
    session_id: str = "workbench",
    default_volume: float = 0.10,
    build_intents: bool = True,
    execution_profile_id: str = "not_executed",
    execution_profile_version: str = "n/a",
    deborex_engine_version: str = "not_invoked",
    artifact_dir: Optional[Path | str] = None,
    config_path: Optional[str] = None,
    require_nonempty_config: bool = False,
    extra_source_files: Optional[Sequence[Path | str]] = None,
) -> StrategyRunResult:
    """Scan completed bars causally, independently of occupancy / account state."""
    defaults = {}
    if hasattr(plugin, "resolved_config_defaults"):
        defaults = dict(plugin.resolved_config_defaults() or {})
    resolved = resolve_strategy_config(
        plugin.strategy_id,
        config,
        defaults=defaults,
        require_nonempty=require_nonempty_config,
        config_path=config_path,
    )
    plugin.validate_config(resolved)
    rid = run_id or datetime.now(timezone.utc).strftime("sw_%Y%m%d_%H%M%S_%f")
    context = StrategyRunContext(run_id=rid, symbol=symbol, timeframe=timeframe)
    context.state = {"by_symbol": {}}
    plugin.initialize(context, resolved)

    series = [
        Candle(timestamp=c.timestamp, open=c.open, high=c.high, low=c.low, close=c.close, volume=c.volume)
        for c in candles
    ]
    records: list[StrategySignalRecord] = []
    for index in range(len(series)):
        context.symbol = symbol
        view = CausalBarView.from_series(series, index, symbol=symbol, timeframe=timeframe)
        records.extend(normalize_bar_output(plugin.on_bar(context, view)))
    records.extend(list(plugin.finalize(context) or []))
    validate_records(records, allowed_symbols={symbol})

    intents = (
        records_to_intent_dicts(records, session_id=session_id, default_volume=default_volume, allowed_symbols={symbol})
        if build_intents
        else []
    )
    out_fp = fingerprint_records(records)
    in_fp = candles_fingerprint(series)
    cfg_hash = config_hash(resolved)
    source = strategy_source_fingerprint([Path(p) for p in (extra_source_files or [])])
    rule_versions = None
    if isinstance(resolved.get("pipeline"), dict):
        rule_versions = {
            r.get("id"): r.get("version")
            for r in (resolved["pipeline"].get("rules") or [])
            if isinstance(r, dict)
        }
    elif "rule_versions" in context.state:
        rule_versions = context.state.get("rule_versions")

    manifest = {
        "run_id": rid,
        "strategy_id": plugin.strategy_id,
        "strategy_version": plugin.strategy_version,
        "strategy_config_hash": cfg_hash,
        "resolved_config": resolved,
        "config_path": config_path,
        "strategy_source_fingerprint": source["strategy_source_fingerprint"],
        "rule_versions": rule_versions,
        "feature_provider_versions": resolved.get("feature_provider_versions"),
        "output_schema_version": OUTPUT_SCHEMA_VERSION,
        "input_data_fingerprint": in_fp,
        "symbol_universe": [symbol],
        "bar_timeframe": timeframe,
        "input_time_range": {
            "start": str(series[0].timestamp) if series else None,
            "end": str(series[-1].timestamp) if series else None,
        },
        "n_bars": len(series),
        "n_signals": len(records),
        "output_fingerprint": out_fp,
        "execution_profile_id": execution_profile_id,
        "execution_profile_version": execution_profile_version,
        "deborex_engine_version": deborex_engine_version,
        "run_timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "scanner_ignores_occupancy": True,
        "historical_quote_csv_scanned": False,
        "causal_market_view": True,
    }

    art = None
    if artifact_dir is not None:
        art_path = Path(artifact_dir)
        if art_path.exists() and any(art_path.iterdir()):
            raise FileExistsError(f"refusing to overwrite non-empty artifact dir: {art_path}")
        art_path.mkdir(parents=True, exist_ok=True)
        (art_path / "resolved_config.json").write_text(canonical_json(resolved) + "\n", encoding="utf-8")
        (art_path / "RUN_MANIFEST.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
        (art_path / "signals.json").write_text(
            json.dumps([r.to_canonical_dict() for r in records], indent=2, default=str),
            encoding="utf-8",
        )
        (art_path / "SOURCE_FINGERPRINT.json").write_text(json.dumps(source, indent=2), encoding="utf-8")
        if intents:
            (art_path / "intents.json").write_text(json.dumps(intents, indent=2, default=str), encoding="utf-8")
        art = str(art_path)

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
        artifact_dir=art,
    )


def compare_run_compatibility(a: StrategyRunResult, b: StrategyRunResult) -> dict[str, Any]:
    checks = {
        "input_data_fingerprint": a.input_data_fingerprint == b.input_data_fingerprint,
        "bar_timeframe": a.manifest.get("bar_timeframe") == b.manifest.get("bar_timeframe"),
        "symbol_universe": a.manifest.get("symbol_universe") == b.manifest.get("symbol_universe"),
        "execution_profile_id": a.manifest.get("execution_profile_id") == b.manifest.get("execution_profile_id"),
        "execution_profile_version": a.manifest.get("execution_profile_version")
        == b.manifest.get("execution_profile_version"),
        "output_schema_version": a.manifest.get("output_schema_version") == b.manifest.get("output_schema_version"),
    }
    mismatches = [k for k, ok in checks.items() if not ok]
    matches = [k for k, ok in checks.items() if ok]
    return {
        "compatible": not mismatches,
        "matches": matches,
        "mismatches": mismatches,
        "a": {
            "strategy_id": a.strategy_id,
            "output_fingerprint": a.output_fingerprint,
            "strategy_source_fingerprint": a.manifest.get("strategy_source_fingerprint"),
            "config_hash": a.config_hash,
        },
        "b": {
            "strategy_id": b.strategy_id,
            "output_fingerprint": b.output_fingerprint,
            "strategy_source_fingerprint": b.manifest.get("strategy_source_fingerprint"),
            "config_hash": b.config_hash,
        },
    }
