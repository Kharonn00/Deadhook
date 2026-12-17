"""Tests for Track 26: Production Datastore Mandate & PostgreSQL Hardening.

Verifies:
1. Environment validation (development, staging, production, test).
2. Production rejects SQLite and mandates PostgreSQL.
3. Connection pool tuning settings.
4. Worker batch retry leasing behavior across SQLite and PostgreSQL dialects.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.config import Settings
from app.services.worker import RetryWorker

# Production-grade overrides. A production Settings() call must satisfy every
# fail-closed guard: non-default SECRET_KEY, explicit ALLOWED_HOSTS, and a
# payload encryption key. Tests that assert production behaviour must pass
# these values explicitly instead of relying on the developer's .env file.
PROD_OVERRIDES: dict[str, Any] = dict(
    DEBUG=False,
    SECRET_KEY="a" * 40,
    ALLOWED_HOSTS=["api.deadhook.test"],
    BASE_URL="https://api.deadhook.test",
    PAYLOAD_ENCRYPTION_KEY="b" * 40,
    METRICS_SECRET_TOKEN="metrics-token",
)


def test_environment_validation():
    """Verify ENVIRONMENT accepts valid environments and rejects invalid values."""
    s_dev = Settings(ENVIRONMENT="development")
    assert s_dev.ENVIRONMENT == "development"

    s_prod = Settings(
        ENVIRONMENT="production",
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db",
        **PROD_OVERRIDES,
    )
    assert s_prod.ENVIRONMENT == "production"

    s_test = Settings(ENVIRONMENT="test")
    assert s_test.ENVIRONMENT == "test"

    with pytest.raises(ValueError, match="ENVIRONMENT must be one of"):
        Settings(ENVIRONMENT="invalid_env")


def test_production_rejects_sqlite():
    """Verify that ENVIRONMENT='production' strictly rejects SQLite."""
    with pytest.raises(ValueError, match="PostgreSQL is mandated for production deployments"):
        Settings(
            ENVIRONMENT="production",
            DATABASE_URL="sqlite+aiosqlite:///./deadhook.db",
            **PROD_OVERRIDES,
        )


def test_production_allows_postgresql():
    """Verify that ENVIRONMENT='production' allows PostgreSQL."""
    s = Settings(
        ENVIRONMENT="production",
        DATABASE_URL="postgresql+asyncpg://postgres:secret@localhost:5432/deadhook",
        **PROD_OVERRIDES,
    )
    assert "postgresql" in s.DATABASE_URL


def test_debug_false_mandates_postgresql_unless_test():
    """Verify that DEBUG=False rejects SQLite outside test environments."""
    with pytest.raises(ValueError, match="PostgreSQL is mandated for production deployments"):
        Settings(
            DEBUG=False,
            ENVIRONMENT="development",
            SECRET_KEY="a" * 32,
            PAYLOAD_ENCRYPTION_KEY="b" * 32,
            DATABASE_URL="sqlite+aiosqlite:///./deadhook.db",
        )

    # In test environment, SQLite is permitted for local test harnesses
    s_test = Settings(
        DEBUG=False,
        ENVIRONMENT="test",
        SECRET_KEY="a" * 32,
        PAYLOAD_ENCRYPTION_KEY="b" * 32,
        DATABASE_URL="sqlite+aiosqlite:///./test_deadhook.db",
    )
    assert s_test.ENVIRONMENT == "test"


def test_connection_pool_configuration():
    """Verify PostgreSQL connection pool settings are configurable."""
    s = Settings(
        DB_POOL_SIZE=30,
        DB_MAX_OVERFLOW=60,
        DB_POOL_TIMEOUT=45.0,
        DB_POOL_RECYCLE=600,
        DB_POOL_PRE_PING=True,
    )
    assert s.DB_POOL_SIZE == 30
    assert s.DB_MAX_OVERFLOW == 60
    assert s.DB_POOL_TIMEOUT == 45.0
    assert s.DB_POOL_RECYCLE == 600
    assert s.DB_POOL_PRE_PING is True


@pytest.mark.asyncio
async def test_worker_fetch_and_claim_postgresql_skip_locked():
    """Verify PostgreSQL dialect executes FOR UPDATE SKIP LOCKED batch lease."""
    worker = RetryWorker()

    mock_session = AsyncMock()
    # Mock dialect name as postgresql
    mock_session.bind.dialect.name = "postgresql"

    # Mock select result returning 2 (id, created_at) rows. The PostgreSQL
    # claim path selects the composite key for partition pruning. The first
    # execute call is the pre-claim aging pass (audit CHN-1): give it rowcount
    # 0 so no extra commit happens; the third call is the lease UPDATE.
    mock_result = MagicMock()
    mock_result.all.return_value = [
        ("evt_001", "2026-11-28T00:00:00+00:00"),
        ("evt_002", "2026-11-28T00:00:01+00:00"),
    ]
    aging_result = MagicMock()
    aging_result.rowcount = 0
    update_result = MagicMock()
    update_result.rowcount = 2
    mock_session.execute = AsyncMock(side_effect=[aging_result, mock_result, update_result])

    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_session
    mock_cm.__aexit__.return_value = None

    with patch("app.services.worker.AsyncSessionLocal", return_value=mock_cm):
        claimed_ids = await worker._fetch_and_claim_due_retries(batch_size=50)

    assert claimed_ids == ["evt_001", "evt_002"]
    # Verify execute was called three times: aging pass, SELECT FOR UPDATE,
    # then the lease UPDATE (audit CHN-1 added the pre-claim aging pass).
    assert mock_session.execute.await_count == 3
    mock_session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_fetch_and_claim_sqlite_fallback():
    """Verify SQLite dialect queries candidate IDs and claims individually."""
    worker = RetryWorker()
    worker.is_running = True

    mock_session = AsyncMock()
    mock_session.bind.dialect.name = "sqlite"

    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = ["evt_003", "evt_004"]
    mock_session.execute.return_value = mock_result

    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_session
    mock_cm.__aexit__.return_value = None

    with patch("app.services.worker.AsyncSessionLocal", return_value=mock_cm), \
         patch.object(worker, "_claim_lease", AsyncMock(side_effect=[True, False])):
        claimed_ids = await worker._fetch_and_claim_due_retries(batch_size=50)

    # First event claimed successfully, second collided and skipped
    assert claimed_ids == ["evt_003"]
