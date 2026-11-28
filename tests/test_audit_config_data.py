"""Audit tests for config, migrations, partitioning, middleware, and backup TLS."""

from datetime import datetime, timezone
import os
from pathlib import Path
import ssl
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from app.config import Settings
from app.main import (
    HostHeaderValidationMiddleware,
    RequestBodyLimitMiddleware,
    SecurityHeadersMiddleware,
    app as deadhook_app,
)
from app.services.partition import drop_expired_partitions
from scripts.backup_prod_db import _chmod_best_effort, resolve_ssl_option

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def setup_test_db():
    """Skip conftest async SQLite setup for pure unit/ASGI tests."""
    yield


def _base_nondebug_kwargs(**overrides):
    data = dict(
        _env_file=None,
        ENVIRONMENT="staging",
        DEBUG=False,
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/deadhook",
        SECRET_KEY="s" * 40,
        PAYLOAD_ENCRYPTION_KEY="k" * 40,
        METRICS_SECRET_TOKEN="metrics-token",
        ALLOWED_HOSTS=["staging.deadhook.example"],
    )
    data.update(overrides)
    return data


def test_staging_nondebug_wildcard_allowed_hosts_raises():
    with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
        Settings(**_base_nondebug_kwargs(ALLOWED_HOSTS=["*"]))


def test_onboarding_resend_rejected_under_is_production():
    with pytest.raises(ValueError, match="onboarding@resend.dev"):
        Settings(
            **_base_nondebug_kwargs(
                ENVIRONMENT="staging",
                EMAIL_PROVIDER="resend",
                RESEND_API_KEY="re_test_123",
                EMAIL_FROM="DeadHook <onboarding@resend.dev>",
            )
        )


def test_encrypt_payloads_at_rest_false_rejected_in_prod():
    with pytest.raises(ValueError, match="ENCRYPT_PAYLOADS_AT_REST"):
        Settings(**_base_nondebug_kwargs(ENCRYPT_PAYLOADS_AT_REST=False))


def test_queue_backend_redis_without_redis_url_rejected():
    with pytest.raises(ValueError, match="REDIS_URL must be set when QUEUE_BACKEND='redis'"):
        Settings(**_base_nondebug_kwargs(QUEUE_BACKEND="redis", REDIS_URL=None))


def test_invalid_web_concurrency_handled():
    assert Settings(_env_file=None, DEBUG=True, WEB_CONCURRENCY="invalid").WEB_CONCURRENCY == 1
    assert Settings(_env_file=None, DEBUG=True, WEB_CONCURRENCY="0").WEB_CONCURRENCY == 1
    assert Settings(_env_file=None, DEBUG=True, WEB_CONCURRENCY="-3").WEB_CONCURRENCY == 1
    assert Settings(_env_file=None, DEBUG=True, WEB_CONCURRENCY="4").WEB_CONCURRENCY == 4


@pytest.mark.asyncio
async def test_websocket_scope_with_bad_host_rejected():
    sent: list[dict] = []
    inner_called = False

    async def inner_app(scope, receive, send):
        nonlocal inner_called
        inner_called = True

    mw = HostHeaderValidationMiddleware(inner_app)

    async def receive():
        return {"type": "websocket.connect"}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "websocket",
        "path": "/ws/dashboard",
        "headers": [(b"host", b"evil.attacker.example")],
    }
    with patch("app.services.auth.settings.ALLOWED_HOSTS", ["good.deadhook.example"]):
        await mw(scope, receive, send)

    assert inner_called is False
    assert len(sent) == 1
    assert sent[0]["type"] == "websocket.close"
    assert sent[0]["code"] == 1008


def test_csp_no_ws_wildcard_and_permissions_policy_present():
    with patch("app.main.settings.DEBUG", False), patch(
        "app.main.settings.BASE_URL", "https://app.deadhook.example"
    ), patch("app.main.settings.ALLOWED_HOSTS", ["app.deadhook.example"]):
        client = TestClient(deadhook_app)
        resp = client.get("/healthz", headers={"Host": "app.deadhook.example"})
    assert resp.status_code == 200
    csp = resp.headers["Content-Security-Policy"]
    connect_part = [p.strip() for p in csp.split(";") if p.strip().startswith("connect-src")][0]
    tokens = connect_part.split()[1:]
    assert "ws:" not in tokens
    assert "wss:" not in tokens
    assert "wss://app.deadhook.example" in tokens
    assert (
        resp.headers["Permissions-Policy"]
        == "camera=(), microphone=(), geolocation=(), payment=()"
    )


@pytest.mark.asyncio
async def test_body_limit_middleware_no_double_response():
    sent: list[dict] = []

    async def streaming_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await receive()
        await receive()

    mw = RequestBodyLimitMiddleware(streaming_app, max_body_bytes=4)
    chunks = iter(
        [
            {"type": "http.request", "body": b"123456", "more_body": False},
        ]
    )

    async def receive():
        return next(chunks, {"type": "http.request", "body": b"", "more_body": False})

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "method": "POST", "path": "/test", "headers": []}
    await mw(scope, receive, send)

    start_messages = [m for m in sent if m.get("type") == "http.response.start"]
    assert len(start_messages) == 1
    assert start_messages[0]["status"] == 200


@pytest.mark.asyncio
async def test_partition_delete_sql_bounded():
    executed: list[tuple[str, object]] = []

    class FakeSession:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def execute(self, stmt, params=None):
            sql = str(stmt)
            executed.append((sql, params))
            if "FROM pg_tables" in sql:
                res = SimpleNamespace(fetchall=lambda: [("webhook_events_y2020m01",)])
                return res
            if "SELECT 1 FROM" in sql:
                # In-flight probe: the fake partition holds no pending or
                # retrying events, so the drop may proceed.
                return SimpleNamespace(scalar_one_or_none=lambda: None)
            return SimpleNamespace()

        async def commit(self):
            pass

        async def rollback(self):
            pass

    dropped = await drop_expired_partitions(FakeSession(), retention_months=4)  # type: ignore[arg-type]
    assert dropped == ["webhook_events_y2020m01"]
    delete_calls = [(sql, params) for sql, params in executed if "DELETE FROM delivery_attempts" in sql]
    assert len(delete_calls) == 1
    sql, params = delete_calls[0]
    assert "event_created_at >= :start_dt" in sql
    assert "event_created_at < :end_dt" in sql
    assert params == {
        "start_dt": datetime(2020, 1, 1, 0, 0, tzinfo=timezone.utc),
        "end_dt": datetime(2020, 2, 1, 0, 0, tzinfo=timezone.utc),
    }


def test_migration_0016_revision_len_and_sqlite_noop(tmp_path):
    mig_path = ROOT / "alembic" / "versions" / "0016_restore_pg_fk_indexes.py"
    assert mig_path.exists()
    content = mig_path.read_text(encoding="utf-8")
    assert 'revision: str = "0016_restore_pg_fk_indexes"' in content
    assert len("0016_restore_pg_fk_indexes") <= 32

    db_path = tmp_path / "mig_test.db"
    env = {**os.environ, "DEBUG": "true", "DATABASE_URL": f"sqlite+aiosqlite:///{db_path.as_posix()}"}
    res = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_backup_script_sslmode_and_permissions(tmp_path):
    for mode in ("disable", "allow", "prefer"):
        with pytest.raises(ValueError, match="refusing insecure sslmode"):
            resolve_ssl_option(mode, allow_insecure_tls=False)

    assert resolve_ssl_option("disable", allow_insecure_tls=True) is None
    assert resolve_ssl_option("require") == "require"

    ctx_ca = resolve_ssl_option("verify-ca")
    assert isinstance(ctx_ca, ssl.SSLContext)
    assert ctx_ca.check_hostname is False
    assert ctx_ca.verify_mode == ssl.CERT_REQUIRED

    ctx_full = resolve_ssl_option("verify-full")
    assert isinstance(ctx_full, ssl.SSLContext)
    assert ctx_full.check_hostname is True
    assert ctx_full.verify_mode == ssl.CERT_REQUIRED

    test_dir = tmp_path / "bkp"
    test_dir.mkdir()
    test_file = test_dir / "manifest.json"
    test_file.write_text("{}", encoding="utf-8")
    _chmod_best_effort(test_dir, 0o700)
    _chmod_best_effort(test_file, 0o600)
    if os.name == "posix":
        assert (test_dir.stat().st_mode & 0o777) == 0o700
        assert (test_file.stat().st_mode & 0o777) == 0o600
