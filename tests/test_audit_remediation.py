import asyncio
import hashlib
import json
import secrets
from datetime import timedelta
from unittest.mock import AsyncMock, patch
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.models import Endpoint, WebhookEvent, EventStatus, ApiKey, User, EndpointDestination, utcnow
from tests.conftest import get_event
from app.services.tunnel import TunnelManager
from app.services.crypto import encrypt_payload, decrypt_payload
from app.services.transform import parse_path, set_path
from app.services.auth import (
    generate_backup_codes,
    _peppered_hash,
    generate_totp_code,
    verify_email_otp,
    generate_api_key,
    hash_api_key,
    hash_password,
    create_session_token,
)
from app.config import settings
from tests.conftest import TestSessionLocal


def test_crypto_envelope_rejection_of_forged_prefix():
    """Verify that unauthentic payloads starting with the magic prefix are wrapped and decrypted cleanly."""
    fake_payload = b"DHG1" + b"\x00" * 40
    encrypted = encrypt_payload(fake_payload)

    # Because fake_payload does not authenticate under active key, it is safely encrypted
    assert encrypted != fake_payload
    assert encrypted.startswith(b"DHG1")

    # Decrypting recovers the exact original fake payload
    decrypted = decrypt_payload(encrypted)
    assert decrypted == fake_payload


def test_transform_array_bounds_memory_safety():
    """Verify parse_path and set_path reject extreme indices and depth to prevent OOM DOS."""
    # 1. Path parsing rejects extreme array index
    with pytest.raises(ValueError, match="exceeds maximum"):
        parse_path("items[1000000].sku")

    with pytest.raises(ValueError, match="exceeds maximum"):
        parse_path("items[1000000000]")

    # 2. Path parsing rejects excessive depth
    deep_path = ".".join([f"k{i}" for i in range(35)])
    with pytest.raises(ValueError, match="maximum depth"):
        parse_path(deep_path)

    # 3. set_path rejects index > MAX_PATH_INDEX
    with pytest.raises(ValueError, match="exceeds maximum"):
        set_path({}, ["items", 1000001], "val")

    # 4. set_path rejects path depth > MAX_PATH_DEPTH
    with pytest.raises(ValueError, match="maximum depth"):
        set_path({}, [f"k{i}" for i in range(35)], "val")


def test_backup_codes_entropy_and_keyed_hash():
    """Verify backup codes provide minimum 40-bit entropy and keyed HMAC storage."""
    plaintext_codes, hashed_codes = generate_backup_codes(count=8)
    assert len(plaintext_codes) == 8
    assert len(hashed_codes) == 8

    for code in plaintext_codes:
        # Formatted as xxxxx-xxxxx (10 hex characters = 40 bits of entropy)
        assert len(code) == 11
        parts = code.split("-")
        assert len(parts) == 2
        assert len(parts[0]) == 5 and len(parts[1]) == 5
        int(parts[0], 16)
        int(parts[1], 16)

    # Hashes are keyed HMAC with SECRET_KEY
    for plain, hashed in zip(plaintext_codes, hashed_codes):
        raw = plain.replace("-", "").lower()
        unkeyed_sha256 = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        assert hashed != unkeyed_sha256
        assert hashed == _peppered_hash(raw)


@pytest.mark.asyncio
async def test_pending_totp_setup_isolation(auth_client, auth_user):
    """Verify 2FA setup saves secrets in pending columns and does not overwrite active 2FA prematurely."""
    # 1. Initiate 2FA setup
    setup_res = await auth_client.post("/api/auth/2fa/setup")
    assert setup_res.status_code == 200
    setup_data = setup_res.json()
    secret = setup_data["secret"]
    backup_codes = setup_data["backup_codes"]

    # Verify pending secrets are saved on the user, but 2FA is not yet active
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.is_totp_enabled is False
        assert user.totp_secret_pending == secret
        assert user.totp_secret is None

    # 2. Enabling with an invalid code fails and leaves 2FA disabled
    bad_res = await auth_client.post(
        "/api/auth/2fa/enable",
        json={
            "code": "000000",
            "secret": secret,
            "password": "Password123!",
            "backup_codes": backup_codes,
        },
    )
    assert bad_res.status_code == 400
    assert "Verification code does not match" in bad_res.json()["detail"]

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.is_totp_enabled is False

    # 3. Enabling with a valid TOTP code succeeds and clears pending columns
    valid_code = generate_totp_code(secret)
    good_res = await auth_client.post(
        "/api/auth/2fa/enable",
        json={
            "code": valid_code,
            "secret": secret,
            "password": "Password123!",
            "backup_codes": backup_codes,
        },
    )
    assert good_res.status_code == 200

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.is_totp_enabled is True
        assert user.totp_secret == secret
        assert user.totp_secret_pending is None
        assert user.backup_codes_pending_encrypted is None


@pytest.mark.asyncio
async def test_email_otp_uniform_errors_and_side_channel_defense(auth_user):
    """Verify email OTP verification returns uniform error messages to prevent enumeration."""
    async with TestSessionLocal() as session:
        # Non-existent email
        ok, u, msg = await verify_email_otp(
            session,
            email="nonexistent@example.com",
            code="123456",
            purpose="login",
        )
        assert ok is False
        assert u is None
        assert msg == "Invalid or expired verification code."


@pytest.mark.asyncio
async def test_replay_mutual_exclusion_lease(auth_client, auth_user):
    """Verify that claiming a replay locks the event and rejects concurrent replay claims."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Lease Test EP",
            slug="lease-test-ep",
            secret_token="sec_lease_test",
            target_url="https://example.com/target",
        )
        session.add(ep)
        await session.commit()

        event = WebhookEvent(
            id="evt_lease_mutex_test",
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b'{"order_id": 9999}',
            status=EventStatus.DEAD_LETTER,
            attempts_count=3,
        )
        session.add(event)
        await session.commit()

    # Patch the broker so the test controls the enqueue. A real enqueue starts a
    # background dispatch task that can write after the fixture drops the table.
    mock_broker = AsyncMock()
    mock_broker.enqueue_dispatch = AsyncMock(return_value=True)

    # First claim succeeds and marks the event due. The route does not write a
    # lease; the queue consumer and the sweeper race on one due-lease claim.
    with patch("app.routers.api.get_queue_broker", return_value=mock_broker):
        res1 = await auth_client.post("/api/events/evt_lease_mutex_test/replay")
        assert res1.status_code == 200
        assert res1.json()["status"] == "replaying"

        # Verify the event is PENDING with a short enqueue guard.
        async with TestSessionLocal() as session:
            ev = await get_event(session, "evt_lease_mutex_test")
            assert ev.status == EventStatus.PENDING
            assert ev.next_retry_at is not None
            retry_at = ev.next_retry_at
            if retry_at.tzinfo is None:
                from datetime import timezone
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            assert retry_at > utcnow()
            assert ev.manual_replay_count == 1

        # Second claim while the event is PENDING is rejected as in_flight.
        res2 = await auth_client.post("/api/events/evt_lease_mutex_test/replay")
        assert res2.status_code == 200
        assert res2.json()["status"] == "in_flight"

    # Two clicks must produce exactly one enqueue. The second click is rejected
    # before the enqueue call, so a duplicate delivery cannot start.
    mock_broker.enqueue_dispatch.assert_awaited_once_with(
        "evt_lease_mutex_test", is_manual_replay=True
    )


@pytest.mark.asyncio
async def test_cli_tunnel_header_authentication(auth_user):
    """Verify WebSocket tunnel connection authenticates via X-API-Key header."""
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            id="ep_header_auth_test",
            user_id=auth_user.id,
            name="Header Auth EP",
            slug="header-auth-ep",
            target_url="tunnel",
            secret_token="sec_header_auth_123",
        )
        session.add(endpoint)

        secret_key, key_hash, prefix = generate_api_key()
        api_key = ApiKey(
            id="key_header_auth",
            user_id=auth_user.id,
            name="Header Auth Key",
            key_hash=key_hash,
            key_prefix=prefix,
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    client = TestClient(app)

    # 1. Connection with X-API-Key header succeeds
    with client.websocket_connect(
        "/api/ws/tunnel/header-auth-ep",
        headers={"X-API-Key": secret_key},
    ) as ws:
        frame = json.loads(ws.receive_text())
        assert frame["type"] == "connected"
        assert frame["endpoint_id"] == "ep_header_auth_test"

    # 2. Connection without auth is rejected with 1008
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/ws/tunnel/header-auth-ep") as unauth_ws:
            unauth_ws.receive_text()
    assert exc.value.code == 1008


@pytest.mark.asyncio
async def test_fanout_destination_plan_limits(auth_client, auth_user):
    """Verify Free plan enforces a maximum of 1 active destination (M-06)."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Fanout Plan Limit EP",
            slug="fanout-plan-limit-ep",
            secret_token="sec_fanout_plan_limit",
            target_url="https://example.com/target",
        )
        session.add(ep)
        await session.commit()
        ep_id = ep.id

    # 1. First active destination creation succeeds
    res1 = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={
            "name": "Dest 1",
            "target_url": "https://example.com/dest1",
            "is_active": True,
        },
    )
    assert res1.status_code == 201

    # 2. Second active destination creation fails with 403 Forbidden
    res2 = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={
            "name": "Dest 2",
            "target_url": "https://example.com/dest2",
            "is_active": True,
        },
    )
    assert res2.status_code == 403
    assert "Free plan is limited to 1 active fan-out destination" in res2.json()["detail"]

    # 3. Inactive second destination succeeds
    res3 = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={
            "name": "Dest 2 Inactive",
            "target_url": "https://example.com/dest2",
            "is_active": False,
        },
    )
    assert res3.status_code == 201
    dest2_id = res3.json()["id"]

    # 4. Activating second destination fails with 403 Forbidden
    res4 = await auth_client.put(
        f"/api/endpoints/{ep_id}/destinations/{dest2_id}",
        json={"is_active": True},
    )
    assert res4.status_code == 403
    assert "Free plan is limited to 1 active fan-out destination" in res4.json()["detail"]


@pytest.mark.asyncio
async def test_get_endpoint_secret_masking_and_reveal(auth_client, auth_user):
    """Verify GET /api/endpoints/{id} masks secrets by default and reveals with ?reveal=true (L-03, L-12)."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Secret Masking EP",
            slug="secret-masking-ep",
            secret_token="sec_super_secret_token_123",
            target_url="https://example.com/target",
        )
        session.add(ep)
        await session.commit()
        ep_id = ep.id

    # 1. Default request masks secret and attaches Cache-Control: no-store
    res = await auth_client.get(f"/api/endpoints/{ep_id}")
    assert res.status_code == 200
    assert res.headers.get("cache-control") == "no-store"
    data = res.json()
    assert "..." in data["secret_token"]
    assert data["secret_token"] != "sec_super_secret_token_123"

    # 2. Request with ?reveal=true returns unmasked secret
    res_reveal = await auth_client.get(f"/api/endpoints/{ep_id}?reveal=true")
    assert res_reveal.status_code == 200
    assert res_reveal.headers.get("cache-control") == "no-store"
    data_reveal = res_reveal.json()
    assert data_reveal["secret_token"] == "sec_super_secret_token_123"


@pytest.mark.asyncio
async def test_tunnel_delivery_result_client_ownership_check():
    """Verify that only the assigned forwarder client ID can report delivery results (L-05)."""
    tm = TunnelManager()
    delivery_id = "del_test_123"
    forwarder_cid = "tun_forwarder_abc"
    monitor_cid = "tun_monitor_xyz"

    fut = asyncio.get_running_loop().create_future()
    tm._pending_deliveries[delivery_id] = fut
    tm._delivery_clients[delivery_id] = forwarder_cid

    # 1. Spoofed result from monitor client is ignored
    spoof_payload = {
        "type": "delivery_result",
        "delivery_id": delivery_id,
        "status_code": 200,
        "body": "hacked",
        "latency_ms": 10.0,
    }
    await tm.handle_client_message("ep_dummy", monitor_cid, spoof_payload)
    assert not fut.done()

    # 2. Legitimate result from assigned forwarder completes the delivery
    legit_payload = {
        "type": "delivery_result",
        "delivery_id": delivery_id,
        "status_code": 200,
        "body": "ok",
        "latency_ms": 15.0,
    }
    await tm.handle_client_message("ep_dummy", forwarder_cid, legit_payload)
    assert fut.done()
    res = fut.result()
    assert res["body"] == "ok"


# --- Audit VAL-2 / REP-1: signing-secret PUT hardening ---

@pytest.mark.asyncio
async def test_endpoint_update_rejects_short_signing_secret(auth_client, auth_user):
    """VAL-2: PUT must not set a weak (short) outbound signing key. The
    rotation endpoint generates uuid4().hex (32 chars); PUT enforces the
    same minimum."""
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Signing Length Ep",
            "slug": "signing-length-ep",
            "target_url": "http://localhost:9999/wh/signing-length",
        },
    )
    assert create_res.status_code == 201
    ep_id = create_res.json()["id"]

    short_res = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"signing_secret": "short"},
    )
    assert short_res.status_code in (400, 422)

    ok_res = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"signing_secret": "a" * 32},
    )
    assert ok_res.status_code == 200

    # Cleanup keeps the free-tier endpoint budget available for other tests.
    await auth_client.delete(f"/api/endpoints/{ep_id}")


@pytest.mark.asyncio
async def test_endpoint_secret_update_writes_distinct_audit_record(auth_client, auth_user):
    """REP-1: a PUT that mutates secret-bearing fields writes a distinct
    audit record with field NAMES only, never values."""
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Secret Audit Ep",
            "slug": "secret-audit-ep",
            "target_url": "http://localhost:9999/wh/secret-audit",
        },
    )
    assert create_res.status_code == 201
    ep_id = create_res.json()["id"]

    with patch("app.routers.api.record_audit_event") as mock_audit:
        put_res = await auth_client.put(
            f"/api/endpoints/{ep_id}",
            json={"signing_secret": "b" * 32, "name": "Secret Audit Ep Renamed"},
        )
        assert put_res.status_code == 200

    from app.services.audit import AuditEventType

    secret_calls = [
        c for c in mock_audit.call_args_list
        if c.kwargs.get("event_type") == AuditEventType.ENDPOINT_SECRETS_UPDATED
    ]
    assert len(secret_calls) == 1
    details = secret_calls[0].kwargs["details"]
    assert details["changed_fields"] == ["signing_secret"]
    # The new secret value must never appear anywhere in the audit record.
    assert ("b" * 32) not in json.dumps(details)

    await auth_client.delete(f"/api/endpoints/{ep_id}")

