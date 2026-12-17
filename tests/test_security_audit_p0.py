"""Regression tests for P0 critical security audit findings."""

import base64
import hashlib
import hmac
import json
import socket
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models import ApiKey, Endpoint, EventStatus, OAuthAccount, User, WebhookEvent
from app.services.auth import (
    create_email_action_token,
    create_email_otp,
    generate_api_key,
    hash_password,
)
from app.services.crypto import encrypt_payload
from app.services.dispatcher import dispatch_event
from app.services.oauth import create_oauth_state
from app.services.provider import verify_twilio_signature
from app.services.ssrf import clear_resolution_cache, resolve_and_validate_proxy
from tests.conftest import TestSessionLocal, http_response


# ---------------------------------------------------------------------------
# P0-1: Deterministic SSRF via unpinned https:// egress proxy + 30s DNS cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_1_https_proxy_network_backend_blocks_dns_rebinding(monkeypatch):
    """Cached public proxy DNS must not allow OS DNS rebinding to loopback on connect."""
    from app.services import ssrf as ssrf_mod

    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    clear_resolution_cache()

    # Phase 1: proxy resolves to a public IP (populates 30s _resolution_cache).
    def public_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", public_getaddrinfo)
    pinned_proxy = await resolve_and_validate_proxy("https://rebind-proxy.example.com:8443")
    assert pinned_proxy == "https://rebind-proxy.example.com:8443"

    # Phase 2: attacker flips DNS to loopback/metadata within the 30s cache window.
    def rebind_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", rebind_getaddrinfo)

    install_fn = getattr(ssrf_mod, "install_ssrf_network_backend", None)
    assert install_fn is not None, "install_ssrf_network_backend must exist"

    async with httpx.AsyncClient(proxy=pinned_proxy) as client:
        install_fn(client)
        proxy_transport = next(iter(client._mounts.values()))
        backend = proxy_transport._pool._network_backend
        with pytest.raises(ssrf_mod.SSRFValidationError):
            await backend.connect_tcp("rebind-proxy.example.com", 8443)


# ---------------------------------------------------------------------------
# P0-2: Twilio signature verification must enforce bodySHA256 on JSON bodies
# ---------------------------------------------------------------------------


def _sign_twilio(secret: str, full_url: str, params: list[tuple[str, str]] | None = None) -> str:
    param_str = "".join(k + v for k, v in sorted(params or [], key=lambda kv: kv[0]))
    mac = hmac.new(secret.encode("utf-8"), (full_url + param_str).encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(mac).decode("utf-8")


def test_p0_2_twilio_json_body_requires_valid_body_sha256():
    secret = "twilio_secret_token_p0_2"
    orig_body = b'{"event":"message.sent","sid":"SM123"}'
    body_hash = hashlib.sha256(orig_body).hexdigest()

    url_with_hash = f"https://deadhook.example.com/wh/twilio?bodySHA256={body_hash}"
    sig = _sign_twilio(secret, url_with_hash)
    headers = {"content-type": "application/json", "x-twilio-signature": sig}

    # Matching JSON body + bodySHA256 passes.
    assert verify_twilio_signature(secret, url_with_hash, orig_body, headers) is True

    # Tampered JSON body with the same signed URL & signature must fail.
    forged_body = b'{"event":"message.sent","sid":"SM999","admin":true}'
    assert verify_twilio_signature(secret, url_with_hash, forged_body, headers) is False

    # JSON body without bodySHA256 query parameter must fail.
    url_no_hash = "https://deadhook.example.com/wh/twilio"
    sig_no_hash = _sign_twilio(secret, url_no_hash)
    assert (
        verify_twilio_signature(
            secret,
            url_no_hash,
            orig_body,
            {"content-type": "application/json", "x-twilio-signature": sig_no_hash},
        )
        is False
    )


# ---------------------------------------------------------------------------
# P0-3: Chosen-ciphertext decryption oracle via encrypt_payload()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_3_ingest_does_not_act_as_decryption_oracle(client, setup_test_db, monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", True)

    # Create victim secret ciphertext and an attacker endpoint.
    async with TestSessionLocal() as session:
        victim = User(
            id="usr_victim_p03",
            email="victim-p03@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            email_verified=True,
        )
        victim.totp_secret = "JBSWY3DPEHPK3PXP"
        attacker = User(
            id="usr_attacker_p03",
            email="attacker-p03@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            email_verified=True,
        )
        session.add_all([victim, attacker])
        await session.flush()

        ep = Endpoint(
            user_id=attacker.id,
            name="Attacker EP",
            slug="attacker-p03-ep",
            target_url="https://attacker.example.com/collect",
            secret_token="sec_attacker_p03_token",
            is_active=True,
        )
        session.add(ep)
        await session.commit()
        victim_blob = victim.totp_secret_encrypted
        assert victim_blob is not None

    # Also test a legacy (unbound) ciphertext blob.
    legacy_blob = encrypt_payload(b"legacy_secret_value")

    for leaked_blob in (victim_blob, legacy_blob):
        resp = await client.post(
            "/wh/sec_attacker_p03_token",
            content=leaked_blob,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert resp.status_code == 202
        event_id = resp.json()["event_id"]

        captured_bodies = []

        async def mock_send(request, **kwargs):
            captured_bodies.append(request.content)
            return http_response(200, content=b"ok")

        with patch("httpx.AsyncClient.send", side_effect=mock_send):
            async with TestSessionLocal() as session:
                ok, err = await dispatch_event(session, event_id)
                assert ok is True, err

        assert len(captured_bodies) >= 1
        # Must deliver the exact posted bytes, never the decrypted victim secret.
        for body in captured_bodies:
            assert body == leaked_blob
            assert b"JBSWY3DPEHPK3PXP" not in body
            assert b"legacy_secret_value" not in body


# ---------------------------------------------------------------------------
# P0-4: Pre-account-takeover via unverified OAuth link / incomplete reclaim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p0_4_unverified_user_blocked_from_oauth_link_and_api_keys(
    auth_client, monkeypatch
):
    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", True)
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret")

    link_resp = await auth_client.post("/auth/oauth/github/link", follow_redirects=False)
    assert link_resp.status_code == 403

    key_resp = await auth_client.post("/api/keys", json={"name": "squatter-key"})
    assert key_resp.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("reclaim_method", ["oauth", "password_reset", "otp"])
async def test_p0_4_reclaim_unverified_account_purges_oauth_and_apikeys(
    client, setup_test_db, monkeypatch, reclaim_method
):
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret")

    _, key_hash, key_prefix = generate_api_key()
    email = f"victim-{reclaim_method}@example.com"
    uid = f"usr_sq_{reclaim_method}"

    async with TestSessionLocal() as session:
        squatter = User(
            id=uid,
            email=email,
            hashed_password=hash_password("SquatterPass123!"),
            email_verified=False,
            is_active=True,
            session_version=1,
        )
        session.add(squatter)
        await session.flush()
        session.add(
            ApiKey(
                id=f"key_sq_{reclaim_method}",
                user_id=uid,
                name="Squatter Key",
                key_hash=key_hash,
                key_prefix=key_prefix,
                is_active=True,
            )
        )
        session.add(
            OAuthAccount(
                id=f"oa_sq_{reclaim_method}",
                user_id=uid,
                provider="github",
                provider_user_id=f"gh_attacker_{reclaim_method}",
                provider_email="attacker@evil.test",
            )
        )
        reset_token = await create_email_action_token(
            session, user_id=uid, email=email, purpose="password_reset", ttl_minutes=30
        )
        otp_code = await create_email_otp(
            session, user_id=uid, email=email, purpose="login"
        )
        await session.commit()

    if reclaim_method == "oauth":
        async def fake_exchange(code, redirect_uri):
            return {
                "provider": "github",
                "provider_user_id": "gh_real_owner",
                "email": email,
                "name": "Real Owner",
            }

        monkeypatch.setattr("app.routers.auth.exchange_github_code", fake_exchange)
        nonce = "n" * 32
        state = create_oauth_state("github", redirect_to="/dashboard", nonce=nonce)
        client.cookies.set("deadhook_oauth_nonce", nonce)
        resp = await client.get(
            f"/auth/oauth/github/callback?code=abc&state={state}",
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert resp.headers["location"] == "/dashboard"
    elif reclaim_method == "password_reset":
        resp = await client.post(
            "/auth/password-reset/confirm",
            json={"token": reset_token, "new_password": "OwnerNewPassword123!"},
        )
        assert resp.status_code == 200
    else:
        resp = await client.post(
            "/auth/otp/verify",
            json={"email": email, "code": otp_code},
        )
        assert resp.status_code == 200

    async with TestSessionLocal() as session:
        user = await session.get(User, uid)
        assert user is not None
        assert user.email_verified is True
        assert user.session_version >= 2

        sq_key = await session.get(ApiKey, f"key_sq_{reclaim_method}")
        assert sq_key is not None and sq_key.is_active is False

        attacker_oa = await session.get(OAuthAccount, f"oa_sq_{reclaim_method}")
        assert attacker_oa is None, "Pre-existing squatter OAuthAccount must be deleted on reclaim"

        if reclaim_method in ("oauth", "otp"):
            assert user.hashed_password is None
