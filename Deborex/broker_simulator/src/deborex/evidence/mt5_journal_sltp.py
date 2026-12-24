"""Parse MT5 terminal journal logs for accepted SL/TP modifications (offline).

Journal files are typically UTF-16. Trade-history HTML export times in this cohort
align to journal timestamps by an empirical +8h offset (verified by matching deal
open times for the same tickets). Both raw and aligned timestamps are retained.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional


MODIFY_ARROW = re.compile(
    r"(?P<status>accepted\s+)?modify\s+#(?P<ticket>\d+)\s+(?P<side>buy|sell)\s+"
    r"(?P<vol>[0-9.]+)\s+(?P<symbol>[A-Za-z]+)\s+"
    r"sl:\s*(?P<old_sl>[0-9.]+),\s*tp:\s*(?P<old_tp>[0-9.]+)\s*->\s*"
    r"sl:\s*(?P<new_sl>[0-9.]+),\s*tp:\s*(?P<new_tp>[0-9.]+)",
    re.I,
)
MODIFY_DONE = re.compile(
    r"modify\s+#(?P<ticket>\d+)\s+(?P<side>buy|sell)\s+(?P<vol>[0-9.]+)\s+(?P<symbol>[A-Za-z]+)\s*"
    r"->\s*sl:\s*(?P<new_sl>[0-9.]+),\s*tp:\s*(?P<new_tp>[0-9.]+)\s+done",
    re.I,
)
LINE_RE = re.compile(
    r"^(?P<code>\S+)\t(?P<sev>\d+)\t(?P<tod>\d{2}:\d{2}:\d{2}\.\d+)\t(?P<channel>[^\t]+)\t(?P<body>.*)$"
)

# Empirical: report/deal clock − journal clock ≈ +8h for this terminal/account cohort.
DEFAULT_JOURNAL_TO_REPORT_OFFSET = timedelta(hours=8)


def read_mt5_journal_text(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        return data.decode("utf-16", errors="ignore")
    if b"\x00" in data[:200]:
        return data.decode("utf-16-le", errors="ignore")
    return data.decode("utf-8", errors="ignore")


@dataclass(frozen=True)
class JournalSlTpModification:
    source_path: str
    source_line: int
    journal_date: str  # YYYY-MM-DD from filename
    journal_time_of_day: str  # HH:MM:SS.mmm
    record_kind: str  # modify_request | accepted_modify | modify_done
    confirmation_status: str
    ticket: str
    symbol: str
    side: str
    volume: float
    old_sl: Optional[float]
    old_tp: Optional[float]
    new_sl: float
    new_tp: float
    raw_journal_timestamp: str
    aligned_report_clock_timestamp: str
    alignment_offset_hours: float
    body_preview: str

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_journal_dt(date_s: str, tod: str) -> datetime:
    # tod like 18:00:27.246
    if "." in tod:
        base, ms = tod.split(".", 1)
        ms = (ms + "000000")[:6]
        dt = datetime.strptime(f"{date_s} {base}", "%Y-%m-%d %H:%M:%S")
        return dt.replace(microsecond=int(ms), tzinfo=timezone.utc)
    dt = datetime.strptime(f"{date_s} {tod}", "%Y-%m-%d %H:%M:%S")
    return dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def iter_journal_sltp_modifications(
    path: Path,
    *,
    journal_date: Optional[str] = None,
    alignment_offset: timedelta = DEFAULT_JOURNAL_TO_REPORT_OFFSET,
) -> Iterator[JournalSlTpModification]:
    """Yield modification records from one MT5 journal log file."""
    name = path.name
    if journal_date is None:
        # 20261009.log → 2026-10-09
        if len(name) >= 8 and name[:8].isdigit():
            journal_date = f"{name[:4]}-{name[4:6]}-{name[6:8]}"
        else:
            raise ValueError(f"Cannot infer journal date from {name}")
    text = read_mt5_journal_text(path)
    offset_h = alignment_offset.total_seconds() / 3600.0
    for i, line in enumerate(text.splitlines(), 1):
        lm = LINE_RE.match(line)
        tod = lm.group("tod") if lm else "00:00:00.000"
        body = lm.group("body") if lm else line
        m = MODIFY_ARROW.search(line)
        if m:
            kind = "accepted_modify" if m.group("status") else "modify_request"
            raw_dt = _parse_journal_dt(journal_date, tod)
            aligned = raw_dt + alignment_offset
            yield JournalSlTpModification(
                source_path=str(path),
                source_line=i,
                journal_date=journal_date,
                journal_time_of_day=tod,
                record_kind=kind,
                confirmation_status="accepted" if kind == "accepted_modify" else "request",
                ticket=m.group("ticket"),
                symbol=m.group("symbol").upper(),
                side=m.group("side").lower(),
                volume=float(m.group("vol")),
                old_sl=float(m.group("old_sl")),
                old_tp=float(m.group("old_tp")),
                new_sl=float(m.group("new_sl")),
                new_tp=float(m.group("new_tp")),
                raw_journal_timestamp=_iso(raw_dt),
                aligned_report_clock_timestamp=_iso(aligned),
                alignment_offset_hours=offset_h,
                body_preview=body[:300],
            )
            continue
        m2 = MODIFY_DONE.search(line)
        if m2:
            raw_dt = _parse_journal_dt(journal_date, tod)
            aligned = raw_dt + alignment_offset
            yield JournalSlTpModification(
                source_path=str(path),
                source_line=i,
                journal_date=journal_date,
                journal_time_of_day=tod,
                record_kind="modify_done",
                confirmation_status="done_ack",
                ticket=m2.group("ticket"),
                symbol=m2.group("symbol").upper(),
                side=m2.group("side").lower(),
                volume=float(m2.group("vol")),
                old_sl=None,
                old_tp=None,
                new_sl=float(m2.group("new_sl")),
                new_tp=float(m2.group("new_tp")),
                raw_journal_timestamp=_iso(raw_dt),
                aligned_report_clock_timestamp=_iso(aligned),
                alignment_offset_hours=offset_h,
                body_preview=body[:300],
            )


def load_accepted_modifications_from_journals(
    log_paths: list[Path],
    *,
    alignment_offset: timedelta = DEFAULT_JOURNAL_TO_REPORT_OFFSET,
) -> list[JournalSlTpModification]:
    rows: list[JournalSlTpModification] = []
    for p in log_paths:
        rows.extend(
            r
            for r in iter_journal_sltp_modifications(p, alignment_offset=alignment_offset)
            if r.record_kind == "accepted_modify"
        )
    rows.sort(key=lambda r: (r.aligned_report_clock_timestamp, r.ticket, r.source_line))
    return rows
