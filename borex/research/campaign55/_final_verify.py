from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path

from borex.research.campaign55.reporting import write_gptsummary
from borex.research.campaign55.supervisor import utcnow
from borex.research.campaign55.db import CampaignDB


def main() -> None:
    run = Path("data/runs/research/strategy_campaign_20261116_074313")
    db = sqlite3.connect(run / "campaign_state.sqlite")
    print("JOBS", list(db.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state")))
    print("STAGES:")
    for r in db.execute("SELECT stage, status FROM stages"):
        print(r)
    camp = db.execute(
        "SELECT state, updated_utc, last_heartbeat_utc FROM campaign"
    ).fetchone()
    print("CAMPAIGN", camp)
    db.close()

    # Mark campaign COMPLETED now that stage graph is done
    cdb = CampaignDB(run / "campaign_state.sqlite")
    cdb.set_campaign_state(run.name, "COMPLETED", utcnow())
    cdb.close()

    print("reports:")
    for p in sorted((run / "reports").glob("*.md")):
        print(p.name, p.stat().st_size)

    sel = json.loads((run / "candidate_selection" / "scorecard.json").read_text(encoding="utf-8"))
    print("labels", Counter(r["selection_label"] for r in sel["rows"]))
    prom = [
        r
        for r in sel["rows"]
        if (r.get("MODELLED_NET_PNL") or 0) > 0 and "PROMISING" in (r.get("selection_label") or "")
    ]
    for r in sorted(prom, key=lambda x: -(x.get("MODELLED_NET_PNL") or 0)):
        print(
            r["strategy_id"],
            r.get("MODELLED_NET_PNL"),
            r.get("STRESSED_MODELLED_NET_PNL"),
            r.get("n_closed_trades"),
        )
    comb = json.loads((run / "combinations" / "combination_search_history.json").read_text(encoding="utf-8"))
    print(
        "combos",
        len(comb["results"]),
        "kept",
        sum(1 for r in comb["results"] if r["decision"] == "KEEP_FOR_REVIEW"),
    )
    gs = write_gptsummary(run)
    print("gptsummary", gs.resolve())
    print("run_dir", run.resolve(), run.resolve().exists())
    print("gpt_dir", (run / "gptsummary").resolve(), (run / "gptsummary").resolve().exists())


if __name__ == "__main__":
    main()
