"""Unit and integration tests for DeadHook Pluggable Queue Brokers."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError, RedisError

from app.models import Endpoint, WebhookEvent, EventStatus
from app.services.queue import (
    BaseQueueBroker,
    BuiltinQueueBroker,
    RedisQueueBroker,
    get_queue_broker,
    set_queue_broker,
)
from app.services.worker import RetryWorker


@pytest.mark.asyncio
async def test_builtin_queue_broker():
    """Verifies that BuiltinQueueBroker executes tasks directly with zero dependencies."""
    broker = BuiltinQueueBroker()
    assert broker.backend_name == "builtin"

    await broker.start()

    # Enqueue dispatch creates an in-process background task
    with patch("app.services.queue._dispatch_in_background", new_callable=AsyncMock) as mock_dispatch:
        enqueued = await broker.enqueue_dispatch("evt_test_123")
        assert enqueued is True
        # Allow event loop tick for background task
        await asyncio.sleep(0.01)
        mock_dispatch.assert_called_once_with("evt_test_123", is_manual_replay=False)

    # Retry relies on SQL next_retry_at
    retry_ok = await broker.enqueue_retry("evt_test_123", time.time() + 60)
    assert retry_ok is True

    # Dequeue and sweep are no-ops on builtin
    assert await broker.dequeue_dispatches() == []
    assert await broker.sweep_due_retries() == []

    # Queue depth is 0
    depth = await broker.get_queue_depth()
    assert depth == {"dispatch_queue": 0, "retry_queue": 0}

    await broker.stop()


@pytest.mark.asyncio
async def test_redis_queue_broker_lifecycle_and_operations():
    """Verifies RedisQueueBroker operations using a mocked Redis client."""
    mock_redis = AsyncMock()
    mock_redis.ping = AsyncMock(return_value=True)
    mock_redis.register_script = MagicMock(return_value=AsyncMock(return_value=["evt_due_1"]))
    mock_redis.lpush = AsyncMock(return_value=1)
    mock_redis.lpop = AsyncMock(return_value=["evt_test_1", "evt_test_2"])
    mock_redis.zadd = AsyncMock(return_value=1)
    mock_redis.llen = AsyncMock(return_value=5)
    mock_redis.zcard = AsyncMock(return_value=3)
    mock_redis.aclose = AsyncMock()

    broker = RedisQueueBroker(redis_url="redis://localhost:6379/0")

    with patch("redis.asyncio.from_url", return_value=mock_redis):
        await broker.start()
        assert broker.backend_name == "redis"
        mock_redis.ping.assert_called_once()

        # Test immediate dispatch enqueue
        ok = await broker.enqueue_dispatch("evt_disp_1")
        assert ok is True
        mock_redis.lpush.assert_called_once_with(broker.dispatch_queue, "evt_disp_1")

        # Test scheduled retry enqueue
        ts = time.time() + 30.0
        ret_ok = await broker.enqueue_retry("evt_retry_1", ts)
        assert ret_ok is True
        mock_redis.zadd.assert_called_once_with(broker.retry_zset, {"evt_retry_1": ts})

        # Test dispatch dequeue
        items = await broker.dequeue_dispatches(batch_size=10)
        assert items == ["evt_test_1", "evt_test_2"]
        mock_redis.lpop.assert_called_once_with(broker.dispatch_queue, count=10)

        # Test retry promotion sweep
        promoted = await broker.sweep_due_retries(batch_size=10)
        assert promoted == ["evt_due_1"]

        # Test queue depth query
        depth = await broker.get_queue_depth()
        assert depth == {"dispatch_queue": 5, "retry_queue": 3}

        # Test stop
        await broker.stop()
        mock_redis.aclose.assert_called_once()


@pytest.mark.asyncio
async def test_redis_queue_broker_fallback_on_failure():
    """Verifies that RedisQueueBroker safely falls back to in-memory dispatch on error."""
    mock_redis = AsyncMock()
    mock_redis.ping = AsyncMock(return_value=True)
    mock_redis.register_script = MagicMock()
    mock_redis.lpush = AsyncMock(side_effect=RedisConnectionError("Connection refused"))
    mock_redis.zadd = AsyncMock(side_effect=RedisError("Command failed"))

    broker = RedisQueueBroker(redis_url="redis://localhost:6379/0")

    with patch("redis.asyncio.from_url", return_value=mock_redis):
        await broker.start()

        # Enqueue dispatch should catch exception and fall back to in-process dispatch
        with patch("app.services.queue._dispatch_in_background", new_callable=AsyncMock) as mock_dispatch:
            ok = await broker.enqueue_dispatch("evt_fallback_1")
            assert ok is True
            await asyncio.sleep(0.01)
            mock_dispatch.assert_called_once_with("evt_fallback_1", is_manual_replay=False)

        # Enqueue retry should catch exception and return False (leaving retry to database)
        ret_ok = await broker.enqueue_retry("evt_retry_fail", time.time() + 10)
        assert ret_ok is False


@pytest.mark.asyncio
async def test_ingest_gateway_enqueues_via_broker(client, setup_test_db):
    """Verifies that /wh/{slug} routes delivery through the configured queue broker."""
    from app import database

    # Seed an active endpoint
    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="Queue Ingest Store",
            slug="queue-ingest-store",
            target_url="http://mock.local/webhook",
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

    mock_broker = MagicMock(spec=BaseQueueBroker)
    mock_broker.backend_name = "mock_broker"
    mock_broker.enqueue_dispatch = AsyncMock(return_value=True)

    set_queue_broker(mock_broker)
    try:
        resp = await client.post(
            f"/wh/{ep.secret_token}",
            content=b'{"test": "queue_route"}',
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 202
        event_id = resp.json()["event_id"]

        # Broker must have been called with the created event_id
        mock_broker.enqueue_dispatch.assert_called_once_with(event_id)
    finally:
        set_queue_broker(None)  # Reset broker singleton


@pytest.mark.asyncio
async def test_worker_queue_consumer_loop(setup_test_db):
    """Verifies that RetryWorker queue consumer loop pulls and dispatches events."""
    mock_broker = MagicMock(spec=BaseQueueBroker)
    mock_broker.backend_name = "redis"
    mock_broker.sweep_due_retries = AsyncMock(return_value=[])
    # Return one item on first pop, then empty to avoid infinite loop
    mock_broker.dequeue_dispatches = AsyncMock(side_effect=[["evt_queue_1"], []])

    set_queue_broker(mock_broker)
    worker = RetryWorker()
    worker.is_running = True

    with patch("app.services.dispatcher.dispatch_event_detached", new_callable=AsyncMock) as mock_dispatch:
        # Run one iteration of queue consumer logic
        task = asyncio.create_task(worker._run_queue_consumer_loop())
        await asyncio.sleep(0.05)
        worker.is_running = False
        await task

        mock_dispatch.assert_called_once()
        # Verify event_id passed to dispatch_event_detached
        args, kwargs = mock_dispatch.call_args
        assert args[0] == "evt_queue_1"

    set_queue_broker(None)


# --- Audit RES-4: bounded pending-task backlog ---

@pytest.mark.asyncio
async def test_builtin_broker_refuses_at_pending_ceiling():
    """Audit RES-4: at the pending-task ceiling the broker refuses new
    dispatch tasks instead of growing the backlog. A refused event stays due
    in the database and the RetryWorker sweeps it."""
    broker = BuiltinQueueBroker(max_pending_tasks=1)
    release = asyncio.Event()

    async def held_dispatch(event_id, is_manual_replay=False):
        await release.wait()

    with patch("app.services.queue._dispatch_in_background", held_dispatch):
        assert await broker.enqueue_dispatch("evt_1") is True
        assert broker._spawner.pending == 1

        # At the ceiling: refusal, no new task.
        assert await broker.enqueue_dispatch("evt_2") is False
        assert broker._spawner.pending == 1
        depth = await broker.get_queue_depth()
        assert depth == {"dispatch_queue": 1, "retry_queue": 0}

        release.set()
        await broker._spawner.wait_idle()
        assert broker._spawner.pending == 0
        depth = await broker.get_queue_depth()
        assert depth == {"dispatch_queue": 0, "retry_queue": 0}

    await broker.stop()


@pytest.mark.asyncio
async def test_redis_fallback_respects_pending_ceiling(monkeypatch):
    """Audit RES-4: the Redis broker's degraded in-process fallback obeys the
    same pending-task ceiling."""
    from app.config import settings as cfg

    monkeypatch.setattr(cfg, "BUILTIN_MAX_PENDING_TASKS", 1)
    mock_redis = AsyncMock()
    mock_redis.ping = AsyncMock(return_value=True)
    mock_redis.register_script = MagicMock()
    mock_redis.lpush = AsyncMock(side_effect=RedisConnectionError("Connection refused"))

    broker = RedisQueueBroker(redis_url="redis://localhost:6379/0")
    release = asyncio.Event()

    async def held_dispatch(event_id, is_manual_replay=False):
        await release.wait()

    with patch("redis.asyncio.from_url", return_value=mock_redis):
        await broker.start()
        with patch("app.services.queue._dispatch_in_background", held_dispatch):
            assert await broker.enqueue_dispatch("evt_fb_1") is True
            assert await broker.enqueue_dispatch("evt_fb_2") is False
            assert broker._fallback_spawner.pending == 1

            release.set()
            await broker._fallback_spawner.wait_idle()
            assert broker._fallback_spawner.pending == 0

        await broker.stop()
        mock_redis.aclose = AsyncMock()
