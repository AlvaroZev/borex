# Fidelity residuals after MT5 Oct2026 bar extend

## Data pull

- Script: `tools/extend_utc_v2_oct2026.py`
- Inventory: `MT5_EXTEND_OCT2026_20261010_033508.json`
- Result: 60/60 symbols M1+H1 cover through **2026-10-09**; `market_covers_oct5=true`
- Connection: Mirror readonly `copy_rates` only (login 53074439)

## Replay

| Run | Status | D_net_pct | Notes |
|-----|--------|-----------|-------|
| `broker_simulator_20261010_033523` | FAIL_FIDELITY | ~98% | Pre FX-parse fix (`USDMXN`→`USDMN` stripped all `X`) |
| `broker_simulator_20261010_033834` | FAIL_FIDELITY | ~38% | After `_split` + quote→USD conversion |

Matched 91/97; 6 unmatched actual (sim never closed — mostly path never touched SL/TP in M1).

## Fixes landed

1. `instruments._split`: stop stripping every `X` (broke `USDMXN`, etc.)
2. `engine._quote_to_usd`: USDXXX via exit; crosses via `USD{quote}` / `{quote}USD` mids

## Honest residual (blocks 0.1%)

M1 OHLC from utc_v2 often **never reaches** broker SL/close extrema (exotics + rollover minutes). Examples:

- NOKJPY sell SL 16.569 / broker close 16.622 — M1 window max high ≈ 16.55
- GBPSEK sell SL 13.282 / broker close 13.301 — M1 window max high ≈ 13.265

~25/97 positions close **beyond** reported SL (gap / stop / cleanup). Sim then either misses SL and later hits TP, or fills SL later on a milder path → large TP false-wins dominate abs error (~$1000 of ~$1641).

Also: open fills use bar mid (basis unknown); swap=0; 6 forced/end-path closes.

**Verdict:** ground-truth bars now exist; 0.1% gate still **FAIL** due to M1 extrema ≠ broker fill path, not missing calendar coverage.
