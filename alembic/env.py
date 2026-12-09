"""Alembic migration environment for the DeadHook database.

This module wires Alembic to the async engine and the model metadata from
app.models. It reads the connection string from app settings, so no URL
lives in alembic.ini.
"""

import asyncio
import logging
from logging.config import fileConfig
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from alembic import context

from app.config import settings
from app.database import Base
# The model import fills Base.metadata. Alembic autogenerate then sees every
# table; removal would leave the metadata empty.
import app.models  # noqa: F401

config = context.config

# Alembic's config file sets WARN on the root logger. Apply it only when the
# root logger has no handlers. This keeps the app's INFO level for its
# loggers during migration runs.
if config.config_file_name is not None and not logging.getLogger().handlers:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = settings.DATABASE_URL
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """Run migrations with an active database connection."""
    is_sqlite = connection.dialect.name == "sqlite"
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=is_sqlite,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an async engine and run migrations in online mode."""
    from sqlalchemy.ext.asyncio import create_async_engine

    connect_args = {}
    # The SQLite driver rejects cross-thread use. run_sync moves the sync
    # work to a worker thread, so the flag must be off.
    if "sqlite" in settings.DATABASE_URL:
        connect_args["check_same_thread"] = False

    connectable = create_async_engine(
        settings.DATABASE_URL,
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )

    async with connectable.connect() as connection:
        is_pg = connection.dialect.name == "postgresql"
        if is_pg:
            from sqlalchemy import text
            from app.database import _INIT_DB_ADVISORY_LOCK_KEY

            await connection.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": _INIT_DB_ADVISORY_LOCK_KEY},
            )
            await connection.commit()
        try:
            await connection.run_sync(do_run_migrations)
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise
        finally:
            if is_pg:
                from sqlalchemy import text
                from app.database import _INIT_DB_ADVISORY_LOCK_KEY

                try:
                    await connection.rollback()
                    await connection.execute(
                        text("SELECT pg_advisory_unlock(:key)"),
                        {"key": _INIT_DB_ADVISORY_LOCK_KEY},
                    )
                    await connection.commit()
                except Exception:
                    await connection.invalidate()

    await connectable.dispose()


def run_migrations_online() -> None:
    """Determine whether a connection is provided or run async loop."""
    connectable = config.attributes.get("connection", None)
    if connectable is not None:
        do_run_migrations(connectable)
    else:
        asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
