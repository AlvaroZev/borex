"""Explicit Deborex execution modes — never blended silently."""
from __future__ import annotations

from enum import Enum


class ExecutionMode(str, Enum):
    """Per-session execution mode recorded in every run manifest."""

    QUOTE_REPLAY = "QUOTE_REPLAY"
    """Bid/ask quote path evidence required. No silent OHLC fallback."""

    BAR_ONLY_CAUSAL = "BAR_ONLY_CAUSAL"
    """Default for new research with OHLC only. Next eligible bar open after intent."""

    LEGACY_BAR_RECONCILIATION = "LEGACY_BAR_RECONCILIATION"
    """Exact Iter2/3 proxy (may use pre-intent bar open). Audit reproducibility only."""


MODE_DESCRIPTIONS = {
    ExecutionMode.QUOTE_REPLAY: (
        "Evidence-driven: first eligible bid/ask after order eligibility (+latency). "
        "No OHLC synthesis. Incomplete quote coverage → reject/flag, never silent bar fallback."
    ),
    ExecutionMode.BAR_ONLY_CAUSAL: (
        "Causal OHLC: fill reference = next M1 bar open strictly after eligibility. "
        "Never uses a bar open that precedes the intent. Not a reconstructed bid/ask."
    ),
    ExecutionMode.LEGACY_BAR_RECONCILIATION: (
        "Legacy Iter2/3 historical reconciliation proxy: incomplete-bar open / completed close. "
        "May use a price that occurred before intent. Not for new strategy backtests."
    ),
}
