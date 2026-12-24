# Deborex Broker Simulator — Architecture

## Goal

A **strategy-independent** offline broker execution simulator that:

1. Replays historical order intents against historical H1/M1 bars.
2. Reproduces broker fills, SL/TP, costs, and account accounting.
3. Exposes a versioned public contract so external strategy programs never import engine internals.

## Services

| Service | Responsibility |
|---------|----------------|
| **Market Data** | Load/normalize frozen H1/M1 parquet; inventory, hashes, gap detection. Never fabricates bars. |
| **Broker Simulation** | Accept `OrderIntent`, maintain orders/positions, M1 intrabar execution, emit `BrokerEvent`. |
| **Ledger / Reconciliation** | Auditable trades + compare to independent broker exports (MT5 HTML). |
| **Run Controller (CLI)** | Pin profile + data version, replay intents, write run artifacts. |

Strategy signal generation lives only under `Deborex/strategies/` (or any external process) and talks to the broker via intents.

## Non-goals

- No MT5 / live broker connectivity.
- No AlexG10 (or any) strategy logic inside the engine.
- No per-trade rule patches to force P&L matches.

## Determinism

Identical `(bars, intents, BrokerProfile, ENGINE_VERSION, event order)` ⇒ identical events and ledger.

Same-timestamp tie-break: `(event_time ASC, event_id ASC)`.

## Validation workflows

- **A — Replay**: import broker Orders → intents → simulate → reconcile Positions/Deals.
- **B — External strategy**: any client posts intents to the same engine API/CLI.
