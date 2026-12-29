import json
import pytest
from unittest.mock import AsyncMock, patch
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.models import Endpoint, WebhookEvent, EventStatus
from app.routers.auth import auth_limiter
from app.services.auth import (
    create_session_token,
    create_2fa_pending_token,
    generate_api_key,
    hash_password,
    verify_2fa_pending_token,
)
from app.services.limiter import limiter
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_auth_rate_limiting_registration_and_login(client):
    """Verify that brute-force attempts on registration and login trigger HTTP 429."""
    await auth_limiter.clear()

    # 1. Registration rate limiting (burst=5)
    for i in range(5):
        res = await client.post(
            "/auth/register",
            json={"email": f"burst_{i}@example.com", "password": "Password123!", "terms_accepted": True},
        )
        assert res.status_code == 201

    # 6th registration attempt should exceed burst capacity
    burst_res = await client.post(
        "/auth/register",
        json={"email": "burst_overflow@example.com", "password": "Password123!", "terms_accepted": True},
    )
    assert burst_res.status_code == 429
    assert "Too many registration attempts" in burst_res.json()["detail"]
    assert "Retry-After" in burst_res.headers

    # 2. Login rate limiting (per-IP 15/min burst 5, per-account 5/min burst 3;
    # for a single source the tighter per-account budget trips first — audit AUTH-1)
    await auth_limiter.clear()
    for _ in range(3):
        res = await client.post(
            "/auth/login",
            json={"email": "burst_0@example.com", "password": "WrongPassword!"},
        )
        assert res.status_code == 401

    # 4th failed login attempt for the SAME account is rate limited even
    # though the per-IP budget is far from exhausted.
    locked_res = await client.post(
        "/auth/login",
        json={"email": "burst_0@example.com", "password": "WrongPassword!"},
    )
    assert locked_res.status_code == 429
    assert "Too many login attempts" in locked_res.json()["detail"]
    assert "Retry-After" in locked_res.headers


@pytest.mark.asyncio
async def test_ingress_endpoint_rate_limiting(client, auth_user):
    """Verify that endpoint-specific rate limiting rejects floods with HTTP 429."""
    await limiter.clear()
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Burst Limited Endpoint",
            slug="burst-limited-ep",
            secret_token="sec_burst_limit_test",
            target_url="https://example.com/wh",
            rate_limit_per_minute=60,
            rate_limit_burst=2,
        )
        session.add(ep)
        await session.commit()

    with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
        mock_broker = AsyncMock()
        mock_broker_fn.return_value = mock_broker

        # First 2 requests consume the burst allowance
        res1 = await client.post("/wh/sec_burst_limit_test", content=b'{"n": 1}')
        assert res1.status_code == 202
        res2 = await client.post("/wh/sec_burst_limit_test", content=b'{"n": 2}')
        assert res2.status_code == 202

        # 3rd rapid request should be rate limited
        res3 = await client.post("/wh/sec_burst_limit_test", content=b'{"n": 3}')
        assert res3.status_code == 429
        assert "Rate limit exceeded" in res3.json()["detail"]
        assert "Retry-After" in res3.headers


@pytest.mark.asyncio
async def test_generic_endpoint_rejects_unauthenticated_public_slug(client, auth_user):
    """Verify generic endpoints require secret_token and reject guessable slugs."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Generic Ingest Test",
            slug="public-guessable-slug",
            secret_token="sec_high_entropy_token_99",
            target_url="https://example.com/target",
            provider="generic",
            provider_secret=None,
        )
        session.add(ep)
        await session.commit()

    with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
        mock_broker = AsyncMock()
        mock_broker_fn.return_value = mock_broker

        # 1. Accessing via slug with no secret token is rejected
        res_unauth = await client.post("/wh/public-guessable-slug", content=b'{"data": "spoof"}')
        assert res_unauth.status_code == 401
        # The rejection message is deliberately generic. It must not reveal
        # whether a secret token exists for the slug.
        assert "Authentication required" in res_unauth.json()["detail"]
        assert "secret token" not in res_unauth.json()["detail"]

        # 2. Accessing via secret token URL path succeeds
        res_token_path = await client.post("/wh/sec_high_entropy_token_99", content=b'{"data": "legit"}')
        assert res_token_path.status_code == 202

        # 3. Accessing via slug with X-DeadHook-Secret header succeeds
        res_header = await client.post(
            "/wh/public-guessable-slug",
            content=b'{"data": "legit"}',
            headers={"X-DeadHook-Secret": "sec_high_entropy_token_99"},
        )
        assert res_header.status_code == 202

        # 4. Accessing via slug with ?token= query parameter succeeds
        res_query = await client.post(
            "/wh/public-guessable-slug?token=sec_high_entropy_token_99",
            content=b'{"data": "legit"}',
        )
        assert res_query.status_code == 202


@pytest.mark.asyncio
async def test_server_side_session_revocation_on_logout(client):
    """Verify that logging out increments session_version and invalidates previous session cookies."""
    await auth_limiter.clear()

    # Register user and extract session cookie
    reg_res = await client.post(
        "/auth/register",
        json={"email": "logout_test@example.com", "password": "Password123!", "terms_accepted": True},
    )
    assert reg_res.status_code == 201
    cookie_val = reg_res.cookies.get("deadhook_session")
    assert cookie_val is not None

    # Call /auth/me with valid session cookie
    auth_cookie_header = {"Cookie": f"deadhook_session={cookie_val}"}
    me_res = await client.get("/auth/me", headers=auth_cookie_header)
    assert me_res.status_code == 200
    assert me_res.json()["email"] == "logout_test@example.com"

    # Log out
    logout_res = await client.post(
        "/auth/logout",
        headers={**auth_cookie_header, "X-Requested-With": "XMLHttpRequest"},
    )
    assert logout_res.status_code == 200

    # Attempt to reuse the old session cookie after logout
    recheck_res = await client.get("/auth/me", headers=auth_cookie_header)
    assert recheck_res.status_code == 401
    assert "Authentication required" in recheck_res.json()["detail"]


@pytest.mark.asyncio
async def test_csrf_protection_on_cookie_authenticated_requests(auth_user, client):
    """Verify that state-changing requests authenticated via cookies require X-Requested-With."""
    token = create_session_token(auth_user.id, session_version=auth_user.session_version)
    cookie_header = f"deadhook_session={token}"

    # 1. State-changing request without X-Requested-With or valid Origin is rejected with 403
    rejected_res = await client.post(
        "/api/endpoints",
        json={
            "name": "CSRF Attack EP",
            "slug": "csrf-attack-ep",
            "target_url": "https://attacker.com/sink",
        },
        headers={"Cookie": cookie_header, "X-Requested-With": ""},
    )
    assert rejected_res.status_code == 403
    assert "CSRF protection" in rejected_res.json()["detail"]

    # 2. State-changing request with X-Requested-With succeeds
    allowed_res = await client.post(
        "/api/endpoints",
        json={
            "name": "Legit EP",
            "slug": "legit-csrf-protected-ep",
            "target_url": "https://example.com/target",
        },
        headers={"Cookie": cookie_header, "X-Requested-With": "XMLHttpRequest"},
    )
    assert allowed_res.status_code == 201

    # 3. API key request without X-Requested-With is exempt from CSRF
    secret_key, key_hash, prefix = generate_api_key()
    from app.models import ApiKey
    async with TestSessionLocal() as session:
        api_key = ApiKey(
            user_id=auth_user.id,
            name="Exempt Key",
            key_hash=key_hash,
            key_prefix=prefix,
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    api_res = await client.post(
        "/api/endpoints",
        json={
            "name": "API Key EP",
            "slug": "api-key-created-ep",
            "target_url": "https://example.com/target",
        },
        headers={"X-Api-Key": secret_key, "X-Requested-With": ""},
    )
    assert api_res.status_code == 201


def test_websocket_cswsh_origin_validation(auth_user):
    """Verify cross-site WebSocket connections with untrusted Origin headers are rejected."""
    sync_client = TestClient(app)
    token = create_session_token(auth_user.id, session_version=auth_user.session_version)

    # 1. Untrusted origin is rejected with WS_1008_POLICY_VIOLATION
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with sync_client.websocket_connect(
            "/api/ws/events",
            headers={"Cookie": f"deadhook_session={token}", "Origin": "https://malicious-cross-origin.com"},
        ) as ws:
            ws.receive_text()
    assert exc_info.value.code == 1008

    # 2. Local origin is accepted
    with sync_client.websocket_connect(
        "/api/ws/events",
        headers={"Cookie": f"deadhook_session={token}", "Origin": "http://localhost:8000"},
    ) as ws:
        frame = json.loads(ws.receive_text())
        assert frame["type"] == "stream_connected"


@pytest.mark.asyncio
async def test_delivered_event_replay_guardrails(auth_client, auth_user):
    """Verify replaying an already-delivered event requires ?force=true."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Replay Guard EP",
            slug="replay-guard-ep",
            secret_token="sec_replay_guard_ep",
            target_url="https://example.com/target",
        )
        session.add(ep)
        await session.commit()

        event = WebhookEvent(
            id="evt_delivered_test",
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b'{"order_id": 12345}',
            status=EventStatus.DELIVERED,
            attempts_count=1,
        )
        session.add(event)
        await session.commit()

    # 1. Replaying DELIVERED event without ?force=true returns 409 Conflict
    conflict_res = await auth_client.post("/api/events/evt_delivered_test/replay")
    assert conflict_res.status_code == 409
    assert "already been delivered" in conflict_res.json()["detail"]

    # 2. Replaying with ?force=true succeeds
    with patch("app.routers.api.dispatch_event", new_callable=AsyncMock) as mock_dispatch:
        forced_res = await auth_client.post("/api/events/evt_delivered_test/replay?force=true")
        assert forced_res.status_code == 200
        assert forced_res.json()["status"] == "replaying"


@pytest.mark.asyncio
async def test_batch_replay_strictly_dead_letter_only(auth_client):
    """Verify batch replay rejects non-dead-letter target statuses."""
    # Attempting batch replay for 'delivered' status must be rejected
    bad_res = await auth_client.post(
        "/api/events/batch-replay",
        json={"status": "delivered"},
    )
    assert bad_res.status_code == 422

    # Batch replay for 'dead_letter' is accepted
    ok_res = await auth_client.post(
        "/api/events/batch-replay",
        json={"status": "dead_letter"},
    )
    assert ok_res.status_code == 200
    assert "replayed_count" in ok_res.json()


# --- Audit AUTH-1: per-account login budget is independent of source IP ---

@pytest.mark.asyncio
async def test_login_account_budget_trips_regardless_of_source_ip(client):
    """Spraying one account from rotating source IPs still trips the
    per-account bucket (5/min, burst 3) after 4 attempts."""
    await auth_limiter.clear()
    with patch(
        "app.routers.auth.get_client_ip",
        side_effect=[f"198.51.100.{i}" for i in range(4)],
    ):
        for _ in range(3):
            res = await client.post(
                "/auth/login",
                json={"email": "spray_target@example.com", "password": "WrongPassword!"},
            )
            assert res.status_code == 401

        locked_res = await client.post(
            "/auth/login",
            json={"email": "spray_target@example.com", "password": "WrongPassword!"},
        )
    assert locked_res.status_code == 429
    assert "Too many login attempts" in locked_res.json()["detail"]


# --- Audit AUTH-5: pending 2FA challenges die with the session ---

def test_2fa_pending_token_round_trips_session_version():
    token = create_2fa_pending_token("user-123", session_version=4)
    assert verify_2fa_pending_token(token) == ("user-123", 4)


def test_2fa_pending_token_without_version_claim_is_rejected():
    """A pre-upgrade pending token (no sv claim) must not authenticate the
    2FA step: its possession is not proof the account still trusts it."""
    import base64
    import hashlib
    import hmac as hmac_mod
    import json
    import time as time_mod

    from app.services.auth import _derive_auth_key

    payload = {
        "sub": "user-123",
        "type": "2fa_pending",
        "exp": int(time_mod.time()) + 300,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")
    sig = hmac_mod.new(
        key=_derive_auth_key("2fa_pending"), msg=b64.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()
    legacy_token = f"{b64}.{sig}"
    assert verify_2fa_pending_token(legacy_token) is None


@pytest.mark.asyncio
async def test_logout_emits_pending_2fa_cookie_deletion(client):
    """Logout must clear the pending 2FA challenge cookie (audit AUTH-5)."""
    await auth_limiter.clear()
    reg_res = await client.post(
        "/auth/register",
        json={"email": "logout_2fa_cookie@example.com", "password": "Password123!", "terms_accepted": True},
    )
    assert reg_res.status_code == 201
    cookie_val = reg_res.cookies.get("deadhook_session")
    assert cookie_val is not None

    logout_res = await client.post(
        "/auth/logout",
        headers={"Cookie": f"deadhook_session={cookie_val}", "X-Requested-With": "XMLHttpRequest"},
    )
    assert logout_res.status_code == 200
    set_cookie_headers = logout_res.headers.get_list("set-cookie")
    pending_deletions = [
        h for h in set_cookie_headers if h.startswith("deadhook_2fa_pending=")
    ]
    assert pending_deletions, "logout did not emit a deadhook_2fa_pending deletion"
    assert "max-age=0" in pending_deletions[0].lower() or "expires=thu, 01 jan 1970" in pending_deletions[0].lower()
