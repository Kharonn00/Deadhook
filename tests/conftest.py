import asyncio
import atexit
import os
import tempfile
from pathlib import Path

# Tests run in development mode by default. Set this BEFORE importing any app
# module: app.config builds a module-level Settings() at import time and would
# otherwise inherit DEBUG from the developer's .env file. Explicit kwarg values
# in individual tests still take precedence over this environment variable.
os.environ["DEBUG"] = "true"
os.environ["EMAIL_PROVIDER"] = "none"
os.environ["REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS"] = "false"

import pytest
import pytest_asyncio
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import NullPool

from app.database import Base, get_db
import app.database as db_module
from app.main import app
from app.models import User, WebhookEvent
from app.services.auth import hash_password, create_session_token
from app.config import settings

def _pid_db_path(pid: int) -> Path:
    override = os.environ.get("DEADHOOK_TEST_DB_FILE")
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / f"deadhook_test_{pid}.db"


def _sqlite_async_url(db_path: Path) -> str:
    # POSIX paths start with '/', producing 'sqlite+aiosqlite:////tmp/...';
    # Windows paths start with 'C:/...', producing 'sqlite+aiosqlite:///C:/...'.
    return f"sqlite+aiosqlite:///{db_path.resolve().as_posix()}"


_DB_PID = os.getpid()
TEST_DB_FILE = str(_pid_db_path(_DB_PID))
TEST_DB_URL = _sqlite_async_url(Path(TEST_DB_FILE))

test_engine = create_async_engine(TEST_DB_URL, echo=False, poolclass=NullPool)
TestSessionLocal = async_sessionmaker(
    bind=test_engine, class_=AsyncSession, expire_on_commit=False
)


def _rebind_test_engine_for_current_pid() -> None:
    """Ensure forked worker processes get an isolated SQLite file and engine."""
    global _DB_PID, TEST_DB_FILE, TEST_DB_URL, test_engine
    current_pid = os.getpid()
    if current_pid == _DB_PID:
        return
    old_engine = test_engine
    try:
        # Do not close file descriptors still owned by the parent process.
        old_engine.sync_engine.dispose(close=False)
    except Exception:
        pass
    _DB_PID = current_pid
    TEST_DB_FILE = str(_pid_db_path(current_pid))
    TEST_DB_URL = _sqlite_async_url(Path(TEST_DB_FILE))
    test_engine = create_async_engine(TEST_DB_URL, echo=False, poolclass=NullPool)
    # Mutate the existing sessionmaker in-place so modules that ran
    # `from tests.conftest import TestSessionLocal` receive the new bind.
    TestSessionLocal.configure(bind=test_engine)
    db_module.engine = test_engine
    db_module.AsyncSessionLocal = TestSessionLocal


def _cleanup_pid_db() -> None:
    """Dispose engine handles and delete this process's temporary SQLite files."""
    try:
        test_engine.sync_engine.dispose(close=False)
    except Exception:
        pass
    if os.environ.get("DEADHOOK_TEST_DB_FILE"):
        return
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            Path(f"{TEST_DB_FILE}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass


atexit.register(_cleanup_pid_db)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_rebind_test_engine_for_current_pid)


def http_response(status_code: int = 200, content: bytes = b"", headers: dict | None = None) -> httpx.Response:
    """Builds a real httpx.Response for dispatcher tests.

    The dispatcher reads the downstream body with read_raw_limited() and
    closes the response with aclose(). A mock object cannot do either, so
    tests patch httpx.AsyncClient.send with this factory.
    """
    return httpx.Response(status_code, content=content, headers=headers or {})


async def get_event(session: AsyncSession, event_id: str):
    """Fetch a WebhookEvent by id.

    webhook_events uses a composite primary key (id, created_at) because the
    table is partitioned by created_at. Session.get() needs both key values, so
    use an explicit filtered select when only the id is known.
    """
    return await session.scalar(select(WebhookEvent).where(WebhookEvent.id == event_id))


async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


app.dependency_overrides[get_db] = override_get_db


@pytest_asyncio.fixture(autouse=True)
async def setup_test_db():
    _rebind_test_engine_for_current_pid()
    # Point application session factory and engine to test engine
    db_module.AsyncSessionLocal = TestSessionLocal
    db_module.engine = test_engine
    settings.ALLOW_PRIVATE_TARGETS = True
    orig_cookie_secure = settings.COOKIE_SECURE
    # Keep the http://test fixture cookie name aligned unless a test opts into Secure mode.
    settings.COOKIE_SECURE = False

    from app.services.limiter import limiter
    from app.routers.auth import auth_limiter
    from app.services.quota import daily_quota
    from app.routers.ingest import invalidate_endpoint_cache
    await limiter.clear()
    await auth_limiter.clear()
    await daily_quota.clear()
    invalidate_endpoint_cache()

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield

    settings.COOKIE_SECURE = orig_cookie_secure
    await asyncio.sleep(0.05)
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Requested-With": "XMLHttpRequest"},
    ) as c:
        yield c


@pytest_asyncio.fixture
async def auth_user(setup_test_db):
    async with TestSessionLocal() as session:
        user = User(
            id="usr_test123",
            email="testuser@example.com",
            hashed_password=hash_password("Password123!"),
            plan="free",
            is_active=True,
            session_version=1,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


@pytest_asyncio.fixture
async def auth_client(auth_user):
    transport = httpx.ASGITransport(app=app)
    token = create_session_token(auth_user.id, session_version=auth_user.session_version)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={settings.SESSION_COOKIE_NAME: token},
        headers={"X-Requested-With": "XMLHttpRequest"},
    ) as c:
        yield c
