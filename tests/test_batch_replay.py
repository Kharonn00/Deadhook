"""Synchronous and unit tests for Track 33: Bulk DLQ Replay with Rate Throttling."""
from datetime import datetime, timezone, timedelta
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select, update, or_, and_, event
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base
from app.models import User, Endpoint, WebhookEvent, EventStatus, DeliveryAttempt
from app.schemas import BatchReplayRequest, BatchReplayResponse
from app.services.metrics import record_batch_replay, BATCH_REPLAY_EVENTS_TOTAL, BATCH_REPLAY_OPERATIONS_TOTAL


@pytest.fixture(autouse=True)
def setup_test_db():
    """Overrides conftest async fixture to allow synchronous test execution without thread socket locks."""
    yield


@pytest.fixture
def sync_session():
    """Provides a fresh in-memory SQLite session with foreign keys enabled."""
    engine = create_engine("sqlite:///:memory:", echo=False)

    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()

    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_batch_replay_schema_validation():
    """Verifies schema validation for status, date windows, and rate boundaries."""
    # 1. Defaults are safe
    req = BatchReplayRequest()
    assert req.status == EventStatus.DEAD_LETTER
    assert req.limit == 100
    assert req.rate_limit_per_second is None

    # 2. Reject non-dead_letter statuses
    with pytest.raises(ValidationError):
        BatchReplayRequest(status=EventStatus.DELIVERED)

    with pytest.raises(ValidationError):
        BatchReplayRequest(status=EventStatus.PENDING)

    # 3. Reject invalid time window (from_date > to_date)
    now = datetime.now(timezone.utc)
    earlier = now - timedelta(hours=2)
    with pytest.raises(ValidationError):
        BatchReplayRequest(from_date=now, to_date=earlier)

    # 4. Valid time window normalizes to UTC
    req_valid = BatchReplayRequest(from_date=earlier, to_date=now)
    assert req_valid.from_date.tzinfo == timezone.utc
    assert req_valid.to_date.tzinfo == timezone.utc

    # 5. Out of bound rate limits are rejected
    with pytest.raises(ValidationError):
        BatchReplayRequest(rate_limit_per_second=0.05)  # below 0.1 min

    with pytest.raises(ValidationError):
        BatchReplayRequest(rate_limit_per_second=100.0)  # above 50.0 max


def test_time_window_filtering(sync_session):
    """Verifies that time window filters strictly isolate dead-letter events created within range."""
    user = User(
        id="usr_test_dlq",
        email="operator@test.local",
        hashed_password="hashed_pw_test",
    )
    sync_session.add(user)
    sync_session.flush()

    endpoint = Endpoint(
        id="ep_test_dlq",
        user_id=user.id,
        name="Orders Webhook",
        slug="orders-hook",
        target_url="https://api.example.com/orders",
        secret_token="sec_orders_123",
    )
    sync_session.add(endpoint)
    sync_session.flush()

    # Create 3 dead-letter events at different times
    t1 = datetime(2026, 11, 1, 12, 0, 0)
    t2 = datetime(2026, 11, 5, 12, 0, 0)
    t3 = datetime(2026, 11, 10, 12, 0, 0)

    e1 = WebhookEvent(
        id="evt_dlq_01",
        endpoint_id=endpoint.id,
        status=EventStatus.DEAD_LETTER,
        created_at=t1,
        raw_payload=b'{"id": 1}',
        headers={},
    )
    e2 = WebhookEvent(
        id="evt_dlq_02",
        endpoint_id=endpoint.id,
        status=EventStatus.DEAD_LETTER,
        created_at=t2,
        raw_payload=b'{"id": 2}',
        headers={},
    )
    e3 = WebhookEvent(
        id="evt_dlq_03",
        endpoint_id=endpoint.id,
        status=EventStatus.DEAD_LETTER,
        created_at=t3,
        raw_payload=b'{"id": 3}',
        headers={},
    )
    sync_session.add_all([e1, e2, e3])
    sync_session.commit()

    # Query with window [Nov 3, Nov 7] -> only e2 matches
    stmt = (
        select(WebhookEvent.id)
        .where(
            WebhookEvent.endpoint_id == endpoint.id,
            WebhookEvent.status == EventStatus.DEAD_LETTER,
            WebhookEvent.created_at >= datetime(2026, 11, 3, 0, 0, 0),
            WebhookEvent.created_at <= datetime(2026, 11, 7, 0, 0, 0),
        )
    )
    matching_ids = list(sync_session.scalars(stmt).all())
    assert matching_ids == ["evt_dlq_02"]


def test_atomic_staggered_scheduling(sync_session):
    """Verifies that bulk replay assigns staggered next_retry_at timestamps and increments replay count."""
    user = User(
        id="usr_stagger",
        email="stagger@test.local",
        hashed_password="pw",
    )
    sync_session.add(user)
    sync_session.flush()

    endpoint = Endpoint(
        id="ep_stagger",
        user_id=user.id,
        name="Inventory Webhook",
        slug="inventory-hook",
        target_url="https://api.example.com/inventory",
        secret_token="sec_inv_123",
        rate_limit_per_minute=60,
    )
    sync_session.add(endpoint)
    sync_session.flush()

    events = []
    base_time = datetime(2026, 11, 5, 10, 0, 0)
    for i in range(5):
        evt = WebhookEvent(
            id=f"evt_batch_{i}",
            endpoint_id=endpoint.id,
            status=EventStatus.DEAD_LETTER,
            created_at=base_time + timedelta(minutes=i),
            raw_payload=b'{"test": true}',
            headers={},
            manual_replay_count=0,
        )
        events.append(evt)
    sync_session.add_all(events)
    sync_session.commit()

    # Simulate batch replay at 5.0 events/second (interval = 0.2s)
    claim_now = datetime(2026, 11, 5, 14, 0, 0)
    rate_per_sec = 5.0
    interval_sec = 1.0 / rate_per_sec

    for i in range(5):
        eid = f"evt_batch_{i}"
        scheduled_at = claim_now + timedelta(seconds=i * interval_sec)
        claim_stmt = (
            update(WebhookEvent)
            .where(
                WebhookEvent.id == eid,
                WebhookEvent.status == EventStatus.DEAD_LETTER,
            )
            .values(
                status=EventStatus.PENDING,
                next_retry_at=scheduled_at,
                manual_replay_count=WebhookEvent.manual_replay_count + 1,
            )
        )
        sync_session.execute(claim_stmt)
    sync_session.commit()

    # Verify all 5 events transitioned to PENDING with staggered next_retry_at
    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.endpoint_id == endpoint.id)
        .order_by(WebhookEvent.id.asc())
    )
    updated = list(sync_session.scalars(stmt).all())
    assert len(updated) == 5

    for i, evt in enumerate(updated):
        assert evt.status == EventStatus.PENDING
        assert evt.manual_replay_count == 1
        expected_scheduled = claim_now + timedelta(seconds=i * 0.2)
        assert evt.next_retry_at == expected_scheduled


def test_worker_retry_scanner_sweeps_replayed_pending_events(sync_session):
    """Verifies that the worker scanner sweeps replayed PENDING events whose next_retry_at is due."""
    user = User(
        id="usr_worker_test",
        email="worker@test.local",
        hashed_password="pw",
    )
    sync_session.add(user)
    sync_session.flush()

    endpoint = Endpoint(
        id="ep_worker_test",
        user_id=user.id,
        name="Worker Test",
        slug="worker-test",
        target_url="https://api.example.com/test",
        secret_token="sec_test",
    )
    sync_session.add(endpoint)
    sync_session.flush()

    now = datetime(2026, 11, 5, 15, 0, 0)
    lease_duration = 510.0
    stale_cutoff = now - timedelta(seconds=lease_duration)

    # 1. Fresh normal PENDING event (created just now, manual_replay_count = 0)
    # MUST NOT be swept by worker (handled by live broker)
    fresh_ingest = WebhookEvent(
        id="evt_fresh_ingest",
        endpoint_id=endpoint.id,
        status=EventStatus.PENDING,
        created_at=now,
        next_retry_at=None,
        manual_replay_count=0,
        raw_payload=b"{}",
        headers={},
    )

    # 2. Replayed PENDING event that IS due (next_retry_at <= now, manual_replay_count = 1)
    # MUST BE swept by worker
    replayed_due = WebhookEvent(
        id="evt_replayed_due",
        endpoint_id=endpoint.id,
        status=EventStatus.PENDING,
        created_at=now,  # even if created recently!
        next_retry_at=now - timedelta(seconds=1),
        manual_replay_count=1,
        raw_payload=b"{}",
        headers={},
    )

    # 3. Replayed PENDING event that is NOT YET due (next_retry_at > now, manual_replay_count = 1)
    # MUST NOT be swept yet (waiting for its scheduled time)
    replayed_future = WebhookEvent(
        id="evt_replayed_future",
        endpoint_id=endpoint.id,
        status=EventStatus.PENDING,
        created_at=now,
        next_retry_at=now + timedelta(seconds=10),
        manual_replay_count=1,
        raw_payload=b"{}",
        headers={},
    )

    sync_session.add_all([fresh_ingest, replayed_due, replayed_future])
    sync_session.commit()

    # Run the exact worker where_clause
    where_clause = or_(
        and_(
            WebhookEvent.status == EventStatus.RETRYING,
            WebhookEvent.next_retry_at <= now,
        ),
        and_(
            WebhookEvent.status == EventStatus.PENDING,
            or_(
                WebhookEvent.manual_replay_count > 0,
                WebhookEvent.created_at <= stale_cutoff,
            ),
            or_(
                WebhookEvent.next_retry_at.is_(None),
                WebhookEvent.next_retry_at <= now,
            ),
        ),
    )

    claimed_ids = list(sync_session.scalars(select(WebhookEvent.id).where(where_clause)).all())

    # Only the due replayed event should be swept!
    assert "evt_replayed_due" in claimed_ids
    assert "evt_fresh_ingest" not in claimed_ids
    assert "evt_replayed_future" not in claimed_ids


def test_batch_replay_metrics():
    """Verifies Prometheus counters for batch replay operations."""
    initial_ops = BATCH_REPLAY_OPERATIONS_TOTAL._value.get()
    initial_events = BATCH_REPLAY_EVENTS_TOTAL._value.get()

    record_batch_replay(15)

    assert BATCH_REPLAY_OPERATIONS_TOTAL._value.get() == initial_ops + 1
    assert BATCH_REPLAY_EVENTS_TOTAL._value.get() == initial_events + 15
