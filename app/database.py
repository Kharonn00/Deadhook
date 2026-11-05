from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import event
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


def _migrate_sqlite_schema(sync_conn) -> None:
    """Safely backfills missing columns in existing SQLite installations without data loss."""
    raw_conn = sync_conn.connection
    cursor = raw_conn.cursor()
    try:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='endpoints';")
        if not cursor.fetchone():
            return

        # Alembic owns the schema once its version table holds a revision. The
        # raw ALTER statements below exist only for databases created before
        # Alembic was introduced. Running both paths lets the two disagree: the
        # version table then claims a schema that the raw DDL changed.
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='alembic_version';")
        if cursor.fetchone():
            cursor.execute("SELECT version_num FROM alembic_version;")
            if cursor.fetchone():
                logger.debug("Alembic manages this SQLite database. Skipping the legacy column backfill.")
                return

        cursor.execute("PRAGMA table_info(endpoints);")
        existing_cols = {row[1] for row in cursor.fetchall()}

        col_defs = {
            "user_id": "VARCHAR(36)",
            "rate_limit_per_minute": "INTEGER DEFAULT 60",
            "rate_limit_burst": "INTEGER DEFAULT 10",
            "provider": "VARCHAR(32) DEFAULT 'generic'",
            "provider_secret_encrypted": "BLOB",
            "filter_events_include": "TEXT",
            "filter_events_exclude": "TEXT",
            "retention_days_delivered": "INTEGER",
            "retention_days_dead_letter": "INTEGER",
            "archive_cold_storage": "BOOLEAN",
            "custom_headers_encrypted": "BLOB",
            "transformation_rules": "TEXT",
        }

        for col, definition in col_defs.items():
            if col not in existing_cols:
                logger.info(f"Adding missing column '{col}' to 'endpoints' table...")
                cursor.execute(f"ALTER TABLE endpoints ADD COLUMN {col} {definition};")

        # Check endpoint_destinations table
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='endpoint_destinations';")
        if cursor.fetchone():
            cursor.execute("PRAGMA table_info(endpoint_destinations);")
            dest_existing_cols = {row[1] for row in cursor.fetchall()}
            if "transformation_rules" not in dest_existing_cols:
                logger.info("Adding missing column 'transformation_rules' to 'endpoint_destinations' table...")
                cursor.execute("ALTER TABLE endpoint_destinations ADD COLUMN transformation_rules TEXT;")
    finally:
        cursor.close()


def _normalize_sqlite_event_status(sync_conn) -> None:
    """Normalizes legacy uppercase status values in SQLite to lowercase."""
    raw_conn = sync_conn.connection
    cursor = raw_conn.cursor()
    try:
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='webhook_events';")
        if cursor.fetchone():
            cursor.execute("UPDATE webhook_events SET status = lower(status) WHERE status != lower(status);")
            raw_conn.commit()
    finally:
        cursor.close()


def _run_alembic_upgrade(sync_conn) -> None:
    """Runs Alembic migrations programmatically on the active connection."""
    from alembic.config import Config
    from alembic import command
    from pathlib import Path

    ini_path = Path(__file__).resolve().parent.parent / "alembic.ini"
    alembic_cfg = Config(str(ini_path))
    alembic_cfg.attributes["connection"] = sync_conn
    command.upgrade(alembic_cfg, "head")


async def init_db() -> None:
    async with engine.begin() as conn:
        if "sqlite" in settings.DATABASE_URL:
            await conn.run_sync(_migrate_sqlite_schema)
        await conn.run_sync(_run_alembic_upgrade)
        if "sqlite" in settings.DATABASE_URL:
            await conn.run_sync(_normalize_sqlite_event_status)
    logger.info("Database tables and Alembic migrations initialized successfully.")
