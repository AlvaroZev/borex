"""Crash recovery / checkpoint / idempotency tests (synthetic jobs)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from borex.research.campaign55.checkpoint import load_checkpoint, write_checkpoint
from borex.research.campaign55.db import CampaignDB
from borex.research.campaign55.supervisor import ensure_campaign, utcnow


ROOT = Path(__file__).resolve().parents[4]


def test_atomic_checkpoint(tmp_path: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / "ck.json"
    h = write_checkpoint(p, {"campaign_job_id": "j1", "completed_units": 3, "timestamp": utcnow()})
    obj = load_checkpoint(p)
    assert obj["completed_units"] == 3
    assert len(h) == 64


def test_idempotent_ensure(tmp_path: Path):
    run = tmp_path / "strategy_campaign_test_idem"
    run.mkdir()
    (run / "worker_logs").mkdir()
    cid1 = ensure_campaign(run, ROOT, symbols=["EURUSD"], workers=1)
    db = CampaignDB(run / "campaign_state.sqlite")
    n1 = db.count_jobs(cid1)
    db.close()
    cid2 = ensure_campaign(run, ROOT, symbols=["EURUSD"], workers=1)
    assert cid1 == cid2
    db = CampaignDB(run / "campaign_state.sqlite")
    n2 = db.count_jobs(cid2)
    db.close()
    assert n1 == n2


def test_worker_synthetic_resume(tmp_path: Path):
    run = tmp_path / "strategy_campaign_test_synth"
    for d in ("worker_logs", "checkpoints", "diagnostics"):
        (run / d).mkdir(parents=True)
    campaign_id = run.name
    db = CampaignDB(run / "campaign_state.sqlite")
    now = utcnow()
    db.upsert_campaign(campaign_id, str(run), {"test": True}, "cfg", "data", "RUNNING", now)
    jid = db.add_job(campaign_id, "SYNTHETIC", "synth", "NA", "p0", "PENDING", now)
    # pre-seed checkpoint mid-way
    write_checkpoint(run / "checkpoints" / f"{jid}.json", {
        "campaign_job_id": jid, "stage": "SYNTHETIC", "completed_units": 2, "timestamp": now,
    })
    db.close()

    cmd = [
        sys.executable, "-m", "borex.research.campaign55.worker_entry",
        str(run), str(run / "campaign_state.sqlite"), campaign_id, str(ROOT), "--once",
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + str(ROOT / "deborex/broker_simulator/src")
    r = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    db = CampaignDB(run / "campaign_state.sqlite")
    row = db.conn.execute("SELECT state, result_path FROM jobs WHERE job_id=?", (jid,)).fetchone()
    assert row["state"] == "COMPLETED"
    assert Path(row["result_path"]).exists()
    db.close()


def test_stale_lease_recovery(tmp_path: Path):
    run = tmp_path / "strategy_campaign_test_lease"
    run.mkdir()
    db = CampaignDB(run / "campaign_state.sqlite")
    now = utcnow()
    cid = run.name
    db.upsert_campaign(cid, str(run), {}, "c", "d", "RUNNING", now)
    jid = db.add_job(cid, "SYNTHETIC", "s", "NA", "p", "PENDING", now)
    # force running with expired lease
    db.conn.execute(
        "UPDATE jobs SET state='RUNNING', lease_owner='dead', lease_expires_utc=? WHERE job_id=?",
        (time.time() - 10, jid),
    )
    leased = db.lease_next_job(cid, "alive", lease_sec=60)
    assert leased is not None
    assert leased["job_id"] == jid
    db.close()


if __name__ == "__main__":
    import tempfile
    base = Path(tempfile.mkdtemp(prefix="c55test_"))
    test_atomic_checkpoint(base / "ckdir")
    test_idempotent_ensure(base)
    test_worker_synthetic_resume(base)
    test_stale_lease_recovery(base)
    print("ALL_RECOVERY_TESTS_PASSED", base)
