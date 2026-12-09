"""Regression tests for P2 medium-severity security and reliability audit findings."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import websockets.exceptions
from pydantic import ValidationError
from sqlalchemy import create_engine, select

from app.config import Settings, settings
from app.models import ApiKey, Endpoint, EventStatus, PayloadSchemaField, User, WebhookEvent, utcnow
from app.routers.api import _format_endpoint, _mask_proxy_url
from app.schemas import EndpointCreate, EventDetailResponse
from app.services.alert import send_schema_drift_alert
from app.services.auth import create_2fa_pending_token, generate_api_key, hash_password
from app.services.circuit_breaker import circuit_breaker
from app.services.dispatcher import dispatch_event, dispatch_event_detached, prepare_forward_headers
from app.services.limiter import TokenBucketLimiter
from app.services.provider import extract_event_type
from app.services.redaction import REDACTED, redact_url_query
from app.services.worker import RetryWorker
from tests.conftest import TestSessionLocal, http_response


# ---------------------------------------------------------------------------
# P2-1: Outbound query parameter preservation & target precedence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_1_outbound_query_params_preserved_and_target_wins(
    setup_test_db, monkeypatch
):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_p21",
            name="Query EP",
            slug="query-p21",
            target_url="https://target.example.com/hook?api_key=keep_me",
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.flush()

        evt1 = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b"{}",
            query_params={},
            status=EventStatus.PENDING,
        )
        evt2 = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b"{}",
            query_params={"api_key": "evil_override", "extra": "1"},
            status=EventStatus.PENDING,
        )
        session.add_all([evt1, evt2])
        await session.commit()
        evt1_id, evt2_id = evt1.id, evt2.id

    seen_urls = []

    async def mock_send(request, **kwargs):
        seen_urls.append(str(request.url))
        if "/hook" in str(request.url) and "hop2" not in str(request.url):
            return http_response(307, headers={"location": "https://target.example.com/hop2?sig=abc"})
        return http_response(200, content=b"ok")

    with patch("httpx.AsyncClient.send", side_effect=mock_send):
        async with TestSessionLocal() as session:
            ok1, err1 = await dispatch_event(session, evt1_id)
            assert ok1 is True, err1
            ok2, err2 = await dispatch_event(session, evt2_id)
            assert ok2 is True, err2

    assert "api_key=keep_me" in seen_urls[0]
    assert "sig=abc" in seen_urls[1]
    assert "api_key=keep_me" in seen_urls[2]
    assert "extra=1" in seen_urls[2]
    assert "evil_override" not in seen_urls[2]


# ---------------------------------------------------------------------------
# P2-2: Manual/batch replay on FILTERED event must bypass filter via worker path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_2_manual_replay_bypasses_filter_on_detached_worker_path(
    setup_test_db, monkeypatch
):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_p22",
            name="Filter Replay EP",
            slug="filter-replay-p22",
            target_url="https://example.com/hook",
            filter_events_include="charge.succeeded",
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.flush()
        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json", "X-Event-Type": "invoice.paid"},
            raw_payload=b'{"type":"invoice.paid"}',
            status=EventStatus.PENDING,
            manual_replay_count=1,
        )
        session.add(evt)
        await session.commit()
        evt_id = evt.id

    with patch("httpx.AsyncClient.send", new=AsyncMock(return_value=http_response(200, content=b"ok"))) as mock_send:
        ok, err = await dispatch_event_detached(evt_id, is_manual_replay=False)
        assert ok is True, err
        assert mock_send.await_count == 1


# ---------------------------------------------------------------------------
# P2-3: Schema drift unsupported/oversized payload must not fire field_removed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_3_schema_drift_skips_unsupported_payload_without_false_removals(
    setup_test_db, monkeypatch
):
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_p23",
            user_id="usr_p23",
            name="Schema P23",
            slug="schema-p23",
            target_url="https://example.com/hook",
            is_active=True,
        )
        session.add(ep)
        await session.flush()
        now = utcnow()
        session.add(
            PayloadSchemaField(
                endpoint_id=ep.id,
                field_path="order.id",
                types="string",
                is_baseline=True,
                first_seen=now,
                last_seen=now,
                seen_count=5,
                missing_streak=0,
                is_active=True,
            )
        )
        for i in range(6):
            session.add(
                WebhookEvent(
                    id=f"evt_p23_{i}",
                    endpoint_id=ep.id,
                    http_method="POST",
                    headers={},
                    content_type="text/plain",
                    raw_payload=b"plain text unsupported",
                    status=EventStatus.DELIVERED,
                )
            )
        await session.commit()

    w = RetryWorker()
    await w._process_schema_batch()

    async with TestSessionLocal() as session:
        field = await session.get(PayloadSchemaField, ("ep_p23", "order.id"))
        assert field is not None
        assert field.missing_streak == 0
        assert field.is_active is True


# ---------------------------------------------------------------------------
# P2-4: 2FA lockout clears pending cookie & blocks subsequent valid code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_4_2fa_lockout_clears_cookie_and_revokes_challenge(
    client, setup_test_db
):
    from app.services.auth import generate_totp_code, generate_totp_secret

    secret = generate_totp_secret()
    async with TestSessionLocal() as session:
        user = User(
            id="usr_2fa_lock_p24",
            email="2fa-lock-p24@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            is_totp_enabled=True,
            session_version=1,
        )
        user.totp_secret = secret
        session.add(user)
        await session.commit()

    pending = create_2fa_pending_token("usr_2fa_lock_p24", session_version=1)
    client.cookies.set("deadhook_2fa_pending", pending)

    from app.routers.auth import auth_limiter

    last_resp = None
    for _ in range(5):
        last_resp = await client.post("/auth/2fa", json={"code": "000000"})

    assert last_resp is not None
    assert last_resp.status_code == 429
    set_cookie_hdrs = last_resp.headers.get_list("set-cookie")
    assert any("deadhook_2fa_pending=" in h and ("Max-Age=0" in h or "expires=" in h.lower()) for h in set_cookie_hdrs)

    # Even after clearing rate limits and presenting the valid TOTP code with
    # the old pending token, login must fail (401) because session_version was bumped.
    await auth_limiter.clear()
    valid_code = generate_totp_code(secret)
    client.cookies.set("deadhook_2fa_pending", pending)
    retry_resp = await client.post("/auth/2fa", json={"code": valid_code})
    assert retry_resp.status_code == 401


# ---------------------------------------------------------------------------
# P2-5: API keys rejected on sensitive account & billing control routes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_5_api_key_rejected_on_account_security_and_billing_routes(
    setup_test_db, client
):
    raw_key, key_hash, key_prefix = generate_api_key()
    async with TestSessionLocal() as session:
        user = User(
            id="usr_p25",
            email="p25@example.com",
            hashed_password=None,
            is_active=True,
            email_verified=True,
            session_version=1,
        )
        session.add(user)
        await session.flush()
        session.add(
            ApiKey(
                id="key_p25",
                user_id=user.id,
                name="CLI Key",
                key_hash=key_hash,
                key_prefix=key_prefix,
                is_active=True,
            )
        )
        await session.commit()

    headers = {"X-API-Key": raw_key, "X-Requested-With": "XMLHttpRequest"}
    for method, path, body in (
        ("POST", "/api/auth/2fa/setup", None),
        ("POST", "/api/auth/2fa/enable", {"code": "123456"}),
        ("POST", "/api/keys", {"name": "Extra"}),
        ("DELETE", "/api/keys/key_p25", None),
        ("DELETE", "/api/auth/account", {"confirm_email": "p25@example.com"}),
        ("POST", "/api/billing/checkout", None),
        ("POST", "/api/billing/portal", None),
    ):
        resp = await client.request(method, path, headers=headers, json=body)
        assert resp.status_code == 403, f"{method} {path} returned {resp.status_code}"


# ---------------------------------------------------------------------------
# P2-7: TokenBucketLimiter._evict_for_capacity respects refilled tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_7_limiter_eviction_accounts_for_refill():
    lim = TokenBucketLimiter(idle_ttl_seconds=300.0, max_entries=100)
    with patch("app.services.limiter.time.monotonic", return_value=1000.0):
        for i in range(100):
            # Consume 2 tokens from burst=10 -> b.tokens = 8.0 < 9.0
            await lim.acquire(f"ip_{i}", rate_per_minute=600, burst=10)
            await lim.acquire(f"ip_{i}", rate_per_minute=600, burst=10)

    # 10s later (< 300s idle_ttl), all 100 buckets have refilled to 10/10.
    with patch("app.services.limiter.time.monotonic", return_value=1010.0):
        allowed, _ = await lim.acquire("new_legit_ip", rate_per_minute=600, burst=10)
        assert allowed is True


# ---------------------------------------------------------------------------
# P2-8: Non-string event_type on Stripe/Shopify does not crash ingest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_8_non_string_event_type_does_not_crash_ingest(client, setup_test_db):
    assert extract_event_type("stripe", {}, b'{"type": 12345}') == "stripe.event"
    assert extract_event_type("shopify", {}, b'{"topic": true}') == "shopify.event"

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_p28",
            name="P28 EP",
            slug="p28-ep",
            target_url="https://example.com/hook",
            secret_token="sec_p28_token",
            provider="stripe",
            is_active=True,
        )
        session.add(ep)
        await session.commit()

    resp = await client.post(
        "/wh/sec_p28_token",
        content=b'{"id":"evt_x","type":12345}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 202


# ---------------------------------------------------------------------------
# P2-9: Phase-3 fence abort releases HALF_OPEN circuit probe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_9_fence_abort_releases_half_open_probe(setup_test_db, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    monkeypatch.setattr(settings, "CIRCUIT_FAILURE_THRESHOLD", 1)
    monkeypatch.setattr(settings, "CIRCUIT_RECOVERY_TIME_SEC", 0.01)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_p29",
            user_id="usr_p29",
            name="P29 EP",
            slug="p29-ep",
            target_url="https://example.com/hook",
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.flush()
        evt = WebhookEvent(
            id="evt_p29",
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b"{}",
            status=EventStatus.PENDING,
        )
        session.add(evt)
        await session.commit()
        evt_created = evt.created_at

    await circuit_breaker.reset("ep_ep_p29")
    await circuit_breaker.record_result("ep_ep_p29", is_success=False, is_circuit_error=True)
    await asyncio.sleep(0.02)

    async def delete_mid_dispatch(request, **kwargs):
        async with TestSessionLocal() as s:
            row = await s.get(WebhookEvent, ("evt_p29", evt_created))
            await s.delete(row)
            await s.commit()
        return http_response(200, content=b"ok")

    with patch("httpx.AsyncClient.send", side_effect=delete_mid_dispatch):
        ok, err = await dispatch_event_detached("evt_p29")
    assert ok is False

    # Probe lock must be released immediately, not stuck for 60s.
    allowed, _, is_probe = await circuit_breaker.acquire_permit("ep_ep_p29")
    assert allowed is True
    assert is_probe is True
    await circuit_breaker.reset("ep_ep_p29")


# ---------------------------------------------------------------------------
# P2-10: Aging force-DLQs manual_replay_count > 0 stuck past MAX_EVENT_RETRY_AGE_SEC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_10_aging_force_dlqs_replayed_events_past_updated_at(
    setup_test_db, monkeypatch
):
    monkeypatch.setattr(settings, "MAX_EVENT_RETRY_AGE_SEC", 60)
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    old_ts = utcnow() - timedelta(seconds=120)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_p210",
            user_id="usr_p210",
            name="P210 EP",
            slug="p210-ep",
            target_url="https://example.com/hook",
            is_active=False,
        )
        session.add(ep)
        await session.flush()
        evt = WebhookEvent(
            id="evt_p210",
            endpoint_id=ep.id,
            http_method="POST",
            headers={},
            raw_payload=b"{}",
            status=EventStatus.RETRYING,
            manual_replay_count=1,
            next_retry_at=old_ts,
            created_at=old_ts,
            updated_at=old_ts,
        )
        session.add(evt)
        await session.commit()

    w = RetryWorker()
    await w._fetch_and_claim_due_retries(batch_size=10, run_aging=True)

    async with TestSessionLocal() as session:
        refreshed = await session.get(WebhookEvent, ("evt_p210", old_ts))
        assert refreshed is not None
        assert refreshed.status == EventStatus.DEAD_LETTER


# ---------------------------------------------------------------------------
# P2-13, P2-14, P2-15, P2-16, P2-17, P2-18
# ---------------------------------------------------------------------------


def test_p2_13_header_validation_and_hop_by_hop_connection():
    with pytest.raises(ValidationError):
        EndpointCreate(
            name="Bad Trailer",
            slug="bad-trailer-p213",
            target_url="https://example.com/hook",
            custom_headers={"Trailer": "X-Check"},
        )
    with pytest.raises(ValidationError):
        EndpointCreate(
            name="Bad Key",
            slug="bad-key-p213",
            target_url="https://example.com/hook",
            custom_headers={"X-Bad Key": "val"},
        )
    with pytest.raises(ValidationError):
        EndpointCreate(
            name="Bad DEL",
            slug="bad-del-p213",
            target_url="https://example.com/hook",
            custom_headers={"X-Ok": "val\x7f"},
        )

    fwd = prepare_forward_headers(
        original_headers={
            "Connection": "keep-alive, X-Hop-Secret",
            "X-Hop-Secret": "leak",
            "X-Api-Key": "[redacted]",
            "X-Ok": "1",
        },
        event_id="evt_1",
        attempt_number=1,
        is_manual_replay=False,
    )
    assert "X-Hop-Secret" not in fwd
    assert "X-Api-Key" not in fwd
    assert fwd["X-Ok"] == "1"


def test_p2_14_mask_proxy_url_and_url_query_redaction():
    assert "secret_token" not in (_mask_proxy_url("http://secret_token@proxy.example.com:8080") or "")
    assert "secret_token" not in (_mask_proxy_url("http://secret_token:@proxy.example.com:8080") or "")
    assert "secretpass" not in (_mask_proxy_url("http://:secretpass@proxy.example.com:8080") or "")
    assert _mask_proxy_url("http://u:p@[2606:4700:4700::1111]:8080") == "http://u:****@[2606:4700:4700::1111]:8080"

    redacted = redact_url_query("https://example.com/hook?token=abc123&ok=1")
    assert "abc123" not in redacted
    assert "ok=1" in redacted

    now = utcnow()
    ep = Endpoint(
        id="ep_p214",
        user_id="usr_p214",
        name="Mask EP",
        slug="mask-p214",
        target_url="https://example.com/hook",
        secret_token="sec_p214_123456",
        is_active=True,
        max_retries=5,
        timeout_sec=10.0,
        rate_limit_per_minute=60,
        rate_limit_burst=10,
        provider="generic",
        mtls_enabled=False,
        created_at=now,
        updated_at=now,
    )
    ep.set_custom_headers({"X-Password": "my_secret_password"})
    formatted = _format_endpoint(ep, mask_secret=True)
    assert formatted.custom_headers["X-Password"] != "my_secret_password"

    detail = EventDetailResponse(
        id="evt_1",
        endpoint_id="ep_1",
        http_method="POST",
        headers={"X-Auth-Token": "tok_secret_123", "Content-Type": "application/json"},
        content_type="application/json",
        query_params={},
        status=EventStatus.DELIVERED,
        attempts_count=1,
        next_retry_at=None,
        last_error=None,
        last_status_code=200,
        manual_replay_count=0,
        created_at=now,
        updated_at=now,
        payload_preview="{}",
        attempts=[],
    )
    dumped = detail.model_dump()
    assert dumped["headers"]["X-Auth-Token"] == REDACTED


@pytest.mark.asyncio
async def test_p2_15_alert_sanitizes_mentions_and_markdown(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")

    captured = []

    async def mock_send(self, request, **kwargs):
        captured.append(json.loads(request.content.decode("utf-8")))
        return http_response(200, content=b"ok")

    with patch.object(httpx.AsyncClient, "send", mock_send):
        ok = await send_schema_drift_alert(
            "<!channel> [Click](https://phish.test)",
            "ep_1",
            [{"change_type": "field_added", "field_path": "@everyone <@123>", "previous_types": None, "current_types": "string"}],
        )
    assert ok is True
    payload = captured[0]
    assert "@everyone" not in payload["text"]
    assert "<!channel>" not in payload["text"]
    assert payload.get("allowed_mentions") == {"parse": []}


@pytest.mark.asyncio
async def test_p2_16_dashboard_evt_unicode_boundary_search_does_not_500(auth_client):
    for q in ("evt_\U0010ffff", "evt_\ud7ff"):
        resp = await auth_client.get("/dashboard", params={"q": q})
        assert resp.status_code == 200


def test_p2_17_config_base_url_proxy_cidrs_and_cli_invalid_status(monkeypatch):
    with pytest.raises(ValidationError):
        Settings(BASE_URL="deadhook.dev")
    with pytest.raises(ValidationError):
        Settings(TRUSTED_PROXY_CIDRS="100.64.0/10")

    from types import SimpleNamespace
    from app import cli as cli_mod

    err = websockets.exceptions.InvalidStatus(SimpleNamespace(status_code=403))

    with patch("app.cli.websockets.connect", side_effect=err):
        # Must exit immediately on HTTP 403 without looping forever.
        asyncio.run(
            asyncio.wait_for(
                cli_mod.run_tunnel("ep", "k", "http://localhost:8000", "http://localhost:3000"),
                timeout=1.5,
            )
        )


def test_p2_18_sqlite_alembic_upgrade_downgrade_roundtrip():
    from alembic import command
    from alembic.config import Config
    from pathlib import Path

    ini_path = Path(__file__).resolve().parent.parent / "alembic.ini"
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        cfg = Config(str(ini_path))
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


# ---------------------------------------------------------------------------
# P2-6, P2-11, P2-12
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_6_ws_oversize_frame_closes_with_1009(setup_test_db):
    from fastapi import status as ws_status
    from app.routers import tunnel as tunnel_router
    from app.services.auth import create_session_token

    async with TestSessionLocal() as session:
        u = User(
            id="usr_ws_p26",
            email="ws-p26@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            session_version=1,
        )
        session.add(u)
        await session.commit()

    token = create_session_token("usr_ws_p26", session_version=1)
    ws = AsyncMock()
    ws.headers = {"host": "test"}
    ws.query_params = {}
    ws.cookies = {settings.session_cookie_name: token}
    ws.client = None
    ws.receive_text = AsyncMock(return_value="x" * 5000)

    await tunnel_router.websocket_dashboard_events(ws)
    assert any(
        call.kwargs.get("code") == ws_status.WS_1009_MESSAGE_TOO_BIG
        for call in ws.close.await_args_list
    )


@pytest.mark.asyncio
async def test_p2_11_login_releases_db_transaction_before_scrypt(client, setup_test_db):
    async with TestSessionLocal() as session:
        session.add(
            User(
                email="p211@example.com",
                hashed_password=hash_password("Password123!"),
                is_active=True,
                email_verified=True,
            )
        )
        await session.commit()

    from app.database import get_db
    from app.main import app as fastapi_app
    from app.routers import auth as auth_router

    seen_in_tx = []
    captured_sessions = []
    orig_override = fastapi_app.dependency_overrides[get_db]
    orig_verify = auth_router.verify_password_async

    async def tracked_get_db():
        async for sess in orig_override():
            captured_sessions.append(sess)
            yield sess

    async def spy_verify(plain, hashed, **kwargs):
        if captured_sessions:
            seen_in_tx.append(captured_sessions[-1].in_transaction())
        return await orig_verify(plain, hashed, **kwargs)

    fastapi_app.dependency_overrides[get_db] = tracked_get_db
    try:
        with patch.object(auth_router, "verify_password_async", side_effect=spy_verify):
            resp = await client.post(
                "/auth/login",
                json={"email": "p211@example.com", "password": "Password123!"},
            )
    finally:
        fastapi_app.dependency_overrides[get_db] = orig_override

    assert resp.status_code == 200
    assert seen_in_tx == [False]


@pytest.mark.asyncio
async def test_p2_12_redis_none_client_fails_closed_outside_debug(monkeypatch):
    from app.services.queue import RedisQueueBroker

    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "DEBUG", False)
    lim = TokenBucketLimiter()

    with patch("app.services.limiter.get_redis_client", return_value=None):
        allowed, _ = await lim.acquire("ep_1")
        assert allowed is False

    with patch("app.services.circuit_breaker.get_redis_client", return_value=None):
        cb_allowed, _, _ = await circuit_breaker.acquire_permit("ep_1")
        assert cb_allowed is False

    broker = RedisQueueBroker(redis_url="redis://127.0.0.1:1/0")
    with pytest.raises(RuntimeError):
        await broker.start()
