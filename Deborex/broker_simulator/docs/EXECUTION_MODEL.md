# Execution Model

## Market opens

1. Resolve mid from last `1m` (else `1h`) close at/before `event_time`.
2. Convert mid → bid/ask using `BrokerProfile` spread + `bar_price_basis`.
3. Buy fills at ask; sell fills at bid; optional constant slippage.
4. Charge opening commission (`commission_per_lot_per_side * lots`).
5. Attach SL/TP if provided; later `modify_sl_tp` may update levels.

## M1 SL/TP

For each open position, scan M1 bars with `timestamp > open_time` in order:

- Buy: SL if `low <= sl`; TP if `high >= tp`
- Sell: SL if `high >= sl`; TP if `low <= tp`
- Gap-at-open: if `gap_fill_at_open` and open is beyond level → fill at open, flag gap
- **Both SL and TP touched in same M1 bar**: emit `ambiguity_flag`; apply
  `both_touch_policy` (`sl_first` default). This is a documented assumption, not
  proven universal broker law.

Missing M1 store → `ambiguity_flag` / `no_m1_data` (no fabricated bars).

## Unsupported

Limit/stop pending activation paths are rejected visibly until evidenced and implemented.
Partial fills are not simulated unless data shows them.

## Price basis warning

`data/cache/mt5/utc_v2` bars are labeled **unknown** basis. Do not invent spread
solely to match historical net P&L. Spread must come from independent evidence.
