import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest
from sqlalchemy import select

from app.models import Endpoint, EndpointDestination, WebhookEvent, EventStatus, generate_id
from app.services.archival import export_events_to_jsonl
from app.services.crypto import MAGIC_PREFIX
from app.services.dispatcher import dispatch_event
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_provider_secret_at_rest_encryption(auth_user):
    """Verify provider_secret is stored encrypted with AES-256-GCM and transparently decrypted."""
    plaintext_secret = "whsec_super_secret_stripe_signing_key_999"

    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_prov_enc_test",
            user_id=auth_user.id,
            name="Stripe Encrypted Test",
            slug="stripe-enc-test",
            target_url="https://api.example.com/stripe",
            provider="stripe",
            provider_secret=plaintext_secret,
        )
        session.add(ep)
        await session.commit()

    # 1. Inspect raw column in database directly
    async with TestSessionLocal() as session:
        result = await session.execute(
            select(Endpoint).where(Endpoint.id == "ep_prov_enc_test")
        )
        db_ep = result.scalar_one()

        # The encrypted column must be populated
        assert db_ep.provider_secret_encrypted is not None
        # It must start with DeadHook's AES-256-GCM magic prefix
        assert db_ep.provider_secret_encrypted.startswith(MAGIC_PREFIX)
        # Plaintext secret must NOT appear in raw bytes
        assert plaintext_secret.encode("utf-8") not in db_ep.provider_secret_encrypted

        # 2. Transparent property getter returns decrypted plaintext
        assert db_ep.provider_secret == plaintext_secret


@pytest.mark.asyncio
async def test_api_provider_secret_and_destination_masking(auth_client, auth_user):
    """Verify provider secrets and destination auth headers are masked in management APIs."""
    plaintext_secret = "whsec_confidential_webhook_key_xyz123"

    # Create endpoint with provider_secret
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Masking Audit EP",
            "slug": "masking-audit-ep",
            "target_url": "https://api.example.com/webhook",
            "provider": "stripe",
            "provider_secret": plaintext_secret,
        },
    )
    assert ep_res.status_code == 201
    ep_data = ep_res.json()
    ep_id = ep_data["id"]

    # Add destination with sensitive custom auth header
    dest_res = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={
            "name": "Secure Secondary Sink",
            "target_url": "https://secondary.example.com/events",
            "custom_headers": {
                "Authorization": "Bearer super_confidential_token_value",
                "X-Public-Tag": "production",
            },
        },
    )
    assert dest_res.status_code == 201

    # 1. Listing endpoints masks provider_secret and destination headers
    list_res = await auth_client.get("/api/endpoints")
    assert list_res.status_code == 200
    endpoints = list_res.json()
    matched_ep = next(e for e in endpoints if e["id"] == ep_id)

    # Provider secret must be masked
    assert matched_ep["provider_secret"] != plaintext_secret
    assert "..." in matched_ep["provider_secret"] or matched_ep["provider_secret"] == "********"

    # Destination custom headers must be masked
    dest_in_ep = matched_ep["destinations"][0]
    auth_val = dest_in_ep["custom_headers"]["Authorization"]
    assert "super_confidential" not in auth_val
    assert "..." in auth_val or auth_val == "********"
    assert dest_in_ep["custom_headers"]["X-Public-Tag"] == "production"

    # 2. Listing destinations directly also masks sensitive headers
    dest_list_res = await auth_client.get(f"/api/endpoints/{ep_id}/destinations")
    assert dest_list_res.status_code == 200
    dest_list_data = dest_list_res.json()
    first_dest = dest_list_data[0]
    dest_auth_val = first_dest["custom_headers"]["Authorization"]
    assert "super_confidential" not in dest_auth_val
    assert "..." in dest_auth_val or dest_auth_val == "********"


@pytest.mark.asyncio
async def test_dispatcher_streaming_response_bounds_body(auth_user):
    """Verify that dispatching reads at most 4KB of response body to prevent memory DoS."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_stream_bound_test",
            user_id=auth_user.id,
            name="Stream Bound EP",
            slug="stream-bound-ep",
            target_url="https://httpbin.local/huge-stream",
            timeout_sec=5.0,
        )
        session.add(ep)

        evt = WebhookEvent(
            id="evt_stream_bound_1",
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=b'{"ping": true}',
            status=EventStatus.PENDING,
        )
        session.add(evt)
        await session.commit()

    # Mock streaming response providing 50KB of content
    huge_body_chunks = [b"A" * 1024 for _ in range(50)]

    class FakeStreamingResponse:
        def __init__(self):
            self.status_code = 200
            self.headers = {"Content-Type": "text/plain"}
            self.reason_phrase = "OK"

        async def aiter_bytes(self):
            for chunk in huge_body_chunks:
                yield chunk

        async def aiter_raw(self):
            for chunk in huge_body_chunks:
                yield chunk

        async def aclose(self):
            pass

    import httpx
    with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
        mock_send.return_value = FakeStreamingResponse()

        async with TestSessionLocal() as session:
            await dispatch_event(session, "evt_stream_bound_1")

    # Verify attempt recorded at most 4096 bytes
    from app.models import DeliveryAttempt
    async with TestSessionLocal() as session:
        result = await session.execute(
            select(DeliveryAttempt).where(DeliveryAttempt.event_id == "evt_stream_bound_1")
        )
        attempt = result.scalar_one()
        assert attempt.is_success is True
        assert attempt.response_body is not None
        assert len(attempt.response_body) <= 4096
        assert len(attempt.response_body) == 4096


@pytest.mark.asyncio
async def test_billing_webhook_body_size_bound(client):
    """Verify that Stripe billing webhook rejects bodies over 64KB with HTTP 413."""
    oversized_payload = b"X" * 70000  # 70 KB > 64 KB limit

    # 1. Content-Length header exceeding limit
    res_hdr = await client.post(
        "/api/billing/webhook",
        content=oversized_payload,
        headers={"Content-Length": str(len(oversized_payload))},
    )
    assert res_hdr.status_code == 413
    assert "exceeds maximum size" in res_hdr.json()["detail"]

    # 2. Chunked stream exceeding limit without Content-Length
    res_stream = await client.post(
        "/api/billing/webhook",
        content=oversized_payload,
        headers={"Transfer-Encoding": "chunked"},
    )
    assert res_stream.status_code == 413
    assert "exceeds maximum size" in res_stream.json()["detail"]


@pytest.mark.asyncio
async def test_archival_directory_and_file_permissions(auth_user, tmp_path):
    """Verify cold storage export writes files with restricted owner-only permissions."""
    event = WebhookEvent(
        id=generate_id("evt"),
        endpoint_id="ep_test",
        http_method="POST",
        headers={"Content-Type": "application/json"},
        raw_payload=b'{"archive": "test"}',
        status=EventStatus.DELIVERED,
    )

    archive_dir = tmp_path / "archives"
    exported_file = await export_events_to_jsonl(
        events=[event],
        endpoint_slug="perm-test-ep",
        archive_dir_path=str(archive_dir),
    )

    assert exported_file.exists()

    # On POSIX environments, verify 0o700 for directory and 0o600 for file
    if os.name != "nt":
        file_mode = stat.S_IMODE(exported_file.stat().st_mode)
        dir_mode = stat.S_IMODE(exported_file.parent.stat().st_mode)
        assert file_mode == 0o600
        assert dir_mode == 0o700


@pytest.mark.asyncio
async def test_privacy_policy_page_renders(client):
    """Verify that the public /privacy route renders successfully with key governance terms."""
    res = await client.get("/privacy")
    assert res.status_code == 200
    html = res.text
    assert "Privacy Policy &amp; Data Handling" in html or "Privacy Policy & Data Handling" in html
    assert "AES-256-GCM" in html
    assert "Controller vs. Processor Roles" in html
    assert "Data Controller" in html and "Data Processor" in html
    assert "Data Retention &amp; Automated Archival" in html or "Data Retention & Automated Archival" in html
