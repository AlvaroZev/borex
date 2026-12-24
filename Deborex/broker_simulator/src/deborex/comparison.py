"""Normal-vs-stressed scenario comparison orchestration.

Runs independent portfolio replays with identical intents and market data.
Does not mutate original quotes or share portfolio state across scenarios.
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from deborex import ENGINE_VERSION
from deborex.engine import BrokerEngine
from deborex.profile import BrokerProfile
from deborex.quotes import QuoteProvider
from deborex.schemas import OrderIntent
from deborex.cost_attribution import OCCUPANCY_ALLOW_MULTIPLE, validate_occupancy_policy
from deborex.stress import (
    ADVERSITY_NORMAL,
    ADVERSITY_STRESSED,
    PRESETS,
    StressConfig,
    financing_coverage_status,
    stress_preset,
    stress_support_matrix,
    validate_adversity_mode,
    validate_stress_for_execution_mode,
)


def _stable_hash(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def fingerprint_intents(intents: Sequence[OrderIntent]) -> str:
    rows = []
    for it in intents:
        if hasattr(it, "model_dump"):
            rows.append(it.model_dump())
        else:
            rows.append(dict(it))
    return _stable_hash(rows)


def fingerprint_quotes(quotes: Optional[QuoteProvider]) -> str:
    if quotes is None:
        return _stable_hash({"quotes": None})
    payload = {
        "synthetic": bool(getattr(quotes, "synthetic", False)),
        "manifests": list(getattr(quotes, "manifests", []) or []),
        "symbols": {},
    }
    for sym, df in sorted((quotes.frames or {}).items()):
        # Hash values only — never mutate.
        cols = [c for c in ("timestamp", "bid", "ask", "sequence") if c in df.columns]
        payload["symbols"][sym] = {
            "n": int(len(df)),
            "sha256": _stable_hash(df[cols].astype(str).values.tolist()) if cols else _stable_hash([]),
        }
    return _stable_hash(payload)


def fingerprint_account(starting_balance: float, account_id: str) -> str:
    return _stable_hash(
        {"starting_balance": float(starting_balance), "account_id": str(account_id)}
    )


def fingerprint_instruments(symbols: Sequence[str]) -> str:
    from deborex.instruments import get_instrument

    rows = []
    for s in sorted(set(symbols)):
        spec = get_instrument(s)
        rows.append(
            {
                "symbol": spec.symbol,
                "contract_size": spec.contract_size,
                "margin_rate": spec.margin_rate,
                "tick_size": spec.tick_size,
                "known": spec.known,
            }
        )
    return _stable_hash(rows)


@dataclass
class ScenarioSpec:
    name: str
    adversity_mode: str
    stress: Optional[StressConfig] = None


@dataclass
class ScenarioResult:
    name: str
    adversity_mode: str
    stress_config: Optional[dict[str, Any]]
    snapshot: dict[str, Any]
    trades: list[dict[str, Any]]
    pending_exits: list[dict[str, Any]]
    stress_diagnostics: dict[str, Any]
    starting_equity: float
    ending_balance: float
    ending_equity: float
    net_profit: float
    profit_factor: float
    closed_trades: int
    open_positions: int
    pending_entries: int
    pending_exits_count: int
    pending_executions: int
    commission_total: float
    financing_total: float
    spread_cost_proxy: float
    incremental_spread_stress_cost: float
    slippage_cost_proxy: float
    baseline_spread_cost_account: float
    incremental_stress_spread_cost_account: float
    slippage_cost_account: float
    cost_attribution_coverage: str
    exit_lifecycle: list[dict[str, Any]]
    cost_ledger: list[dict[str, Any]]
    occupancy_policy: str
    financing_coverage: str
    commission_coverage: str
    commission_charged: float
    realized_pnl: float
    floating_pnl: float
    max_balance_drawdown_abs: Optional[float]
    max_balance_drawdown_pct: Optional[float]
    quote_path_full_spread_widening_sum_price_units: float
    per_fill_incremental_stress_price_units_sum: float
    execution_path: str
    wipeout: bool
    max_drawdown_abs: Optional[float]
    max_drawdown_pct: Optional[float]
    max_margin_utilization: Optional[float]
    min_margin_level_pct: Optional[float]
    max_open_positions: int
    max_used_margin: Optional[float]
    liquidation_events: list[dict[str, Any]]
    equity_curve: list[dict[str, Any]]
    end_of_run_exposure: dict[str, Any]
    portfolio_risk: dict[str, Any]
    input_fingerprints: dict[str, str]
    metric_coverage: dict[str, str]
    result_hash: str = ""
    scenario_role: str = "candidate_execution_scenario"
    economic_fingerprint: str = ""


def _profit_factor(trades: list[dict[str, Any]]) -> float:
    gains = sum(float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) > 0)
    losses = sum(float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) < 0)
    if losses == 0:
        return float("inf") if gains > 0 else 0.0
    return gains / abs(losses)


def _clone_quotes(src: Optional[QuoteProvider]) -> Optional[QuoteProvider]:
    if src is None:
        return None
    dst = QuoteProvider()
    dst.frames = {k: v.copy(deep=True) for k, v in src.frames.items()}
    dst.manifests = list(src.manifests)
    dst.synthetic = src.synthetic
    return dst


def default_scenario_suite(presets: Sequence[str] | None = None) -> list[ScenarioSpec]:
    names = list(presets) if presets is not None else ["mild", "moderate", "severe", "tail"]
    out = [ScenarioSpec(name="normal", adversity_mode=ADVERSITY_NORMAL, stress=None)]
    for n in names:
        out.append(
            ScenarioSpec(
                name=f"stressed_{n}",
                adversity_mode=ADVERSITY_STRESSED,
                stress=stress_preset(n),
            )
        )
    return out


def run_scenario(
    *,
    name: str,
    adversity_mode: str,
    stress: Optional[StressConfig],
    profile: BrokerProfile,
    market,
    quotes: Optional[QuoteProvider],
    intents: Sequence[OrderIntent],
    starting_balance: float,
    execution_mode: str,
    session_id: str,
    account_id: str = "default",
    advance_to: Optional[str] = None,
    occupancy_policy: str = OCCUPANCY_ALLOW_MULTIPLE,
    execution_path: str = "shared_fixture",
    scenario_role: str = "candidate_execution_scenario",
    defer_market_fills_after_eligibility: bool = True,
) -> ScenarioResult:
    mode = validate_adversity_mode(adversity_mode)
    cfg = None
    if mode == ADVERSITY_STRESSED:
        if stress is None:
            raise ValueError("stressed mode requires a StressConfig")
        cfg = StressConfig.from_dict(stress.to_dict())
        cfg.validate(known_symbols=None)
        validate_stress_for_execution_mode(cfg, execution_mode)
    occ = validate_occupancy_policy(occupancy_policy)

    intent_fp = fingerprint_intents(intents)
    quote_fp = fingerprint_quotes(quotes)
    account_fp = fingerprint_account(starting_balance, account_id)
    symbols = [getattr(it, "symbol", None) or "" for it in intents]
    symbols = [s for s in symbols if s]
    instr_fp = fingerprint_instruments(symbols)
    stress_fp = "normal" if cfg is None else cfg.config_hash()

    eng = BrokerEngine(
        profile=copy.deepcopy(profile),
        market=market,
        session_id=f"{session_id}:{name}",
        account_id=account_id,
        starting_balance=starting_balance,
        execution_mode=execution_mode,
        quotes=_clone_quotes(quotes),
        adversity_mode=mode,
        stress_config=cfg,
        occupancy_policy=occ,
        defer_market_fills_after_eligibility=defer_market_fills_after_eligibility,
    )
    # Chronological: advance market to each intent time before submitting it so
    # pending entries/exits and SL/TP remain causal relative to other intents.
    last_ts = None
    for i, intent in enumerate(intents):
        if i > 0:
            eng.advance_to(intent.event_time)
        eng.submit_intent(intent)
        last_ts = intent.event_time
    if advance_to:
        eng.advance_to(advance_to)
    elif last_ts:
        eng.advance_to(last_ts)

    trades = [t.__dict__ for t in eng.trades]
    pending = eng.pending_exit_snapshots()
    exposure = eng.end_of_run_exposure()
    risk = eng.risk.summary()
    start = float(starting_balance)
    end_balance = float(eng.balance)
    end_equity = float(risk.get("ending_equity") if risk.get("ending_equity") is not None else end_balance)
    net = end_equity - start
    pf = _profit_factor(trades)
    commission = sum(float(t["commission"]) for t in trades)
    commission_charged = float(sum(float(e.commission or 0.0) for e in eng.events))
    financing = sum(float(t["swap"]) for t in trades)
    per_fill_incr_px = 0.0
    for row in eng.cost_ledger:
        comp = row.get("incremental_stress_spread_cost") or {}
        if comp.get("price_units") is not None:
            per_fill_incr_px += float(comp["price_units"])
    realized = end_balance - start
    floating = end_equity - end_balance
    diag = eng.stress_diagnostics
    coverage = financing_coverage_status(
        swap_model=eng.profile.swap_model,
        stress_multiplier=float(cfg.financing.multiplier) if cfg else 1.0,
    )
    wipeout = bool(risk.get("wipeout_detected")) or end_equity <= 0

    metric_coverage = {
        "max_drawdown_abs": "AVAILABLE",
        "max_drawdown_pct": "AVAILABLE" if risk.get("max_drawdown_pct") is not None else "NULL_PEAK_NONPOSITIVE",
        "max_margin_utilization": (
            "AVAILABLE"
            if risk.get("max_margin_utilization") is not None
            else ("NULL_NO_MARGIN_OBSERVED" if risk.get("max_used_margin", 0) == 0 else "NULL_UNDEFINED")
        ),
        "min_margin_level_pct": (
            "AVAILABLE" if risk.get("min_margin_level_pct") is not None else "NULL_NO_USED_MARGIN"
        ),
        "margin_model": risk.get("margin_coverage") or "UNKNOWN",
        "mark_model": risk.get("mark_coverage") or "UNKNOWN",
        "financing": coverage,
        "pending_entries": "ASYNC_PENDING_ENTRY_QUOTE_EVENTS",
        "conversion": (risk.get("conversion_coverage") or "UNKNOWN"),
        "cost_attribution": diag.get("cost_attribution_coverage") or "UNKNOWN",
        "occupancy_policy": occ,
        "commission_coverage": (diag.get("commission_coverage") or {}).get(
            "status", "COMMISSION_COVERAGE_INCOMPLETE"
        ),
    }

    # Append unresolved pending exits into lifecycle for reporting.
    for pe in pending:
        eng.exit_lifecycle.append(
            {
                **pe,
                "status": "unresolved",
                "scenario_note": "end_of_run_unresolved_pending_exit",
            }
        )

    fps = {
        "intents": intent_fp,
        "quotes": quote_fp,
        "instruments": instr_fp,
        "account": account_fp,
        "stress_config": stress_fp,
        "engine_version": ENGINE_VERSION,
        "profile_id": eng.profile.profile_id,
        "profile_version": eng.profile.profile_version,
        "execution_mode": execution_mode,
        "occupancy_policy": occ,
        "scenario": name,
        "execution_path": execution_path,
    }

    result = ScenarioResult(
        name=name,
        adversity_mode=mode,
        stress_config=None if cfg is None else cfg.to_dict(),
        snapshot=eng.snapshot(),
        trades=trades,
        pending_exits=pending,
        stress_diagnostics=diag,
        starting_equity=start,
        ending_balance=end_balance,
        ending_equity=end_equity,
        net_profit=net,
        profit_factor=pf,
        closed_trades=len(trades),
        open_positions=len(eng.positions),
        pending_entries=int(exposure.get("n_pending_entries") or 0),
        pending_exits_count=len(pending),
        pending_executions=len(pending) + int(exposure.get("n_pending_entries") or 0),
        commission_total=commission,
        financing_total=financing,
        spread_cost_proxy=float(diag.get("quote_path_full_spread_widening_sum_price_units", 0.0)),
        incremental_spread_stress_cost=float(per_fill_incr_px),
        slippage_cost_proxy=float(diag.get("slippage_cost_proxy_sum_price_units", 0.0)),
        baseline_spread_cost_account=float(diag.get("baseline_spread_cost_account", 0.0)),
        incremental_stress_spread_cost_account=float(
            diag.get("incremental_stress_spread_cost_account", 0.0)
        ),
        slippage_cost_account=float(diag.get("slippage_cost_account", 0.0)),
        cost_attribution_coverage=str(diag.get("cost_attribution_coverage") or "OK"),
        exit_lifecycle=list(eng.exit_lifecycle),
        cost_ledger=list(eng.cost_ledger),
        occupancy_policy=occ,
        financing_coverage=coverage,
        commission_coverage=(diag.get("commission_coverage") or {}).get(
            "status", "COMMISSION_COVERAGE_INCOMPLETE"
        ),
        commission_charged=commission_charged,
        realized_pnl=realized,
        floating_pnl=floating,
        max_balance_drawdown_abs=risk.get("max_balance_drawdown_abs"),
        max_balance_drawdown_pct=risk.get("max_balance_drawdown_pct"),
        quote_path_full_spread_widening_sum_price_units=float(
            diag.get("quote_path_full_spread_widening_sum_price_units", 0.0)
        ),
        per_fill_incremental_stress_price_units_sum=float(per_fill_incr_px),
        execution_path=execution_path,
        wipeout=wipeout,
        max_drawdown_abs=risk.get("max_drawdown_abs"),
        max_drawdown_pct=risk.get("max_drawdown_pct"),
        max_margin_utilization=risk.get("max_margin_utilization"),
        min_margin_level_pct=risk.get("min_margin_level_pct"),
        max_open_positions=int(risk.get("max_open_positions") or 0),
        max_used_margin=risk.get("max_used_margin"),
        liquidation_events=list(risk.get("liquidation_events") or []),
        equity_curve=[o.to_dict() for o in eng.risk.observations],
        end_of_run_exposure=exposure,
        portfolio_risk=risk,
        input_fingerprints=fps,
        metric_coverage=metric_coverage,
    )
    result.result_hash = _stable_hash(
        {
            "name": result.name,
            "ending_equity": result.ending_equity,
            "ending_balance": result.ending_balance,
            "net_profit": result.net_profit,
            "profit_factor": result.profit_factor if result.profit_factor != float("inf") else "inf",
            "max_drawdown_abs": result.max_drawdown_abs,
            "max_drawdown_pct": result.max_drawdown_pct,
            "trades": [
                {
                    "position_id": t["position_id"],
                    "open_price": t["open_price"],
                    "close_price": t["close_price"],
                    "net_pnl": t["net_pnl"],
                    "exit_reason": t["exit_reason"],
                }
                for t in trades
            ],
            "pending_exits": pending,
            "stress_config_hash": fps["stress_config"],
        }
    )
    result.scenario_role = validate_scenario_role(scenario_role)
    result.economic_fingerprint = economic_fingerprint(result)
    return result


ROLE_CANDIDATE = "candidate_execution_scenario"
ROLE_TRUNCATED_CONTROL = "intentionally_truncated_control"
ROLE_ALIAS = "compatibility_alias"
VALID_SCENARIO_ROLES = {ROLE_CANDIDATE, ROLE_TRUNCATED_CONTROL, ROLE_ALIAS}

APPLICABILITY_SYNTHETIC = "SYNTHETIC_NOT_STRATEGY_EVIDENCE"
CONTROL_STATUS_PRESENT = "INTENTIONALLY_UNRESOLVED_END_OF_STREAM_CONTROL_PRESENT"


def validate_scenario_role(role: str) -> str:
    r = (role or ROLE_CANDIDATE).strip()
    if r not in VALID_SCENARIO_ROLES:
        raise ValueError(f"scenario_role must be one of {sorted(VALID_SCENARIO_ROLES)}; got {role!r}")
    return r


def economic_fingerprint(result: ScenarioResult) -> str:
    """Identity of economic outputs, excluding scenario labels and path metadata."""
    exposure = result.end_of_run_exposure or {}
    unresolved = []
    for row in exposure.get("unresolved_executions") or []:
        unresolved.append(
            {
                "request_id": row.get("request_id"),
                "position_id": row.get("position_id"),
                "symbol": row.get("symbol"),
                "status": row.get("status"),
                "armed": row.get("armed"),
                "events_seen": row.get("events_seen"),
                "events_required": row.get("events_required"),
                "remaining_quote_events": row.get("remaining_quote_events"),
            }
        )
    pf = result.profit_factor if result.profit_factor != float("inf") else "inf"
    return _stable_hash(
        {
            "adversity_mode": result.adversity_mode,
            "ending_balance": result.ending_balance,
            "ending_equity": result.ending_equity,
            "net_profit": result.net_profit,
            "realized_pnl": result.realized_pnl,
            "floating_pnl": result.floating_pnl,
            "profit_factor": pf,
            "closed_trades": result.closed_trades,
            "open_positions": result.open_positions,
            "pending_entries": result.pending_entries,
            "pending_exits": result.pending_exits_count,
            "commission_charged": result.commission_charged,
            "financing_total": result.financing_total,
            "quotes": (result.input_fingerprints or {}).get("quotes"),
            "stress_config": (result.input_fingerprints or {}).get("stress_config"),
            "occupancy_policy": result.occupancy_policy,
            "trades": [
                {
                    "position_id": t["position_id"],
                    "open_price": t["open_price"],
                    "close_price": t["close_price"],
                    "net_pnl": t["net_pnl"],
                    "exit_reason": t["exit_reason"],
                }
                for t in result.trades
            ],
            "unresolved": unresolved,
        }
    )


def _looks_like_truncation_control(result: ScenarioResult) -> bool:
    if result.scenario_role == ROLE_TRUNCATED_CONTROL:
        return True
    text = f"{result.name} {result.execution_path}".lower()
    if "truncat" in text:
        return True
    return "tail" in text and "unresolved" in text


def resolve_scenario_roles(
    results: Sequence[ScenarioResult],
) -> tuple[dict[str, str], dict[str, str]]:
    """Return (name -> role, alias name -> canonical control name).

    Economically identical truncation variants are not independent observations.
    The canonical row prefers a name containing 'truncated'. Others become
    compatibility aliases. Non-truncation scenarios are left unchanged even if
    their economic fingerprints differ or match.
    """
    roles = {r.name: validate_scenario_role(r.scenario_role) for r in results}
    aliases: dict[str, str] = {}
    groups: dict[str, list[ScenarioResult]] = {}
    for r in results:
        fp = r.economic_fingerprint or economic_fingerprint(r)
        groups.setdefault(fp, []).append(r)
    for group in groups.values():
        if len(group) < 2:
            continue
        if not any(_looks_like_truncation_control(r) for r in group):
            continue
        ordered = sorted(
            group,
            key=lambda r: (
                0 if "truncated" in r.name else 1,
                0 if roles[r.name] == ROLE_TRUNCATED_CONTROL else 1,
                r.name,
            ),
        )
        canonical = ordered[0]
        roles[canonical.name] = ROLE_TRUNCATED_CONTROL
        for other in ordered[1:]:
            if roles[other.name] == ROLE_CANDIDATE and not _looks_like_truncation_control(other):
                continue
            roles[other.name] = ROLE_ALIAS
            aliases[other.name] = canonical.name
    return roles, aliases


def build_verdict_domains(
    results: Sequence[ScenarioResult],
    resolved_roles: dict[str, str],
    alias_of: dict[str, str],
    *,
    engineering_evidence: Optional[dict[str, Any]] = None,
    legacy_verdict: str = "INCOMPLETE_EVIDENCE",
) -> dict[str, Any]:
    """Four independent result domains. None of them is a broker-fidelity pass."""
    evidence = engineering_evidence or {}
    tests_passed = evidence.get("tests_passed")
    determinism_ok = evidence.get("determinism_ok")
    if tests_passed is True and determinism_ok is True:
        engineering_status = "SYNTHETIC_ENGINEERING_ACCEPTANCE"
    elif tests_passed is False or determinism_ok is False:
        engineering_status = "ENGINEERING_NOT_ACCEPTED"
    else:
        engineering_status = "ENGINEERING_EVIDENCE_NOT_ATTACHED"

    candidates = [r for r in results if resolved_roles.get(r.name) == ROLE_CANDIDATE]
    controls = [r for r in results if resolved_roles.get(r.name) == ROLE_TRUNCATED_CONTROL]
    incomplete = [r for r in candidates if r.pending_executions > 0]
    complete = [r for r in candidates if r.pending_executions == 0]

    def _ids(rows: Sequence[ScenarioResult]) -> list[dict[str, Any]]:
        out = []
        for r in rows:
            for item in (r.end_of_run_exposure or {}).get("unresolved_executions") or []:
                out.append({"scenario": r.name, **item})
        return out

    financing_values = sorted({r.financing_coverage for r in results})
    commission_values = sorted({r.commission_coverage for r in results})
    screen_rows = []
    for r in results:
        pf = r.profit_factor if r.profit_factor != float("inf") else "inf"
        screen_rows.append(
            {
                "scenario": r.name,
                "scenario_role": resolved_roles.get(r.name),
                **role_count_flags(resolved_roles.get(r.name) or ROLE_CANDIDATE),
                "ending_balance": r.ending_balance,
                "ending_equity": r.ending_equity,
                "realized_pnl": r.realized_pnl,
                "floating_pnl": r.floating_pnl,
                "net_profit": r.net_profit,
                "profit_factor": pf,
                "max_drawdown_abs": r.max_drawdown_abs,
                "max_drawdown_pct": r.max_drawdown_pct,
                "max_balance_drawdown_abs": r.max_balance_drawdown_abs,
                "max_margin_utilization": r.max_margin_utilization,
                "min_margin_level_pct": r.min_margin_level_pct,
                "commission_charged": r.commission_charged,
                "financing_total": r.financing_total,
            }
        )
    return {
        "engineering_mechanics": {
            "status": engineering_status,
            "implies_broker_fidelity": False,
            "tests_passed": tests_passed,
            "determinism_ok": determinism_ok,
            "note": "Synthetic engineering acceptance does not imply broker fidelity.",
        },
        "candidate_execution_completeness": {
            "candidate_scenario_count": len(candidates),
            "complete_scenario_count": len(complete),
            "incomplete_scenario_count": len(incomplete),
            "candidate_names": [r.name for r in candidates],
            "incomplete_names": [r.name for r in incomplete],
            "unresolved_execution_identities": _ids(incomplete),
            "any_candidate_unresolved": bool(incomplete),
            "status": (
                "CANDIDATE_EXECUTION_INCOMPLETE" if incomplete else "CANDIDATE_EXECUTION_COMPLETE"
            ),
            "intentionally_truncated_controls": [
                {
                    "scenario": r.name,
                    "pending_entries": r.pending_entries,
                    "unresolved_executions": r.pending_executions,
                    "identities": (r.end_of_run_exposure or {}).get("unresolved_executions"),
                }
                for r in controls
            ],
            "compatibility_aliases": [
                {"scenario": name, "alias_of": canon} for name, canon in sorted(alias_of.items())
            ],
            "control_status": (
                CONTROL_STATUS_PRESENT if controls else "NO_TRUNCATION_CONTROL"
            ),
            "note": (
                "Intentionally truncated controls stay visible and are excluded from "
                "candidate completeness. They are not discarded."
            ),
        },
        "synthetic_economic_screen": {
            "applicability": APPLICABILITY_SYNTHETIC,
            "status": "SYNTHETIC_ECONOMIC_SCREEN_NOT_STRATEGY_EVIDENCE",
            "legacy_combined_verdict": legacy_verdict,
            "scenarios": screen_rows,
            "note": (
                "Raw PnL and profit factor are unchanged engine outputs. "
                "They are not evidence about AlexG8, AlexG9, or any live strategy."
            ),
        },
        "broker_fidelity_and_cost_coverage": {
            "status": "BROKER_FIDELITY_NO_GO",
            "broker_fidelity": "NO_GO",
            "commission_coverage": commission_values,
            "commission_broker_verified": False,
            "commission_note": (
                "COMMISSION_MODELED means the loaded profile per-side rate was applied. "
                "The historical deal audit was not re-executed."
            ),
            "financing_coverage": financing_values,
            "margin": "MODELED_FROM_INSTRUMENT_SPEC_NOT_BROKER_CERTIFIED",
            "robust_pass": False,
            "note": "No domain promotes the simulator to ROBUST_PASS while required evidence is missing.",
        },
    }


def role_count_flags(role: str) -> dict[str, bool]:
    """Deterministic scenario-role flags. These are not statistical sample indicators."""
    return {
        "counts_toward_candidate_scenario_count": role == ROLE_CANDIDATE,
        "counts_toward_control_scenario_count": role == ROLE_TRUNCATED_CONTROL,
        "counts_toward_compatibility_alias_count": role == ROLE_ALIAS,
    }


def candidate_floor_pool(results: Sequence[Any], resolved_roles: dict[str, str]) -> list[Any]:
    """Candidates only. Prefer stressed candidates when present. Aliases and controls excluded."""
    independent = [r for r in results if resolved_roles[r.name] != ROLE_ALIAS]
    candidates = [r for r in independent if resolved_roles[r.name] == ROLE_CANDIDATE]
    candidate_stressed = [r for r in candidates if r.adversity_mode == ADVERSITY_STRESSED]
    return candidate_stressed if candidate_stressed else list(candidates)


def candidate_scenario_floors(results: Sequence[Any], resolved_roles: dict[str, str]) -> dict[str, Any]:
    """Candidate-only min net profit and min profit factor. Not a statistical lower bound."""
    pool = candidate_floor_pool(results, resolved_roles)
    nets = [float(r.net_profit) for r in pool]
    pfs_raw = []
    for r in pool:
        pf = float(r.profit_factor)
        pfs_raw.append(1e100 if pf == float("inf") else pf)
    floor_net = min(nets) if nets else None
    floor_pf_raw = min(pfs_raw) if pfs_raw else None
    return {
        "floor_pool": pool,
        "floor_pool_names": [r.name for r in pool],
        "min_net_profit": floor_net,
        "min_profit_factor_raw": floor_pf_raw,
        "min_profit_factor": (
            None if floor_pf_raw is None else ("inf" if floor_pf_raw >= 1e99 else floor_pf_raw)
        ),
        "control_included_min_net_profit": min(
            (float(r.net_profit) for r in results if resolved_roles[r.name] != ROLE_ALIAS),
            default=None,
        ),
        "all_rows_min_net_profit": min((float(r.net_profit) for r in results), default=None),
    }


def render_scenario_role_markdown(table: Sequence[dict[str, Any]]) -> str:
    headers = [
        "scenario",
        "scenario_role",
        "net_profit",
        "profit_factor",
        "pending_entries",
        "unresolved_executions",
        "counts_toward_candidate_scenario_count",
        "counts_toward_control_scenario_count",
        "counts_toward_compatibility_alias_count",
    ]
    lines = [
        "# Scenario roles",
        "",
        "Applicability label: `SYNTHETIC_NOT_STRATEGY_EVIDENCE`.",
        "These rows are deterministic scenario configurations, not independent market observations.",
        "",
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for row in table:
        lines.append("| " + " | ".join(str(row.get(h, "")) for h in headers) + " |")
    lines.append("")
    return "\n".join(lines)


def verify_common_inputs(
    results: Sequence[ScenarioResult], *, allow_distinct_quote_inputs: bool = False
) -> None:
    if not results:
        raise ValueError("no scenario results")
    keys = ["intents", "quotes", "instruments", "account", "execution_mode", "engine_version", "profile_id", "profile_version"]
    if allow_distinct_quote_inputs:
        keys = [k for k in keys if k != "quotes"]
    ref = results[0].input_fingerprints
    for r in results[1:]:
        for k in keys:
            if r.input_fingerprints.get(k) != ref.get(k):
                raise ValueError(
                    f"comparison input mismatch on {k}: "
                    f"{results[0].name}={ref.get(k)} vs {r.name}={r.input_fingerprints.get(k)}"
                )


def _null_safe(value: Any, coverage: str) -> Any:
    """Never coerce missing metrics to 0 — keep null with coverage label elsewhere."""
    return value


def compare_scenarios(
    results: Sequence[ScenarioResult],
    *,
    require_profit_factor_gt_1: bool = True,
    require_margin_metrics: bool = True,
    allow_distinct_quote_inputs: bool = False,
    engineering_evidence: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    if not results:
        raise ValueError("no scenario results")
    verify_common_inputs(results, allow_distinct_quote_inputs=allow_distinct_quote_inputs)
    resolved_roles, alias_of = resolve_scenario_roles(results)

    table = []
    for r in results:
        role = resolved_roles[r.name]
        table.append(
            {
                "scenario": r.name,
                "scenario_role": role,
                **role_count_flags(role),
                "alias_of": alias_of.get(r.name),
                "economic_fingerprint": r.economic_fingerprint or economic_fingerprint(r),
                "adversity_mode": r.adversity_mode,
                "starting_equity": r.starting_equity,
                "ending_balance": r.ending_balance,
                "ending_equity": r.ending_equity,
                "net_profit": r.net_profit,
                "realized_pnl": r.realized_pnl,
                "floating_pnl": r.floating_pnl,
                "profit_factor": r.profit_factor if r.profit_factor != float("inf") else "inf",
                "max_drawdown_abs": _null_safe(r.max_drawdown_abs, r.metric_coverage.get("max_drawdown_abs", "")),
                "max_drawdown_pct": r.max_drawdown_pct,
                "max_balance_drawdown_abs": r.max_balance_drawdown_abs,
                "max_balance_drawdown_pct": r.max_balance_drawdown_pct,
                "max_margin_utilization": r.max_margin_utilization,
                "min_margin_level_pct": r.min_margin_level_pct,
                "max_open_positions": r.max_open_positions,
                "max_used_margin": r.max_used_margin,
                "liquidation_events_n": len(r.liquidation_events),
                "wipeout": r.wipeout,
                "closed_trades": r.closed_trades,
                "open_positions": r.open_positions,
                "pending_entries": r.pending_entries,
                "pending_exits": r.pending_exits_count,
                "unresolved_executions": r.pending_executions,
                "unresolved_identities": (r.end_of_run_exposure or {}).get("unresolved_executions"),
                "execution_path": r.execution_path,
                "quote_fingerprint": r.input_fingerprints.get("quotes"),
                "quote_path_full_spread_widening_sum_price_units": r.quote_path_full_spread_widening_sum_price_units,
                "quote_path_widening_meaning": (
                    "Sum over processed quote events of max(0, stressed_full_spread - raw_full_spread). "
                    "Full spread is ask-bid (both sides). Includes quotes that do not produce fills. "
                    "Not equal to the per-fill executable-side incremental cost."
                ),
                "per_fill_incremental_stress_price_units_sum": r.per_fill_incremental_stress_price_units_sum,
                "slippage_cost_proxy_price_units": r.slippage_cost_proxy,
                "baseline_half_spread_cost_account": r.baseline_spread_cost_account,
                "incremental_stress_spread_cost_account": r.incremental_stress_spread_cost_account,
                "additional_slippage_cost_account": r.slippage_cost_account,
                "cost_attribution_coverage": r.cost_attribution_coverage,
                "cost_units": "account_currency_USD_attribution_not_additional_debit",
                "occupancy_policy": r.occupancy_policy,
                "occupancy_note": (r.end_of_run_exposure or {}).get("note"),
                "commission_on_closed_trades": r.commission_total,
                "commission_charged_on_balance": r.commission_charged,
                "commission_coverage": r.commission_coverage,
                "commission_model": r.stress_diagnostics.get("commission_coverage"),
                "financing": r.financing_total,
                "financing_coverage": r.financing_coverage,
                "metric_coverage": r.metric_coverage,
                "n_stop_triggers": r.stress_diagnostics.get("n_stop_triggers", 0),
                "n_delayed_exits_filled": r.stress_diagnostics.get("n_delayed_stop_exits", 0),
                "result_hash": r.result_hash,
                "stress_config_hash": r.input_fingerprints.get("stress_config"),
            }
        )

    independent = [r for r in results if resolved_roles[r.name] != ROLE_ALIAS]
    stressed_independent = [r for r in independent if r.adversity_mode == ADVERSITY_STRESSED]
    cohort = stressed_independent if stressed_independent else list(independent)
    candidates = [r for r in independent if resolved_roles[r.name] == ROLE_CANDIDATE]
    controls = [r for r in independent if resolved_roles[r.name] == ROLE_TRUNCATED_CONTROL]
    floors = candidate_scenario_floors(results, resolved_roles)
    floor_pool = floors["floor_pool"]
    floor_net = floors["min_net_profit"]
    floor_pf = floors["min_profit_factor_raw"]
    candidate_stressed = [r for r in candidates if r.adversity_mode == ADVERSITY_STRESSED]

    incomplete_reasons: list[str] = []
    if any(r.financing_coverage == "FINANCING_COVERAGE_INCOMPLETE" for r in results):
        incomplete_reasons.append("FINANCING_COVERAGE_INCOMPLETE")
    if any(r.commission_coverage == "COMMISSION_COVERAGE_INCOMPLETE" for r in results):
        incomplete_reasons.append("COMMISSION_COVERAGE_INCOMPLETE")
    explicit_control = any(resolved_roles[r.name] == ROLE_TRUNCATED_CONTROL for r in results)
    unresolved_pool = candidates if explicit_control else cohort
    if any(r.pending_executions > 0 for r in unresolved_pool):
        incomplete_reasons.append("UNRESOLVED_PENDING_EXECUTIONS")
    if require_margin_metrics:
        for r in cohort:
            if r.max_drawdown_abs is None:
                incomplete_reasons.append(f"{r.name}:MISSING_DRAWDOWN")
            mc = r.metric_coverage.get("margin_model", "")
            cc = (r.portfolio_risk or {}).get("conversion_coverage", "")
            if "UNKNOWN" in str(mc) or mc in {
                "MARGIN_PARTIAL_UNKNOWN_INSTRUMENTS",
                "MARGIN_CONVERSION_INCOMPLETE",
            }:
                if r.max_open_positions > 0:
                    incomplete_reasons.append(f"{r.name}:MARGIN_COVERAGE_INCOMPLETE")
            if cc == "CONVERSION_UNAVAILABLE" and r.max_open_positions > 0:
                incomplete_reasons.append(f"{r.name}:MARGIN_CONVERSION_UNAVAILABLE")

    wipe = any(r.wipeout for r in cohort)
    fail_profit = any(r.ending_equity <= r.starting_equity for r in cohort)
    fail_pf = False
    if require_profit_factor_gt_1:
        fail_pf = any(
            (r.profit_factor < 1.0 if r.profit_factor != float("inf") else False) for r in cohort
        )

    if incomplete_reasons:
        verdict = "INCOMPLETE_EVIDENCE"
    elif wipe or fail_profit or fail_pf:
        verdict = "ROBUST_FAIL"
    else:
        # Profitability gates passed, but broker reconciliation is not in this evidence set.
        verdict = "INCOMPLETE_EVIDENCE"
        incomplete_reasons.append("BROKER_FIDELITY_NO_GO")

    normal = next((r for r in results if r.adversity_mode == ADVERSITY_NORMAL), None)
    deterioration = []
    trade_diffs = []
    if normal is not None:
        normal_by_pid = {t["position_id"]: t for t in normal.trades}
        for r in candidate_stressed:
            deterioration.append(
                {
                    "scenario": r.name,
                    "net_profit_delta_vs_normal": r.net_profit - normal.net_profit,
                    "ending_equity_delta_vs_normal": r.ending_equity - normal.ending_equity,
                    "max_drawdown_abs_delta_vs_normal": (
                        None
                        if r.max_drawdown_abs is None or normal.max_drawdown_abs is None
                        else r.max_drawdown_abs - normal.max_drawdown_abs
                    ),
                }
            )
            for t in r.trades:
                nt = normal_by_pid.get(t["position_id"])
                if nt is None:
                    continue
                trade_diffs.append(
                    {
                        "scenario": r.name,
                        "position_id": t["position_id"],
                        "symbol": t["symbol"],
                        "normal_close": nt["close_price"],
                        "stressed_close": t["close_price"],
                        "close_delta": float(t["close_price"]) - float(nt["close_price"]),
                        "normal_net": nt["net_pnl"],
                        "stressed_net": t["net_pnl"],
                        "net_delta": float(t["net_pnl"]) - float(nt["net_pnl"]),
                        "stressed_exit_reason": t["exit_reason"],
                    }
                )

    largest_losses = []
    for r in cohort:
        for t in r.trades:
            if float(t["net_pnl"]) < 0:
                largest_losses.append(
                    {
                        "scenario": r.name,
                        "position_id": t["position_id"],
                        "symbol": t["symbol"],
                        "net_pnl": t["net_pnl"],
                        "exit_reason": t["exit_reason"],
                    }
                )
    largest_losses.sort(key=lambda x: x["net_pnl"])
    largest_losses = largest_losses[:20]

    delayed = []
    gaps = []
    for r in results:
        life = list(r.exit_lifecycle or [])
        filled = [x for x in life if x.get("status") == "filled"]
        unresolved = [x for x in life if x.get("status") == "unresolved"]
        delays = [int(x.get("delay_quote_events") or 0) for x in filled]
        delayed.append(
            {
                "scenario": r.name,
                "n_stop_triggers": int(r.stress_diagnostics.get("n_stop_triggers", 0) or 0),
                "n_pending_exits_created": int(r.stress_diagnostics.get("n_stop_triggers", 0) or 0),
                "n_completed_delayed_exits": int(
                    r.stress_diagnostics.get("n_delayed_stop_exits", 0) or 0
                ),
                "n_unresolved_pending_exits": len(unresolved),
                "delay_quote_events_list": delays,
                "delay_mean": (sum(delays) / len(delays)) if delays else None,
                "delay_median": (
                    sorted(delays)[len(delays) // 2] if delays else None
                ),
                "delay_max": max(delays) if delays else None,
                "lifecycle_records": life,
                "reconcile_ok": (
                    int(r.stress_diagnostics.get("n_delayed_stop_exits", 0) or 0) == len(filled)
                    and int(r.stress_diagnostics.get("n_stop_triggers", 0) or 0)
                    == len(filled) + len(unresolved)
                )
                or int(r.stress_diagnostics.get("n_stop_triggers", 0) or 0) == 0,
            }
        )
        gaps.append(
            {
                "scenario": r.name,
                "n_gap_through_events": r.stress_diagnostics.get("n_gap_through_events", 0),
                "n_delayed_stop_exits": r.stress_diagnostics.get("n_delayed_stop_exits", 0),
                "n_stop_triggers": r.stress_diagnostics.get("n_stop_triggers", 0),
            }
        )

    instrument_perf: dict[str, dict[str, float]] = {}
    for r in independent:
        for t in r.trades:
            sym = t["symbol"]
            bucket = instrument_perf.setdefault(sym, {})
            key = f"{r.name}_net"
            bucket[key] = bucket.get(key, 0.0) + float(t["net_pnl"])

    return {
        "engine_version": ENGINE_VERSION,
        "verdict": verdict,
        "verdict_reasons": incomplete_reasons
        + (["WIPEOUT"] if wipe else [])
        + (["ENDING_EQUITY_NOT_ABOVE_START"] if fail_profit else [])
        + (["PROFIT_FACTOR_LE_1"] if fail_pf else []),
        "scenario_set_min_net_profit": floor_net,
        "scenario_set_min_profit_factor": (
            None if floor_pf is None else (floor_pf if floor_pf < 1e99 else "inf")
        ),
        "scenario_set_floor_note": (
            "scenario_set_min_* is a floor over the candidate scenarios belonging to this "
            "experiment. It is not a statistical confidence interval, a guaranteed "
            "real-world lower bound, or a set of independent market observations. "
            "Controls and compatibility aliases stay visible and are excluded from the floor."
        ),
        "candidate_scenario_count": len(candidates),
        "control_scenario_count": len(controls),
        "compatibility_alias_count": len(alias_of),
        "unique_scenario_result_count": len(
            {
                (r.economic_fingerprint or economic_fingerprint(r))
                for r in results
                if resolved_roles[r.name] != ROLE_ALIAS
            }
        ),
        "compatibility_aliases": [
            {"scenario": name, "alias_of": canon} for name, canon in sorted(alias_of.items())
        ],
        "scenario_table": table,
        "normal_to_stressed_deltas": deterioration,
        "trade_level_execution_differences": trade_diffs,
        "instrument_level_performance": instrument_perf,
        "largest_stressed_losses": largest_losses,
        "delayed_exit_analysis": delayed,
        "gap_through_events": gaps,
        "equity_curves": {r.name: r.equity_curve for r in results},
        "input_fingerprints_reference": results[0].input_fingerprints,
        "stress_support_matrix": {
            mode: stress_support_matrix(mode)
            for mode in ("QUOTE_REPLAY", "BAR_ONLY_CAUSAL", "LEGACY_BAR_RECONCILIATION")
        },
        "limitations": [
            "Stress parameters are illustrative_not_calibrated engineering assumptions.",
            "Not a claim of IC Markets execution fidelity.",
            "scenario_set_min_* is a floor over the candidate scenarios in this experiment, not a statistical lower bound or an independent-sample estimate.",
            "Delay is counted in subsequent same-symbol quote events, not wall-clock milliseconds.",
            "Entry delay uses async PendingEntry; quotes at T are processed before intents at T.",
            "Cost attribution is diagnostic of embedded fill costs (account currency), not a second debit.",
            "Bar-only modes reject nonzero quote-path stress dimensions.",
        ],
        "financing_incomplete": "FINANCING_COVERAGE_INCOMPLETE" in incomplete_reasons,
        "presets_available": sorted(PRESETS),
        "verdict_domains": build_verdict_domains(
            results,
            resolved_roles,
            alias_of,
            engineering_evidence=engineering_evidence,
            legacy_verdict=verdict,
        ),
        "robust_pass_promoted": False,
    }


def write_comparison_report(
    path: Path, comparison: dict[str, Any], results: Sequence[ScenarioResult]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "comparison": comparison,
        "scenarios": [
            {
                "name": r.name,
                "adversity_mode": r.adversity_mode,
                "stress_config": r.stress_config,
                "input_fingerprints": r.input_fingerprints,
                "result_hash": r.result_hash,
                "snapshot": r.snapshot,
                "pending_exits": r.pending_exits,
                "end_of_run_exposure": r.end_of_run_exposure,
                "stress_diagnostics": r.stress_diagnostics,
                "portfolio_risk": r.portfolio_risk,
                "metric_coverage": r.metric_coverage,
                "metrics": {
                    "starting_equity": r.starting_equity,
                    "ending_balance": r.ending_balance,
                    "ending_equity": r.ending_equity,
                    "net_profit": r.net_profit,
                    "realized_pnl": r.realized_pnl,
                    "floating_pnl": r.floating_pnl,
                    "profit_factor": r.profit_factor if r.profit_factor != float("inf") else "inf",
                    "max_drawdown_abs": r.max_drawdown_abs,
                    "max_drawdown_pct": r.max_drawdown_pct,
                    "max_balance_drawdown_abs": r.max_balance_drawdown_abs,
                    "max_balance_drawdown_pct": r.max_balance_drawdown_pct,
                    "max_margin_utilization": r.max_margin_utilization,
                    "min_margin_level_pct": r.min_margin_level_pct,
                    "max_open_positions": r.max_open_positions,
                    "closed_trades": r.closed_trades,
                    "open_positions": r.open_positions,
                    "pending_entries": r.pending_entries,
                    "pending_exits": r.pending_exits_count,
                    "unresolved_executions": r.pending_executions,
                    "commission_on_closed_trades": r.commission_total,
                    "commission_charged_on_balance": r.commission_charged,
                    "commission_coverage": r.commission_coverage,
                    "financing_total": r.financing_total,
                    "quote_path_full_spread_widening_sum_price_units": r.quote_path_full_spread_widening_sum_price_units,
                    "per_fill_incremental_stress_price_units_sum": r.per_fill_incremental_stress_price_units_sum,
                    "slippage_cost_proxy_price_units": r.slippage_cost_proxy,
                    "baseline_half_spread_cost_account": r.baseline_spread_cost_account,
                    "incremental_stress_spread_cost_account": r.incremental_stress_spread_cost_account,
                    "additional_slippage_cost_account": r.slippage_cost_account,
                    "financing_coverage": r.financing_coverage,
                    "execution_path": r.execution_path,
                    "occupancy_policy": r.occupancy_policy,
                    "wipeout": r.wipeout,
                },
                "n_trades": len(r.trades),
            }
            for r in results
        ],
    }
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
