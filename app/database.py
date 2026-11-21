from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import event, text
from sqlite3 import Connection as SQLite3Connection
from typing import AsyncGenerator
import logging

from app.config import settings

logger = logging.getLogger(__name__)

# Engine configuration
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

# If SQLite, set WAL mode and busy timeout for safe concurrent operations
if "sqlite" in settings.DATABASE_URL:
    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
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
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


def _run_alembic_upgrade(sync_conn) -> None:
    """Runs Alembic migrations programmatically on the active connection."""
    from alembic.config import Config
    from alembic import command
    from pathlib import Path

    ini_path = Path(__file__).resolve().parent.parent / "alembic.ini"
    alembic_cfg = Config(str(ini_path))
    alembic_cfg.attributes["connection"] = sync_conn
    command.upgrade(alembic_cfg, "head")


_INIT_DB_ADVISORY_LOCK_KEY = 421087349102348101


async def init_db() -> None:
    async with engine.connect() as conn:
        is_pg = conn.dialect.name == "postgresql"
        if is_pg:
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
                    await conn.execute(
                        text("SELECT pg_advisory_unlock(:key)"),
                        {"key": _INIT_DB_ADVISORY_LOCK_KEY},
                    )
                    await conn.commit()
                except Exception:
                    logger.warning(
                        "Failed to release PostgreSQL advisory lock in init_db.",
                        exc_info=True,
                    )
    logger.info("Database tables and Alembic migrations initialized successfully.")
