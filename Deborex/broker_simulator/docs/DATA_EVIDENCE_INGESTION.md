# Data Evidence Ingestion Contract

## Purpose

Allow a human operator to drop **offline** evidence files into the repo and have Deborex validate/parse them into versioned manifests — **without** changing engine internals or connecting to MT5/brokers.

M1/H1-only research remains the default. Evidence packs are **optional**. Fidelity claims must disclose whether ticks/spreads/mods/financing were present.

## Layout (recommended)

```
Deborex/broker_simulator/data/evidence/<dataset_id>/
  quotes.csv
  spreads.csv
  sltp_modifications.csv
  financing.csv
  MANIFEST_quotes.json      # written by ingest
  MANIFEST_spreads.json
  ...
```

## API

```python
from pathlib import Path
from deborex.evidence import (
    ingest_quotes_csv,
    ingest_spreads_csv,
    ingest_sltp_mods_csv,
    ingest_financing_csv,
)

rows, man = ingest_quotes_csv(Path(".../quotes.csv"))
man.to_json(Path(".../MANIFEST_quotes.json"))
```

Each ingest:

1. Reads local CSV only.
2. Validates types / required fields.
3. Normalizes symbols and timestamps.
4. Detects duplicates / crossed quotes (quotes).
5. Rejects invalid rows (counted, not silent).
6. Sorts deterministically.
7. Returns `(rows, EvidenceManifest)` with source SHA256.

## Engine coupling (future, not required for M1 mode)

- Quotes: optional path scanner for SL/TP when denser than M1.
- Spreads: optional `BrokerProfile.spread_by_symbol` population from **measured** rows only when explicitly loaded.
- SL/TP mods: feed `MODIFY_SL_TP` intents in time order (requests), never broker `[sl]/[tp]` outcomes as inputs.
- Financing: populate `swap_schedule_usd_per_lot_night` from independent rate cards — not from the validation trades' realized swap field.

## Hard rules

- No network.
- No synthesizing bid/ask from OHLC.
- No per-trade outcome memorization.
- Schema version pinned in every row (`1.0.0`).
