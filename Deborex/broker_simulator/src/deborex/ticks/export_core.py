"""Chunked read-only tick export core.

MT5 is never imported here. Callers inject a client that implements
`copy_ticks_range(symbol, date_from, date_to, flags) -> list|None|raises`.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

import pandas as pd

from deborex.timeutil import parse_ts, to_iso
from deborex.ticks.intervals import day_chunks


# Documented MetaTrader5 constant; mirrored so we do not import MetaTrader5.
COPY_TICKS_ALL = 0  # MetaTrader5.COPY_TICKS_ALL


class TickClient(Protocol):
    def copy_ticks_range(
        self,
        symbol: str,
        date_from: datetime,
        date_to: datetime,
        flags: int,
    ) -> Any:
        """Return list/ndarray of tick rows, empty sequence, or raise on API error."""
        ...


@dataclass
class ChunkSpec:
    symbol: str
    start_utc: str
    end_utc: str
    chunk_id: str

    @staticmethod
    def make(symbol: str, start_utc: str, end_utc: str) -> "ChunkSpec":
        """Build a filesystem-safe chunk id without corrupting symbols that contain Z.

        Previously the whole id had ``Z`` stripped to sanitize ISO timestamps, which
        turned ``EURZAR``→``EURAR``, ``NZDUSD``→``NDUSD``, ``USDCZK``→``USDCK``,
        ``EURNZD``→``EURND``. Only the timestamp suffix is sanitized; the symbol
        prefix is preserved verbatim.
        """
        # start_utc like 2026-10-06T06:59:13Z → date + HHMM
        start_date = start_utc[:10]
        end_date = end_utc[:10]
        hhmm = f"{start_utc[11:13]}{start_utc[14:16]}"
        hhmm = hhmm.replace(":", "").replace("+", "").replace("Z", "")
        safe = f"{symbol}_{start_date}_{end_date}_{hhmm}"
        return ChunkSpec(symbol=symbol, start_utc=start_utc, end_utc=end_utc, chunk_id=safe)


@dataclass
class ChunkResult:
    chunk_id: str
    symbol: str
    start_utc: str
    end_utc: str
    status: str  # completed | empty | unavailable | error | skipped_exists
    n_ticks: int = 0
    raw_path: Optional[str] = None
    sha256: Optional[str] = None
    error: Optional[str] = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ExportManifest:
    schema_version: str = "1.0.0"
    created_utc: str = ""
    destination: str = ""
    expected_server_verified: bool = False
    expected_account_verified: bool = False
    # Never store raw account login — only verification outcome + non-sensitive meta
    connection_metadata: dict = field(default_factory=dict)
    max_total_bytes: int = 0
    max_chunk_ticks: int = 0
    chunks: list[dict] = field(default_factory=list)
    total_ticks: int = 0
    total_bytes: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomic replace with Windows/OneDrive-friendly retries on PermissionError."""
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        last_err: Exception | None = None
        for attempt in range(12):
            try:
                os.replace(tmp, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.05 * (2 ** min(attempt, 5)))
            except OSError as exc:
                # WinError 5 / sharing violation variants
                if getattr(exc, "winerror", None) not in (5, 32) and exc.errno not in (13,):
                    raise
                last_err = exc
                time.sleep(0.05 * (2 ** min(attempt, 5)))
        if last_err is not None:
            # Last resort: direct overwrite (still flushed) if replace remains locked.
            with path.open("wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.unlink(tmp)
            except OSError:
                pass
            tmp = ""
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def _tick_row_to_dict(row: Any, source_order: int) -> dict:
    """Normalize MT5 tick row (namedtuple / dict / ndarray record) to plain dict."""
    if isinstance(row, dict):
        d = dict(row)
    elif hasattr(row, "_asdict"):
        d = dict(row._asdict())
    elif hasattr(row, "dtype") and getattr(row.dtype, "names", None):
        d = {name: row[name].item() if hasattr(row[name], "item") else row[name] for name in row.dtype.names}
    else:
        # positional fallback for (time, bid, ask, last, volume, time_msc, flags, volume_real)
        keys = ["time", "bid", "ask", "last", "volume", "time_msc", "flags", "volume_real"]
        d = {}
        for i, k in enumerate(keys):
            if i < len(row):
                d[k] = row[i]
    d["source_row_order"] = source_order
    return d


def record_identity(d: dict) -> tuple:
    return (
        d.get("time_msc"),
        d.get("time"),
        d.get("bid"),
        d.get("ask"),
        d.get("last"),
        d.get("volume"),
        d.get("volume_real"),
        d.get("flags"),
    )


def dedupe_overlap(prev_rows: list[dict], next_rows: list[dict]) -> tuple[list[dict], int]:
    """Remove confirmed duplicate overlap from next_rows using full record identity."""
    if not prev_rows or not next_rows:
        return next_rows, 0
    prev_ids = {record_identity(r) for r in prev_rows}
    kept = []
    n_dup = 0
    for r in next_rows:
        if record_identity(r) in prev_ids:
            n_dup += 1
            continue
        kept.append(r)
    return kept, n_dup


class PreflightError(RuntimeError):
    pass


def preflight_check(
    *,
    actual_server: str,
    expected_server: str,
    actual_login: int | str,
    expected_login: int | str,
) -> dict:
    """Verify operator expectations. Never returns account id into export manifests."""
    server_ok = (actual_server or "").strip() == (expected_server or "").strip()
    login_ok = str(actual_login).strip() == str(expected_login).strip()
    if not server_ok:
        raise PreflightError(
            f"Server mismatch: connected={actual_server!r} expected={expected_server!r}"
        )
    if not login_ok:
        raise PreflightError("Expected account identifier mismatch — export aborted")
    return {
        "expected_server_verified": True,
        "expected_account_verified": True,
        "server_name": actual_server,
        # trade mode / company if available later — no login number
        "account_login_recorded": False,
    }


def plan_chunks(symbol_intervals: list[dict]) -> list[ChunkSpec]:
    out: list[ChunkSpec] = []
    for si in symbol_intervals:
        for a, b in day_chunks(si["start_utc"], si["end_utc"]):
            out.append(ChunkSpec.make(si["symbol"], a, b))
    return out


def export_chunks(
    client: TickClient,
    chunks: list[ChunkSpec],
    *,
    dest: Path,
    force: bool = False,
    max_chunk_ticks: int = 5_000_000,
    max_total_bytes: int = 8_000_000_000,
    connection_metadata: Optional[dict] = None,
    flags: int = COPY_TICKS_ALL,
) -> ExportManifest:
    """Execute chunked export with resume, atomic writes, and size guards.

    Empty API results are recorded as status=empty (not proof of no market activity).
    API exceptions → status=error. Existing completed chunks are skipped unless force.
    """
    dest = Path(dest)
    raw_dir = dest / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = dest / "EXPORT_MANIFEST.json"
    prior: dict[str, dict] = {}
    if manifest_path.is_file() and not force:
        try:
            prior_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            for c in prior_doc.get("chunks") or []:
                if c.get("status") == "completed" and c.get("chunk_id"):
                    prior[c["chunk_id"]] = c
        except (json.JSONDecodeError, OSError):
            pass

    man = ExportManifest(
        created_utc=to_iso(pd.Timestamp.now(tz="UTC")),
        destination=str(dest.resolve()),
        expected_server_verified=bool((connection_metadata or {}).get("expected_server_verified")),
        expected_account_verified=bool((connection_metadata or {}).get("expected_account_verified")),
        connection_metadata={
            k: v
            for k, v in (connection_metadata or {}).items()
            if k
            not in (
                "login",
                "account",
                "account_login",
                "expected_login",
                "password",
            )
        },
        max_total_bytes=max_total_bytes,
        max_chunk_ticks=max_chunk_ticks,
        notes=[
            "Empty API result ≠ proof broker had no ticks.",
            "Raw account identifier is never written to this manifest.",
            "Resume skips completed chunks unless --force.",
        ],
    )

    total_bytes = 0
    total_ticks = 0
    last_rows_by_symbol: dict[str, list[dict]] = {}

    for spec in chunks:
        out_path = raw_dir / f"{spec.chunk_id}.json"
        if spec.chunk_id in prior and not force:
            prev = prior[spec.chunk_id]
            man.chunks.append({**prev, "status": "skipped_exists"})
            total_ticks += int(prev.get("n_ticks") or 0)
            if prev.get("raw_path") and Path(prev["raw_path"]).is_file():
                total_bytes += Path(prev["raw_path"]).stat().st_size
            continue
        if out_path.is_file() and not force:
            h = sha256_file(out_path)
            n = 0
            try:
                n = len(json.loads(out_path.read_text(encoding="utf-8")).get("ticks") or [])
            except (json.JSONDecodeError, OSError):
                pass
            cr = ChunkResult(
                chunk_id=spec.chunk_id,
                symbol=spec.symbol,
                start_utc=spec.start_utc,
                end_utc=spec.end_utc,
                status="skipped_exists",
                n_ticks=n,
                raw_path=str(out_path),
                sha256=h,
                notes=["Existing file retained; use --force to overwrite"],
            )
            man.chunks.append(cr.to_dict())
            total_ticks += n
            total_bytes += out_path.stat().st_size
            continue

        t0 = parse_ts(spec.start_utc).to_pydatetime()
        t1 = parse_ts(spec.end_utc).to_pydatetime()
        if t0.tzinfo is None:
            t0 = t0.replace(tzinfo=timezone.utc)
        if t1.tzinfo is None:
            t1 = t1.replace(tzinfo=timezone.utc)

        try:
            raw = client.copy_ticks_range(spec.symbol, t0, t1, flags)
        except Exception as exc:  # noqa: BLE001 — distinguish API error from empty
            cr = ChunkResult(
                chunk_id=spec.chunk_id,
                symbol=spec.symbol,
                start_utc=spec.start_utc,
                end_utc=spec.end_utc,
                status="error",
                error=f"{type(exc).__name__}: {exc}",
                notes=["API error — not treated as empty market"],
            )
            man.chunks.append(cr.to_dict())
            _write_manifest(manifest_path, man, total_ticks, total_bytes)
            raise

        if raw is None:
            cr = ChunkResult(
                chunk_id=spec.chunk_id,
                symbol=spec.symbol,
                start_utc=spec.start_utc,
                end_utc=spec.end_utc,
                status="unavailable",
                notes=["API returned None — unavailable, not empty"],
            )
            payload = {
                "symbol": spec.symbol,
                "start_utc": spec.start_utc,
                "end_utc": spec.end_utc,
                "status": "unavailable",
                "ticks": [],
                "source_server": (connection_metadata or {}).get("server_name"),
            }
            data = json.dumps(payload, indent=2, default=str).encode("utf-8")
            if total_bytes + len(data) > max_total_bytes:
                raise RuntimeError("max_total_bytes exceeded")
            atomic_write_bytes(out_path, data)
            cr.raw_path = str(out_path)
            cr.sha256 = sha256_file(out_path)
            man.chunks.append(cr.to_dict())
            total_bytes += len(data)
            _write_manifest(manifest_path, man, total_ticks, total_bytes)
            continue

        rows = []
        for i, row in enumerate(list(raw)):
            rows.append(_tick_row_to_dict(row, i))
        if len(rows) > max_chunk_ticks:
            raise RuntimeError(
                f"Chunk {spec.chunk_id} has {len(rows)} ticks > max_chunk_ticks={max_chunk_ticks}"
            )

        # Overlap dedupe vs previous completed chunk for same symbol
        prev = last_rows_by_symbol.get(spec.symbol) or []
        rows, n_dup = dedupe_overlap(prev, rows)
        if rows:
            last_rows_by_symbol[spec.symbol] = rows[-min(len(rows), 500) :]

        status = "empty" if not rows else "completed"
        payload = {
            "symbol": spec.symbol,
            "start_utc": spec.start_utc,
            "end_utc": spec.end_utc,
            "status": status,
            "flags_request": flags,
            "source_server": (connection_metadata or {}).get("server_name"),
            "n_overlap_duplicates_removed": n_dup,
            "ticks": rows,
            "notes": (
                ["Empty result is not proof of no ticks"]
                if status == "empty"
                else [f"Removed {n_dup} confirmed overlap duplicates"]
                if n_dup
                else []
            ),
        }
        data = json.dumps(payload, indent=2, default=str).encode("utf-8")
        if total_bytes + len(data) > max_total_bytes:
            raise RuntimeError("max_total_bytes exceeded before write")
        atomic_write_bytes(out_path, data)
        h = sha256_file(out_path)
        cr = ChunkResult(
            chunk_id=spec.chunk_id,
            symbol=spec.symbol,
            start_utc=spec.start_utc,
            end_utc=spec.end_utc,
            status=status,
            n_ticks=len(rows),
            raw_path=str(out_path),
            sha256=h,
            notes=payload["notes"],
        )
        man.chunks.append(cr.to_dict())
        total_ticks += len(rows)
        total_bytes += out_path.stat().st_size
        _write_manifest(manifest_path, man, total_ticks, total_bytes)

    _write_manifest(manifest_path, man, total_ticks, total_bytes)
    return man


def _write_manifest(path: Path, man: ExportManifest, total_ticks: int, total_bytes: int) -> None:
    man.total_ticks = total_ticks
    man.total_bytes = total_bytes
    atomic_write_text(path, json.dumps(man.to_dict(), indent=2))
