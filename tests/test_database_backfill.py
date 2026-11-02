"""Tests for the SQLite legacy column backfill (audit finding 7).

The backfill must not run on a database that Alembic manages. Two sources of
schema truth would let the version table disagree with the real schema.
"""

import sqlite3

from app.database import _migrate_sqlite_schema


class _FakeSyncConn:
    """Stands in for SQLAlchemy's sync connection wrapper."""

    def __init__(self, dbapi_connection):
        self.connection = dbapi_connection


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table});").fetchall()}


def _legacy_db() -> sqlite3.Connection:
    """Returns an in-memory database with the pre-Alembic endpoints table."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE endpoints (id VARCHAR(36) PRIMARY KEY);")
    return conn


def test_backfill_skips_database_managed_by_alembic():
    conn = _legacy_db()
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);")
    conn.execute("INSERT INTO alembic_version (version_num) VALUES ('0008');")
    conn.commit()

    _migrate_sqlite_schema(_FakeSyncConn(conn))

    assert _columns(conn, "endpoints") == {"id"}


def test_backfill_skips_database_with_an_empty_version_table():
    """An empty version table means Alembic created it but has not stamped it."""
    conn = _legacy_db()
    conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);")
    conn.commit()

    _migrate_sqlite_schema(_FakeSyncConn(conn))

    assert "user_id" in _columns(conn, "endpoints")


def test_backfill_updates_unmanaged_legacy_database():
    """A database with no Alembic table keeps the historical upgrade path."""
    conn = _legacy_db()

    _migrate_sqlite_schema(_FakeSyncConn(conn))

    cols = _columns(conn, "endpoints")
    assert "user_id" in cols
    assert "provider_secret_encrypted" in cols
    assert "transformation_rules" in cols


def test_backfill_ignores_database_without_endpoints_table():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY);")
    conn.commit()

    _migrate_sqlite_schema(_FakeSyncConn(conn))

    assert "user_id" not in _columns(conn, "unrelated")
