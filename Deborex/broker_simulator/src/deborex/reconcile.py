"""Ledger reconciliation — actual broker outcomes vs simulated trades."""
from __future__ import annotations

import csv
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from deborex.engine import SimTrade
from deborex.instruments import normalize_symbol
from deborex.timeutil import parse_ts


def _f(x) -> Optional[float]:
    if x is None or x == "":
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).replace(" ", "").replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


@dataclass
class ActualTrade:
    position_id: str
    symbol: str
    side: str
    volume: float
    open_time: str
    open_price: float
    close_time: str
    close_price: float
    sl: Optional[float]
    tp: Optional[float]
    commission: float
    swap: float
    profit: float  # broker profit field (usually excl. commission)
    comment: str = ""

    @property
    def net_pnl(self) -> float:
        # MT5 position Profit is typically trade P&L; commission/swap separate
        return float(self.profit) + float(self.commission) + float(self.swap)


def load_actual_positions_csv(path: Path) -> list[ActualTrade]:
    rows = []
    with Path(path).open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            rows.append(
                ActualTrade(
                    position_id=str(r["position_id"]),
                    symbol=normalize_symbol(r["symbol"]),
                    side=str(r["side"]).lower(),
                    volume=float(_f(r["volume"]) or 0),
                    open_time=r["open_time"],
                    open_price=float(_f(r["open_price"]) or 0),
                    close_time=r["close_time"],
                    close_price=float(_f(r["close_price"]) or 0),
                    sl=_f(r.get("sl")),
                    tp=_f(r.get("tp")),
                    commission=float(_f(r.get("commission")) or 0),
                    swap=float(_f(r.get("swap")) or 0),
                    profit=float(_f(r.get("profit")) or 0),
                    comment=r.get("comment") or "",
                )
            )
    return rows


def match_trades(
    actual: list[ActualTrade], simulated: list[SimTrade]
) -> tuple[list[dict], list[ActualTrade], list[SimTrade]]:
    """Match primarily by broker position_id when simulated ids were seeded from it."""
    sim_by_id = {t.position_id: t for t in simulated}
    matched = []
    unmatched_a = []
    used = set()
    for a in actual:
        s = sim_by_id.get(a.position_id)
        if s is None:
            # fallback: symbol+side+open minute
            key_a = (a.symbol, a.side, str(parse_ts(a.open_time))[:16])
            s = None
            for t in simulated:
                if t.position_id in used:
                    continue
                key_s = (t.symbol, t.side, str(parse_ts(t.open_time))[:16])
                if key_a == key_s:
                    s = t
                    break
        if s is None:
            unmatched_a.append(a)
            continue
        used.add(s.position_id)
        matched.append(_row(a, s))
    unmatched_s = [t for t in simulated if t.position_id not in used]
    return matched, unmatched_a, unmatched_s


def _row(a: ActualTrade, s: SimTrade) -> dict[str, Any]:
    net_a = a.net_pnl
    net_s = s.net_pnl
    return {
        "actual_position_id": a.position_id,
        "sim_position_id": s.position_id,
        "symbol": a.symbol,
        "side": a.side,
        "volume_actual": a.volume,
        "volume_sim": s.volume,
        "open_time_actual": a.open_time,
        "open_time_sim": s.open_time,
        "open_price_actual": a.open_price,
        "open_price_sim": s.open_price,
        "close_time_actual": a.close_time,
        "close_time_sim": s.close_time,
        "close_price_actual": a.close_price,
        "close_price_sim": s.close_price,
        "exit_reason_sim": s.exit_reason,
        "commission_actual": a.commission,
        "commission_sim": s.commission,
        "swap_actual": a.swap,
        "swap_sim": s.swap,
        "gross_or_profit_actual": a.profit,
        "gross_pnl_sim": s.gross_pnl,
        "net_pnl_actual": net_a,
        "net_pnl_sim": net_s,
        "abs_net_diff": abs(net_s - net_a),
        "ambiguity": s.ambiguity,
        "comment": a.comment,
        "eligible_strict": s.ambiguity is None,
    }


def metrics(matched: list[dict], strict_only: bool = True) -> dict[str, Any]:
    rows = [r for r in matched if r.get("eligible_strict")] if strict_only else matched
    if not rows:
        return {
            "n": 0,
            "G": 1.0,
            "D_net": None,
            "D_trade": None,
            "sum_actual_net": 0.0,
            "sum_sim_net": 0.0,
            "sum_abs_diff": 0.0,
            "pass_0_1pct": False,
        }
    A = [float(r["net_pnl_actual"]) for r in rows]
    S = [float(r["net_pnl_sim"]) for r in rows]
    G = max(sum(abs(x) for x in A), 1.0)
    sum_diff = abs(sum(S) - sum(A))
    sum_abs = sum(abs(s - a) for s, a in zip(S, A))
    d_net = sum_diff / G
    d_trade = sum_abs / G
    return {
        "n": len(rows),
        "G": G,
        "sum_actual_net": sum(A),
        "sum_sim_net": sum(S),
        "sum_net_diff_abs": sum_diff,
        "sum_abs_diff": sum_abs,
        "D_net": d_net,
        "D_trade": d_trade,
        "D_net_pct": 100.0 * d_net,
        "D_trade_pct": 100.0 * d_trade,
        "pass_0_1pct": (d_net < 0.001 and d_trade < 0.001),
    }


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    # Union of keys so heterogeneous actual/sim unmatched rows can coexist.
    keys: list[str] = []
    seen: set[str] = set()
    for r in rows:
        for k in r.keys():
            if k not in seen:
                seen.add(k)
                keys.append(k)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
