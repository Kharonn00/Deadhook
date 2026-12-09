"""Configure async SQLAlchemy engines, sessions, and schema startup for DeadHook."""

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import event, text
from sqlite3 import Connection as SQLite3Connection
from typing import AsyncGenerator
import logging

from app.config import settings

logger = logging.getLogger(__name__)

# Configure backend-specific connection and pool options for the async engine.
engine_kwargs = {
    "echo": settings.DEBUG,
}

if "sqlite" in settings.DATABASE_URL:
    engine_kwargs["connect_args"] = {"check_same_thread": False}
elif "postgresql" in settings.DATABASE_URL or "asyncpg" in settings.DATABASE_URL:
    engine_kwargs["pool_size"] = settings.DB_POOL_SIZE
    engine_kwargs["max_overflow"] = settings.DB_MAX_OVERFLOW
    engine_kwargs["pool_timeout"] = settings.DB_POOL_TIMEOUT
    engine_kwargs["pool_recycle"] = settings.DB_POOL_RECYCLE
    engine_kwargs["pool_pre_ping"] = settings.DB_POOL_PRE_PING

engine = create_async_engine(
    settings.DATABASE_URL,
    **engine_kwargs,
)

# Enable SQLite WAL mode, busy timeout, and foreign keys on every new connection.
if "sqlite" in settings.DATABASE_URL:

    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        """Apply SQLite concurrency and foreign-key pragmas on connection open.

        WAL mode allows concurrent readers with a writer. `busy_timeout` retries
        locked writes for 5 seconds, and `foreign_keys` enforces cascades.

        Args:
            dbapi_connection: Raw SQLite DB-API connection object.
            connection_record: SQLAlchemy connection pool record.
        """
        if isinstance(dbapi_connection, SQLite3Connection):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=5000;")
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.close()

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    """Define the declarative base class for all DeadHook ORM models."""

    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session for a single request lifecycle.

    Yields:
        Active `AsyncSession` instance closed when the request ends.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


def _run_alembic_upgrade(sync_conn) -> None:
    """Apply pending Alembic migrations on an active synchronous connection.

    Args:
        sync_conn: Synchronous SQLAlchemy connection passed by `run_sync`.
    """
    from alembic.config import Config
    from alembic import command
    from pathlib import Path

    ini_path = Path(__file__).resolve().parent.parent / "alembic.ini"
    alembic_cfg = Config(str(ini_path))
    alembic_cfg.attributes["connection"] = sync_conn
    command.upgrade(alembic_cfg, "head")


# Fixed 64-bit lock key that serializes PostgreSQL startup migrations.
_INIT_DB_ADVISORY_LOCK_KEY = 421087349102348101


async def init_db() -> None:
    """Apply Alembic migrations while serializing startup DDL on PostgreSQL.

    On PostgreSQL, acquire a session advisory lock so concurrent replicas do not
    race during startup DDL. Release the lock in a `finally` block before
    returning the connection to the pool.
    """
    async with engine.connect() as conn:
        is_pg = conn.dialect.name == "postgresql"
        if is_pg:
            # Serialize concurrent replica startup DDL with a PostgreSQL lock.
            await conn.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": _INIT_DB_ADVISORY_LOCK_KEY},
            )
            await conn.commit()
        try:
            await conn.run_sync(_run_alembic_upgrade)
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
        finally:
            if is_pg:
                try:
                    # Release the advisory lock before returning the connection.
                    await conn.rollback()
                    await conn.execute(
                        text("SELECT pg_advisory_unlock(:key)"),
                        {"key": _INIT_DB_ADVISORY_LOCK_KEY},
                    )
                    await conn.commit()
                except Exception:
                    logger.warning(
                        "Failed to release PostgreSQL advisory lock in init_db; invalidating connection.",
                        exc_info=True,
                    )
                    await conn.invalidate()
    logger.info("Database tables and Alembic migrations initialized successfully.")
