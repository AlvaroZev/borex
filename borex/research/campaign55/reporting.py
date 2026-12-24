"""Readiness report + gptsummary aggregation."""
from __future__ import annotations

import csv
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from borex.research.campaign55.checkpoint import atomic_write_json, sha256_file
from borex.research.campaign55.db import CampaignDB
from borex.research.campaign55.inventory import STRATEGIES, readiness_counts


def write_readiness_report(run_dir: Path, repo_root: Path) -> Path:
    utc = repo_root / "data/cache/mt5/utc_v2"
    n_pairs = len([p for p in utc.iterdir() if p.is_dir()]) if utc.exists() else 0
    lines = [
        "# research_readiness_report.md\n\n",
        f"Generated UTC: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n\n",
        "## Repository / engine\n\n",
        "- Workbench registry (pre-existing): alexg8, alexg9, demos/fixtures — **not** the 55 campaign IDs.\n",
        "- Campaign registry: `borex.research.campaign55` inventory (55 hypotheses).\n",
        "- Engine: `deborex-broker-0.3.2` (BAR_ONLY_CAUSAL + adversity normal/stressed). **Not treated as ground truth.**\n",
        "- Profile baseline: `icmarkets_raw_demo_v1` / `1.1.0`, commission 3.5/lot/side; ZERO_SPREAD/SLIPPAGE/SWAP unmeasured.\n",
        "- September 2026 locked OOS — not consumed.\n",
        "- Prior AlexG8 exploratory result was negative; **not optimized** here.\n",
        f"- Frozen utc_v2 pairs: {n_pairs}\n",
        "- Macro/CPI/rates cache: **absent** (`data/macro` not present).\n",
        "- Tick/quote CSV: not scanned for this campaign.\n\n",
        "## Readiness summary\n\n",
    ]
    counts = readiness_counts()
    for k, v in sorted(counts.items()):
        lines.append(f"- `{k}`: {v}\n")
    lines.append("\n## Per-strategy matrix\n\n")
    lines.append("| # | strategy_id | readiness | data_needs | missing/limitation |\n|---:|---|---|---|---|\n")
    for s in STRATEGIES:
        miss = s.get("missing") or s.get("limitation") or s.get("overlaps") or ""
        if isinstance(miss, list):
            miss = ",".join(miss)
        needs = ", ".join(s.get("data_needs") or [])
        lines.append(
            f"| {s['n']} | `{s['strategy_id']}` | {s['readiness']} | {needs} | {miss} |\n"
        )
    lines.append(
        "\n## What can run on OHLC now\n\n"
        "Strategies marked READY or READY_WITH_LIMITATIONS (and overlapping duplicates) can emit "
        "causal H1 signals on utc_v2. BLOCKED_DATA_REQUIREMENT strategies remain in inventory with "
        "explicit missing inputs — never filled with invented values.\n\n"
        "## Implementation plan (ordered)\n\n"
        "1. Durable orchestration + recovery tests (this package).\n"
        "2. Signal validation jobs for eligible strategies.\n"
        "3. Baseline BAR_ONLY economic jobs (normal then stressed) — separate from signal validity.\n"
        "4. Selection gates + combinations only after baselines.\n"
    )
    path = run_dir / "research_readiness_report.md"
    path.write_text("".join(lines), encoding="utf-8")
    # CSV inventory
    inv = run_dir / "strategy_inventory.csv"
    with inv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=[
            "n", "strategy_id", "name", "family", "readiness", "data_needs", "missing", "limitation", "overlaps",
        ])
        w.writeheader()
        for s in STRATEGIES:
            w.writerow({
                "n": s["n"], "strategy_id": s["strategy_id"], "name": s["name"], "family": s["family"],
                "readiness": s["readiness"],
                "data_needs": "|".join(s.get("data_needs") or []),
                "missing": s.get("missing") or "",
                "limitation": s.get("limitation") or "",
                "overlaps": "|".join(s.get("overlaps") or []) if isinstance(s.get("overlaps"), list) else (s.get("overlaps") or ""),
            })
    return path


def write_gptsummary(run_dir: Path) -> Path:
    gs = run_dir / "gptsummary"
    gs.mkdir(parents=True, exist_ok=True)
    inventory_rows = []

    def add_inv(rel: str, included: bool, reason: str = ""):
        p = run_dir / rel
        if not p.exists():
            return
        inventory_rows.append({
            "relative_path": rel.replace("\\", "/"),
            "file_type": p.suffix.lower(),
            "file_size": p.stat().st_size,
            "sha256": sha256_file(p),
            "included_in_aggregate": included,
            "exclude_reason": reason,
        })

    # Markdown aggregate
    md_parts = ["# ALL_MARKDOWN_FILES\n"]
    for p in sorted(run_dir.rglob("*.md")):
        if "gptsummary" in p.parts:
            continue
        rel = str(p.relative_to(run_dir)).replace("\\", "/")
        add_inv(rel, True)
        md_parts.append(f"\n\n===== {rel} =====\n\n")
        if p.stat().st_size < 2_000_000:
            md_parts.append(p.read_text(encoding="utf-8", errors="replace"))
        else:
            md_parts.append("[truncated large markdown]\n")
            inventory_rows[-1]["included_in_aggregate"] = False
            inventory_rows[-1]["exclude_reason"] = "too_large"
    (gs / "ALL_MARKDOWN_FILES.md").write_text("".join(md_parts), encoding="utf-8")

    # JSON aggregate
    blob = {}
    for p in sorted(run_dir.rglob("*.json")):
        if "gptsummary" in p.parts:
            continue
        rel = str(p.relative_to(run_dir)).replace("\\", "/")
        if p.stat().st_size > 5_000_000:
            add_inv(rel, False, "too_large")
            continue
        add_inv(rel, True)
        try:
            blob[rel] = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            blob[rel] = {"_error": str(e)}
    atomic_write_json(gs / "ALL_JSON_FILES.json", blob)

    # CSV aggregate note
    csv_md = ["# ALL_CSV_FILES\n"]
    for p in sorted(run_dir.rglob("*.csv")):
        if "gptsummary" in p.parts:
            continue
        rel = str(p.relative_to(run_dir)).replace("\\", "/")
        add_inv(rel, True)
        csv_md.append(f"\n\n===== {rel} =====\n\n")
        if p.stat().st_size < 2_000_000:
            csv_md.append(p.read_text(encoding="utf-8", errors="replace"))
        else:
            csv_md.append("[truncated large csv]\n")
    (gs / "ALL_CSV_FILES.md").write_text("".join(csv_md), encoding="utf-8")

    # Other text
    other = ["# ALL_OTHER_TEXT_FILES\n"]
    for p in sorted(run_dir.rglob("*")):
        if not p.is_file() or "gptsummary" in p.parts:
            continue
        if p.suffix.lower() in (".log", ".txt", ".jsonl"):
            rel = str(p.relative_to(run_dir)).replace("\\", "/")
            if p.stat().st_size > 1_000_000:
                add_inv(rel, False, "large_log_summarized")
                other.append(f"\n===== {rel} (tail) =====\n")
                text = p.read_text(encoding="utf-8", errors="replace")
                other.append(text[-5000:])
            else:
                add_inv(rel, True)
                other.append(f"\n===== {rel} =====\n")
                other.append(p.read_text(encoding="utf-8", errors="replace"))
    (gs / "ALL_OTHER_TEXT_FILES.txt").write_text("".join(other), encoding="utf-8")

    # Inventory
    with (gs / "FILE_INVENTORY.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(inventory_rows[0].keys()) if inventory_rows else [
            "relative_path", "file_type", "file_size", "sha256", "included_in_aggregate", "exclude_reason",
        ])
        w.writeheader()
        for r in inventory_rows:
            w.writerow(r)

    # Executive summary
    db_path = run_dir / "campaign_state.sqlite"
    camp = {}
    counts = {}
    if db_path.exists():
        db = CampaignDB(db_path)
        camp = db.get_campaign(run_dir.name) or {}
        counts = db.job_counts_by_state(run_dir.name)
        db.close()
    rc = readiness_counts()
    # Pull selection labels if present
    score_path = run_dir / "candidate_selection" / "scorecard.json"
    pool_lines = ["Not ranked / baselines incomplete.\n"]
    if score_path.exists():
        try:
            score = json.loads(score_path.read_text(encoding="utf-8"))
            prom = [
                r for r in score.get("rows", [])
                if (r.get("MODELLED_NET_PNL") or 0) > 0
                and "PROMISING" in (r.get("selection_label") or "")
            ]
            prom.sort(key=lambda r: -(r.get("MODELLED_NET_PNL") or 0))
            pool_lines = [
                "Labelled `PROMISING_BUT_UNCONFIRMED` only (MODELLED_NET_PNL; costs unmeasured):\n\n"
            ]
            for r in prom:
                pool_lines.append(
                    f"- `{r['strategy_id']}` MODELLED_NET_PNL={r.get('MODELLED_NET_PNL')} "
                    f"stressed={r.get('STRESSED_MODELLED_NET_PNL')} trades={r.get('n_closed_trades')}\n"
                )
            if not prom:
                pool_lines = ["No positive modelled candidates.\n"]
        except Exception as e:
            pool_lines = [f"Scorecard read error: {e}\n"]

    exec_md = f"""# CAMPAIGN_EXECUTIVE_SUMMARY

- Campaign: `{run_dir.name}`
- State: `{camp.get('state')}`
- Updated: `{camp.get('updated_utc')}`
- Last heartbeat: `{camp.get('last_heartbeat_utc')}`
- Job counts: `{counts}`
- Strategy readiness: `{rc}`
- Absolute run dir: `{run_dir.resolve()}`
- Absolute gptsummary: `{(run_dir / 'gptsummary').resolve()}`

## Strongest candidates (MODELLED — not verified executable PnL)

{''.join(pool_lines)}
## Caveats

- Deborex BAR_ONLY_CAUSAL is **not** ground truth.
- Spread / slippage / swap **unmeasured** (profile zeros); commission modelled only.
- `MODELLED_NET_PNL` / `STRESSED_MODELLED_NET_PNL` ≠ measured broker net PnL.
- September 2026 OOS locked and unused.
- Blocked macro/fair-value strategies preserved with missing requirements.
- Combinations are equity-curve blends, not shared-book Deborex re-sims.
- AlexG8 not optimized.
- Best-of-55 is not proof of edge.
"""
    (gs / "CAMPAIGN_EXECUTIVE_SUMMARY.md").write_text(exec_md, encoding="utf-8")
    atomic_write_json(gs / "CAMPAIGN_MANIFEST.json", {
        "campaign_id": run_dir.name,
        "config_hash": camp.get("config_hash"),
        "data_manifest_hash": camp.get("data_manifest_hash"),
        "state": camp.get("state"),
        "job_counts": counts,
        "readiness_counts": rc,
        "n_strategies": len(STRATEGIES),
        "updated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "run_dir": str(run_dir.resolve()),
        "gptsummary_dir": str((run_dir / "gptsummary").resolve()),
    })
    return gs
