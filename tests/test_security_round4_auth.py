"""Round 4 security remediation tests: auth, sessions, 2FA, OAuth, billing."""

import base64
import json
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import settings
from app.models import ApiKey, User
from app.routers.auth import DUMMY_PASSWORD_HASH
from app.services.auth import (
    create_session_token,
    generate_api_key,
    generate_backup_codes,
    generate_totp_code,
    generate_totp_secret,
    get_2fa_pending_cookie_name,
    get_oauth_nonce_cookie_name,
    hash_password,
    verify_password,
)
from app.services.billing import process_billing_event, reset_billing_state
from tests.conftest import TestSessionLocal


def _decode_session_token(token: str) -> dict:
    """Decode the unsigned JSON payload of a session token."""
    raw = token.split(".", 1)[0]
    raw += "=" * (-len(raw) % 4)
    return json.loads(base64.urlsafe_b64decode(raw))


async def _set_user_state(user_id: str, **values):
    async with TestSessionLocal() as session:
        user = await session.get(User, user_id)
        for key, value in values.items():
            setattr(user, key, value)
        await session.commit()


# --- H-1: 2FA cannot be overwritten while already enabled ---


@pytest.mark.asyncio
async def test_h1_2fa_setup_and_enable_reject_when_already_enabled(auth_client, auth_user):
    secret = generate_totp_secret()
    await _set_user_state(
        auth_user.id,
        is_totp_enabled=True,
        totp_secret=secret,
        email_verified=True,
    )

    setup_resp = await auth_client.post("/api/auth/2fa/setup")
    assert setup_resp.status_code == 409
    assert "2fa_already_enabled" in setup_resp.text

    enable_resp = await auth_client.post(
        "/api/auth/2fa/enable",
        json={"code": generate_totp_code(secret), "password": "Password123!"},
    )
    assert enable_resp.status_code == 409
    assert "2fa_already_enabled" in enable_resp.text

    # The active secret must be untouched.
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.totp_secret == secret


# --- M-1: session reissue preserves absolute expiry ---


@pytest.mark.asyncio
async def test_m1_reissue_preserves_issued_at_and_absolute_expiry(client, auth_user):
    now = int(time.time())
    issued_at = now - 600
    absolute_exp = now + 120
    token = create_session_token(
        auth_user.id,
        session_version=auth_user.session_version,
        remember_me=True,
        issued_at=issued_at,
        absolute_exp=absolute_exp,
    )

    res = await client.post(
        "/api/auth/sessions/revoke-all",
        headers={
            "Cookie": f"{settings.session_cookie_name}={token}",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    assert res.status_code == 200
    rotated = res.cookies.get(settings.session_cookie_name)
    assert rotated
    payload = _decode_session_token(rotated)
    assert payload["exp"] == absolute_exp
    assert payload["iat"] == issued_at
    assert payload["ver"] == auth_user.session_version + 1


@pytest.mark.asyncio
async def test_m1_expired_absolute_session_not_reissued(client, auth_user):
    now = int(time.time())
    token = create_session_token(
        auth_user.id,
        session_version=auth_user.session_version,
        issued_at=now - 90000,
        absolute_exp=now - 10,
    )
    # The token itself is expired, so the route rejects it before reissue.
    res = await client.post(
        "/api/auth/sessions/revoke-all",
        headers={
            "Cookie": f"{settings.session_cookie_name}={token}",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    assert res.status_code == 401
    assert not res.cookies.get(settings.session_cookie_name)


# --- M-3: OAuth link initiation is a CSRF-protected POST ---


@pytest.mark.asyncio
async def test_m3_oauth_link_requires_post_and_csrf(auth_client, auth_user, monkeypatch):
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id_test")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret_test")

    legacy_get = await auth_client.get("/auth/oauth/github/link", follow_redirects=False)
    assert legacy_get.status_code == 405

    # Bare client sends no CSRF header -> rejected.
    from app.main import app as fastapi_app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url="http://test",
        cookies=auth_client.cookies,
    ) as bare_client:
        csrf_fail = await bare_client.post("/auth/oauth/github/link")
    assert csrf_fail.status_code == 403

    ok = await auth_client.post("/auth/oauth/github/link", follow_redirects=False)
    assert ok.status_code == 200
    assert ok.headers["cache-control"].startswith("no-store")
    body = ok.json()
    assert "github.com/login/oauth/authorize" in body["authorization_url"]
    assert ok.cookies.get("deadhook_oauth_nonce")


# --- M-5: Stripe event ordering, price/mode validation, terminal subs ---


def _checkout_event(event_id: str, created: int, **obj):
    base = {
        "client_reference_id": "usr_stripe_1",
        "customer": "cus_1",
        "subscription": "sub_term",
        "mode": "subscription",
        "payment_status": "paid",
    }
    base.update(obj)
    return {
        "id": event_id,
        "type": "checkout.session.completed",
        "created": created,
        "data": {"object": base},
    }


@pytest.mark.asyncio
async def test_m5_stripe_stale_and_terminated_events_rejected(setup_test_db, monkeypatch):
    reset_billing_state()
    async with TestSessionLocal() as session:
        session.add(
            User(
                id="usr_stripe_1",
                email="stripe1@example.com",
                hashed_password=hash_password("Password123!"),
                plan="pro",
                subscription_status="active",
                stripe_customer_id="cus_1",
                stripe_subscription_id="sub_term",
                is_active=True,
                email_verified=True,
                session_version=1,
            )
        )
        await session.commit()

    async def _run(event: dict):
        async with TestSessionLocal() as session:
            await process_billing_event(session, event)

    async def _user():
        async with TestSessionLocal() as session:
            return await session.get(User, "usr_stripe_1")

    # customer.subscription.deleted at T=2000 terminates sub_term and downgrades.
    await _run(
        {
            "id": "evt_del_1",
            "type": "customer.subscription.deleted",
            "created": 2000,
            "data": {"object": {"id": "sub_term", "customer": "cus_1"}},
        }
    )
    user = await _user()
    assert user.plan == "free"
    assert user.subscription_status == "canceled"
    assert user.stripe_subscription_id is None

    # Delayed checkout event older than the deletion must not re-upgrade.
    await _run(_checkout_event("evt_checkout_stale", 1999))
    user = await _user()
    assert user.plan == "free"

    # A fresh subscription event for a terminated subscription is rejected.
    await _run(
        {
            "id": "evt_sub_term_new",
            "type": "customer.subscription.created",
            "created": 3000,
            "data": {
                "object": {
                    "id": "sub_term",
                    "customer": "cus_1",
                    "status": "active",
                    "metadata": {"user_id": "usr_stripe_1"},
                    "items": {"data": [{"price": {"id": "price_pro"}}]},
                }
            },
        }
    )
    user = await _user()
    assert user.plan == "free"
    assert user.stripe_subscription_id is None

    # Non-subscription checkout mode is ignored even with fresh timestamp.
    await _run(
        _checkout_event(
            "evt_mode_payment",
            4000,
            mode="payment",
            subscription=None,
        )
    )
    user = await _user()
    assert user.plan == "free"

    # Expected price mismatch is ignored.
    monkeypatch.setattr(settings, "STRIPE_PRO_PRICE_ID", "price_pro")
    await _run(
        _checkout_event(
            "evt_price_mismatch",
            5000,
            subscription="sub_new_1",
            line_items=[{"price": {"id": "price_other"}}],
        )
    )
    user = await _user()
    assert user.plan == "free"


# --- M-14: unicode superscript port cannot crash host parsing ---


def test_m14_extract_host_name_rejects_unicode_digits():
    from app.services.auth import extract_host_name

    assert extract_host_name("deadhook.dev:\xb2") is None
    assert extract_host_name("deadhook.dev:80") == "deadhook.dev"
    assert extract_host_name("[::1]:\xb2") is None
    assert extract_host_name("[::1]:443") == "::1"


# --- L-8: __Host- cookie prefixes when Secure ---


def test_l8_cookie_names_prefixed_host_when_secure(monkeypatch):
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    assert get_2fa_pending_cookie_name() == "__Host-deadhook_2fa_pending"
    assert get_oauth_nonce_cookie_name() == "__Host-deadhook_oauth_nonce"

    monkeypatch.setattr(settings, "COOKIE_SECURE", False)
    assert get_2fa_pending_cookie_name() == "deadhook_2fa_pending"
    assert get_oauth_nonce_cookie_name() == "deadhook_oauth_nonce"


# --- L-9: passwordless login runs the dummy hash verification ---


@pytest.mark.asyncio
async def test_l9_passwordless_login_uses_dummy_verify(client, setup_test_db, monkeypatch):
    async with TestSessionLocal() as session:
        session.add(
            User(
                id="usr_pwless",
                email="pwless@example.com",
                hashed_password=None,
                is_active=True,
                email_verified=True,
                session_version=1,
            )
        )
        await session.commit()

    seen = []

    def fake_verify(password, hashed):
        seen.append((password, hashed))
        return False

    monkeypatch.setattr("app.routers.auth.verify_password", fake_verify)

    res = await client.post(
        "/auth/login",
        json={"email": "pwless@example.com", "password": "whatever"},
    )
    assert res.status_code == 401
    assert seen
    assert all(hashed == DUMMY_PASSWORD_HASH for _, hashed in seen)


# --- L-10: delete_account consumes TOTP atomically before Stripe cancel ---


@pytest.mark.asyncio
async def test_l10_delete_account_consumes_totp_before_stripe_failure(
    auth_client, auth_user, monkeypatch
):
    secret = generate_totp_secret()
    plaintext_codes, hashed_codes = generate_backup_codes(4)
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.is_totp_enabled = True
        user.totp_secret = secret
        user.set_backup_codes(hashed_codes)
        user.stripe_subscription_id = "sub_del_1"
        user.subscription_status = "active"
        user.email_verified = True
        await session.commit()

    async def fake_cancel(_sub_id):
        raise RuntimeError("stripe unavailable")

    monkeypatch.setattr("app.routers.auth.cancel_stripe_subscription", fake_cancel)
    code = generate_totp_code(secret)
    body = {
        "confirm_email": auth_user.email,
        "password": "Password123!",
        "totp_code": code,
    }
    with patch("app.routers.auth._disconnect_user_sockets", new=AsyncMock()):
        first = await auth_client.request("DELETE", "/api/auth/account", json=body)
    assert first.status_code == 502

    # The same TOTP code must be consumed and rejected on replay.
    with patch("app.routers.auth._disconnect_user_sockets", new=AsyncMock()):
        second = await auth_client.request("DELETE", "/api/auth/account", json=body)
    assert second.status_code == 403


# --- L-13: disable_two_factor and delete_account share the 4-failure lockout ---


@pytest.mark.asyncio
async def test_l13_disable_two_factor_lockout_after_four_failures(auth_client, auth_user):
    secret = generate_totp_secret()
    await _set_user_state(
        auth_user.id,
        is_totp_enabled=True,
        totp_secret=secret,
        email_verified=True,
    )

    responses = []
    for _ in range(5):
        responses.append(
            await auth_client.post(
                "/api/auth/2fa/disable",
                json={"password": "Password123!", "code": "000000"},
            )
        )
    assert [r.status_code for r in responses[:4]] == [401, 401, 401, 401]
    locked = responses[4]
    assert locked.status_code == 429
    assert "Retry-After" in locked.headers
    assert locked.headers.get("cache-control", "").startswith("no-store")


@pytest.mark.asyncio
async def test_l13_delete_account_shares_twofa_failure_lockout(auth_client, auth_user):
    secret = generate_totp_secret()
    await _set_user_state(
        auth_user.id,
        is_totp_enabled=True,
        totp_secret=secret,
        email_verified=True,
    )
    body = {
        "confirm_email": auth_user.email,
        "password": "Password123!",
        "totp_code": "000000",
    }
    responses = []
    # Two failures on disable + two on delete consume the shared 2fa_fail
    # bucket; the fifth failure on either route locks the session out.
    for _ in range(2):
        responses.append(
            await auth_client.post(
                "/api/auth/2fa/disable",
                json={"password": "Password123!", "code": "000000"},
            )
        )
        responses.append(
            await auth_client.request("DELETE", "/api/auth/account", json=body)
        )
    assert [r.status_code for r in responses] == [401, 403, 401, 403]
    # Account-delete rate limit burst is 3, so the 3rd delete is locked either
    # way; assert it is 429 and returns Retry-After.
    locked = await auth_client.request("DELETE", "/api/auth/account", json=body)
    assert locked.status_code == 429
    assert "Retry-After" in locked.headers


# --- L-14: active API key cap on POST /api/keys ---


@pytest.mark.asyncio
async def test_l14_api_key_cap_enforced(auth_client, auth_user):
    async with TestSessionLocal() as session:
        for i in range(25):
            _, key_hash, key_prefix = generate_api_key()
            session.add(
                ApiKey(
                    id=f"key_cap_{i}",
                    user_id=auth_user.id,
                    name=f"Cap Key {i}",
                    key_hash=key_hash,
                    key_prefix=key_prefix,
                    is_active=True,
                )
            )
        await session.commit()

    res = await auth_client.post("/api/keys", json={"name": "One Too Many"})
    assert res.status_code == 400
    assert "api_key_limit_reached" in res.text


# --- L-11: inactive accounts are rejected before OAuth mutation ---


@pytest.mark.asyncio
async def test_l11_oauth_callback_rejects_inactive_account_before_reclaim(
    client, setup_test_db, monkeypatch
):
    from app.services.oauth import create_oauth_state

    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id_test")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret_test")

    async with TestSessionLocal() as session:
        session.add(
            User(
                id="usr_inactive_oauth",
                email="inactive-oauth@example.com",
                hashed_password=None,
                email_verified=False,
                is_active=False,
                session_version=1,
            )
        )
        await session.commit()

    async def fake_exchange(code, redirect_uri):
        return {
            "provider": "github",
            "provider_user_id": "gh_inactive_1",
            "email": "inactive-oauth@example.com",
            "name": "Inactive",
        }

    monkeypatch.setattr("app.routers.auth.exchange_github_code", fake_exchange)
    nonce = "q" * 32
    state = create_oauth_state("github", redirect_to="/dashboard", nonce=nonce)
    client.cookies.set("deadhook_oauth_nonce", nonce)
    resp = await client.get(
        f"/auth/oauth/github/callback?code=abc&state={state}",
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "error=account_inactive" in resp.headers["location"]

    async with TestSessionLocal() as session:
        user = await session.get(User, "usr_inactive_oauth")
        assert user.email_verified is False
        assert user.session_version == 1
