import json
import pytest
from pydantic import ValidationError

from app.models import Endpoint, WebhookEvent, EventStatus, utcnow
from app.schemas import EndpointCreate, EndpointUpdate
from app.services.dispatcher import prepare_forward_headers, dispatch_event
from tests.conftest import TestSessionLocal


def test_custom_headers_hop_by_hop_validation():
    """Verifies that prohibited hop-by-hop framing headers are rejected by schema validation."""
    # Valid custom headers
    valid = EndpointCreate(
        name="Valid Ep",
        slug="valid-ep",
        target_url="https://example.com/webhook",
        custom_headers={"Authorization": "Bearer token123", "X-Service-Key": "key_xyz"},
    )
    assert valid.custom_headers["Authorization"] == "Bearer token123"

    # Prohibited header: Host
    with pytest.raises(ValidationError):
        EndpointCreate(
            name="Invalid Ep",
            slug="invalid-ep-1",
            target_url="https://example.com/webhook",
            custom_headers={"Host": "evil.com"},
        )

    # Prohibited header: Content-Length
    with pytest.raises(ValidationError):
        EndpointCreate(
            name="Invalid Ep",
            slug="invalid-ep-2",
            target_url="https://example.com/webhook",
            custom_headers={"Content-Length": "100"},
        )

    # Prohibited reserved prefix: X-DeadHook-*
    with pytest.raises(ValidationError):
        EndpointCreate(
            name="Invalid Ep",
            slug="invalid-ep-3",
            target_url="https://example.com/webhook",
            custom_headers={"X-DeadHook-Custom": "fake"},
        )


@pytest.mark.asyncio
async def test_endpoint_custom_headers_encryption_at_rest():
    """Verifies that custom headers are stored encrypted at rest and decrypted on access."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            name="Encrypted Ep",
            slug="encrypted-ep",
            target_url="https://api.myhoodiestore.com/webhook",
        )
        headers_dict = {
            "Authorization": "Bearer secret_bearer_token_xyz_987654321",
            "X-Target-Env": "production",
        }
        ep.set_custom_headers(headers_dict)
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        # Raw column must be encrypted bytes (DHG1 magic prefix if encryption is active)
        assert ep.custom_headers_encrypted is not None
        assert isinstance(ep.custom_headers_encrypted, bytes)
        assert b"secret_bearer_token" not in ep.custom_headers_encrypted

        # Property transparently returns decrypted dictionary
        decrypted = ep.custom_headers
        assert decrypted == headers_dict


def test_prepare_forward_headers_merges_custom_headers_and_preserves_signatures():
    """Verifies that dispatch headers include custom headers while preserving emitter signatures."""
    inbound_headers = {
        "content-type": "application/json",
        "user-agent": "Stripe/1.0",
        "stripe-signature": "t=1600000000,v1=abcdef123456",
        "host": "deadhook.internal",  # Must be stripped
        "authorization": "Bearer inbound_emitter_token",  # Inbound auth must be stripped
    }
    custom_headers = {
        "Authorization": "Bearer downstream_bearer_token",
        "X-Service-Auth": "service_key_999",
    }

    forward_headers = prepare_forward_headers(
        original_headers=inbound_headers,
        event_id="evt_test_123",
        attempt_number=1,
        is_manual_replay=False,
        custom_headers=custom_headers,
    )

    # Inbound host and untrusted authorization stripped
    assert "host" not in forward_headers
    # Emitter HMAC signature preserved
    assert forward_headers["stripe-signature"] == "t=1600000000,v1=abcdef123456"
    assert forward_headers["content-type"] == "application/json"
    # DeadHook tracing headers attached
    assert forward_headers["X-DeadHook-Event-ID"] == "evt_test_123"
    assert forward_headers["X-DeadHook-Attempt"] == "1"
    # Configured downstream auth headers injected
    assert forward_headers["Authorization"] == "Bearer downstream_bearer_token"
    assert forward_headers["X-Service-Auth"] == "service_key_999"


@pytest.mark.asyncio
async def test_api_custom_headers_crud_and_secret_masking(auth_client):
    """Verifies API creation, updating, and masking of sensitive custom header values."""
    create_payload = {
        "name": "Auth Endpoint",
        "slug": "auth-endpoint",
        "target_url": "https://api.myhoodiestore.com/webhook",
        "custom_headers": {
            "Authorization": "Bearer downstream_super_secret_token",
            "X-Target-Region": "us-east-1",
        },
    }

    create_res = await auth_client.post("/api/endpoints", json=create_payload)
    assert create_res.status_code == 201
    created_data = create_res.json()
    assert created_data["custom_headers"]["Authorization"] == "Bearer downstream_super_secret_token"
    assert created_data["custom_headers"]["X-Target-Region"] == "us-east-1"

    # Listing endpoints masks sensitive credentials (token/secret/auth)
    list_res = await auth_client.get("/api/endpoints")
    assert list_res.status_code == 200
    listed_data = list_res.json()
    auth_ep = next(ep for ep in listed_data if ep["slug"] == "auth-endpoint")
    # Sensitive Authorization header is masked
    auth_header_val = auth_ep["custom_headers"]["Authorization"]
    assert "super_secret" not in auth_header_val
    assert "..." in auth_header_val or auth_header_val == "********"
    # Non-sensitive header remains unmasked
    assert auth_ep["custom_headers"]["X-Target-Region"] == "us-east-1"

    # Updating endpoint custom headers
    update_res = await auth_client.put(
        f"/api/endpoints/{created_data['id']}",
        json={"custom_headers": {"X-New-Token": "new_secret_val"}},
    )
    assert update_res.status_code == 200
    updated_data = update_res.json()
    assert "Authorization" not in updated_data["custom_headers"]
    # The update response masks sensitive header values. A user with endpoint
    # edit rights can change an unrelated field and would otherwise read a
    # secret that another user configured. Assert the value is masked, not the
    # plaintext that the request sent.
    masked_token = updated_data["custom_headers"]["X-New-Token"]
    assert masked_token != "new_secret_val"
    assert "..." in masked_token or masked_token == "********"
