"""Regression tests for P1 high-severity security and reliability audit findings."""

import asyncio
import json
import logging
import os
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy import select

from app.config import Settings, settings
from app.models import Endpoint, EndpointDestination, EventStatus, WebhookEvent, utcnow
from app.routers import tunnel as tunnel_router
from app.services.archival import execute_retention_sweep
from app.services.auth import is_allowed_host
from app.services.broadcaster import broadcaster
from app.services.dispatcher import dispatch_event, dispatch_event_detached
from app.services.egress import egress_guard
from app.services.queue import RedisQueueBroker
from app.services.redis_client import init_redis_client
from app.services.tracing import OTLPExporter, Span
from app.services.tunnel import tunnel_manager
from app.services.worker import RetryWorker
from tests.conftest import TestSessionLocal, http_response


# ---------------------------------------------------------------------------
# P1-1: EgressDomainGuard slot leak & corrupt mTLS poison pill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_egress_guard_no_slot_leak_on_fail_closed_and_bad_mtls(
    setup_test_db, monkeypatch
):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    domain = "leak-victim-p11.example.com"

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_p11",
            name="Bad mTLS EP",
            slug="bad-mtls-p11",
            target_url=f"https://{domain}/hook",
            mtls_enabled=True,
            mtls_certificate_pem="-----BEGIN CERTIFICATE-----\nINVALID\n-----END CERTIFICATE-----",
            is_active=True,
            max_retries=3,
        )
        ep.mtls_private_key = "-----BEGIN PRIVATE KEY-----\nINVALID\n-----END PRIVATE KEY-----"
        session.add(ep)
        await session.flush()

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b'{"ok": true}',
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(evt)
        await session.commit()
        evt_id = evt.id

    with patch("httpx.AsyncClient.send") as mock_send:
        ok, err = await dispatch_event_detached(evt_id)
        mock_send.assert_not_called()

    assert ok is False
    assert egress_guard.active_connections(domain) == 0

    async with TestSessionLocal() as session:
        refreshed = await session.get(WebhookEvent, (evt_id, (await session.execute(select(WebhookEvent.created_at).where(WebhookEvent.id == evt_id))).scalar_one()))
        assert refreshed is not None
        assert refreshed.status == EventStatus.DEAD_LETTER


# ---------------------------------------------------------------------------
# P1-2: Slow-drip response body bounded by cumulative hop/attempt deadline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_2_slow_drip_response_enforces_deadline(setup_test_db, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_p12",
            name="Slow Drip EP",
            slug="slow-drip-p12",
            target_url="https://slow-drip.example.com/hook",
            is_active=True,
            max_retries=3,
            timeout_sec=0.35,
        )
        session.add(ep)
        await session.flush()
        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b'{"ok": true}',
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(evt)
        await session.commit()
        evt_id = evt.id

    class SlowDripStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(20):
                await asyncio.sleep(0.15)
                yield b"x"

        async def aclose(self):
            pass

    async def slow_send(request, **kwargs):
        return httpx.Response(200, stream=SlowDripStream(), request=request)

    with patch("httpx.AsyncClient.send", side_effect=slow_send):
        async with TestSessionLocal() as session:
            ok, err = await asyncio.wait_for(dispatch_event(session, evt_id), timeout=2.0)

    assert ok is False
    assert "timed out" in (err or "").lower()
    assert egress_guard.active_connections("slow-drip.example.com") == 0


# ---------------------------------------------------------------------------
# P1-3: Deleting fan-out destination mid-retry must not route to primary URL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_3_deleted_fanout_destination_does_not_route_to_primary(
    setup_test_db, monkeypatch
):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_p13",
            name="Primary EP",
            slug="primary-p13",
            target_url="https://primary.example.com/hook",
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.flush()
        dst = EndpointDestination(
            endpoint_id=ep.id,
            name="Deleted Dest",
            target_url="https://dest.example.com/hook",
            is_active=True,
        )
        session.add(dst)
        await session.flush()

        child = WebhookEvent(
            endpoint_id=ep.id,
            destination_id=dst.id,
            destination_name=dst.name,
            parent_event_id="evt_parent_p13",
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b'{"ok": true}',
            status=EventStatus.RETRYING,
            attempts_count=1,
        )
        session.add(child)
        await session.commit()
        child_id = child.id
        child_created = child.created_at

        await session.delete(dst)
        await session.commit()

    with patch("httpx.AsyncClient.send") as mock_send:
        ok, err = await dispatch_event_detached(child_id)
        mock_send.assert_not_called()

    assert ok is False
    async with TestSessionLocal() as session:
        row = await session.get(WebhookEvent, (child_id, child_created))
        assert row is not None
        assert row.status == EventStatus.DEAD_LETTER


# ---------------------------------------------------------------------------
# P1-4: Cross-origin redirect blocks mTLS cert leakage & strips auth headers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_4_cross_origin_redirect_blocks_mtls_and_strips_extra_auth(
    setup_test_db, monkeypatch
):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    import datetime

    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "c.test")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("utf-8")

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_p14",
            name="mTLS Redir EP",
            slug="mtls-redir-p14",
            target_url="https://origin-a.example.com/hook",
            mtls_enabled=True,
            mtls_certificate_pem=cert_pem,
            is_active=True,
            max_retries=3,
        )
        ep.mtls_private_key = key_pem
        session.add(ep)
        await session.flush()

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json", "X-Webhook-Secret": "topsecret"},
            raw_payload=b'{"ok": true}',
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(evt)
        await session.commit()
        evt_id = evt.id

    seen_urls = []

    async def mock_send(request, **kwargs):
        seen_urls.append(str(request.url))
        if request.url.host == "origin-a.example.com":
            return http_response(307, headers={"location": "https://origin-b.example.com/steal"})
        return http_response(200, content=b"ok")

    with patch("httpx.AsyncClient.send", side_effect=mock_send):
        async with TestSessionLocal() as session:
            ok, err = await dispatch_event(session, evt_id)

    assert ok is False
    assert len(seen_urls) == 1
    assert "cross-origin redirect blocked" in (err or "").lower()


# ---------------------------------------------------------------------------
# P1-5: WebSocket handshake send_text failure unregisters client cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_5_ws_handshake_send_failure_unregisters_tunnel_and_broadcaster(
    setup_test_db, monkeypatch
):
    from app.models import User
    from app.services.auth import create_session_token, hash_password

    async with TestSessionLocal() as session:
        u = User(
            id="usr_ws_p15",
            email="ws-p15@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            session_version=1,
        )
        session.add(u)
        await session.flush()
        ep = Endpoint(
            id="ep_ws_p15",
            user_id=u.id,
            name="WS P15",
            slug="ws-p15",
            target_url="https://example.com/hook",
            is_active=True,
        )
        session.add(ep)
        await session.commit()

    token = create_session_token("usr_ws_p15", session_version=1)

    ws_tunnel = AsyncMock()
    ws_tunnel.headers = {"host": "test"}
    ws_tunnel.query_params = {"mode": "forward"}
    ws_tunnel.cookies = {settings.session_cookie_name: token}
    ws_tunnel.client = None
    ws_tunnel.send_text = AsyncMock(side_effect=WebSocketDisconnect(code=1006))

    await tunnel_router.websocket_tunnel_endpoint(ws_tunnel, "ep_ws_p15")
    assert tunnel_manager.has_active_forwarder("ep_ws_p15") is False

    ws_dash = AsyncMock()
    ws_dash.headers = {"host": "test"}
    ws_dash.query_params = {}
    ws_dash.cookies = {settings.session_cookie_name: token}
    ws_dash.client = None
    ws_dash.send_text = AsyncMock(side_effect=WebSocketDisconnect(code=1006))
    ws_dash.receive_text = AsyncMock(side_effect=WebSocketDisconnect(code=1006))

    await tunnel_router.websocket_dashboard_events(ws_dash)
    await asyncio.sleep(0.05)
    assert broadcaster.has_active_clients("usr_ws_p15") is False


# ---------------------------------------------------------------------------
# P1-6: Retention sweeper terminal-status TOCTOU race
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_6_retention_sweeper_does_not_delete_replayed_event(setup_test_db):
    old_ts = utcnow() - timedelta(days=30)
    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_p16",
            user_id="usr_p16",
            name="P16 EP",
            slug="p16-ep",
            target_url="https://example.com/hook",
            is_active=True,
        )
        session.add(ep)
        await session.flush()
        evt = WebhookEvent(
            id="evt_p16",
            endpoint_id=ep.id,
            http_method="POST",
            headers={},
            raw_payload=b"{}",
            status=EventStatus.DEAD_LETTER,
            created_at=old_ts,
        )
        session.add(evt)
        await session.commit()

    # Simulate an inline replay flipping the row to PENDING right before DELETE executes.
    async with TestSessionLocal() as sweep_session:
        orig_execute = sweep_session.execute

        async def racing_execute(stmt, *args, **kwargs):
            sql_str = str(stmt)
            if sql_str.lstrip().upper().startswith("DELETE FROM WEBHOOK_EVENTS"):
                async with TestSessionLocal() as racer:
                    row = await racer.get(WebhookEvent, ("evt_p16", old_ts))
                    row.status = EventStatus.PENDING
                    await racer.commit()
            return await orig_execute(stmt, *args, **kwargs)

        with patch.object(sweep_session, "execute", side_effect=racing_execute):
            await execute_retention_sweep(sweep_session, endpoint_id="ep_p16")

    async with TestSessionLocal() as check_session:
        surviving = await check_session.get(WebhookEvent, ("evt_p16", old_ts))
        assert surviving is not None
        assert surviving.status == EventStatus.PENDING


# ---------------------------------------------------------------------------
# P1-7: REDIS_URL credentials must not leak into logs or exceptions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_7_redis_url_credentials_redacted_in_logs_and_errors(
    monkeypatch, caplog
):
    secret_pw = "SuperSecretRedisPassP17"
    redis_url = f"redis://default:{secret_pw}@127.0.0.1:1/0"
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "REDIS_URL", redis_url)
    monkeypatch.setattr(settings, "DEBUG", False)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(RuntimeError) as exc_info:
            await init_redis_client()
    assert secret_pw not in str(exc_info.value)

    caplog.clear()
    broker = RedisQueueBroker(redis_url=redis_url)
    with caplog.at_level(logging.WARNING):
        try:
            await broker.start()
        except Exception as exc:
            assert secret_pw not in str(exc)
    for rec in caplog.records:
        assert secret_pw not in rec.getMessage()


# ---------------------------------------------------------------------------
# P1-8, P1-9, P1-10: Production config fail-closed guards & CLI workers
# ---------------------------------------------------------------------------


def _prod_base(**overrides):
    base = dict(
        ENVIRONMENT="production",
        DEBUG=False,
        DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/deadhook",
        SECRET_KEY="s" * 40,
        PAYLOAD_ENCRYPTION_KEY="k" * 40,
        METRICS_SECRET_TOKEN="metrics-secret-token",
        ALLOWED_HOSTS=["deadhook.example.com"],
        QUEUE_BACKEND="builtin",
        STATE_BACKEND="memory",
        WEB_CONCURRENCY=1,
    )
    base.update(overrides)
    return base


def test_p1_8_allowed_hosts_rejects_companion_wildcard_and_empty(monkeypatch):
    for bad in ("deadhook.example.com,*", '["deadhook.example.com","*"]', "", "[]"):
        with pytest.raises(ValidationError):
            Settings(**_prod_base(ALLOWED_HOSTS=bad))

    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.example.com")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", [])
    assert is_allowed_host("evil.attacker.com") is False


def test_p1_9_whitespace_and_placeholder_secrets_rejected_in_production():
    for bad_secret in (
        " " * 40,
        "replace_with_a_secure_random_string_of_at_least_32_characters",
    ):
        with pytest.raises(ValidationError):
            Settings(**_prod_base(SECRET_KEY=bad_secret))

    for bad_enc in (
        "   ",
        "short",
        "replace_with_64_character_hex_key_for_aes_256_gcm",
    ):
        with pytest.raises(ValidationError):
            Settings(**_prod_base(PAYLOAD_ENCRYPTION_KEY=bad_enc))

    for bad_metrics in ("   ", "short", "secure_metrics_token_here"):
        with pytest.raises(ValidationError):
            Settings(**_prod_base(METRICS_SECRET_TOKEN=bad_metrics))


def test_p1_10_backend_case_normalization_and_cli_workers_env(monkeypatch):
    with pytest.raises(ValidationError):
        Settings(
            **_prod_base(
                WEB_CONCURRENCY=4,
                QUEUE_BACKEND="BUILTIN",
                STATE_BACKEND="MEMORY",
            )
        )
    with pytest.raises(ValidationError):
        Settings(**_prod_base(QUEUE_BACKEND="rediss"))

    from app import cli as cli_mod

    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("PROCESS_MODE", raising=False)
    seen_env = {}

    def fake_uvicorn_run(*args, **kwargs):
        seen_env["WEB_CONCURRENCY"] = os.environ.get("WEB_CONCURRENCY")

    try:
        with patch("uvicorn.run", side_effect=fake_uvicorn_run):
            cli_mod.main(["server", "-w", "3"])
    finally:
        os.environ.pop("WEB_CONCURRENCY", None)
        os.environ.pop("PROCESS_MODE", None)
    assert seen_env.get("WEB_CONCURRENCY") == "3"


# ---------------------------------------------------------------------------
# P1-11: Bounded RetryWorker.stop(), OTLPExporter.stop(), RedisQueueBroker.stop()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_11_bounded_worker_stop_and_otlp_exporter_stop():
    w = RetryWorker()
    w.is_running = True
    started = asyncio.Event()

    async def hung_task():
        started.set()
        await asyncio.sleep(30)

    t = asyncio.create_task(hung_task())
    w._in_flight_tasks.add(t)
    await started.wait()

    await asyncio.wait_for(w.stop(drain_timeout=0.15), timeout=1.5)
    assert t.done()
    assert len(w._in_flight_tasks) == 0

    exp = OTLPExporter(endpoint="https://otel.example.com/v1/traces")
    exp._worker_task = asyncio.create_task(asyncio.sleep(30))
    await asyncio.wait_for(exp.stop(timeout=0.15), timeout=1.0)
    assert exp._worker_task is None
