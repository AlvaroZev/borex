"""Campaign worker process — leases jobs, checkpoints, heartbeats."""
from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from borex.research.campaign55.checkpoint import atomic_write_json, write_checkpoint, sha256_file
from borex.research.campaign55.contracts import validate_signal_dict
from borex.research.campaign55.db import CampaignDB
from borex.research.campaign55.inventory import by_id
from borex.research.campaign55.strategies.factory import create_strategy

STOP = False


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _handle_stop(signum, frame):
    global STOP
    STOP = True


def log_line(run_dir: Path, text: str) -> None:
    print(text, flush=True)
    path = run_dir / "campaign.log"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text + "\n")
    jpath = run_dir / "campaign_events.jsonl"
    with jpath.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": utcnow(), "msg": text}) + "\n")


def write_status(run_dir: Path, payload: dict) -> None:
    atomic_write_json(run_dir / "campaign_status.json", payload)


def load_h1(symbol: str, root: Path) -> pd.DataFrame:
    folder = root / "data" / "cache" / "mt5" / "utc_v2" / f"{symbol}X"
    path = folder / "1h.parquet"
    df = pd.read_parquet(path)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    # Exclude September 2026 OOS and beyond research end for campaign baseline
    end = pd.Timestamp("2026-09-01T00:00:00Z")
    start = pd.Timestamp("2026-04-03T00:00:00Z")
    df = df[(df["timestamp"] >= start) & (df["timestamp"] < end)].copy()
    return df.sort_values("timestamp").reset_index(drop=True)


def run_signal_job(run_dir: Path, job: dict, repo_root: Path) -> dict:
    strategy_id = job["strategy_id"]
    symbol = job["symbol"]
    meta = by_id(strategy_id)
    stage = job.get("stage") or "SIGNAL_VALIDATION"
    root_name = (
        "full_universe_signal_validation"
        if stage == "FULL_UNIVERSE_SIGNAL_VALIDATION"
        else "signal_validation"
    )
    out_dir = run_dir / root_name / strategy_id / symbol
    out_dir.mkdir(parents=True, exist_ok=True)
    if meta["readiness"] == "BLOCKED_DATA_REQUIREMENT":
        payload = {
            "job_id": job["job_id"],
            "strategy_id": strategy_id,
            "symbol": symbol,
            "state": "BLOCKED",
            "missing": meta.get("missing"),
            "readiness": meta["readiness"],
        }
        path = out_dir / "BLOCKED.json"
        h = atomic_write_json(path, payload)
        return {"blocked": True, "result_path": str(path), "result_hash": h, "payload": payload}

    strat = create_strategy(strategy_id)
    bars = load_h1(symbol, repo_root)
    prov = {
        "source": "data/cache/mt5/utc_v2",
        "symbol": symbol,
        "timeframe": "1h",
        "oos_excluded": "[2026-09-01,)",
        "window": "[2026-04-03, 2026-09-01)",
    }
    result = strat.generate(symbol, "1h", bars, prov)
    # signal validation checks
    errs = []
    fps = []
    for s in result.signals:
        d = s.to_dict()
        e = validate_signal_dict(d)
        if e:
            errs.extend(e)
        fps.append(s.fingerprint())
    # determinism re-run
    result2 = strat.generate(symbol, "1h", bars, prov)
    fps2 = [s.fingerprint() for s in result2.signals]
    determinism_ok = fps == fps2
    # look-ahead soft check: available_at > signal_time
    timing_ok = all(
        pd.Timestamp(s.available_at) > pd.Timestamp(s.signal_time) for s in result.signals
    ) if result.signals else True

    sig_path = out_dir / "signals.jsonl"
    with sig_path.open("w", encoding="utf-8") as fh:
        for s in result.signals:
            fh.write(json.dumps(s.to_dict(), sort_keys=True) + "\n")
    summary = {
        "job_id": job["job_id"],
        "strategy_id": strategy_id,
        "symbol": symbol,
        "n_bars": int(result.diagnostics.get("n_bars") or 0),
        "n_signals": len(result.signals),
        "determinism_ok": determinism_ok,
        "timing_ok": timing_ok,
        "contract_errors": errs[:20],
        "diagnostics": result.diagnostics,
        "signals_sha256": sha256_file(sig_path) if sig_path.exists() else None,
        "signal_validation_passed": determinism_ok and timing_ok and not errs,
        "execution_note": "Signal stage only — Deborex economic evaluation is a separate stage; simulator not ground truth.",
    }
    sum_path = out_dir / "summary.json"
    h = atomic_write_json(sum_path, summary)
    # checkpoint
    ck = run_dir / "checkpoints" / f"{job['job_id']}.json"
    write_checkpoint(ck, {
        "campaign_job_id": job["job_id"],
        "strategy_id": strategy_id,
        "symbol": symbol,
        "stage": job["stage"],
        "completed_partition": f"{symbol}:signal",
        "result_path": str(sum_path),
        "result_hash": h,
        "random_seed": 20261116,
        "timestamp": utcnow(),
    })
    if meta["readiness"].startswith("BLOCKED"):
        return {"blocked": True, "result_path": str(sum_path), "result_hash": h, "payload": summary}
    if not summary["signal_validation_passed"]:
        return {"failed": True, "result_path": str(sum_path), "result_hash": h, "payload": summary,
                "error": {"reason": "signal_validation_failed", "summary": summary}}
    return {"ok": True, "result_path": str(sum_path), "result_hash": h, "payload": summary}


def run_synthetic_job(run_dir: Path, job: dict) -> dict:
    """Tiny job used for crash-recovery tests."""
    out = run_dir / "diagnostics" / "synthetic" / job["job_id"]
    out.mkdir(parents=True, exist_ok=True)
    n = int((job.get("progress_json") and json.loads(job["progress_json"]).get("target")) or 5)
    done = 0
    ck = run_dir / "checkpoints" / f"{job['job_id']}.json"
    if ck.exists():
        prev = json.loads(ck.read_text(encoding="utf-8"))
        done = int(prev.get("completed_units") or 0)
    for i in range(done, n):
        if STOP:
            write_checkpoint(ck, {
                "campaign_job_id": job["job_id"], "stage": "SYNTHETIC",
                "completed_units": i, "timestamp": utcnow(),
            })
            return {"paused": True, "completed_units": i}
        time.sleep(0.05)
        write_checkpoint(ck, {
            "campaign_job_id": job["job_id"], "stage": "SYNTHETIC",
            "completed_units": i + 1, "timestamp": utcnow(),
        })
    path = out / "done.json"
    h = atomic_write_json(path, {"job_id": job["job_id"], "completed_units": n, "ok": True})
    return {"ok": True, "result_path": str(path), "result_hash": h}


def worker_main(run_dir: str, db_path: str, campaign_id: str, repo_root: str,
                heartbeat_sec: float = 60.0, once: bool = False) -> int:
    global STOP
    run_dir_p = Path(run_dir)
    root = Path(repo_root)
    db = CampaignDB(Path(db_path))
    worker_id = f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        signal.signal(signal.SIGINT, _handle_stop)
        signal.signal(signal.SIGTERM, _handle_stop)
    except Exception:
        pass

    last_hb = 0.0
    idle_rounds = 0
    while not STOP:
        now = utcnow()
        if time.time() - last_hb >= heartbeat_sec:
            db.heartbeat_campaign(campaign_id, now)
            db.upsert_worker(worker_id, campaign_id, os.getpid(), "IDLE", now)
            counts = db.job_counts_by_state(campaign_id)
            msg = (
                f"[{now}] HEARTBEAT campaign={campaign_id} stage=WORKER worker={worker_id} "
                f"pid={os.getpid()} jobs={counts} status=ALIVE"
            )
            log_line(run_dir_p, msg)
            write_status(run_dir_p, {
                "campaign_id": campaign_id,
                "updated_utc": now,
                "worker_id": worker_id,
                "pid": os.getpid(),
                "job_counts": counts,
                "state": db.get_campaign(campaign_id)["state"] if db.get_campaign(campaign_id) else None,
            })
            last_hb = time.time()

        job = db.lease_next_job(campaign_id, worker_id, lease_sec=900)
        if job is None:
            idle_rounds += 1
            if once or idle_rounds > 3:
                break
            time.sleep(1.0)
            continue
        idle_rounds = 0
        db.upsert_worker(worker_id, campaign_id, os.getpid(), "RUNNING", utcnow(), job_id=job["job_id"])
        log_line(run_dir_p, (
            f"[{utcnow()}] JOB_START campaign={campaign_id} job={job['job_id']} stage={job['stage']} "
            f"strategy={job.get('strategy_id')} symbol={job.get('symbol')} attempt={job['attempt']}"
        ))
        try:
            if job["stage"] == "SYNTHETIC":
                out = run_synthetic_job(run_dir_p, job)
            elif job["stage"] in ("SIGNAL_VALIDATION", "FULL_UNIVERSE_SIGNAL_VALIDATION"):
                if job.get("symbol") in (None, "", "NA") or (job.get("partition_id") == "blocked"):
                    out = {"blocked": True, "payload": {"reason": "blocked_placeholder"}}
                else:
                    out = run_signal_job(run_dir_p, job, root)
            elif job["stage"] == "BASELINE_BACKTEST_NORMAL":
                from borex.research.campaign55.economic import run_baseline_backtest
                out = run_baseline_backtest(
                    run_dir=run_dir_p, repo_root=root, strategy_id=job["strategy_id"],
                    adversity_mode="normal", job_id=job["job_id"],
                )
            elif job["stage"] == "BASELINE_BACKTEST_STRESSED":
                from borex.research.campaign55.economic import run_baseline_backtest
                out = run_baseline_backtest(
                    run_dir=run_dir_p, repo_root=root, strategy_id=job["strategy_id"],
                    adversity_mode="stressed", job_id=job["job_id"],
                )
            else:
                out = {"failed": True, "error": {"reason": f"unknown_stage:{job['stage']}"}}

            if out.get("paused") or STOP:
                db.fail_job(job["job_id"], {"reason": "paused"}, utcnow(), retry=True)
                # actually mark PAUSED via campaign
                break
            if out.get("blocked"):
                db.block_job(job["job_id"], out.get("payload") or out, utcnow())
            elif out.get("failed"):
                db.fail_job(job["job_id"], out.get("error") or out, utcnow(), retry=True)
            else:
                db.complete_job(job["job_id"], out["result_path"], out["result_hash"], utcnow())
            db.event(campaign_id, "INFO", "JOB_DONE", {"job_id": job["job_id"], "out_keys": list(out)}, utcnow())
        except Exception as e:
            err = {"type": type(e).__name__, "msg": str(e), "traceback": traceback.format_exc()[-2000:]}
            db.fail_job(job["job_id"], err, utcnow(), retry=True)
            log_line(run_dir_p, f"[{utcnow()}] JOB_FAIL job={job['job_id']} err={e}")
        if once:
            break

    db.upsert_worker(worker_id, campaign_id, os.getpid(), "STOPPED", utcnow())
    db.close()
    return 0


if __name__ == "__main__":
    # argv: run_dir db_path campaign_id repo_root [--once]
    args = sys.argv[1:]
    once = "--once" in args
    args = [a for a in args if a != "--once"]
    raise SystemExit(worker_main(args[0], args[1], args[2], args[3], once=once))
