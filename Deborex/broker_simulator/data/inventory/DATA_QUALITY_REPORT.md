# Data Quality Report — Deborex (updated Iter2)

> Prior discovery copy preserved under the iter2 run as `DATA_QUALITY_REPORT_PRE_ITER2.md`.

## Broker HTML (outcomes)

- File: `ReportHistory-53074439.html` (UTF-16 LE)
- SHA256: `89b467523651e331468707d9e5c049dba8d8f93b9a47c84e40ea1e3a48c8d918`
- Account: 53074439 USD ICMarketsSC-Demo hedge
- Cutoff rule: **position/order/deal calendar date ≥ 2026.10.05** (open_time / open_time / time)
- Positions ≥ cutoff (closed): **97**
- Orders ≥ cutoff: **219**
- Deals ≥ cutoff (authoritative parsed): **220**
- Note on **245**: date-prefixed rows under the Deals banner ≥ cutoff include **25 open-position residue rows** (<14 cells). Parser correctly skips them. 220+25=245.

## Market data (inputs)

- Root: `data/cache/mt5/utc_v2`
- Symbols with 1m+1h: **60**
- Max 1m timestamp observed: **2026-10-09 23:59 UTC**
- Max 1h timestamp observed: **2026-10-09 23:00 UTC**
- Covers 2026-10-05+: **YES** (extended offline into frozen cache; do not re-fetch in Iter2)

## Price basis

- utc_v2 OHLC basis: **unknown** (not proven bid/ask/mid from local evidence)

## Open at report boundary

- 25 entry deals ≥ cutoff without a closed Positions row → open/censored positions, not missing exits.
