"""Tests for session hardening: browser-session defaults, idle timeouts, __Host- prefix, and bulk revocation."""

import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import settings
from app.models import User
from app.routers.auth import auth_limiter
from app.services.audit import AuditEventType
from app.services.auth import (
    create_2fa_pending_token,
    create_session_token,
    generate_totp_code,
    generate_totp_secret,
    hash_password,
    verify_2fa_pending_token,
    verify_session_token,
)
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_login_defaults_to_browser_session_cookie_and_honors_remember_me(
    client, auth_user
):
    """Default login omits Max-Age; remember_me=True persists up to SESSION_EXPIRY_SECONDS."""
    await auth_limiter.clear()

    res_default = await client.post(
        "/auth/login",
        json={"email": auth_user.email, "password": "Password123!"},
    )
    assert res_default.status_code == 200
    cookie_header_default = next(
        h
        for h in res_default.headers.get_list("set-cookie")
        if f"{settings.session_cookie_name}=" in h
    )
    assert "HttpOnly" in cookie_header_default
    assert "SameSite=lax" in cookie_header_default
    assert "Max-Age=" not in cookie_header_default

    payload_default = verify_session_token(
        res_default.cookies.get(settings.session_cookie_name)
    )
    assert payload_default is not None
    assert payload_default["rem"] is False
    assert payload_default["exp"] - payload_default["iat"] == settings.SESSION_EXPIRY_SECONDS
    assert settings.SESSION_EXPIRY_SECONDS == 86400

    res_remember = await client.post(
        "/auth/login",
        json={
            "email": auth_user.email,
            "password": "Password123!",
            "remember_me": True,
        },
    )
    assert res_remember.status_code == 200
    cookie_header_remember = next(
        h
        for h in res_remember.headers.get_list("set-cookie")
        if f"{settings.session_cookie_name}=" in h
    )
    assert f"Max-Age={settings.SESSION_EXPIRY_SECONDS}" in cookie_header_remember
    payload_remember = verify_session_token(
        res_remember.cookies.get(settings.session_cookie_name)
    )
    assert payload_remember is not None
    assert payload_remember["rem"] is True


@pytest.mark.asyncio
async def test_2fa_preserves_remember_me_and_pending_tuple_contract(client):
    """Pending 2FA token carries remember_me without breaking verify_2fa_pending_token."""
    await auth_limiter.clear()
    secret = generate_totp_secret()
    async with TestSessionLocal() as session:
        user = User(
            id="usr_2fa_rem",
            email="2fa_rem@example.com",
            email_verified=True,
            hashed_password=hash_password("Password123!"),
            is_active=True,
            is_totp_enabled=True,
            totp_secret=secret,
            session_version=3,
        )
        session.add(user)
        await session.commit()

    raw_pending = create_2fa_pending_token(
        "usr_2fa_rem", session_version=3, remember_me=True
    )
    assert verify_2fa_pending_token(raw_pending) == ("usr_2fa_rem", 3)

    login_res = await client.post(
        "/auth/login",
        json={
            "email": "2fa_rem@example.com",
            "password": "Password123!",
            "remember_me": True,
        },
    )
    assert login_res.status_code == 200
    assert login_res.json()["requires_2fa"] is True
    pending_cookie = login_res.cookies.get("deadhook_2fa_pending")
    assert pending_cookie

    code = generate_totp_code(secret)
    verify_res = await client.post(
        "/auth/2fa",
        json={"code": code},
        headers={
            "Cookie": f"deadhook_2fa_pending={pending_cookie}",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    assert verify_res.status_code == 200
    cookie_header = next(
        h
        for h in verify_res.headers.get_list("set-cookie")
        if f"{settings.session_cookie_name}=" in h
    )
    assert f"Max-Age={settings.SESSION_EXPIRY_SECONDS}" in cookie_header


@pytest.mark.asyncio
async def test_idle_timeout_expires_and_sliding_refresh_excludes_telemetry(
    client, auth_user, monkeypatch
):
    """Expired idle tokens fail; active requests slide idle without touching abs exp; telemetry does not slide."""
    expired_idle_token = create_session_token(
        auth_user.id,
        expiry_seconds=3600,
        idle_seconds=1,
        session_version=auth_user.session_version,
    )
    # Wait >1s? Avoid sleep: create a token already past idle by monkeypatching time.
    now = int(time.time())
    past_idle_token = create_session_token(
        auth_user.id,
        expiry_seconds=86400,
        session_version=auth_user.session_version,
        issued_at=now - 5000,
        absolute_exp=now + 80000,
        idle_seconds=10,
    )
    monkeypatch.setattr("app.services.auth.time.time", lambda: now + 20)
    assert verify_session_token(past_idle_token) is None

    monkeypatch.undo()
    assert verify_session_token(expired_idle_token) is not None

    # Create a token eligible for sliding refresh (within refresh threshold).
    monkeypatch.setattr(settings, "SESSION_IDLE_TIMEOUT_SECONDS", 1000)
    monkeypatch.setattr(settings, "SESSION_SLIDING_REFRESH_INTERVAL_SECONDS", 200)
    near_refresh_token = create_session_token(
        auth_user.id,
        session_version=auth_user.session_version,
        remember_me=True,
        issued_at=now - 1000,
        absolute_exp=now + 5000,
        idle_seconds=600,  # 1000 - 600 = 400 >= 200 -> refresh eligible
    )
    orig_payload = verify_session_token(near_refresh_token)
    assert orig_payload is not None

    # Telemetry background poll must NOT refresh idle cookie.
    telem_res = await client.get(
        "/api/endpoints/telemetry",
        headers={"Cookie": f"{settings.session_cookie_name}={near_refresh_token}"},
    )
    assert telem_res.status_code == 200
    assert not any(
        f"{settings.session_cookie_name}=" in h
        for h in telem_res.headers.get_list("set-cookie")
    )

    # Interactive API request DOES refresh idle while preserving iat and exp.
    me_res = await client.get(
        "/auth/me",
        headers={"Cookie": f"{settings.session_cookie_name}={near_refresh_token}"},
    )
    assert me_res.status_code == 200
    refreshed_cookie = me_res.cookies.get(settings.session_cookie_name)
    assert refreshed_cookie
    refreshed_payload = verify_session_token(refreshed_cookie)
    assert refreshed_payload is not None
    assert refreshed_payload["iat"] == orig_payload["iat"]
    assert refreshed_payload["exp"] == orig_payload["exp"]
    assert refreshed_payload["jti"] == orig_payload["jti"]
    assert refreshed_payload["rem"] is True
    assert refreshed_payload["idle"] > orig_payload["idle"]


@pytest.mark.asyncio
async def test_host_prefix_enforced_and_unprefixed_rejected_when_secure(
    client, auth_user, monkeypatch
):
    """When cookie_secure=True, __Host-deadhook_session is used and legacy unprefixed cookies are rejected."""
    await auth_limiter.clear()
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    assert settings.session_cookie_name == "__Host-deadhook_session"

    legacy_token = create_session_token(
        auth_user.id, session_version=auth_user.session_version
    )
    # Sending only unprefixed deadhook_session must fail in HTTPS mode.
    rejected = await client.get(
        "/auth/me",
        headers={"Cookie": f"deadhook_session={legacy_token}"},
    )
    assert rejected.status_code == 401

    accepted = await client.get(
        "/auth/me",
        headers={"Cookie": f"__Host-deadhook_session={legacy_token}"},
    )
    assert accepted.status_code == 200

    login_res = await client.post(
        "/auth/login",
        json={"email": auth_user.email, "password": "Password123!"},
    )
    assert login_res.status_code == 200
    set_cookies = login_res.headers.get_list("set-cookie")
    assert any("__Host-deadhook_session=" in h and "Secure" in h for h in set_cookies)
    assert any("deadhook_session=\"\";" in h or "deadhook_session=;" in h for h in set_cookies)


@pytest.mark.asyncio
async def test_revoke_other_sessions_rotates_caller_and_invalidates_stolen_cookie(
    client, auth_user
):
    """POST /api/auth/sessions/revoke-all revokes all old cookies, disconnects WS, and logs audit."""
    await auth_limiter.clear()

    stolen_token = create_session_token(
        auth_user.id,
        session_version=auth_user.session_version,
        remember_me=True,
    )
    caller_token = create_session_token(
        auth_user.id,
        session_version=auth_user.session_version,
        remember_me=True,
    )

    # Missing CSRF fails with 403 (conftest `client` injects X-Requested-With).
    from app.main import app as fastapi_app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url="http://test",
    ) as bare_client:
        csrf_fail = await bare_client.post(
            "/api/auth/sessions/revoke-all",
            headers={"Cookie": f"{settings.session_cookie_name}={caller_token}"},
        )
    assert csrf_fail.status_code == 403

    with (
        patch("app.routers.auth._disconnect_user_sockets", new=AsyncMock()) as mock_ws,
        patch("app.routers.auth.record_audit_event") as mock_audit,
    ):
        res = await client.post(
            "/api/auth/sessions/revoke-all",
            headers={
                "Cookie": f"{settings.session_cookie_name}={caller_token}",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
    assert res.status_code == 200
    mock_ws.assert_awaited_once_with(auth_user.id)
    assert any(
        c.kwargs.get("event_type") == AuditEventType.SESSIONS_REVOKED
        for c in mock_audit.call_args_list
    )

    # Stolen cookie (old session_version) is rejected immediately.
    stolen_check = await client.get(
        "/auth/me",
        headers={"Cookie": f"{settings.session_cookie_name}={stolen_token}"},
    )
    assert stolen_check.status_code == 401

    # Caller's newly rotated cookie still works.
    new_caller_cookie = res.cookies.get(settings.session_cookie_name)
    assert new_caller_cookie
    caller_check = await client.get(
        "/auth/me",
        headers={"Cookie": f"{settings.session_cookie_name}={new_caller_cookie}"},
    )
    assert caller_check.status_code == 200


@pytest.mark.asyncio
async def test_session_ui_controls_rendered(client, auth_client):
    """Login page shows unchecked remember_me and endpoints security shows revoke-other-sessions."""
    login_html = (await client.get("/login")).text
    assert 'id="remember-me"' in login_html
    assert 'name="remember_me"' in login_html

    endpoints_html = (await auth_client.get("/endpoints-ui")).text
    assert 'data-action="revoke-other-sessions"' in endpoints_html
