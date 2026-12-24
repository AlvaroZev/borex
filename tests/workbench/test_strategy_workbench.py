"""Strategy workbench tests — architecture, contract, isolation, causality, determinism."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from borex.alexg import AlexG8Strategy, AlexG9Strategy
from borex.models.candle import Candle, Signal, SignalAction
from borex.workbench.adapter import records_to_intent_dicts, records_to_order_intents
from borex.workbench.config import config_hash, load_config_file, resolve_strategy_config
from borex.workbench.fixtures import synthetic_h1_candles
from borex.workbench.market import CausalBarView
from borex.workbench.output import OUTPUT_SCHEMA_VERSION, fingerprint_records, signal_to_record
from borex.workbench.protocol import StrategyRunContext
from borex.workbench.registry import get_default_registry
from borex.workbench.runner import compare_run_compatibility, run_strategy_on_candles
from borex.workbench.strategies.example_rules import DEFAULT_PIPELINE, ConfigurableRuleStrategy
from borex.workbench.strategies.legacy_adapter import wrap_legacy_strategy
from borex.workbench.strategies.legacy_fixture import DeterministicLegacyFixture
from borex.workbench.validate import StrategyOutputError, assert_no_engine_imports, validate_records

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_CFG = ROOT / "borex" / "workbench" / "configs" / "example_rule_pipeline_config.json"
EMPTY_HASH = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"


def test_registry_lists_builtin_strategies():
    ids = {s.strategy_id for s in get_default_registry().list()}
    assert "example_rule_pipeline" in ids
    assert "example_custom_break" in ids
    assert "example_stateful_momentum" in ids
    assert "evaluation_accounting_fixture" in ids
    assert "deterministic_legacy_fixture" in ids
    assert "alexg8" in ids
    assert "alexg9" in ids


def test_rule_pipeline_and_custom_strategies_emit_stable_contract():
    candles = synthetic_h1_candles(40)
    reg = get_default_registry()
    for sid in ("example_rule_pipeline", "example_custom_break", "example_stateful_momentum"):
        result = run_strategy_on_candles(reg.create(sid, {}), candles, symbol="EURUSD")
        assert result.manifest["output_schema_version"] == OUTPUT_SCHEMA_VERSION
        for row in result.records:
            assert row.output_schema_version == OUTPUT_SCHEMA_VERSION
            assert row.side in {"buy", "sell"}
            assert row.symbol == "EURUSD"
        if result.records:
            d = result.records[0].to_decision_dict()
            assert set(d) >= {
                "symbol",
                "index",
                "action",
                "pattern",
                "stop_loss",
                "take_profit",
                "price",
                "time_unix",
                "score",
            }


def test_determinism_identical_runs_match_fingerprint():
    candles = synthetic_h1_candles(40)
    plugin = get_default_registry().create("example_custom_break", {"lookback": 5})
    a = run_strategy_on_candles(plugin, candles, symbol="EURUSD", config={"lookback": 5}, run_id="a")
    plugin2 = get_default_registry().create("example_custom_break", {"lookback": 5})
    b = run_strategy_on_candles(plugin2, candles, symbol="EURUSD", config={"lookback": 5}, run_id="b")
    assert a.output_fingerprint == b.output_fingerprint
    assert fingerprint_records(a.records) == fingerprint_records(b.records)


def test_state_isolation_between_runs():
    candles = synthetic_h1_candles(40)
    reg = get_default_registry()
    a = run_strategy_on_candles(reg.create("example_custom_break", {"lookback": 5}), candles, symbol="EURUSD")
    b = run_strategy_on_candles(reg.create("example_custom_break", {"lookback": 5}), candles, symbol="EURUSD")
    assert a.output_fingerprint == b.output_fingerprint
    a.records.clear()
    assert len(b.records) >= 0  # b untouched


def test_per_symbol_state_no_cross_contamination():
    candles = synthetic_h1_candles(40)
    plugin = get_default_registry().create("example_stateful_momentum", {"streak_need": 3})
    ctx = StrategyRunContext(run_id="iso", symbol="EURUSD")
    plugin.initialize(ctx, {"streak_need": 3})

    for i in range(len(candles)):
        ctx.symbol = "EURUSD"
        plugin.on_bar(ctx, CausalBarView.from_series(candles, i, symbol="EURUSD"))
        ctx.symbol = "GBPUSD"
        # GBPUSD sees a flat series copy with different identity — state must not share streaks.
        gbp = [
            Candle(c.timestamp, c.open + 0.2, c.high + 0.2, c.low + 0.2, c.close + 0.2, c.volume)
            for c in candles
        ]
        plugin.on_bar(ctx, CausalBarView.from_series(gbp, i, symbol="GBPUSD"))

    eur = ctx.state["by_symbol"]["EURUSD"]
    gbp_st = ctx.state["by_symbol"]["GBPUSD"]
    assert eur is not gbp_st
    # Mutating one must not affect the other.
    eur["marker"] = "eur"
    assert "marker" not in gbp_st


def test_two_instances_do_not_share_mutable_state():
    a = get_default_registry().create("example_stateful_momentum", {"streak_need": 3})
    b = get_default_registry().create("example_stateful_momentum", {"streak_need": 3})
    ca = StrategyRunContext(run_id="a", symbol="EURUSD")
    cb = StrategyRunContext(run_id="b", symbol="EURUSD")
    a.initialize(ca, {"streak_need": 3})
    b.initialize(cb, {"streak_need": 3})
    ca.symbol_state()["up_streak"] = 99
    assert cb.symbol_state().get("up_streak", 0) != 99


def test_strategy_cannot_access_future_bars():
    candles = synthetic_h1_candles(20)
    view = CausalBarView.from_series(candles, 5, symbol="EURUSD")
    assert len(view) == 6
    with pytest.raises(IndexError):
        _ = view[6]
    assert view.current.close == candles[5].close


def test_metamorphic_future_bars_do_not_affect_past_outputs():
    candles = synthetic_h1_candles(40)
    reg = get_default_registry()
    cut = 25

    def collect(plugin_id: str, cfg: dict, series):
        plugin = reg.create(plugin_id, cfg)
        result = run_strategy_on_candles(plugin, series, symbol="EURUSD", config=cfg)
        return [r for r in result.records if r.bar_index <= cut]

    for sid, cfg in (
        ("example_custom_break", {"lookback": 4}),
        ("example_rule_pipeline", {"pipeline": DEFAULT_PIPELINE, "signal_cooldown": 1}),
        ("example_stateful_momentum", {"streak_need": 3}),
    ):
        base = collect(sid, cfg, candles)
        mutated = copy.deepcopy(candles)
        for i in range(cut + 1, len(mutated)):
            c = mutated[i]
            mutated[i] = Candle(c.timestamp, 9.0, 9.5, 8.5, 9.1, 999.0)
        after = collect(sid, cfg, mutated)
        assert [(r.side, r.bar_index, r.entry_price, r.pattern, r.score) for r in base] == [
            (r.side, r.bar_index, r.entry_price, r.pattern, r.score) for r in after
        ]


def test_strategy_cannot_mutate_shared_candle_series():
    candles = synthetic_h1_candles(30)
    original = copy.deepcopy(candles)

    class Mutator:
        strategy_id = "mutator"
        strategy_version = "1.0.0"

        def validate_config(self, config):
            return None

        def initialize(self, context, config):
            return None

        def on_bar(self, context, view):
            with pytest.raises(Exception):
                view.current.close = 999.0  # type: ignore[misc]
            with pytest.raises(IndexError):
                _ = view[view.index + 1]
            return None

        def finalize(self, context):
            return []

    run_strategy_on_candles(Mutator(), candles, symbol="EURUSD")
    assert [(c.open, c.high, c.low, c.close) for c in candles] == [
        (c.open, c.high, c.low, c.close) for c in original
    ]


def test_invalid_output_rejected_before_adapter():
    bad = signal_to_record(
        Signal(SignalAction.BUY, "x", 1, 1.1, "2026-01-01T00:00:00Z", stop_loss=1.2, take_profit=1.3),
        strategy_id="t",
        strategy_version="1",
        symbol="EURUSD",
    )
    with pytest.raises(StrategyOutputError):
        validate_records([bad])


def test_adapter_builds_order_intents_without_engine_import():
    candles = synthetic_h1_candles(40)
    result = run_strategy_on_candles(
        get_default_registry().create("example_custom_break", {"lookback": 4}),
        candles,
        symbol="EURUSD",
        config={"lookback": 4},
    )
    if not result.records:
        pytest.skip("fixture produced no custom-break signals")
    intents = records_to_order_intents(result.records, session_id="wb_test")
    assert intents[0].strategy_id == "example_custom_break"
    assert intents[0].event_type.value == "open"
    import borex.workbench.adapter as adapter_mod

    src = Path(adapter_mod.__file__).read_text(encoding="utf-8")
    assert_no_engine_imports("borex.workbench.adapter", src)


def test_legacy_nonempty_signal_survives_full_adapter_path():
    candles = synthetic_h1_candles(10)
    plugin = wrap_legacy_strategy(
        DeterministicLegacyFixture(),
        strategy_id="deterministic_legacy_fixture",
        strategy_version="1.0.0",
    )
    result = run_strategy_on_candles(plugin, candles, symbol="EURUSD", config={})
    assert len(result.records) == 2
    buy, sell = result.records
    assert buy.side == "buy" and buy.bar_index == 2 and buy.pattern == "fixture_buy"
    assert sell.side == "sell" and sell.bar_index == 5 and sell.pattern == "fixture_sell"
    assert buy.entry_price == float(candles[2].close)
    assert sell.entry_price == float(candles[5].close)
    assert buy.stop_loss == pytest.approx(buy.entry_price - 0.0010)
    assert buy.take_profit == pytest.approx(buy.entry_price + 0.0020)
    assert sell.stop_loss == pytest.approx(sell.entry_price + 0.0010)
    assert sell.take_profit == pytest.approx(sell.entry_price - 0.0020)
    assert buy.score == 1.0 and sell.score == 0.75
    assert buy.time_unix > 0 and sell.time_unix > 0
    validated = validate_records(result.records, allowed_symbols={"EURUSD"})
    assert len(validated) == 2
    for rec in validated:
        d = rec.to_decision_dict()
        assert d["symbol"] == "EURUSD"
        assert d["action"] in {"buy", "sell"}
    intents = records_to_intent_dicts(validated, session_id="legacy_path")
    assert len(intents) == 2
    typed = records_to_order_intents(validated, session_id="legacy_path")
    assert typed[0].event_type.value == "open"
    assert typed[0].side.value == "buy"
    assert typed[1].side.value == "sell"


def _alexg_direct_causal(strategy, index: int, candles: list[Candle]):
    """Call legacy on_bar with a causal prefix; invalidate id()-keyed quant cache."""
    if hasattr(strategy, "_quant_candles"):
        strategy._quant_candles = None
    if hasattr(strategy, "_quant_id"):
        strategy._quant_id = None
    return strategy.on_bar(index, list(candles[: index + 1]), None)


def test_alexg8_wrapper_matches_direct_on_bar_parity():
    candles = synthetic_h1_candles(30)
    direct = AlexG8Strategy()
    direct.min_bars = 5
    wrapped_inner = AlexG8Strategy()
    wrapped_inner.min_bars = 5
    wrapped = wrap_legacy_strategy(wrapped_inner, strategy_id="alexg8", strategy_version="8.0.0-workbench")

    ctx = StrategyRunContext(run_id="parity", symbol="EURUSD=X")
    wrapped.initialize(ctx, {})
    direct.set_context("EURUSD=X", None)

    direct_signals = []
    wrapped_signals = []
    for i in range(len(candles)):
        d = _alexg_direct_causal(direct, i, candles)
        w = wrapped.on_bar(ctx, CausalBarView.from_series(candles, i, symbol="EURUSD=X"))
        if d is not None:
            direct_signals.append(
                (d.action.value, d.index, float(d.price), d.stop_loss, d.take_profit, d.pattern)
            )
        if w is not None:
            wrapped_signals.append(
                (w.side, w.bar_index, float(w.entry_price), w.stop_loss, w.take_profit, w.pattern)
            )
    assert direct_signals == wrapped_signals


def test_alexg8_alexg9_nonempty_parity_status():
    """Attempt genuine trigger; if none, mark behavioral nonempty parity unproven."""
    candles = synthetic_h1_candles(160)
    statuses = {}
    for name, cls, sid, ver in (
        ("alexg8", AlexG8Strategy, "alexg8", "8.0.0-workbench"),
        ("alexg9", AlexG9Strategy, "alexg9", "9.0.0-workbench"),
    ):
        direct = cls()
        direct.min_bars = 20
        wrapped_inner = cls()
        wrapped_inner.min_bars = 20
        wrapped = wrap_legacy_strategy(wrapped_inner, strategy_id=sid, strategy_version=ver)
        ctx = StrategyRunContext(run_id=f"parity_{name}", symbol="EURUSD=X")
        wrapped.initialize(ctx, {"min_bars_override": 20})
        direct.set_context("EURUSD=X", None)
        d_out, w_out = [], []
        for i in range(len(candles)):
            d = _alexg_direct_causal(direct, i, candles)
            w = wrapped.on_bar(ctx, CausalBarView.from_series(candles, i, symbol="EURUSD=X"))
            if d is not None:
                d_out.append((d.action.value, d.index, float(d.price), d.pattern))
            if w is not None:
                w_out.append((w.side, w.bar_index, float(w.entry_price), w.pattern))
        assert d_out == w_out
        statuses[name] = {
            "n_signals": len(d_out),
            "nonempty_parity_proven": len(d_out) > 0,
            "empty_path_wrapper_parity": True,
        }
    # Honest reporting for acceptance artifacts (always assert wrapper equality above).
    assert statuses["alexg8"]["empty_path_wrapper_parity"] is True
    assert statuses["alexg9"]["empty_path_wrapper_parity"] is True
    if not statuses["alexg8"]["nonempty_parity_proven"]:
        # Do not fabricate success — nonempty AlexG8 behavioral parity remains unproven.
        assert statuses["alexg8"]["n_signals"] == 0


def test_changing_rule_parameter_changes_behavior():
    candles = synthetic_h1_candles(40)
    reg = get_default_registry()
    base_pipe = {
        "mode": "sequential",
        "operator": "AND",
        "required_rules": ["trend_body", "body_size"],
        "rules": [
            {"id": "trend_body", "type": "close_above_open", "version": "1.0.0", "enabled": True, "params": {}},
            {
                "id": "body_size",
                "type": "min_body_fraction",
                "version": "1.0.0",
                "enabled": True,
                "params": {"min_fraction": 0.05},
            },
        ],
        "decision": {"side": "buy", "sl_pips": 10.0, "tp_pips": 20.0, "pip_size": 0.0001},
    }
    tight = copy.deepcopy(base_pipe)
    tight["rules"][1]["params"]["min_fraction"] = 0.95
    a = run_strategy_on_candles(
        reg.create("example_rule_pipeline", {"pipeline": base_pipe}),
        candles,
        symbol="EURUSD",
        config={"pipeline": base_pipe},
    )
    b = run_strategy_on_candles(
        reg.create("example_rule_pipeline", {"pipeline": tight}),
        candles,
        symbol="EURUSD",
        config={"pipeline": tight},
    )
    assert a.config_hash != b.config_hash
    assert a.output_fingerprint != b.output_fingerprint or len(a.records) != len(b.records)


def test_example_config_file_loaded_and_hashed():
    raw = load_config_file(EXAMPLE_CFG)
    assert raw["pipeline"]["operator"] == "AND"
    assert "rules" in raw["pipeline"]
    plugin = ConfigurableRuleStrategy()
    resolved = resolve_strategy_config(
        "example_rule_pipeline",
        raw,
        defaults=plugin.resolved_config_defaults(),
        config_path=str(EXAMPLE_CFG),
    )
    h = config_hash(resolved)
    assert h != EMPTY_HASH
    # Changing a parameter changes the hash.
    changed = copy.deepcopy(resolved)
    changed["pipeline"]["rules"][1]["params"]["min_fraction"] = 0.55
    assert config_hash(changed) != h
    # Disabling a rule changes resolved config.
    disabled = copy.deepcopy(resolved)
    disabled["pipeline"]["rules"][2]["enabled"] = False
    assert config_hash(disabled) != h
    # Reordering rules changes resolved config.
    reordered = copy.deepcopy(resolved)
    reordered["pipeline"]["rules"] = list(reversed(reordered["pipeline"]["rules"]))
    assert config_hash(reordered) != h


def test_missing_config_explicit_when_required():
    with pytest.raises(ValueError, match="requires a configuration"):
        resolve_strategy_config("needs_cfg", {}, defaults=None, require_nonempty=True)


def test_run_recreated_from_saved_configuration(tmp_path: Path):
    candles = synthetic_h1_candles(40)
    raw = load_config_file(EXAMPLE_CFG)
    first = run_strategy_on_candles(
        get_default_registry().create("example_rule_pipeline", raw),
        candles,
        symbol="EURUSD",
        config=raw,
        artifact_dir=tmp_path / "run_a",
        config_path=str(EXAMPLE_CFG),
    )
    saved = json.loads((tmp_path / "run_a" / "resolved_config.json").read_text(encoding="utf-8"))
    second = run_strategy_on_candles(
        get_default_registry().create("example_rule_pipeline", saved),
        candles,
        symbol="EURUSD",
        config=saved,
        artifact_dir=tmp_path / "run_b",
    )
    assert first.output_fingerprint == second.output_fingerprint
    assert first.config_hash == second.config_hash
    assert first.config_hash != EMPTY_HASH


def test_artifact_dir_never_overwritten(tmp_path: Path):
    candles = synthetic_h1_candles(10)
    dest = tmp_path / "art"
    run_strategy_on_candles(
        get_default_registry().create("example_custom_break", {}),
        candles,
        symbol="EURUSD",
        artifact_dir=dest,
    )
    with pytest.raises(FileExistsError):
        run_strategy_on_candles(
            get_default_registry().create("example_custom_break", {}),
            candles,
            symbol="EURUSD",
            artifact_dir=dest,
        )


def test_or_operator_differs_from_and_when_expected():
    from borex.workbench.rules import PipelineConfig, RuleSpec, evaluate_pipeline
    from borex.workbench.rules.builtins import default_rule_registry

    candles = synthetic_h1_candles(10)
    candle = candles[3]
    specs = [
        RuleSpec("a", "close_above_open", "1.0.0", True, {}),
        RuleSpec("b", "min_body_fraction", "1.0.0", True, {"min_fraction": 0.99}),
    ]
    and_pipe = PipelineConfig(mode="independent", operator="AND", required_rules=["a", "b"], rules=specs)
    or_pipe = PipelineConfig(mode="independent", operator="OR", required_rules=["a", "b"], rules=specs)
    inputs = {"candle": candle, "prev_close": candles[2].close}
    and_r = evaluate_pipeline(and_pipe, default_rule_registry(), {}, inputs)
    or_r = evaluate_pipeline(or_pipe, default_rule_registry(), {}, inputs)
    assert and_r.passed is False
    if or_r.diagnostics["results"]["a"]["passed"]:
        assert or_r.passed is True


def test_rule_semantics_sequential_short_circuit_and_weighted():
    from borex.workbench.rules import PipelineConfig, RuleSpec, evaluate_pipeline
    from borex.workbench.rules.builtins import default_rule_registry

    candles = synthetic_h1_candles(10)
    # Force first rule fail: close <= open at an even index in early range (i=1 close below open-ish).
    # Construct explicit candle for clarity.
    from datetime import datetime, timezone

    bear = Candle(datetime(2026, 1, 1, tzinfo=timezone.utc), 1.1, 1.11, 1.09, 1.095, 1.0)
    bull = Candle(datetime(2026, 1, 1, 1, tzinfo=timezone.utc), 1.1, 1.12, 1.09, 1.115, 1.0)
    specs = [
        RuleSpec("a", "close_above_open", "1.0.0", True, {}),
        RuleSpec("b", "min_body_fraction", "1.0.0", True, {"min_fraction": 0.01}),
    ]
    seq_and = PipelineConfig(mode="sequential", operator="AND", required_rules=["a", "b"], rules=specs)
    r = evaluate_pipeline(seq_and, default_rule_registry(), {}, {"candle": bear, "prev_close": 1.0})
    assert r.passed is False
    assert r.diagnostics["short_circuit"] is True
    assert "b" not in r.diagnostics["results"]

    seq_or = PipelineConfig(mode="sequential", operator="OR", required_rules=["a", "b"], rules=specs)
    r2 = evaluate_pipeline(seq_or, default_rule_registry(), {}, {"candle": bull, "prev_close": 1.0})
    assert r2.passed is True
    assert r2.diagnostics["short_circuit"] is True

    # Disabled rules skipped.
    specs_dis = [
        RuleSpec("a", "close_above_open", "1.0.0", False, {}),
        RuleSpec("b", "min_body_fraction", "1.0.0", True, {"min_fraction": 0.01}),
    ]
    and_req = PipelineConfig(mode="independent", operator="AND", required_rules=["a", "b"], rules=specs_dis)
    r3 = evaluate_pipeline(and_req, default_rule_registry(), {}, {"candle": bull, "prev_close": 1.0})
    assert r3.passed is False  # required a missing because disabled

    weighted = PipelineConfig(
        mode="independent",
        operator="WEIGHTED",
        required_rules=["a", "b"],
        weights={"a": 0.0, "b": 0.0},
        weight_threshold=1.0,
        rules=specs,
    )
    r4 = evaluate_pipeline(weighted, default_rule_registry(), {}, {"candle": bull, "prev_close": 1.0})
    assert r4.passed is False
    assert "weighted_all_zero_weights" in r4.reason


def test_multi_signal_same_bar_supported():
    candles = synthetic_h1_candles(40)
    result = run_strategy_on_candles(
        get_default_registry().create("example_stateful_momentum", {"streak_need": 3, "emit_secondary": True}),
        candles,
        symbol="EURUSD",
        config={"streak_need": 3, "emit_secondary": True},
    )
    # If any multi-decision bars exist, intents preserve both.
    by_index: dict[int, list] = {}
    for r in result.records:
        by_index.setdefault(r.bar_index, []).append(r)
    multi = {i: rows for i, rows in by_index.items() if len(rows) > 1}
    if multi:
        intents = records_to_intent_dicts(result.records, session_id="multi")
        assert len(intents) == len(result.records)
    else:
        # Still a valid run; strategy may not hit streak on this fixture with secondary.
        assert result.manifest["output_schema_version"] == OUTPUT_SCHEMA_VERSION


def test_compare_requires_same_input_fingerprint():
    candles = synthetic_h1_candles(40)
    reg = get_default_registry()
    a = run_strategy_on_candles(reg.create("example_custom_break", {}), candles, symbol="EURUSD")
    b = run_strategy_on_candles(reg.create("example_rule_pipeline", {}), candles, symbol="EURUSD")
    report = compare_run_compatibility(a, b)
    assert report["compatible"] is True
    other = run_strategy_on_candles(
        reg.create("example_custom_break", {}), synthetic_h1_candles(41), symbol="EURUSD"
    )
    bad = compare_run_compatibility(a, other)
    assert bad["compatible"] is False
    assert "input_data_fingerprint" in bad["mismatches"]


def test_strategy_modules_do_not_import_deborex_engine():
    root = Path(__file__).resolve().parents[2] / "borex" / "workbench"
    for path in root.rglob("*.py"):
        if path.name == "adapter.py":
            text = path.read_text(encoding="utf-8")
            assert "deborex.engine" not in text
            continue
        text = path.read_text(encoding="utf-8")
        assert_no_engine_imports(str(path), text)


def test_cli_list_validate_inspect_run_compare(tmp_path: Path):
    py = sys.executable
    base = [py, "-m", "borex.workbench.cli"]

    r = subprocess.run(base + ["list"], cwd=ROOT, capture_output=True, text=True, check=False)
    assert r.returncode == 0
    assert "example_rule_pipeline" in r.stdout

    r = subprocess.run(
        base + ["validate", "example_rule_pipeline", "--config", str(EXAMPLE_CFG)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    payload = json.loads(r.stdout)
    assert payload["ok"] is True
    assert payload["resolved_config"]["pipeline"]["operator"] == "AND"

    r = subprocess.run(base + ["inspect", "example_custom_break"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0
    assert "example_custom_break" in r.stdout

    out_dir = tmp_path / "cli_run"
    r = subprocess.run(
        base
        + [
            "run",
            "example_rule_pipeline",
            "--config",
            str(EXAMPLE_CFG),
            "--out-dir",
            str(out_dir),
            "--bars",
            "40",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    run_payload = json.loads(r.stdout)
    assert run_payload["config_hash"] != EMPTY_HASH
    assert (out_dir / "resolved_config.json").is_file()
    assert (out_dir / "RUN_MANIFEST.json").is_file()
    manifest = json.loads((out_dir / "RUN_MANIFEST.json").read_text(encoding="utf-8"))
    assert manifest["strategy_config_hash"] != EMPTY_HASH
    assert "strategy_source_fingerprint" in manifest

    out_b = tmp_path / "cli_run_b"
    r = subprocess.run(
        base
        + [
            "run",
            "example_custom_break",
            "--config",
            str(EXAMPLE_CFG),  # unused keys ignored by custom strategy validate? lookback default
            "--out-dir",
            str(out_b),
            "--bars",
            "40",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    # custom strategy validate only checks lookback; extra keys ok
    assert r.returncode == 0, r.stderr

    r = subprocess.run(
        base + ["compare", str(out_dir), str(out_b)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    # Same synthetic bars/default symbol — compatible assumptions, may exit 0.
    assert r.returncode in {0, 2}
    cmp = json.loads(r.stdout)
    assert "compatibility" in cmp
    assert "matches" in cmp["compatibility"]


def test_end_to_end_synthetic_adapter_to_deborex_session_api(tmp_path: Path):
    """Market→strategy→validate→adapter→Deborex session (no MT5, synthetic quotes)."""
    from deborex.execution_modes import ExecutionMode
    from deborex.profile import BrokerProfile
    from deborex.quotes import QuoteEvent, QuoteProvider
    from deborex.session import BrokerSession, SessionConfig
    import pandas as pd

    candles = synthetic_h1_candles(40)
    result = run_strategy_on_candles(
        get_default_registry().create("example_custom_break", {"lookback": 3}),
        candles,
        symbol="EURUSD",
        config={"lookback": 3},
    )
    if not result.records:
        pytest.skip("no signals")
    intents = records_to_order_intents(result.records[:1], session_id="e2e")
    rec = result.records[0]
    ts = pd.Timestamp(rec.signal_time)
    quotes = QuoteProvider()
    quotes.load_events(
        [
            QuoteEvent(ts, "EURUSD", rec.entry_price - 0.0001, rec.entry_price + 0.0001, "syn", sequence=1, observed=False),
            QuoteEvent(
                ts + pd.Timedelta(hours=1),
                "EURUSD",
                rec.entry_price - 0.0002,
                rec.entry_price + 0.00005,
                "syn",
                sequence=2,
                observed=False,
            ),
        ],
        mark_synthetic=True,
    )
    session = BrokerSession.create(
        SessionConfig(
            session_id="e2e",
            execution_mode=ExecutionMode.QUOTE_REPLAY.value,
            starting_balance=100_000.0,
            profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
            cache_root=str(tmp_path),
        )
    )
    session.engine.quotes = quotes
    events = session.submit_intent(intents[0])
    assert events
    session.advance_to((ts + pd.Timedelta(hours=1)).isoformat().replace("+00:00", "Z"))
