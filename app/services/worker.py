"""Background delivery worker for the DeadHook pipeline.

This file has one responsibility: claim events due for delivery and
dispatch them. The worker sweeps the database for due events. It also
drains the Redis dispatch queue when the queue backend is Redis.

The delivery lease is the ``next_retry_at`` timestamp. The claim update
sets it to the lease expiry. No second worker can claim the event while
the lease is live. A stuck lease expires, and the sweeper then retries
the event.
"""

import asyncio
import logging
import signal
import time
from datetime import timedelta
from typing import Optional, Union
from sqlalchemy import select, update, or_, and_, tuple_, text, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import WebhookEvent, EventStatus, Endpoint, PayloadSchemaDrift, utcnow
from app.services.dispatcher import dispatch_event
from app.services.queue import get_queue_broker
from app.services.metrics import (
    record_dead_letter,
    record_worker_sweep,
    record_payload_schema_analysis,
    record_payload_schema_drift,
)
from app.services.schema_drift import analyze_event_schema
from app.services.alert import send_schema_drift_alert

logger = logging.getLogger(__name__)

class _SchemaExtractFailed:
    """Sentinel type: the payload cannot be decrypted or parsed."""


class _SchemaUnsupported:
    """Sentinel type: payload is unsupported, empty, or oversized for schema drift."""


# Sentinel returned by `_extract_schema_payload` on a decrypt or parse
# failure. Distinct from None, which means the row is gone.
_SCHEMA_EXTRACT_FAILED = _SchemaExtractFailed()
_SCHEMA_UNSUPPORTED = _SchemaUnsupported()


def lease_floor_sec() -> float:
    """Returns the shortest safe delivery lease in seconds.

    The lease must outlast the slowest dispatch: every redirect hop at the
    maximum endpoint timeout, plus bookkeeping margin.
    """
    return (
        (settings.MAX_REDIRECT_HOPS + 1) * settings.MAX_ENDPOINT_TIMEOUT_SEC
        + settings.LEASE_SAFETY_MARGIN_SEC
    )


def lease_duration_sec() -> float:
    """Returns the delivery lease in seconds, raised to the safe floor.

    A configured value below the floor cannot protect a dispatch that is still
    running. It is raised to the floor and reported once at import.
    """
    return max(float(settings.WORKER_LEASE_DURATION_SEC), lease_floor_sec())


# Report a misconfigured lease once at import time, before any worker starts.
_configured_lease = float(settings.WORKER_LEASE_DURATION_SEC)
if _configured_lease < lease_floor_sec():
    logger.warning(
        f"WORKER_LEASE_DURATION_SEC={_configured_lease}s is below the safe floor "
        f"{lease_floor_sec()}s. The floor is used."
    )


def _due_retries_where_clause(now):
    """Builds the due-retry filter shared by the PostgreSQL and SQLite claim paths.

    A PENDING event with no delivery time becomes due after a short grace
    period, or at once when a user replayed it. The grace period stops the
    sweeper from competing with the immediate dispatch path for a new event.

    The top-level status filter lets PostgreSQL drive the claim scan from the
    partial `idx_worker_poll` index instead of a full partition scan.
    """
    unclaimed_pending_cutoff = now - timedelta(seconds=15.0)
    return and_(
        WebhookEvent.status.in_([EventStatus.PENDING, EventStatus.RETRYING]),
        or_(
            and_(
                WebhookEvent.status == EventStatus.RETRYING,
                WebhookEvent.next_retry_at <= now,
            ),
            and_(
                WebhookEvent.status == EventStatus.PENDING,
                or_(
                    WebhookEvent.next_retry_at <= now,
                    and_(
                        WebhookEvent.next_retry_at.is_(None),
                        or_(
                            WebhookEvent.manual_replay_count > 0,
                            WebhookEvent.created_at <= unclaimed_pending_cutoff,
                        ),
                    ),
                ),
            ),
        ),
    )


class RetryWorker:
    """Background delivery worker for due events.

    The worker runs up to three tasks: the retry sweep loop, the Redis queue
    consumer, and the schema drift loop. ``stop`` cancels the tasks and waits
    for each one to finish.
    """

    def __init__(self):
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        self._queue_task: Optional[asyncio.Task] = None
        self._schema_task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None
        # Dispatch tasks spawned by the non-blocking sweep; drained in stop().
        self._in_flight_tasks: set[asyncio.Task] = set()
        self._last_aging_run: float = 0.0

    async def _sleep_or_stop(self, seconds: float) -> None:
        if self._stop_event is None:
            await asyncio.sleep(seconds)
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def start(self):
        """Starts the background retry worker loop and queue consumer."""
        self.is_running = True
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop())
        broker = get_queue_broker()
        if broker.backend_name == "redis":
            self._queue_task = asyncio.create_task(self._run_queue_consumer_loop())
        if settings.SCHEMA_DRIFT_ENABLED:
            self._schema_task = asyncio.create_task(self._run_schema_loop())
        logger.info(f"DeadHook RetryWorker started (Queue backend: {broker.backend_name}).")

    async def stop(self, drain_timeout: float = 15.0):
        """Stops the background retry worker and drains in-flight tasks cleanly."""
        self.is_running = False
        if self._stop_event is not None:
            self._stop_event.set()
        tasks = [
            t for t in (self._task, self._queue_task, self._schema_task) if t is not None
        ]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._task = None
        self._queue_task = None
        self._schema_task = None
        # Drain in-flight dispatch tasks with a bounded timeout so shutdown
        # cannot hang past platform SIGTERM grace periods.
        if self._in_flight_tasks:
            pending = list(self._in_flight_tasks)
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=drain_timeout,
                )
            except asyncio.TimeoutError:
                for task in list(self._in_flight_tasks):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*list(self._in_flight_tasks), return_exceptions=True)
            self._in_flight_tasks.clear()
        logger.info("DeadHook RetryWorker stopped.")

    async def _run_loop(self):
        """Runs the database sweep until the worker stops.

        Each pass claims up to the number of free dispatch slots and spawns
        tracked in-flight tasks instead of blocking the loop on a full batch.
        The expensive aging force-DLQ update runs at most once per minute.
        One unexpected error does not stop the loop; the next poll starts a
        new batch.
        """
        aging_interval = getattr(settings, "WORKER_AGING_INTERVAL_SEC", 60.0)
        while self.is_running:
            try:
                run_aging = (time.monotonic() - self._last_aging_run) >= aging_interval
                await self._process_due_retries(wait=False, run_aging=run_aging)
                if run_aging:
                    self._last_aging_run = time.monotonic()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected error in RetryWorker loop: {e}", exc_info=True)

            await self._sleep_or_stop(settings.WORKER_POLL_INTERVAL_SEC)

    async def _run_schema_loop(self):
        """Runs payload schema analysis on a fixed interval."""
        while self.is_running:
            try:
                await self._process_schema_batch()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(
                    f"Unexpected error in schema drift loop: {exc}", exc_info=True
                )

            await self._sleep_or_stop(settings.SCHEMA_DRIFT_INTERVAL_SEC)

    async def _process_schema_batch(self) -> None:
        """Analyzes one bounded batch of root events that have no schema mark."""
        if not settings.SCHEMA_DRIFT_ENABLED:
            return

        cutoff = utcnow() - timedelta(days=settings.SCHEMA_DRIFT_LOOKBACK_DAYS)
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(WebhookEvent.id, WebhookEvent.created_at)
                .where(
                    WebhookEvent.schema_analyzed_at.is_(None),
                    WebhookEvent.parent_event_id.is_(None),
                    WebhookEvent.is_duplicate.is_(False),
                    WebhookEvent.created_at >= cutoff,
                )
                .order_by(WebhookEvent.created_at.asc())
                .limit(settings.SCHEMA_DRIFT_BATCH_SIZE)
            )
            candidates = result.all()

        for event_id, created_at in candidates:
            await self._process_schema_event(event_id, created_at)

    async def _extract_schema_payload(
        self, event_id: str, created_at
    ) -> Optional[Union[dict[str, set[str]], _SchemaExtractFailed, _SchemaUnsupported]]:
        """Phase 1 of schema analysis: read and parse the payload lock-free.

        Reads the three needed columns in a short read-only session, then
        decrypts and parses with no transaction or row lock held. A transient
        database failure returns None so the event stays eligible for the
        next sweep; an undecryptable or unparseable payload returns the
        `_SCHEMA_EXTRACT_FAILED` sentinel so phase 2 can claim-and-skip it.

        Returns:
            None when the row no longer exists, `_SCHEMA_EXTRACT_FAILED` on a
            decrypt or parse failure, or the extracted path-to-types mapping
            (an empty mapping for a supported-but-fieldless or unsupported
            payload).
        """
        from app.services.crypto import PayloadIntegrityError, decrypt_payload
        from app.services.schema_extractor import extract_payload_schema

        try:
            async with AsyncSessionLocal() as session:
                row = (
                    await session.execute(
                        select(
                            WebhookEvent.raw_payload,
                            WebhookEvent.content_type,
                            WebhookEvent.endpoint_id,
                        ).where(
                            WebhookEvent.id == event_id,
                            WebhookEvent.created_at == created_at,
                        )
                    )
                ).first()
        except Exception as exc:
            # Transient read failure: leave the event unclaimed so the next
            # sweep retries it.
            logger.error(
                f"Schema pre-read failed for event {event_id}: {exc}",
                exc_info=True,
            )
            record_payload_schema_analysis("error")
            return None

        if row is None:
            return None

        raw_payload, content_type, _endpoint_id = row
        try:
            decrypted = decrypt_payload(raw_payload, purpose="webhook_payload")
            extracted = extract_payload_schema(
                decrypted,
                content_type,
                max_fields=settings.SCHEMA_DRIFT_MAX_FIELDS,
                max_depth=settings.SCHEMA_DRIFT_MAX_DEPTH,
                max_payload_bytes=settings.SCHEMA_DRIFT_MAX_PAYLOAD_BYTES,
            )
            if extracted is None:
                # Unsupported/empty/oversized payload: claim schema_analyzed_at
                # in phase 2 without running drift missing-streak updates.
                return _SCHEMA_UNSUPPORTED
            return extracted
        except PayloadIntegrityError:
            return _SCHEMA_EXTRACT_FAILED
        except Exception:
            logger.exception(
                f"Schema payload parse failed for event {event_id}."
            )
            return _SCHEMA_EXTRACT_FAILED

    async def _process_schema_event(self, event_id: str, created_at) -> None:
        """Claims one event and analyzes its payload schema.

        Phase 1 parses the payload with no locks held (AUD-03: a malformed
        payload cannot poison the claim transaction). Phase 2 claims the
        event and runs the drift analysis under the endpoint row lock with
        the parse work already done, holding the lock for the shortest
        possible time. Parse failures are isolated: the event is claimed as
        analyzed and skipped instead of failing the batch.

        The claim update and the analysis share one transaction. A failure
        rolls back the claim, so the event stays eligible for a retry. The
        endpoint row lock serialises baseline updates per endpoint on
        PostgreSQL. SQLite ignores FOR UPDATE; it runs one worker in practice.
        """
        extracted = await self._extract_schema_payload(event_id, created_at)
        if extracted is None:
            # The row vanished before the claim; nothing to analyze.
            return

        drift_payloads: list[dict] = []
        drift_ids: list[str] = []
        endpoint_name = ""
        endpoint_id = ""

        try:
            async with AsyncSessionLocal() as session:
                async with session.begin():
                    claim = await session.execute(
                        update(WebhookEvent)
                        .where(
                            WebhookEvent.id == event_id,
                            WebhookEvent.created_at == created_at,
                            WebhookEvent.schema_analyzed_at.is_(None),
                        )
                        .values(schema_analyzed_at=utcnow())
                    )
                    if getattr(claim, "rowcount", 0) != 1:
                        record_payload_schema_analysis("skipped")
                        return

                    # The BLOBs were already parsed in phase 1; loading them
                    # here would only stream bytes that are never read.
                    event = await session.scalar(
                        select(WebhookEvent)
                        .options(
                            defer(WebhookEvent.raw_payload),
                            defer(WebhookEvent.query_params),
                        )
                        .where(
                            WebhookEvent.id == event_id,
                            WebhookEvent.created_at == created_at,
                        )
                    )
                    if event is None:
                        record_payload_schema_analysis("skipped")
                        return

                    endpoint = await session.scalar(
                        select(Endpoint)
                        .where(Endpoint.id == event.endpoint_id)
                        .with_for_update()
                    )
                    if endpoint is None:
                        record_payload_schema_analysis("skipped")
                        return

                    endpoint_id = endpoint.id
                    endpoint_name = endpoint.name

                    if isinstance(extracted, _SchemaUnsupported):
                        record_payload_schema_analysis("skipped")
                        return

                    if isinstance(extracted, _SchemaExtractFailed):
                        # Poison pill: the payload cannot be decrypted or
                        # parsed. The claim above already marks the event
                        # analyzed, so the batch moves on instead of
                        # retrying the same broken payload forever.
                        logger.warning(
                            "Schema extraction failed for event %s; claimed as analyzed without drifts.",
                            event_id,
                        )
                        record_payload_schema_analysis("error")
                        return

                    drifts = await analyze_event_schema(
                        session, event, pre_extracted=extracted
                    )
                    if drifts:
                        await session.flush()
                        for drift in drifts:
                            drift_ids.append(drift.id)
                            drift_payloads.append(
                                {
                                    "change_type": drift.change_type,
                                    "field_path": drift.field_path,
                                    "previous_types": drift.previous_types,
                                    "current_types": drift.current_types,
                                }
                            )

            record_payload_schema_analysis("analyzed")
            for drift in drift_payloads:
                record_payload_schema_drift(drift["change_type"])

            if drift_payloads:
                sent = await send_schema_drift_alert(
                    endpoint_name, endpoint_id, drift_payloads
                )
                if sent:
                    async with AsyncSessionLocal() as notify_session:
                        await notify_session.execute(
                            update(PayloadSchemaDrift)
                            .where(PayloadSchemaDrift.id.in_(drift_ids))
                            .values(notified_at=utcnow())
                        )
                        await notify_session.commit()
        except Exception as exc:
            record_payload_schema_analysis("error")
            logger.error(
                f"Payload schema analysis failed for event {event_id}: {exc}",
                exc_info=True,
            )
            # A transient database or I/O error must leave the event eligible
            # for the next sweep. Only a deterministic analysis failure is
            # marked as analyzed.
            if isinstance(exc, (SQLAlchemyError, OSError, TimeoutError, asyncio.TimeoutError)):
                return
            try:
                async with AsyncSessionLocal() as mark_session:
                    async with mark_session.begin():
                        await mark_session.execute(
                            update(WebhookEvent)
                            .where(
                                WebhookEvent.id == event_id,
                                WebhookEvent.created_at == created_at,
                                WebhookEvent.schema_analyzed_at.is_(None),
                            )
                            .values(schema_analyzed_at=utcnow())
                        )
            except Exception as mark_exc:
                logger.error(
                    f"Failed to mark schema_analyzed_at after error for event {event_id}: {mark_exc}",
                    exc_info=True,
                )

    async def _claim_lease(
        self, event_id: str, allow_missing: bool = False
    ) -> bool:
        """Atomically claims a due delivery lease to prevent duplicate dispatch."""
        return await claim_event_lease(
            event_id,
            allow_missing=allow_missing,
            short_lease_tolerance_sec=settings.REPLAY_ENQUEUE_GUARD_SEC,
        )

    async def _run_queue_consumer_loop(self):
        """Dedicated consumer task pulling events from Redis dispatch queue."""
        from app.services.dispatcher import dispatch_event_detached
        from app.services.queue import get_shared_dispatch_semaphore

        broker = get_queue_broker()
        concurrency = max(1, settings.BUILTIN_MAX_DISPATCH_CONCURRENCY)
        sem = get_shared_dispatch_semaphore()

        async def _dispatch_queued_event(eid: str):
            async with sem:
                if not self.is_running:
                    return
                if not await self._claim_lease(eid, allow_missing=True):
                    return
                try:
                    await dispatch_event_detached(eid, is_manual_replay=False)
                except Exception as exc:
                    logger.error(
                        f"Error executing queue dispatch for event {eid}: {exc}",
                        exc_info=True,
                    )

        while self.is_running:
            try:
                await broker.sweep_due_retries(batch_size=settings.WORKER_BATCH_SIZE)

                available = max(0, concurrency - len(self._in_flight_tasks))
                if available <= 0:
                    await self._sleep_or_stop(0.05)
                    continue

                event_ids = await broker.dequeue_dispatches(
                    batch_size=min(settings.WORKER_BATCH_SIZE, available)
                )
                if event_ids:
                    for eid in event_ids:
                        task = asyncio.create_task(_dispatch_queued_event(eid))
                        self._in_flight_tasks.add(task)
                        task.add_done_callback(self._in_flight_tasks.discard)
                else:
                    await self._sleep_or_stop(settings.WORKER_POLL_INTERVAL_SEC)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected error in queue consumer loop: {e}", exc_info=True)
                await self._sleep_or_stop(settings.WORKER_POLL_INTERVAL_SEC)

    async def _fetch_and_claim_due_retries(
        self, batch_size: int, run_aging: bool = True
    ) -> list[str]:
        """Atomically fetch and claim due retry events.

        On PostgreSQL: Uses SELECT ... FOR UPDATE SKIP LOCKED to prevent lock
        contention across worker processes, immediately updates next_retry_at to
        lease_expiry, and commits in a short transaction (< 2ms).
        On SQLite: Selects candidate IDs and claims leases individually using
        optimistic single-row conditional updates.

        Args:
            batch_size: Maximum number of events to claim.
            run_aging: Run the expensive force-DLQ aging update first. The
                non-blocking loop passes False between 60s windows.
        """
        now = utcnow()
        lease_duration = lease_duration_sec()
        lease_expiry = now + timedelta(seconds=lease_duration)
        where_clause = _due_retries_where_clause(now)

        async with AsyncSessionLocal() as session:
            bind = session.bind or getattr(session, "_bind", None)
            dialect_name = bind.dialect.name if bind and hasattr(bind, "dialect") else ""

            # Audit CHN-1: force-reject rows the sweeper would otherwise pick
            # up again forever. Mirrors the normal dead-letter transition
            # (status + next_retry_at=None) with an explicit age reason.
            # Manually replayed events keep their original created_at, so
            # exclude rows with manual_replay_count > 0.
            aging_rowcount = 0
            if run_aging:
                age_cutoff = now - timedelta(seconds=settings.MAX_EVENT_RETRY_AGE_SEC)
                aging_clause = and_(
                    WebhookEvent.status.in_([EventStatus.PENDING, EventStatus.RETRYING]),
                    or_(
                        and_(
                            WebhookEvent.manual_replay_count == 0,
                            WebhookEvent.created_at <= age_cutoff,
                        ),
                        and_(
                            WebhookEvent.manual_replay_count > 0,
                            # Age from the last replay. updated_at bumps on
                            # every lease claim, so a legacy replayed row with
                            # no recorded replay time keeps the old fallback.
                            func.coalesce(
                                WebhookEvent.last_replayed_at,
                                WebhookEvent.updated_at,
                            )
                            <= age_cutoff,
                        ),
                    ),
                    or_(
                        WebhookEvent.next_retry_at.is_(None),
                        WebhookEvent.next_retry_at <= now,
                    ),
                )
                aging_stmt = (
                    update(WebhookEvent)
                    .where(aging_clause)
                    .values(
                        status=EventStatus.DEAD_LETTER,
                        next_retry_at=None,
                        last_error=f"Delivery window exceeded MAX_EVENT_RETRY_AGE_SEC ({settings.MAX_EVENT_RETRY_AGE_SEC}s); forced to dead letter.",
                    )
                )
                aging_result = await session.execute(aging_stmt)
                aging_rowcount = getattr(aging_result, "rowcount", 0)
                if aging_rowcount:
                    logger.warning(
                        "Sweeper force-rejected %d event(s) older than MAX_EVENT_RETRY_AGE_SEC.",
                        aging_rowcount,
                    )
                    for _ in range(aging_rowcount):
                        record_dead_letter(reason="max_retry_age_exceeded")
                    await session.commit()

            if dialect_name == "postgresql":
                stmt = (
                    select(WebhookEvent.id, WebhookEvent.created_at)
                    .where(where_clause)
                    .order_by(WebhookEvent.next_retry_at.asc())
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
                result = await session.execute(stmt)
                claimed_pairs = [(row[0], row[1]) for row in result.all()]
                claimed_ids = [pair[0] for pair in claimed_pairs]

                if claimed_pairs:
                    # Composite-key update so PostgreSQL prunes partitions
                    # instead of scanning every monthly partition per ID.
                    update_stmt = (
                        update(WebhookEvent)
                        .where(
                            tuple_(
                                WebhookEvent.id, WebhookEvent.created_at
                            ).in_(claimed_pairs)
                        )
                        .values(next_retry_at=lease_expiry)
                    )
                    await session.execute(update_stmt)
                await session.commit()
                return claimed_ids

            else:
                stmt = (
                    select(WebhookEvent.id)
                    .where(where_clause)
                    .order_by(WebhookEvent.next_retry_at.asc())
                    .limit(batch_size)
                )
                result = await session.execute(stmt)
                candidate_ids = list(result.scalars().all())
                await session.commit()

        if not candidate_ids:
            return []

        claimed_ids = []
        for event_id in candidate_ids:
            if not self.is_running:
                break
            if await self._claim_lease(event_id, allow_missing=False):
                claimed_ids.append(event_id)
        return claimed_ids

    async def _process_due_retries(
        self, wait: bool = True, run_aging: bool = True
    ) -> None:
        """Claims due events and dispatches them through the shared semaphore.

        With `wait=True` (direct calls and tests) the batch is claimed and
        dispatched inline, deterministically, before this coroutine returns.
        With `wait=False` (the background loop) the batch size is bounded by
        the free dispatch slots and each dispatch spawns a tracked in-flight
        task, so one slow target cannot stall the sweep loop.

        The claim is the only duplicate-delivery guard. Each dispatch runs in
        its own detached session pair, so a failure in one event cannot roll
        back another event.
        """
        start_time = time.perf_counter()
        concurrency = getattr(settings, "BUILTIN_MAX_DISPATCH_CONCURRENCY", 10)

        if wait:
            claimed_ids = await self._fetch_and_claim_due_retries(
                settings.WORKER_BATCH_SIZE, run_aging=run_aging
            )
            if not claimed_ids:
                record_worker_sweep(time.perf_counter() - start_time, 0)
                return

            logger.info(f"RetryWorker claimed {len(claimed_ids)} events due for retry.")
            await asyncio.gather(
                *[self._dispatch_claimed_retry(eid) for eid in claimed_ids]
            )
            record_worker_sweep(time.perf_counter() - start_time, len(claimed_ids))
            return

        # Non-blocking path: bound the batch by free dispatch slots.
        # Counting only `_in_flight_tasks` ignored permits held by the queue
        # broker and by other retry tasks, so claimed rows waited on the
        # semaphore until their lease expired.
        from app.services.queue import free_dispatch_slots

        available = free_dispatch_slots(concurrency)
        if available == 0:
            record_worker_sweep(time.perf_counter() - start_time, 0)
            return

        claimed_ids = await self._fetch_and_claim_due_retries(
            available, run_aging=run_aging
        )
        if claimed_ids:
            logger.info(f"RetryWorker claimed {len(claimed_ids)} events due for retry.")
            for eid in claimed_ids:
                task = asyncio.create_task(self._dispatch_claimed_retry(eid))
                self._in_flight_tasks.add(task)
                task.add_done_callback(self._in_flight_tasks.discard)
        record_worker_sweep(time.perf_counter() - start_time, len(claimed_ids))

    async def _dispatch_claimed_retry(self, event_id: str) -> None:
        """Dispatches one claimed event under the shared dispatch semaphore."""
        from app.services.dispatcher import dispatch_event_detached
        from app.services.queue import get_shared_dispatch_semaphore

        sem = get_shared_dispatch_semaphore()
        async with sem:
            if not self.is_running:
                # Hand the lease back so the next sweep claims the row now
                # instead of after the full lease expires.
                await release_event_lease(event_id)
                return
            try:
                await dispatch_event_detached(event_id, is_manual_replay=False)
            except Exception as exc:
                logger.error(
                    f"Error executing retry dispatch for event {event_id}: {exc}",
                    exc_info=True,
                )


async def release_event_lease(event_id: str) -> bool:
    """Clear a delivery lease so the event is due again immediately.

    Used when a claimed retry never starts its dispatch (worker stopping).

    Args:
        event_id: Event whose lease to release.

    Returns:
        True when a PENDING or RETRYING row was updated.
    """
    from app.database import AsyncSessionLocal as _session_factory

    async with _session_factory() as lease_session:
        res = await lease_session.execute(
            update(WebhookEvent)
            .where(
                WebhookEvent.id == event_id,
                WebhookEvent.status.in_([EventStatus.RETRYING, EventStatus.PENDING]),
            )
            .values(next_retry_at=utcnow())
        )
        await lease_session.commit()
        rowcount = getattr(res, "rowcount", 0)
        return isinstance(rowcount, int) and rowcount > 0


async def claim_event_lease(
    event_id: str,
    allow_missing: bool = False,
    short_lease_tolerance_sec: float = 0.0,
) -> bool:
    """Atomically claim a due delivery lease for one event.

    The caller owns the event only when this returns True. A False result means
    another dispatcher already holds a live lease, so the caller must not
    deliver.

    A lease is claimable when the row is PENDING or RETRYING and next_retry_at
    is null or due. ``short_lease_tolerance_sec`` also accepts a lease that
    expires within that window. Use it only for the replay enqueue guard (a
    value near one second). A live delivery lease is hundreds of seconds long,
    so the tolerance cannot steal it.

    AsyncSessionLocal is imported lazily so a test harness that rebinds
    app.database.AsyncSessionLocal is honoured.
    """
    from app.database import AsyncSessionLocal as _session_factory

    async with _session_factory() as lease_session:
        lease_now = utcnow()
        lease_duration = lease_duration_sec()
        lease_expiry = lease_now + timedelta(seconds=lease_duration)
        claimable_until = lease_now + timedelta(seconds=max(0.0, short_lease_tolerance_sec))
        lease_conditions = [
            WebhookEvent.id == event_id,
            WebhookEvent.status.in_([EventStatus.RETRYING, EventStatus.PENDING]),
            or_(
                WebhookEvent.next_retry_at.is_(None),
                WebhookEvent.next_retry_at <= claimable_until,
            ),
        ]
        claim_stmt = (
            update(WebhookEvent)
            .where(*lease_conditions)
            .values(next_retry_at=lease_expiry)
        )
        claim_res = await lease_session.execute(claim_stmt)
        await lease_session.commit()
        rowcount = getattr(claim_res, "rowcount", 0)
        if isinstance(rowcount, int) and rowcount > 0:
            return True
        if allow_missing:
            exists = await lease_session.scalar(
                select(WebhookEvent.id).where(WebhookEvent.id == event_id)
            )
            if exists is None:
                return True
        return False


retry_worker = RetryWorker()


async def run_worker_daemon(
    batch_size: Optional[int] = None,
    poll_interval: Optional[float] = None,
    metrics_port: Optional[int] = None,
) -> None:
    """Run the DeadHook background delivery worker as a standalone daemon.

    Consumes Redis dispatch queues, executes retries, and runs archival sweeps.
    """
    from app.database import init_db
    from app.services.redis_client import init_redis_client, close_redis_client
    from app.services.archival import archival_sweeper
    from app.services.latency_sla import latency_sla

    logger.info("Initializing DeadHook background worker daemon...")

    if batch_size is not None:
        settings.WORKER_BATCH_SIZE = batch_size
    if poll_interval is not None:
        settings.WORKER_POLL_INTERVAL_SEC = poll_interval

    if settings.QUEUE_BACKEND != "redis":
        logger.warning(
            f"DeadHook worker running with QUEUE_BACKEND='{settings.QUEUE_BACKEND}'. "
            "Without Redis, the worker only sweeps scheduled retries and orphaned events from the SQL database. "
            "It cannot receive immediate dispatches from a decoupled 'deadhook api' instance. "
            "Set QUEUE_BACKEND='redis' for full distributed queue support."
        )

    await init_redis_client()
    await init_db()

    broker = get_queue_broker()
    await broker.start()

    if metrics_port is not None and settings.METRICS_ENABLED:
        try:
            from prometheus_client import start_http_server
            start_http_server(metrics_port, addr="127.0.0.1")
            logger.info(f"Worker Prometheus metrics server listening on 127.0.0.1:{metrics_port}")
        except Exception as exc:
            logger.error(f"Failed to start worker metrics server on port {metrics_port}: {exc}")

    logger.info("Starting background retry worker in daemon mode...")
    await retry_worker.start()

    if settings.RETENTION_SWEEPER_ENABLED:
        logger.info("Starting data retention archival sweeper in daemon mode...")
        await archival_sweeper.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _handle_stop_signal():
        logger.info("Stop signal received. Initiating clean worker shutdown...")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_stop_signal)
        except (NotImplementedError, AttributeError):
            # Some platforms do not support loop signal handlers. Shutdown then
            # depends on the KeyboardInterrupt path below.
            pass

    logger.info("DeadHook worker daemon is running. Waiting for webhook tasks...")

    try:
        while not stop_event.is_set():
            await asyncio.sleep(0.5)
    except (asyncio.CancelledError, KeyboardInterrupt):
        logger.info("Keyboard interrupt received.")
    finally:
        logger.info("Shutting down DeadHook worker daemon components...")
        if settings.RETENTION_SWEEPER_ENABLED:
            await archival_sweeper.stop()
        await retry_worker.stop()
        await broker.stop()
        await close_redis_client()
        await latency_sla.flush()
        from app.services.dispatcher import flush_dlq_alerts

        await flush_dlq_alerts()
        from app.services.tracing import otlp_exporter
        await otlp_exporter.stop()
        from app.services.http_pool import close_shared_http_clients

        await close_shared_http_clients()
        import app.database as db_module

        await db_module.engine.dispose()
        logger.info("DeadHook worker daemon stopped cleanly.")
