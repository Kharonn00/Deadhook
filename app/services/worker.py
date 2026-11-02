import asyncio
import logging
import time
from datetime import timedelta
from typing import Optional
from sqlalchemy import select, update, or_, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import WebhookEvent, EventStatus, utcnow
from app.services.dispatcher import dispatch_event
from app.services.queue import get_queue_broker
from app.services.metrics import record_worker_sweep

logger = logging.getLogger(__name__)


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


_configured_lease = float(settings.WORKER_LEASE_DURATION_SEC)
if _configured_lease < lease_floor_sec():
    logger.warning(
        f"WORKER_LEASE_DURATION_SEC={_configured_lease}s is below the safe floor "
        f"{lease_floor_sec()}s. The floor is used."
    )


class RetryWorker:
    def __init__(self):
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        self._queue_task: Optional[asyncio.Task] = None

    async def start(self):
        """Starts the background retry worker loop and queue consumer."""
        self.is_running = True
        self._task = asyncio.create_task(self._run_loop())
        broker = get_queue_broker()
        if broker.backend_name == "redis":
            self._queue_task = asyncio.create_task(self._run_queue_consumer_loop())
        logger.info(f"DeadHook RetryWorker started (Queue backend: {broker.backend_name}).")

    async def stop(self):
        """Stops the background retry worker and consumer cleanly."""
        self.is_running = False
        tasks = [t for t in (self._task, self._queue_task) if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._task = None
        self._queue_task = None
        logger.info("DeadHook RetryWorker stopped.")

    async def _run_loop(self):
        while self.is_running:
            try:
                await self._process_due_retries()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected error in RetryWorker loop: {e}", exc_info=True)

            await asyncio.sleep(settings.WORKER_POLL_INTERVAL_SEC)

    async def _claim_lease(self, event_id: str, allow_missing: bool = False) -> bool:
        """Atomically claims a delivery lease on the event to prevent duplicate dispatch."""
        async with AsyncSessionLocal() as lease_session:
            lease_now = utcnow()
            lease_duration = lease_duration_sec()
            lease_expiry = lease_now + timedelta(seconds=lease_duration)
            claim_stmt = (
                update(WebhookEvent)
                .where(
                    WebhookEvent.id == event_id,
                    WebhookEvent.status.in_([EventStatus.RETRYING, EventStatus.PENDING]),
                    or_(
                        WebhookEvent.next_retry_at.is_(None),
                        WebhookEvent.next_retry_at <= lease_now,
                    ),
                )
                .values(next_retry_at=lease_expiry)
            )
            claim_res = await lease_session.execute(claim_stmt)
            await lease_session.commit()
            if claim_res.rowcount > 0:
                return True
            if allow_missing:
                exists = await lease_session.scalar(
                    select(WebhookEvent.id).where(WebhookEvent.id == event_id)
                )
                if exists is None:
                    return True
            return False

    async def _run_queue_consumer_loop(self):
        """Dedicated consumer task pulling events from Redis dispatch queue."""
        broker = get_queue_broker()
        while self.is_running:
            try:
                # 1. Promote due retries from Redis sorted set to dispatch queue
                await broker.sweep_due_retries(batch_size=settings.WORKER_BATCH_SIZE)

                # 2. Dequeue events from Redis dispatch queue
                event_ids = await broker.dequeue_dispatches(batch_size=settings.WORKER_BATCH_SIZE)
                if event_ids:
                    for event_id in event_ids:
                        if not self.is_running:
                            break
                        if not await self._claim_lease(event_id, allow_missing=True):
                            continue
                        try:
                            async with AsyncSessionLocal() as session:
                                await dispatch_event(session, event_id, is_manual_replay=False)
                        except Exception as exc:
                            logger.error(
                                f"Error executing queue dispatch for event {event_id}: {exc}",
                                exc_info=True,
                            )
                else:
                    await asyncio.sleep(settings.WORKER_POLL_INTERVAL_SEC)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Unexpected error in queue consumer loop: {e}", exc_info=True)
                await asyncio.sleep(settings.WORKER_POLL_INTERVAL_SEC)

    async def _process_due_retries(self):
        start_time = time.perf_counter()
        claimed_count = 0
        now = utcnow()
        lease_duration = lease_duration_sec()
        stale_cutoff = now - timedelta(seconds=lease_duration)
        async with AsyncSessionLocal() as session:
            # Fetch due RETRYING events and stale orphaned PENDING events
            stmt = (
                select(WebhookEvent.id)
                .where(
                    or_(
                        and_(
                            WebhookEvent.status == EventStatus.RETRYING,
                            WebhookEvent.next_retry_at <= now,
                        ),
                        and_(
                            WebhookEvent.status == EventStatus.PENDING,
                            WebhookEvent.created_at <= stale_cutoff,
                            or_(
                                WebhookEvent.next_retry_at.is_(None),
                                WebhookEvent.next_retry_at <= now,
                            ),
                        ),
                    )
                )
                .order_by(WebhookEvent.next_retry_at.asc())
                .limit(settings.WORKER_BATCH_SIZE)
            )
            result = await session.execute(stmt)
            event_ids = result.scalars().all()

        if not event_ids:
            record_worker_sweep(time.perf_counter() - start_time, 0)
            return

        logger.info(f"RetryWorker found {len(event_ids)} events due for retry.")

        # Dispatch each event with an atomic lease claim to prevent duplicate deliveries across worker processes
        for event_id in event_ids:
            if not self.is_running:
                break

            if not await self._claim_lease(event_id, allow_missing=False):
                # Another worker process or node already claimed this lease
                continue

            claimed_count += 1

            try:
                async with AsyncSessionLocal() as dispatch_session:
                    await dispatch_event(dispatch_session, event_id, is_manual_replay=False)
            except Exception as exc:
                logger.error(f"Error executing retry dispatch for event {event_id}: {exc}", exc_info=True)

        record_worker_sweep(time.perf_counter() - start_time, claimed_count)


retry_worker = RetryWorker()
