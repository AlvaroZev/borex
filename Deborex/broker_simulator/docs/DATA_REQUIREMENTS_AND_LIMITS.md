# Data Requirements and Limits

## Independent broker outcomes (validation truth)

| Source | Path | Notes |
|--------|------|-------|
| MT5 Trade History HTML | `C:\Users\azeva\OneDrive\Documentos\ReportHistory-53074439.html` | Account `53074439` ICMarketsSC-Demo hedge USD. UTF-16 LE. |
| Cutoff | **2026.10.05 onward only** (per research owner) | Earlier rows retained for audit but excluded from strict cohort. |

Parsed imports live under `broker_simulator/data/imports/report_53074439/`.

Observed Oct5+ cohort (open_time ≥ 2026.10.05):

- Positions: 97 (closed)
- Orders: 219
- Deals: 220 authoritative (245 date-rows under Deals banner include 25 open-position residue rows)
- Open at report boundary: 25 entry deals without Positions row
- Symbols: 32 FX pairs
- Comments show `bx_h1|alexg10|...` opens, `borex_flat` / `bx_cleanup_pre_catchup` market closes, `[sl …]` broker exits

## Market data (inputs)

| Source | Path | Coverage (as of discovery) |
|--------|------|----------------------------|
| Borex MT5 parquet cache | `data/cache/mt5/utc_v2/{SYM}/{1m\|1h}.parquet` | 60 symbols; **max ≈ 2026-10-09** (extended via Mirror readonly `copy_rates`) |

### Coverage note (updated 2026-10-10)

Oct 2026 M1/H1 were pulled from MT5 Mirror (login 53074439, copy_rates only) into utc_v2. Inventory: `data/inventory/MT5_EXTEND_OCT2026_*.json`. All 60 symbols cover ≥ 2026-10-05.

Ongoing rule: prefer frozen offline files for fidelity gates; MT5 refresh is an explicit data-ops step, not part of normal replay.

## Price basis

utc_v2 basis is **unknown** (not labeled bid/ask/mid). Spread defaults to 0 until independently evidenced.

## Signal coverage

Orders/deals comments identify strategy tags but continuous signal-heartbeat coverage is not proven from this HTML alone. Absence of an order ≠ proof of no signal.
