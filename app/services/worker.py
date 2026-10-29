import asyncio
import logging
import time
from datetime import timedelta
from typing import Optional
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import WebhookEvent, EventStatus, utcnow
from app.services.dispatcher import dispatch_event
from app.services.queue import get_queue_broker
from app.services.metrics import record_worker_sweep

logger = logging.getLogger(__name__)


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
        async with AsyncSessionLocal() as session:
            # Fetch events that are in RETRYING state and due for execution
            stmt = (
                select(WebhookEvent.id)
                .where(
                    WebhookEvent.status == EventStatus.RETRYING,
                    WebhookEvent.next_retry_at <= now,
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

            claimed = False
            async with AsyncSessionLocal() as lease_session:
                lease_now = utcnow()
                # Ensure lease covers slowest possible dispatch timeout (120s max + 30s buffer)
                lease_duration = max(settings.WORKER_LEASE_DURATION_SEC, 150.0)
                lease_expiry = lease_now + timedelta(seconds=lease_duration)
                claim_stmt = (
                    update(WebhookEvent)
                    .where(
                        WebhookEvent.id == event_id,
                        WebhookEvent.status == EventStatus.RETRYING,
                        WebhookEvent.next_retry_at <= lease_now,
                    )
                    .values(next_retry_at=lease_expiry)
                )
                claim_res = await lease_session.execute(claim_stmt)
                await lease_session.commit()
                if claim_res.rowcount > 0:
                    claimed = True

            if not claimed:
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
