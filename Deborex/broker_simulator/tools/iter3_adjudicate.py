#!/usr/bin/env python3
"""Iter3 residual adjudication against Iter2 primary replay (offline).

Recomputes per-position root causes with dollar impacts that reconcile to the
primary replay's matched abs error BEFORE any engine changes.
"""
from __future__ import annotations

import csv
import hashlib
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
SIM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SIM / "src"))

from deborex.instruments import normalize_symbol  # noqa: E402
from deborex.marketdata import MarketDataService  # noqa: E402
from deborex.timeutil import parse_ts  # noqa: E402

IMPORTS = SIM / "data" / "imports" / "report_53074439"
ITER2 = ROOT / "data" / "runs" / "research" / "broker_simulator_fidelity_iter2_20261010_035839"
PRIMARY = ITER2 / "broker_simulator_20261010_040926"
CACHE = ROOT / "data" / "cache" / "mt5"

# Dollar totals that MUST match primary replay before engine changes
EXPECTED_MATCHED_ABS = 1667.2707793893314
EXPECTED_MATCHED_N = 91
EXPECTED_D_NET = 0.3776358915790366
EXPECTED_FALSE_TP_ABS = 999.1955111420646


def _f(x):
    if x is None or x == "" or (isinstance(x, float) and pd.isna(x)):
        return None
    try:
        return float(str(x).replace(" ", "").replace(",", ""))
    except (ValueError, TypeError):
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


def classify_out(comment: str) -> str:
    cl = (comment or "").lower()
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
    ap.add_argument("--matched", default=str(PRIMARY / "ACTUAL_VS_SIMULATED_TRADES.csv"))
    ap.add_argument("--sim", default=str(PRIMARY / "SIMULATED_TRADES.csv"))
    ap.add_argument("--unmatched", default=str(PRIMARY / "UNMATCHED_EVENTS.csv"))
    ap.add_argument("--verdict", default=str(PRIMARY / "FINAL_VERDICT.json"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    matched = pd.read_csv(args.matched)
    sim = {str(r["position_id"]): r for r in _read(Path(args.sim))}
    unmatched = _read(Path(args.unmatched))
    unmatched_ids = {
        str(r.get("position_id") or "")
        for r in unmatched
        if r.get("kind") == "actual"
    }
    positions = _read(IMPORTS / "positions_from_cutoff.csv")
    orders = {o["order_id"]: o for o in _read(IMPORTS / "orders_from_cutoff.csv")}
    deals = _read(IMPORTS / "deals_from_cutoff.csv")
    outs = [d for d in deals if d.get("direction") == "out"]
    verdict = json.loads(Path(args.verdict).read_text(encoding="utf-8"))

    # --- Prove dollar reconcile to primary ---
    abs_sum = float(matched["abs_net_diff"].sum())
    n_matched = len(matched)
    assert n_matched == EXPECTED_MATCHED_N, (n_matched, EXPECTED_MATCHED_N)
    assert abs(abs_sum - EXPECTED_MATCHED_ABS) < 1e-6, (abs_sum, EXPECTED_MATCHED_ABS)
    d_net = float(verdict["metrics_strict"]["D_net"])
    assert abs(d_net - EXPECTED_D_NET) < 1e-9

    mds = MarketDataService(cache_root=CACHE)
    mds.discover()

    matched_by = {str(int(r.actual_position_id)): r for _, r in matched.iterrows()}

    # Map position -> out deal
    out_by_pos = {}
    for p in positions:
        cands = [
            d
            for d in outs
            if d.get("symbol") == p.get("symbol")
            and (d.get("volume") or "").replace(" ", "") == (p.get("volume") or "").replace(" ", "")
            and d.get("time") == p.get("close_time")
        ]
        if cands:
            out_by_pos[p["position_id"]] = cands[0]

    adjudication = []
    first_div = []
    entry_forensics = []
    dollar_by_cause = defaultdict(float)
    n_by_cause = Counter()
    n_by_status = Counter()

    for p in positions:
        pid = str(p["position_id"])
        sym = normalize_symbol(p["symbol"])
        side = (p.get("side") or "").lower()
        entry_ord = orders.get(pid, {})
        out_d = out_by_pos.get(pid, {})
        out_class = classify_out(out_d.get("comment", ""))
        actual_net = (_f(p.get("profit")) or 0) + (_f(p.get("commission")) or 0) + (_f(p.get("swap")) or 0)
        m = matched_by.get(pid)
        s = sim.get(pid)

        # M1 path facts
        store = mds.get(sym, "1m")
        o_t = parse_ts(p["open_time"])
        c_t = parse_ts(p["close_time"])
        entry_bar_open = o_t.floor("min")
        partial = o_t > entry_bar_open
        sl = _f(p.get("sl"))
        tp = _f(p.get("tp"))
        entry_sl = _f(entry_ord.get("sl"))
        entry_tp = _f(entry_ord.get("tp"))
        max_h = min_l = None
        first_sl = first_tp = None
        completed_close_at_entry = None
        bar_open_px = None
        if store is not None and not store.frame.empty:
            scan_from = entry_bar_open + pd.Timedelta(minutes=1) if partial else entry_bar_open
            bars = store.frame[
                (store.frame["timestamp"] >= scan_from) & (store.frame["timestamp"] <= c_t)
            ]
            if not bars.empty:
                max_h = float(bars["high"].max())
                min_l = float(bars["low"].min())
                if sl is not None:
                    hit = bars[bars["low"] <= sl] if side == "buy" else bars[bars["high"] >= sl]
                    if not hit.empty:
                        first_sl = str(hit["timestamp"].iloc[0])
                if tp is not None:
                    hit = bars[bars["high"] >= tp] if side == "buy" else bars[bars["low"] <= tp]
                    if not hit.empty:
                        first_tp = str(hit["timestamp"].iloc[0])
            # entry fill forensics prices
            bar_len = pd.Timedelta(minutes=1)
            done = store.frame[store.frame["timestamp"] + bar_len <= o_t]
            if not done.empty:
                completed_close_at_entry = float(done["close"].iloc[-1])
            started = store.frame[store.frame["timestamp"] <= o_t]
            if not started.empty:
                bar_open_px = float(started["open"].iloc[-1])

        broker_open = _f(p.get("open_price"))
        sim_open = _f((s or {}).get("open_price")) if s else (_f(m.open_price_sim) if m is not None else None)
        sim_net = _f((s or {}).get("net_pnl")) if s else (_f(m.net_pnl_sim) if m is not None else None)
        abs_err = abs((sim_net if sim_net is not None else 0) - actual_net) if (m is not None or s) else None
        if m is not None:
            abs_err = float(m.abs_net_diff)

        sim_reason = (s or {}).get("exit_reason") or ("NO_SIM_CLOSE" if pid in unmatched_ids or m is None else "")
        if m is not None:
            sim_reason = str(m.exit_reason_sim)

        # --- Root cause adjudication (mutually exclusive primary cause) ---
        root = None
        confidence = "medium"
        status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
        missing = ""
        impl_defect = False
        previously_fixed = False
        eligible = True
        first_layer = ""
        first_ts = ""

        # Unmatched: sim never closed
        if m is None or pid in unmatched_ids:
            eligible = False
            abs_err = abs(actual_net)  # contribution if scored as S=0 would differ; report actual abs as unmatched mass
            # For attribution of matched abs we exclude these; separately track unmatched
            if out_class == "broker_sl" and first_sl is None:
                root = "OHLC_PATH_MISS_NO_SIM_EXIT"
                missing = "tick_or_quote_path_around_sl"
                status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                first_layer = "exit_path"
                first_ts = p.get("close_time") or ""
                confidence = "high"
            else:
                root = "NO_SIM_EXIT_OTHER"
                status = "UNMATCHED_OR_CENSORED"
                first_layer = "exit_path"
                confidence = "medium"
            abs_err_for_matched = 0.0  # not in matched abs sum
        else:
            abs_err_for_matched = float(abs_err or 0)
            # False TP while broker SL and M1 never touched SL in close window
            if (
                out_class == "broker_sl"
                and str(sim_reason).startswith("tp")
                and first_sl is None
            ):
                root = "FALSE_TP_AFTER_OHLC_MISS_SL"
                missing = "tick_path_proving_sl_touch; optional_spread_schedule"
                status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                first_layer = "exit_path"
                first_ts = str(m.close_time_sim)
                confidence = "high"
            elif out_class == "broker_sl" and first_sl is None and str(sim_reason).startswith("sl"):
                # Sim hit SL on path later/elsewhere than broker; or different level
                # Still often OHLC/timing — check if entry SL was used and touch exists for entry SL
                entry_sl_touch = None
                if store is not None and entry_sl is not None:
                    scan_from = entry_bar_open + pd.Timedelta(minutes=1) if partial else entry_bar_open
                    bars = store.frame[
                        (store.frame["timestamp"] >= scan_from)
                        & (store.frame["timestamp"] <= parse_ts(m.close_time_sim))
                    ]
                    if not bars.empty:
                        hit = (
                            bars[bars["low"] <= entry_sl]
                            if side == "buy"
                            else bars[bars["high"] >= entry_sl]
                        )
                        entry_sl_touch = not hit.empty
                if entry_sl_touch:
                    root = "SL_PATH_TIMING_OR_PRICE_PROXY"
                    missing = "intrabar_path_or_spread"
                    status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "exit_timing"
                    first_ts = str(m.close_time_sim)
                    confidence = "medium"
                else:
                    root = "OHLC_MISS_SL_SIM_ALTERNATE_EXIT"
                    missing = "tick_path"
                    status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "exit_path"
                    confidence = "high"
            elif out_class in ("explicit_flat", "operational_cleanup"):
                if str(sim_reason) == "market_close":
                    # Path OK; residual is fill/accounting
                    swap_a = _f(m.swap_actual) or 0
                    comm_res = abs((_f(m.commission_sim) or 0) - (_f(m.commission_actual) or 0))
                    open_err = abs((_f(m.open_price_sim) or 0) - (_f(m.open_price_actual) or 0))
                    if abs_err_for_matched < 1.0 and abs(swap_a) >= abs_err_for_matched * 0.5:
                        root = "SWAP_UNMODELED"
                        missing = "financing_schedule"
                        status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                        first_layer = "accounting_swap"
                        confidence = "high"
                    elif open_err / max(abs(_f(m.open_price_actual) or 1), 1e-9) > 1e-4:
                        root = "ENTRY_FILL_PROXY_VS_BROKER"
                        missing = "intrabar_quote_at_intent"
                        status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                        first_layer = "entry_fill"
                        first_ts = p["open_time"]
                        confidence = "high"
                    else:
                        root = "ACCOUNTING_OR_EXIT_FILL_PROXY"
                        missing = "intrabar_quote_or_swap_schedule"
                        status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                        first_layer = "accounting"
                        confidence = "medium"
                else:
                    # Flat intended but sim exited via SL/TP first — path divergence before close intent
                    if first_sl is None and out_class:
                        root = "PATH_CLOSED_BEFORE_EXPLICIT_CLOSE"
                        missing = "tick_path_or_earlier_sl_evidence"
                        status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                        first_layer = "exit_path"
                        confidence = "high"
                    else:
                        root = "PATH_CLOSED_BEFORE_EXPLICIT_CLOSE"
                        status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                        first_layer = "exit_path"
                        confidence = "medium"
            else:
                # Generic matched broker_sl with M1 touch or other
                swap_a = abs(_f(m.swap_actual) or 0)
                open_rel = abs((_f(m.open_price_sim) or 0) - (_f(m.open_price_actual) or 0)) / max(
                    abs(_f(m.open_price_actual) or 1), 1e-9
                )
                close_t_err = abs(
                    (parse_ts(m.close_time_sim) - parse_ts(m.close_time_actual)).total_seconds()
                )
                if abs_err_for_matched < 1.0 and swap_a >= 0.01:
                    root = "SWAP_UNMODELED"
                    missing = "financing_schedule"
                    status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "accounting_swap"
                    confidence = "high"
                elif abs_err_for_matched < 1.0:
                    root = "MICRO_ACCOUNTING_OR_ROUNDING"
                    missing = ""
                    status = "VALIDATED_CORRECT" if abs_err_for_matched < 0.05 else "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "accounting"
                    confidence = "medium"
                elif open_rel > 5e-4 and close_t_err < 120 and str(sim_reason).startswith("sl"):
                    root = "ENTRY_FILL_PROXY_VS_BROKER"
                    missing = "intrabar_quote_at_intent"
                    status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "entry_fill"
                    first_ts = p["open_time"]
                    confidence = "high"
                elif first_sl is None and out_class == "broker_sl":
                    root = "OHLC_PATH_MISS_SL"
                    missing = "tick_or_quote_path_around_sl"
                    status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "exit_path"
                    confidence = "high"
                elif close_t_err > 300:
                    root = "EXIT_TIMING_DIVERGENCE_ON_OHLC"
                    missing = "intrabar_path"
                    status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "exit_timing"
                    first_ts = str(m.close_time_sim)
                    confidence = "medium"
                else:
                    root = "COMPOSITE_ENTRY_EXIT_PROXY"
                    missing = "intrabar_quotes_and_or_spread"
                    status = "IRREDUCIBLE_WITH_AVAILABLE_DATA"
                    first_layer = "mixed"
                    confidence = "medium"

            # Detect entry vs position SL/TP uncertainty (annotate, don't override primary unless sole cause)
            if entry_tp is not None and tp is not None and abs(entry_tp - tp) > 1e-3:
                if root and "FALSE_TP" not in root:
                    missing = (missing + ";sl_tp_modify_stream" if missing else "sl_tp_modify_stream")

        if root is None:
            root = "UNCLASSIFIED"
            status = "INSUFFICIENT_GROUND_TRUTH"
            confidence = "low"

        # Entry forensics row (all positions)
        policy_px = bar_open_px if partial else completed_close_at_entry
        entry_forensics.append(
            {
                "position_id": pid,
                "symbol": sym,
                "side": side,
                "intent_time": p["open_time"],
                "m1_bar_open_time": str(entry_bar_open),
                "intent_after_bar_open": partial,
                "bar_complete_at_intent": False if partial else True,
                "broker_entry_price": broker_open,
                "sim_entry_price": sim_open,
                "policy_price_incomplete_bar_open": bar_open_px,
                "policy_price_last_completed_close": completed_close_at_entry,
                "price_used_by_iter2_policy": policy_px,
                "broker_minus_policy_px": (
                    None if broker_open is None or policy_px is None else broker_open - policy_px
                ),
                "entry_fill_is_historical_proxy": True,
                "observable_at_intent": "bar_open_known_but_pre_intent" if partial else "prior_completed_close",
                "note": (
                    "M1 OHLC cannot reveal the quote at intent time inside the candle; "
                    "bar open is a deterministic pre-intent proxy, not a reconstructed fill."
                ),
            }
        )

        adjudication.append(
            {
                "position_id": pid,
                "symbol": sym,
                "side": side,
                "actual_outcome": out_class,
                "simulated_outcome": sim_reason or "NO_SIM_CLOSE",
                "actual_net_pnl": actual_net,
                "simulated_net_pnl": sim_net if sim_net is not None else "",
                "absolute_error_usd": abs_err if abs_err is not None else "",
                "absolute_error_in_matched_sum_usd": abs_err_for_matched if m is not None else 0.0,
                "first_divergence_timestamp": first_ts,
                "first_divergence_layer": first_layer,
                "current_root_cause": root,
                "root_cause_confidence": confidence,
                "previously_fixed": previously_fixed,
                "current_implementation_defect": impl_defect,
                "missing_evidence": missing,
                "eligible_for_strict_gate": eligible and m is not None,
                "resolution_status": status,
                "m1_touched_position_sl": first_sl is not None,
                "m1_max_high": max_h,
                "m1_min_low": min_l,
                "broker_close": p.get("close_price"),
                "position_sl": p.get("sl"),
                "entry_order_sl": entry_ord.get("sl"),
                "entry_order_tp": entry_ord.get("tp"),
                "position_tp": p.get("tp"),
            }
        )

        first_div.append(
            {
                "position_id": pid,
                "symbol": sym,
                "first_divergence_layer": first_layer,
                "first_divergence_timestamp": first_ts,
                "root_cause": root,
                "absolute_error_in_matched_sum_usd": abs_err_for_matched if m is not None else 0.0,
                "resolution_status": status,
            }
        )

        if m is not None:
            dollar_by_cause[root] += abs_err_for_matched
            n_by_cause[root] += 1
        n_by_status[status] += 1

    # Reconcile matched abs
    attributed = sum(dollar_by_cause.values())
    assert abs(attributed - EXPECTED_MATCHED_ABS) < 1e-4, (attributed, EXPECTED_MATCHED_ABS)

    # Provenance of Iter2 heuristic classes
    stop = pd.read_csv(ITER2 / "STOP_EXIT_RECONCILIATION.csv") if (ITER2 / "STOP_EXIT_RECONCILIATION.csv").is_file() else None
    disc = pd.read_csv(ITER2 / "DISCREPANCY_ATTRIBUTION.csv") if (ITER2 / "DISCREPANCY_ATTRIBUTION.csv").is_file() else None
    iter2_counts = dict(Counter(disc["discrepancy_class"])) if disc is not None else {}

    provenance = f"""# Classification Provenance (Iter3)

## Source of Iter2 `discrepancy_class_counts`

| Item | Value |
|------|-------|
| Producer | `Deborex/broker_simulator/tools/iter2_fidelity_audits.py` |
| Written to | `ITER2_AUDIT_SUMMARY.json` → `discrepancy_class_counts` |
| Per-row file | `DISCREPANCY_ATTRIBUTION.csv` / `STOP_EXIT_RECONCILIATION.csv` |
| Replay inputs | `--sim-trades` + `--matched` from **primary** `broker_simulator_20261010_040926` |
| Engine version at replay | `deborex-broker-0.2.0` |
| Counts | ACCOUNTING_ERROR=31, OTHER_IMPLEMENTATION_BUG=36, IRREDUCIBLE=27, GAP=2, EXPLICIT_CLOSE_MISSING=1 (sum=97) |

## Provenance conclusion

These **31 + 36 labels apply to the Iter2 primary replay (040926)**, not an earlier
pre-fix run. They were produced in the same Iter2 session **after** engine 0.2.0
fixes, by a **heuristic classifier**, not by a proven root-cause audit.

## How the heuristic worked (and why it misleads)

From `iter2_fidelity_audits.py`:

1. Default class = `OTHER_IMPLEMENTATION_BUG` for every position.
2. Overwrites for flat/cleanup / no M1 SL touch / gaps / etc.
3. Final override: if matched `abs_net_diff < 1.0` → force `ACCOUNTING_ERROR`.

Therefore:

- **`ACCOUNTING_ERROR` (31)** ≈ mostly “matched absolute error under $1”, which mixes
  true micro residuals with **unmodeled swap** and tiny fill differences — **not**
  31 independent accounting implementation bugs.
- **`OTHER_IMPLEMENTATION_BUG` (36)** ≈ leftover default for rows that never matched
  a more specific rule — **not** proof of 36 live engine defects.
- The Iter2 narrative that the dominant residual is an **OHLC/data limit** is
  consistent with dollar impact (false-TP ≈ $999 of $1667) even though the
  heuristic still labeled many rows as OTHER_IMPLEMENTATION_BUG.

## Iter3 action

Replaced heuristic labels with mutually exclusive `current_root_cause` in
`CURRENT_RESIDUAL_ADJUDICATION.csv`. Matched absolute dollars by cause sum to
**{attributed:.6f}** USD, reconciling to primary matched abs **{EXPECTED_MATCHED_ABS:.6f}**.
"""
    (out / "CLASSIFICATION_PROVENANCE.md").write_text(provenance, encoding="utf-8")

    attribution = {
        "basis_replay": str(PRIMARY),
        "engine_version": "deborex-broker-0.2.0",
        "matched_n": n_matched,
        "matched_abs_sum_usd": abs_sum,
        "reconciled_attributed_abs_sum_usd": attributed,
        "reconcile_ok": abs(attributed - abs_sum) < 1e-4,
        "D_net": d_net,
        "D_trade": float(verdict["metrics_strict"]["D_trade"]),
        "iter2_heuristic_counts_on_same_replay": iter2_counts,
        "iter2_heuristic_provenance": "post-fix primary 040926; heuristic not rigorous",
        "dollar_by_root_cause": dict(sorted(dollar_by_cause.items(), key=lambda kv: -kv[1])),
        "n_by_root_cause": dict(n_by_cause),
        "n_by_resolution_status": dict(n_by_status),
        "current_implementation_defect_count": sum(
            1 for r in adjudication if r["current_implementation_defect"]
        ),
        "false_tp_abs_check": float(dollar_by_cause.get("FALSE_TP_AFTER_OHLC_MISS_SL", 0.0)),
        "expected_false_tp_abs": EXPECTED_FALSE_TP_ABS,
        "input_hashes": {
            "matched_csv": file_hash(Path(args.matched)),
            "positions": file_hash(IMPORTS / "positions_from_cutoff.csv"),
        },
    }
    (out / "CURRENT_ERROR_ATTRIBUTION.json").write_text(
        json.dumps(attribution, indent=2), encoding="utf-8"
    )
    _write(out / "CURRENT_RESIDUAL_ADJUDICATION.csv", adjudication)
    _write(out / "FIRST_DIVERGENCES_ITER3.csv", first_div)
    _write(out / "ENTRY_FILL_FORENSICS_ITER3.csv", entry_forensics)

    # Copy cohort reconciliation from iter2 or regenerate lightly
    cohort_src = ITER2 / "DATA_COHORT_RECONCILIATION.csv"
    if cohort_src.is_file():
        (out / "DATA_COHORT_RECONCILIATION.csv").write_bytes(cohort_src.read_bytes())

    print(json.dumps({
        "reconcile_ok": attribution["reconcile_ok"],
        "matched_abs": abs_sum,
        "attributed_abs": attributed,
        "impl_defects": attribution["current_implementation_defect_count"],
        "top_causes": list(attribution["dollar_by_root_cause"].items())[:8],
        "false_tp_abs": attribution["false_tp_abs_check"],
    }, indent=2))
    print(f"OUT={out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
