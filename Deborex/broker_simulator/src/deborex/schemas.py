"""Versioned public contracts for OrderIntent and BrokerEvent."""
from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


SCHEMA_VERSION = "1.0.0"


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"
    STOP_LIMIT = "stop_limit"


class IntentType(str, Enum):
    OPEN = "open"
    CLOSE = "close"
    MODIFY_SL_TP = "modify_sl_tp"
    CANCEL = "cancel"
    SET_SL_TP = "set_sl_tp"


class TimeInForce(str, Enum):
    GTC = "gtc"
    DAY = "day"
    IOC = "ioc"
    FOK = "fok"


class OrderIntent(BaseModel):
    schema_version: str = SCHEMA_VERSION
    event_id: str
    idempotency_key: str
    session_id: str
    account_id: str = "default"
    strategy_id: Optional[str] = None
    strategy_version: Optional[str] = None
    symbol: str
    event_type: IntentType
    event_time: str  # ISO-8601 UTC
    received_time: Optional[str] = None
    side: Optional[Side] = None
    order_type: OrderType = OrderType.MARKET
    requested_quantity: Optional[float] = None
    quantity_unit: str = "lots"
    requested_entry_price: Optional[float] = None
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    time_in_force: TimeInForce = TimeInForce.GTC
    expiry_time: Optional[str] = None
    parent_order_id: Optional[str] = None
    client_order_id: Optional[str] = None
    correlation_id: Optional[str] = None
    position_id: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class BrokerEventType(str, Enum):
    INTENT_RECEIVED = "intent_received"
    INTENT_ACCEPTED = "intent_accepted"
    INTENT_REJECTED = "intent_rejected"
    ORDER_PENDING = "order_pending"
    ORDER_ACTIVATED = "order_activated"
    STOP_TRIGGERED = "stop_triggered"
    EXIT_PENDING = "exit_pending"
    EXIT_FILLED = "exit_filled"
    FILL = "fill"
    PARTIAL_FILL = "partial_fill"
    SL_TP_SET = "sl_tp_set"
    SL_TP_MODIFIED = "sl_tp_modified"
    CANCELLED = "cancelled"
    POSITION_CLOSED = "position_closed"
    SL_HIT = "sl_hit"
    TP_HIT = "tp_hit"
    COMMISSION = "commission"
    SWAP = "swap"
    BALANCE_CHANGE = "balance_change"
    MARGIN_WARNING = "margin_warning"
    STOP_OUT = "stop_out"
    AMBIGUITY_FLAG = "ambiguity_flag"


class BrokerEvent(BaseModel):
    schema_version: str = SCHEMA_VERSION
    event_id: str
    session_id: str
    account_id: str
    event_type: BrokerEventType
    event_time: str
    symbol: Optional[str] = None
    side: Optional[Side] = None
    order_id: Optional[str] = None
    position_id: Optional[str] = None
    client_order_id: Optional[str] = None
    correlation_id: Optional[str] = None
    originating_intent_id: Optional[str] = None
    price: Optional[float] = None
    quantity: Optional[float] = None
    commission: Optional[float] = None
    swap: Optional[float] = None
    profit: Optional[float] = None
    balance: Optional[float] = None
    equity: Optional[float] = None
    reason_code: Optional[str] = None
    ambiguity: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)
