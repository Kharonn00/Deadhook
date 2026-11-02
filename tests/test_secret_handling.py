"""Tests for fail-closed provider secret handling (audit finding 6)."""

import pytest
from sqlalchemy import update

from app.models import Endpoint
from app.services.crypto import encrypt_payload
from tests.conftest import TestSessionLocal


def _tampered_envelope() -> bytes:
    """Returns a DHG1 blob that fails authentication."""
    blob = encrypt_payload(b"whsec_should_never_leak")
    assert blob.startswith(b"DHG1")
    return blob[:-1] + bytes([blob[-1] ^ 0xFF])


def test_provider_secret_never_returns_ciphertext():
    """Verify a value that fails authentication returns None, not raw bytes.

    The earlier code fell back to decoding the ciphertext as UTF-8. That turned
    a key mismatch into either garbage or None while masking the failure.
    """
    endpoint = Endpoint(
        name="Tampered",
        slug="tampered-secret",
        target_url="https://t.test/hook",
        provider_secret_encrypted=_tampered_envelope(),
    )

    assert endpoint.provider_secret is None
    assert endpoint.provider_secret_configured is True


def test_provider_secret_returns_legacy_plaintext():
    """Verify a legacy unencrypted value still reads as written."""
    endpoint = Endpoint(
        name="Legacy",
        slug="legacy-secret",
        target_url="https://l.test/hook",
        provider_secret_encrypted=b"legacy_plain_secret",
    )

    assert endpoint.provider_secret == "legacy_plain_secret"


def test_provider_secret_round_trip_after_set():
    """Verify the setter encrypts and the getter decrypts."""
    endpoint = Endpoint(
        name="Round Trip",
        slug="round-trip-secret",
        target_url="https://r.test/hook",
    )
    assert endpoint.provider_secret is None
    assert endpoint.provider_secret_configured is False

    endpoint.provider_secret = "whsec_round_trip"

    assert endpoint.provider_secret_configured is True
    assert endpoint.provider_secret_encrypted != b"whsec_round_trip"
    assert endpoint.provider_secret == "whsec_round_trip"


@pytest.mark.asyncio
async def test_ingest_refuses_unreadable_secret(auth_client):
    """Verify ingest fails closed when a stored secret cannot be decrypted.

    Without this guard the endpoint silently drops to token-only auth, so a
    webhook URL holder could bypass the provider HMAC.
    """
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Broken Secret",
            "slug": "broken-secret-ep",
            "target_url": "https://broken.test/hook",
            "provider": "github",
            "provider_secret": "whsec_broken_original",
        },
    )
    assert create_res.status_code == 201
    endpoint_id = create_res.json()["id"]

    async with TestSessionLocal() as session:
        await session.execute(
            update(Endpoint)
            .where(Endpoint.id == endpoint_id)
            .values(provider_secret_encrypted=_tampered_envelope())
        )
        await session.commit()

    res = await auth_client.post(
        "/wh/broken-secret-ep",
        content=b'{"action": "push"}',
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=" + "0" * 64,
        },
    )

    assert res.status_code == 500
    assert "unreadable" in res.json()["detail"].lower()
