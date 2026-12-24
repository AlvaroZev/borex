"""Persistent stage dependency graph and idempotent job scheduling."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from borex.research.campaign55.checkpoint import atomic_write_json
from borex.research.campaign55.db import CampaignDB
from borex.research.campaign55.inventory import STRATEGIES

# Existing SIGNAL_VALIDATION jobs = pilot (3 symbols). Do not rename them.
STAGE_ORDER = [
    "READINESS",
    "SIGNAL_VALIDATION_PILOT",  # satisfied by existing SIGNAL_VALIDATION completions
    "FULL_UNIVERSE_SIGNAL_VALIDATION",
    "COST_MODEL_AUDIT",
    "BASELINE_BACKTEST_NORMAL",
    "BASELINE_BACKTEST_STRESSED",
    "BASELINE_COMPARISON",
    "ROBUSTNESS",
    "CANDIDATE_SELECTION",
    "STRATEGY_RELATIONSHIP_ANALYSIS",
    "TWO_STRATEGY_COMBINATIONS",
    "THREE_STRATEGY_COMBINATIONS",
    "PORTFOLIO_CONSTRUCTION",
    "COMBINATION_ROBUSTNESS",
    "FINAL_REPORT",
]

PREREQS: dict[str, list[str]] = {
    "READINESS": [],
    "SIGNAL_VALIDATION_PILOT": ["READINESS"],
    "FULL_UNIVERSE_SIGNAL_VALIDATION": ["SIGNAL_VALIDATION_PILOT"],
    "COST_MODEL_AUDIT": ["READINESS"],
    "BASELINE_BACKTEST_NORMAL": ["FULL_UNIVERSE_SIGNAL_VALIDATION", "COST_MODEL_AUDIT"],
    "BASELINE_BACKTEST_STRESSED": ["BASELINE_BACKTEST_NORMAL"],
    "BASELINE_COMPARISON": ["BASELINE_BACKTEST_STRESSED"],
    "ROBUSTNESS": ["BASELINE_COMPARISON"],
    "CANDIDATE_SELECTION": ["ROBUSTNESS"],
    "STRATEGY_RELATIONSHIP_ANALYSIS": ["CANDIDATE_SELECTION"],
    "TWO_STRATEGY_COMBINATIONS": ["STRATEGY_RELATIONSHIP_ANALYSIS"],
    "THREE_STRATEGY_COMBINATIONS": ["TWO_STRATEGY_COMBINATIONS"],
    "PORTFOLIO_CONSTRUCTION": ["THREE_STRATEGY_COMBINATIONS"],
    "COMBINATION_ROBUSTNESS": ["PORTFOLIO_CONSTRUCTION"],
    "FINAL_REPORT": ["COMBINATION_ROBUSTNESS"],
}


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def universe_symbols(repo_root: Path) -> list[str]:
    utc = repo_root / "data/cache/mt5/utc_v2"
    return sorted(p.name[:-1] for p in utc.iterdir() if p.is_dir() and p.name.endswith("X"))


def eligible_strategies() -> list[dict[str, Any]]:
    return [
        s for s in STRATEGIES
        if s["readiness"] in (
            "READY", "READY_WITH_LIMITATIONS", "DUPLICATE_OR_OVERLAPPING_HYPOTHESIS",
        )
    ]


def blocked_strategies() -> list[dict[str, Any]]:
    return [s for s in STRATEGIES if s["readiness"] == "BLOCKED_DATA_REQUIREMENT"]


class StageScheduler:
    def __init__(self, run_dir: Path, repo_root: Path):
        self.run_dir = Path(run_dir)
        self.repo_root = Path(repo_root)
        self.db = CampaignDB(self.run_dir / "campaign_state.sqlite")
        self.campaign_id = self.run_dir.name
        self._ensure_stage_table()

    def close(self) -> None:
        self.db.close()

    def _ensure_stage_table(self) -> None:
        self.db.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stages (
              stage TEXT PRIMARY KEY,
              status TEXT NOT NULL,
              updated_utc TEXT NOT NULL,
              detail_json TEXT
            )
            """
        )
        now = utcnow()
        for st in STAGE_ORDER:
            row = self.db.conn.execute("SELECT stage FROM stages WHERE stage=?", (st,)).fetchone()
            if not row:
                self.db.conn.execute(
                    "INSERT INTO stages(stage, status, updated_utc, detail_json) VALUES(?,?,?,?)",
                    (st, "PENDING", now, "{}"),
                )

    def set_stage(self, stage: str, status: str, detail: Optional[dict] = None) -> None:
        self.db.conn.execute(
            "UPDATE stages SET status=?, updated_utc=?, detail_json=? WHERE stage=?",
            (status, utcnow(), json.dumps(detail or {}), stage),
        )

    def get_stages(self) -> dict[str, dict]:
        rows = self.db.conn.execute("SELECT * FROM stages").fetchall()
        return {r["stage"]: dict(r) for r in rows}

    def _job_counts(self, stage: str) -> dict[str, int]:
        rows = self.db.conn.execute(
            "SELECT state, COUNT(*) c FROM jobs WHERE campaign_id=? AND stage=? GROUP BY state",
            (self.campaign_id, stage),
        ).fetchall()
        return {r["state"]: int(r["c"]) for r in rows}

    def _completed_signal_symbols(self, strategy_id: str) -> set[str]:
        rows = self.db.conn.execute(
            """SELECT symbol FROM jobs WHERE campaign_id=? AND strategy_id=?
               AND stage IN ('SIGNAL_VALIDATION','FULL_UNIVERSE_SIGNAL_VALIDATION')
               AND state='COMPLETED'""",
            (self.campaign_id, strategy_id),
        ).fetchall()
        return {r["symbol"] for r in rows}

    def refresh_derived_status(self) -> None:
        """Mark stages complete/blocked based on jobs + artifacts without destroying history."""
        now = utcnow()
        # READINESS: report exists
        ready_ok = (self.run_dir / "research_readiness_report.md").exists()
        self.set_stage("READINESS", "COMPLETED" if ready_ok else "PENDING", {"file": "research_readiness_report.md"})

        # Pilot: existing SIGNAL_VALIDATION completed for 3 symbols
        pilot = self._job_counts("SIGNAL_VALIDATION")
        if pilot.get("COMPLETED", 0) >= 141:
            self.set_stage("SIGNAL_VALIDATION_PILOT", "COMPLETED", {"source_stage": "SIGNAL_VALIDATION", **pilot})
        else:
            self.set_stage("SIGNAL_VALIDATION_PILOT", "PENDING", pilot)

        # Full universe
        fu = self._job_counts("FULL_UNIVERSE_SIGNAL_VALIDATION")
        pending = fu.get("PENDING", 0) + fu.get("RETRY_PENDING", 0) + fu.get("RUNNING", 0)
        if fu.get("COMPLETED", 0) > 0 and pending == 0 and fu.get("FAILED", 0) == 0:
            # complete only if coverage goal met
            cov = self._universe_coverage()
            if cov["missing_jobs"] == 0:
                self.set_stage("FULL_UNIVERSE_SIGNAL_VALIDATION", "COMPLETED", {**fu, **cov})
            else:
                self.set_stage("FULL_UNIVERSE_SIGNAL_VALIDATION", "IN_PROGRESS", {**fu, **cov})
        elif pending > 0 or fu.get("COMPLETED", 0) > 0:
            self.set_stage("FULL_UNIVERSE_SIGNAL_VALIDATION", "IN_PROGRESS", fu)
        else:
            self.set_stage("FULL_UNIVERSE_SIGNAL_VALIDATION", "PENDING", fu)

        cost_path = self.run_dir / "reports" / "COST_MODEL_AUDIT.md"
        self.set_stage("COST_MODEL_AUDIT", "COMPLETED" if cost_path.exists() else "PENDING")

        # Job-backed economic stages
        for st in ("BASELINE_BACKTEST_NORMAL", "BASELINE_BACKTEST_STRESSED"):
            c = self._job_counts(st)
            if not c:
                continue
            pending = c.get("PENDING", 0) + c.get("RETRY_PENDING", 0) + c.get("RUNNING", 0)
            if c.get("COMPLETED", 0) and pending == 0 and c.get("FAILED", 0) == 0:
                self.set_stage(st, "COMPLETED", c)
            elif c:
                self.set_stage(st, "IN_PROGRESS", c)

        # Artifact-backed aggregation stages
        artifact_complete = {
            "BASELINE_COMPARISON": self.run_dir / "reports" / "BASELINE_ECONOMIC_REPORT.md",
            "ROBUSTNESS": self.run_dir / "robustness" / "robustness_summary.json",
            "CANDIDATE_SELECTION": self.run_dir / "reports" / "STRATEGY_SELECTION_REPORT.md",
            "STRATEGY_RELATIONSHIP_ANALYSIS": self.run_dir / "reports" / "STRATEGY_RELATIONSHIP_REPORT.md",
            "TWO_STRATEGY_COMBINATIONS": self.run_dir / "reports" / "COMBINATION_REPORT.md",
            "THREE_STRATEGY_COMBINATIONS": self.run_dir / "combinations" / "combination_search_history.json",
            "PORTFOLIO_CONSTRUCTION": self.run_dir / "reports" / "PORTFOLIO_CONSTRUCTION.md",
            "COMBINATION_ROBUSTNESS": self.run_dir / "reports" / "COMBINATION_ROBUSTNESS.md",
            "FINAL_REPORT": self.run_dir / "reports" / "FINAL_CAMPAIGN_REPORT.md",
        }
        for st, path in artifact_complete.items():
            cur = self.get_stages().get(st, {}).get("status")
            if path.exists():
                self.set_stage(st, "COMPLETED", {"artifact": str(path.name)})
            elif cur not in ("IN_PROGRESS", "FAILED", "BLOCKED"):
                # keep PENDING
                pass

        atomic_write_json(self.run_dir / "stage_status.json", {
            "campaign_id": self.campaign_id,
            "updated_utc": now,
            "stages": self.get_stages(),
        })

    def _universe_coverage(self) -> dict[str, Any]:
        symbols = universe_symbols(self.repo_root)
        elig = eligible_strategies()
        missing = 0
        done = 0
        for s in elig:
            have = self._completed_signal_symbols(s["strategy_id"])
            done += len(have)
            missing += sum(1 for sym in symbols if sym not in have)
        return {
            "universe_n": len(symbols),
            "eligible_strategies": len(elig),
            "completed_strategy_symbol_cells": done,
            "missing_jobs": missing,
            "target_cells": len(symbols) * len(elig),
        }

    def prereqs_met(self, stage: str) -> tuple[bool, list[str]]:
        stages = self.get_stages()
        missing = []
        for p in PREREQS.get(stage, []):
            st = stages.get(p, {}).get("status")
            if st != "COMPLETED":
                missing.append(f"{p}:{st}")
        return (len(missing) == 0, missing)

    def schedule_full_universe_signal_validation(self) -> dict[str, Any]:
        ok, miss = self.prereqs_met("FULL_UNIVERSE_SIGNAL_VALIDATION")
        if not ok:
            return {"scheduled": 0, "blocked_by": miss}
        symbols = universe_symbols(self.repo_root)
        now = utcnow()
        created = 0
        skipped = 0
        for s in eligible_strategies():
            have = self._completed_signal_symbols(s["strategy_id"])
            for sym in symbols:
                if sym in have:
                    skipped += 1
                    continue
                # idempotent unique key uses stage name
                before = self.db.count_jobs(self.campaign_id)
                self.db.add_job(
                    self.campaign_id, "FULL_UNIVERSE_SIGNAL_VALIDATION",
                    s["strategy_id"], sym, "h1_full_universe", "PENDING", now,
                )
                after = self.db.count_jobs(self.campaign_id)
                if after > before:
                    created += 1
                else:
                    # existing row — if COMPLETED skip; if PENDING leave
                    skipped += 1
        # Keep blocked strategies recorded once under this stage if not present
        for s in blocked_strategies():
            jid = self.db.add_job(
                self.campaign_id, "FULL_UNIVERSE_SIGNAL_VALIDATION",
                s["strategy_id"], "NA", "blocked", "PENDING", now,
            )
            row = self.db.conn.execute("SELECT state FROM jobs WHERE job_id=?", (jid,)).fetchone()
            if row and row["state"] == "PENDING":
                self.db.block_job(jid, {"missing": s.get("missing"), "readiness": s["readiness"]}, now)
        self.set_stage("FULL_UNIVERSE_SIGNAL_VALIDATION", "IN_PROGRESS", {
            "created": created, "skipped_existing": skipped, "universe": len(symbols),
        })
        self.db.event(self.campaign_id, "INFO", "SCHEDULE_FULL_UNIVERSE", {
            "created": created, "skipped": skipped,
        }, now)
        return {"scheduled": created, "skipped_existing": skipped, "universe": len(symbols)}

    def schedule_baseline(self, mode: str) -> dict[str, Any]:
        stage = "BASELINE_BACKTEST_NORMAL" if mode == "normal" else "BASELINE_BACKTEST_STRESSED"
        ok, miss = self.prereqs_met(stage)
        if not ok:
            return {"scheduled": 0, "blocked_by": miss, "stage": stage}
        now = utcnow()
        created = 0
        for s in eligible_strategies():
            # one job per strategy (multi-symbol inside worker)
            before = self.db.count_jobs(self.campaign_id)
            self.db.add_job(
                self.campaign_id, stage, s["strategy_id"], "MULTI", f"baseline_{mode}", "PENDING", now,
            )
            after = self.db.count_jobs(self.campaign_id)
            if after > before:
                created += 1
        self.set_stage(stage, "IN_PROGRESS", {"created": created, "mode": mode})
        return {"scheduled": created, "stage": stage, "mode": mode}

    def next_action(self) -> dict[str, Any]:
        self.refresh_derived_status()
        stages = self.get_stages()
        for st in STAGE_ORDER:
            status = stages[st]["status"]
            if status == "COMPLETED":
                continue
            ok, miss = self.prereqs_met(st)
            if not ok:
                return {"next_stage": st, "action": "blocked", "blocked_by": miss, "status": status}
            if st == "FULL_UNIVERSE_SIGNAL_VALIDATION":
                return {"next_stage": st, "action": "schedule_and_run", "status": status}
            if st == "COST_MODEL_AUDIT":
                return {"next_stage": st, "action": "write_cost_audit", "status": status}
            if st == "BASELINE_BACKTEST_NORMAL":
                return {"next_stage": st, "action": "schedule_and_run", "status": status}
            if st == "BASELINE_BACKTEST_STRESSED":
                return {"next_stage": st, "action": "schedule_and_run", "status": status}
            # Remaining stages are synchronous aggregations
            return {"next_stage": st, "action": "implement_or_run", "status": status}
        return {"next_stage": None, "action": "all_complete"}
