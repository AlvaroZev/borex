#!/usr/bin/env python3
"""Iter2 offline audits: price basis, exits, accounting, divergences."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[3]  # borex-main
SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM / "src"))
sys.path.insert(0, str(SIM / "tools"))

from deborex.instruments import get_instrument, normalize_symbol  # noqa: E402
from deborex.marketdata import MarketDataService  # noqa: E402
from deborex.timeutil import parse_ts  # noqa: E402

IMPORTS = SIM / "data" / "imports" / "report_53074439"
CACHE = ROOT / "data" / "cache" / "mt5"


def _f(x):
    if x is None or x == "":
        return None
    try:
        return float(str(x).replace(" ", "").replace(",", ""))
    except ValueError:
        return None


def _read(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    keys = list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) for k in keys})


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def classify_out_comment(c: str) -> str:
    cl = (c or "").lower()
    if cl.startswith("[sl"):
        return "broker_sl"
    if cl.startswith("[tp"):
        return "broker_tp"
    if "borex_flat" in cl:
        return "explicit_flat"
    if "bx_cleanup" in cl:
        return "operational_cleanup"
    return "other"


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--sim-trades", default=None, help="SIMULATED_TRADES.csv from replay")
    ap.add_argument("--matched", default=None, help="ACTUAL_VS_SIMULATED_TRADES.csv")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    positions = _read(IMPORTS / "positions_from_cutoff.csv")
    orders = _read(IMPORTS / "orders_from_cutoff.csv")
    deals = _read(IMPORTS / "deals_from_cutoff.csv")
    orders_by_id = {o["order_id"]: o for o in orders}

    mds = MarketDataService(cache_root=CACHE)
    mds.discover()

    # --- PRICE_BASIS_AUDIT ---
    fill_deltas = []
    for p in positions:
        sym = normalize_symbol(p["symbol"])
        store = mds.get(sym, "1m")
        if store is None:
            continue
        t = parse_ts(p["open_time"])
        # last completed close before/at open
        bar_len = pd.Timedelta(minutes=1)
        done = store.frame[store.frame["timestamp"] + bar_len <= t]
        if done.empty:
            continue
        px = float(done["close"].iloc[-1])
        op = _f(p["open_price"])
        if op is None:
            continue
        fill_deltas.append(
            {
                "position_id": p["position_id"],
                "symbol": sym,
                "side": p["side"],
                "open_time": p["open_time"],
                "broker_open": op,
                "last_completed_m1_close": px,
                "delta": op - px,
                "rel_bps": (op - px) / op * 10000 if op else None,
            }
        )
    # Side-signed: buys should be above bid/mid if paying ask; sells below
    buy_d = [r["delta"] for r in fill_deltas if r["side"] == "buy"]
    sell_d = [r["delta"] for r in fill_deltas if r["side"] == "sell"]
    basis_md = f"""# Price Basis Audit (Iter2)

## Cache

- Root: `{CACHE / "utc_v2"}`
- Labels in MarketDataService / BrokerProfile: **unknown** (not bid/ask/mid)
- No local tick / bid-ask quote history for Oct 2026 ICMarkets demo fills
- Dukascopy bid CSVs under `download/` are a different venue/time and are **not** used as this account's basis

## Method

Compare broker position open prices to the last **completed** M1 close at entry
(bar-open timestamp convention; close observable only at bar end).

## Results (n={len(fill_deltas)})

| Side | n | median(broker - m1_close) | mean |
|------|---|---------------------------|------|
| buy  | {len(buy_d)} | {pd.Series(buy_d).median() if buy_d else "n/a"} | {pd.Series(buy_d).mean() if buy_d else "n/a"} |
| sell | {len(sell_d)} | {pd.Series(sell_d).median() if sell_d else "n/a"} | {pd.Series(sell_d).mean() if sell_d else "n/a"} |

Interpretation: signs are mixed across symbols and magnitudes are often larger than
typical FX spreads for exotics. **Cannot conclusively label utc_v2 as bid, ask, or mid.**

## Policy

- Keep `bar_price_basis=unknown`
- Default spread = 0 (no invented constant spread schedule)
- Sensitivity: optional hypothetical bid/ask+spread runs remain labeled hypothetical
- Engine applies explicit trigger-side transform only when spread>0 or basis is set
"""
    (out / "PRICE_BASIS_AUDIT.md").write_text(basis_md, encoding="utf-8")
    _write(out / "ENTRY_TIMESTAMP_AUDIT.csv", fill_deltas)

    # --- STOP_EXIT / PRICE_SIDE / PARTIAL / FIRST_DIVERGENCE ---
    outs = [d for d in deals if d.get("direction") == "out"]
    out_by_pos = {}
    for p in positions:
        matches = [
            d
            for d in outs
            if d.get("symbol") == p.get("symbol")
            and (d.get("volume") or "").replace(" ", "") == (p.get("volume") or "").replace(" ", "")
            and d.get("time") == p.get("close_time")
        ]
        if matches:
            out_by_pos[p["position_id"]] = matches[0]

    stop_rows = []
    side_rows = []
    partial_rows = []
    first_div = []
    attribution = []

    sim_by_id = {}
    if args.sim_trades and Path(args.sim_trades).is_file():
        for r in _read(Path(args.sim_trades)):
            sim_by_id[str(r["position_id"])] = r
    matched_by_id = {}
    if args.matched and Path(args.matched).is_file():
        for r in _read(Path(args.matched)):
            matched_by_id[str(r["actual_position_id"])] = r

    for p in positions:
        pid = p["position_id"]
        sym = normalize_symbol(p["symbol"])
        side = (p.get("side") or "").lower()
        entry_ord = orders_by_id.get(pid, {})
        out_d = out_by_pos.get(pid, {})
        out_class = classify_out_comment(out_d.get("comment", ""))
        store = mds.get(sym, "1m")
        sl = _f(p.get("sl"))
        tp = _f(p.get("tp"))
        entry_sl = _f(entry_ord.get("sl"))
        entry_tp = _f(entry_ord.get("tp"))
        o_t = parse_ts(p["open_time"])
        c_t = parse_ts(p["close_time"])
        entry_bar_open = o_t.floor("min")
        partial = o_t > entry_bar_open
        partial_rows.append(
            {
                "position_id": pid,
                "symbol": sym,
                "open_time": p["open_time"],
                "entry_bar_open": str(entry_bar_open),
                "partial_entry_bar": partial,
                "policy": "skip_partial_entry_bar_if_true",
            }
        )

        max_h = min_l = None
        first_sl = first_tp = None
        gap = False
        if store is not None:
            scan_from = entry_bar_open + pd.Timedelta(minutes=1) if partial else entry_bar_open
            bars = store.frame[
                (store.frame["timestamp"] >= scan_from) & (store.frame["timestamp"] <= c_t)
            ]
            if bars.empty:
                gap = True
            else:
                max_h = float(bars["high"].max())
                min_l = float(bars["low"].min())
                # detect gaps > 2 minutes
                ts = bars["timestamp"].sort_values()
                if len(ts) >= 2:
                    deltas = ts.diff().dt.total_seconds().fillna(60)
                    gap = bool((deltas > 120).any())
                if sl is not None:
                    if side == "buy":
                        hit = bars[bars["low"] <= sl]
                    else:
                        hit = bars[bars["high"] >= sl]
                    if not hit.empty:
                        first_sl = str(hit["timestamp"].iloc[0])
                if tp is not None:
                    if side == "buy":
                        hit = bars[bars["high"] >= tp]
                    else:
                        hit = bars[bars["low"] <= tp]
                    if not hit.empty:
                        first_tp = str(hit["timestamp"].iloc[0])

        dist_sl = None
        if sl is not None and max_h is not None and min_l is not None:
            dist_sl = (min_l - sl) if side == "buy" else (sl - max_h)

        sim = sim_by_id.get(pid)
        m = matched_by_id.get(pid)
        sim_reason = (sim or {}).get("exit_reason", "NO_SIM_CLOSE")
        beyond_sl = False
        cp = _f(p.get("close_price"))
        if sl is not None and cp is not None:
            beyond_sl = (side == "sell" and cp > sl) or (side == "buy" and cp < sl)

        # Classification
        cls = "OTHER_IMPLEMENTATION_BUG"
        if out_class in ("explicit_flat", "operational_cleanup"):
            if sim_reason in ("market_close",) or (
                sim and abs(parse_ts(sim["close_time"]) - c_t).total_seconds() < 120
            ):
                cls = "EXPLICIT_CLOSE_EVENT_MISSING" if sim_reason == "NO_SIM_CLOSE" else "ACCOUNTING_ERROR"
            elif sim_reason == "NO_SIM_CLOSE":
                cls = "EXPLICIT_CLOSE_EVENT_MISSING"
            else:
                cls = "EXPLICIT_CLOSE_EVENT_MISSING" if sim_reason not in ("market_close",) else "ACCOUNTING_ERROR"
        if entry_sl is not None and sl is not None and abs(entry_sl - sl) > 1e-4:
            # modification uncertainty present
            pass
        if first_sl is None and out_class == "broker_sl":
            cls = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
        if first_tp and out_class == "broker_sl" and sim_reason.startswith("tp"):
            cls = "SL_TP_MODIFICATION_MISSING" if abs((entry_tp or 0) - (tp or 0)) > 1e-4 else "IRREDUCIBLE_WITH_AVAILABLE_DATA"
        if store is None:
            cls = "MISSING_MARKET_DATA"
        if gap and out_class == "broker_sl" and first_sl is None:
            cls = "GAP_OR_EXECUTION_SLIPPAGE"
        if beyond_sl and first_sl is None:
            cls = "IRREDUCIBLE_WITH_AVAILABLE_DATA"

        # refine using matched abs error
        abs_diff = _f((m or {}).get("abs_net_diff")) if m else None
        if m and abs_diff is not None and abs_diff < 1.0 and cls.startswith("IRREDUCIBLE"):
            cls = "ACCOUNTING_ERROR"  # tiny residual likely commission/swap
        if m and abs_diff is not None and abs_diff < 1.0:
            cls = "ACCOUNTING_ERROR"

        stop_rows.append(
            {
                "position_id": pid,
                "symbol": sym,
                "side": side,
                "open_time": p["open_time"],
                "close_time": p["close_time"],
                "broker_open": p.get("open_price"),
                "broker_close": p.get("close_price"),
                "position_sl": p.get("sl"),
                "position_tp": p.get("tp"),
                "entry_order_sl": entry_ord.get("sl"),
                "entry_order_tp": entry_ord.get("tp"),
                "sltp_entry_vs_position_diff": (
                    abs((entry_sl or 0) - (sl or 0)) + abs((entry_tp or 0) - (tp or 0))
                    if entry_ord
                    else None
                ),
                "out_deal_comment": out_d.get("comment"),
                "out_class": out_class,
                "m1_max_high": max_h,
                "m1_min_low": min_l,
                "dist_extrema_to_position_sl": dist_sl,
                "first_m1_touch_position_sl": first_sl,
                "first_m1_touch_position_tp": first_tp,
                "m1_gap_gt_2m": gap,
                "close_beyond_sl": beyond_sl,
                "sim_exit_reason": sim_reason,
                "sim_close_time": (sim or {}).get("close_time"),
                "sim_close_price": (sim or {}).get("close_price"),
                "abs_net_diff": abs_diff,
                "discrepancy_class": cls,
            }
        )
        side_rows.append(
            {
                "position_id": pid,
                "symbol": sym,
                "side": side,
                "bar_price_basis": "unknown",
                "exit_trigger_side": "bid" if side == "buy" else "ask",
                "spread_modeled": 0.0,
                "would_bid_high_reach_sell_sl": (
                    None
                    if max_h is None or sl is None or side != "sell"
                    else max_h >= sl
                ),
                "note": "Without evidenced spread, ask-side reach cannot be proven from OHLC alone",
            }
        )
        # first divergence summary
        if m:
            open_px_err = abs((_f(m.get("open_price_sim")) or 0) - (_f(m.get("open_price_actual")) or 0))
            close_t_err = abs(
                (parse_ts(m["close_time_sim"]) - parse_ts(m["close_time_actual"])).total_seconds()
            )
            if open_px_err > 1e-4:
                div = "ENTRY_FILL_PRICE"
            elif (m.get("exit_reason_sim") or "") != out_class.replace("broker_", "").replace("explicit_flat", "market_close"):
                div = "EXIT_REASON"
            elif close_t_err > 60:
                div = "EXIT_TIME"
            else:
                div = "ACCOUNTING_OR_PATH_PRICE"
            first_div.append(
                {
                    "position_id": pid,
                    "symbol": sym,
                    "first_divergence": div,
                    "open_price_err": open_px_err,
                    "close_time_err_sec": close_t_err,
                    "exit_reason_sim": m.get("exit_reason_sim"),
                    "out_class": out_class,
                    "abs_net_diff": abs_diff,
                    "discrepancy_class": cls,
                }
            )
        else:
            first_div.append(
                {
                    "position_id": pid,
                    "symbol": sym,
                    "first_divergence": "NO_SIM_MATCH",
                    "open_price_err": None,
                    "close_time_err_sec": None,
                    "exit_reason_sim": sim_reason,
                    "out_class": out_class,
                    "abs_net_diff": None,
                    "discrepancy_class": cls if sim else "EXPLICIT_CLOSE_EVENT_MISSING"
                    if out_class in ("explicit_flat", "operational_cleanup")
                    else "IRREDUCIBLE_WITH_AVAILABLE_DATA",
                }
            )
        attribution.append(
            {
                "position_id": pid,
                "symbol": sym,
                "abs_net_diff": abs_diff,
                "discrepancy_class": first_div[-1]["discrepancy_class"],
                "out_class": out_class,
                "sim_exit_reason": sim_reason,
            }
        )

    _write(out / "STOP_EXIT_RECONCILIATION.csv", stop_rows)
    _write(out / "PRICE_SIDE_TRIGGER_AUDIT.csv", side_rows)
    _write(out / "PARTIAL_ENTRY_BAR_AUDIT.csv", partial_rows)
    _write(out / "FIRST_DIVERGENCES.csv", first_div)
    _write(out / "DISCREPANCY_ATTRIBUTION.csv", attribution)

    # --- ACCOUNTING ---
    comm_rows = []
    swap_rows = []
    fx_rows = []
    acct_rows = []
    bal_rows = []
    # Commission evidence from deals
    rates = []
    for d in deals:
        if d.get("direction") not in ("in", "out"):
            continue
        vol = _f(d.get("volume"))
        comm = _f(d.get("commission"))
        if vol and vol > 0 and comm is not None:
            rates.append(abs(comm) / vol)
            comm_rows.append(
                {
                    "deal_id": d["deal_id"],
                    "direction": d["direction"],
                    "symbol": d.get("symbol"),
                    "volume": vol,
                    "commission": comm,
                    "usd_per_lot": abs(comm) / vol,
                }
            )
    med_rate = float(pd.Series(rates).median()) if rates else None

    for p in positions:
        pid = p["position_id"]
        sym = normalize_symbol(p["symbol"])
        spec = get_instrument(sym)
        vol = _f(p["volume"]) or 0
        side = p["side"]
        entry = _f(p["open_price"])
        exit_ = _f(p["close_price"])
        profit = _f(p["profit"]) or 0
        comm = _f(p["commission"]) or 0
        swap = _f(p["swap"]) or 0
        # Gross in quote then USD using exit conversion (same as engine)
        if entry is not None and exit_ is not None:
            diff = (exit_ - entry) if side == "buy" else (entry - exit_)
            pnl_quote = diff * spec.contract_size * vol
            if spec.quote == "USD":
                gross_usd = pnl_quote
            elif spec.base == "USD" and exit_:
                gross_usd = pnl_quote / exit_
            else:
                usd_q = mds.get(f"USD{spec.quote}", "1m")
                if usd_q is not None:
                    t = parse_ts(p["close_time"])
                    sub = usd_q.frame[usd_q.frame["timestamp"] <= t]
                    rate = float(sub["close"].iloc[-1]) if not sub.empty else None
                    gross_usd = pnl_quote / rate if rate else None
                else:
                    gross_usd = None
        else:
            pnl_quote = gross_usd = None
        fx_rows.append(
            {
                "position_id": pid,
                "symbol": sym,
                "base": spec.base,
                "quote": spec.quote,
                "pnl_quote": pnl_quote,
                "gross_usd_recomputed": gross_usd,
                "broker_profit_field": profit,
                "profit_minus_gross": (None if gross_usd is None else profit - gross_usd),
            }
        )
        acct_rows.append(
            {
                "position_id": pid,
                "symbol": sym,
                "broker_profit": profit,
                "broker_commission": comm,
                "broker_swap": swap,
                "broker_net": profit + comm + swap,
                "expected_commission_at_median_rate": -round(2 * (med_rate or 3.5) * vol, 2),
                "commission_residual_vs_3_5": comm - (-round(2 * 3.5 * vol, 2)),
            }
        )
        swap_rows.append(
            {
                "position_id": pid,
                "symbol": sym,
                "side": side,
                "swap": swap,
                "open_time": p["open_time"],
                "close_time": p["close_time"],
                "nights_utc": int(
                    (parse_ts(p["close_time"]).normalize() - parse_ts(p["open_time"]).normalize()).days
                ),
            }
        )

    # Balance roll-forward from deals
    bal = None
    for d in sorted(deals, key=lambda x: x["time"]):
        profit = _f(d.get("profit")) or 0
        comm = _f(d.get("commission")) or 0
        fee = _f(d.get("fee")) or 0
        swap = _f(d.get("swap")) or 0
        reported = _f(d.get("balance"))
        delta = profit + comm + fee + swap
        if bal is None:
            # first row may be balance deposit
            bal = (reported or 0) - delta if reported is not None else delta
        bal_expected = (bal or 0) + delta
        bal_rows.append(
            {
                "time": d["time"],
                "deal_id": d["deal_id"],
                "type": d.get("type"),
                "delta": delta,
                "balance_reported": reported,
                "balance_expected_roll": round(bal_expected, 2),
                "roll_error": None if reported is None else round(reported - bal_expected, 2),
            }
        )
        if reported is not None:
            bal = reported
        else:
            bal = bal_expected

    _write(out / "COMMISSION_AUDIT.csv", comm_rows)
    _write(out / "SWAP_AUDIT.csv", swap_rows)
    _write(out / "CURRENCY_CONVERSION_AUDIT.csv", fx_rows)
    _write(out / "ACCOUNTING_RECONCILIATION.csv", acct_rows)
    _write(out / "ACCOUNT_BALANCE_ROLL_FORWARD.csv", bal_rows)

    summary = {
        "commission_median_usd_per_lot_per_side": med_rate,
        "commission_model": 3.5,
        "swap_nonzero_positions": sum(1 for r in swap_rows if (r["swap"] or 0) != 0),
        "discrepancy_class_counts": dict(Counter(r["discrepancy_class"] for r in attribution)),
        "out_class_counts": dict(Counter(r["out_class"] for r in stop_rows)),
        "partial_entry_bars": sum(1 for r in partial_rows if r["partial_entry_bar"]),
        "m1_never_touches_position_sl_but_broker_sl_comment": sum(
            1
            for r in stop_rows
            if r["out_class"] == "broker_sl" and r["first_m1_touch_position_sl"] is None
        ),
        "input_hashes": {
            "positions_from_cutoff": file_hash(IMPORTS / "positions_from_cutoff.csv"),
            "orders_from_cutoff": file_hash(IMPORTS / "orders_from_cutoff.csv"),
            "deals_from_cutoff": file_hash(IMPORTS / "deals_from_cutoff.csv"),
        },
    }
    (out / "ITER2_AUDIT_SUMMARY.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"OUT={out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
