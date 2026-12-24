"""CLI for strategy discovery, validation, synthetic runs, and comparison."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from borex.workbench.config import load_config_file
from borex.workbench.fixtures import synthetic_h1_candles
from borex.workbench.registry import get_default_registry
from borex.workbench.runner import StrategyRunResult, compare_run_compatibility, run_strategy_on_candles


def _load_cfg(path: str | None) -> tuple[dict, str | None]:
    if not path:
        return {}, None
    return load_config_file(path), str(Path(path).resolve())


def _unique_out_dir(base: Path | None) -> Path | None:
    if base is None:
        return None
    base = Path(base)
    if not base.exists():
        return base
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return base.parent / f"{base.name}_{stamp}"


def cmd_list(_: argparse.Namespace) -> int:
    reg = get_default_registry()
    for spec in reg.list():
        print(f"{spec.strategy_id}\t{spec.strategy_version}\t{spec.kind}\t{spec.description}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    spec = get_default_registry().get(args.strategy_id)
    print(json.dumps({
        "strategy_id": spec.strategy_id,
        "strategy_version": spec.strategy_version,
        "kind": spec.kind,
        "description": spec.description,
    }, indent=2))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    cfg, path = _load_cfg(args.config)
    plugin = get_default_registry().create(args.strategy_id, cfg)
    # Resolve defaults for provenance-compatible validation.
    from borex.workbench.config import resolve_strategy_config

    defaults = dict(plugin.resolved_config_defaults()) if hasattr(plugin, "resolved_config_defaults") else {}
    resolved = resolve_strategy_config(plugin.strategy_id, cfg, defaults=defaults, config_path=path)
    plugin.validate_config(resolved)
    print(json.dumps({
        "ok": True,
        "strategy_id": plugin.strategy_id,
        "strategy_version": plugin.strategy_version,
        "config_path": path,
        "resolved_config": resolved,
    }, indent=2, default=str))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg, path = _load_cfg(args.config)
    plugin = get_default_registry().create(args.strategy_id, cfg)
    candles = synthetic_h1_candles(int(args.bars))
    out_dir = _unique_out_dir(Path(args.out_dir) if args.out_dir else None)
    result = run_strategy_on_candles(
        plugin,
        candles,
        symbol=args.symbol,
        config=cfg,
        run_id=args.run_id,
        artifact_dir=out_dir,
        config_path=path,
    )
    payload = {
        "manifest": result.manifest,
        "n_signals": len(result.records),
        "output_fingerprint": result.output_fingerprint,
        "config_hash": result.config_hash,
        "artifact_dir": result.artifact_dir,
        "signals": [r.to_canonical_dict() for r in result.records],
        "intent_dicts": result.intent_dicts,
    }
    text = json.dumps(payload, indent=2, default=str)
    if args.out:
        out = Path(args.out)
        if out.exists():
            raise SystemExit(f"refusing to overwrite existing file: {out}")
        out.write_text(text, encoding="utf-8")
    print(text)
    return 0


def _load_run_result_from_dir(path: Path) -> StrategyRunResult:
    manifest = json.loads((path / "RUN_MANIFEST.json").read_text(encoding="utf-8"))
    signals = json.loads((path / "signals.json").read_text(encoding="utf-8"))
    from borex.workbench.output import StrategySignalRecord

    records = [StrategySignalRecord(**row) for row in signals]
    return StrategyRunResult(
        run_id=manifest["run_id"],
        strategy_id=manifest["strategy_id"],
        strategy_version=manifest["strategy_version"],
        records=records,
        output_fingerprint=manifest["output_fingerprint"],
        input_data_fingerprint=manifest["input_data_fingerprint"],
        config_hash=manifest["strategy_config_hash"],
        resolved_config=manifest.get("resolved_config") or {},
        manifest=manifest,
        artifact_dir=str(path),
    )


def cmd_evaluate(args: argparse.Namespace) -> int:
    """Scan strategy → size → Deborex replay → equity report (synthetic fixture by default)."""
    from borex.workbench.eval_fixtures import evaluation_h1_series, evaluation_quote_stream
    from borex.workbench.evaluation import evaluate_strategy

    cfg, path = _load_cfg(args.config)
    plugin = get_default_registry().create(args.strategy_id, cfg)
    series = evaluation_h1_series(n_bars=int(args.bars))
    quotes = evaluation_quote_stream(series)
    out_dir = _unique_out_dir(Path(args.out_dir) if args.out_dir else None)
    modes = ["normal"]
    if args.with_stress:
        modes.append("stressed_mild")
    result = evaluate_strategy(
        plugin,
        series,
        quotes,
        config=cfg,
        starting_capital=float(args.starting_capital),
        sizing_policy_id=args.sizing_policy,
        lot_size=float(args.lot_size) if args.lot_size is not None else None,
        adversity_modes=modes,
        run_id=args.run_id,
        artifact_dir=out_dir,
        config_path=path,
        commission_per_lot_per_side=(
            float(args.commission) if args.commission is not None else None
        ),
    )
    payload = {
        "run_id": result.run_id,
        "artifact_dir": result.artifact_dir,
        "classification": result.classification,
        "metrics": {
            k: result.metrics[k]
            for k in (
                "starting_capital",
                "ending_balance",
                "ending_equity",
                "net_equity_pnl",
                "pct_return",
                "days_above_initial_equity",
                "days_below_initial_equity",
                "trade_count",
                "max_drawdown_abs",
                "financing_coverage",
            )
            if k in result.metrics
        },
        "result_fingerprint": result.result_fingerprint,
        "manifest": result.manifest,
    }
    print(json.dumps(payload, indent=2, default=str))
    return 0


def cmd_compare_eval(args: argparse.Namespace) -> int:
    from borex.workbench.eval_fixtures import evaluation_h1_series, evaluation_quote_stream
    from borex.workbench.evaluation import EvaluationResult, compare_evaluations, evaluate_strategy

    series = evaluation_h1_series(n_bars=int(args.bars))
    quotes = evaluation_quote_stream(series)
    results: list[EvaluationResult] = []
    for i, sid in enumerate(args.strategy_ids):
        cfg_path = args.configs[i] if args.configs and i < len(args.configs) else None
        cfg, path = _load_cfg(cfg_path)
        plugin = get_default_registry().create(sid, cfg)
        out = None
        if args.out_dir:
            out = _unique_out_dir(Path(args.out_dir) / sid)
        results.append(
            evaluate_strategy(
                plugin,
                series,
                quotes,
                config=cfg,
                starting_capital=float(args.starting_capital),
                sizing_policy_id=args.sizing_policy,
                lot_size=float(args.lot_size) if args.lot_size is not None else None,
                adversity_modes=["normal"],
                artifact_dir=out,
                config_path=path,
            )
        )
    report = compare_evaluations(results)
    print(json.dumps(report, indent=2, default=str))
    return 0 if report["compatible"] else 2


def cmd_compare(args: argparse.Namespace) -> int:
    # Prefer comparing saved run directories when both look like artifact dirs.
    a_path = Path(args.strategy_a)
    b_path = Path(args.strategy_b)
    if (a_path / "RUN_MANIFEST.json").is_file() and (b_path / "RUN_MANIFEST.json").is_file():
        a = _load_run_result_from_dir(a_path)
        b = _load_run_result_from_dir(b_path)
    else:
        cfg_a, path_a = _load_cfg(args.config_a)
        cfg_b, path_b = _load_cfg(args.config_b)
        candles = synthetic_h1_candles(int(args.bars))
        reg = get_default_registry()
        a = run_strategy_on_candles(
            reg.create(args.strategy_a, cfg_a), candles, symbol=args.symbol, config=cfg_a, config_path=path_a
        )
        b = run_strategy_on_candles(
            reg.create(args.strategy_b, cfg_b), candles, symbol=args.symbol, config=cfg_b, config_path=path_b
        )
    report = {
        "compatibility": compare_run_compatibility(a, b),
        "a": {
            "strategy_id": a.strategy_id,
            "n_signals": len(a.records),
            "output_fingerprint": a.output_fingerprint,
            "config_hash": a.config_hash,
            "source": a.manifest.get("strategy_source_fingerprint"),
        },
        "b": {
            "strategy_id": b.strategy_id,
            "n_signals": len(b.records),
            "output_fingerprint": b.output_fingerprint,
            "config_hash": b.config_hash,
            "source": b.manifest.get("strategy_source_fingerprint"),
        },
    }
    print(json.dumps(report, indent=2))
    return 0 if report["compatibility"]["compatible"] else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m borex.workbench.cli", description="Strategy workbench")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="List registered strategies")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("inspect", help="Inspect a strategy registration")
    p.add_argument("strategy_id")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("validate", help="Validate strategy config")
    p.add_argument("strategy_id")
    p.add_argument("--config")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("run", help="Run strategy on synthetic H1 bars (no Deborex execution)")
    p.add_argument("strategy_id")
    p.add_argument("--config")
    p.add_argument("--symbol", default="EURUSD")
    p.add_argument("--bars", default="40")
    p.add_argument("--run-id")
    p.add_argument("--out", help="Optional JSON summary path (must not exist)")
    p.add_argument("--out-dir", help="Optional immutable artifact directory (must be empty/new)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser(
        "compare",
        help="Compare two strategies on identical synthetic data, or two saved run directories",
    )
    p.add_argument("strategy_a", help="strategy id or run artifact directory")
    p.add_argument("strategy_b", help="strategy id or run artifact directory")
    p.add_argument("--config-a")
    p.add_argument("--config-b")
    p.add_argument("--symbol", default="EURUSD")
    p.add_argument("--bars", default="40")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser(
        "evaluate",
        help="Evaluate a registered strategy through Deborex (synthetic multi-symbol fixture)",
    )
    p.add_argument("strategy_id")
    p.add_argument("--config")
    p.add_argument("--bars", default="48")
    p.add_argument("--starting-capital", default="10000")
    p.add_argument("--sizing-policy", default="fixed_lot")
    p.add_argument("--lot-size", default=None)
    p.add_argument("--commission", default=None, help="Override profile commission/lot/side")
    p.add_argument("--with-stress", action="store_true")
    p.add_argument("--run-id")
    p.add_argument("--out-dir")
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser(
        "compare-eval",
        help="Evaluate multiple strategies on identical synthetic market/quotes/sizing",
    )
    p.add_argument("strategy_ids", nargs="+")
    p.add_argument("--configs", nargs="*", help="Optional per-strategy config paths (same order)")
    p.add_argument("--bars", default="48")
    p.add_argument("--starting-capital", default="10000")
    p.add_argument("--sizing-policy", default="fixed_lot")
    p.add_argument("--lot-size", default=None)
    p.add_argument("--out-dir")
    p.set_defaults(func=cmd_compare_eval)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
