"""SQLite WAL campaign state store."""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Optional

JOB_STATES = (
    "PENDING", "RUNNING", "CHECKPOINTING", "PAUSED", "RETRY_PENDING",
    "COMPLETED", "FAILED", "BLOCKED", "CANCELLED",
)


class CampaignDB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=60, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._migrate()

    def _migrate(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS campaign (
              campaign_id TEXT PRIMARY KEY,
              run_dir TEXT NOT NULL,
              config_json TEXT NOT NULL,
              config_hash TEXT NOT NULL,
              data_manifest_hash TEXT,
              state TEXT NOT NULL,
              created_utc TEXT NOT NULL,
              updated_utc TEXT NOT NULL,
              last_heartbeat_utc TEXT,
              last_checkpoint_utc TEXT
            );
            CREATE TABLE IF NOT EXISTS strategy_inventory (
              strategy_id TEXT PRIMARY KEY,
              payload_json TEXT NOT NULL,
              readiness TEXT NOT NULL,
              implementation_version TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS jobs (
              job_id TEXT PRIMARY KEY,
              campaign_id TEXT NOT NULL,
              stage TEXT NOT NULL,
              strategy_id TEXT,
              symbol TEXT,
              partition_id TEXT,
              state TEXT NOT NULL,
              attempt INTEGER NOT NULL DEFAULT 0,
              max_attempts INTEGER NOT NULL DEFAULT 5,
              lease_owner TEXT,
              lease_expires_utc REAL,
              checkpoint_path TEXT,
              result_path TEXT,
              result_hash TEXT,
              error_json TEXT,
              created_utc TEXT NOT NULL,
              updated_utc TEXT NOT NULL,
              last_progress_utc TEXT,
              progress_json TEXT,
              UNIQUE(campaign_id, stage, strategy_id, symbol, partition_id)
            );
            CREATE TABLE IF NOT EXISTS workers (
              worker_id TEXT PRIMARY KEY,
              campaign_id TEXT NOT NULL,
              pid INTEGER,
              state TEXT NOT NULL,
              last_heartbeat_utc TEXT,
              current_job_id TEXT,
              meta_json TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
              event_id INTEGER PRIMARY KEY AUTOINCREMENT,
              campaign_id TEXT NOT NULL,
              ts_utc TEXT NOT NULL,
              level TEXT NOT NULL,
              event_type TEXT NOT NULL,
              payload_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(campaign_id, state);
            CREATE INDEX IF NOT EXISTS idx_events_ts ON events(campaign_id, ts_utc);
            """
        )

    def close(self) -> None:
        self.conn.close()

    def upsert_campaign(self, campaign_id: str, run_dir: str, config: dict, config_hash: str,
                        data_manifest_hash: str, state: str, now: str) -> None:
        cur = self.conn.execute("SELECT campaign_id FROM campaign WHERE campaign_id=?", (campaign_id,))
        row = cur.fetchone()
        if row:
            self.conn.execute(
                "UPDATE campaign SET run_dir=?, state=?, updated_utc=?, data_manifest_hash=? WHERE campaign_id=?",
                (run_dir, state, now, data_manifest_hash, campaign_id),
            )
        else:
            self.conn.execute(
                """INSERT INTO campaign(campaign_id, run_dir, config_json, config_hash, data_manifest_hash,
                   state, created_utc, updated_utc) VALUES (?,?,?,?,?,?,?,?)""",
                (campaign_id, run_dir, json.dumps(config, sort_keys=True), config_hash,
                 data_manifest_hash, state, now, now),
            )

    def get_campaign(self, campaign_id: str) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM campaign WHERE campaign_id=?", (campaign_id,)).fetchone()
        return dict(row) if row else None

    def set_campaign_state(self, campaign_id: str, state: str, now: str) -> None:
        self.conn.execute(
            "UPDATE campaign SET state=?, updated_utc=? WHERE campaign_id=?",
            (state, now, campaign_id),
        )

    def heartbeat_campaign(self, campaign_id: str, now: str) -> None:
        self.conn.execute(
            "UPDATE campaign SET last_heartbeat_utc=?, updated_utc=? WHERE campaign_id=?",
            (now, now, campaign_id),
        )

    def put_strategy(self, strategy_id: str, payload: dict, readiness: str, version: str) -> None:
        self.conn.execute(
            """INSERT INTO strategy_inventory(strategy_id, payload_json, readiness, implementation_version)
               VALUES(?,?,?,?)
               ON CONFLICT(strategy_id) DO UPDATE SET payload_json=excluded.payload_json,
               readiness=excluded.readiness, implementation_version=excluded.implementation_version""",
            (strategy_id, json.dumps(payload, sort_keys=True), readiness, version),
        )

    def add_job(self, campaign_id: str, stage: str, strategy_id: Optional[str], symbol: Optional[str],
                partition_id: Optional[str], state: str, now: str, max_attempts: int = 5) -> str:
        job_id = str(uuid.uuid4())
        try:
            self.conn.execute(
                """INSERT INTO jobs(job_id, campaign_id, stage, strategy_id, symbol, partition_id, state,
                   attempt, max_attempts, created_utc, updated_utc)
                   VALUES(?,?,?,?,?,?,?,0,?,?,?)""",
                (job_id, campaign_id, stage, strategy_id, symbol, partition_id, state, max_attempts, now, now),
            )
            return job_id
        except sqlite3.IntegrityError:
            row = self.conn.execute(
                """SELECT job_id FROM jobs WHERE campaign_id=? AND stage=? AND ifnull(strategy_id,'')=?
                   AND ifnull(symbol,'')=? AND ifnull(partition_id,'')=?""",
                (campaign_id, stage, strategy_id or "", symbol or "", partition_id or ""),
            ).fetchone()
            return row["job_id"]

    def count_jobs(self, campaign_id: str, state: Optional[str] = None) -> int:
        if state:
            return int(self.conn.execute(
                "SELECT COUNT(*) c FROM jobs WHERE campaign_id=? AND state=?", (campaign_id, state)
            ).fetchone()["c"])
        return int(self.conn.execute(
            "SELECT COUNT(*) c FROM jobs WHERE campaign_id=?", (campaign_id,)
        ).fetchone()["c"])

    def job_counts_by_state(self, campaign_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT state, COUNT(*) c FROM jobs WHERE campaign_id=? GROUP BY state", (campaign_id,)
        ).fetchall()
        return {r["state"]: int(r["c"]) for r in rows}

    def lease_next_job(self, campaign_id: str, owner: str, lease_sec: float = 600.0) -> Optional[dict]:
        now = time.time()
        # recover expired leases
        self.conn.execute(
            """UPDATE jobs SET state='RETRY_PENDING', lease_owner=NULL, lease_expires_utc=NULL
               WHERE campaign_id=? AND state='RUNNING' AND lease_expires_utc IS NOT NULL
               AND lease_expires_utc < ?""",
            (campaign_id, now),
        )
        row = self.conn.execute(
            """SELECT * FROM jobs WHERE campaign_id=? AND state IN ('PENDING','RETRY_PENDING')
               ORDER BY created_utc LIMIT 1""",
            (campaign_id,),
        ).fetchone()
        if not row:
            return None
        job_id = row["job_id"]
        self.conn.execute(
            """UPDATE jobs SET state='RUNNING', lease_owner=?, lease_expires_utc=?, attempt=attempt+1,
               updated_utc=datetime('now') WHERE job_id=? AND state IN ('PENDING','RETRY_PENDING')""",
            (owner, now + lease_sec, job_id),
        )
        return dict(self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone())

    def renew_lease(self, job_id: str, owner: str, lease_sec: float = 600.0) -> bool:
        now = time.time()
        cur = self.conn.execute(
            """UPDATE jobs SET lease_expires_utc=? WHERE job_id=? AND lease_owner=? AND state='RUNNING'""",
            (now + lease_sec, job_id, owner),
        )
        return cur.rowcount == 1

    def progress_job(self, job_id: str, progress: dict, now: str) -> None:
        self.conn.execute(
            """UPDATE jobs SET progress_json=?, last_progress_utc=?, updated_utc=? WHERE job_id=?""",
            (json.dumps(progress), now, now, job_id),
        )

    def complete_job(self, job_id: str, result_path: str, result_hash: str, now: str) -> None:
        self.conn.execute(
            """UPDATE jobs SET state='COMPLETED', result_path=?, result_hash=?, lease_owner=NULL,
               lease_expires_utc=NULL, updated_utc=? WHERE job_id=?""",
            (result_path, result_hash, now, job_id),
        )

    def fail_job(self, job_id: str, error: dict, now: str, retry: bool) -> None:
        row = self.conn.execute("SELECT attempt, max_attempts FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        state = "RETRY_PENDING" if retry and row and row["attempt"] < row["max_attempts"] else "FAILED"
        self.conn.execute(
            """UPDATE jobs SET state=?, error_json=?, lease_owner=NULL, lease_expires_utc=NULL, updated_utc=?
               WHERE job_id=?""",
            (state, json.dumps(error), now, job_id),
        )

    def block_job(self, job_id: str, error: dict, now: str) -> None:
        self.conn.execute(
            """UPDATE jobs SET state='BLOCKED', error_json=?, lease_owner=NULL, lease_expires_utc=NULL,
               updated_utc=? WHERE job_id=?""",
            (json.dumps(error), now, job_id),
        )

    def set_checkpoint(self, job_id: str, path: str, now: str) -> None:
        self.conn.execute(
            """UPDATE jobs SET checkpoint_path=?, state='CHECKPOINTING', updated_utc=? WHERE job_id=?""",
            (path, now, job_id),
        )
        self.conn.execute(
            """UPDATE jobs SET state='RUNNING', updated_utc=? WHERE job_id=? AND state='CHECKPOINTING'""",
            (now, job_id),
        )

    def pause_running(self, campaign_id: str, now: str) -> int:
        cur = self.conn.execute(
            """UPDATE jobs SET state='PAUSED', lease_owner=NULL, lease_expires_utc=NULL, updated_utc=?
               WHERE campaign_id=? AND state='RUNNING'""",
            (now, campaign_id),
        )
        return cur.rowcount

    def resume_paused(self, campaign_id: str, now: str) -> int:
        cur = self.conn.execute(
            """UPDATE jobs SET state='PENDING', updated_utc=? WHERE campaign_id=? AND state='PAUSED'""",
            (now, campaign_id),
        )
        return cur.rowcount

    def event(self, campaign_id: str, level: str, event_type: str, payload: dict, now: str) -> None:
        self.conn.execute(
            """INSERT INTO events(campaign_id, ts_utc, level, event_type, payload_json) VALUES(?,?,?,?,?)""",
            (campaign_id, now, level, event_type, json.dumps(payload, default=str)),
        )

    def upsert_worker(self, worker_id: str, campaign_id: str, pid: int, state: str, now: str,
                      job_id: Optional[str] = None, meta: Optional[dict] = None) -> None:
        self.conn.execute(
            """INSERT INTO workers(worker_id, campaign_id, pid, state, last_heartbeat_utc, current_job_id, meta_json)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(worker_id) DO UPDATE SET pid=excluded.pid, state=excluded.state,
               last_heartbeat_utc=excluded.last_heartbeat_utc, current_job_id=excluded.current_job_id,
               meta_json=excluded.meta_json""",
            (worker_id, campaign_id, pid, state, now, job_id, json.dumps(meta or {})),
        )
