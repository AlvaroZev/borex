"""UTC time helpers — preserve raw strings when available."""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd


def parse_ts(value) -> pd.Timestamp:
    if isinstance(value, pd.Timestamp):
        t = value
    else:
        s = str(value).strip().replace(".", "-", 2) if isinstance(value, str) and value[:4].isdigit() and "." in value[:10] else value
        # MT5 export: 2026.10.05 22:00:30
        if isinstance(value, str) and len(value) >= 10 and value[4] == ".":
            s = value.replace(".", "-", 2)
        else:
            s = value
        t = pd.Timestamp(s)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    else:
        t = t.tz_convert("UTC")
    return t


def to_iso(ts) -> str:
    """UTC ISO-8601 with **always-present milliseconds**.

    Mixing sources that omit fractional seconds (e.g. MT5 export seconds) with
    sources that include them (e.g. journal ``HH:MM:SS.mmm``) breaks naive
    lexicographic sort: ``…T04:00:18.953Z`` sorts *before* ``…T04:00:18Z``
    because ``'.' < 'Z'``. Always emitting milliseconds keeps string order
    aligned with chronology for well-formed UTC ``Z`` stamps.
    """
    t = parse_ts(ts)
    # pandas/py3: timespec='milliseconds' → …:18.000+00:00
    try:
        s = t.isoformat(timespec="milliseconds")
    except TypeError:
        # Fallback for older pandas
        s = t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(t.microsecond / 1000):03d}+00:00"
    return s.replace("+00:00", "Z")


def mt5_export_to_iso(s: str) -> str:
    return to_iso(s)


def intent_sort_key(intent) -> tuple:
    """Chronological sort key for OrderIntent streams (parse time, not raw string)."""
    from deborex.schemas import IntentType  # local import avoids cycle at module load

    pri = {
        IntentType.OPEN: 0,
        IntentType.MODIFY_SL_TP: 1,
        IntentType.SET_SL_TP: 1,
        IntentType.CLOSE: 2,
        IntentType.CANCEL: 3,
    }.get(intent.event_type, 9)
    return (parse_ts(intent.event_time), pri, str(intent.event_id))
