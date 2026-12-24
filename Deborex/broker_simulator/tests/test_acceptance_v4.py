"""Acceptance V4: scenario roles, verdict domains, source provenance. Reporting only."""
from __future__ import annotations

import csv
import json
from pathlib import Path

import pandas as pd
import pytest

from deborex.comparison import (
    ROLE_ALIAS,
    ROLE_CANDIDATE,
    ROLE_TRUNCATED_CONTROL,
    APPLICABILITY_SYNTHETIC,
    compare_scenarios,
    render_scenario_role_markdown,
    run_scenario,
)
from deborex.cost_attribution import OCCUPANCY_ONE_AT_FILL
from deborex.engine import BrokerEngine
from deborex.execution_modes import ExecutionMode
from deborex.marketdata import MarketDataService
from deborex.profile import BrokerProfile, default_icmarkets_demo_profile
from deborex.provenance import build_source_tree_manifest
from deborex.quotes import QuoteEvent, QuoteProvider
from deborex.schemas import IntentType, OrderIntent, Side
from deborex.stress import ADVERSITY_STRESSED, NearStopStress, stress_preset


def _qe(ts, symbol, bid, ask, seq):
    return QuoteEvent(
        timestamp=pd.Timestamp(ts),
        symbol=symbol,
        bid=bid,
        ask=ask,
        source_id="synthetic_v4",
        sequence=seq,
        observed=False,
    )


def _qp(events):
    qp = QuoteProvider()
    qp.load_events(events, mark_synthetic=True)
    return qp


def _intent(eid, ts, symbol, qty=0.1, sl=None, pid=None):
    return OrderIntent(
        event_id=eid,
        idempotency_key=eid,
        session_id="v4",
        symbol=symbol,
        event_type=IntentType.OPEN,
        event_time=ts,
        side=Side.BUY,
        requested_quantity=qty,
        stop_loss=sl,
        position_id=pid or eid,
    )


def _tail_quotes(extra=False):
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.1001, 1.1003, 2),
        _qe("2026-11-03T10:00:02Z", "EURUSD", 1.1002, 1.1004, 3),
        _qe("2026-11-03T10:00:03Z", "EURUSD", 1.1003, 1.1005, 4),
        _qe("2026-11-03T10:00:00Z", "GBPUSD", 1.2500, 1.2502, 1),
        _qe("2026-11-03T10:00:01Z", "GBPUSD", 1.2505, 1.2507, 2),
        _qe("2026-11-03T10:00:02Z", "GBPUSD", 1.2510, 1.2512, 3),
        _qe("2026-11-03T10:00:03Z", "GBPUSD", 1.2515, 1.2517, 4),
        _qe("2026-11-03T10:00:02Z", "EURGBP", 0.8490, 0.8492, 1),
        _qe("2026-11-03T10:00:04Z", "EURGBP", 0.8485, 0.8487, 2),
    ]
    if extra:
        events.append(_qe("2026-11-03T10:00:05Z", "EURGBP", 0.8480, 0.8482, 3))
    return events


def _tail_intents():
    return [
        _intent("i1", "2026-11-03T10:00:00Z", "EURUSD", sl=1.0, pid="p_eu1"),
        _intent("i2", "2026-11-03T10:00:01Z", "GBPUSD", sl=1.0, pid="p_gu1"),
        _intent("i3", "2026-11-03T10:00:01.5Z", "EURUSD", sl=1.0, pid="p_eu2"),
        _intent("i4", "2026-11-03T10:00:02Z", "EURGBP", pid="p_eg1"),
    ]


def _run(name, events, role, path):
    stress = stress_preset("tail")
    stress.near_stop = NearStopStress(enabled=False)
    return run_scenario(
        name=name,
        adversity_mode=ADVERSITY_STRESSED,
        stress=stress,
        profile=BrokerProfile(commission_per_lot_per_side=0.0, swap_model="zero"),
        market=MarketDataService(cache_root="."),
        quotes=_qp(events),
        intents=_tail_intents(),
        starting_balance=10_000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="v4",
        advance_to="2026-11-03T10:00:07Z",
        occupancy_policy=OCCUPANCY_ONE_AT_FILL,
        execution_path=path,
        scenario_role=role,
    )


def test_truncated_control_keeps_pe4_and_complete_fills_on_next_quote():
    truncated = _run(
        "stressed_tail_truncated",
        _tail_quotes(False),
        ROLE_TRUNCATED_CONTROL,
        "intentionally_truncated_unresolved",
    )
    complete = _run(
        "stressed_tail_complete",
        _tail_quotes(True),
        ROLE_CANDIDATE,
        "complete_execution_path_synthetic_continuation",
    )
    ids = truncated.end_of_run_exposure["unresolved_executions"]
    assert truncated.pending_entries == 1
    pe4 = next(row for row in ids if row["request_id"] == "pe_4")
    assert pe4["armed"] is True
    assert pe4["remaining_quote_events"] == 1
    assert complete.pending_entries == 0
    assert complete.open_positions >= 1


def test_unresolved_candidate_blocks_and_control_does_not_masquerade():
    control = _run(
        "stressed_tail_truncated",
        _tail_quotes(False),
        ROLE_TRUNCATED_CONTROL,
        "intentionally_truncated_unresolved",
    )
    done = _run(
        "stressed_tail_complete",
        _tail_quotes(True),
        ROLE_CANDIDATE,
        "complete_execution_path_synthetic_continuation",
    )
    bad = _run(
        "stressed_custom_incomplete",
        _tail_quotes(False),
        ROLE_CANDIDATE,
        "candidate_left_unresolved",
    )
    visible = compare_scenarios(
        [control, done],
        allow_distinct_quote_inputs=True,
        require_profit_factor_gt_1=False,
    )
    domain = visible["verdict_domains"]["candidate_execution_completeness"]
    assert domain["status"] == "CANDIDATE_EXECUTION_COMPLETE"
    assert domain["any_candidate_unresolved"] is False
    assert domain["control_status"] == "INTENTIONALLY_UNRESOLVED_END_OF_STREAM_CONTROL_PRESENT"
    control_ids = domain["intentionally_truncated_controls"][0]["identities"]
    assert any(row["request_id"] == "pe_4" for row in control_ids)
    assert "UNRESOLVED_PENDING_EXECUTIONS" not in visible["verdict_reasons"]
    assert visible["verdict"] != "ROBUST_PASS"

    blocked = compare_scenarios(
        [bad, done],
        allow_distinct_quote_inputs=True,
        require_profit_factor_gt_1=False,
    )
    bdom = blocked["verdict_domains"]["candidate_execution_completeness"]
    assert bdom["status"] == "CANDIDATE_EXECUTION_INCOMPLETE"
    assert bdom["any_candidate_unresolved"] is True
    assert "UNRESOLVED_PENDING_EXECUTIONS" in blocked["verdict_reasons"]
    assert blocked["verdict"] != "ROBUST_PASS"


def test_equivalent_tail_labels_are_not_double_counted_and_roles_render():
    a = _run(
        "stressed_tail",
        _tail_quotes(False),
        ROLE_CANDIDATE,
        "tail_on_shared_fixture_unresolved_eurgbp_pending",
    )
    b = _run(
        "stressed_tail_truncated",
        _tail_quotes(False),
        ROLE_TRUNCATED_CONTROL,
        "intentionally_truncated_unresolved",
    )
    assert a.economic_fingerprint == b.economic_fingerprint
    assert a.net_profit == b.net_profit
    assert a.result_hash != b.result_hash  # name is part of the result hash
    cmp = compare_scenarios([a, b], require_profit_factor_gt_1=False)
    roles = {row["scenario"]: row["scenario_role"] for row in cmp["scenario_table"]}
    assert roles["stressed_tail_truncated"] == ROLE_TRUNCATED_CONTROL
    assert roles["stressed_tail"] == ROLE_ALIAS
    assert cmp["candidate_scenario_count"] == 0
    assert cmp["control_scenario_count"] == 1
    assert cmp["compatibility_alias_count"] == 1
    assert cmp["unique_scenario_result_count"] == 1
    assert "independent_observation_count" not in cmp
    row = {item["scenario"]: item for item in cmp["scenario_table"]}
    assert row["stressed_tail_truncated"]["counts_toward_control_scenario_count"] is True
    assert row["stressed_tail_truncated"]["counts_toward_candidate_scenario_count"] is False
    assert row["stressed_tail"]["counts_toward_compatibility_alias_count"] is True
    assert "counts_as_independent_observation" not in row["stressed_tail"]
    assert cmp["compatibility_aliases"][0]["alias_of"] == "stressed_tail_truncated"
    screen = cmp["verdict_domains"]["synthetic_economic_screen"]
    assert screen["applicability"] == APPLICABILITY_SYNTHETIC
    assert screen["scenarios"][0]["net_profit"] == a.net_profit
    assert screen["scenarios"][0]["profit_factor"] == (
        a.profit_factor if a.profit_factor != float("inf") else "inf"
    )
    text = render_scenario_role_markdown(cmp["scenario_table"])
    assert "stressed_tail_truncated" in text
    assert ROLE_ALIAS in text
    assert APPLICABILITY_SYNTHETIC in text


def test_nonequivalent_variants_stay_separate(tmp_path: Path):
    truncated = _run(
        "stressed_tail_truncated",
        _tail_quotes(False),
        ROLE_TRUNCATED_CONTROL,
        "intentionally_truncated_unresolved",
    )
    complete = _run(
        "stressed_tail_complete",
        _tail_quotes(True),
        ROLE_CANDIDATE,
        "complete_execution_path_synthetic_continuation",
    )
    assert truncated.economic_fingerprint != complete.economic_fingerprint
    cmp = compare_scenarios(
        [truncated, complete],
        allow_distinct_quote_inputs=True,
        require_profit_factor_gt_1=False,
    )
    roles = {row["scenario"]: row["scenario_role"] for row in cmp["scenario_table"]}
    assert roles["stressed_tail_truncated"] == ROLE_TRUNCATED_CONTROL
    assert roles["stressed_tail_complete"] == ROLE_CANDIDATE
    assert cmp["candidate_scenario_count"] == 1
    assert cmp["control_scenario_count"] == 1
    assert cmp["compatibility_alias_count"] == 0
    assert cmp["unique_scenario_result_count"] == 2
    assert "independent market observations" in cmp["scenario_set_floor_note"]
    raw_before = (truncated.net_profit, truncated.profit_factor, complete.net_profit, complete.profit_factor)
    # Map explicitly so a column reorder cannot hide a formula change.
    by_name = {row["scenario"]: row for row in cmp["scenario_table"]}
    assert by_name["stressed_tail_truncated"]["net_profit"] == raw_before[0]
    assert by_name["stressed_tail_truncated"]["profit_factor"] == (
        raw_before[1] if raw_before[1] != float("inf") else "inf"
    )
    assert by_name["stressed_tail_complete"]["net_profit"] == raw_before[2]

    payload = {"comparison": cmp}
    (tmp_path / "SCENARIO_COMPARISON.json").write_text(json.dumps(payload, default=str), encoding="utf-8")
    with (tmp_path / "SCENARIO_COMPARISON.csv").open("w", encoding="utf-8", newline="") as f:
        rows = cmp["scenario_table"]
        writer = csv.DictWriter(f, fieldnames=["scenario", "scenario_role", "net_profit", "profit_factor"])
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k) for k in writer.fieldnames})
    (tmp_path / "ROLES.md").write_text(render_scenario_role_markdown(cmp["scenario_table"]), encoding="utf-8")
    loaded = json.loads((tmp_path / "SCENARIO_COMPARISON.json").read_text(encoding="utf-8"))
    assert loaded["comparison"]["scenario_table"][0]["scenario_role"] in {
        ROLE_TRUNCATED_CONTROL,
        ROLE_CANDIDATE,
    }
    csv_roles = {r["scenario"]: r["scenario_role"] for r in csv.DictReader((tmp_path / "SCENARIO_COMPARISON.csv").open(encoding="utf-8"))}
    assert csv_roles["stressed_tail_complete"] == ROLE_CANDIDATE
    assert ROLE_TRUNCATED_CONTROL in (tmp_path / "ROLES.md").read_text(encoding="utf-8")


def test_financing_incomplete_commission_modeled_and_not_robust_pass():
    profile = default_icmarkets_demo_profile()
    events = [_qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1)]
    result = run_scenario(
        name="normal",
        adversity_mode="normal",
        stress=None,
        profile=profile,
        market=MarketDataService(cache_root="."),
        quotes=_qp(events),
        intents=[_intent("n", "2026-11-03T10:00:00Z", "EURUSD", pid="n")],
        starting_balance=1000.0,
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        session_id="v4",
        advance_to="2026-11-03T10:00:01Z",
    )
    cmp = compare_scenarios([result], require_profit_factor_gt_1=False)
    broker = cmp["verdict_domains"]["broker_fidelity_and_cost_coverage"]
    assert result.financing_coverage == "FINANCING_COVERAGE_INCOMPLETE"
    assert "FINANCING_COVERAGE_INCOMPLETE" in broker["financing_coverage"]
    assert result.commission_coverage == "COMMISSION_MODELED"
    assert broker["commission_broker_verified"] is False
    assert broker["broker_fidelity"] == "NO_GO"
    assert broker["robust_pass"] is False
    assert cmp["verdict"] != "ROBUST_PASS"
    assert cmp["robust_pass_promoted"] is False
    assert cmp["verdict_domains"]["synthetic_economic_screen"]["applicability"] == APPLICABILITY_SYNTHETIC


def test_execution_economics_unchanged_by_reporting_layer():
    events = [
        _qe("2026-11-03T10:00:00Z", "EURUSD", 1.1000, 1.1002, 1),
        _qe("2026-11-03T10:00:01Z", "EURUSD", 1.0990, 1.0992, 2),
    ]
    eng = BrokerEngine(
        profile=default_icmarkets_demo_profile(),
        market=MarketDataService(cache_root="."),
        execution_mode=ExecutionMode.QUOTE_REPLAY.value,
        quotes=_qp(events),
    )
    eng.submit_intent(_intent("c", "2026-11-03T10:00:00Z", "EURUSD", qty=0.10, sl=1.0995, pid="pc"))
    eng.advance_to("2026-11-03T10:00:02Z")
    fill = next(e for e in eng.events if e.event_type.value == "fill")
    assert fill.price == pytest.approx(1.1002)
    assert fill.commission == pytest.approx(-0.35)
    assert eng.trades[0].commission == pytest.approx(-0.70)


def test_source_tree_fingerprint_is_deterministic_and_sensitive(tmp_path: Path):
    src = tmp_path / "src" / "deborex"
    tests = tmp_path / "tests"
    src.mkdir(parents=True)
    tests.mkdir()
    (src / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tests / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='t'\n", encoding="utf-8")
    first = build_source_tree_manifest(tmp_path, repo_root=tmp_path)
    second = build_source_tree_manifest(tmp_path, repo_root=tmp_path)
    assert first["source_tree_fingerprint"] == second["source_tree_fingerprint"]
    assert first["file_count"] == 3
    assert first["historical_quote_dataset_hashed"] is False
    (src / "a.py").write_text("x = 2\n", encoding="utf-8")
    changed = build_source_tree_manifest(tmp_path, repo_root=tmp_path)
    assert changed["source_tree_fingerprint"] != first["source_tree_fingerprint"]
