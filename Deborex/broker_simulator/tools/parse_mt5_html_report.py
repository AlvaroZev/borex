#!/usr/bin/env python3
"""Parse MT5 Trade History HTML export into structured tables (offline)."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path


class TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_td = False
        self.in_th = False
        self.buf = ""
        self.cur: list[str] = []
        self.rows: list[list[str]] = []
        self.section_headers: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("td", "th"):
            self.in_td = tag == "td"
            self.in_th = tag == "th"
            self.buf = ""
        if tag == "tr":
            self.cur = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and (self.in_td or self.in_th):
            self.cur.append(self.buf.strip().replace("\xa0", " "))
            self.in_td = False
            self.in_th = False
        if tag == "tr" and self.cur:
            self.rows.append(self.cur)
            joined = " ".join(self.cur).strip()
            if joined in {
                "Positions",
                "Orders",
                "Deals",
                "Results",
                "Balance",
                "Working Orders",
            }:
                self.section_headers.append(joined)

    def handle_data(self, data):
        if self.in_td or self.in_th:
            self.buf += data


DATE_RE = re.compile(r"^(\d{4}\.\d{2}\.\d{2})\s+(\d{2}:\d{2}:\d{2})$")


def _is_date(s: str) -> bool:
    return bool(DATE_RE.match(s or ""))


def split_sections(rows: list[list[str]]) -> dict[str, list[list[str]]]:
    """Split by banner rows whose first/only meaningful cell is a section name."""
    sections: dict[str, list[list[str]]] = {}
    current = "HEADER"
    sections[current] = []
    banners = {"Positions", "Orders", "Deals", "Results", "Working Orders"}
    for r in rows:
        cells = [c.strip() for c in r if c.strip()]
        if len(cells) == 1 and cells[0] in banners:
            current = cells[0]
            sections.setdefault(current, [])
            continue
        # also catch colspan banner rows where first non-empty is banner
        if cells and cells[0] in banners and len(cells) <= 2:
            current = cells[0]
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(r)
    return sections


def parse_positions(rows: list[list[str]]) -> list[dict]:
    """MT5 Positions rows are typically 14 cells:

    Time, Position, Symbol, Type, Comment, Volume, OpenPrice, SL, TP,
    CloseTime, ClosePrice, Commission, Swap, Profit
    """
    out = []
    for r in rows:
        if len(r) < 13:
            continue
        if not _is_date(r[0]):
            continue
        if r[1].lower() == "position":
            continue
        # Detect comment column: present when len>=14 and col4 is non-numeric-ish
        if len(r) >= 14:
            comment = r[4]
            volume, open_price, sl, tp = r[5], r[6], r[7], r[8]
            close_time, close_price = r[9], r[10]
            commission, swap, profit = r[11], r[12], r[13]
        else:
            comment = ""
            volume, open_price, sl, tp = r[4], r[5], r[6], r[7]
            close_time, close_price = r[8], r[9]
            commission, swap, profit = r[10], r[11], r[12]
        out.append(
            {
                "open_time": r[0],
                "position_id": r[1],
                "symbol": r[2],
                "side": r[3].lower(),
                "comment": comment,
                "volume": volume,
                "open_price": open_price,
                "sl": sl,
                "tp": tp,
                "close_time": close_time,
                "close_price": close_price,
                "commission": commission,
                "swap": swap,
                "profit": profit,
            }
        )
    return out


def parse_deals(rows: list[list[str]]) -> list[dict]:
    """Deals: Time, Deal, Symbol, Type, Direction, Volume, Price, Order,
    Cost, Commission, Fee, Swap, Profit, Balance, Comment (15 cells).
    """
    out = []
    for r in rows:
        if len(r) < 14:
            continue
        if not _is_date(r[0]):
            continue
        out.append(
            {
                "time": r[0],
                "deal_id": r[1],
                "symbol": r[2],
                "type": r[3],
                "direction": r[4],
                "volume": r[5],
                "price": r[6],
                "order_id": r[7],
                "cost": r[8],
                "commission": r[9],
                "fee": r[10],
                "swap": r[11],
                "profit": r[12],
                "balance": r[13],
                "comment": r[14] if len(r) > 14 else "",
            }
        )
    return out


def parse_orders(rows: list[list[str]]) -> list[dict]:
    out = []
    for r in rows:
        if len(r) < 8:
            continue
        if not _is_date(r[0]):
            continue
        out.append(
            {
                "open_time": r[0],
                "order_id": r[1],
                "symbol": r[2],
                "type": r[3],
                "volume": r[4],
                "price": r[5],
                "sl": r[6] if len(r) > 6 else "",
                "tp": r[7] if len(r) > 7 else "",
                "time_done": r[8] if len(r) > 8 else "",
                "state": r[9] if len(r) > 9 else "",
                "comment": r[-1] if r else "",
                "raw": r,
            }
        )
    return out


def filter_from(rows: list[dict], key: str, start: str) -> list[dict]:
    """start like 2026.10.05"""
    return [r for r in rows if (r.get(key) or "")[:10] >= start]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--html", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--from-date", default="2026.10.05")
    args = ap.parse_args()
    html_path = Path(args.html)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    raw = html_path.read_bytes()
    # MT5 Windows exports are typically UTF-16 LE with BOM.
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8", errors="replace")
    h = hashlib.sha256(raw).hexdigest()
    p = TableParser()
    p.feed(text)
    sections = split_sections(p.rows)
    positions = parse_positions(sections.get("Positions", []))
    orders = parse_orders(sections.get("Orders", []))
    deals = parse_deals(sections.get("Deals", []))

    pos_f = filter_from(positions, "open_time", args.from_date)
    # also keep positions closed on/after from-date even if opened earlier? user said only consider data from oct5
    # Strict: open_time >= from_date
    ord_f = filter_from(orders, "open_time", args.from_date)
    deal_f = filter_from(deals, "time", args.from_date)

    def write_csv(path: Path, rows: list[dict]):
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        keys = list(rows[0].keys())
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow({k: r.get(k) for k in keys})

    write_csv(out / "positions_all.csv", positions)
    write_csv(out / "orders_all.csv", orders)
    write_csv(out / "deals_all.csv", deals)
    write_csv(out / "positions_from_cutoff.csv", pos_f)
    write_csv(out / "orders_from_cutoff.csv", ord_f)
    write_csv(out / "deals_from_cutoff.csv", deal_f)

    summary = {
        "source": str(html_path),
        "sha256": h,
        "bytes": len(raw),
        "from_date": args.from_date,
        "section_row_counts": {k: len(v) for k, v in sections.items()},
        "positions_all": len(positions),
        "orders_all": len(orders),
        "deals_all": len(deals),
        "positions_from_cutoff": len(pos_f),
        "orders_from_cutoff": len(ord_f),
        "deals_from_cutoff": len(deal_f),
        "symbols_positions_cutoff": sorted({r["symbol"] for r in pos_f}),
        "open_date_counts_cutoff": Counter(r["open_time"][:10] for r in pos_f).most_common(),
        "side_counts_cutoff": Counter(r["side"] for r in pos_f).most_common(),
        "sample_position": pos_f[0] if pos_f else None,
        "sample_deal": deal_f[0] if deal_f else None,
        "account_line_guess": next(
            (r for r in p.rows if any("ICMarkets" in (c or "") for c in r)), None
        ),
    }
    (out / "PARSE_SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in summary if k != "sample_position" and k != "sample_deal"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
