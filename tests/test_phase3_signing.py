"""Phase 3 tests: outbound signing uses only the dedicated signing secret.

Migration 0008 set signing_secret = secret_token for legacy rows. The
dispatcher must not fall back to the ingest token when signing_secret is
missing, and migration 0013 must rotate the legacy rows.
"""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select, update

from app import database
from app.models import Endpoint, WebhookEvent, EventStatus
from app.services.dispatcher import dispatch_event
from app.services.signature import generate_deadhook_signature

ROOT = Path(__file__).resolve().parents[1]


async def _seed_dispatch(signing_secret, secret_token: str) -> tuple[str, bytes]:
    async with database.AsyncSessionLocal() as session:
        endpoint = Endpoint(
            name="Signing Store",
            slug=f"signing-{secret_token[-4:]}",
            target_url="http://mock-destination.local/webhook",
            secret_token=secret_token,
            signing_secret=signing_secret,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)
        endpoint_id = endpoint.id

        payload = b'{"signed": true}'
        event = WebhookEvent(
            endpoint_id=endpoint_id,
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=payload,
            status=EventStatus.PENDING,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        return event.id, payload


@pytest.mark.asyncio
async def test_dispatcher_signs_with_dedicated_secret_not_ingest_token(setup_test_db):
    event_id, payload = await _seed_dispatch("dedicated_signing_key", "ingest_token_abc")

    mock_resp = httpx.Response(200, json={"ok": True})
    with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = mock_resp
        async with database.AsyncSessionLocal() as session:
            success, _ = await dispatch_event(session, event_id)
    assert success is True

    request = mock_send.call_args.args[0]
    header = request.headers.get("X-DeadHook-Signature")

    # Recompute the expected signature with the timestamp the dispatcher
    # actually used (parsed from the header). Recomputing with a fresh wall
    # clock races the dispatch whenever it crosses a second boundary.
    header_timestamp = int(header.split(",")[0].split("=")[1])
    assert header == generate_deadhook_signature(
        payload, "dedicated_signing_key", timestamp=header_timestamp
    )
    assert header != generate_deadhook_signature(
        payload, "ingest_token_abc", timestamp=header_timestamp
    )


@pytest.mark.asyncio
async def test_dispatcher_does_not_sign_without_a_signing_secret(setup_test_db):
    event_id, _ = await _seed_dispatch(None, "ingest_token_no_signing")

    async with database.AsyncSessionLocal() as session:
        endpoint_id = await session.scalar(
            select(WebhookEvent.endpoint_id).where(WebhookEvent.id == event_id)
        )
        await session.execute(
            update(Endpoint)
            .where(Endpoint.id == endpoint_id)
            .values(signing_secret_encrypted=None, _signing_secret_legacy=None)
        )
        await session.commit()

    mock_resp = httpx.Response(200, json={"ok": True})
    with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = mock_resp
        async with database.AsyncSessionLocal() as session:
            success, _ = await dispatch_event(session, event_id)
    assert success is True
    request = mock_send.call_args.args[0]
    assert request.headers.get("X-DeadHook-Signature") is None


def _run_alembic(env: dict, *args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_migration_0013_rotates_legacy_signing_secrets(tmp_path):
    db_path = tmp_path / "rotate.db"
    env = {
        **os.environ,
        "DEBUG": "true",
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path.as_posix()}",
    }
    _run_alembic(env, "upgrade", "0012_partition_webhook_events")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO endpoints (id, name, slug, target_url, secret_token, signing_secret) "
            "VALUES (?,?,?,?,?,?)",
            ("ep_legacy_equal", "Legacy Equal", "legacy-equal", "http://x/1", "tok_equal", "tok_equal"),
        )
        conn.execute(
            "INSERT INTO endpoints (id, name, slug, target_url, secret_token, signing_secret) "
            "VALUES (?,?,?,?,?,?)",
            ("ep_legacy_null", "Legacy Null", "legacy-null", "http://x/2", "tok_null", None),
        )
        conn.execute(
            "INSERT INTO endpoints (id, name, slug, target_url, secret_token, signing_secret) "
            "VALUES (?,?,?,?,?,?)",
            ("ep_modern", "Modern", "modern", "http://x/3", "tok_modern", "dedicated_value"),
        )
        conn.commit()
    finally:
        conn.close()

    _run_alembic(env, "upgrade", "0013_rotate_legacy_secrets")

    conn = sqlite3.connect(db_path)
    try:
        rows = dict(
            (row[0], row[1])
            for row in conn.execute("SELECT id, signing_secret FROM endpoints")
        )
    finally:
        conn.close()

    assert rows["ep_legacy_equal"] != "tok_equal"
    assert len(rows["ep_legacy_equal"]) == 64
    assert rows["ep_legacy_null"] is not None
    assert len(rows["ep_legacy_null"]) == 64
    assert rows["ep_modern"] == "dedicated_value"


def test_migration_0017_encrypts_signing_secrets(tmp_path):
    """Verify migration 0017 encrypts signing_secret values and clears plaintext."""
    from app.services.crypto import decrypt_payload

    db_path = tmp_path / "encrypt_sig.db"
    env = {
        **os.environ,
        "DEBUG": "true",
        "DATABASE_URL": f"sqlite+aiosqlite:///{db_path.as_posix()}",
    }
    _run_alembic(env, "upgrade", "0012_partition_webhook_events")

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO endpoints (id, name, slug, target_url, secret_token, signing_secret) "
            "VALUES (?,?,?,?,?,?)",
            ("ep_modern", "Modern", "modern", "http://x/3", "tok_modern", "dedicated_value_1234567890123456"),
        )
        conn.commit()
    finally:
        conn.close()

    _run_alembic(env, "upgrade", "head")

    conn = sqlite3.connect(db_path)
    try:
        rows = list(
            conn.execute("SELECT id, signing_secret, signing_secret_encrypted FROM endpoints")
        )
    finally:
        conn.close()

    assert len(rows) == 1
    ep_id, plain_col, enc_col = rows[0]
    assert ep_id == "ep_modern"
    assert plain_col is None
    assert enc_col is not None
    assert bytes(enc_col).startswith(b"DHG1")
    assert decrypt_payload(bytes(enc_col)).decode("utf-8") == "dedicated_value_1234567890123456"
