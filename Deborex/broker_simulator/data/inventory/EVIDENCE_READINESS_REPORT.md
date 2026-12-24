# Evidence Readiness Report (Iter3)

## Status

Deborex can run **M1/H1-only** research today with disclosed fidelity limits.

Optional offline evidence packs are **ingest-ready** via `deborex.evidence` (schema v1.0.0). **No files have been fetched**; contracts are empty until an operator supplies CSVs.

## Capability matrix

| Evidence | Schema | Ingest | Engine auto-use | Status |
|----------|--------|--------|-----------------|--------|
| Bid/ask ticks | yes | `ingest_quotes_csv` | not wired (optional future scanner) | **ready to import** |
| Spreads | yes | `ingest_spreads_csv` | not auto-applied (profile remains explicit) | **ready to import** |
| SL/TP modifications | yes | `ingest_sltp_mods_csv` | `MODIFY_SL_TP` intent exists; no HTML stream | **ready to import** |
| Financing schedule | yes | `ingest_financing_csv` | `swap_model` + schedule fields exist; default zero | **ready to import** |

## Docs

- `docs/DATA_EVIDENCE_INGESTION.md`
- `docs/DATA_EVIDENCE_SCHEMAS.md`

## Tests

`tests/test_evidence_ingest.py` — parse, sort, dedupe, crossed quotes, measured vs model, request vs outcome, side normalization.

## Highest-value offline files to improve fidelity

1. Tick/quote path around exotic SL events (NOKJPY, NOKSEK, GBPSEK, …).
2. Measured spread samples with stated price basis.
3. SL/TP modification event stream for Oct 5–9 cohort positions.
4. Independent swap rate card (not per-trade realized swap from the same cohort).
