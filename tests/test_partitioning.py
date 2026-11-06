"""Synchronous and unit tests for Track 32: Automated Retention and Table Partitioning."""
from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from sqlalchemy import create_engine, select, event
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base
from app.models import Endpoint, WebhookEvent, EventStatus, DeliveryAttempt
from app.services.partition import (
    ensure_monthly_partitions,
    is_partitioning_supported,
    get_month_bounds,
    get_partition_name,
)


@pytest.fixture(autouse=True)
def setup_test_db():
    """Overrides conftest async fixture to allow synchronous execution without socket threading."""
    yield


@pytest.fixture
def sync_session():
    """Provides a fresh in-memory SQLite session with foreign key enforcement active."""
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


def test_retention_defaults_track32():
    """Verifies that Track 32 retention defaults are 14 days delivered and 90 days DLQ."""
    assert settings.RETENTION_DEFAULT_DELIVERED_DAYS == 14
    assert settings.RETENTION_DEFAULT_DEAD_LETTER_DAYS == 90
    assert settings.PARTITION_MAINTENANCE_ENABLED is True
    assert settings.PARTITION_PRECREATE_MONTHS == 2
    assert settings.PARTITION_RETENTION_MONTHS == 4


def test_month_bounds_calculation():
    """Verifies UTC start and end bounds for standard months and year rollover."""
    start_dt, end_dt = get_month_bounds(2026, 11)
    assert start_dt == datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert end_dt == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)

    # December rollover to next year January
    start_dec, end_dec = get_month_bounds(2026, 12)
    assert start_dec == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert end_dec == datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def test_partition_name_formatting():
    """Verifies standardized partition name convention."""
    assert get_partition_name(2026, 1) == "webhook_events_y2026m01"
    assert get_partition_name(2026, 11) == "webhook_events_y2026m11"


def test_composite_primary_key_and_cascade_delete(sync_session):
    """Verifies composite PK on WebhookEvent and composite FK cascade delete on DeliveryAttempt."""
    endpoint = Endpoint(
        name="Partition Test EP",
        slug="part-test-ep",
        target_url="http://localhost:9999/webhook",
    )
    sync_session.add(endpoint)
    sync_session.commit()
    sync_session.refresh(endpoint)

    # 1. Create WebhookEvent (composite PK: id + created_at)
    event_record = WebhookEvent(
        endpoint_id=endpoint.id,
        raw_payload=b'{"track": "32"}',
        status=EventStatus.DELIVERED,
    )
    assert event_record.created_at is not None

    # 2. Create linked DeliveryAttempt
    attempt = DeliveryAttempt(
        event_id=event_record.id,
        event_created_at=event_record.created_at,
        attempt_number=1,
        target_url=endpoint.target_url,
        is_success=True,
        response_status_code=200,
    )
    event_record.attempts.append(attempt)
    sync_session.add(event_record)
    sync_session.commit()

    # 3. Verify attempt exists in database
    saved_attempt = sync_session.execute(
        select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_record.id)
    ).scalar_one_or_none()
    assert saved_attempt is not None
    assert saved_attempt.event_created_at == event_record.created_at

    # 4. Delete parent event and verify automatic CASCADE delete
    sync_session.delete(event_record)
    sync_session.commit()

    # 5. DeliveryAttempt must be purged automatically
    remaining_att = sync_session.execute(
        select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_record.id)
    ).scalar_one_or_none()
    assert remaining_att is None


def test_partition_service_dialect_check(sync_session):
    """Verifies that SQLite dialect is correctly reported as unsupported for PostgreSQL partitioning."""
    assert is_partitioning_supported(sync_session) is False


class _FakePartitionSession:
    """Async session double that records DDL and fails statements containing a marker."""

    def __init__(self, fail_marker: str):
        self.fail_marker = fail_marker
        self.statements: list[str] = []
        self.commits = 0
        self.rollbacks = 0
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    async def execute(self, statement):
        sql = str(statement)
        self.statements.append(sql)
        if self.fail_marker in sql:
            raise RuntimeError(
                "updated partition constraint for default partition would be violated"
            )
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


@pytest.mark.asyncio
async def test_partition_creation_rolls_back_and_continues_after_failure():
    """A failing CREATE must roll back and must not stop the later months."""
    now = datetime.now(timezone.utc)
    current_name = get_partition_name(now.year, now.month)
    fake = _FakePartitionSession(fail_marker=current_name)

    ensured = await ensure_monthly_partitions(fake, months_ahead=1)  # type: ignore[arg-type]

    assert current_name not in ensured
    assert len(ensured) == 1
    assert fake.rollbacks == 1
    assert fake.commits == 1
