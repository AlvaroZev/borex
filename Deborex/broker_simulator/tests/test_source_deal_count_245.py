"""Regression: 245 date-rows under Deals = 220 deals + 25 open-position residue."""
from __future__ import annotations

from pathlib import Path

import pytest

from parse_mt5_html_report import TableParser, _is_date, filter_from, parse_deals, split_sections

HTML = Path(r"C:\Users\azeva\OneDrive\Documentos\ReportHistory-53074439.html")


@pytest.mark.skipif(not HTML.is_file(), reason="HTML report not present offline")
def test_deal_section_245_splits_into_220_deals_and_25_open_residue():
    raw = HTML.read_bytes()
    text = raw.decode("utf-16")
    p = TableParser()
    p.feed(text)
    deal_rows = split_sections(p.rows)["Deals"]
    cutoff = "2026.10.05"
    date_f = [r for r in deal_rows if r and _is_date(r[0]) and r[0][:10] >= cutoff]
    short = [r for r in date_f if len(r) < 14]
    parsed = filter_from(parse_deals(deal_rows), "time", cutoff)
    assert len(date_f) == 245
    assert len(short) == 25
    assert len(parsed) == 220
    assert len(short) + len(parsed) == 245
