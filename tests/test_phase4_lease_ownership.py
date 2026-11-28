"""Phase 4 tests: one owner per delivery lease.

The replay route marks an event due instead of writing a future lease. The
queue consumer and the database sweeper then race on one atomic due-lease
claim. These tests prove that a live lease cannot be stolen, that the sweeper
skips a live lease, and that a manual replay delivers exactly once.
"""

import asyncio
from datetime import timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql

from app import database
from app.config import settings
from app.models import Endpoint, WebhookEvent, EventStatus, utcnow
from app.services.dispatcher import dispatch_event
from app.services.queue import _dispatch_in_background
from app.services.worker import RetryWorker, _due_retries_where_clause, claim_event_lease
from tests.conftest import TestSessionLocal


async def _seed_event(
    auth_user,
    *,
    status: EventStatus,
    next_retry_at=None,
    manual_replay_count: int = 0,
) -> str:
    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            user_id=auth_user.id,
            name="Lease Store",
            slug=f"lease-{utcnow().timestamp()}",
            target_url="http://mock-destination.local/webhook",
            secret_token=f"lease_token_{utcnow().timestamp()}",
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        event = WebhookEvent(
            endpoint_id=endpoint.id,
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=b'{"lease": true}',
            status=status,
            next_retry_at=next_retry_at,
            manual_replay_count=manual_replay_count,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        return event.id


@pytest.mark.asyncio
async def test_live_lease_is_not_claimable(setup_test_db, auth_user):
    event_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=utcnow() + timedelta(seconds=600),
        manual_replay_count=1,
    )
    assert await claim_event_lease(event_id) is False

    async with database.AsyncSessionLocal() as session:
        await session.execute(
            update(WebhookEvent)
            .where(WebhookEvent.id == event_id)
            .values(next_retry_at=utcnow() - timedelta(seconds=1))
        )
        await session.commit()

    assert await claim_event_lease(event_id) is True


@pytest.mark.asyncio
async def test_short_enqueue_guard_needs_the_tolerance(setup_test_db, auth_user):
    event_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=utcnow() + timedelta(seconds=0.5),
        manual_replay_count=1,
    )
    # The strict claim refuses a live guard.
    assert await claim_event_lease(event_id) is False
    # The queue consumer may claim inside the enqueue guard.
    assert await claim_event_lease(event_id, short_lease_tolerance_sec=2.0) is True


@pytest.mark.asyncio
async def test_sweeper_skips_a_live_lease(setup_test_db, auth_user, monkeypatch):
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    event_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=utcnow() + timedelta(seconds=600),
        manual_replay_count=1,
    )
    worker = RetryWorker()
    worker.is_running = True
    assert await worker._fetch_and_claim_due_retries(10) == []

    async with database.AsyncSessionLocal() as session:
        await session.execute(
            update(WebhookEvent)
            .where(WebhookEvent.id == event_id)
            .values(next_retry_at=utcnow() - timedelta(seconds=1))
        )
        await session.commit()

    assert event_id in await worker._fetch_and_claim_due_retries(10)


@pytest.mark.asyncio
async def test_replay_of_in_flight_event_reports_in_flight(auth_client, auth_user):
    event_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=utcnow() + timedelta(seconds=600),
    )
    response = await auth_client.post(f"/api/events/{event_id}/replay")
    assert response.status_code == 200
    assert response.json()["status"] == "in_flight"


@pytest.mark.asyncio
async def test_replay_route_writes_short_guard_and_enqueues(auth_client, auth_user):
    event_id = await _seed_event(auth_user, status=EventStatus.DEAD_LETTER)
    broker = AsyncMock()
    broker.enqueue_dispatch = AsyncMock(return_value=True)

    with patch("app.routers.api.get_queue_broker", return_value=broker):
        response = await auth_client.post(f"/api/events/{event_id}/replay")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "replaying"
    broker.enqueue_dispatch.assert_awaited_once_with(event_id, is_manual_replay=True)

    async with TestSessionLocal() as session:
        row = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == event_id)
        )
    assert row.status == EventStatus.PENDING
    assert row.next_retry_at is not None
    retry_at = row.next_retry_at
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    assert retry_at > utcnow()
    assert row.manual_replay_count == 1


@pytest.mark.asyncio
async def test_only_the_lease_winner_can_dispatch(setup_test_db, auth_user, monkeypatch):
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    event_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=None,
        manual_replay_count=1,
    )
    worker = RetryWorker()
    worker.is_running = True
    assert await worker._fetch_and_claim_due_retries(10) == [event_id]

    mock_send = AsyncMock(return_value=httpx.Response(200, json={"ok": True}))
    with patch.object(httpx.AsyncClient, "send", mock_send):
        # The broker consumer loses the race and must not dispatch.
        await _dispatch_in_background(event_id, is_manual_replay=True)
        assert mock_send.call_count == 0

        # The lease owner dispatches once.
        async with database.AsyncSessionLocal() as session:
            await dispatch_event(session, event_id, is_manual_replay=True)
        assert mock_send.call_count == 1


# --- Audit CHN-1: the sweeper must not retry a stale event forever ---

@pytest.mark.asyncio
async def test_sweeper_force_rejects_events_older_than_max_retry_age(
    setup_test_db, auth_user, monkeypatch
):
    """Gate rejections (circuit open, limiter fail-closed, domain cap)
    reschedule without a delivery attempt. An event that waits past
    MAX_EVENT_RETRY_AGE_SEC must dead-letter instead of retrying forever."""
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    worker = RetryWorker()
    worker.is_running = True

    aged_id = await _seed_event(
        auth_user,
        status=EventStatus.RETRYING,
        next_retry_at=utcnow() - timedelta(seconds=1),
    )
    fresh_id = await _seed_event(
        auth_user,
        status=EventStatus.RETRYING,
        next_retry_at=utcnow() - timedelta(seconds=1),
    )

    async with TestSessionLocal() as session:
        await session.execute(
            update(WebhookEvent)
            .where(WebhookEvent.id == aged_id)
            .values(
                created_at=utcnow()
                - timedelta(seconds=settings.MAX_EVENT_RETRY_AGE_SEC + 60)
            )
        )
        await session.commit()

    claimed = await worker._fetch_and_claim_due_retries(10)

    # The aged row is rejected, not claimed; the fresh due row is claimed.
    assert aged_id not in claimed
    assert fresh_id in claimed

    async with TestSessionLocal() as session:
        aged = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == aged_id)
        )
    assert aged.status == EventStatus.DEAD_LETTER
    assert aged.next_retry_at is None
    assert "MAX_EVENT_RETRY_AGE_SEC" in (aged.last_error or "")


@pytest.mark.asyncio
async def test_manual_replay_future_or_live_lease_not_claimed_and_pg_sql_requires_due(
    setup_test_db, auth_user, monkeypatch
):
    """Future-scheduled batch replays and live-leased manual replays must not be stolen or starve due rows."""
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    now = utcnow()

    live_lease_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=now + timedelta(seconds=510),
        manual_replay_count=1,
    )
    future_batch_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=now + timedelta(seconds=60),
        manual_replay_count=1,
    )
    due_replay_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=now - timedelta(seconds=1),
        manual_replay_count=1,
    )
    null_replay_id = await _seed_event(
        auth_user,
        status=EventStatus.PENDING,
        next_retry_at=None,
        manual_replay_count=1,
    )

    async with TestSessionLocal() as session:
        matched_ids = set(
            (await session.scalars(select(WebhookEvent.id).where(_due_retries_where_clause(now)))).all()
        )
    assert matched_ids == {due_replay_id, null_replay_id}
    assert live_lease_id not in matched_ids
    assert future_batch_id not in matched_ids

    # PostgreSQL SQL compilation check: FOR UPDATE SKIP LOCKED + next_retry_at <= or IS NULL
    pg_stmt = (
        select(WebhookEvent.id)
        .where(_due_retries_where_clause(now))
        .order_by(WebhookEvent.next_retry_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    pg_sql = str(pg_stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in pg_sql
    assert "next_retry_at <=" in pg_sql
    assert "next_retry_at IS NULL" in pg_sql

    # batch_size=1 must claim the due row without being starved by future/live-lease rows
    worker = RetryWorker()
    worker.is_running = True
    claimed = await worker._fetch_and_claim_due_retries(batch_size=1)
    assert len(claimed) == 1
    assert claimed[0] in {due_replay_id, null_replay_id}

    async with TestSessionLocal() as session:
        live_row = await session.scalar(select(WebhookEvent).where(WebhookEvent.id == live_lease_id))
        future_row = await session.scalar(select(WebhookEvent).where(WebhookEvent.id == future_batch_id))
        assert live_row is not None and live_row.next_retry_at is not None
        assert future_row is not None and future_row.next_retry_at is not None
        live_at = live_row.next_retry_at if live_row.next_retry_at.tzinfo else live_row.next_retry_at.replace(tzinfo=timezone.utc)
        future_at = future_row.next_retry_at if future_row.next_retry_at.tzinfo else future_row.next_retry_at.replace(tzinfo=timezone.utc)
        assert live_at > now + timedelta(seconds=400)
        assert future_at < now + timedelta(seconds=120)
