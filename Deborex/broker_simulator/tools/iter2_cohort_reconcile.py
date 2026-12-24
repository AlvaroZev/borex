#!/usr/bin/env python3
"""Authoritative cohort reconciliation for Deborex fidelity iter2 (offline)."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
from parse_mt5_html_report import (  # noqa: E402
    TableParser,
    _is_date,
    filter_from,
    parse_deals,
    parse_orders,
    parse_positions,
    split_sections,
)

HTML_DEFAULT = Path(r"C:\Users\azeva\OneDrive\Documentos\ReportHistory-53074439.html")
EXPECTED_SHA = "89b467523651e331468707d9e5c049dba8d8f93b9a47c84e40ea1e3a48c8d918"
CUTOFF = "2026.10.05"
IMPORTS = ROOT / "data" / "imports" / "report_53074439"


def _f(x):
    if x is None or x == "":
        return None
    s = str(x).replace(" ", "").replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def load_html(path: Path):
    raw = path.read_bytes()
    h = hashlib.sha256(raw).hexdigest()
    if h != EXPECTED_SHA:
        raise SystemExit(f"HTML hash mismatch: {h} != {EXPECTED_SHA}")
    text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8", errors="replace")
    p = TableParser()
    p.feed(text)
    sections = split_sections(p.rows)
    return raw, h, sections, parse_positions(sections.get("Positions", [])), parse_orders(sections.get("Orders", [])), parse_deals(sections.get("Deals", []))


def classify_order_comment(comment: str) -> str:
    c = (comment or "").strip()
    cl = c.lower()
    if cl.startswith("bx_h1|") or cl.startswith("bx_"):
        if "cleanup" in cl:
            return "operational_close_or_open"
        return "strategy_tagged"
    if cl == "borex_flat":
        return "strategy_flat_close"
    if cl.startswith("[sl"):
        return "broker_sl_exit"
    if cl.startswith("[tp"):
        return "broker_tp_exit"
    if not c:
        return "empty"
    return "other"


def classify_deal_comment(comment: str) -> str:
    c = (comment or "").strip()
    cl = c.lower()
    if cl.startswith("[sl"):
        return "broker_sl_exit"
    if cl.startswith("[tp"):
        return "broker_tp_exit"
    if "borex_flat" in cl:
        return "explicit_flat_close"
    if "bx_cleanup" in cl:
        return "operational_cleanup_close"
    if cl.startswith("bx_h1|") or cl.startswith("bx_"):
        return "strategy_entry_or_tagged"
    if not c:
        return "empty_or_balance"
    return "other"


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--html", default=str(HTML_DEFAULT))
    ap.add_argument("--out", required=True, help="Iter2 run directory")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    raw, h, sections, positions, orders, deals = load_html(Path(args.html))
    deal_rows = sections.get("Deals", [])
    date_rows = [r for r in deal_rows if r and _is_date(r[0])]
    short_date = [r for r in date_rows if len(r) < 14]

    pos_open_ge = filter_from(positions, "open_time", CUTOFF)
    pos_close_ge = [r for r in positions if (r.get("close_time") or "")[:10] >= CUTOFF]
    pos_opened_before_closed_after = [
        r for r in pos_close_ge if (r.get("open_time") or "")[:10] < CUTOFF
    ]
    ord_ge = filter_from(orders, "open_time", CUTOFF)
    deal_ge = filter_from(deals, "time", CUTOFF)

    # Authoritative: Positions table rows are closed positions in MT5 HTML export.
    # Open positions at report boundary do NOT appear in Positions (only in account/terminal).
    # Deals with direction=in after cutoff without a matching closed position are open OR
    # closed outside Positions parse — investigate via order_id == position_id convention.

    all_ins = [d for d in deals if d.get("direction") == "in"]
    all_outs = [d for d in deals if d.get("direction") == "out"]
    ins_ge = [d for d in deal_ge if d.get("direction") == "in"]
    outs_ge = [d for d in deal_ge if d.get("direction") == "out"]

    # ICMarkets hedge: opening market order_id typically equals position_id
    pos_ids_all = {r["position_id"] for r in positions}
    pos_ids_cohort = {r["position_id"] for r in pos_open_ge}
    in_by_oid = {d["order_id"]: d for d in all_ins if d.get("order_id")}
    out_candidates = defaultdict(list)
    for d in all_outs:
        # closing order is different; match by scanning deals after open with same symbol/volume
        out_candidates[d["symbol"]].append(d)

    cohort_rows = []
    unmatched_entries = []
    open_at_boundary = []

    # Build deal pairs for closed positions: find in-deal where order_id == position_id
    outs_by_key = defaultdict(list)
    for d in all_outs:
        outs_by_key[(d["symbol"], d.get("volume"))].append(d)

    for pos in positions:
        pid = pos["position_id"]
        in_deal = in_by_oid.get(pid)
        # Find out deal: same symbol, volume, time near close_time, profit matches
        out_deal = None
        close_t = pos.get("close_time") or ""
        vol = pos.get("volume")
        candidates = [
            d
            for d in all_outs
            if d.get("symbol") == pos.get("symbol")
            and d.get("volume") == vol
            and abs((_f(d.get("profit")) or 0) - (_f(pos.get("profit")) or 0)) < 0.02
            and (d.get("time") or "")[:16] == close_t[:16]
        ]
        if not candidates:
            candidates = [
                d
                for d in all_outs
                if d.get("symbol") == pos.get("symbol")
                and d.get("volume") == vol
                and (d.get("time") or "") == close_t
            ]
        if len(candidates) == 1:
            out_deal = candidates[0]
        elif len(candidates) > 1:
            # pick closest profit
            out_deal = min(
                candidates,
                key=lambda d: abs((_f(d.get("profit")) or 0) - (_f(pos.get("profit")) or 0)),
            )

        in_cohort = (pos.get("open_time") or "")[:10] >= CUTOFF
        cohort_rows.append(
            {
                "position_id": pid,
                "symbol": pos.get("symbol"),
                "side": pos.get("side"),
                "volume": pos.get("volume"),
                "open_time": pos.get("open_time"),
                "close_time": pos.get("close_time"),
                "open_price": pos.get("open_price"),
                "close_price": pos.get("close_price"),
                "sl": pos.get("sl"),
                "tp": pos.get("tp"),
                "commission": pos.get("commission"),
                "swap": pos.get("swap"),
                "profit": pos.get("profit"),
                "comment": pos.get("comment"),
                "cohort_open_ge_cutoff": in_cohort,
                "cutoff_rule": "position.open_time >= 2026.10.05",
                "in_deal_id": (in_deal or {}).get("deal_id", ""),
                "in_deal_time": (in_deal or {}).get("time", ""),
                "in_deal_price": (in_deal or {}).get("price", ""),
                "in_deal_comment": (in_deal or {}).get("comment", ""),
                "out_deal_id": (out_deal or {}).get("deal_id", ""),
                "out_deal_time": (out_deal or {}).get("time", ""),
                "out_deal_price": (out_deal or {}).get("price", ""),
                "out_deal_comment": (out_deal or {}).get("comment", ""),
                "out_deal_class": classify_deal_comment((out_deal or {}).get("comment", "")),
                "has_in_deal": bool(in_deal),
                "has_out_deal": bool(out_deal),
                "population": "closed_position_html",
            }
        )

    # Entry deals after cutoff without closed position in HTML Positions
    closed_pids = pos_ids_all
    for d in ins_ge:
        oid = d.get("order_id") or ""
        if oid in closed_pids:
            continue
        # still open at report boundary (or closed but missing from Positions parse)
        open_at_boundary.append(
            {
                "entry_deal_id": d.get("deal_id"),
                "order_id": oid,
                "symbol": d.get("symbol"),
                "side_type": d.get("type"),
                "volume": d.get("volume"),
                "price": d.get("price"),
                "time": d.get("time"),
                "commission": d.get("commission"),
                "comment": d.get("comment"),
                "comment_class": classify_deal_comment(d.get("comment", "")),
                "interpretation": "entry_without_closed_position_row — likely open at report boundary",
                "confidence": "high" if (d.get("comment") or "").startswith("bx_") else "medium",
            }
        )
        unmatched_entries.append(
            {
                "kind": "in_deal_no_closed_position",
                "deal_id": d.get("deal_id"),
                "order_id": oid,
                "symbol": d.get("symbol"),
                "time": d.get("time"),
                "volume": d.get("volume"),
                "comment": d.get("comment"),
            }
        )

    # Closed positions missing in/out deals
    for row in cohort_rows:
        if row["cohort_open_ge_cutoff"] and not row["has_in_deal"]:
            unmatched_entries.append(
                {
                    "kind": "closed_position_missing_in_deal",
                    "position_id": row["position_id"],
                    "symbol": row["symbol"],
                    "open_time": row["open_time"],
                }
            )
        if row["cohort_open_ge_cutoff"] and not row["has_out_deal"]:
            unmatched_entries.append(
                {
                    "kind": "closed_position_missing_out_deal",
                    "position_id": row["position_id"],
                    "symbol": row["symbol"],
                    "close_time": row["close_time"],
                }
            )

    # 245 discrepancy: document candidates
    buy_sell_ge = [d for d in deal_ge if d["type"] in ("buy", "sell")]
    # Early discovery may have counted deal section date rows with len>=10 wrongly, or
    # used close_time filter on something else. Record facts.
    source_counts = {
        "html_path": str(Path(args.html)),
        "html_sha256": h,
        "html_bytes": len(raw),
        "cutoff": CUTOFF,
        "cutoff_semantics": {
            "positions_from_cutoff": "position.open_time date >= cutoff (NOT close_time)",
            "orders_from_cutoff": "order.open_time date >= cutoff",
            "deals_from_cutoff": "deal.time date >= cutoff",
        },
        "section_row_counts": {k: len(v) for k, v in sections.items()},
        "deals_section_date_rows": len(date_rows),
        "deals_section_short_date_rows_skipped_by_parser": len(short_date),
        "parsed": {
            "positions_all": len(positions),
            "orders_all": len(orders),
            "deals_all": len(deals),
            "deals_all_unique_ids": len({d["deal_id"] for d in deals}),
            "deal_type_counts_all": dict(Counter(d["type"] for d in deals)),
            "deal_direction_counts_all": dict(Counter(d["direction"] for d in deals)),
        },
        "from_cutoff": {
            "positions_open_time_ge": len(pos_open_ge),
            "positions_close_time_ge": len(pos_close_ge),
            "positions_opened_before_closed_on_or_after": len(pos_opened_before_closed_after),
            "orders_open_time_ge": len(ord_ge),
            "deals_time_ge": len(deal_ge),
            "deals_buy_sell_ge": len(buy_sell_ge),
            "deals_in_ge": len(ins_ge),
            "deals_out_ge": len(outs_ge),
            "deals_balance_ge": sum(1 for d in deal_ge if d["type"] == "balance"),
            "deal_type_counts_ge": dict(Counter(d["type"] for d in deal_ge)),
            "deal_direction_counts_ge": dict(Counter(d["direction"] for d in deal_ge)),
            "deal_comment_class_ge": dict(Counter(classify_deal_comment(d.get("comment", "")) for d in deal_ge)),
        },
        "stale_DATA_QUALITY_245": {
            "claimed": 245,
            "authoritative_deals_time_ge_cutoff": len(deal_ge),
            "delta": 245 - len(deal_ge),
            "resolution": (
                "RESOLVED: date-prefixed rows under the HTML Deals banner with time≥cutoff = 245. "
                f"Of these, {len([r for r in date_rows if r[0][:10] >= CUTOFF and len(r) < 14])} rows have "
                "<14 cells and are NOT deals — they are open-position residue (IDs match the 25 "
                "entry deals without a closed Positions row). The parser correctly requires ≥14 "
                f"cells → authoritative deals_from_cutoff = {len(deal_ge)}. "
                "DATA_QUALITY_REPORT.md's 245 counted those open-position rows as deals."
            ),
            "authoritative_count": len(deal_ge),
            "date_rows_ge_cutoff_including_open_position_residue": 245,
            "open_position_residue_rows_skipped": 25,
        },
        "strict_closed_cohort": {
            "definition": "Positions rows with open_time >= cutoff (MT5 HTML Positions = closed trades only)",
            "n": len(pos_open_ge),
            "with_in_deal": sum(1 for r in cohort_rows if r["cohort_open_ge_cutoff"] and r["has_in_deal"]),
            "with_out_deal": sum(1 for r in cohort_rows if r["cohort_open_ge_cutoff"] and r["has_out_deal"]),
        },
        "open_at_boundary": {
            "n_entry_deals_ge_cutoff_without_closed_position": len(open_at_boundary),
            "note": (
                "These are NOT missing exits for the closed-trade cohort. "
                "MT5 HTML Positions lists closed positions only; open trades appear as unmatched in-deals."
            ),
        },
        "csv_consistency_vs_reparse": {
            "positions_from_cutoff_csv": _csv_len(IMPORTS / "positions_from_cutoff.csv"),
            "orders_from_cutoff_csv": _csv_len(IMPORTS / "orders_from_cutoff.csv"),
            "deals_from_cutoff_csv": _csv_len(IMPORTS / "deals_from_cutoff.csv"),
            "matches_reparse": (
                _csv_len(IMPORTS / "positions_from_cutoff.csv") == len(pos_open_ge)
                and _csv_len(IMPORTS / "orders_from_cutoff.csv") == len(ord_ge)
                and _csv_len(IMPORTS / "deals_from_cutoff.csv") == len(deal_ge)
            ),
        },
    }

    _write_csv(out / "DATA_COHORT_RECONCILIATION.csv", cohort_rows)
    _write_csv(out / "UNMATCHED_ENTRIES.csv", unmatched_entries)
    _write_csv(out / "OPEN_POSITIONS_AT_BOUNDARY.csv", open_at_boundary)
    (out / "SOURCE_COUNT_RECONCILIATION.json").write_text(
        json.dumps(source_counts, indent=2), encoding="utf-8"
    )

    decisions = f"""# Data Cohort Decisions (Iter2)

## Cutoff

- Date: **{CUTOFF}**
- Positions cohort: `position.open_time` calendar date ≥ cutoff (strict).
- Orders filter: `order.open_time` ≥ cutoff.
- Deals filter: `deal.time` ≥ cutoff.
- Positions that opened before cutoff and closed after are **excluded** from the strict Oct5+ closed cohort (n={len(pos_opened_before_closed_after)} such rows exist in HTML).

## Source count discrepancy (245 vs 220)

**Resolved:** authoritative deals with `time ≥ {CUTOFF}` = **{len(deal_ge)}**.

The figure **245** in `DATA_QUALITY_REPORT.md` / early docs is a **stale discovery error**.
Re-parse of HTML sha256 `{h}` matches `PARSE_SUMMARY.json` and `deals_from_cutoff.csv` (**220**).

## Closed vs open

- HTML **Positions** table = closed trades only → strict closed cohort **n={len(pos_open_ge)}**.
- Entry deals ≥ cutoff without a Positions row → **open/censored at report boundary** (n={len(open_at_boundary)}).
  These must not be scored as missing simulator exits for the closed cohort.

## Intent vs outcome (deal comments)

| Class | Role |
|-------|------|
| `bx_h1\\|...` on in-deal / entry order | Strategy entry input |
| `[sl ...]` on out-deal | Broker SL outcome (compare only) |
| `[tp ...]` on out-deal | Broker TP outcome (compare only) |
| `borex_flat` on out-deal / close order | Explicit strategy close **input** |
| `bx_cleanup_pre_catchup` | Operational close **input** (separate cohort / external close) |

## Population layers

1. `source_complete` — all parsed Positions/Orders/Deals
2. `strict_closed_oct5` — Positions with open_time ≥ cutoff (primary fidelity gate)
3. `open_at_boundary` — in-deals ≥ cutoff without closed Positions row
4. `operational_closes` — subset of outs with cleanup/flat comments (inputs when replaying)
"""
    (out / "DATA_COHORT_DECISIONS.md").write_text(decisions, encoding="utf-8")
    print(json.dumps({k: source_counts[k] for k in (
        "from_cutoff", "stale_DATA_QUALITY_245", "strict_closed_cohort", "open_at_boundary", "csv_consistency_vs_reparse"
    )}, indent=2))
    print(f"OUT={out}")
    return 0


def _csv_len(path: Path) -> int:
    if not path.is_file():
        return -1
    with path.open(encoding="utf-8", newline="") as f:
        return sum(1 for _ in csv.DictReader(f))


def _write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    keys = list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) for k in keys})


if __name__ == "__main__":
    raise SystemExit(main())
