# Event Schema

See Pydantic models in `src/deborex/schemas.py`.

## OrderIntent (inputs)

Key fields: `schema_version`, `event_id`, `idempotency_key`, `session_id`, `symbol`,
`event_type` (`open|close|modify_sl_tp|set_sl_tp|cancel`), `event_time` (UTC ISO),
`side`, `order_type`, `requested_quantity`, `stop_loss`, `take_profit`,
`client_order_id`, `position_id`, `metadata`.

## BrokerEvent (outputs)

Types include: `intent_received`, `intent_accepted`, `intent_rejected`, `fill`,
`sl_tp_set`, `sl_tp_modified`, `sl_hit`, `tp_hit`, `position_closed`,
`commission`, `ambiguity_flag`, …

Every event carries stable IDs, timestamps, optional price/qty, `reason_code`,
and `ambiguity` when M1 OHLC cannot uniquely determine the tick path.

## Time semantics

| Clock | Meaning |
|-------|---------|
| `event_time` | When the intent is eligible for processing (strategy/broker submission time) |
| bar `timestamp` | Bar open time (utc_v2 convention) |
| fill time | Time of the M1 bar that first validates the fill, or intent time for market opens |

Internal representation is UTC. MT5 HTML exports (`2026.10.05 22:00:30`) are converted explicitly.
