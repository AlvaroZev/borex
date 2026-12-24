# Accounting Model

## Ledger components

- **Balance**: cash after commissions, realized PnL, swaps
- **Commission**: per-side `commission_per_lot_per_side * lots` (ICMarkets demo evidence ≈ 3.5 USD/lot/side)
- **Swap**: modeled as 0 until overnight schedule is evidenced from deals
- **Gross PnL**: contract_size × lots × price diff, converted to account currency (USD)
- **Net PnL**: gross + open_commission + close_commission + swap

## FX conversion

| Case | Conversion |
|------|------------|
| Quote = USD | PnL already USD |
| Base = USD (USDXXX) | quote PnL / exit |
| XXXJPY | quote PnL / USDJPY mid when available; else flagged limitation |

## Reconciliation formulas

\[
G=\max(\sum|A_i|,1),\quad
D_{net}=|\sum S_i-\sum A_i|/G,\quad
D_{trade}=\sum|S_i-A_i|/G
\]

Strict gate: both \(D_{net}<0.001\) and \(D_{trade}<0.001\) on eligible matched cohort.
