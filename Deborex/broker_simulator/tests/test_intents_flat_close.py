"""borex_flat must be CLOSE intent linked to position — never a phantom OPEN."""
from __future__ import annotations

import csv
from pathlib import Path

from deborex.intents_from_report import intents_from_orders_csv
from deborex.schemas import IntentType


def test_borex_flat_is_close_with_position_link(tmp_path: Path):
    orders = tmp_path / "orders.csv"
    deals = tmp_path / "deals.csv"
    positions = tmp_path / "positions.csv"
    with orders.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "open_time",
                "order_id",
                "symbol",
                "type",
                "volume",
                "price",
                "sl",
                "tp",
                "time_done",
                "state",
                "comment",
                "raw",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "open_time": "2026.10.06 01:00:00",
                "order_id": "111",
                "symbol": "EURUSD",
                "type": "buy",
                "volume": "0.10 / 0.10",
                "price": "market",
                "sl": "1.09000",
                "tp": "1.11000",
                "time_done": "2026.10.06 01:00:00",
                "state": "filled",
                "comment": "bx_h1|alexg10|EURUSD=X|r",
                "raw": "",
            }
        )
        w.writerow(
            {
                "open_time": "2026.10.06 03:00:00",
                "order_id": "222",
                "symbol": "EURUSD",
                "type": "sell",
                "volume": "0.10 / 0.10",
                "price": "market",
                "sl": "",
                "tp": "",
                "time_done": "2026.10.06 03:00:00",
                "state": "filled",
                "comment": "borex_flat",
                "raw": "",
            }
        )
    with deals.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "time",
                "deal_id",
                "symbol",
                "type",
                "direction",
                "volume",
                "price",
                "order_id",
                "cost",
                "commission",
                "fee",
                "swap",
                "profit",
                "balance",
                "comment",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "time": "2026.10.06 03:00:00",
                "deal_id": "d2",
                "symbol": "EURUSD",
                "type": "sell",
                "direction": "out",
                "volume": "0.10",
                "price": "1.10000",
                "order_id": "222",
                "cost": "",
                "commission": "-0.35",
                "fee": "0",
                "swap": "0",
                "profit": "-12.50",
                "balance": "1000",
                "comment": "borex_flat",
            }
        )
    with positions.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "open_time",
                "position_id",
                "symbol",
                "side",
                "comment",
                "volume",
                "open_price",
                "sl",
                "tp",
                "close_time",
                "close_price",
                "commission",
                "swap",
                "profit",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "open_time": "2026.10.06 01:00:00",
                "position_id": "111",
                "symbol": "EURUSD",
                "side": "buy",
                "comment": "bx_h1|alexg10|EURUSD=X|r",
                "volume": "0.10",
                "open_price": "1.10100",
                "sl": "1.09000",
                "tp": "1.11000",
                "close_time": "2026.10.06 03:00:00",
                "close_price": "1.10000",
                "commission": "-0.70",
                "swap": "0",
                "profit": "-12.50",
            }
        )

    intents = intents_from_orders_csv(
        orders, session_id="s", deals_csv=deals, positions_csv=positions
    )
    assert [i.event_type for i in intents] == [IntentType.OPEN, IntentType.CLOSE]
    assert intents[0].position_id == "111"
    assert intents[1].position_id == "111"
    assert intents[1].metadata["close_class"] == "borex_flat"


def test_broker_sl_orders_are_not_intents(tmp_path: Path):
    orders = tmp_path / "orders.csv"
    with orders.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "open_time",
                "order_id",
                "symbol",
                "type",
                "volume",
                "price",
                "sl",
                "tp",
                "time_done",
                "state",
                "comment",
                "raw",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "open_time": "2026.10.06 04:00:00",
                "order_id": "333",
                "symbol": "EURUSD",
                "type": "sell",
                "volume": "0.10 / 0.10",
                "price": "1.09",
                "sl": "",
                "tp": "",
                "time_done": "2026.10.06 04:00:00",
                "state": "filled",
                "comment": "[sl 1.09000]",
                "raw": "",
            }
        )
    assert intents_from_orders_csv(orders, session_id="s") == []
