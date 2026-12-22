"""Core ingestion logic shared by all four record types (sessions,
readiness events, scale weigh-ins, raw ECG recordings): hash verification,
raw write, idempotency check, and the parse-then-upsert step.

Factored out of the route handlers so it has no dependency on FastAPI/HTTP —
this is what makes reparse.py able to reuse the parse-then-upsert half
without pulling in a web framework. The route handlers (app/routes.py) are
thin adapters that turn HTTP request parts into calls here.

Steps 3-7 (see docs/sync-ingestion/SPEC.md "Request handling") are identical
across sessions/readiness/scale modulo which table/parser/id-field is
involved — `ingest_record` below is that shared shape, parameterized rather
than copy-pasted three times. `ingest_ecg` deliberately does *not* go through
`ingest_record` — see its own docstring for why (compressed-vs-decompressed
hashing, gunzip step, binary format). Each concrete `ingest_*` function is a
thin, type-specific wrapper so callers (routes.py) still get a natural,
concretely-typed API per endpoint.
"""

import gzip
import hashlib
import logging
import os
import shutil
import sqlite3
import tempfile
import traceback
import zlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from app.analysis import nearest_scale_weight_kg, resting_hr_7day_average
from app.config import RAW_DIR
from app.ecg_analysis import analyze_ecg_recording  # noqa: F401 — live patch point (worker/tests)
from app.parsing import (
    SessionParseError,
    parse_ecg_file,
    parse_readiness_file,
    parse_scale_weighin_file,
    parse_session_file,
)
from app.raw_store_lock import locked_raw_store
from app.storage import (
    ParsedEcg,
    ParsedReadiness,
    get_stored_content_hash,
    record_parse_failure,
    upsert_parsed_ecg,
    upsert_parsed_readiness,
    upsert_parsed_scale_weighin,
    upsert_parsed_session,
)

logger = logging.getLogger("mygymapp.ingestion")


class RawStoreConflictError(ValueError):
    """The database receipt and the existing raw file disagree."""


class HashMismatchError(ValueError):
    """The envelope's contentHash doesn't match the actual bytes received."""


@dataclass
class Envelope:
    record_id: str
    rel_path: str
    content_hash: str  # "sha256:<hex>", as received
    app_version: str
    client_sent_at: str
    # Readiness-only (SYNC.md "Daily step average"). The envelope is the
    # primary source for these two — always present as explicit JSON keys,
    # possibly null — see routes.py's extraction. None here means "no step
    # data available", not zero; never coerce to 0 (see ParsedReadiness).
    steps_avg_per_day: float | None = None
    steps_days_spanned: int | None = None
    # Readiness-only (READINESS_SPEC.md). Subjective 1..5 sleep rating, or
    # None for "non valutato". Always an explicit JSON key on the wire
    # (int 1..5 or literal null); routes.py has already rejected any other
    # shape with a 400 by the time it lands here. Never coerce None to 0.
    sleep_quality: int | None = None
    repair_only: bool = False
    conditional: bool = False
    base_hash: str = ""
    require_existing: bool = False


@dataclass
class IngestResult:
    record_id: str
    status: str  # "stored" | "updated" | "duplicate"
    # Raw-store relPath actually written by this request (None on "duplicate",
    # which wrote nothing) — the debounced committer stages exactly this.
    # Differs from the envelope's relPath for ECG's `.gunzip-failed` fallback.
    stored_rel_path: str | None = None
    # For bulk operations: per-entry error message when status == "error"
    error: str | None = None


def compute_content_hash(raw_bytes: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw_bytes).hexdigest()


def verify_content_hash(raw_bytes: bytes, envelope: Envelope) -> None:
    """Step 3. Raises HashMismatchError without writing anything — this must
    run before any disk/DB write so a corrupted upload never gets persisted."""
    actual = compute_content_hash(raw_bytes)
    if actual != envelope.content_hash:
        raise HashMismatchError(
            f"contentHash mismatch: envelope said {envelope.content_hash}, computed {actual}"
        )


def _write_raw_atomically(rel_path: str, raw_bytes: bytes | None, src_path: Path | None) -> Path:
    """Publish a durable complete snapshot without truncating the previous version."""
    target = RAW_DIR / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".incoming-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            if src_path is not None:
                with src_path.open("rb") as source:
                    shutil.copyfileobj(source, out)
            else:
                assert raw_bytes is not None
                out.write(raw_bytes)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp_name, target)
        dir_fd = os.open(target.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        from app.repo import _bump_write_generation

        _bump_write_generation()
        return target
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def write_raw_file(raw_bytes: bytes, rel_path: str) -> Path:
    """Store raw bytes durably before parsing, with atomic replacement."""
    return _write_raw_atomically(rel_path, raw_bytes, None)


def write_raw_file_from_path(src_path: Path, rel_path: str) -> Path:
    """Stream a verified snapshot to a durable atomic replacement."""
    return _write_raw_atomically(rel_path, None, src_path)


def restore_missing_raw_file(
    envelope: Envelope, raw_bytes: bytes | None, src_path: Path | None
) -> bool:
    """Publish verified bytes only if absent, never replacing a concurrent writer."""
    target = RAW_DIR / envelope.rel_path
    try:
        with target.open("rb") as existing:
            actual = "sha256:" + hashlib.file_digest(existing, "sha256").hexdigest()
        if actual != envelope.content_hash:
            raise RawStoreConflictError("raw file differs from the recorded receipt")
        return False
    except FileNotFoundError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".repair-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            if src_path is not None:
                with src_path.open("rb") as source:
                    shutil.copyfileobj(source, out)
            else:
                assert raw_bytes is not None
                out.write(raw_bytes)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temp_name, target)
        except FileExistsError:
            with target.open("rb") as existing:
                actual = "sha256:" + hashlib.file_digest(existing, "sha256").hexdigest()
            if actual != envelope.content_hash:
                raise RawStoreConflictError("raw file differs from the recorded receipt") from None
            return False
        dir_fd = os.open(target.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        from app.repo import _bump_write_generation

        _bump_write_generation()
        return True
    finally:
        os.unlink(temp_name)


def check_conditional_write(envelope: Envelope, incoming_raw_hash: str) -> str | None:
    """Accept only an unchanged baseline, absent path, or identical bytes."""
    if not envelope.conditional:
        return
    target = RAW_DIR / envelope.rel_path
    try:
        with target.open("rb") as current:
            current_hash = "sha256:" + hashlib.file_digest(current, "sha256").hexdigest()
    except FileNotFoundError:
        if envelope.require_existing:
            raise RawStoreConflictError("server file no longer exists") from None
        return
    if current_hash not in (incoming_raw_hash, envelope.base_hash):
        raise RawStoreConflictError("server file changed since the last confirmed sync")
    return current_hash


@locked_raw_store
def ingest_record[T](
    conn: sqlite3.Connection,
    envelope: Envelope,
    raw_bytes: bytes | None = None,
    *,
    src_path: Path | None = None,
    table: str,
    record_type: str,
    parse_fn: Callable[[bytes], T],
    upsert_fn: Callable[..., None],
) -> IngestResult:
    """Steps 4-7, generalized over which record type is being ingested.

    `table`/`record_type` name where idempotency/failure-tracking rows live
    (see app.storage._RECORD_TABLES and the parse_failures schema note for
    why both a table name and a separate type tag are needed — ids are only
    unique within their own record type, not globally).

    Exactly one of `raw_bytes` or `src_path` must be provided. If `src_path`
    is given, the file is streamed to the raw store instead of buffering
    `raw_bytes` in memory — this avoids O(batch) RAM for large uploads.
    """
    if (raw_bytes is None) == (src_path is None):
        raise ValueError("exactly one of raw_bytes or src_path must be provided")

    current_raw_hash = check_conditional_write(envelope, envelope.content_hash)
    stored_hash = get_stored_content_hash(conn, envelope.record_id, table=table)

    repaired = False
    duplicate_can_verify = not envelope.conditional or current_raw_hash in (
        None,
        envelope.content_hash,
    )
    if envelope.repair_only or (stored_hash == envelope.content_hash and duplicate_can_verify):
        repaired = restore_missing_raw_file(envelope, raw_bytes, src_path)
        if stored_hash == envelope.content_hash:
            return IngestResult(
                record_id=envelope.record_id,
                status="updated" if repaired else "duplicate",
                stored_rel_path=envelope.rel_path if repaired else None,
            )

    is_update = stored_hash is not None  # case 3: existing record, new content

    # A repair has already published the file without replacing an existing one.
    if not envelope.repair_only:
        if src_path is not None:
            write_raw_file_from_path(src_path, envelope.rel_path)
        else:
            write_raw_file(raw_bytes, envelope.rel_path)

    received_at = datetime.now(UTC).isoformat()

    # For parsing, we still need the bytes — read from src_path if streaming
    parse_bytes = raw_bytes if raw_bytes is not None else src_path.read_bytes()

    # Step 6, wrapped so a parser bug/unexpected shape can never fail the
    # request — the raw file above is already safe, which is what matters.
    try:
        parsed = parse_fn(parse_bytes)
        upsert_fn(
            conn,
            parsed,
            content_hash=envelope.content_hash,
            raw_path=envelope.rel_path,
            received_at=received_at,
        )
    except SessionParseError:
        logger.exception(
            "failed to parse %s %s at %s", record_type, envelope.record_id, envelope.rel_path
        )
        record_parse_failure(
            conn,
            table=table,
            record_type=record_type,
            record_id=envelope.record_id,
            content_hash=envelope.content_hash,
            raw_path=envelope.rel_path,
            received_at=received_at,
            error=traceback.format_exc(),
        )

    return IngestResult(
        record_id=envelope.record_id,
        status="updated" if is_update else "stored",
        stored_rel_path=envelope.rel_path,
    )


def ingest_session(
    conn: sqlite3.Connection,
    envelope: Envelope,
    raw_bytes: bytes | None = None,
    *,
    src_path: Path | None = None,
) -> IngestResult:
    """Steps 4-7 of POST /v1/sessions."""
    return ingest_record(
        conn,
        envelope,
        raw_bytes=raw_bytes,
        src_path=src_path,
        table="sessions",
        record_type="sessions",
        parse_fn=parse_session_file,
        upsert_fn=upsert_parsed_session,
    )


def ingest_readiness(
    conn: sqlite3.Connection,
    envelope: Envelope,
    raw_bytes: bytes | None = None,
    *,
    src_path: Path | None = None,
) -> IngestResult:
    """Steps 4-7 of POST /v1/readiness (docs/sync-ingestion/READINESS_SPEC.md).

    stepsAvgPerDay/stepsDaysSpanned (SYNC.md "Daily step average") and
    sleepQuality (READINESS_SPEC.md) are read from the envelope, not the
    frontmatter — the envelope is the primary source (it avoids a Markdown
    parse), the frontmatter copy is only a fallback for reparse.py, which
    has no envelope to read. `replace()` overrides the parsed frontmatter
    values with the envelope's here so the live endpoint always trusts the
    envelope, per spec.
    """

    def parse_fn(raw: bytes) -> ParsedReadiness:
        parsed = parse_readiness_file(raw)
        if envelope.repair_only:
            return parsed
        return replace(
            parsed,
            steps_avg_per_day=envelope.steps_avg_per_day,
            steps_days_spanned=envelope.steps_days_spanned,
            sleep_quality=envelope.sleep_quality,
        )

    return ingest_record(
        conn,
        envelope,
        raw_bytes=raw_bytes,
        src_path=src_path,
        table="readiness_events",
        record_type="readiness_events",
        parse_fn=parse_fn,
        upsert_fn=upsert_parsed_readiness,
    )


def ingest_scale_weighin(
    conn: sqlite3.Connection,
    envelope: Envelope,
    raw_bytes: bytes | None = None,
    *,
    src_path: Path | None = None,
) -> IngestResult:
    """Steps 4-7 of POST /v1/scale-weighins (docs/sync-ingestion/SCALE_SPEC.md)."""
    return ingest_record(
        conn,
        envelope,
        raw_bytes=raw_bytes,
        src_path=src_path,
        table="scale_weighins",
        record_type="scale_weighins",
        parse_fn=parse_scale_weighin_file,
        upsert_fn=upsert_parsed_scale_weighin,
    )


def _session_anchor(
    conn: sqlite3.Connection, session_id: str, received_at: str
) -> tuple[str, float | None]:
    """Single shared `sessions` lookup behind resting_hr_for_hr_zones and
    weight_kg_for_calorie_recalc: returns (anchor_date, session_resting_hr).
    One query instead of two when both callers run for the same session."""
    row = conn.execute(
        "SELECT date, resting_hr FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    anchor_date = row[0] if row and row[0] else received_at[:10]
    session_resting_hr = float(row[1]) if row and row[1] else None
    return anchor_date, session_resting_hr


def resting_hr_for_hr_zones(
    conn: sqlite3.Connection, session_id: str, received_at: str
) -> float | None:
    """Looks up the anchor date for app.analysis.resting_hr_7day_average:
    the matching sessions.date if that session has already synced, falling
    back to received_at's own date otherwise (e.g. ECG arrives before its
    session — see ECG_SPEC.md; or a debug-* synthetic id, which never has a
    matching session at all — see ECG_SPEC.md point 5). Either anchor is a
    reasonable "around when this recording happened" date for a 7-day
    trailing average; there's no case where neither is available, since
    received_at is always set by the time this runs.

    Falls back to this session's own sessions.resting_hr (the phone's own
    per-session reading, present on nearly every synced session) when the
    readiness_events-based 7-day average has no reading in its window at
    all — readiness tracking (a newer, separate feature) has far less
    history than sessions do, so most sessions would otherwise never get a
    %HRR/calorie-TRIMP recompute purely because readiness_events hasn't
    caught up yet, not because no resting-HR data exists for that day. The
    phone's own resting_hr for that exact session is a real, same-day
    reading — just from a different, less-controlled measurement path than
    a dedicated morning HRV reading — so it's a reasonable second choice,
    strictly better than falling all the way through to no resting HR at
    all (which forces the %HRmax fallback in compute_hr_zone_minutes and
    skips the calorie/TRIMP recompute entirely). 0 (the phone's "omitted
    means unmeasured" convention) is excluded, same as everywhere else."""
    anchor_date, session_resting_hr = _session_anchor(conn, session_id, received_at)

    resting_hr = resting_hr_7day_average(conn, as_of_date=anchor_date)
    if resting_hr is not None:
        return resting_hr

    if session_resting_hr:
        return session_resting_hr
    return None


def weight_kg_for_calorie_recalc(
    conn: sqlite3.Connection, session_id: str, received_at: str
) -> float | None:
    """Same anchor-date lookup as resting_hr_for_hr_zones above, feeding
    app.analysis.nearest_scale_weight_kg instead — both the calorie/TRIMP
    recompute's weight and resting-HR inputs are anchored to the same
    session date for consistency, rather than picking two different
    reference points."""
    anchor_date, _ = _session_anchor(conn, session_id, received_at)
    return nearest_scale_weight_kg(conn, as_of_date=anchor_date)


def hr_and_weight_for_ecg(
    conn: sqlite3.Connection, session_id: str, received_at: str
) -> tuple[float | None, float | None]:
    """Combined resting-HR + weight lookup for one ECG recording: a single
    shared `sessions` anchor lookup, then the readiness-average and the scale
    lookup. Same values resting_hr_for_hr_zones + weight_kg_for_calorie_recalc
    would return individually, with one fewer session-row query."""
    anchor_date, session_resting_hr = _session_anchor(conn, session_id, received_at)
    resting_hr = resting_hr_7day_average(conn, as_of_date=anchor_date)
    if resting_hr is None:
        resting_hr = session_resting_hr
    weight_kg = nearest_scale_weight_kg(conn, as_of_date=anchor_date)
    return resting_hr, weight_kg


def _gunzip_ecg_or_fallback(envelope: Envelope, compressed_bytes: bytes) -> tuple[bytes, str]:
    """Step 6: gunzip the verified-good compressed bytes. Shouldn't fail if
    the hash check (step 3, in app.routes) passed — the hash covers exactly
    what we're gunzipping here — but per the raw-first principle a corrupt
    stream must still never fail the request. Falls back to the compressed
    bytes as-is (still forensically useful, stored under a
    `.gunzip-failed` path). Returns (bytes_to_store, target_rel_path)."""
    try:
        return gzip.decompress(compressed_bytes), envelope.rel_path
    except (gzip.BadGzipFile, zlib.error, EOFError):
        logger.exception(
            "gunzip failed for ECG session %s despite passing hash check "
            "(corrupted client-side gzip?) — storing compressed bytes as-is",
            envelope.record_id,
        )
        return compressed_bytes, f"{envelope.rel_path}.gunzip-failed"


def _store_ecg_header_best_effort(
    conn: sqlite3.Connection,
    envelope: Envelope,
    raw_bytes: bytes,
    target_path: str,
    received_at: str,
) -> ParsedEcg | None:
    """Step 9: parse the header + upsert the ecg_recordings row. Never raises:
    a bad/unrecognized header (or the gunzip failure above) is logged and
    recorded as a parse failure — the raw file is already safely stored,
    which is what matters. Returns the parsed header, or None on failure."""
    try:
        parsed = replace(parse_ecg_file(raw_bytes), id=envelope.record_id)
        upsert_parsed_ecg(
            conn,
            parsed,
            content_hash=envelope.content_hash,
            raw_path=target_path,
            received_at=received_at,
        )
    except SessionParseError:
        logger.exception("failed to parse ECG recording %s at %s", envelope.record_id, target_path)
        record_parse_failure(
            conn,
            table="ecg_recordings",
            record_type="ecg_recordings",
            record_id=envelope.record_id,
            content_hash=envelope.content_hash,
            raw_path=target_path,
            received_at=received_at,
            error=traceback.format_exc(),
        )
        return None
    return parsed


@locked_raw_store
def ingest_ecg(
    conn: sqlite3.Connection,
    envelope: Envelope,
    compressed_bytes: bytes | None = None,
    *,
    src_path: Path | None = None,
) -> IngestResult:
    """Steps 4-10 of POST /v1/ecg (docs/sync-ingestion/ECG_SPEC.md), plus
    running the docs/sync-ingestion/ECG_ANALYSIS_HANDOFF.md analysis (§1-§5)
    on the background worker once the header parses.

    Exactly one of `compressed_bytes` or `src_path` must be provided. If
    `src_path` is given, the file is streamed from disk instead of buffering
    in memory. The hash is computed over the *compressed* bytes (verified by
    the caller in app.routes, same as the other three — "hash what's on the
    wire"), but the raw write and parse step both need the *decompressed*
    bytes, and a bad/corrupt gunzip needs its own handling (still write to
    disk for forensics, log loudly, but never crash the request) that the
    generic helper has no reason to know about.
    """
    if (compressed_bytes is None) == (src_path is None):
        raise ValueError("exactly one of compressed_bytes or src_path must be provided")

    duplicate_can_verify = True
    if envelope.conditional:
        compressed = compressed_bytes if compressed_bytes is not None else src_path.read_bytes()
        raw, target_path = _gunzip_ecg_or_fallback(envelope, compressed)
        incoming_raw_hash = compute_content_hash(raw)
        current_raw_hash = check_conditional_write(
            replace(envelope, rel_path=target_path), incoming_raw_hash
        )
        duplicate_can_verify = current_raw_hash in (None, incoming_raw_hash)
    stored_hash = get_stored_content_hash(conn, envelope.record_id, table="ecg_recordings")

    if envelope.repair_only or (stored_hash == envelope.content_hash and duplicate_can_verify):
        # The receipt is for gzip bytes, but the live file is decompressed.
        compressed = compressed_bytes if compressed_bytes is not None else src_path.read_bytes()
        raw, target_path = _gunzip_ecg_or_fallback(envelope, compressed)
        raw_envelope = replace(
            envelope, rel_path=target_path, content_hash=compute_content_hash(raw)
        )
        restored = restore_missing_raw_file(raw_envelope, raw, None)
        if stored_hash == envelope.content_hash:
            return IngestResult(
                record_id=envelope.record_id,
                status="stored" if restored else "duplicate",
                stored_rel_path=target_path if restored else None,
            )

    if stored_hash is not None:
        # Step 5: a resend for a known sessionId with a *different* hash is
        # unexpected (the phone captures ECG exactly once, never rewrites) —
        # log it distinctly from the duplicate case above, but still treat
        # as an overwrite rather than inventing a new rejection path.
        logger.warning(
            "unexpected ECG resend for session %s with a different contentHash "
            "(stored=%s, incoming=%s) — overwriting",
            envelope.record_id,
            stored_hash,
            envelope.content_hash,
        )

    received_at = datetime.now(UTC).isoformat()

    # Read compressed bytes from src_path if streaming
    cbytes = compressed_bytes if compressed_bytes is not None else src_path.read_bytes()
    raw_bytes, target_path = _gunzip_ecg_or_fallback(envelope, cbytes)

    # Step 8: write the bytes (decompressed in the normal case) — the raw
    # store stays directly usable without any reader needing to know it was
    # ever gzipped in transit.
    if not envelope.repair_only:
        write_raw_file(raw_bytes, target_path)

    parsed = _store_ecg_header_best_effort(conn, envelope, raw_bytes, target_path, received_at)
    if parsed is None:
        pass  # step 9 failed — already logged + recorded, raw file is safe
    else:
        # Step 10: hand the waveform to the background analysis worker
        # (app.ecg_worker) instead of analyzing in-request — the phone waited
        # seconds for R-peak/HRV/DFA math after every workout. The header row
        # is committed by the caller, so the worker (or a later
        # `analyze_ecg.py --stale` retry) always finds it. A worker-side
        # failure leaves the recording in the analyzed_at IS NULL queue —
        # same recovery path as the old in-request try/except, same "stored"
        # response either way.
        # Lazy (function-level, not top-level): app.ecg_worker imports
        # analyze_ecg, which imports this module — a top-level import here
        # would be circular (same reason app.repo lazy-imports repo_worker).
        from app.ecg_worker import enqueue_ecg_analysis

        enqueue_ecg_analysis(envelope.record_id, target_path)

    # Unlike sessions/readiness/scale, the spec calls for a plain "stored"
    # here even on the different-hash-overwrite path (point 4/step 5 in
    # ECG_SPEC.md) — no "updated" status for this endpoint's response contract.
    return IngestResult(record_id=envelope.record_id, status="stored", stored_rel_path=target_path)
