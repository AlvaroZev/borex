"""Equity accounting helpers for strategy evaluation reports.

Equity(t) = Balance(t) + UnrealizedPnL(t)

Above/below initial capital metrics use equity, never balance alone.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Sequence


def _parse_ts(value: str) -> datetime:
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


def daily_equity_observations(
    equity_curve: Sequence[dict[str, Any]],
    *,
    observation_hour_utc: int = 0,
) -> list[dict[str, Any]]:
    """Collapse event-level curve to one observation per UTC calendar day.

    Selects the last observation at or before ``observation_hour_utc``:00 when
    available; otherwise the last observation of that UTC day. Never invents
    missing days or carries prices forward across days without an observation.
    """
    by_day: dict[str, list[dict[str, Any]]] = {}
    for row in equity_curve:
        raw_ts = str(row.get("event_time") or "")
        # Engine may seed with a non-ISO sentinel; skip those for daily UTC stats.
        if "T" not in raw_ts and "session" in raw_ts.lower():
            continue
        try:
            ts = _parse_ts(raw_ts)
        except ValueError:
            continue
        day = ts.strftime("%Y-%m-%d")
        by_day.setdefault(day, []).append(dict(row))

    daily: list[dict[str, Any]] = []
    for day in sorted(by_day):
        rows = sorted(by_day[day], key=lambda r: r["event_time"])
        cutoff = f"{day}T{observation_hour_utc:02d}:00:00Z"
        eligible = [r for r in rows if r["event_time"] <= cutoff]
        chosen = eligible[-1] if eligible else rows[-1]
        daily.append(
            {
                "date_utc": day,
                "event_time": chosen["event_time"],
                "balance": float(chosen["balance"]),
                "floating_pnl": float(chosen["floating_pnl"]),
                "equity": float(chosen["equity"]),
                "n_open": int(chosen.get("n_open") or 0),
                "source": "event_observation",
                "selection": "at_or_before_hour" if eligible else "last_of_day",
            }
        )
    return daily


@dataclass
class EquityCapitalStats:
    starting_capital: float
    ending_balance: float
    ending_equity: float
    realized_pnl: float
    floating_pnl: float
    net_equity_pnl: float
    pct_return: float
    n_trading_days: int
    days_above_initial: int
    days_below_initial: int
    pct_days_above: Optional[float]
    pct_days_below: Optional[float]
    longest_underwater_days: int
    max_drawdown_abs: Optional[float]
    max_drawdown_pct: Optional[float]
    comparison_basis: str = "equity_not_balance"

    def to_dict(self) -> dict[str, Any]:
        return {
            "starting_capital": self.starting_capital,
            "ending_balance": self.ending_balance,
            "ending_equity": self.ending_equity,
            "realized_pnl": self.realized_pnl,
            "floating_pnl": self.floating_pnl,
            "net_equity_pnl": self.net_equity_pnl,
            "pct_return": self.pct_return,
            "n_trading_days": self.n_trading_days,
            "days_above_initial_equity": self.days_above_initial,
            "days_below_initial_equity": self.days_below_initial,
            "pct_days_above_initial_equity": self.pct_days_above,
            "pct_days_below_initial_equity": self.pct_days_below,
            "longest_period_below_initial_equity_days": self.longest_underwater_days,
            "max_drawdown_abs": self.max_drawdown_abs,
            "max_drawdown_pct": self.max_drawdown_pct,
            "comparison_basis": self.comparison_basis,
        }


def compute_equity_capital_stats(
    *,
    starting_capital: float,
    ending_balance: float,
    ending_equity: float,
    daily: Sequence[dict[str, Any]],
    max_drawdown_abs: Optional[float],
    max_drawdown_pct: Optional[float],
) -> EquityCapitalStats:
    start = float(starting_capital)
    above = below = 0
    longest = cur = 0
    for row in daily:
        eq = float(row["equity"])
        if eq > start:
            above += 1
            cur = 0
        elif eq < start:
            below += 1
            cur += 1
            longest = max(longest, cur)
        else:
            cur = 0
    n = len(daily)
    return EquityCapitalStats(
        starting_capital=start,
        ending_balance=float(ending_balance),
        ending_equity=float(ending_equity),
        realized_pnl=float(ending_balance) - start,
        floating_pnl=float(ending_equity) - float(ending_balance),
        net_equity_pnl=float(ending_equity) - start,
        pct_return=((float(ending_equity) - start) / start) if start else 0.0,
        n_trading_days=n,
        days_above_initial=above,
        days_below_initial=below,
        pct_days_above=(above / n) if n else None,
        pct_days_below=(below / n) if n else None,
        longest_underwater_days=longest,
        max_drawdown_abs=max_drawdown_abs,
        max_drawdown_pct=max_drawdown_pct,
    )


def max_consecutive_losing_trades(trades: Sequence[dict[str, Any]]) -> int:
    best = cur = 0
    for t in trades:
        if float(t.get("net_pnl") or 0.0) < 0:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def classify_evaluation(
    *,
    normal_ending_equity: float,
    starting_capital: float,
    stressed_ending_equity: Optional[float],
    wipeout: bool,
    financing_coverage: str,
    margin_material: bool,
) -> dict[str, Any]:
    """Exploratory classification — not proof of future profitability."""
    assumptions = [
        "Classification uses equity vs starting capital (not balance alone).",
        "Stressed presets are illustrative sensitivity, not calibrated CIs.",
        f"Financing coverage status: {financing_coverage}",
        "Margin call / forced liquidation modeling is incomplete.",
    ]
    if wipeout or margin_material:
        return {
            "classification": "inconclusive",
            "reason": "wipeout_or_material_margin_exposure",
            "assumptions": assumptions,
        }
    normal_pos = normal_ending_equity > starting_capital
    normal_neg = normal_ending_equity < starting_capital
    if stressed_ending_equity is None:
        if normal_pos:
            return {
                "classification": "provisionally_positive",
                "reason": "ending_equity_above_start_no_stress_compare",
                "assumptions": assumptions + ["No stressed scenario was run."],
            }
        if normal_neg:
            return {
                "classification": "negative",
                "reason": "ending_equity_below_start_no_stress_compare",
                "assumptions": assumptions + ["No stressed scenario was run."],
            }
        return {
            "classification": "inconclusive",
            "reason": "ending_equity_equals_start",
            "assumptions": assumptions,
        }

    stressed_pos = stressed_ending_equity > starting_capital
    stressed_neg = stressed_ending_equity < starting_capital
    if normal_pos and stressed_pos:
        return {
            "classification": "provisionally_positive",
            "reason": "positive_under_normal_and_documented_stress",
            "assumptions": assumptions,
        }
    if normal_neg and stressed_neg:
        return {
            "classification": "negative",
            "reason": "negative_under_normal_and_documented_stress",
            "assumptions": assumptions,
        }
    return {
        "classification": "inconclusive",
        "reason": "sign_changes_under_cost_sensitivity_or_boundary",
        "assumptions": assumptions,
    }


def verify_equity_identity(equity_curve: Sequence[dict[str, Any]], *, tol: float = 1e-9) -> dict[str, Any]:
    mismatches = []
    for i, row in enumerate(equity_curve):
        expected = float(row["balance"]) + float(row["floating_pnl"])
        actual = float(row["equity"])
        if abs(expected - actual) > tol:
            mismatches.append({"index": i, "event_time": row.get("event_time"), "expected": expected, "actual": actual})
    return {"ok": not mismatches, "n_checked": len(equity_curve), "mismatches": mismatches}
