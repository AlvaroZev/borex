"""Baseline BAR_ONLY economic evaluation — Deborex is NOT ground truth."""
from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

from borex.research.campaign55.checkpoint import atomic_write_json, sha256_file


WINDOW_END = "2026-09-01T00:00:00Z"
LOT = 0.10


def _iso(ts) -> str:
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    else:
        t = t.tz_convert("UTC")
    s = t.isoformat().replace("+00:00", "Z")
    return s[:-5] + "Z" if s.endswith(".000Z") else s


def load_signals_for_strategy(run_dir: Path, strategy_id: str) -> list[dict]:
    """Load signals from pilot + full-universe validation artifacts."""
    out = []
    patterns = [
        run_dir / "signal_validation" / strategy_id,
        run_dir / "full_universe_signal_validation" / strategy_id,
    ]
    for base in patterns:
        if not base.exists():
            continue
        for jf in base.glob("*/signals.jsonl"):
            with jf.open(encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    out.append(json.loads(line))
    # dedupe by signal_id
    seen = set()
    uniq = []
    for s in out:
        sid = s.get("signal_id")
        if sid in seen:
            continue
        seen.add(sid)
        uniq.append(s)
    uniq.sort(key=lambda r: (r["available_at"], r["symbol"], r["signal_id"]))
    return uniq


def run_baseline_backtest(
    *,
    run_dir: Path,
    repo_root: Path,
    strategy_id: str,
    adversity_mode: str,
    job_id: str,
) -> dict[str, Any]:
    from borex.workbench.historical import run_bar_replay_chronological
    from deborex.cost_attribution import OCCUPANCY_ONE_AT_FILL
    from deborex.engine import BrokerEngine
    from deborex.marketdata import MarketDataService
    from deborex.profile import default_icmarkets_demo_profile
    from deborex.schemas import IntentType, OrderIntent, OrderType, Side, TimeInForce
    from deborex.stress import StressConfig

    signals = load_signals_for_strategy(run_dir, strategy_id)
    mode_tag = "normal" if adversity_mode == "normal" else "stressed"
    out_dir = run_dir / "strategy_results" / strategy_id / f"baseline_{mode_tag}"
    out_dir.mkdir(parents=True, exist_ok=True)

    if not signals:
        payload = {
            "strategy_id": strategy_id,
            "adversity_mode": adversity_mode,
            "n_signals": 0,
            "decision": "INSUFFICIENT_SAMPLE",
            "reason": "no_signals",
            "GROSS_PNL": 0.0,
            "MODELLED_NET_PNL": 0.0,
            "MEASURED_COST_NET_PNL": None,
            "STRESSED_MODELLED_NET_PNL": 0.0 if adversity_mode != "normal" else None,
            "cost_labels_note": "spread/slippage/swap unmeasured; commission modelled only",
            "execution_fidelity": "BAR_ONLY_CAUSAL_NOT_GROUND_TRUTH",
        }
        path = out_dir / "summary.json"
        h = atomic_write_json(path, payload)
        return {"ok": True, "result_path": str(path), "result_hash": h, "payload": payload}

    market = MarketDataService(cache_root=repo_root / "data/cache/mt5", price_basis="unknown")
    market.discover()
    profile = default_icmarkets_demo_profile()
    stress = None
    if adversity_mode != "normal":
        # BAR_ONLY_CAUSAL only supports financing_multiplier among stress dims.
        # NearStopStress defaults to enabled=True and is REJECTED on BAR_ONLY — must disable.
        # Spread/slippage/delay stress is NOT applied by the engine on BAR_ONLY — documented.
        from deborex.stress import DelayStress, FinancingStress, NearStopStress, SlippageStress
        stress = StressConfig(
            label="illustrative_bar_only_financing_only",
            global_spread_multiplier=1.0,
            near_stop=NearStopStress(enabled=False),
            slippage=SlippageStress(),
            delay=DelayStress(),
            financing=FinancingStress(multiplier=2.0),
        )

    intents = []
    for s in signals:
        # Skip signals at/after OOS lock
        if pd.Timestamp(s["available_at"]) >= pd.Timestamp(WINDOW_END):
            continue
        if s.get("entry_price") is None or s.get("stop_loss") is None or s.get("take_profit") is None:
            continue
        intents.append(OrderIntent(
            schema_version="1.0.0",
            event_id=s["signal_id"],
            idempotency_key=s["signal_id"],
            session_id=f"{strategy_id}_{mode_tag}"[:80],
            account_id="default",
            strategy_id=strategy_id,
            strategy_version=s.get("strategy_version") or "0.1.0",
            symbol=s["symbol"],
            event_type=IntentType.OPEN,
            event_time=s["available_at"],
            side=Side.BUY if s["direction"] == "buy" else Side.SELL,
            order_type=OrderType.MARKET,
            requested_quantity=LOT,
            quantity_unit="lots",
            requested_entry_price=float(s["entry_price"]),
            stop_loss=float(s["stop_loss"]),
            take_profit=float(s["take_profit"]),
            time_in_force=TimeInForce.GTC,
            client_order_id=s["signal_id"],
            position_id=s["signal_id"],
            metadata={"campaign": "c55", "entry_type": s.get("entry_type")},
        ))

    # Per-symbol chronological replay (same pattern as prior sign tests)
    trades = []
    opens = []
    by_sym = defaultdict(list)
    for it in intents:
        by_sym[it.symbol].append(it)

    for sym in sorted(by_sym):
        eng = run_bar_replay_chronological(
            profile=profile,
            market=market,
            intents=by_sym[sym],
            starting_balance=100_000.0,
            execution_mode="BAR_ONLY_CAUSAL",
            session_id=f"c55_{strategy_id}_{mode_tag}_{sym}"[:80],
            advance_to=WINDOW_END,
            occupancy_policy=OCCUPANCY_ONE_AT_FILL,
            adversity_mode=("stressed" if adversity_mode != "normal" else "normal"),
            stress=stress,
        )
        for t in eng.trades:
            d = t.__dict__
            trades.append({
                "event_id": d["position_id"],
                "symbol": d["symbol"],
                "side": d["side"] if isinstance(d["side"], str) else d["side"].value,
                "open_time": _iso(d["open_time"]),
                "close_time": _iso(d["close_time"]),
                "open_price": d["open_price"],
                "close_price": d["close_price"],
                "sl": d["sl"],
                "tp": d["tp"],
                "exit_reason": d["exit_reason"],
                "commission_usd": float(d["commission"]),
                "swap_usd": float(d["swap"]),
                "gross_pnl_usd": float(d["gross_pnl"]),
                "net_pnl_usd": float(d["net_pnl"]),
                "volume": d["volume"],
            })
        for pid, pos in eng.positions.items():
            opens.append({"event_id": pid, "symbol": pos.symbol, "open_price": pos.open_price})

    gross = float(sum(t["gross_pnl_usd"] for t in trades))
    commission = float(sum(t["commission_usd"] for t in trades))
    swap = float(sum(t["swap_usd"] for t in trades))
    net = float(sum(t["net_pnl_usd"] for t in trades))
    wins = [t for t in trades if t["net_pnl_usd"] > 0]
    losses = [t for t in trades if t["net_pnl_usd"] < 0]
    sum_w = sum(t["net_pnl_usd"] for t in wins)
    sum_l = abs(sum(t["net_pnl_usd"] for t in losses))
    pf = (sum_w / sum_l) if sum_l > 0 else (math.inf if sum_w > 0 else None)

    # Simple R using |entry-sl| price distance when valid
    rs = []
    for t in trades:
        if t["sl"] is None:
            continue
        dist = abs(float(t["open_price"]) - float(t["sl"]))
        if dist <= 0:
            continue
        # approximate quote R without FX conversion for ranking stability flag
        move = (float(t["close_price"]) - float(t["open_price"])) if t["side"] == "buy" else (
            float(t["open_price"]) - float(t["close_price"])
        )
        rs.append(move / dist)

    trades_path = out_dir / "trades.jsonl"
    with trades_path.open("w", encoding="utf-8") as fh:
        for t in trades:
            fh.write(json.dumps(t, sort_keys=True) + "\n")

    payload = {
        "job_id": job_id,
        "strategy_id": strategy_id,
        "adversity_mode": adversity_mode,
        "n_input_signals": len(signals),
        "n_intents": len(intents),
        "n_closed_trades": len(trades),
        "n_open_at_end": len(opens),
        "GROSS_PNL": gross,
        "commission_usd_modelled": commission,
        "swap_usd_modelled": swap,
        "spread_cost_usd": None,
        "slippage_cost_usd": None,
        "MODELLED_NET_PNL": net,
        "MEASURED_COST_NET_PNL": None,
        "STRESSED_MODELLED_NET_PNL": net if adversity_mode != "normal" else None,
        "win_rate": (len(wins) / len(trades)) if trades else None,
        "profit_factor": pf,
        "mean_price_R": float(np.mean(rs)) if rs else None,
        "n_valid_price_R": len(rs),
        "cost_assumptions": {
            "commission_per_lot_per_side": profile.commission_per_lot_per_side,
            "default_spread_price": profile.default_spread_price,
            "slippage_price": profile.slippage_price,
            "swap_model": profile.swap_model,
            "spread_source_kind": profile.spread_source_kind,
            "bar_price_basis": profile.bar_price_basis,
            "execution_mode": "BAR_ONLY_CAUSAL",
            "labels": "MODELLED_NET_PNL includes commission (+swap if any); spread/slippage UNMEASURED at 0",
        },
        "execution_fidelity": "BAR_ONLY_CAUSAL_NOT_GROUND_TRUTH",
        "oos_lock": WINDOW_END,
        "trades_sha256": sha256_file(trades_path),
    }
    if adversity_mode != "normal":
        # Post-hoc friction sensitivity (not engine-applied on BAR_ONLY): extra 1× round-turn commission
        posthoc_extra = abs(commission)
        payload["STRESSED_MODELLED_NET_PNL"] = net - posthoc_extra
        payload["stress_config"] = {
            "engine_supported_on_BAR_ONLY": ["financing_multiplier"],
            "engine_unsupported_on_BAR_ONLY": [
                "spread_global", "spread_symbol", "near_stop", "global_shocks", "slippage", "delay_quote_events",
            ],
            "financing_multiplier": 2.0,
            "swap_model": profile.swap_model,
            "posthoc_friction": "subtract_one_additional_round_turn_commission_total",
            "posthoc_extra_cost_usd": posthoc_extra,
            "note": "Illustrative; not measured broker law. Engine stress dims largely unsupported on BAR_ONLY.",
        }

    path = out_dir / "summary.json"
    h = atomic_write_json(path, payload)
    return {"ok": True, "result_path": str(path), "result_hash": h, "payload": payload}
