#!/usr/bin/env python3
"""Example external strategy client — builds OrderIntent JSON only.

This file intentionally does not import the broker engine.
Wire the JSON to Deborex via CLI/API in a real deployment.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone


def main() -> None:
    intent = {
        "schema_version": "1.0.0",
        "event_id": "strat_demo_001",
        "idempotency_key": "strat_demo_001",
        "session_id": "demo_session",
        "account_id": "53074439",
        "strategy_id": "example_external",
        "strategy_version": "0.0.1",
        "symbol": "EURUSD",
        "event_type": "open",
        "event_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "side": "buy",
        "order_type": "market",
        "requested_quantity": 0.10,
        "quantity_unit": "lots",
        "stop_loss": 1.05000,
        "take_profit": 1.08000,
        "time_in_force": "gtc",
        "client_order_id": "strat_demo_001",
        "metadata": {"note": "example only — not a live order"},
    }
    print(json.dumps(intent, indent=2))


if __name__ == "__main__":
    main()
