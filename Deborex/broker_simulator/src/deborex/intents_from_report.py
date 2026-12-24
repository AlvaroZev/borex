"""Build OrderIntent stream from parsed MT5 Orders (not strategy logic).

Classification rules (Iter2):
- Strategy/entry market orders with bx_* comments → OPEN (inputs)
- borex_flat / bx_cleanup_* market orders → CLOSE (inputs), never OPEN
- Broker [sl]/[tp] fill orders → OUTCOMES only (skipped; engine must predict)
- SL/TP on OPEN intents come from the **entry order** row only (not final Positions)
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Optional

from deborex.instruments import normalize_symbol
from deborex.schemas import IntentType, OrderIntent, OrderType, Side
from deborex.timeutil import intent_sort_key, mt5_export_to_iso


def _vol(s: str) -> float:
    part = str(s).split("/")[0].strip().replace(" ", "")
    return float(part)


def _f(x) -> Optional[float]:
    if x is None or x == "":
        return None
    try:
        return float(str(x).replace(" ", "").replace(",", ""))
    except ValueError:
        return None


def close_order_to_position_id(
    orders_csv: Path,
    deals_csv: Optional[Path] = None,
    positions_csv: Optional[Path] = None,
) -> dict[str, str]:
    """Map close-order ticket → position_id using out-deals + closed Positions."""
    if deals_csv is None or positions_csv is None:
        return {}
    deals = list(csv.DictReader(Path(deals_csv).open(encoding="utf-8", newline="")))
    positions = list(csv.DictReader(Path(positions_csv).open(encoding="utf-8", newline="")))
    # Build close_time+symbol+volume+profit → position_id
    pos_index: list[tuple] = []
    for p in positions:
        pos_index.append(
            (
                p.get("close_time") or "",
                normalize_symbol(p.get("symbol") or ""),
                (p.get("volume") or "").replace(" ", ""),
                round(_f(p.get("profit")) or 0.0, 2),
                str(p["position_id"]),
            )
        )
    out_map: dict[str, str] = {}
    for d in deals:
        if (d.get("direction") or "").lower() != "out":
            continue
        key = (
            d.get("time") or "",
            normalize_symbol(d.get("symbol") or ""),
            (d.get("volume") or "").replace(" ", ""),
            round(_f(d.get("profit")) or 0.0, 2),
        )
        matches = [pid for (ct, sym, vol, pr, pid) in pos_index if (ct, sym, vol, pr) == key]
        if len(matches) == 1:
            out_map[str(d.get("order_id"))] = matches[0]
    return out_map


def intents_from_orders_csv(
    path: Path,
    session_id: str,
    account_id: str = "53074439",
    deals_csv: Optional[Path] = None,
    positions_csv: Optional[Path] = None,
) -> list[OrderIntent]:
    close_map = close_order_to_position_id(path, deals_csv, positions_csv)
    intents: list[OrderIntent] = []
    with Path(path).open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            comment = (r.get("comment") or "").strip()
            otype = (r.get("type") or "").lower()
            state = (r.get("state") or "").lower()
            if state and state != "filled":
                continue
            price = (r.get("price") or "").lower()
            order_id = str(r.get("order_id") or "")
            symbol = normalize_symbol(r.get("symbol") or "")
            if not symbol:
                continue
            t_open = mt5_export_to_iso(r["open_time"])

            # Broker-generated SL/TP exits are outcomes — never feed as CLOSE intents.
            if comment.startswith("[sl") or comment.startswith("[tp"):
                continue

            # Explicit strategy / operational market closes → CLOSE inputs.
            is_flat = comment == "borex_flat" or comment.startswith("borex_flat")
            is_cleanup = comment.startswith("bx_cleanup") or comment.startswith("[expired")
            if is_flat or is_cleanup:
                side = Side.BUY if otype == "buy" else Side.SELL
                pid = close_map.get(order_id)
                intents.append(
                    OrderIntent(
                        event_id=f"close_{order_id}",
                        idempotency_key=f"close_{order_id}",
                        session_id=session_id,
                        account_id=account_id,
                        symbol=symbol,
                        event_type=IntentType.CLOSE,
                        event_time=t_open,
                        side=side,
                        order_type=OrderType.MARKET,
                        requested_quantity=_vol(r["volume"]),
                        client_order_id=order_id,
                        position_id=pid,
                        metadata={
                            "comment": comment,
                            "broker_order_id": order_id,
                            "close_class": "borex_flat" if is_flat else "operational_cleanup",
                            "position_link": "deal_match" if pid else "unlinked",
                        },
                    )
                )
                continue

            if price == "market" or price == "":
                side = Side.BUY if otype == "buy" else Side.SELL
                sl = r.get("sl") or None
                tp = r.get("tp") or None
                intents.append(
                    OrderIntent(
                        event_id=f"open_{order_id}",
                        idempotency_key=f"open_{order_id}",
                        session_id=session_id,
                        account_id=account_id,
                        strategy_id="imported_broker_order",
                        symbol=symbol,
                        event_type=IntentType.OPEN,
                        event_time=t_open,
                        side=side,
                        order_type=OrderType.MARKET,
                        requested_quantity=_vol(r["volume"]),
                        stop_loss=float(sl) if sl not in (None, "") else None,
                        take_profit=float(tp) if tp not in (None, "") else None,
                        client_order_id=order_id,
                        position_id=order_id,  # MT5 hedge: position ticket == open order
                        metadata={"comment": comment, "broker_order_id": order_id},
                    )
                )
    intents.sort(key=intent_sort_key)
    return intents
