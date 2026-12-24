"""One-shot helper: requeue RUNNING/PAUSED jobs to PENDING for resume."""
from __future__ import annotations

import sys
from pathlib import Path

from borex.research.campaign55.db import CampaignDB
from borex.research.campaign55.supervisor import utcnow


def main(run_dir: str) -> int:
    run = Path(run_dir)
    db = CampaignDB(run / "campaign_state.sqlite")
    now = utcnow()
    n = db.pause_running(run.name, now)
    m = db.resume_paused(run.name, now)
    db.set_campaign_state(run.name, "PAUSED", now)
    print({"paused_running": n, "resumed_to_pending": m, "counts": db.job_counts_by_state(run.name)})
    for r in db.conn.execute(
        "SELECT stage, state, COUNT(*) c FROM jobs WHERE stage LIKE 'BASELINE%' GROUP BY 1,2"
    ):
        print(dict(r))
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
