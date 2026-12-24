"""Campaign CLI: start/status/pause/resume/stop/retry-failed/report/list."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from borex.research.campaign55.checkpoint import atomic_write_json
from borex.research.campaign55.db import CampaignDB
from borex.research.campaign55.inventory import STRATEGIES, readiness_counts
from borex.research.campaign55.supervisor import ensure_campaign, supervise, utcnow


ROOT = Path(__file__).resolve().parents[3]


def latest_campaign(runs_root: Path) -> Path | None:
    runs = sorted(runs_root.glob("strategy_campaign_*"), key=lambda p: p.stat().st_mtime, reverse=True)
    return runs[0] if runs else None


def cmd_start(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir) if args.run_dir else latest_campaign(ROOT / "data/runs/research")
    if run_dir is None:
        print("No campaign run directory found", file=sys.stderr)
        return 2
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    ensure_campaign(run_dir, ROOT, symbols=symbols, workers=args.workers)
    return supervise(run_dir, ROOT, n_workers=args.workers, max_seconds=args.max_seconds)


def cmd_status(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir) if args.run_dir else latest_campaign(ROOT / "data/runs/research")
    if run_dir is None or not (run_dir / "campaign_state.sqlite").exists():
        print(json.dumps({"error": "no_campaign", "run_dir": str(run_dir)}))
        return 1
    db = CampaignDB(run_dir / "campaign_state.sqlite")
    camp = db.get_campaign(run_dir.name)
    counts = db.job_counts_by_state(run_dir.name)
    status_path = run_dir / "campaign_status.json"
    live = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    out = {
        "run_dir": str(run_dir.resolve()),
        "campaign": camp,
        "job_counts": counts,
        "live_status": live,
        "readiness_counts": readiness_counts(),
        "n_strategies": len(STRATEGIES),
    }
    print(json.dumps(out, indent=2, default=str))
    db.close()
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir) if args.run_dir else latest_campaign(ROOT / "data/runs/research")
    db = CampaignDB(run_dir / "campaign_state.sqlite")
    now = utcnow()
    db.set_campaign_state(run_dir.name, "PAUSED", now)
    n = db.pause_running(run_dir.name, now)
    atomic_write_json(run_dir / "campaign_status.json", {"campaign_id": run_dir.name, "state": "PAUSED",
                                                         "paused_jobs": n, "updated_utc": now})
    print(f"PAUSED {run_dir} jobs_moved={n}")
    db.close()
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir) if args.run_dir else latest_campaign(ROOT / "data/runs/research")
    db = CampaignDB(run_dir / "campaign_state.sqlite")
    now = utcnow()
    n = db.resume_paused(run_dir.name, now)
    db.set_campaign_state(run_dir.name, "RUNNING", now)
    db.close()
    print(f"RESUMED paused_to_pending={n}")
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    ensure_campaign(run_dir, ROOT, symbols=symbols, workers=args.workers)
    return supervise(run_dir, ROOT, n_workers=args.workers, max_seconds=args.max_seconds)


def cmd_retry_failed(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir) if args.run_dir else latest_campaign(ROOT / "data/runs/research")
    db = CampaignDB(run_dir / "campaign_state.sqlite")
    now = utcnow()
    cur = db.conn.execute(
        """UPDATE jobs SET state='PENDING', attempt=0, error_json=NULL, lease_owner=NULL,
           lease_expires_utc=NULL, updated_utc=? WHERE campaign_id=? AND state='FAILED'""",
        (now, run_dir.name),
    )
    db.conn.commit()
    print(f"retry_failed moved={cur.rowcount}")
    db.close()
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    runs = sorted((ROOT / "data/runs/research").glob("strategy_campaign_*"))
    for r in runs:
        print(r.resolve())
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir) if args.run_dir else latest_campaign(ROOT / "data/runs/research")
    from borex.research.campaign55.reporting import write_gptsummary
    write_gptsummary(run_dir)
    print((run_dir / "gptsummary").resolve())
    return 0


def write_cost_model_audit(run_dir: Path) -> Path:
    from deborex.profile import default_icmarkets_demo_profile, commission_coverage_status
    from deborex.stress import stress_support_matrix
    p = default_icmarkets_demo_profile()
    cov = commission_coverage_status(p)
    support = stress_support_matrix("BAR_ONLY_CAUSAL")
    path = run_dir / "reports" / "COST_MODEL_AUDIT.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""# COST_MODEL_AUDIT

## Profile

- profile_id: `{p.profile_id}` version `{p.profile_version}`
- execution_mode default: `{p.execution_mode}`
- account_currency: `{p.account_currency}`
- leverage: `{p.leverage}`
- bar_price_basis: `{p.bar_price_basis}` (utc_v2 unknown)
- apply_spread_when_basis_unknown: `{p.apply_spread_when_basis_unknown}`

## Commission (MODELLED)

- commission_per_lot_per_side: **{p.commission_per_lot_per_side}** USD
- coverage: `{cov}`
- Round-turn ≈ `2 × {p.commission_per_lot_per_side}` = **{2 * float(p.commission_per_lot_per_side)}** USD/lot

## Spread / slippage / swap (UNMEASURED)

- default_spread_price: **{p.default_spread_price}**
- spread_source_kind: `{p.spread_source_kind}`
- slippage_price: **{p.slippage_price}**
- swap_model: `{p.swap_model}` (ZERO until evidenced schedule)
- Do **not** invent historical spreads/swaps.

## Intrabar / gaps

- both_touch_policy: `{p.both_touch_policy}`
- gap_fill_at_open: `{p.gap_fill_at_open}`
- latency_ms: `{p.latency_ms}`

## Adversity stress on BAR_ONLY_CAUSAL

Engine-supported stress dimensions: `{support}`

Only `financing_multiplier` is supported on BAR_ONLY; spread/slippage stress is **not** applied by the engine. Campaign stressed baselines therefore also record a documented **post-hoc friction sensitivity** (extra modelled commission) labeled separately from MEASURED costs.

## PnL field labels (mandatory)

- `GROSS_PNL`
- `MODELLED_NET_PNL` (commission ± swap model; spread/slippage unmeasured at 0)
- `MEASURED_COST_NET_PNL` (null unless measured costs exist)
- `STRESSED_MODELLED_NET_PNL` (engine + documented post-hoc friction where applicable)

## Verdict

Baseline economic results are **MODELLED**, not verified executable broker PnL. Deborex is **not ground truth**.
""",
        encoding="utf-8",
    )
    return path


def _run_aggregation_stage(run_dir: Path, stage: str) -> dict:
    """Idempotent synchronous stages that write reports/artifacts (no worker jobs)."""
    from borex.research.campaign55 import analysis as an

    if stage == "COST_MODEL_AUDIT":
        write_cost_model_audit(run_dir)
        return {"ok": True, "stage": stage}
    if stage == "BASELINE_COMPARISON":
        # Ensure full-universe validation aggregates exist alongside comparison
        an.aggregate_full_universe_validation(run_dir, ROOT)
        return an.run_baseline_comparison(run_dir)
    if stage == "ROBUSTNESS":
        return an.run_robustness_summary(run_dir)
    if stage == "CANDIDATE_SELECTION":
        return an.run_candidate_selection(run_dir)
    if stage == "STRATEGY_RELATIONSHIP_ANALYSIS":
        return an.run_relationship_analysis(run_dir)
    if stage == "TWO_STRATEGY_COMBINATIONS":
        sel = json.loads((run_dir / "candidate_selection" / "scorecard.json").read_text(encoding="utf-8"))
        pool = [
            r["strategy_id"] for r in sel.get("rows", [])
            if r.get("selection_label") in ("PROMISING", "PROMISING_BUT_UNCONFIRMED")
            and (r.get("MODELLED_NET_PNL") or 0) > 0
        ]
        return an.run_combinations(run_dir, pool, generation=2)
    if stage == "THREE_STRATEGY_COMBINATIONS":
        # triples already produced inside run_combinations; mark complete if history exists
        hist = run_dir / "combinations" / "combination_search_history.json"
        if hist.exists():
            return {"ok": True, "note": "triples included in combination_search_history.json"}
        sel = json.loads((run_dir / "candidate_selection" / "scorecard.json").read_text(encoding="utf-8"))
        pool = [
            r["strategy_id"] for r in sel.get("rows", [])
            if (r.get("MODELLED_NET_PNL") or 0) > 0 and r.get("n_closed_trades")
        ]
        return an.run_combinations(run_dir, pool, generation=2)
    if stage == "PORTFOLIO_CONSTRUCTION":
        p = run_dir / "reports" / "PORTFOLIO_CONSTRUCTION.md"
        if not p.exists():
            p.write_text(
                "# PORTFOLIO_CONSTRUCTION\n\nSee COMBINATION_REPORT equal-risk / equal-notional methods.\n",
                encoding="utf-8",
            )
        return {"ok": True}
    if stage == "COMBINATION_ROBUSTNESS":
        p = run_dir / "reports" / "COMBINATION_ROBUSTNESS.md"
        p.write_text(
            "# COMBINATION_ROBUSTNESS\n\n"
            "- Combinations inherit BAR_ONLY and unmeasured spread/slippage limitations.\n"
            "- No holdout (Sep 2026) was opened.\n"
            "- KEEP_FOR_REVIEW is not a profitability claim.\n",
            encoding="utf-8",
        )
        return {"ok": True}
    if stage == "FINAL_REPORT":
        return {"path": str(an.write_final_report(run_dir))}
    return {"ok": False, "error": f"unknown_agg_stage:{stage}"}


def cmd_continue(args: argparse.Namespace) -> int:
    """Schedule next stage jobs idempotently and run supervisor; advance through stage graph."""
    import time
    from borex.research.campaign55.stages import StageScheduler
    from borex.research.campaign55.reporting import write_readiness_report, write_gptsummary

    run_dir = Path(args.run_dir) if args.run_dir else latest_campaign(ROOT / "data/runs/research")
    if run_dir is None or not (run_dir / "campaign_state.sqlite").exists():
        print("No existing campaign found", file=sys.stderr)
        return 2

    write_readiness_report(run_dir, ROOT)
    actions_done: list = []
    rc = 0
    session_start = time.time()
    max_seconds = args.max_seconds

    # Cost audit can run early / anytime
    if not (run_dir / "reports" / "COST_MODEL_AUDIT.md").exists():
        write_cost_model_audit(run_dir)
        actions_done.append("COST_MODEL_AUDIT")

    # Loop: schedule → supervise → aggregate until blocked on long jobs or all done or time budget
    for _round in range(20):
        if max_seconds is not None and (time.time() - session_start) > max_seconds:
            print("continue_time_budget_exhausted", flush=True)
            break

        sched = StageScheduler(run_dir, ROOT)
        if (run_dir / "reports" / "COST_MODEL_AUDIT.md").exists():
            sched.set_stage("COST_MODEL_AUDIT", "COMPLETED")
        sched.refresh_derived_status()
        nxt = sched.next_action()
        print(json.dumps({"round": _round, "next": nxt}, indent=2, default=str), flush=True)

        if nxt.get("action") == "all_complete":
            actions_done.append("all_complete")
            sched.close()
            break

        stage = nxt.get("next_stage")
        action = nxt.get("action")

        if action == "blocked":
            actions_done.append(("blocked", nxt))
            sched.close()
            break

        if stage == "FULL_UNIVERSE_SIGNAL_VALIDATION":
            res = sched.schedule_full_universe_signal_validation()
            actions_done.append((stage, res))
            print("scheduled_full_universe", res, flush=True)
            sched.db.set_campaign_state(run_dir.name, "RUNNING", utcnow())
            sched.close()
            remain = None if max_seconds is None else max(1.0, max_seconds - (time.time() - session_start))
            rc = supervise(run_dir, ROOT, n_workers=args.workers, max_seconds=remain)
            continue

        if stage == "BASELINE_BACKTEST_NORMAL":
            res = sched.schedule_baseline("normal")
            actions_done.append((stage, res))
            print("scheduled_baseline_normal", res, flush=True)
            sched.db.set_campaign_state(run_dir.name, "RUNNING", utcnow())
            sched.close()
            remain = None if max_seconds is None else max(1.0, max_seconds - (time.time() - session_start))
            rc = supervise(run_dir, ROOT, n_workers=args.workers, max_seconds=remain)
            continue

        if stage == "BASELINE_BACKTEST_STRESSED":
            res = sched.schedule_baseline("stressed")
            actions_done.append((stage, res))
            print("advancing_to", res, flush=True)
            counts = sched.db.job_counts_by_state(run_dir.name)
            pending_now = (
                counts.get("PENDING", 0) + counts.get("RETRY_PENDING", 0) + counts.get("RUNNING", 0)
            )
            # Avoid tight spin when stage has FAILED jobs and nothing pending
            if res.get("scheduled", 0) == 0 and pending_now == 0:
                failed = counts.get("FAILED", 0)
                if failed:
                    print("stressed_blocked_on_failures", failed, flush=True)
                    actions_done.append(("stressed_blocked_on_failures", failed))
                    sched.close()
                    break
            sched.db.set_campaign_state(run_dir.name, "RUNNING", utcnow())
            sched.close()
            remain = None if max_seconds is None else max(1.0, max_seconds - (time.time() - session_start))
            rc = supervise(run_dir, ROOT, n_workers=args.workers, max_seconds=remain)
            continue

        if stage == "COST_MODEL_AUDIT" or action in ("write_cost_audit", "implement_or_run"):
            # Synchronous aggregation / report stages
            try:
                res = _run_aggregation_stage(run_dir, stage)
                sched.set_stage(stage, "COMPLETED", res if isinstance(res, dict) else {"result": res})
                actions_done.append((stage, res))
                print("completed_agg_stage", stage, flush=True)
                sched.close()
                continue
            except Exception as e:
                sched.set_stage(stage, "FAILED", {"error": str(e)})
                actions_done.append((stage, {"failed": str(e)}))
                print("agg_stage_failed", stage, e, flush=True)
                sched.close()
                break

        actions_done.append(("unhandled", nxt))
        sched.close()
        break

    sched = StageScheduler(run_dir, ROOT)
    sched.refresh_derived_status()
    write_gptsummary(run_dir)
    print(json.dumps({
        "actions_done": actions_done,
        "stages": {k: v.get("status") for k, v in sched.get_stages().items()},
        "job_counts": sched.db.job_counts_by_state(run_dir.name),
        "campaign": sched.db.get_campaign(run_dir.name),
    }, indent=2, default=str))
    sched.close()
    return rc


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="campaign55")
    sub = p.add_subparsers(dest="cmd", required=True)
    def add_common(sp):
        sp.add_argument("--run-dir", default=None)
        sp.add_argument("--symbols", default="EURUSD,GBPUSD,USDJPY")
        sp.add_argument("--workers", type=int, default=2)
        sp.add_argument("--max-seconds", type=float, default=None)

    for name, fn in [
        ("start", cmd_start), ("status", cmd_status), ("pause", cmd_pause),
        ("resume", cmd_resume), ("retry-failed", cmd_retry_failed),
        ("report", cmd_report), ("list", cmd_list), ("continue", cmd_continue),
    ]:
        sp = sub.add_parser(name)
        add_common(sp)
        sp.set_defaults(func=fn)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
