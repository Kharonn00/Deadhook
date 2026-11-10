"""Tests for migration 0015 (legacy event status normalization).

The pre-enum SQLite databases stored EventStatus member names (PENDING) in
webhook_events.status. The ORM enum parses only the lowercase values. This
test replays the migration chain over a database seeded with legacy rows and
asserts that 0015 normalizes the uppercase row while leaving valid rows
untouched. The migration-parity test (test_schema_drift.py) replays on an
empty database, so it cannot cover data migrations.
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _upgrade(target: str, db_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    env = {**os.environ, "DEBUG": "true", "DATABASE_URL": url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", target],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        pytest.fail(
            f"alembic upgrade {target} failed:\n"
            + (result.stdout or "")
            + (result.stderr or "")
        )


def test_0015_normalizes_legacy_status_and_keeps_valid_rows(tmp_path) -> None:
    db_path = tmp_path / "legacy_status.db"

    # Build the schema up to the revision before the data fix.
    _upgrade("0014_payload_schema_drift", db_path)

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO endpoints (id, name, slug, target_url, secret_token) "
            "VALUES ('ep_legacy', 'Legacy', 'legacy-status', 'https://t.test/hook', 'tok_legacy')"
        )
        # Uppercase row: the pre-enum shape that breaks ORM reads.
        conn.execute(
            "INSERT INTO webhook_events (id, endpoint_id, http_method, headers, "
            "raw_payload, query_params, status, created_at, updated_at) "
            "VALUES ('evt_legacy', 'ep_legacy', 'POST', '{}', x'7b2261223a317d', "
            "'{}', 'PENDING', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        # Lowercase row: a value the ORM already parses; 0015 must not touch it.
        conn.execute(
            "INSERT INTO webhook_events (id, endpoint_id, http_method, headers, "
            "raw_payload, query_params, status, created_at, updated_at) "
            "VALUES ('evt_valid', 'ep_legacy', 'POST', '{}', x'7b2261223a317d', "
            "'{}', 'delivered', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.commit()
    finally:
        conn.close()

    _upgrade("head", db_path)

    conn = sqlite3.connect(db_path)
    try:
        rows = dict(conn.execute("SELECT id, status FROM webhook_events").fetchall())
    finally:
        conn.close()

    assert rows["evt_legacy"] == "pending"
    assert rows["evt_valid"] == "delivered"
