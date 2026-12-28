"""Pluggable Queue Broker interface and implementations.

Provides an abstract BaseQueueBroker with:
1. BuiltinQueueBroker: Default zero-dependency in-process tasks & database sweeper.
2. RedisQueueBroker: High-throughput Redis lists and sorted-set delayed retries.
"""

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Coroutine
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from app.config import settings
from app.services.metrics import (
    record_queue_dequeue,
    record_queue_enqueue,
    record_queue_fallback,
)

logger = logging.getLogger(__name__)

# Loop-bound dispatch semaphore shared by the builtin broker, the Redis
# fallback, and the RetryWorker so the total concurrent outbound dispatches
# never exceeds `BUILTIN_MAX_DISPATCH_CONCURRENCY`.
_SHARED_DISPATCH_SEMAPHORES: Dict[int, Tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}


def get_shared_dispatch_semaphore() -> asyncio.Semaphore:
    """Returns the shared dispatch semaphore for the running event loop.

    A new loop gets a fresh semaphore. Entries for closed loops are pruned so
    test harnesses that churn event loops cannot leak unbounded state.

    Returns:
        The loop-bound shared semaphore.
    """
    current_loop = asyncio.get_running_loop()
    for loop_id in [
        k for k, (loop, _) in _SHARED_DISPATCH_SEMAPHORES.items() if loop.is_closed()
    ]:
        _SHARED_DISPATCH_SEMAPHORES.pop(loop_id, None)
    entry = _SHARED_DISPATCH_SEMAPHORES.get(id(current_loop))
    if entry is None or entry[0] is not current_loop:
        entry = (
            current_loop,
            asyncio.Semaphore(settings.BUILTIN_MAX_DISPATCH_CONCURRENCY),
        )
        _SHARED_DISPATCH_SEMAPHORES[id(current_loop)] = entry
    return entry[1]


def free_dispatch_slots(max_slots: int) -> int:
    """Return how many shared dispatch permits are free right now.

    The builtin broker, the Redis fallback, and the retry worker share one
    semaphore. A sweep that counts only its own in-flight tasks claims rows
    that then wait on the semaphore; their leases expire before any HTTP
    starts, so the next sweep re-claims and dispatches a duplicate.

    Args:
        max_slots: Maximum number of slots the caller may use.

    Returns:
        Free permit count, capped at `max_slots`.
    """
    sem = get_shared_dispatch_semaphore()
    free = getattr(sem, "_value", None)
    if not isinstance(free, int):
        # Unknown semaphore shape: report no free slots (fail closed).
        return 0
    return max(0, min(free, int(max_slots)))


async def _dispatch_in_background(event_id: str, is_manual_replay: bool = False) -> None:
    """Fallback executor when running in-process or when Redis is unavailable."""
    from app.services.dispatcher import dispatch_event_detached
    from app.services.worker import claim_event_lease

    try:
        # Take the delivery lease before dispatch. The replay route writes a
        # short enqueue guard, so the consumer may claim within the guard. The
        # database sweeper uses the strict due time. Only one claim can win.
        if not await claim_event_lease(
            event_id,
            short_lease_tolerance_sec=settings.REPLAY_ENQUEUE_GUARD_SEC,
        ):
            logger.info(
                "Skipping background dispatch for %s: lease already held by another dispatcher",
                event_id,
            )
            return
        # Detached dispatch holds no database connection during the outbound
        # HTTP I/O and re-verifies the status fence before persisting.
        await dispatch_event_detached(event_id, is_manual_replay=is_manual_replay)
    except Exception as exc:
        logger.error(
            f"Error in background dispatch for event {event_id}: {exc}",
            exc_info=True,
        )


class _BoundedTaskSpawner:
    """Tracks in-process dispatch tasks and refuses beyond a ceiling.

    Audit RES-4: the dispatch semaphore bounds concurrent deliveries, not the
    number of pending task objects. A burst can create an unbounded backlog of
    tasks. The spawner refuses new tasks at the ceiling; a refused event stays
    due in the database and the RetryWorker sweeps it. The task set also keeps
    strong references, so tasks cannot be garbage-collected mid-flight.
    """

    def __init__(self, ceiling: int, backend: str):
        self._ceiling = max(1, int(ceiling))
        self._backend = backend
        self._pending = 0
        self._tasks: set = set()
        self._refusal_logged = False

    @property
    def pending(self) -> int:
        return self._pending

    def spawn(self, coro: Coroutine[Any, Any, None]) -> bool:
        """Spawns one dispatch task under the ceiling. Returns False on refusal."""
        if self._pending >= self._ceiling:
            coro.close()
            record_queue_enqueue(self._backend, False)
            if not self._refusal_logged:
                logger.warning(
                    "%s broker at pending-task ceiling (%d); refusing new dispatch tasks. The database sweeper will pick them up.",
                    self._backend,
                    self._ceiling,
                )
                self._refusal_logged = True
            return False
        task = asyncio.get_running_loop().create_task(coro)
        self._pending += 1
        self._tasks.add(task)
        task.add_done_callback(self._on_done)
        record_queue_enqueue(self._backend, True)
        return True

    def _on_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if self._pending > 0:
            self._pending -= 1
        if self._pending < self._ceiling:
            self._refusal_logged = False

    async def wait_idle(self) -> None:
        """Waits until every spawned task completes (tests and shutdown)."""
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


class BaseQueueBroker(ABC):
    """Abstract interface for DeadHook queue brokers."""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Name of the broker backend."""
        pass

    @abstractmethod
    async def start(self) -> None:
        """Initialize connections and background resources."""
        pass

    @abstractmethod
    async def stop(self) -> None:
        """Close connections and release resources."""
        pass

    @abstractmethod
    async def enqueue_dispatch(self, event_id: str, is_manual_replay: bool = False) -> bool:
        """Enqueue an event for immediate downstream delivery."""
        pass

    @abstractmethod
    async def enqueue_retry(self, event_id: str, execute_at_timestamp: float) -> bool:
        """Enqueue an event for delayed retry."""
        pass

    @abstractmethod
    async def enqueue_scheduled(
        self,
        event_id: str,
        execute_at_timestamp: float,
        is_manual_replay: bool = False,
    ) -> bool:
        """Enqueue an event for execution at a specific future timestamp with rate pacing."""
        pass

    @abstractmethod
    async def enqueue_scheduled_batch(
        self,
        items: List[Tuple[str, float]],
        is_manual_replay: bool = False,
    ) -> int:
        """Enqueue multiple events for paced execution at future timestamps.

        Args:
            items: `(event_id, execute_at_timestamp)` pairs.
            is_manual_replay: Mark the dispatches as manual replays.

        Returns:
            The number of events accepted for scheduling.
        """
        pass

    @abstractmethod
    async def dequeue_dispatches(self, batch_size: int = 50) -> List[str]:
        """Pull a batch of events ready for delivery."""
        pass

    @abstractmethod
    async def sweep_due_retries(self, batch_size: int = 50) -> List[str]:
        """Move due delayed retries into the active dispatch queue."""
        pass

    @abstractmethod
    async def get_queue_depth(self) -> Dict[str, int]:
        """Return the current depth of dispatch and retry queues."""
        pass


class BuiltinQueueBroker(BaseQueueBroker):
    """Default broker using in-process tasks and SQL database retry sweeps.

    Maintains zero external dependencies for local and single-instance deployments.
    Uses a bounded concurrency semaphore to prevent database lock stampedes during bursts.
    """

    def __init__(
        self,
        max_concurrency: Optional[int] = None,
        max_pending_tasks: Optional[int] = None,
    ):
        self.max_concurrency = max_concurrency or settings.BUILTIN_MAX_DISPATCH_CONCURRENCY
        self._spawner = _BoundedTaskSpawner(
            max_pending_tasks or settings.BUILTIN_MAX_PENDING_TASKS, "builtin"
        )
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._delayed_tasks: set[asyncio.Task] = set()

    def _get_semaphore(self) -> asyncio.Semaphore:
        """Returns the shared dispatch semaphore for the running event loop.

        Tests and restarts can run the broker on a new event loop. An old
        semaphore breaks on a new loop, so `get_shared_dispatch_semaphore`
        rebuilds it on a loop change.
        """
        return get_shared_dispatch_semaphore()

    @property
    def backend_name(self) -> str:
        return "builtin"

    async def start(self) -> None:
        logger.info(f"Using BuiltinQueueBroker (max_concurrency={self.max_concurrency}).")

    async def stop(self) -> None:
        """Cancel sleeping delayed tasks, then drain active dispatches within 5s."""
        for task in list(self._delayed_tasks):
            if not task.done():
                task.cancel()
        if self._delayed_tasks:
            await asyncio.gather(*list(self._delayed_tasks), return_exceptions=True)
            self._delayed_tasks.clear()
        if self._spawner._tasks:
            try:
                await asyncio.wait_for(self._spawner.wait_idle(), timeout=5.0)
            except asyncio.TimeoutError:
                for task in list(self._spawner._tasks):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*list(self._spawner._tasks), return_exceptions=True)

    async def _guarded_dispatch(self, event_id: str, is_manual_replay: bool = False) -> None:
        sem = self._get_semaphore()
        async with sem:
            await _dispatch_in_background(event_id, is_manual_replay=is_manual_replay)

    async def enqueue_dispatch(self, event_id: str, is_manual_replay: bool = False) -> bool:
        """Spawns an async in-process task with bounded concurrency for delivery.

        Returns False at the pending-task ceiling (audit RES-4). The event
        stays due in the database and the RetryWorker sweeps it later.
        """
        return self._spawner.spawn(
            self._guarded_dispatch(event_id, is_manual_replay=is_manual_replay)
        )

    async def enqueue_retry(self, event_id: str, execute_at_timestamp: float) -> bool:
        """Relies on next_retry_at in the SQL database for scheduled sweeps."""
        return True

    async def _delayed_dispatch(
        self, event_id: str, delay: float, is_manual_replay: bool = False
    ) -> None:
        """Waits for the delay, then dispatches through the guarded path.

        The task holds one pending slot for the whole delay. A long delay
        therefore counts against the spawner ceiling.
        """
        current_task = asyncio.current_task()
        if delay > 0:
            if current_task is not None:
                self._delayed_tasks.add(current_task)
            try:
                await asyncio.sleep(delay)
            finally:
                if current_task is not None:
                    self._delayed_tasks.discard(current_task)
        await self._guarded_dispatch(event_id, is_manual_replay=is_manual_replay)

    async def enqueue_scheduled(
        self,
        event_id: str,
        execute_at_timestamp: float,
        is_manual_replay: bool = False,
    ) -> bool:
        """Schedule an in-process delivery at a specific timestamp with rate pacing."""
        now_ts = time.time()
        delay = max(0.0, execute_at_timestamp - now_ts)
        return self._spawner.spawn(
            self._delayed_dispatch(event_id, delay, is_manual_replay=is_manual_replay)
        )

    async def enqueue_scheduled_batch(
        self,
        items: List[Tuple[str, float]],
        is_manual_replay: bool = False,
    ) -> int:
        """Schedule many paced deliveries without holding sleeping tasks.

        A delay longer than one worker poll interval is already covered by the
        RetryWorker database sweep (`next_retry_at` is written by the caller),
        so the broker skips holding a sleeping task against the pending-task
        ceiling for those. Only near-due items spawn in-process tasks.

        Args:
            items: `(event_id, execute_at_timestamp)` pairs.
            is_manual_replay: Mark the dispatches as manual replays.

        Returns:
            The number of events accepted for scheduling.
        """
        now_ts = time.time()
        accepted = 0
        for event_id, execute_at_timestamp in items:
            delay = max(0.0, execute_at_timestamp - now_ts)
            if delay > settings.WORKER_POLL_INTERVAL_SEC:
                from app.services.worker import retry_worker

                if retry_worker.is_running:
                    accepted += 1
                    continue
            if await self.enqueue_scheduled(
                event_id,
                execute_at_timestamp,
                is_manual_replay=is_manual_replay,
            ):
                accepted += 1
        return accepted

    async def dequeue_dispatches(self, batch_size: int = 50) -> List[str]:
        """Builtin broker executes directly; dequeue returns empty list."""
        return []

    async def sweep_due_retries(self, batch_size: int = 50) -> List[str]:
        """Builtin retries are handled by the RetryWorker database scanner."""
        return []

    async def get_queue_depth(self) -> Dict[str, int]:
        """Reports the real pending-task count (audit RES-4).

        The builtin retry queue lives in the database (RetryWorker sweep), so
        its depth is not part of this count.
        """
        return {"dispatch_queue": self._spawner.pending, "retry_queue": 0}


# One Lua script promotes due retries. The script runs without interruption,
# so no two workers can promote the same event twice. Plain ZREM plus LPUSH
# calls would allow that duplicate promotion. The script appends with RPUSH
# while dequeue_dispatches pops from the head with LPOP, so the queue is FIFO.
LUA_PROMOTE_DUE_RETRIES = """
local zset_key = KEYS[1]
local queue_key = KEYS[2]
local max_score = ARGV[1]
local limit = tonumber(ARGV[2])

local items = redis.call('ZRANGEBYSCORE', zset_key, 0, max_score, 'LIMIT', 0, limit)
if #items > 0 then
    for i, item in ipairs(items) do
        redis.call('ZREM', zset_key, item)
        redis.call('RPUSH', queue_key, item)
    end
end
return items
"""


class RedisQueueBroker(BaseQueueBroker):
    """High-throughput distributed queue broker backed by Redis.

    Uses Redis Lists for immediate delivery and Sorted Sets for scheduled retries.
    Automatically falls back to in-memory execution if Redis is unavailable.
    """

    def __init__(
        self,
        redis_url: Optional[str] = None,
        dispatch_queue: Optional[str] = None,
        retry_zset: Optional[str] = None,
        max_connections: Optional[int] = None,
    ):
        self.redis_url = redis_url or settings.REDIS_URL or "redis://localhost:6379/0"
        self.dispatch_queue = dispatch_queue or settings.REDIS_DISPATCH_QUEUE
        self.retry_zset = retry_zset or settings.REDIS_RETRY_ZSET
        self.max_connections = max_connections or settings.REDIS_MAX_CONNECTIONS
        self._client: Optional[aioredis.Redis] = None
        self._promote_script: Optional[Any] = None
        self._fallback_sem: Optional[asyncio.Semaphore] = None
        self._fallback_loop: Optional[asyncio.AbstractEventLoop] = None
        # Audit RES-4: the Redis fallback spawns in-process tasks too. The
        # same ceiling applies while the broker runs degraded.
        self._fallback_spawner = _BoundedTaskSpawner(
            settings.BUILTIN_MAX_PENDING_TASKS, "redis-fallback"
        )

    def _get_fallback_semaphore(self) -> asyncio.Semaphore:
        """Returns the shared dispatch semaphore for the running event loop.

        See BuiltinQueueBroker._get_semaphore for the loop-rebuild rationale.
        """
        return get_shared_dispatch_semaphore()

    async def _guarded_fallback_dispatch(self, event_id: str, is_manual_replay: bool = False) -> None:
        sem = self._get_fallback_semaphore()
        async with sem:
            await _dispatch_in_background(event_id, is_manual_replay=is_manual_replay)

    @property
    def backend_name(self) -> str:
        return "redis"

    async def start(self) -> None:
        """Connects to Redis and registers Lua scripts."""
        try:
            self._client = aioredis.from_url(
                self.redis_url,
                max_connections=self.max_connections,
                decode_responses=True,
                # Audit RES-1: bounded socket timeouts (same rationale as
                # redis_client.init_redis_client).
                socket_connect_timeout=3.0,
                socket_timeout=3.0,
                retry_on_timeout=True,
                health_check_interval=30,
            )
            await self._client.ping()
            self._promote_script = self._client.register_script(LUA_PROMOTE_DUE_RETRIES)
            logger.info("Connected to RedisQueueBroker.")
        except (RedisError, OSError) as exc:
            failed_client = self._client
            self._client = None
            if failed_client is not None:
                try:
                    await failed_client.aclose()
                except Exception:
                    pass

            msg = f"Failed to connect to Redis ({type(exc).__name__})"
            record_queue_fallback("redis_connection_failed")
            if not settings.DEBUG:
                raise RuntimeError(f"Fail-closed: {msg}") from exc
            logger.warning(f"{msg}. Enabling automatic in-memory fallback mode.")

    async def stop(self) -> None:
        """Drain/cancel fallback tasks and close the Redis connection pool."""
        if self._fallback_spawner._tasks:
            try:
                await asyncio.wait_for(self._fallback_spawner.wait_idle(), timeout=5.0)
            except asyncio.TimeoutError:
                for task in list(self._fallback_spawner._tasks):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(
                    *list(self._fallback_spawner._tasks), return_exceptions=True
                )
        if self._client:
            try:
                await self._client.aclose()
            except Exception as exc:
                logger.debug(f"Error closing Redis client: {exc}")
            self._client = None

    async def enqueue_dispatch(self, event_id: str, is_manual_replay: bool = False) -> bool:
        """Pushes event_id to the Redis dispatch queue.

        Falls back to in-process dispatch if Redis is down.
        """
        if self._client:
            try:
                await self._client.rpush(self.dispatch_queue, event_id)
                record_queue_enqueue("redis", True)
                return True
            except (RedisError, OSError) as exc:
                logger.warning(f"Redis enqueue_dispatch failed: {exc}. Falling back to in-memory dispatch.")
                record_queue_fallback("redis_dispatch_failed")
                record_queue_enqueue("redis", False)

        # Fallback to in-memory execution with bounded concurrency. A refusal
        # (ceiling reached) leaves the event due in the database for the sweeper.
        return self._fallback_spawner.spawn(
            self._guarded_fallback_dispatch(event_id, is_manual_replay=is_manual_replay)
        )

    async def enqueue_retry(self, event_id: str, execute_at_timestamp: float) -> bool:
        """Adds event_id to the Redis retry sorted set with the execution timestamp as score.

        A False return means Redis failed. The database ``next_retry_at`` value
        still schedules the retry, so the sweeper picks up the event.
        """
        if self._client:
            try:
                await self._client.zadd(self.retry_zset, {event_id: execute_at_timestamp})
                return True
            except (RedisError, OSError) as exc:
                logger.warning(f"Redis enqueue_retry failed: {exc}. Retrying via database sweeper.")
                record_queue_fallback("redis_retry_failed")

        return False

    async def enqueue_scheduled(
        self,
        event_id: str,
        execute_at_timestamp: float,
        is_manual_replay: bool = False,
    ) -> bool:
        """Adds event_id to the Redis retry sorted set or falls back to in-memory delayed dispatch."""
        if self._client:
            try:
                await self._client.zadd(self.retry_zset, {event_id: execute_at_timestamp})
                record_queue_enqueue("redis", True)
                return True
            except (RedisError, OSError) as exc:
                logger.warning(
                    f"Redis enqueue_scheduled failed: {exc}. Falling back to in-memory dispatch."
                )
                record_queue_fallback("redis_scheduled_failed")
                record_queue_enqueue("redis", False)

        now_ts = time.time()
        delay = max(0.0, execute_at_timestamp - now_ts)

        async def _delayed_fallback():
            if delay > 0:
                await asyncio.sleep(delay)
            await self._guarded_fallback_dispatch(event_id, is_manual_replay=is_manual_replay)

        return self._fallback_spawner.spawn(_delayed_fallback())

    async def enqueue_scheduled_batch(
        self,
        items: List[Tuple[str, float]],
        is_manual_replay: bool = False,
    ) -> int:
        """Adds many event IDs to the retry sorted set with one `ZADD`."""
        if self._client:
            try:
                mapping = {event_id: float(ts) for event_id, ts in items}
                if mapping:
                    await self._client.zadd(self.retry_zset, mapping=mapping)
                    record_queue_enqueue("redis", True)
                return len(mapping)
            except (RedisError, OSError) as exc:
                logger.warning(
                    f"Redis enqueue_scheduled_batch failed: {exc}. Falling back "
                    "to in-memory dispatch."
                )
                record_queue_fallback("redis_scheduled_failed")
                record_queue_enqueue("redis", False)

        accepted = 0
        for event_id, execute_at_timestamp in items:
            if await self.enqueue_scheduled(
                event_id,
                execute_at_timestamp,
                is_manual_replay=is_manual_replay,
            ):
                accepted += 1
        return accepted

    async def dequeue_dispatches(self, batch_size: int = 50) -> List[str]:
        """Pops up to batch_size event IDs from the dispatch queue."""
        if not self._client:
            return []

        try:
            items = await self._client.lpop(self.dispatch_queue, count=batch_size)
            if not items:
                return []
            if isinstance(items, str):
                items = [items]

            record_queue_dequeue("redis", len(items))
            return items
        except (RedisError, OSError) as exc:
            logger.warning(f"Redis dequeue_dispatches error: {exc}")
            record_queue_fallback("redis_dequeue_failed")
            return []

    async def sweep_due_retries(self, batch_size: int = 50) -> List[str]:
        """Atomically moves due retries from the sorted set to the dispatch queue."""
        if not self._client or not self._promote_script:
            return []

        now_ts = time.time()
        try:
            promoted = await self._promote_script(
                keys=[self.retry_zset, self.dispatch_queue],
                args=[now_ts, batch_size],
            )
            if promoted and isinstance(promoted, list):
                return promoted
            return []
        except (RedisError, OSError) as exc:
            logger.warning(f"Redis sweep_due_retries error: {exc}")
            record_queue_fallback("redis_sweep_failed")
            return []

    async def get_queue_depth(self) -> Dict[str, int]:
        """Queries lengths of Redis dispatch queue and retry sorted set."""
        if not self._client:
            return {"dispatch_queue": 0, "retry_queue": 0}

        try:
            dispatch_len = await self._client.llen(self.dispatch_queue)
            retry_len = await self._client.zcard(self.retry_zset)
            return {
                "dispatch_queue": int(dispatch_len or 0),
                "retry_queue": int(retry_len or 0),
            }
        except (RedisError, OSError):
            return {"dispatch_queue": 0, "retry_queue": 0}


# Global broker singleton management
_broker_instance: Optional[BaseQueueBroker] = None


def get_queue_broker() -> BaseQueueBroker:
    """Returns the process-wide broker instance.

    Each API or worker process creates its own broker on first call. The
    broker never shares in-process tasks across processes. ``set_queue_broker``
    replaces the instance, mainly for tests.
    """
    global _broker_instance
    if _broker_instance is None:
        backend = (settings.QUEUE_BACKEND or "builtin").lower()
        if backend == "redis" or (settings.REDIS_URL and backend != "builtin"):
            _broker_instance = RedisQueueBroker()
        else:
            _broker_instance = BuiltinQueueBroker()
    return _broker_instance


def set_queue_broker(broker: Optional[BaseQueueBroker]) -> None:
    """Override broker instance (primarily for tests)."""
    global _broker_instance
    _broker_instance = broker
