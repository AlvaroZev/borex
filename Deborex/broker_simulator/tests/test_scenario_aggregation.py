"""Discriminating candidate-only aggregation floors."""
from __future__ import annotations

from types import SimpleNamespace

from deborex.comparison import (
    ROLE_ALIAS,
    ROLE_CANDIDATE,
    ROLE_TRUNCATED_CONTROL,
    candidate_scenario_floors,
    role_count_flags,
)
from deborex.stress import ADVERSITY_STRESSED


def test_candidate_only_floors_exclude_worse_control_and_alias():
    roles = {
        "candidate": ROLE_CANDIDATE,
        "control": ROLE_TRUNCATED_CONTROL,
        "alias": ROLE_ALIAS,
    }
    rows = [
        SimpleNamespace(name="candidate", adversity_mode=ADVERSITY_STRESSED, net_profit=-1.0, profit_factor=0.90),
        SimpleNamespace(name="control", adversity_mode=ADVERSITY_STRESSED, net_profit=-10.0, profit_factor=0.10),
        SimpleNamespace(name="alias", adversity_mode=ADVERSITY_STRESSED, net_profit=-10.0, profit_factor=0.10),
    ]
    floors = candidate_scenario_floors(rows, roles)
    assert floors["min_net_profit"] == -1.0
    assert floors["min_profit_factor"] == 0.90
    assert floors["floor_pool_names"] == ["candidate"]
    # Including the control (non-alias cohort) would produce the wrong floor.
    assert floors["control_included_min_net_profit"] == -10.0
    assert floors["all_rows_min_net_profit"] == -10.0
    assert floors["control_included_min_net_profit"] != floors["min_net_profit"]

    flags = {name: role_count_flags(role) for name, role in roles.items()}
    assert flags["candidate"] == {
        "counts_toward_candidate_scenario_count": True,
        "counts_toward_control_scenario_count": False,
        "counts_toward_compatibility_alias_count": False,
    }
    assert flags["control"] == {
        "counts_toward_candidate_scenario_count": False,
        "counts_toward_control_scenario_count": True,
        "counts_toward_compatibility_alias_count": False,
    }
    assert flags["alias"] == {
        "counts_toward_candidate_scenario_count": False,
        "counts_toward_control_scenario_count": False,
        "counts_toward_compatibility_alias_count": True,
    }
    candidate_count = sum(1 for f in flags.values() if f["counts_toward_candidate_scenario_count"])
    control_count = sum(1 for f in flags.values() if f["counts_toward_control_scenario_count"])
    alias_count = sum(1 for f in flags.values() if f["counts_toward_compatibility_alias_count"])
    assert candidate_count == 1
    assert control_count == 1
    assert alias_count == 1
    # Alias shares control economics; unique non-alias economic results stay 2.
    unique_non_alias = {
        (roles[r.name], r.net_profit, r.profit_factor)
        for r in rows
        if roles[r.name] != ROLE_ALIAS
    }
    assert len(unique_non_alias) == 2
