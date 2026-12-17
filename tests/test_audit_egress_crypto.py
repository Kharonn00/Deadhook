import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.datastructures import Headers

from app.config import settings
import app.database as db_module
from app.models import DeliveryAttempt, Endpoint, EventStatus, User, WebhookEvent
from app.routers.tunnel import _is_valid_websocket_origin
from app.services.alert import send_dead_letter_alert
from app.services.broadcaster import DashboardBroadcaster, MAX_WS_CONNECTIONS_PER_USER
from app.services.crypto import _derive_key, decrypt_payload, decrypt_value
from app.services.dispatcher import dispatch_event, prepare_forward_headers
from app.services.redaction import REDACTED, redact_headers
from app.services.ssrf import clear_resolution_cache, resolve_and_validate_proxy
from app.services.tracing import extract_or_generate_trace_context
from app.services.transform import apply_transformations, set_path
from app.services.tunnel import TunnelManager
from tests.conftest import http_response


# ---------------------------------------------------------------------------
# AUD-06: transform.set_path type-confusion guard & mask keep_last guard
# ---------------------------------------------------------------------------


def test_set_path_type_confusion_no_raise_and_remove_mask_applied():
    # Dict vs int token, list vs str token -> returns unchanged without raising
    assert set_path({"a": 1}, [0, "b"], "x") == {"a": 1}
    assert set_path([1, 2], ["a", "b"], "x") == [1, 2]
    assert set_path({"a": [1, 2]}, ["a", "sub", "k"], "x") == {"a": [1, 2]}

    payload = json.dumps({"secret": "tok_123456", "drop_me": "bye", "items": [1, 2]}).encode("utf-8")
    rules = [
        {"action": "set", "path": "items.not_an_int", "value": "ignored"},
        {"action": "remove", "path": "drop_me"},
        {"action": "mask", "path": "secret", "keep_last": "bad_int"},
    ]
    out_bytes, modified, err = apply_transformations(payload, rules)
    assert err is None
    assert modified is True
    parsed = json.loads(out_bytes.decode("utf-8"))
    assert "drop_me" not in parsed
    assert parsed["secret"] == "**********"


# ---------------------------------------------------------------------------
# AUD-07: https -> http redirect strips secrets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_https_to_http_redirect_strips_secrets(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    async with db_module.AsyncSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_redir",
            name="Downgrade Redirect",
            slug="downgrade-redir-ep",
            target_url="https://example.com/hook",
            signing_secret="s" * 32,
            is_active=True,
            max_retries=3,
            timeout_sec=5.0,
        )
        ep.set_custom_headers({"Authorization": "Bearer secret_tok", "X-Custom-Auth": "abc"})
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json", "Stripe-Signature": "t=1,v1=sig"},
            raw_payload=b'{"ok": true}',
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)

        evt_id = evt.id

    async with db_module.AsyncSessionLocal() as session:
        seen_headers = []

        async def mock_send(request, **kwargs):
            seen_headers.append({k.lower(): v for k, v in request.headers.items()})
            if str(request.url).startswith("https://"):
                return http_response(302, headers={"location": "http://example.com/hook"})
            return http_response(200, content=b"ok")

        with patch("httpx.AsyncClient.send", side_effect=mock_send):
            success, err = await dispatch_event(session, evt_id)

        assert success is True, err
        assert len(seen_headers) == 2
        assert "authorization" in seen_headers[0]
        assert "x-deadhook-signature" in seen_headers[0]
        assert "stripe-signature" in seen_headers[0]
        # Downgraded hop must have stripped all credentials & signatures
        assert "authorization" not in seen_headers[1]
        assert "x-deadhook-signature" not in seen_headers[1]
        assert "stripe-signature" not in seen_headers[1]
        assert "x-custom-auth" not in seen_headers[1]


# ---------------------------------------------------------------------------
# AUD-08: mTLS enabled with missing key fails closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mtls_enabled_missing_key_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    async with db_module.AsyncSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_mtls",
            name="mTLS Missing Key",
            slug="mtls-missing-key-ep",
            target_url="https://example.com/hook",
            mtls_enabled=True,
            mtls_certificate_pem="-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
            mtls_private_key_encrypted=None,
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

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
        await session.refresh(evt)

        with patch("httpx.AsyncClient.send") as mock_send:
            success, err = await dispatch_event(session, evt.id)

        assert success is False
        assert "mTLS is enabled" in (err or "")
        mock_send.assert_not_called()


# ---------------------------------------------------------------------------
# AUD-09: IPv6 proxy netloc bracketed & https proxy keeps hostname
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ipv6_proxy_netloc_bracketed_and_https_proxy_keeps_hostname(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    clear_resolution_cache()

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("2606:4700:4700::1111", port, 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    pinned_http = await resolve_and_validate_proxy("http://proxy.example.com:8080")
    assert pinned_http == "http://[2606:4700:4700::1111]:8080"

    clear_resolution_cache()
    pinned_https = await resolve_and_validate_proxy("https://proxy.example.com:8443")
    assert pinned_https == "https://proxy.example.com:8443"


# ---------------------------------------------------------------------------
# AUD-23: crypto 64-char non-hex key & decrypt_value plaintext hex string
# ---------------------------------------------------------------------------


def test_crypto_64char_non_hex_key_and_plaintext_hex_unchanged(monkeypatch):
    non_hex_64 = "z" * 64
    monkeypatch.setattr(settings, "PAYLOAD_ENCRYPTION_KEY", non_hex_64)
    key = _derive_key()
    assert len(key) == 32

    hex_like_plaintext = "deadbeefcafe0123456789"
    assert decrypt_value(hex_like_plaintext) == hex_like_plaintext

    monkeypatch.setattr(settings, "ENCRYPT_PAYLOADS_AT_REST", False)
    raw = b"DHG1_not_actually_encrypted_plaintext"
    assert decrypt_payload(raw) == raw


# ---------------------------------------------------------------------------
# AUD-29: response_headers redacted at write time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_response_headers_redacted_in_delivery_attempt(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    assert redact_headers({"Authorization": "Bearer secret", "X-Ok": "1"}) == {
        "Authorization": REDACTED,
        "X-Ok": "1",
    }

    async with db_module.AsyncSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_redact",
            name="Redact Resp",
            slug="redact-resp-ep",
            target_url="https://example.com/hook",
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b"{}",
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)

        evt_id = evt.id

    async with db_module.AsyncSessionLocal() as session:
        async def mock_send(request, **kwargs):
            return http_response(
                200,
                content=b"ok",
                headers={"Set-Cookie": "sid=xyz", "X-Api-Key": "k123", "X-Req-Id": "r1"},
            )

        with patch("httpx.AsyncClient.send", side_effect=mock_send):
            success, _ = await dispatch_event(session, evt_id)
        assert success is True

        from sqlalchemy import select
        att = await session.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == evt_id))
        assert att is not None
        ci = {k.lower(): v for k, v in (att.response_headers or {}).items()}
        assert ci["set-cookie"] == REDACTED
        assert ci["x-api-key"] == REDACTED
        assert ci["x-req-id"] == "r1"


# ---------------------------------------------------------------------------
# AUD-38: tracestate bounded & prepare_forward_headers case-insensitive dedupe
# ---------------------------------------------------------------------------


def test_tracestate_bounded_and_dropped_without_traceparent():
    long_state = "vendor=" + ("a" * 600) + "\x00\x1f"
    ctx_no_tp, is_root = extract_or_generate_trace_context({"tracestate": long_state})
    assert is_root is True
    assert ctx_no_tp.tracestate is None

    tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx_with_tp, is_root2 = extract_or_generate_trace_context({"traceparent": tp, "tracestate": long_state})
    assert is_root2 is False
    assert ctx_with_tp.tracestate is not None
    assert len(ctx_with_tp.tracestate) == 512
    assert "\x00" not in ctx_with_tp.tracestate

    fwd = prepare_forward_headers(
        original_headers={"content-type": "text/plain"},
        event_id="evt_1",
        attempt_number=1,
        is_manual_replay=False,
        custom_headers={"Content-Type": "application/json", "Proxy-Authorization": "Basic abc"},
    )
    ct_keys = [k for k in fwd if k.lower() == "content-type"]
    assert len(ct_keys) == 1
    assert fwd[ct_keys[0]] == "application/json"
    assert "Proxy-Authorization" not in fwd


# ---------------------------------------------------------------------------
# AUD-42: alert.py validates ALERT_WEBHOOK_URL against SSRF
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alert_skips_private_webhook_url(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "http://127.0.0.1:9999/hook")
    with patch("httpx.AsyncClient.post") as mock_post:
        await send_dead_letter_alert("evt_1", "ep", "https://example.com", 1, 500, "err")
    mock_post.assert_not_called()


# ---------------------------------------------------------------------------
# AUD-10 / AUD-19: WS origin ignores X-Forwarded-Host, disconnect_user, cap
# ---------------------------------------------------------------------------


def test_ws_origin_ignores_x_forwarded_host_without_trust(monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "BASE_URL", "https://app.deadhook.dev")
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", "evil.example.com,app.deadhook.dev")

    ws = MagicMock()
    ws.headers = Headers({
        "origin": "https://evil.example.com",
        "host": "app.deadhook.dev",
        "x-forwarded-host": "evil.example.com",
    })
    ws.client = SimpleNamespace(host="127.0.0.1")
    assert _is_valid_websocket_origin(ws) is False


@pytest.mark.asyncio
async def test_broadcaster_and_tunnel_disconnect_user_and_cap():
    b = DashboardBroadcaster()
    sockets = []
    for _ in range(MAX_WS_CONNECTIONS_PER_USER):
        ws = AsyncMock()
        sockets.append(ws)
        await b.register("usr_cap", ws)

    with pytest.raises(ValueError, match="Maximum concurrent"):
        await b.register("usr_cap", AsyncMock())

    closed_b = await b.disconnect_user("usr_cap", code=1008)
    assert closed_b == MAX_WS_CONNECTIONS_PER_USER
    assert all(ws.close.await_count == 1 for ws in sockets)

    tm = TunnelManager()
    t_sockets = []
    for i in range(MAX_WS_CONNECTIONS_PER_USER):
        ws = AsyncMock()
        t_sockets.append(ws)
        await tm.register_client(f"ep_{i}", ws, mode="monitor", user_id="usr_cap")

    with pytest.raises(ValueError, match="Maximum concurrent"):
        await tm.register_client("ep_extra", AsyncMock(), mode="monitor", user_id="usr_cap")

    closed_t = await tm.disconnect_user("usr_cap", code=1008)
    assert closed_t == MAX_WS_CONNECTIONS_PER_USER
    assert all(ws.close.await_count == 1 for ws in t_sockets)


# ---------------------------------------------------------------------------
# Audit Remediation: Transform fail-closed & ALERT_WEBHOOK_URL IP pinning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("sensitive_action", ["remove", "delete", "mask"])
async def test_transform_sensitive_rules_fail_closed_on_non_json_and_oversize(
    monkeypatch, sensitive_action
):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    rules = [{"action": sensitive_action, "path": "ssn"}]

    async with db_module.AsyncSessionLocal() as session:
        # Transformations execute for Pro accounts only (M-4); this test
        # exercises the Pro fail-closed path.
        session.add(
            User(
                id="usr_transform_fc",
                email="transform-fc@example.com",
                hashed_password=None,
                plan="pro",
                is_active=True,
                email_verified=True,
                session_version=1,
            )
        )
        await session.flush()
        ep = Endpoint(
            user_id="usr_transform_fc",
            name="Transform Fail Closed",
            slug=f"transform-fc-{sensitive_action}",
            target_url="https://example.com/hook",
            transformation_rules=json.dumps(rules),
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        non_json_evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            raw_payload=b"ssn=123-45-6789&card=4111111111111111",
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        oversized_evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=json.dumps({"ssn": "123-45-6789", "pad": "x" * 120}).encode("utf-8"),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add_all([non_json_evt, oversized_evt])
        await session.commit()
        await session.refresh(non_json_evt)
        await session.refresh(oversized_evt)
        non_json_id = non_json_evt.id
        oversized_id = oversized_evt.id

    with patch("httpx.AsyncClient.send") as mock_send:
        async with db_module.AsyncSessionLocal() as session:
            ok1, err1 = await dispatch_event(session, non_json_id)
        assert ok1 is False
        assert "fail-closed" in (err1 or "")
        mock_send.assert_not_called()

        monkeypatch.setattr(settings, "MAX_BODY_BYTES", 64)
        async with db_module.AsyncSessionLocal() as session:
            ok2, err2 = await dispatch_event(session, oversized_id)
        assert ok2 is False
        assert "fail-closed" in (err2 or "")
        mock_send.assert_not_called()

    from sqlalchemy import select
    async with db_module.AsyncSessionLocal() as session:
        for eid in (non_json_id, oversized_id):
            row = await session.scalar(select(WebhookEvent).where(WebhookEvent.id == eid))
            assert row is not None
            assert row.status == EventStatus.DEAD_LETTER
            assert row.next_retry_at is None
            att = await session.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == eid))
            assert att is not None
            assert att.is_success is False


@pytest.mark.asyncio
async def test_transform_non_sensitive_rule_allows_non_json_passthrough(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)
    rules = [{"action": "rename", "from_path": "old_id", "to_path": "new_id"}]

    async with db_module.AsyncSessionLocal() as session:
        ep = Endpoint(
            user_id="usr_transform_pass",
            name="Transform Rename Passthrough",
            slug="transform-rename-passthrough",
            target_url="https://example.com/hook",
            transformation_rules=json.dumps(rules),
            is_active=True,
            max_retries=3,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "text/plain"},
            raw_payload=b"plain text notification",
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)
        evt_id = evt.id

    with patch("httpx.AsyncClient.send", new=AsyncMock(return_value=http_response(200, content=b"ok"))) as mock_send:
        async with db_module.AsyncSessionLocal() as session:
            ok, err = await dispatch_event(session, evt_id)

    assert ok is True, err
    assert mock_send.await_count == 1


@pytest.mark.asyncio
async def test_alert_webhook_pins_ip_host_and_sni_and_rejects_tunnel(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    clear_resolution_cache()

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "https://alerts.example.com/hook")

    captured = []

    async def mock_send(self, request, **kwargs):
        captured.append(request)
        return http_response(200, content=b"ok")

    with patch.object(httpx.AsyncClient, "send", mock_send):
        await send_dead_letter_alert("evt_pin", "ep", "https://target.example/wh", 1, 500, "err")

    assert len(captured) == 1
    req = captured[0]
    assert str(req.url) == "https://93.184.216.34/hook"
    assert req.headers["host"] == "alerts.example.com"
    assert req.extensions.get("sni_hostname") == "alerts.example.com"

    # Non-HTTP schemes such as tunnel:// and private IPs must be rejected without sending
    for bad_url in ("tunnel://alerts", "http://127.0.0.1:9999/hook"):
        monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", bad_url)
        with patch.object(httpx.AsyncClient, "send") as blocked_send:
            await send_dead_letter_alert("evt_bad", "ep", "https://target.example/wh", 1, 500, "err")
        blocked_send.assert_not_called()
