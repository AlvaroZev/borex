import json
import sqlite3
from collections import Counter
from pathlib import Path

run = Path("data/runs/research/strategy_campaign_20261116_074313")
db = sqlite3.connect(run / "campaign_state.sqlite")
db.row_factory = sqlite3.Row
rows = db.execute(
    "SELECT strategy_id, state, attempt, error_json, result_path FROM jobs WHERE stage=? ORDER BY state, strategy_id",
    ("BASELINE_BACKTEST_STRESSED",),
).fetchall()
print("counts", Counter(r["state"] for r in rows))
errs = Counter()
for r in rows:
    if r["state"] != "FAILED":
        continue
    try:
        e = json.loads(r["error_json"] or "{}")
    except Exception:
        e = {"raw": r["error_json"]}
    key = (e.get("type") or e.get("reason") or str(e)[:120], (e.get("msg") or "")[:160])
    errs[key] += 1
    print(r["strategy_id"], r["attempt"], key[0], key[1][:120])
print("--- summary ---")
for k, v in errs.most_common():
    print(v, k)
print("stressed_summaries", len(list((run / "strategy_results").glob("*/baseline_stressed/summary.json"))))
