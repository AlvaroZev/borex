# API Spec (v1.0.0)

Public boundary = versioned JSON schemas in `deborex.schemas` (`SCHEMA_VERSION=1.0.0`).

## CLI (current)

```bash
python -m deborex.cli inventory --cache-root <mt5_cache> --out <dir>
python -m deborex.cli replay \
  --orders-csv .../orders_from_cutoff.csv \
  --positions-csv .../positions_from_cutoff.csv \
  --cache-root data/cache/mt5 \
  --out data/runs/research
```

## HTTP surface (planned / stubbed)

`POST /v1/sessions` → `{session_id, profile_id, data_version}`  
`POST /v1/sessions/{id}/intents` → accepts `OrderIntent`, returns `BrokerEvent[]`  
`GET  /v1/sessions/{id}/events`  
`GET  /v1/sessions/{id}/positions`  
`GET  /v1/sessions/{id}/trades`  
`POST /v1/sessions/{id}/advance` `{until}` — process M1 until timestamp  

Errors are explicit rejects (`INTENT_REJECTED` with `reason_code`), never silent drops.

## Idempotency

`idempotency_key` must be unique per logical submission. Duplicates → reject `duplicate_idempotency_key`.
