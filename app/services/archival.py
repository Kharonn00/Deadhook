"""Retention sweeper with optional cold-storage archival for events.

The sweeper deletes expired events in bounded batches. It archives Pro
events to daily JSONL files before deletion. Free endpoints use short
retention and no archival. The sweeper runs one pass at boot, then sleeps.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import List, Optional, Dict, Any

from sqlalchemy import select, delete, or_, and_, text, func
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
import app.database as db_module
from app.models import Endpoint, WebhookEvent, EventStatus, utcnow, PayloadSchemaField, PayloadSchemaDrift, EmailOtp
from app.services.redaction import redact_headers, redact_query_params, redact_url_query

logger = logging.getLogger(__name__)

# Cold-storage archival loads full payloads and hex-serializes them. Bound the
# rows per batch so one sweep does not hold hundreds of megabytes in memory.
ARCHIVE_BATCH_MAX_ROWS = 50


@dataclass
class SweepSummary:
    """Summary of data retention sweep execution."""
    total_scanned: int = 0
    total_deleted: int = 0
    total_archived: int = 0
    archive_files: List[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    dry_run: bool = False
    details: Dict[str, Any] = field(default_factory=dict)


def _append_jsonl_records_sync(file_path: Path, lines: List[str]) -> None:
    """Synchronous file write in a threadpool with owner-only permissions.

    The thread offload keeps the event loop free during large writes.
    The 0o600 mode protects archived webhook payload data at rest.
    """
    file_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        file_path.parent.chmod(0o700)
    except Exception:
        pass

    fd = os.open(
        str(file_path),
        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
        0o600,
    )
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")

    try:
        file_path.chmod(0o600)
    except Exception:
        pass


_ARCHIVE_DATE_SUFFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")
_ENDPOINT_ID_SHAPE_RE = re.compile(r"^ep_[0-9a-f]{16}$", re.IGNORECASE)


def _validate_archive_token(value: str, label: str) -> str:
    """Validate an archive filename segment against path traversal or glob injection."""
    if (
        not value
        or "/" in value
        or "\\" in value
        or ".." in value
        or "\x00" in value
        or any(ch in value for ch in "*?[]")
    ):
        raise ValueError(f"Invalid archive {label} '{value}'.")
    return value


async def export_events_to_jsonl(
    events: List[WebhookEvent],
    endpoint_slug: str,
    archive_dir_path: str,
    endpoint_id: Optional[str] = None,
) -> Path:
    """Writes event records and delivery attempts to daily JSONL files.

    Filenames include endpoint_id (archive_{endpoint_id}_{date}.jsonl) so same-day
    slug reuse by another tenant can never append to a deleted tenant's archive.
    The record redacts sensitive headers before the write. Append mode can
    duplicate lines if a later delete fails and the sweep reruns.
    Raises an exception if the file write fails.
    """
    date_str = utcnow().strftime("%Y-%m-%d")
    clean_slug = _validate_archive_token(endpoint_slug or "unknown", "slug")
    effective_endpoint_id = endpoint_id or (
        getattr(events[0], "endpoint_id", None) if events else None
    )
    if effective_endpoint_id:
        clean_ep_id = _validate_archive_token(str(effective_endpoint_id), "endpoint_id")
        file_name = f"archive_{clean_ep_id}_{date_str}.jsonl"
    else:
        file_name = f"archive_{clean_slug}_{date_str}.jsonl"
    base_dir = Path(archive_dir_path).resolve()
    target_path = (base_dir / file_name).resolve()
    if target_path.parent != base_dir or not target_path.is_relative_to(base_dir):
        raise ValueError(f"Invalid archive target path for slug '{clean_slug}'.")

    lines = await asyncio.to_thread(_build_jsonl_lines, events, clean_slug)
    await asyncio.to_thread(_append_jsonl_records_sync, target_path, lines)
    return target_path


def _build_jsonl_lines(events: List[WebhookEvent], clean_slug: str) -> List[str]:
    """Serialize event records to JSONL lines. Runs in a worker thread.

    The hex encoding and JSON dump of full payloads use CPU and memory, so
    they never run on the event loop.

    Args:
        events: Loaded events with their attempts.
        clean_slug: Validated endpoint slug for the record header.

    Returns:
        One JSON line per event.
    """
    lines: List[str] = []
    for event in events:
        record = {
            "event_id": event.id,
            "endpoint_id": event.endpoint_id,
            "endpoint_slug": clean_slug,
            "http_method": event.http_method,
            "headers": redact_headers(event.headers),
            "query_params": redact_query_params(event.query_params),
            "source_ip": event.source_ip,
            "status": event.status.value if hasattr(event.status, "value") else str(event.status),
            "attempts_count": event.attempts_count,
            "last_error": event.last_error,
            "last_status_code": event.last_status_code,
            "manual_replay_count": event.manual_replay_count,
            "created_at": event.created_at.isoformat() if event.created_at else None,
            "updated_at": event.updated_at.isoformat() if event.updated_at else None,
            "payload_encrypted_hex": event.raw_payload.hex() if event.raw_payload else None,
            "attempts": [
                {
                    "attempt_id": att.id,
                    "attempt_number": att.attempt_number,
                    "target_url": redact_url_query(att.target_url),
                    "started_at": att.started_at.isoformat() if att.started_at else None,
                    "finished_at": att.finished_at.isoformat() if att.finished_at else None,
                    "latency_ms": att.latency_ms,
                    "response_status_code": att.response_status_code,
                    "response_body": att.response_body,
                    "error_message": att.error_message,
                    "is_success": att.is_success,
                    "is_manual_replay": att.is_manual_replay,
                }
                for att in event.attempts
            ],
        }
        lines.append(json.dumps(record, ensure_ascii=False))
    return lines


def purge_endpoint_archives(
    endpoint_id: str,
    slug: Optional[str] = None,
    archive_dir_path: Optional[str] = None,
) -> int:
    """Safely delete cold-storage JSONL archive files for an endpoint.

    Deletes `archive_{endpoint_id}_*.jsonl` (and legacy `archive_{slug}_*.jsonl`
    when `slug` is provided) strictly inside `RETENTION_ARCHIVE_DIR` with
    resolved-path containment checks.
    """
    prefixes: List[str] = []
    if endpoint_id:
        try:
            clean_id = _validate_archive_token(str(endpoint_id), "endpoint_id")
            prefixes.append(f"archive_{clean_id}_")
        except ValueError:
            logger.warning("Skipping archive purge for invalid endpoint_id %r", endpoint_id)
    if slug:
        try:
            clean_slug = _validate_archive_token(str(slug), "slug")
            if not _ENDPOINT_ID_SHAPE_RE.fullmatch(clean_slug):
                legacy_prefix = f"archive_{clean_slug}_"
                if legacy_prefix not in prefixes:
                    prefixes.append(legacy_prefix)
        except ValueError:
            logger.warning("Skipping legacy archive purge for invalid slug %r", slug)

    if not prefixes:
        return 0

    base_dir = Path(archive_dir_path or settings.RETENTION_ARCHIVE_DIR).resolve()
    if not base_dir.exists() or not base_dir.is_dir():
        return 0

    deleted = 0
    for entry in base_dir.iterdir():
        name = entry.name
        if not any(
            name.startswith(prefix)
            and _ARCHIVE_DATE_SUFFIX_RE.fullmatch(name[len(prefix):])
            for prefix in prefixes
        ):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            resolved = entry.resolve()
            if resolved.parent != base_dir or not resolved.is_relative_to(base_dir):
                continue
            resolved.unlink(missing_ok=True)
            deleted += 1
        except OSError as exc:
            logger.warning("Failed to purge archive file %s: %s", entry, exc)
    return deleted


def decode_archived_payload(payload_encrypted_hex: Optional[str]) -> bytes:
    """Decodes and decrypts an archived webhook payload from cold storage.

    The function records an audit event first, because access to archived
    payload data is a sensitive action.
    """
    if not payload_encrypted_hex:
        return b""
    raw_encrypted = bytes.fromhex(payload_encrypted_hex)
    from app.services.crypto import decrypt_payload
    from app.services.audit import record_audit_event, AuditEventType
    record_audit_event(
        event_type=AuditEventType.PAYLOAD_ARCHIVE_ACCESSED,
        resource_type="cold_storage_payload",
        details={"payload_size": len(raw_encrypted)},
    )
    return decrypt_payload(raw_encrypted, purpose="webhook_payload")


async def execute_retention_sweep(
    session: AsyncSession,
    dry_run: bool = False,
    endpoint_id: Optional[str] = None,
    user_id: Optional[str] = None,
    batch_size: Optional[int] = None,
) -> SweepSummary:
    """Executes a retention sweep across endpoints in bounded batches.

    Safety rules:
    - Never deletes in-flight events (pending or retrying).
    - If cold-storage write fails, stops deletion to prevent data loss.
    - Yields write lock between batches to avoid SQLite lock starvation.
    """
    start_time = time.perf_counter()
    summary = SweepSummary(dry_run=dry_run)
    actual_batch_size = batch_size or settings.RETENTION_SWEEPER_BATCH_SIZE
    now = utcnow()

    # 1. Fetch relevant endpoints
    # Eager-load each user to read the plan without a query per endpoint.
    query = select(Endpoint).options(selectinload(Endpoint.user))
    if endpoint_id:
        query = query.where(Endpoint.id == endpoint_id)
    if user_id:
        query = query.where(Endpoint.user_id == user_id)
    endpoint_result = await session.execute(query)
    endpoints = endpoint_result.scalars().all()

    for ep in endpoints:
        user_plan = getattr(ep.user, "plan", None) if ep.user else None
        is_pro = user_plan == "pro"
        if not is_pro:
            # Free tier or unassociated endpoint: strictly capped to Free limits; no cold-storage archival
            delivered_days = (
                min(ep.retention_days_delivered, settings.RETENTION_FREE_DELIVERED_DAYS)
                if ep.retention_days_delivered is not None
                else settings.RETENTION_FREE_DELIVERED_DAYS
            )
            dead_letter_days = (
                min(ep.retention_days_dead_letter, settings.RETENTION_FREE_DEAD_LETTER_DAYS)
                if ep.retention_days_dead_letter is not None
                else settings.RETENTION_FREE_DEAD_LETTER_DAYS
            )
            should_archive = False
        else:
            # Pro tier: user-configured or defaults, clamped to Pro maximums
            delivered_days = (
                min(ep.retention_days_delivered, settings.RETENTION_DEFAULT_DELIVERED_DAYS)
                if ep.retention_days_delivered is not None
                else settings.RETENTION_DEFAULT_DELIVERED_DAYS
            )
            dead_letter_days = (
                min(ep.retention_days_dead_letter, settings.RETENTION_DEFAULT_DEAD_LETTER_DAYS)
                if ep.retention_days_dead_letter is not None
                else settings.RETENTION_DEFAULT_DEAD_LETTER_DAYS
            )
            should_archive = (
                ep.archive_cold_storage
                if ep.archive_cold_storage is not None
                else settings.RETENTION_ARCHIVE_COLD_STORAGE
            )

        conditions = []
        if delivered_days and delivered_days > 0:
            delivered_cutoff = now - timedelta(days=delivered_days)
            conditions.append(
                and_(
                    WebhookEvent.endpoint_id == ep.id,
                    WebhookEvent.status.in_([EventStatus.DELIVERED, EventStatus.FILTERED]),
                    WebhookEvent.created_at < delivered_cutoff,
                )
            )

        if dead_letter_days and dead_letter_days > 0:
            dead_letter_cutoff = now - timedelta(days=dead_letter_days)
            conditions.append(
                and_(
                    WebhookEvent.endpoint_id == ep.id,
                    WebhookEvent.status.in_([EventStatus.DEAD_LETTER, EventStatus.MANUALLY_RESOLVED]),
                    WebhookEvent.created_at < dead_letter_cutoff,
                )
            )

        if not conditions:
            continue

        endpoint_filter = or_(*conditions)

        # Process in batches
        # Oldest events first keeps the working set and archive files stable.
        while True:
            if dry_run:
                # Dry run: count matching rows without loading payload BLOBs
                # or delivery attempts.
                count_stmt = select(func.count(WebhookEvent.id)).where(endpoint_filter)
                matched = (await session.execute(count_stmt)).scalar() or 0
                summary.total_scanned += matched
                summary.total_deleted += matched
                break

            if should_archive:
                # Full payloads are loaded and hex-serialized for archival.
                # Cap the batch so the peak memory of one sweep stays small.
                archive_batch_size = min(actual_batch_size, ARCHIVE_BATCH_MAX_ROWS)
                stmt = (
                    select(WebhookEvent)
                    .options(selectinload(WebhookEvent.attempts))
                    .where(endpoint_filter)
                    .order_by(WebhookEvent.created_at.asc())
                    .limit(archive_batch_size)
                )
                batch_result = await session.execute(stmt)
                events_batch = batch_result.scalars().all()

                if not events_batch:
                    break

                summary.total_scanned += len(events_batch)

                # 2. Archive to JSONL prior to deletion
                archive_path = await export_events_to_jsonl(
                    events=events_batch,
                    endpoint_slug=ep.slug,
                    archive_dir_path=settings.RETENTION_ARCHIVE_DIR,
                    endpoint_id=ep.id,
                )
                summary.total_archived += len(events_batch)
                path_str = str(archive_path)
                if path_str not in summary.archive_files:
                    summary.archive_files.append(path_str)

                target_ids = [evt.id for evt in events_batch]
                created_ats = [evt.created_at for evt in events_batch if evt.created_at is not None]
            else:
                # No archival: project only the key columns. Doomed rows never
                # load their payload BLOB or delivery attempts.
                stmt = (
                    select(WebhookEvent.id, WebhookEvent.created_at)
                    .where(endpoint_filter)
                    .order_by(WebhookEvent.created_at.asc())
                    .limit(actual_batch_size)
                )
                rows = (await session.execute(stmt)).all()
                if not rows:
                    break
                summary.total_scanned += len(rows)
                target_ids = [row[0] for row in rows]
                created_ats = [row[1] for row in rows if row[1] is not None]
            delete_stmt = delete(WebhookEvent).where(
                WebhookEvent.id.in_(target_ids),
                endpoint_filter,
            )
            if created_ats:
                delete_stmt = delete_stmt.where(
                    WebhookEvent.created_at >= min(created_ats),
                    WebhookEvent.created_at <= max(created_ats),
                )
            delete_stmt = delete_stmt.execution_options(synchronize_session=False)
            del_result = await session.execute(delete_stmt)
            await session.commit()
            # A commit per batch keeps the write transaction and lock short.

            deleted_count = del_result.rowcount
            summary.total_deleted += deleted_count

            # Yield SQLite lock to prevent starving concurrent webhook ingestion
            await asyncio.sleep(0.05)

    # 4. Run passive checkpoint on SQLite to safely return pages
    if not dry_run and "sqlite" in settings.DATABASE_URL:
        try:
            await session.execute(text("PRAGMA wal_checkpoint(PASSIVE);"))
        except Exception as exc:
            logger.warning(f"Passive WAL checkpoint completed with warning: {exc}")

    summary.elapsed_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
    return summary


async def prune_payload_schema(
    session: AsyncSession,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Deletes old schema drifts and stale inactive fields.

    Active fields are never deleted: they are the current baseline. Only an
    inactive field whose last sighting is older than the retention window is
    removed. Returns (drifts_deleted, fields_deleted).
    """
    cutoff = (now or utcnow()) - timedelta(days=settings.SCHEMA_DRIFT_RETENTION_DAYS)
    drift_result = await session.execute(
        delete(PayloadSchemaDrift).where(PayloadSchemaDrift.detected_at < cutoff)
    )
    field_result = await session.execute(
        delete(PayloadSchemaField).where(
            PayloadSchemaField.is_active.is_(False),
            PayloadSchemaField.last_seen < cutoff,
        )
    )
    await session.commit()
    drifts_deleted = max(0, getattr(drift_result, "rowcount", 0) or 0)
    fields_deleted = max(0, getattr(field_result, "rowcount", 0) or 0)
    return drifts_deleted, fields_deleted


async def prune_expired_email_otps(session: AsyncSession, batch_size: int = 500) -> int:
    """Delete expired email OTP rows older than 24h in bounded batches."""
    cutoff = utcnow() - timedelta(hours=24)
    total_deleted = 0
    while True:
        id_rows = (
            await session.execute(
                select(EmailOtp.id)
                .where(EmailOtp.expires_at < cutoff)
                .limit(batch_size)
            )
        ).scalars().all()
        if not id_rows:
            break
        res = await session.execute(
            delete(EmailOtp).where(EmailOtp.id.in_(list(id_rows)))
        )
        await session.commit()
        deleted = max(0, getattr(res, "rowcount", 0) or 0)
        total_deleted += deleted
        if len(id_rows) < batch_size:
            break
    return total_deleted


class ArchivalSweeper:
    """Background service running periodic data retention and cleanup sweeps."""

    def __init__(self):
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None

    async def start(self) -> None:
        """Starts the archival sweeper background task."""
        if not settings.RETENTION_SWEEPER_ENABLED:
            logger.info("ArchivalSweeper is disabled via settings.")
            return

        self.is_running = True
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop())
        logger.info(
            f"ArchivalSweeper started (interval: {settings.RETENTION_SWEEPER_INTERVAL_SEC}s, "
            f"batch: {settings.RETENTION_SWEEPER_BATCH_SIZE})."
        )

    async def stop(self) -> None:
        """Stops the archival sweeper background task cleanly."""
        self.is_running = False
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("ArchivalSweeper stopped.")

    async def _run_loop(self) -> None:
        """Runs maintenance immediately, then repeats on every interval.

        The first sweep must not wait one interval: until it runs, no month
        partition exists, so events land in the DEFAULT partition and block
        that month's partition from being created later.
        """
        while self.is_running:
            try:
                async with db_module.AsyncSessionLocal() as session:
                    summary = await execute_retention_sweep(session=session, dry_run=False)
                    if summary.total_deleted > 0:
                        logger.info(
                            f"ArchivalSweeper finished: purged {summary.total_deleted} events, "
                            f"archived {summary.total_archived} in {summary.elapsed_ms}ms."
                        )

                    if settings.PARTITION_MAINTENANCE_ENABLED:
                        from app.services.partition import run_partition_maintenance
                        part_res = await run_partition_maintenance(session=session)
                        if part_res.get("dropped"):
                            logger.info(f"Partition maintenance purged expired partitions: {part_res['dropped']}")

                    pruned_drifts, pruned_fields = await prune_payload_schema(session)
                    if pruned_drifts or pruned_fields:
                        logger.info(
                            "ArchivalSweeper pruned schema metadata: "
                            f"{pruned_drifts} drifts, {pruned_fields} inactive fields."
                        )

                    pruned_otps = await prune_expired_email_otps(session)
                    if pruned_otps:
                        logger.info(f"ArchivalSweeper pruned {pruned_otps} expired email OTP rows.")
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error during ArchivalSweeper execution: {exc}", exc_info=True)

            try:
                if self._stop_event is not None:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=settings.RETENTION_SWEEPER_INTERVAL_SEC,
                    )
                    if not self.is_running:
                        break
                else:
                    await asyncio.sleep(settings.RETENTION_SWEEPER_INTERVAL_SEC)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                break


archival_sweeper = ArchivalSweeper()
