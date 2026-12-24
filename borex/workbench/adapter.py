"""Adapter: validated strategy outputs → Deborex OrderIntent payloads.

Imports only the public OrderIntent schema when available. Never imports the engine.
"""
from __future__ import annotations

from typing import Any, Optional, Sequence

from borex.workbench.output import StrategySignalRecord
from borex.workbench.validate import validate_records


def records_to_intent_dicts(
    records: Sequence[StrategySignalRecord],
    *,
    session_id: str,
    account_id: str = "default",
    default_volume: float = 0.10,
    allowed_symbols: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Produce OrderIntent-compatible dicts without submitting them."""
    validated = validate_records(list(records), allowed_symbols=allowed_symbols)
    intents: list[dict[str, Any]] = []
    for record in validated:
        qty = default_volume if record.volume is None else float(record.volume)
        intents.append(
            {
                "schema_version": "1.0.0",
                "event_id": record.intent_id,
                "idempotency_key": record.intent_id,
                "session_id": session_id,
                "account_id": account_id,
                "strategy_id": record.strategy_id,
                "strategy_version": record.strategy_version,
                "symbol": record.symbol.replace("=X", ""),
                "event_type": "open",
                "event_time": record.signal_time,
                "side": record.side,
                "order_type": "market",
                "requested_quantity": qty,
                "quantity_unit": record.quantity_unit,
                "requested_entry_price": record.entry_price,
                "stop_loss": record.stop_loss,
                "take_profit": record.take_profit,
                "time_in_force": "gtc",
                "client_order_id": record.intent_id,
                "position_id": record.intent_id,
                "metadata": {
                    "output_schema_version": record.output_schema_version,
                    "pattern": record.pattern,
                    "score": record.score,
                    "bar_index": record.bar_index,
                    "time_unix": record.time_unix,
                    "diagnostics": record.diagnostics,
                    "decision": record.to_decision_dict(),
                },
            }
        )
    return intents


def records_to_order_intents(
    records: Sequence[StrategySignalRecord],
    *,
    session_id: str,
    account_id: str = "default",
    default_volume: float = 0.10,
    allowed_symbols: set[str] | None = None,
):
    """Optional typed conversion using Deborex public schemas only."""
    from deborex.schemas import IntentType, OrderIntent, OrderType, Side, TimeInForce

    dicts = records_to_intent_dicts(
        records,
        session_id=session_id,
        account_id=account_id,
        default_volume=default_volume,
        allowed_symbols=allowed_symbols,
    )
    out = []
    for row in dicts:
        out.append(
            OrderIntent(
                schema_version=row["schema_version"],
                event_id=row["event_id"],
                idempotency_key=row["idempotency_key"],
                session_id=row["session_id"],
                account_id=row["account_id"],
                strategy_id=row["strategy_id"],
                strategy_version=row["strategy_version"],
                symbol=row["symbol"],
                event_type=IntentType.OPEN,
                event_time=row["event_time"],
                side=Side.BUY if row["side"] == "buy" else Side.SELL,
                order_type=OrderType.MARKET,
                requested_quantity=row["requested_quantity"],
                quantity_unit=row["quantity_unit"],
                requested_entry_price=row["requested_entry_price"],
                stop_loss=row["stop_loss"],
                take_profit=row["take_profit"],
                time_in_force=TimeInForce.GTC,
                client_order_id=row["client_order_id"],
                position_id=row["position_id"],
                metadata=row["metadata"],
            )
        )
    return out
