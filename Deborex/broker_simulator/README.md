# Deborex Broker Simulator

High-fidelity, **strategy-independent** offline broker execution simulator.

## Constraints

- Offline only — no MT5 / live broker connections
- No strategy logic inside the engine
- External programs submit versioned `OrderIntent` events via API/CLI
- Deterministic replay given identical bars, intents, profile, and engine version

## Layout

```
broker_simulator/
  docs/           Architecture, API, schemas, execution & accounting models
  src/deborex/    Python package (market data, engine, ledger, reconcile)
  services/       Thin service entrypoints / Docker wiring
  tools/          Import & inventory utilities
  tests/          Unit, integration, reconciliation tests
  data/           Frozen imports & fixtures (not live feeds)
  clients/        External-client examples (no strategy imports)
```

## Quick start (dev)

```bash
cd Deborex/broker_simulator
python -m pip install -e ".[dev]"
pytest -q
python -m deborex.cli --help
```

See `docs/ARCHITECTURE.md` for the service boundaries and validation workflow.
