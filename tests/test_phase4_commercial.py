from urllib.parse import urlencode
import base64
import hashlib
import hmac
from datetime import timedelta
import pytest
from sqlalchemy import select

from app.models import Endpoint, WebhookEvent, EventStatus, User, utcnow
from app.services.provider import (
    PROVIDER_TWILIO,
    verify_twilio_signature,
    verify_provider_signature,
    detect_provider,
    extract_event_type,
)
from app.services.archival import execute_retention_sweep
from app.services.auth import hash_password, create_session_token
from tests.conftest import TestSessionLocal


def generate_twilio_signature(auth_token: str, url: str, params: dict[str, str]) -> str:
    """Helper to compute valid Twilio HMAC-SHA1 signature."""
    sorted_params = sorted(params.items(), key=lambda kv: kv[0])
    data_to_sign = url + "".join(k + v for k, v in sorted_params)
    mac = hmac.new(auth_token.encode("utf-8"), data_to_sign.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(mac).decode("utf-8")


# --- Twilio Provider Verification Tests ---

def test_twilio_signature_verification_success():
    auth_token = "twilio_auth_token_secret_12345"
    url = "https://example.com/wh/twilio-sms"
    params = {
        "From": "+15551234567",
        "To": "+15557654321",
        "Body": "Hello DeadHook",
        "MessageStatus": "delivered",
    }
    payload = urlencode(params).encode("utf-8")
    sig = generate_twilio_signature(auth_token, url, params)

    headers = {
        "content-type": "application/x-www-form-urlencoded",
        "x-twilio-signature": sig,
    }

    # Direct verify_twilio_signature check
    assert verify_twilio_signature(auth_token, url, payload, headers) is True
    # Through verify_provider_signature dispatcher
    assert verify_provider_signature(PROVIDER_TWILIO, payload, headers, auth_token, url=url) is True


def test_twilio_signature_verification_failure_forged_or_missing():
    auth_token = "twilio_auth_token_secret_12345"
    url = "https://example.com/wh/twilio-sms"
    payload = b"From=%2B15551234567&To=%2B15557654321&Body=Hello"

    # Missing signature header
    headers_missing = {"content-type": "application/x-www-form-urlencoded"}
    assert verify_twilio_signature(auth_token, url, payload, headers_missing) is False

    # Forged signature header
    headers_forged = {
        "content-type": "application/x-www-form-urlencoded",
        "x-twilio-signature": "forged_signature_value_invalid_mac=",
    }
    assert verify_twilio_signature(auth_token, url, payload, headers_forged) is False


def test_twilio_signature_parameter_ordering_and_ssl_termination():
    auth_token = "twilio_secret_token_98765"
    configured_url = "https://api.deadhook.com/wh/calls"
    # Local request received behind TLS proxy as http://
    local_url = "http://api.deadhook.com/wh/calls"

    params = {"CallSid": "CA12345", "CallStatus": "ringing", "Direction": "inbound"}
    sig = generate_twilio_signature(auth_token, configured_url, params)

    # Payload with parameters in reverse alphabetical order
    payload = b"Direction=inbound&CallStatus=ringing&CallSid=CA12345"
    headers = {
        "content-type": "application/x-www-form-urlencoded",
        "x-twilio-signature": sig,
    }

    # Verify that sorted parameters and SSL termination (http -> https) both succeed
    assert verify_twilio_signature(auth_token, local_url, payload, headers) is True


def test_twilio_detect_provider_and_extract_event_type():
    headers = {"x-twilio-signature": "some_sig"}
    assert detect_provider(headers) == PROVIDER_TWILIO

    payload_msg = b"MessageStatus=delivered&From=%2B1234&To=%2B5678"
    assert extract_event_type(PROVIDER_TWILIO, headers, payload_msg) == "twilio.messagestatus.delivered"

    payload_call = b"CallStatus=completed&CallSid=CA123"
    assert extract_event_type(PROVIDER_TWILIO, headers, payload_call) == "twilio.callstatus.completed"

    payload_generic = b"RandomField=value"
    assert extract_event_type(PROVIDER_TWILIO, headers, payload_generic) == "twilio.webhook"


@pytest.mark.asyncio
async def test_twilio_ingest_endpoint_integration(client):
    auth_token = "twilio_auth_token_integration_test"
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            name="Twilio SMS Ingress",
            slug="twilio-sms",
            target_url="http://localhost:9999/webhook",
            provider=PROVIDER_TWILIO,
            provider_secret=auth_token,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)
        secret_token = endpoint.secret_token

    params = {"From": "+15551234567", "Body": "Status Alert"}
    # Construct signature using the test client URL (base_url in conftest is http://test)
    url = f"http://test/wh/{secret_token}"
    sig = generate_twilio_signature(auth_token, url, params)
    payload_body = urlencode(params)

    # Valid Twilio signature -> 202 Accepted
    resp_ok = await client.post(
        f"/wh/{secret_token}",
        content=payload_body,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "x-twilio-signature": sig,
        },
    )
    assert resp_ok.status_code == 202
    assert resp_ok.json()["status"] == "accepted"

    # Forged Twilio signature -> 401 Unauthorized
    resp_fail = await client.post(
        f"/wh/{secret_token}",
        content=payload_body,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "x-twilio-signature": "invalid_forged_sig=",
        },
    )
    assert resp_fail.status_code == 401


# --- Commercial Free vs. Pro Endpoint Limit Tests ---

@pytest.mark.asyncio
async def test_free_tier_endpoint_limits(auth_client, auth_user):
    """Verifies that free tier users can create at most 3 active endpoints."""
    # Ensure auth_user has plan="free"
    assert auth_user.plan == "free"

    # Create 3 active endpoints -> All should succeed
    for i in range(1, 4):
        resp = await auth_client.post(
            "/api/endpoints",
            json={
                "name": f"Free Endpoint {i}",
                "slug": f"free-ep-{i}",
                "target_url": f"http://localhost:9999/webhook/{i}",
                "is_active": True,
            },
        )
        assert resp.status_code == 201, resp.text

    # Attempt to create a 4th active endpoint -> 403 Forbidden with upgrade prompt
    resp_4 = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Free Endpoint 4",
            "slug": "free-ep-4",
            "target_url": "http://localhost:9999/webhook/4",
            "is_active": True,
        },
    )
    assert resp_4.status_code == 403
    assert "Free plan is limited to 3 active endpoints" in resp_4.json()["detail"]

    # Creating an INACTIVE endpoint beyond 3 should succeed
    resp_inactive = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Free Endpoint 4 Inactive",
            "slug": "free-ep-4-inactive",
            "target_url": "http://localhost:9999/webhook/4",
            "is_active": False,
        },
    )
    assert resp_inactive.status_code == 201

    # Attempting to activate that 4th endpoint -> 403 Forbidden
    ep4_id = resp_inactive.json()["id"]
    resp_activate = await auth_client.put(
        f"/api/endpoints/{ep4_id}",
        json={"is_active": True},
    )
    assert resp_activate.status_code == 403
    assert "Free plan is limited to 3 active endpoints" in resp_activate.json()["detail"]


@pytest.mark.asyncio
async def test_pro_tier_unlimited_endpoints(client):
    """Verifies that Pro users can create more than 3 active endpoints."""
    async with TestSessionLocal() as session:
        pro_user = User(
            id="usr_pro_unlimited_test",
            email="pro@enterprise.com",
            hashed_password=hash_password("ProSecret123!"),
            plan="pro",
            is_active=True,
            session_version=1,
        )
        session.add(pro_user)
        await session.commit()

    token = create_session_token(pro_user.id, session_version=1)
    client.cookies.set("deadhook_session", token)

    # Create 5 active endpoints for Pro user -> All must succeed
    for i in range(1, 6):
        resp = await client.post(
            "/api/endpoints",
            json={
                "name": f"Pro Endpoint {i}",
                "slug": f"pro-ep-{i}",
                "target_url": f"http://localhost:9999/webhook/{i}",
                "is_active": True,
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp.status_code == 201, resp.text


# --- Free vs. Pro Data Retention Tests ---

@pytest.mark.asyncio
async def test_retention_sweep_free_vs_pro_tiers():
    """Verifies that Free tier enforces 24-hour (1 day) retention while Pro tier retains data longer."""
    now = utcnow()
    async with TestSessionLocal() as session:
        free_user = User(
            id="usr_free_retention",
            email="free_retention@example.com",
            hashed_password=hash_password("Pass123!"),
            plan="free",
        )
        pro_user = User(
            id="usr_pro_retention",
            email="pro_retention@example.com",
            hashed_password=hash_password("Pass123!"),
            plan="pro",
        )
        ep_free = Endpoint(
            name="Free Ep",
            slug="free-retention-ep",
            target_url="http://localhost:9999/webhook",
            user_id=free_user.id,
            retention_days_delivered=7,  # User requests 7 days, but Free tier must cap to 1 day
            archive_cold_storage=False,
        )
        ep_pro = Endpoint(
            name="Pro Ep",
            slug="pro-retention-ep",
            target_url="http://localhost:9999/webhook",
            user_id=pro_user.id,
            retention_days_delivered=7,  # Pro tier honors 7 days
            archive_cold_storage=False,
        )
        session.add_all([free_user, pro_user, ep_free, ep_pro])
        await session.commit()

        # Both endpoints have a delivered event created 3 days ago (72 hours old)
        evt_free_3d = WebhookEvent(
            endpoint_id=ep_free.id,
            raw_payload=b'{"user": "free"}',
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=3),
        )
        evt_pro_3d = WebhookEvent(
            endpoint_id=ep_pro.id,
            raw_payload=b'{"user": "pro"}',
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=3),
        )
        session.add_all([evt_free_3d, evt_pro_3d])
        await session.commit()

        # Run retention sweep for Free user
        summary_free = await execute_retention_sweep(session=session, user_id=free_user.id)
        # Run retention sweep for Pro user
        summary_pro = await execute_retention_sweep(session=session, user_id=pro_user.id)

        # Free tier event (3 days old) exceeds 1-day cap -> Deleted
        assert summary_free.total_deleted == 1

        # Pro tier event (3 days old) is within 7-day window -> Preserved
        assert summary_pro.total_deleted == 0

        # Verify database state
        res_free = await session.execute(select(WebhookEvent).where(WebhookEvent.id == evt_free_3d.id))
        res_pro = await session.execute(select(WebhookEvent).where(WebhookEvent.id == evt_pro_3d.id))
        assert res_free.scalar_one_or_none() is None  # Free event purged
        assert res_pro.scalar_one_or_none() is not None  # Pro event kept!
