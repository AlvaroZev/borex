# Data Evidence Schemas (v1.0.0)

Offline-only CSV imports. Schema version: `EVIDENCE_SCHEMA_VERSION = 1.0.0`.

Python models: `deborex.evidence.schemas`.

## Quote ticks (`quotes`)

| Column | Required | Notes |
|--------|----------|-------|
| timestamp_utc | yes | ISO-8601 UTC |
| symbol | yes | FX pair; `=X` accepted, normalized |
| bid | yes | float |
| ask | yes | float; `bid>ask` → quality_flag=crossed |
| source_id | yes | provenance |
| source_timestamp_precision | no | ms\|us\|ns\|unknown |
| sequence | no | int |
| quality_flag | no | ok\|suspect\|crossed\|gap |
| dataset_version | no | |
| dataset_hash | no | |

**Never** synthesize bid/ask from OHLC closes in the importer.

## Spreads (`spreads`)

| Column | Required | Notes |
|--------|----------|-------|
| symbol | yes | |
| spread | yes | ask−bid in price units |
| source_id | yes | |
| kind | yes | `measured` \| `model_assumption` only |
| timestamp_utc | no | |
| session | no | |
| bid / ask | no | |
| price_basis | no | bid\|ask\|mid\|unknown |
| confidence | no | |
| coverage_note | no | |
| sampling_frequency | no | |

## SL/TP modifications (`sltp_modifications`)

| Column | Required | Notes |
|--------|----------|-------|
| position_id | yes | |
| event_time_utc | yes | |
| event_type | yes | request\|accepted\|rejected\|unknown |
| source_id | yes | |
| order_id | no | |
| previous_sl / previous_tp | no | |
| requested_sl / requested_tp | no | strategy request |
| accepted_sl / accepted_tp | no | broker-accepted |
| is_broker_outcome | no | bool — keep requests ≠ outcomes |
| confidence | no | |

## Financing (`financing`)

| Column | Required | Notes |
|--------|----------|-------|
| symbol | yes | |
| side | yes | buy/sell (long/short normalized) |
| applicable_date | yes | YYYY-MM-DD or session id |
| rate | yes | |
| rate_unit | yes | e.g. usd_per_lot_per_night |
| source_id | yes | |
| currency | no | default USD |
| rollover_multiplier | no | default 1 |
| conversion_method | no | |
| dataset_version | no | |

Do **not** fit per-trade realized swap from the validation cohort into rates used to claim predictive accuracy on that same cohort.
