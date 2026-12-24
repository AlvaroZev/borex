"""Offline evidence ingest contract tests — no network."""
from __future__ import annotations

import csv
from pathlib import Path

from deborex.evidence import (
    ingest_financing_csv,
    ingest_quotes_csv,
    ingest_sltp_mods_csv,
    ingest_spreads_csv,
)


def test_quotes_parse_sort_dedupe_cross(tmp_path: Path):
    p = tmp_path / "quotes.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "timestamp_utc",
                "symbol",
                "bid",
                "ask",
                "source_id",
                "sequence",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "timestamp_utc": "2026-10-07T12:00:01Z",
                "symbol": "EURUSD",
                "bid": 1.1,
                "ask": 1.1002,
                "source_id": "fixture",
                "sequence": "2",
            }
        )
        w.writerow(
            {
                "timestamp_utc": "2026-10-07T12:00:00Z",
                "symbol": "EURUSD",
                "bid": 1.1,
                "ask": 1.1001,
                "source_id": "fixture",
                "sequence": "1",
            }
        )
        # duplicate
        w.writerow(
            {
                "timestamp_utc": "2026-10-07T12:00:00Z",
                "symbol": "EURUSD",
                "bid": 1.1,
                "ask": 1.1001,
                "source_id": "fixture",
                "sequence": "1",
            }
        )
        # crossed
        w.writerow(
            {
                "timestamp_utc": "2026-10-07T12:00:02Z",
                "symbol": "EURUSD",
                "bid": 1.2,
                "ask": 1.1,
                "source_id": "fixture",
                "sequence": "3",
            }
        )
        # invalid
        w.writerow(
            {
                "timestamp_utc": "bad",
                "symbol": "EURUSD",
                "bid": "x",
                "ask": "y",
                "source_id": "fixture",
                "sequence": "",
            }
        )
    rows, man = ingest_quotes_csv(p)
    assert man.n_rows == 3
    assert man.n_duplicates == 1
    assert man.n_rejected == 1
    assert man.n_crossed_quotes == 1
    assert rows[0].timestamp_utc.endswith("12:00:00Z") or "12:00:00" in rows[0].timestamp_utc
    assert rows[0].sequence == 1
    assert "never synthesized" in " ".join(man.notes).lower() or "never" in man.notes[0].lower()


def test_spreads_distinguish_measured_vs_model(tmp_path: Path):
    p = tmp_path / "spreads.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f, fieldnames=["symbol", "spread", "source_id", "kind", "price_basis"]
        )
        w.writeheader()
        w.writerow(
            {
                "symbol": "GBPSEK=X",
                "spread": "0.002",
                "source_id": "fixture",
                "kind": "measured",
                "price_basis": "unknown",
            }
        )
        w.writerow(
            {
                "symbol": "GBPSEK",
                "spread": "0.003",
                "source_id": "fixture",
                "kind": "model_assumption",
                "price_basis": "mid",
            }
        )
        w.writerow(
            {
                "symbol": "GBPSEK",
                "spread": "0.001",
                "source_id": "fixture",
                "kind": "invented",
                "price_basis": "mid",
            }
        )
    rows, man = ingest_spreads_csv(p)
    assert man.n_rows == 2
    assert man.n_rejected == 1
    assert {r.kind for r in rows} == {"measured", "model_assumption"}


def test_sltp_mods_preserve_request_vs_outcome(tmp_path: Path):
    p = tmp_path / "mods.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "position_id",
                "event_time_utc",
                "event_type",
                "requested_tp",
                "accepted_tp",
                "is_broker_outcome",
                "source_id",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "position_id": "1",
                "event_time_utc": "2026-10-06T01:00:00Z",
                "event_type": "request",
                "requested_tp": "1.2",
                "accepted_tp": "",
                "is_broker_outcome": "false",
                "source_id": "fixture",
            }
        )
        w.writerow(
            {
                "position_id": "1",
                "event_time_utc": "2026-10-06T01:00:01Z",
                "event_type": "accepted",
                "requested_tp": "1.2",
                "accepted_tp": "1.199",
                "is_broker_outcome": "true",
                "source_id": "fixture",
            }
        )
    rows, man = ingest_sltp_mods_csv(p)
    assert man.n_rows == 2
    assert rows[0].is_broker_outcome is False
    assert rows[1].is_broker_outcome is True
    assert rows[1].accepted_tp == 1.199


def test_financing_side_normalization(tmp_path: Path):
    p = tmp_path / "fin.csv"
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "symbol",
                "side",
                "applicable_date",
                "rate",
                "rate_unit",
                "source_id",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "symbol": "EURUSD",
                "side": "long",
                "applicable_date": "2026-10-07",
                "rate": "-0.5",
                "rate_unit": "usd_per_lot_per_night",
                "source_id": "fixture",
            }
        )
    rows, man = ingest_financing_csv(p)
    assert man.n_rows == 1
    assert rows[0].side == "buy"
