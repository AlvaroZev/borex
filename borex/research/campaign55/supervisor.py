"""Supervisor: launches workers, monitors heartbeats, resumes campaigns."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from borex.research.campaign55.checkpoint import atomic_write_json, sha256_file
from borex.research.campaign55.db import CampaignDB
from borex.research.campaign55.inventory import STRATEGIES, readiness_counts


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def config_hash(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def data_manifest_hash(repo_root: Path) -> str:
    """Hash readiness SOURCE_HASHES if present, else universe folder names."""
    ready = repo_root / "data/runs/research/strategy_testing_readiness_v2_20261112_125447/SOURCE_HASHES.json"
    if ready.is_file():
        return sha256_file(ready)
    utc = repo_root / "data/cache/mt5/utc_v2"
    names = "\n".join(sorted(p.name for p in utc.iterdir() if p.is_dir()))
    return hashlib.sha256(names.encode()).hexdigest()


def ensure_campaign(run_dir: Path, repo_root: Path, symbols: list[str], workers: int = 2) -> str:
    run_dir.mkdir(parents=True, exist_ok=True)
    db_path = run_dir / "campaign_state.sqlite"
    campaign_id = run_dir.name
    cfg = {
        "campaign_id": campaign_id,
        "package": "borex.research.campaign55",
        "package_version": "0.1.0",
        "workers": workers,
        "symbols": symbols,
        "stages": ["READINESS", "SIGNAL_VALIDATION", "BASELINE_BACKTEST", "SELECTION", "COMBINATIONS"],
        "oos_locked": "[2026-09-01T00:00:00Z, )",
        "research_window_end_exclusive": "2026-09-01T00:00:00Z",
        "execution_note": "Deborex is not ground truth; signal validity separate from economic results",
        "lot": 0.10,
        "engine": "deborex-broker-0.3.2",
        "profile": "icmarkets_raw_demo_v1/1.1.0",
        "alexg8_not_optimized": True,
    }
    ch = config_hash(cfg)
    dmh = data_manifest_hash(repo_root)
    db = CampaignDB(db_path)
    existing = db.get_campaign(campaign_id)
    now = utcnow()
    if existing and existing["config_hash"] != ch:
        raise RuntimeError("campaign exists with different config_hash — create a new run directory")
    state = "RUNNING" if not existing else existing["state"]
    if state in ("COMPLETED",):
        db.close()
        return campaign_id
    if state == "PAUSED":
        state = "RUNNING"
    db.upsert_campaign(campaign_id, str(run_dir), cfg, ch, dmh, state, now)
    atomic_write_json(run_dir / "campaign_config.json", {**cfg, "config_hash": ch, "data_manifest_hash": dmh})

    for s in STRATEGIES:
        db.put_strategy(s["strategy_id"], s, s["readiness"], "0.1.0")

    # Seed SIGNAL_VALIDATION jobs for non-blocked strategies × symbols (idempotent)
    for s in STRATEGIES:
        if s["readiness"] == "BLOCKED_DATA_REQUIREMENT":
            # still create BLOCKED jobs for traceability on first symbol only
            jid = db.add_job(campaign_id, "SIGNAL_VALIDATION", s["strategy_id"], symbols[0], "blocked", "PENDING", now)
            db.block_job(jid, {"missing": s.get("missing"), "readiness": s["readiness"]}, now)
            continue
        if s["readiness"] == "BLOCKED_IMPLEMENTATION":
            jid = db.add_job(campaign_id, "SIGNAL_VALIDATION", s["strategy_id"], symbols[0], "blocked", "PENDING", now)
            db.block_job(jid, {"readiness": s["readiness"]}, now)
            continue
        for sym in symbols:
            db.add_job(campaign_id, "SIGNAL_VALIDATION", s["strategy_id"], sym, "h1_baseline", "PENDING", now)

    db.event(campaign_id, "INFO", "CAMPAIGN_ENSURED", {"readiness": readiness_counts(), "symbols": symbols}, now)
    db.close()
    return campaign_id


def spawn_worker(run_dir: Path, repo_root: Path, campaign_id: str) -> subprocess.Popen:
    db_path = run_dir / "campaign_state.sqlite"
    cmd = [
        sys.executable, "-m", "borex.research.campaign55.worker_entry",
        str(run_dir), str(db_path), campaign_id, str(repo_root),
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(repo_root) + os.pathsep + str(repo_root / "deborex/broker_simulator/src")
    logf = open(run_dir / "worker_logs" / f"worker_{os.getpid()}_{int(time.time())}.log", "a", encoding="utf-8")
    return subprocess.Popen(cmd, cwd=str(repo_root), env=env, stdout=logf, stderr=subprocess.STDOUT)


def supervise(run_dir: Path, repo_root: Path, n_workers: int = 2, max_seconds: Optional[float] = None) -> int:
    campaign_id = run_dir.name
    db = CampaignDB(run_dir / "campaign_state.sqlite")
    procs: list[subprocess.Popen] = []
    start = time.time()
    try:
        db.set_campaign_state(campaign_id, "RUNNING", utcnow())
        for _ in range(n_workers):
            procs.append(spawn_worker(run_dir, repo_root, campaign_id))

        while True:
            now = utcnow()
            # reap / restart workers
            alive = []
            for p in procs:
                rc = p.poll()
                if rc is None:
                    alive.append(p)
                else:
                    # restart if work remains
                    counts = db.job_counts_by_state(campaign_id)
                    pending = counts.get("PENDING", 0) + counts.get("RETRY_PENDING", 0)
                    if pending > 0:
                        alive.append(spawn_worker(run_dir, repo_root, campaign_id))
                        db.event(campaign_id, "WARN", "WORKER_RESTART", {"exit": rc, "pending": pending}, now)
            procs = alive
            while len(procs) < n_workers:
                counts = db.job_counts_by_state(campaign_id)
                if counts.get("PENDING", 0) + counts.get("RETRY_PENDING", 0) <= 0:
                    break
                procs.append(spawn_worker(run_dir, repo_root, campaign_id))

            counts = db.job_counts_by_state(campaign_id)
            db.heartbeat_campaign(campaign_id, now)
            atomic_write_json(run_dir / "campaign_status.json", {
                "campaign_id": campaign_id,
                "updated_utc": now,
                "state": "RUNNING",
                "job_counts": counts,
                "n_workers": len(procs),
                "elapsed_sec": time.time() - start,
            })
            line = (
                f"[{now}] HEARTBEAT campaign={campaign_id} stage=SUPERVISOR workers={len(procs)} "
                f"jobs={counts} status=RUNNING"
            )
            print(line, flush=True)
            with (run_dir / "campaign.log").open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

            pending = counts.get("PENDING", 0) + counts.get("RETRY_PENDING", 0) + counts.get("RUNNING", 0)
            if pending == 0 and counts.get("RUNNING", 0) == 0:
                # done with seeded jobs
                db.set_campaign_state(campaign_id, "PAUSED", now)  # pause between stages; not COMPLETED until all stages
                # If only signal stage seeded, mark stage complete but campaign continues later
                if counts.get("FAILED", 0) == 0:
                    # leave PAUSED for next stage scheduling
                    pass
                atomic_write_json(run_dir / "campaign_status.json", {
                    "campaign_id": campaign_id,
                    "updated_utc": now,
                    "state": "PAUSED",
                    "reason": "signal_validation_queue_drained",
                    "job_counts": counts,
                })
                break

            if max_seconds is not None and (time.time() - start) > max_seconds:
                db.set_campaign_state(campaign_id, "PAUSED", now)
                break
            time.sleep(30)
    except KeyboardInterrupt:
        db.set_campaign_state(campaign_id, "PAUSED", utcnow())
        db.pause_running(campaign_id, utcnow())
        print(f"[{utcnow()}] PAUSED by KeyboardInterrupt", flush=True)
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except Exception:
                p.kill()
        db.close()
    return 0
