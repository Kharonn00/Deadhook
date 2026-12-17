"""Round 4 security remediation tests: network, dispatcher, ingest, crypto, tunnels."""

import asyncio
import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import func, select
from starlette.datastructures import Headers
from starlette.testclient import TestClient, WebSocketDisconnect

from app.config import settings
from app.main import app
from app.models import (
    ApiKey,
    Endpoint,
    EndpointDestination,
    EventStatus,
    User,
    WebhookEvent,
)
from app.services.auth import (
    create_session_token,
    generate_api_key,
    hash_password,
)
from app.services.crypto import encrypt_payload
from tests.conftest import TestSessionLocal, http_response as httpx_response


async def _seed_user(session, user_id: str, plan: str = "pro"):
    session.add(
        User(
            id=user_id,
            email=f"{user_id}@example.com",
            hashed_password=hash_password("Password123!"),
            plan=plan,
            is_active=True,
            email_verified=True,
            session_version=1,
        )
    )
    await session.flush()


# --- H-2: no keep-alive pool / trust_env on dispatcher HTTP client ---


@pytest.mark.asyncio
async def test_h2_dispatcher_client_disables_keepalive_and_env():
    from app.services.dispatcher import dispatch_event

    captured = {}
    real_client = httpx.AsyncClient

    class SpyClient(real_client):
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)
            super().__init__(*args, **kwargs)

    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_h2")
        ep = Endpoint(
            user_id="usr_h2",
            name="H2 EP",
            slug="h2-ep",
            target_url="https://prod.billing.com/hook",
            is_active=True,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)
        evt = WebhookEvent(
            endpoint_id=ep.id,
            raw_payload=encrypt_payload(b'{"ok": true}'),
            headers={"content-type": "application/json"},
            http_method="POST",
            status=EventStatus.PENDING,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)
        evt_id = evt.id

    async def mock_send(request, **kwargs):
        return httpx_response(200, content=b"ok")

    with patch("app.services.dispatcher.httpx.AsyncClient", SpyClient), patch.object(
        real_client, "send", side_effect=mock_send
    ):
        async with TestSessionLocal() as session:
            ok, _ = await dispatch_event(session, evt_id)

    assert ok is True
    limits = captured.get("limits")
    assert limits is not None
    assert limits.max_keepalive_connections == 0
    assert captured.get("trust_env") is False


# --- H-3: fan-out destinations never inherit cross-origin headers or mTLS ---


@pytest.mark.asyncio
async def test_h3_cross_origin_destination_drops_primary_custom_headers():
    from app.services.dispatcher import dispatch_event

    seen_headers = {}

    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_h3")
        ep = Endpoint(
            user_id="usr_h3",
            name="H3 EP",
            slug="h3-ep",
            target_url="https://primary.example.com/hook",
            is_active=True,
        )
        ep.set_custom_headers({"Authorization": "Bearer primary-secret"})
        session.add(ep)
        await session.commit()
        await session.refresh(ep)
        dest = EndpointDestination(
            endpoint_id=ep.id,
            name="Cross Origin",
            target_url="https://other.example.com/hook",
            is_active=True,
        )
        dest.set_custom_headers({"X-Dest-Token": "dest-value"})
        session.add(dest)
        await session.commit()
        await session.refresh(dest)
        child = WebhookEvent(
            endpoint_id=ep.id,
            destination_id=dest.id,
            destination_name=dest.name,
            raw_payload=encrypt_payload(b'{"ok": true}'),
            headers={"content-type": "application/json"},
            http_method="POST",
            status=EventStatus.PENDING,
        )
        session.add(child)
        await session.commit()
        await session.refresh(child)
        child_id = child.id

    async def mock_send(request, **kwargs):
        seen_headers.update({k.lower(): v for k, v in request.headers.items()})
        return httpx_response(200, content=b"ok")

    with patch("httpx.AsyncClient.send", side_effect=mock_send):
        async with TestSessionLocal() as session:
            ok, _ = await dispatch_event(session, child_id)

    assert ok is True
    assert "authorization" not in seen_headers
    assert seen_headers.get("x-dest-token") == "dest-value"


@pytest.mark.asyncio
async def test_h3_fanout_destination_never_uses_primary_mtls():
    from app.services.dispatcher import dispatch_event

    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_h3_mtls")
        ep = Endpoint(
            user_id="usr_h3_mtls",
            name="H3 mTLS EP",
            slug="h3-mtls-ep",
            target_url="https://primary.example.com/hook",
            is_active=True,
            mtls_enabled=True,
            mtls_certificate_pem="placeholder-cert",
            mtls_ca_cert_pem=None,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)
        dest = EndpointDestination(
            endpoint_id=ep.id,
            name="Plain Destination",
            target_url="https://other.example.com/hook",
            is_active=True,
            mtls_enabled=False,
        )
        session.add(dest)
        await session.commit()
        await session.refresh(dest)
        child = WebhookEvent(
            endpoint_id=ep.id,
            destination_id=dest.id,
            destination_name=dest.name,
            raw_payload=encrypt_payload(b'{"ok": true}'),
            headers={"content-type": "application/json"},
            http_method="POST",
            status=EventStatus.PENDING,
        )
        session.add(child)
        await session.commit()
        await session.refresh(child)
        child_id = child.id

    async def mock_send(request, **kwargs):
        return httpx_response(200, content=b"ok")

    with patch("httpx.AsyncClient.send", side_effect=mock_send), patch(
        "app.services.dispatcher.mtls_manager.get_ssl_context_for_target",
        new=AsyncMock(),
    ) as mock_mtls:
        async with TestSessionLocal() as session:
            ok, _ = await dispatch_event(session, child_id)

    assert ok is True
    assert mock_mtls.await_count == 0


# --- H-5: bounded duplicate stubs ---


@pytest.mark.asyncio
async def test_h5_duplicate_stub_cap_skips_db_writes_and_ws(client, monkeypatch):
    from app.routers import ingest as ingest_mod

    # The config field lives in app/config.py after the merged data slice;
    # set it directly for this standalone worktree test and restore cleanly.
    if hasattr(settings, "INGEST_MAX_DUPLICATE_STUBS_PER_DAY"):
        monkeypatch.setattr(settings, "INGEST_MAX_DUPLICATE_STUBS_PER_DAY", 1)
        manual_attr = False
    else:
        object.__setattr__(settings, "INGEST_MAX_DUPLICATE_STUBS_PER_DAY", 1)
        manual_attr = True
    ingest_mod._DUP_STUB_COUNTS.clear()
    ingest_mod.invalidate_endpoint_cache()
    try:
        async with TestSessionLocal() as session:
            await _seed_user(session, "usr_dup_cap", plan="free")
            ep = Endpoint(
                user_id="usr_dup_cap",
                name="Dup Cap EP",
                slug="dup-cap-ep",
                target_url="https://example.com/hook",
                secret_token="sec_dup_cap_1234567890",
                is_active=True,
                deduplication_enabled=True,
                deduplication_header="X-Idempotency-Key",
                deduplication_window_sec=300,
            )
            session.add(ep)
            await session.commit()
            await session.refresh(ep)
            ep_id = ep.id
            secret = ep.secret_token

        headers = {
            "Content-Type": "application/json",
            "X-DeadHook-Secret": secret,
            "X-Idempotency-Key": "dup-key-1",
        }
        with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
            mock_broker = AsyncMock()
            mock_broker_fn.return_value = mock_broker
            first = await client.post(f"/wh/{secret}", content=b'{"a": 1}', headers=headers)
            second = await client.post(f"/wh/{secret}", content=b'{"a": 1}', headers=headers)
            third = await client.post(f"/wh/{secret}", content=b'{"a": 1}', headers=headers)

        assert first.status_code == 202
        assert first.headers.get("x-deadhook-duplicate") != "true"
        assert second.status_code == 202
        assert second.headers.get("x-deadhook-duplicate") == "true"
        assert third.status_code == 202
        assert third.headers.get("x-deadhook-duplicate") == "true"

        async with TestSessionLocal() as session:
            dup_rows = await session.scalar(
                select(func.count(WebhookEvent.id)).where(
                    WebhookEvent.endpoint_id == ep_id,
                    WebhookEvent.is_duplicate.is_(True),
                )
            )
        assert dup_rows == 1
    finally:
        if manual_attr:
            settings.__dict__.pop("INGEST_MAX_DUPLICATE_STUBS_PER_DAY", None)

    # Response header cap helper bounds oversized duplicate header/query JSON.
    from app.routers.ingest import _cap_json_dict

    capped = _cap_json_dict({f"k{i}": "x" * 1024 for i in range(100)}, 16384)
    assert len(json.dumps(capped, separators=(",", ":"))) <= 16384


# --- H-6 / L-16: Twilio signature hardening ---


def _twilio_sig(secret: str, url: str, params: dict) -> str:
    data = url + "".join(f"{k}{v}" for k, v in sorted(params.items()))
    return base64.b64encode(
        hmac.new(secret.encode(), data.encode(), hashlib.sha1).digest()
    ).decode()


def test_h6_twilio_field_bomb_and_strict_content_type():
    from app.services.provider import MAX_TWILIO_FORM_FIELDS, verify_twilio_signature

    url = "https://example.com/wh/twilio"
    secret = "twilio_secret_value"
    sig = _twilio_sig(secret, url, {"Body": "hello"})
    good_headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Twilio-Signature": sig,
    }
    assert verify_twilio_signature(secret, url, b"Body=hello", good_headers) is True

    # Substring content-type must not select the form parser.
    bogus_ct = {
        "Content-Type": "application/x-www-form-urlencoded-extra",
        "X-Twilio-Signature": sig,
    }
    assert verify_twilio_signature(secret, url, b"Body=hello", bogus_ct) is False

    # Field bomb is rejected before parse_qsl/sorted.
    bomb = b"a=1&" * (MAX_TWILIO_FORM_FIELDS + 10)
    assert (
        verify_twilio_signature(
            secret,
            url,
            bomb,
            {"Content-Type": "application/x-www-form-urlencoded", "X-Twilio-Signature": "x"},
        )
        is False
    )


@pytest.mark.asyncio
async def test_h6_large_twilio_body_offloaded_to_thread(client, auth_client, monkeypatch):
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "H6 Twilio",
            "slug": "h6-twilio",
            "target_url": "https://example.com/h6",
            "provider": "twilio",
            "provider_secret": "twilio_secret_h6_value",
        },
    )
    assert create_res.status_code == 201, create_res.text
    slug = create_res.json()["slug"]

    calls = []
    real_to_thread = asyncio.to_thread

    async def spy(func, *args, **kwargs):
        calls.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("app.routers.ingest.asyncio.to_thread", spy)
    big_body = b"Body=hello&" + b"x=1&" * 2500  # > 8 KiB
    res = await client.post(
        f"/wh/{slug}",
        content=big_body,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "x-twilio-signature": "bogus",
        },
    )
    assert res.status_code == 401
    assert calls, "large Twilio body verification should be offloaded with asyncio.to_thread"


# --- M-2: multi-worker disconnect control + WS session expiry ---


@pytest.mark.asyncio
async def test_m2_broadcaster_publishes_disconnect_control_message():
    from app.services.broadcaster import broadcaster

    fake_redis = MagicMock()
    fake_redis.publish = AsyncMock(return_value=1)
    with patch(
        "app.services.redis_client.get_redis_client", return_value=fake_redis
    ), patch.object(
        broadcaster, "_local_disconnect_user", new=AsyncMock(return_value=2)
    ):
        closed = await broadcaster.disconnect_user("usr_pubsub", code=1008)

    assert closed == 2
    fake_redis.publish.assert_awaited_once()
    channel, raw = fake_redis.publish.await_args.args
    assert channel == "deadhook:broadcast:events"
    msg = json.loads(raw)
    assert msg["type"] == "disconnect_user"
    assert msg["user_id"] == "usr_pubsub"
    assert msg["code"] == 1008


@pytest.mark.asyncio
async def test_m2_websocket_auth_returns_session_expiry():
    from app.routers.tunnel import _authenticate_websocket

    now = int(time.time())
    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_ws_exp", plan="free")
        await session.commit()
    token = create_session_token("usr_ws_exp", session_version=1, absolute_exp=now + 300)
    ws = MagicMock()
    ws.headers = Headers({})
    ws.query_params = {}
    ws.cookies = {settings.session_cookie_name: token}

    async with TestSessionLocal() as session:
        user, exp = await _authenticate_websocket(ws, session)
    assert user is not None and user.id == "usr_ws_exp"
    assert exp == now + 300


@pytest.mark.asyncio
async def test_m2_websocket_auth_clamps_session_expiry_to_idle_deadline():
    """The socket deadline must be the earlier of the signed idle and absolute bounds."""
    from app.routers.tunnel import _authenticate_websocket

    now = int(time.time())
    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_ws_idle", plan="free")
        await session.commit()
    token = create_session_token(
        "usr_ws_idle", session_version=1, expiry_seconds=3600, idle_seconds=120
    )
    ws = MagicMock()
    ws.headers = Headers({})
    ws.query_params = {}
    ws.cookies = {settings.session_cookie_name: token}

    async with TestSessionLocal() as session:
        user, session_exp = await _authenticate_websocket(ws, session)
    assert user is not None and user.id == "usr_ws_idle"
    assert session_exp is not None
    assert now + 100 < session_exp <= now + 122


@pytest.mark.asyncio
async def test_m2_dashboard_websocket_closes_at_idle_deadline():
    """A cookie-authenticated dashboard socket closes with 1008 at its idle bound."""
    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_ws_close", plan="free")
        await session.commit()
    token = create_session_token(
        "usr_ws_close", session_version=1, expiry_seconds=60, idle_seconds=1
    )
    client = TestClient(app)
    started = time.time()
    with client.websocket_connect(
        "/api/ws/events",
        headers={
            "Cookie": f"{settings.session_cookie_name}={token}",
            "Origin": "http://localhost:8000",
        },
    ) as ws:
        frame = json.loads(ws.receive_text())
        assert frame["type"] == "stream_connected"
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
    assert exc_info.value.code == 1008
    assert time.time() - started < 10


# --- M-4: runtime plan gating for fan-out and transformations ---


@pytest.mark.asyncio
async def test_m4_fanout_capped_for_free_plan_and_full_for_pro(client):
    from app.routers import ingest as ingest_mod

    async def _ingest(plan: str, slug: str) -> dict:
        ingest_mod.invalidate_endpoint_cache()
        async with TestSessionLocal() as session:
            await _seed_user(session, f"usr_m4_{slug}", plan=plan)
            ep = Endpoint(
                user_id=f"usr_m4_{slug}",
                name=f"M4 {slug}",
                slug=slug,
                target_url=f"https://{slug}.example.com/primary",
                secret_token=f"sec_{slug}_1234567890",
                is_active=True,
            )
            session.add(ep)
            await session.commit()
            await session.refresh(ep)
            for i in range(2):
                session.add(
                    EndpointDestination(
                        endpoint_id=ep.id,
                        name=f"Dest {i}",
                        target_url=f"https://{slug}-{i}.example.com/hook",
                        is_active=True,
                    )
                )
            await session.commit()
            secret = ep.secret_token
        with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
            mock_broker_fn.return_value = AsyncMock()
            res = await client.post(
                f"/wh/{secret}",
                content=b'{"ok": true}',
                headers={"Content-Type": "application/json", "X-DeadHook-Secret": secret},
            )
        assert res.status_code == 202, res.text
        return res.json()

    free_body = await _ingest("free", "m4-free-ep")
    assert len(free_body.get("child_event_ids", [])) == 1

    pro_body = await _ingest("pro", "m4-pro-ep")
    assert len(pro_body.get("child_event_ids", [])) == 2


@pytest.mark.asyncio
async def test_m4_free_plan_skips_transformations():
    from app.services.dispatcher import dispatch_event

    captured = {}
    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_m4_free", plan="free")
        ep = Endpoint(
            user_id="usr_m4_free",
            name="Free Transform EP",
            slug="m4-free-transform",
            target_url="https://prod.billing.com/hook",
            is_active=True,
            transformation_rules=json.dumps([{"action": "mask", "path": "ssn"}]),
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)
        evt = WebhookEvent(
            endpoint_id=ep.id,
            raw_payload=encrypt_payload(b'{"ssn": "123-45-6789"}'),
            headers={"content-type": "application/json"},
            http_method="POST",
            status=EventStatus.PENDING,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)
        evt_id = evt.id

    async def mock_send(request, **kwargs):
        captured["content"] = request.content
        return httpx_response(200, content=b"ok")

    with patch("httpx.AsyncClient.send", side_effect=mock_send):
        async with TestSessionLocal() as session:
            ok, _ = await dispatch_event(session, evt_id)

    assert ok is True
    assert b"123-45-6789" in captured["content"]


# --- M-7: crypto plaintext fallback & AAD binding ---


def test_m7_crypto_fails_closed_on_plaintext_and_binds_aad(monkeypatch):
    from app.services.crypto import PayloadIntegrityError, decrypt_payload

    monkeypatch.setattr(settings, "ENCRYPT_PAYLOADS_AT_REST", True)
    monkeypatch.setattr(settings, "DEBUG", False)

    with pytest.raises(PayloadIntegrityError):
        decrypt_payload(b"plaintext-not-an-envelope")
    assert (
        decrypt_payload(b"plaintext-not-an-envelope", allow_plaintext_fallback=True)
        == b"plaintext-not-an-envelope"
    )

    blob = encrypt_payload(b"top-secret", aad=b"ctx:1")
    assert decrypt_payload(blob, aad=b"ctx:1") == b"top-secret"
    with pytest.raises(PayloadIntegrityError):
        decrypt_payload(blob, aad=b"ctx:2")

    scoped = encrypt_payload(b"scoped-value", purpose="signing_secret")
    assert decrypt_payload(scoped, purpose="signing_secret") == b"scoped-value"
    with pytest.raises(PayloadIntegrityError):
        decrypt_payload(scoped, purpose="provider_secret")


# --- M-8: egress domain normalization ---


def test_m8_egress_domain_normalization_strips_trailing_dot():
    from app.services.dispatcher import _normalize_egress_domain, _origin_tuple

    assert _normalize_egress_domain("https://Victim.Example./hook") == "victim.example"
    assert _normalize_egress_domain("https://victim.example./hook") == "victim.example"
    assert _origin_tuple("https://A.Example.:443/x") == ("https", "a.example", 443)


# --- M-9: pre-auth WebSocket rate limit ---


@pytest.mark.asyncio
async def test_m9_ws_pre_auth_rate_limit_blocks_before_accept():
    from app.routers.auth import auth_limiter
    from app.routers.tunnel import _enforce_ws_pre_auth_rate_limit

    ws = MagicMock()
    ws.headers = Headers({})
    ws.client = SimpleNamespace(host="198.51.100.7")
    ws.close = AsyncMock()

    with patch.object(auth_limiter, "acquire", new=AsyncMock(return_value=(False, 5.0))):
        allowed = await _enforce_ws_pre_auth_rate_limit(ws)
    assert allowed is False
    ws.close.assert_awaited_once()
    assert ws.close.await_args.kwargs.get("code") == 1008

    ws_ok = MagicMock()
    ws_ok.headers = Headers({})
    ws_ok.client = SimpleNamespace(host="198.51.100.8")
    ws_ok.close = AsyncMock()
    with patch.object(auth_limiter, "acquire", new=AsyncMock(return_value=(True, 0.0))):
        allowed_ok = await _enforce_ws_pre_auth_rate_limit(ws_ok)
    assert allowed_ok is True
    ws_ok.close.assert_not_awaited()


# --- M-10: DLQ alert cooldown ---


@pytest.mark.asyncio
async def test_m10_dlq_alert_cooldown_suppresses_burst(monkeypatch):
    from app.services import alert as alert_mod

    alert_mod.clear_dlq_alert_cooldowns()
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "https://alerts.example.com/hook")
    # Default DLQ_ALERT_COOLDOWN_SEC (60s) applies without config override.

    with patch.object(
        alert_mod, "_post_alert_webhook", new=AsyncMock(return_value=True)
    ) as mock_post:
        first = await alert_mod.send_dead_letter_alert(
            "evt_1", "EP", "https://example.com/hook", 5, 400, "err"
        )
        second = await alert_mod.send_dead_letter_alert(
            "evt_2", "EP", "https://example.com/hook", 5, 400, "err"
        )

    assert first is True
    assert second is False
    assert mock_post.await_count == 1


# --- L-12: tunnel lookup scoped to owner (slug collision cannot 500) ---


@pytest.mark.asyncio
async def test_l12_slug_collision_with_other_tenant_endpoint_id(auth_user):
    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_l12_other", plan="free")
        secret_key, key_hash, key_prefix = generate_api_key()
        session.add(
            ApiKey(
                id="key_l12_owner",
                user_id=auth_user.id,
                name="L12 Key",
                key_hash=key_hash,
                key_prefix=key_prefix,
                is_active=True,
            )
        )
        session.add(
            Endpoint(
                id="ep_l12_owner",
                user_id=auth_user.id,
                name="Owner EP",
                slug="owner-ep-l12",
                target_url="tunnel",
                secret_token="sec_owner_l12",
                is_active=True,
            )
        )
        # Other tenant squats a slug equal to the victim endpoint's ID.
        session.add(
            Endpoint(
                id="ep_l12_squatter",
                user_id="usr_l12_other",
                name="Squatter EP",
                slug="ep_l12_owner",
                target_url="tunnel",
                secret_token="sec_squatter_l12",
                is_active=True,
            )
        )
        await session.commit()

    client = TestClient(app)
    with client.websocket_connect(f"/api/ws/tunnel/ep_l12_owner?api_key={secret_key}") as ws:
        frame = json.loads(ws.receive_text())
    assert frame["type"] == "connected"
    assert frame["endpoint_id"] == "ep_l12_owner"


# --- L-17: oversized Content-Type is truncated, not a 500 ---


@pytest.mark.asyncio
async def test_l17_long_content_type_truncated(client):
    from app.routers import ingest as ingest_mod

    ingest_mod.invalidate_endpoint_cache()
    async with TestSessionLocal() as session:
        await _seed_user(session, "usr_l17", plan="free")
        ep = Endpoint(
            user_id="usr_l17",
            name="L17 EP",
            slug="l17-ep",
            target_url="https://example.com/hook",
            secret_token="sec_l17_1234567890",
            is_active=True,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)
        ep_id = ep.id
        secret = ep.secret_token

    long_ct = "application/json; " + ("a" * 400)
    with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
        mock_broker_fn.return_value = AsyncMock()
        res = await client.post(
            f"/wh/{secret}",
            content=b'{"ok": true}',
            headers={"Content-Type": long_ct, "X-DeadHook-Secret": secret},
        )
    assert res.status_code == 202, res.text

    async with TestSessionLocal() as session:
        ev = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.endpoint_id == ep_id)
        )
    assert ev is not None
    assert len(ev.content_type) <= 255


# --- L-18 / L-22: CLI ws scheme + hop-by-hop header defense ---


def test_l18_cli_build_tunnel_ws_url_and_header_sets():
    from app.cli import (
        _CLI_ALLOWED_HTTP_METHODS,
        _CLI_HOP_BY_HOP_HEADERS,
        _build_tunnel_ws_url,
    )

    scheme, url = _build_tunnel_ws_url("deadhook.dev", "ep_1", "forward")
    assert scheme == "wss"
    assert url.startswith("wss://deadhook.dev/api/ws/tunnel/ep_1?mode=forward")

    scheme, url = _build_tunnel_ws_url("http://localhost:8000", "ep_1", "monitor")
    assert scheme == "ws"
    assert url.startswith("ws://localhost:8000/api/ws/tunnel/ep_1?mode=monitor")

    with pytest.raises(ValueError):
        _build_tunnel_ws_url("ws://deadhook.dev", "ep_1", "forward")

    scheme, url = _build_tunnel_ws_url(
        "ws://deadhook.dev", "ep_1", "forward", allow_insecure=True
    )
    assert scheme == "ws"

    for header in (
        "Host",
        "Content-Length",
        "Connection",
        "Keep-Alive",
        "Transfer-Encoding",
        "Upgrade",
        "TE",
        "Trailers",
    ):
        assert header.lower() in _CLI_HOP_BY_HOP_HEADERS
    assert "TRACE" not in _CLI_ALLOWED_HTTP_METHODS
    assert "POST" in _CLI_ALLOWED_HTTP_METHODS


# --- L-19: WS origin must match scheme and port ---


def test_l19_ws_origin_requires_matching_port(monkeypatch):
    from app.routers.tunnel import _is_valid_websocket_origin

    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "BASE_URL", "https://app.deadhook.dev")
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "app.deadhook.dev")

    def _ws(origin: str) -> MagicMock:
        ws = MagicMock()
        ws.headers = Headers({"origin": origin, "host": "app.deadhook.dev"})
        ws.client = SimpleNamespace(host="127.0.0.1")
        return ws

    assert _is_valid_websocket_origin(_ws("https://app.deadhook.dev")) is True
    assert _is_valid_websocket_origin(_ws("https://app.deadhook.dev:8443")) is False
