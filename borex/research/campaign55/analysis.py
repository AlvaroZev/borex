"""Post-baseline aggregation: comparison, selection, relationships, combinations, reports.

All PnL figures remain MODELLED unless MEASURED costs exist. Deborex is not ground truth.
"""
from __future__ import annotations

import csv
import itertools
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

from borex.research.campaign55.checkpoint import atomic_write_json, sha256_file
from borex.research.campaign55.inventory import STRATEGIES
from borex.research.campaign55.stages import eligible_strategies, blocked_strategies, universe_symbols


OOS = "2026-09-01T00:00:00Z"
MIN_TRADES_PROMISING = 200
MAX_DD_FRAC_HARD = 0.35  # of starting equity 100k — hard defer if worse on modelled curve
START_EQUITY = 100_000.0


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _inv_by_id() -> dict[str, dict]:
    return {s["strategy_id"]: s for s in STRATEGIES}


def load_baseline_summary(run_dir: Path, strategy_id: str, mode: str) -> Optional[dict]:
    p = run_dir / "strategy_results" / strategy_id / f"baseline_{mode}" / "summary.json"
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def load_trades(run_dir: Path, strategy_id: str, mode: str = "normal") -> list[dict]:
    p = run_dir / "strategy_results" / strategy_id / f"baseline_{mode}" / "trades.jsonl"
    if not p.exists():
        return []
    out = []
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            out.append(json.loads(line))
    return out


def equity_curve_from_trades(trades: list[dict], start: float = START_EQUITY) -> pd.Series:
    if not trades:
        return pd.Series(dtype=float)
    rows = sorted(trades, key=lambda t: t["close_time"])
    eq = start
    idx = []
    vals = []
    for t in rows:
        eq += float(t["net_pnl_usd"])
        idx.append(pd.Timestamp(t["close_time"]))
        vals.append(eq)
    s = pd.Series(vals, index=pd.DatetimeIndex(idx, tz="UTC"))
    # daily last
    return s.resample("1D").last().ffill()


def max_drawdown_frac(eq: pd.Series) -> float:
    if eq.empty:
        return 0.0
    peak = eq.cummax()
    dd = (eq - peak) / peak.replace(0, np.nan)
    return float(abs(dd.min())) if len(dd) else 0.0


def aggregate_full_universe_validation(run_dir: Path, repo_root: Path) -> dict[str, Any]:
    """Build full_universe_signal_validation.csv/json + report from artifacts + DB-ish folders."""
    base = run_dir / "full_universe_signal_validation"
    pilot = run_dir / "signal_validation"
    symbols = universe_symbols(repo_root)
    rows = []
    for s in eligible_strategies():
        sid = s["strategy_id"]
        sdir = base / sid
        for sym in symbols:
            meta_p = sdir / sym / "validation.json"
            sig_p = sdir / sym / "signals.jsonl"
            source = "full_universe"
            # Pilot three-symbol jobs were not duplicated under full_universe (idempotent skip)
            if not meta_p.exists() and not sig_p.exists():
                alt_meta = pilot / sid / sym / "validation.json"
                alt_sig = pilot / sid / sym / "signals.jsonl"
                if alt_meta.exists() or alt_sig.exists():
                    meta_p, sig_p, source = alt_meta, alt_sig, "pilot_merged"
            n_sig = 0
            if sig_p.exists():
                with sig_p.open(encoding="utf-8") as fh:
                    n_sig = sum(1 for line in fh if line.strip())
            meta = {}
            if meta_p.exists():
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
            classification = meta.get("classification") or meta.get("verdict") or (
                "PASS" if meta_p.exists() else ("INSUFFICIENT_DATA" if not (sdir.exists() or (pilot / sid).exists()) else "UNKNOWN")
            )
            meta = {**meta, "source": source}
            rows.append({
                "strategy_id": sid,
                "symbol": sym,
                "classification": classification,
                "n_signals": meta.get("n_signals", n_sig),
                "determinism_ok": meta.get("determinism_ok"),
                "lookahead_ok": meta.get("lookahead_ok"),
                "duplicate_signals": meta.get("duplicate_signals"),
                "notes": meta.get("notes") or meta.get("reason") or "",
                "family": s.get("family"),
                "readiness": s.get("readiness"),
            })
    for s in blocked_strategies():
        rows.append({
            "strategy_id": s["strategy_id"],
            "symbol": "NA",
            "classification": "BLOCKED_DATA_REQUIREMENT",
            "n_signals": 0,
            "determinism_ok": None,
            "lookahead_ok": None,
            "duplicate_signals": None,
            "notes": s.get("missing") or "",
            "family": s.get("family"),
            "readiness": s.get("readiness"),
        })

    out_csv = run_dir / "full_universe_signal_validation.csv"
    out_json = run_dir / "full_universe_signal_validation.json"
    fields = list(rows[0].keys()) if rows else ["strategy_id", "symbol", "classification"]
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    atomic_write_json(out_json, {"generated_utc": _utcnow(), "n_rows": len(rows), "rows": rows})

    # per-strategy rollup
    by_s: dict[str, dict] = defaultdict(lambda: {"PASS": 0, "FAIL": 0, "other": 0, "signals": 0, "symbols": 0})
    for r in rows:
        if r["symbol"] == "NA":
            continue
        by_s[r["strategy_id"]]["symbols"] += 1
        by_s[r["strategy_id"]]["signals"] += int(r.get("n_signals") or 0)
        c = (r.get("classification") or "").upper()
        if c.startswith("PASS"):
            by_s[r["strategy_id"]]["PASS"] += 1
        elif c.startswith("FAIL"):
            by_s[r["strategy_id"]]["FAIL"] += 1
        else:
            by_s[r["strategy_id"]]["other"] += 1

    zero = [sid for sid, d in by_s.items() if d["signals"] == 0]
    high = sorted(by_s.items(), key=lambda kv: -kv[1]["signals"])[:15]

    report = run_dir / "reports" / "FULL_UNIVERSE_VALIDATION_REPORT.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# FULL_UNIVERSE_VALIDATION_REPORT\n\n",
        f"Generated: `{_utcnow()}`\n\n",
        f"- Universe symbols: **{len(symbols)}**\n",
        f"- Eligible strategies: **{len(eligible_strategies())}**\n",
        f"- Validation rows: **{len(rows)}**\n",
        f"- Zero-signal strategies (full universe aggregate): **{len(zero)}** — `{', '.join(zero)}`\n\n",
        "## Top signal counts\n\n",
        "| strategy_id | n_signals | pass_syms | fail_syms |\n|---|---:|---:|---:|\n",
    ]
    for sid, d in high:
        lines.append(f"| `{sid}` | {d['signals']} | {d['PASS']} | {d['FAIL']} |\n")
    lines.append(
        "\n## Notes\n\n"
        "- Pilot three-symbol results remain under `signal_validation/`.\n"
        "- Zero signals ≠ automatic FAIL; economic stage marks `INSUFFICIENT_SAMPLE`.\n"
        "- September 2026 remains locked OOS.\n"
    )
    report.write_text("".join(lines), encoding="utf-8")
    # also copy-named artifact
    (run_dir / "full_universe_validation_report.md").write_text("".join(lines), encoding="utf-8")
    return {"n_rows": len(rows), "zero_signal_strategies": zero, "report": str(report)}


def run_baseline_comparison(run_dir: Path) -> dict[str, Any]:
    rows = []
    for s in eligible_strategies():
        sid = s["strategy_id"]
        n = load_baseline_summary(run_dir, sid, "normal") or {}
        st = load_baseline_summary(run_dir, sid, "stressed") or {}
        trades = load_trades(run_dir, sid, "normal")
        eq = equity_curve_from_trades(trades)
        mdd = max_drawdown_frac(eq)
        rows.append({
            "strategy_id": sid,
            "family": s.get("family"),
            "readiness": s.get("readiness"),
            "overlaps": "|".join(s.get("overlaps") or []) if isinstance(s.get("overlaps"), list) else "",
            "n_closed_trades_normal": n.get("n_closed_trades"),
            "GROSS_PNL_normal": n.get("GROSS_PNL"),
            "MODELLED_NET_PNL_normal": n.get("MODELLED_NET_PNL"),
            "MEASURED_COST_NET_PNL_normal": n.get("MEASURED_COST_NET_PNL"),
            "profit_factor_normal": n.get("profit_factor"),
            "win_rate_normal": n.get("win_rate"),
            "mean_price_R_normal": n.get("mean_price_R"),
            "max_drawdown_frac_modelled": mdd,
            "MODELLED_NET_PNL_stressed": st.get("MODELLED_NET_PNL"),
            "STRESSED_MODELLED_NET_PNL": st.get("STRESSED_MODELLED_NET_PNL"),
            "n_closed_trades_stressed": st.get("n_closed_trades"),
            "execution_fidelity": n.get("execution_fidelity") or "BAR_ONLY_CAUSAL_NOT_GROUND_TRUTH",
            "decision_hint": n.get("decision"),
        })

    out_csv = run_dir / "reports" / "baseline_comparison.csv"
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    fields = list(rows[0].keys()) if rows else ["strategy_id"]
    with out_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    atomic_write_json(run_dir / "reports" / "baseline_comparison.json", {
        "generated_utc": _utcnow(),
        "caveat": "MODELLED_NET_PNL; spread/slippage/swap unmeasured; Deborex not ground truth",
        "rows": rows,
    })

    pos = [r for r in rows if (r.get("MODELLED_NET_PNL_normal") or 0) > 0 and (r.get("n_closed_trades_normal") or 0) > 0]
    neg = [r for r in rows if (r.get("MODELLED_NET_PNL_normal") or 0) < 0]
    zero = [r for r in rows if not r.get("n_closed_trades_normal")]
    lines = [
        "# BASELINE_ECONOMIC_REPORT\n\n",
        f"Generated: `{_utcnow()}`\n\n",
        "## Critical caveats\n\n",
        "- Labels: `GROSS_PNL`, `MODELLED_NET_PNL`, `MEASURED_COST_NET_PNL` (null), `STRESSED_MODELLED_NET_PNL`.\n",
        "- Spread/slippage/swap **unmeasured** (0 in profile). Commission modelled at $3.50/lot/side.\n",
        "- Engine: Deborex BAR_ONLY_CAUSAL — **not ground truth**.\n",
        "- OOS lock: data at/after `2026-09-01T00:00:00Z` not consumed.\n",
        "- Positive MODELLED_NET_PNL is **not** verified executable broker profit.\n\n",
        f"## Summary counts\n\n- Eligible with baseline: {len(rows)}\n",
        f"- Positive MODELLED_NET_PNL: {len(pos)}\n",
        f"- Negative MODELLED_NET_PNL: {len(neg)}\n",
        f"- Zero/no trades: {len(zero)}\n\n",
        "## Positive modelled (ranked)\n\n",
        "| strategy_id | MODELLED_NET_PNL | trades | PF | MDD_frac | stressed_net |\n|---|---:|---:|---:|---:|---:|\n",
    ]
    for r in sorted(pos, key=lambda x: -(x.get("MODELLED_NET_PNL_normal") or 0)):
        lines.append(
            f"| `{r['strategy_id']}` | {r.get('MODELLED_NET_PNL_normal')} | {r.get('n_closed_trades_normal')} | "
            f"{r.get('profit_factor_normal')} | {r.get('max_drawdown_frac_modelled'):.4f} | "
            f"{r.get('STRESSED_MODELLED_NET_PNL')} |\n"
        )
    lines.append("\n## Zero-trade / insufficient sample\n\n")
    for r in zero:
        lines.append(f"- `{r['strategy_id']}`\n")
    report = run_dir / "reports" / "BASELINE_ECONOMIC_REPORT.md"
    report.write_text("".join(lines), encoding="utf-8")
    return {"n": len(rows), "positive": len(pos), "negative": len(neg), "zero": len(zero)}


def run_robustness_summary(run_dir: Path) -> dict[str, Any]:
    """Documented robustness gates using normal vs stressed + cost sensitivity notes."""
    rows = []
    for s in eligible_strategies():
        sid = s["strategy_id"]
        n = load_baseline_summary(run_dir, sid, "normal") or {}
        st = load_baseline_summary(run_dir, sid, "stressed") or {}
        net_n = n.get("MODELLED_NET_PNL")
        net_s = st.get("STRESSED_MODELLED_NET_PNL")
        survives = None
        if net_n is not None and net_s is not None and (n.get("n_closed_trades") or 0) > 0:
            survives = (net_n > 0) and (net_s > 0)
        rows.append({
            "strategy_id": sid,
            "MODELLED_NET_PNL_normal": net_n,
            "STRESSED_MODELLED_NET_PNL": net_s,
            "sign_stable_positive": survives,
            "cost_sensitivity_note": "stressed adds financing_mult=2 (if swap nonzero) + posthoc extra round-turn commission; spread stress unsupported on BAR_ONLY",
        })
    out = run_dir / "robustness"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "normal_vs_stressed.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["strategy_id"])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    atomic_write_json(out / "robustness_summary.json", {"generated_utc": _utcnow(), "rows": rows})
    md = run_dir / "reports" / "ROBUSTNESS_NOTES.md"
    md.write_text(
        "# ROBUSTNESS\n\n"
        "- Walk-forward / bootstrap CIs: deferred as optional deep dive; independent-trade assumptions weak under FX serial dependence.\n"
        "- Primary gate here: sign of MODELLED_NET_PNL under normal vs STRESSED_MODELLED_NET_PNL.\n"
        "- BAR_ONLY cannot apply engine spread/slippage stress; post-hoc friction is illustrative only.\n",
        encoding="utf-8",
    )
    return {"n": len(rows), "sign_stable_positive": sum(1 for r in rows if r["sign_stable_positive"])}


def classify_candidate(run_dir: Path, s: dict, n: dict, st: dict, mdd: float) -> str:
    sid = s["strategy_id"]
    if s["readiness"] == "BLOCKED_DATA_REQUIREMENT":
        return "BLOCKED_DATA_REQUIREMENT"
    if n.get("decision") == "INSUFFICIENT_SAMPLE" or not n.get("n_closed_trades"):
        return "INSUFFICIENT_SAMPLE"
    net = n.get("MODELLED_NET_PNL")
    if net is None:
        return "EXECUTION_FIDELITY_UNRESOLVED"
    if net < 0:
        return "NEGATIVE_EDGE"
    if (n.get("n_closed_trades") or 0) < MIN_TRADES_PROMISING:
        return "INSUFFICIENT_SAMPLE"
    if mdd > MAX_DD_FRAC_HARD:
        return "PROMISING_BUT_UNCONFIRMED"
    stressed = st.get("STRESSED_MODELLED_NET_PNL")
    if stressed is not None and stressed <= 0:
        return "PROMISING_BUT_UNCONFIRMED"
    # Positive modelled with trades — still unconfirmed executable
    if s["readiness"] == "DUPLICATE_OR_OVERLAPPING_HYPOTHESIS":
        return "PROMISING_BUT_UNCONFIRMED"
    return "PROMISING_BUT_UNCONFIRMED"  # never PROMISING=verified; require explicit label honesty


def run_candidate_selection(run_dir: Path) -> dict[str, Any]:
    inv = _inv_by_id()
    rows = []
    for s in eligible_strategies() + blocked_strategies():
        sid = s["strategy_id"]
        n = load_baseline_summary(run_dir, sid, "normal") or {}
        st = load_baseline_summary(run_dir, sid, "stressed") or {}
        trades = load_trades(run_dir, sid, "normal")
        mdd = max_drawdown_frac(equity_curve_from_trades(trades))
        label = classify_candidate(run_dir, s, n, st, mdd)
        # Hard: no strategy gets PROMISING (verified) while costs unmeasured
        if label.startswith("PROMISING") and n.get("MEASURED_COST_NET_PNL") is None:
            label = "PROMISING_BUT_UNCONFIRMED"
        rows.append({
            "strategy_id": sid,
            "family": s.get("family"),
            "readiness": s.get("readiness"),
            "selection_label": label,
            "MODELLED_NET_PNL": n.get("MODELLED_NET_PNL"),
            "STRESSED_MODELLED_NET_PNL": st.get("STRESSED_MODELLED_NET_PNL"),
            "n_closed_trades": n.get("n_closed_trades"),
            "profit_factor": n.get("profit_factor"),
            "max_drawdown_frac_modelled": mdd,
            "MEASURED_COST_NET_PNL": n.get("MEASURED_COST_NET_PNL"),
            "execution_fidelity": "BAR_ONLY_CAUSAL_NOT_GROUND_TRUTH",
        })

    out = run_dir / "candidate_selection"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "scorecard.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        for r in rows:
            w.writerow(r)
    atomic_write_json(out / "scorecard.json", {"generated_utc": _utcnow(), "rows": rows})

    prom = [r for r in rows if r["selection_label"] in ("PROMISING", "PROMISING_BUT_UNCONFIRMED")
            and (r.get("MODELLED_NET_PNL") or 0) > 0]
    lines = [
        "# STRATEGY_SELECTION_REPORT\n\n",
        f"Generated: `{_utcnow()}`\n\n",
        "## Methodology\n\n",
        "1. Hard validity: blocked macro strategies stay `BLOCKED_DATA_REQUIREMENT`.\n",
        "2. Zero trades → `INSUFFICIENT_SAMPLE` (not auto FAIL).\n",
        "3. Negative MODELLED_NET_PNL → `NEGATIVE_EDGE`.\n",
        "4. Positive modelled with adequate trades → `PROMISING_BUT_UNCONFIRMED` "
        "(never verified-executable while spread/slippage/swap unmeasured).\n",
        "5. Duplicate/overlap hypotheses are not independent diversification.\n",
        "6. Ranking uses MODELLED_NET_PNL, PF, MDD, stressed survival — **not** final account balance optimization.\n\n",
        f"## Candidates considered for combinations ({len(prom)})\n\n",
        "| strategy_id | label | MODELLED_NET_PNL | trades | PF | MDD |\n|---|---|---:|---:|---:|---:|\n",
    ]
    for r in sorted(prom, key=lambda x: -(x.get("MODELLED_NET_PNL") or 0)):
        lines.append(
            f"| `{r['strategy_id']}` | {r['selection_label']} | {r.get('MODELLED_NET_PNL')} | "
            f"{r.get('n_closed_trades')} | {r.get('profit_factor')} | {r.get('max_drawdown_frac_modelled'):.4f} |\n"
        )
    lines.append("\n## Label counts\n\n")
    from collections import Counter
    for k, v in sorted(Counter(r["selection_label"] for r in rows).items()):
        lines.append(f"- `{k}`: {v}\n")
    (run_dir / "reports" / "STRATEGY_SELECTION_REPORT.md").write_text("".join(lines), encoding="utf-8")
    return {"n": len(rows), "combination_pool": [r["strategy_id"] for r in prom]}


def run_relationship_analysis(run_dir: Path) -> dict[str, Any]:
    inv = _inv_by_id()
    # Daily return correlations among strategies with trades
    curves = {}
    for s in eligible_strategies():
        trades = load_trades(run_dir, s["strategy_id"], "normal")
        if len(trades) < 30:
            continue
        eq = equity_curve_from_trades(trades)
        if len(eq) < 10:
            continue
        rets = eq.pct_change().dropna()
        curves[s["strategy_id"]] = rets

    ids = sorted(curves.keys())
    corr = pd.DataFrame(index=ids, columns=ids, dtype=float)
    for a, b in itertools.product(ids, ids):
        joined = pd.concat([curves[a], curves[b]], axis=1, join="inner").dropna()
        if len(joined) < 5:
            corr.loc[a, b] = np.nan
        else:
            corr.loc[a, b] = float(joined.iloc[:, 0].corr(joined.iloc[:, 1]))

    corr_path = run_dir / "correlation_analysis" / "strategy_correlation_matrix.csv"
    corr_path.parent.mkdir(parents=True, exist_ok=True)
    corr.to_csv(corr_path)

    # Overlap: shared symbols in trades + family
    overlap_rows = []
    trade_syms = {}
    for s in eligible_strategies():
        tr = load_trades(run_dir, s["strategy_id"], "normal")
        trade_syms[s["strategy_id"]] = {t["symbol"] for t in tr}

    for a, b in itertools.combinations(sorted(trade_syms.keys()), 2):
        sa, sb = trade_syms[a], trade_syms[b]
        if not sa and not sb:
            continue
        inter = len(sa & sb)
        union = len(sa | sb) or 1
        fam_a = inv[a].get("family")
        fam_b = inv[b].get("family")
        documented = []
        if inv[a].get("overlaps") and b in (inv[a].get("overlaps") or []):
            documented.append("inventory_overlap_a")
        if inv[b].get("overlaps") and a in (inv[b].get("overlaps") or []):
            documented.append("inventory_overlap_b")
        overlap_rows.append({
            "strategy_a": a,
            "strategy_b": b,
            "symbol_jaccard": inter / union,
            "shared_symbols": inter,
            "same_family": fam_a == fam_b,
            "family_a": fam_a,
            "family_b": fam_b,
            "documented_overlap": "|".join(documented),
            "return_corr": corr.loc[a, b] if a in corr.index and b in corr.columns else None,
        })

    ov_path = run_dir / "correlation_analysis" / "strategy_overlap_matrix.csv"
    with ov_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(overlap_rows[0].keys()) if overlap_rows else ["strategy_a"])
        w.writeheader()
        for r in overlap_rows:
            w.writerow(r)

    # Family analysis
    fam_lines = ["# strategy_family_analysis\n\n"]
    by_fam = defaultdict(list)
    for s in STRATEGIES:
        by_fam[s["family"]].append(s["strategy_id"])
    for fam, ids_ in sorted(by_fam.items()):
        fam_lines.append(f"## {fam}\n\n")
        for i in ids_:
            fam_lines.append(f"- `{i}`\n")
        fam_lines.append("\n")
    (run_dir / "correlation_analysis" / "strategy_family_analysis.md").write_text("".join(fam_lines), encoding="utf-8")

    red = [
        "# strategy_redundancy_report\n\n",
        "Documented inventory overlaps must not be counted as diversification:\n\n",
    ]
    for s in STRATEGIES:
        if s.get("overlaps"):
            red.append(f"- `{s['strategy_id']}` overlaps `{s['overlaps']}`\n")
    # Identical modelled nets (empirical redundancy)
    nets = {}
    for s in eligible_strategies():
        n = load_baseline_summary(run_dir, s["strategy_id"], "normal")
        if n and n.get("MODELLED_NET_PNL") is not None and n.get("n_closed_trades"):
            key = (round(float(n["MODELLED_NET_PNL"]), 6), int(n["n_closed_trades"]))
            nets.setdefault(key, []).append(s["strategy_id"])
    red.append("\n## Empirical identical MODELLED_NET_PNL groups\n\n")
    for key, ids_ in nets.items():
        if len(ids_) > 1:
            red.append(f"- net={key[0]} trades={key[1]}: {', '.join(f'`{i}`' for i in ids_)}\n")
    (run_dir / "correlation_analysis" / "strategy_redundancy_report.md").write_text("".join(red), encoding="utf-8")

    rel_report = run_dir / "reports" / "STRATEGY_RELATIONSHIP_REPORT.md"
    rel_report.write_text(
        "# STRATEGY_RELATIONSHIP_REPORT\n\n"
        f"Generated: `{_utcnow()}`\n\n"
        f"- Correlation matrix: `{corr_path.relative_to(run_dir)}`\n"
        f"- Overlap matrix: `{ov_path.relative_to(run_dir)}`\n"
        "- See `correlation_analysis/strategy_family_analysis.md` and `strategy_redundancy_report.md`.\n"
        "- High return correlation or inventory overlap ⇒ not independent edges.\n",
        encoding="utf-8",
    )
    return {"n_corr": len(ids), "n_overlap_pairs": len(overlap_rows)}


def _combine_equity(curves: dict[str, pd.Series], ids: list[str], method: str) -> tuple[pd.Series, dict]:
    """Equity-curve combination (not a fresh Deborex shared-book sim)."""
    aligned = pd.concat([curves[i] for i in ids], axis=1, join="inner").dropna(how="any")
    aligned.columns = ids
    if aligned.empty:
        return pd.Series(dtype=float), {"error": "empty_align"}
    if method == "independent_equal_notional":
        # average of equity paths (each started 100k)
        port = aligned.mean(axis=1)
        meta = {"method": method, "note": "mean of independent 100k equity curves"}
    elif method == "equal_risk_vol_target":
        rets = aligned.pct_change().dropna()
        vol = rets.std().replace(0, np.nan)
        w = (1.0 / vol)
        w = w / w.sum()
        port_rets = (rets * w).sum(axis=1)
        port = (1 + port_rets).cumprod() * START_EQUITY
        meta = {"method": method, "weights": {i: float(w[i]) for i in ids}}
    else:
        port = aligned.mean(axis=1)
        meta = {"method": method}
    return port, meta


def run_combinations(run_dir: Path, pool: list[str], generation: int = 2) -> dict[str, Any]:
    """Controlled combination search on equity curves of promising candidates."""
    curves = {}
    nets = {}
    for sid in pool:
        tr = load_trades(run_dir, sid, "normal")
        eq = equity_curve_from_trades(tr)
        if eq.empty:
            continue
        curves[sid] = eq
        n = load_baseline_summary(run_dir, sid, "normal") or {}
        nets[sid] = float(n.get("MODELLED_NET_PNL") or 0)

    inv = _inv_by_id()
    results = []
    # Gen1: pairs
    pair_budget = 20
    candidates = []
    for a, b in itertools.combinations(sorted(curves.keys()), 2):
        # skip documented overlaps
        if b in (inv.get(a, {}).get("overlaps") or []) or a in (inv.get(b, {}).get("overlaps") or []):
            continue
        if inv.get(a, {}).get("family") == inv.get(b, {}).get("family") and inv.get(a, {}).get("family") in (
            "mean_reversion", "stat_arb",
        ):
            # still allow if different families preferred; soft prefer diversity
            pass
        fam_div = inv.get(a, {}).get("family") != inv.get(b, {}).get("family")
        candidates.append((a, b, fam_div, nets.get(a, 0) + nets.get(b, 0)))
    candidates.sort(key=lambda x: (-int(x[2]), -x[3]))
    candidates = candidates[:pair_budget]

    for a, b, fam_div, _ in candidates:
        for method in ("independent_equal_notional", "equal_risk_vol_target"):
            port, meta = _combine_equity(curves, [a, b], method)
            if port.empty:
                continue
            parent_mean = (curves[a].iloc[-1] + curves[b].iloc[-1]) / 2
            mdd = max_drawdown_frac(port)
            results.append({
                "generation": 1,
                "combination_id": f"g1_{a}__{b}__{method}",
                "parents": [a, b],
                "method": method,
                "family_diverse": fam_div,
                "port_final_equity": float(port.iloc[-1]),
                "parent_mean_final_equity": float(parent_mean),
                "improvement_vs_parent_mean": float(port.iloc[-1] - parent_mean),
                "max_drawdown_frac": mdd,
                "decision": "KEEP_FOR_REVIEW" if (port.iloc[-1] > parent_mean and mdd < 0.4) else "REJECT",
                "meta": meta,
                "caveat": "Equity-curve combination; not shared-margin Deborex re-simulation. MODELLED only.",
            })

    # Gen2: top 3-strategy from best pairs' parents
    top_parents = []
    for r in sorted(results, key=lambda x: -x["improvement_vs_parent_mean"]):
        for p in r["parents"]:
            if p not in top_parents:
                top_parents.append(p)
        if len(top_parents) >= 5:
            break
    triple_budget = 10
    triples = list(itertools.combinations(top_parents[:5], 3))[:triple_budget]
    for trip in triples:
        for method in ("independent_equal_notional", "equal_risk_vol_target"):
            port, meta = _combine_equity(curves, list(trip), method)
            if port.empty:
                continue
            parent_mean = float(np.mean([curves[p].iloc[-1] for p in trip]))
            mdd = max_drawdown_frac(port)
            results.append({
                "generation": 2,
                "combination_id": f"g2_{'__'.join(trip)}__{method}",
                "parents": list(trip),
                "method": method,
                "family_diverse": len({inv.get(p, {}).get("family") for p in trip}) > 1,
                "port_final_equity": float(port.iloc[-1]),
                "parent_mean_final_equity": parent_mean,
                "improvement_vs_parent_mean": float(port.iloc[-1] - parent_mean),
                "max_drawdown_frac": mdd,
                "decision": "KEEP_FOR_REVIEW" if (port.iloc[-1] >= parent_mean and mdd < 0.4) else "REJECT",
                "meta": meta,
                "caveat": "Equity-curve combination; MODELLED only; multiple-testing risk.",
            })

    out = run_dir / "combinations"
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out / "combination_search_history.json", {
        "generated_utc": _utcnow(),
        "search_budget_pairs": pair_budget,
        "search_budget_triples": triple_budget,
        "results": results,
    })
    flat = []
    for r in results:
        flat.append({
            "generation": r["generation"],
            "combination_id": r["combination_id"],
            "parents": "|".join(r["parents"]),
            "method": r["method"],
            "port_final_equity": r["port_final_equity"],
            "improvement_vs_parent_mean": r["improvement_vs_parent_mean"],
            "max_drawdown_frac": r["max_drawdown_frac"],
            "decision": r["decision"],
        })
    with (out / "combinations.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(flat[0].keys()) if flat else ["combination_id"])
        w.writeheader()
        for r in flat:
            w.writerow(r)

    kept = [r for r in results if r["decision"] == "KEEP_FOR_REVIEW"]
    lines = [
        "# COMBINATION_REPORT\n\n",
        f"Generated: `{_utcnow()}`\n\n",
        "## Method\n\n",
        "- Controlled search (not brute force).\n",
        "- Equity-curve combinations of combination-pool parents.\n",
        "- Methods: independent equal-notional mean curve; equal-risk vol-target.\n",
        "- **Not** a full shared-margin Deborex portfolio re-simulation.\n",
        "- All figures MODELLED; spread/slippage unmeasured.\n",
        "- Multiple-testing: treat KEEP_FOR_REVIEW as hypothesis generation only.\n\n",
        f"Evaluated: {len(results)}; KEEP_FOR_REVIEW: {len(kept)}\n\n",
        "| combination_id | gen | improvement | mdd | decision |\n|---|---:|---:|---:|---|\n",
    ]
    for r in sorted(results, key=lambda x: -x["improvement_vs_parent_mean"])[:30]:
        lines.append(
            f"| `{r['combination_id']}` | {r['generation']} | {r['improvement_vs_parent_mean']:.2f} | "
            f"{r['max_drawdown_frac']:.4f} | {r['decision']} |\n"
        )
    (run_dir / "reports" / "COMBINATION_REPORT.md").write_text("".join(lines), encoding="utf-8")

    # Portfolio construction note on kept
    port_lines = [
        "# PORTFOLIO_CONSTRUCTION\n\n",
        "Equal-risk and equal-notional already tested as combination methods.\n",
        "No in-sample weight optimization on full history (forbidden leakage pattern).\n",
        "Correlation-aware allocation left as equal-risk vol proxy above.\n",
    ]
    (run_dir / "reports" / "PORTFOLIO_CONSTRUCTION.md").write_text("".join(port_lines), encoding="utf-8")
    return {"evaluated": len(results), "kept": len(kept)}


def write_final_report(run_dir: Path) -> Path:
    sel = run_dir / "candidate_selection" / "scorecard.json"
    score = json.loads(sel.read_text(encoding="utf-8")) if sel.exists() else {"rows": []}
    lines = [
        "# FINAL_CAMPAIGN_REPORT\n\n",
        f"Campaign: `{run_dir.name}`\n",
        f"Generated: `{_utcnow()}`\n\n",
        "## Absolute caveats\n\n",
        "1. Deborex BAR_ONLY_CAUSAL is **not** ground truth.\n",
        "2. Spread, slippage, and swap are **unmeasured** (profile zeros).\n",
        "3. `MODELLED_NET_PNL` ≠ verified executable net PnL.\n",
        "4. Macro fair-value strategies remain `BLOCKED_DATA_REQUIREMENT`.\n",
        "5. September 2026 OOS lock untouched.\n",
        "6. Combinations are equity-curve blends — not shared-book re-sims.\n",
        "7. Do not treat the best-of-55 as proven profitable.\n\n",
        "## Selection label counts\n\n",
    ]
    from collections import Counter
    for k, v in sorted(Counter(r.get("selection_label") for r in score.get("rows", [])).items()):
        lines.append(f"- `{k}`: {v}\n")
    lines.append("\n## Artifacts\n\n")
    for name in [
        "CONTINUATION_AUDIT.md", "FULL_UNIVERSE_VALIDATION_REPORT.md", "COST_MODEL_AUDIT.md",
        "BASELINE_ECONOMIC_REPORT.md", "STRATEGY_SELECTION_REPORT.md",
        "STRATEGY_RELATIONSHIP_REPORT.md", "COMBINATION_REPORT.md",
    ]:
        p = run_dir / "reports" / name
        lines.append(f"- `reports/{name}` exists={p.exists()}\n")
    path = run_dir / "reports" / "FINAL_CAMPAIGN_REPORT.md"
    path.write_text("".join(lines), encoding="utf-8")
    return path


def run_post_baseline_pipeline(run_dir: Path, repo_root: Path) -> dict[str, Any]:
    """Run comparison → robustness → selection → relationships → combinations → final."""
    out = {}
    out["full_universe_report"] = aggregate_full_universe_validation(run_dir, repo_root)
    out["comparison"] = run_baseline_comparison(run_dir)
    out["robustness"] = run_robustness_summary(run_dir)
    sel = run_candidate_selection(run_dir)
    out["selection"] = sel
    out["relationships"] = run_relationship_analysis(run_dir)
    out["combinations"] = run_combinations(run_dir, sel.get("combination_pool") or [])
    out["final"] = str(write_final_report(run_dir))
    return out
