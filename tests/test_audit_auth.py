"""Security audit tests for authentication, OAuth, 2FA, CSRF, and client IP resolution."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from starlette.datastructures import Headers
from starlette.requests import Request

from app.config import settings
from app.main import app
from app.models import ApiKey, EmailOtp, Endpoint, OAuthAccount, User
from app.services.auth import (
    create_2fa_pending_token,
    create_email_action_token,
    create_email_otp,
    create_session_token,
    generate_api_key,
    generate_backup_codes,
    generate_totp_code,
    generate_totp_secret,
    hash_password,
    validate_csrf_request,
    verify_email_otp,
)
from app.services.client_ip import get_client_ip
from app.services.oauth import (
    create_oauth_state,
    exchange_github_code,
    exchange_google_code,
    sanitize_redirect_path,
)
from tests.conftest import TestSessionLocal


def _make_request(
    *,
    headers: list[tuple[str, str]] | None = None,
    client_host: str = "127.0.0.1",
) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/test",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or [])],
        "client": (client_host, 12345),
        "scheme": "http",
        "server": ("test", 80),
    }
    return Request(scope)


# --- AUD-02: OAuth redirect sanitization ---

@pytest.mark.parametrize(
    "bad_target",
    [
        "/\t/evil.com",
        "/\n/evil.com",
        "/\r/evil.com",
        "/dashboard\x00/evil",
        "/dashboard\x7f",
        "/\\evil.com",
        "\\evil.com",
        "//evil.com",
        "///evil.com",
        "/\\/evil.com",
        "http://evil.com",
        "https://evil.com/path",
        "javascript:alert(1)",
        "",
        None,
    ],
)
def test_aud02_sanitize_redirect_path_rejects_control_chars_and_external(bad_target):
    assert sanitize_redirect_path(bad_target) == "/dashboard"


def test_aud02_sanitize_redirect_path_allows_valid_relative():
    assert sanitize_redirect_path("/dashboard?tab=events#top") == "/dashboard?tab=events#top"
    assert sanitize_redirect_path("/endpoints/ep_123") == "/endpoints/ep_123"
    # Accepted paths are always re-anchored to exactly one leading slash.
    for target in ("/dashboard", "/endpoints/ep_123?x=1", "/billing#plan"):
        out = sanitize_redirect_path(target)
        assert out == target
        assert out.startswith("/") and not out.startswith("//")


# --- AUD-11: Concurrent OTP verify, inactive user, password reset invalidation ---

@pytest.mark.asyncio
async def test_aud11_concurrent_otp_verify_single_success(setup_test_db):
    async with TestSessionLocal() as session:
        user = User(
            email="concurrent-otp@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            email_verified=False,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        code = await create_email_otp(session, email=user.email, user_id=user.id, purpose="login")

    async def _attempt():
        async with TestSessionLocal() as s:
            ok, u, _ = await verify_email_otp(s, email="concurrent-otp@example.com", code=code, purpose="login")
            return ok, u.id if u else None

    results = await asyncio.gather(*[_attempt() for _ in range(5)])
    successes = [r for r in results if r[0]]
    assert len(successes) == 1


@pytest.mark.asyncio
async def test_aud11_inactive_user_cannot_otp_login(client, setup_test_db):
    async with TestSessionLocal() as session:
        user = User(
            email="inactive-otp@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=False,
            email_verified=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        code = await create_email_otp(session, email=user.email, user_id=user.id, purpose="login")

    resp = await client.post(
        "/auth/otp/verify",
        json={"email": "inactive-otp@example.com", "code": code},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_aud11_login_otp_invalidated_after_password_reset(client, setup_test_db):
    async with TestSessionLocal() as session:
        user = User(
            email="reset-otp@example.com",
            hashed_password=hash_password("OldPassword123!"),
            is_active=True,
            email_verified=False,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        login_code = await create_email_otp(session, email=user.email, user_id=user.id, purpose="login")
        reset_token = await create_email_action_token(
            session, user_id=user.id, email=user.email, purpose="password_reset", ttl_minutes=30
        )

    confirm = await client.post(
        "/auth/password-reset/confirm",
        json={"token": reset_token, "new_password": "NewPassword123!"},
    )
    assert confirm.status_code == 200

    otp_resp = await client.post(
        "/auth/otp/verify",
        json={"email": "reset-otp@example.com", "code": login_code},
    )
    assert otp_resp.status_code == 401


# --- AUD-12: Concurrent TOTP replay, backup code replay, 2FA cookie reissue ---

@pytest.mark.asyncio
async def test_aud12_concurrent_totp_replay_single_success(setup_test_db):
    secret = generate_totp_secret()
    async with TestSessionLocal() as session:
        user = User(
            id="usr_totp_race",
            email="totp-race@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            is_totp_enabled=True,
            session_version=1,
        )
        user.totp_secret = secret
        session.add(user)
        await session.commit()

    code = generate_totp_code(secret)
    pending = create_2fa_pending_token("usr_totp_race", session_version=1)

    async def _post_2fa():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={"deadhook_2fa_pending": pending},
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as c:
            return await c.post("/auth/2fa", json={"code": code})

    responses = await asyncio.gather(*[_post_2fa() for _ in range(4)])
    assert sum(1 for r in responses if r.status_code == 200) == 1
    assert sum(1 for r in responses if r.status_code == 401) == 3


@pytest.mark.asyncio
async def test_aud12_concurrent_backup_code_single_success(setup_test_db):
    secret = generate_totp_secret()
    plaintext_codes, hashed_codes = generate_backup_codes(4)
    async with TestSessionLocal() as session:
        user = User(
            id="usr_backup_race",
            email="backup-race@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            is_totp_enabled=True,
            session_version=1,
        )
        user.totp_secret = secret
        user.set_backup_codes(hashed_codes)
        session.add(user)
        await session.commit()

    pending = create_2fa_pending_token("usr_backup_race", session_version=1)

    async def _post_backup():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={"deadhook_2fa_pending": pending},
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as c:
            return await c.post("/auth/2fa", json={"code": plaintext_codes[0]})

    responses = await asyncio.gather(*[_post_backup() for _ in range(4)])
    assert sum(1 for r in responses if r.status_code == 200) == 1
    assert sum(1 for r in responses if r.status_code == 401) == 3


@pytest.mark.asyncio
async def test_aud12_enable_and_disable_2fa_reissue_session_cookie(auth_client, auth_user):
    setup_resp = await auth_client.post("/api/auth/2fa/setup")
    assert setup_resp.status_code == 200
    secret = setup_resp.json()["secret"]
    code = generate_totp_code(secret)

    enable_resp = await auth_client.post(
        "/api/auth/2fa/enable",
        json={"code": code, "password": "Password123!"},
    )
    assert enable_resp.status_code == 200
    assert settings.SESSION_COOKIE_NAME in enable_resp.cookies

    # Session remains valid immediately after enable
    me_resp = await auth_client.get("/auth/me")
    assert me_resp.status_code == 200

    # Disable using a backup code or next step; use backup code from setup
    backup_code = setup_resp.json()["backup_codes"][0]
    disable_resp = await auth_client.post(
        "/api/auth/2fa/disable",
        json={"password": "Password123!", "code": backup_code},
    )
    assert disable_resp.status_code == 200
    assert settings.SESSION_COOKIE_NAME in disable_resp.cookies

    me_after_disable = await auth_client.get("/auth/me")
    assert me_after_disable.status_code == 200


# --- AUD-13: 2FA enable rate-limiting & pending check before password ---

@pytest.mark.asyncio
async def test_aud13_2fa_enable_checks_pending_before_password(auth_client):
    resp = await auth_client.post(
        "/api/auth/2fa/enable",
        json={"code": "123456", "password": "WrongPassword!"},
    )
    assert resp.status_code == 400
    assert "No pending two-factor setup" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_aud13_2fa_enable_rate_limited(auth_client):
    for i in range(5):
        r = await auth_client.post(
            "/api/auth/2fa/enable",
            json={"code": "123456", "password": "Password123!"},
        )
        assert r.status_code == 400

    limited = await auth_client.post(
        "/api/auth/2fa/enable",
        json={"code": "123456", "password": "Password123!"},
    )
    assert limited.status_code == 429


# --- AUD-14: Unverified squatter OAuth takeover & verified refusal ---

@pytest.mark.asyncio
async def test_aud14_oauth_reclaims_unverified_squatter_and_refuses_verified(client, monkeypatch, setup_test_db):
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret")

    _, key_hash, key_prefix = generate_api_key()
    async with TestSessionLocal() as session:
        squatter = User(
            id="usr_squatter",
            email="victim@example.com",
            hashed_password=hash_password("SquatterPass123!"),
            email_verified=False,
            is_active=True,
            session_version=1,
        )
        session.add(squatter)
        await session.flush()
        session.add(
            ApiKey(
                id="key_squatter",
                user_id=squatter.id,
                name="Squatter Key",
                key_hash=key_hash,
                key_prefix=key_prefix,
                is_active=True,
            )
        )
        session.add(
            Endpoint(
                id="ep_squatter",
                user_id=squatter.id,
                name="Kept Endpoint",
                slug="kept-ep",
                target_url="https://example.com/hook",
                secret_token="sec_1234567890",
                signing_secret="sig_" + "a" * 32,
            )
        )
        verified_user = User(
            id="usr_verified_local",
            email="verified-local@example.com",
            hashed_password=hash_password("OwnerPass123!"),
            email_verified=True,
            is_active=True,
            session_version=1,
        )
        session.add(verified_user)
        await session.commit()

    async def fake_exchange_victim(code, redirect_uri):
        return {
            "provider": "github",
            "provider_user_id": "gh_999",
            "email": "victim@example.com",
            "name": "Real Owner",
        }

    monkeypatch.setattr("app.routers.auth.exchange_github_code", fake_exchange_victim)
    nonce = "n" * 32
    state = create_oauth_state("github", redirect_to="/dashboard", nonce=nonce)
    client.cookies.set("deadhook_oauth_nonce", nonce)
    resp = await client.get(
        f"/auth/oauth/github/callback?code=abc&state={state}",
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/dashboard"

    async with TestSessionLocal() as session:
        reclaimed = await session.get(User, "usr_squatter")
        assert reclaimed.hashed_password is None
        assert reclaimed.email_verified is True
        assert reclaimed.session_version == 2
        sq_key = await session.get(ApiKey, "key_squatter")
        assert sq_key.is_active is False
        # L-7: reclaiming an unverified account must delete squatter endpoints.
        ep = await session.get(Endpoint, "ep_squatter")
        assert ep is None
        oa = await session.scalar(
            select(OAuthAccount).where(OAuthAccount.user_id == "usr_squatter")
        )
        assert oa is not None

    # Verified local account must still refuse auto-link
    async def fake_exchange_verified(code, redirect_uri):
        return {
            "provider": "github",
            "provider_user_id": "gh_888",
            "email": "verified-local@example.com",
            "name": "Attacker",
        }

    monkeypatch.setattr("app.routers.auth.exchange_github_code", fake_exchange_verified)
    state2 = create_oauth_state("github", redirect_to="/dashboard", nonce=nonce)
    client.cookies.set("deadhook_oauth_nonce", nonce)
    resp2 = await client.get(
        f"/auth/oauth/github/callback?code=abc&state={state2}",
        follow_redirects=False,
    )
    assert resp2.status_code == 302
    assert "/login?error=" in resp2.headers["location"]


# --- AUD-31: Uniform response on EmailDeliveryError ---

@pytest.mark.asyncio
async def test_aud31_reset_and_otp_uniform_on_email_failure(client, monkeypatch, setup_test_db):
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_123")
    monkeypatch.setattr(settings, "EMAIL_FROM", "DeadHook <onboarding@resend.dev>")

    async with TestSessionLocal() as session:
        session.add(
            User(
                email="fail-mail@example.com",
                hashed_password=hash_password("Password123!"),
                is_active=True,
                email_verified=True,
            )
        )
        await session.commit()

    orig_post = httpx.AsyncClient.post

    async def fail_post(self, url, **kwargs):
        if str(url) == "https://api.resend.com/emails":
            return httpx.Response(500, json={"error": "down"})
        return await orig_post(self, url, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", fail_post)

    reset_resp = await client.post(
        "/auth/password-reset/request",
        json={"email": "fail-mail@example.com"},
    )
    assert reset_resp.status_code == 200
    assert "If an account exists" in reset_resp.json()["message"]

    otp_resp = await client.post(
        "/auth/otp/request",
        json={"email": "fail-mail@example.com"},
    )
    assert otp_resp.status_code == 200
    assert "If an account exists" in otp_resp.json()["message"]

    async with TestSessionLocal() as session:
        rows = (await session.execute(select(EmailOtp).where(EmailOtp.email == "fail-mail@example.com"))).scalars().all()
        assert all(r.is_used for r in rows)


# --- AUD-33: XFF multi-header, CSRF Origin scheme, unconditional logout CSRF ---

def test_aud33_client_ip_joins_multiple_xff_headers(monkeypatch):
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8")

    req = _make_request(
        headers=[
            ("x-forwarded-for", "198.51.100.10"),
            ("x-forwarded-for", "10.0.0.5"),
        ],
        client_host="10.0.0.1",
    )
    assert get_client_ip(req) == "198.51.100.10"


def test_aud33_validate_csrf_requires_https_when_cookie_secure(monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.example")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["deadhook.example"])

    http_origin_req = _make_request(
        headers=[("origin", "http://deadhook.example"), ("host", "deadhook.example")]
    )
    https_origin_req = _make_request(
        headers=[("origin", "https://deadhook.example"), ("host", "deadhook.example")]
    )
    assert validate_csrf_request(http_origin_req) is False
    assert validate_csrf_request(https_origin_req) is True


@pytest.mark.asyncio
async def test_aud33_logout_enforces_csrf_unconditionally():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as raw_client:
        resp = await raw_client.post("/auth/logout")
    assert resp.status_code == 403


# --- AUD-19 & AUD-46: disconnect_user hook & dual-auth precedence ---

@pytest.mark.asyncio
async def test_aud19_and_dual_auth_precedence(auth_user, monkeypatch):
    calls: list[tuple[str, str, int]] = []
    from app.services import broadcaster as b_mod
    from app.services import tunnel as t_mod

    async def fake_b_disc(user_id: str, code: int = 1008) -> int:
        calls.append(("broadcaster", user_id, code))
        return 1

    async def fake_t_disc(user_id: str, code: int = 1008) -> int:
        calls.append(("tunnel", user_id, code))
        return 1

    monkeypatch.setattr(b_mod.broadcaster, "disconnect_user", fake_b_disc, raising=False)
    monkeypatch.setattr(t_mod.tunnel_manager, "disconnect_user", fake_t_disc, raising=False)

    # Create an API key for a second user to verify API key precedence over session cookie
    raw_key, key_hash, key_prefix = generate_api_key()
    async with TestSessionLocal() as session:
        other = User(
            id="usr_api_winner",
            email="api-winner@example.com",
            is_active=True,
            session_version=1,
        )
        session.add(other)
        await session.flush()
        session.add(
            ApiKey(
                user_id=other.id,
                name="Winner Key",
                key_hash=key_hash,
                key_prefix=key_prefix,
                is_active=True,
            )
        )
        await session.commit()

    cookie_token = create_session_token(auth_user.id, session_version=auth_user.session_version)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={settings.SESSION_COOKIE_NAME: cookie_token},
    ) as c:
        me = await c.get("/auth/me", headers={"X-API-Key": raw_key})
        assert me.status_code == 200
        assert me.json()["id"] == "usr_api_winner"

        logout_resp = await c.post("/auth/logout", headers={"X-Requested-With": "XMLHttpRequest"})
        assert logout_resp.status_code == 200

    assert ("broadcaster", auth_user.id, 1008) in calls
    assert ("tunnel", auth_user.id, 1008) in calls


@pytest.mark.asyncio
async def test_oauth_link_requires_matching_session_and_links_provider(
    client, monkeypatch, setup_test_db
):
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id_test")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret_test")

    # M-3: link initiation is a CSRF-protected POST, never a GET.
    csrf_headers = {"X-Requested-With": "XMLHttpRequest"}
    unauth_resp = await client.post(
        "/auth/oauth/github/link", headers=csrf_headers, follow_redirects=False
    )
    assert unauth_resp.status_code == 401
    legacy_get = await client.get("/auth/oauth/github/link", follow_redirects=False)
    assert legacy_get.status_code == 405

    async with TestSessionLocal() as session:
        owner = User(
            id="usr_link_owner",
            email="link-owner@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            email_verified=True,
            session_version=1,
        )
        other = User(
            id="usr_link_other",
            email="link-other@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            email_verified=True,
            session_version=1,
        )
        session.add_all([owner, other])
        await session.commit()

    owner_token = create_session_token("usr_link_owner", session_version=1)
    other_token = create_session_token("usr_link_other", session_version=1)

    async def fake_exchange(code, redirect_uri):
        return {
            "provider": "github",
            "provider_user_id": "gh_link_123",
            "email": "link-owner@example.com",
            "name": "Link Owner",
        }

    monkeypatch.setattr("app.routers.auth.exchange_github_code", fake_exchange)

    # Initiate link as owner via CSRF-protected POST; the JSON carries the URL.
    client.cookies.set(settings.SESSION_COOKIE_NAME, owner_token)
    init_resp = await client.post(
        "/auth/oauth/github/link", headers=csrf_headers, follow_redirects=False
    )
    assert init_resp.status_code == 200
    auth_url = init_resp.json()["authorization_url"]
    assert "github.com/login/oauth/authorize" in auth_url

    from urllib.parse import parse_qs, urlparse
    qs = parse_qs(urlparse(auth_url).query)
    state_token = qs["state"][0]
    nonce_cookie = init_resp.cookies.get("deadhook_oauth_nonce")
    assert nonce_cookie

    # Cross-session callback must fail
    client.cookies.set(settings.SESSION_COOKIE_NAME, other_token)
    client.cookies.set("deadhook_oauth_nonce", nonce_cookie)
    mismatch_resp = await client.get(
        f"/auth/oauth/github/callback?code=abc&state={state_token}",
        follow_redirects=False,
    )
    assert mismatch_resp.status_code == 302
    assert "error=" in mismatch_resp.headers["location"]

    # Matching owner session succeeds
    client.cookies.set(settings.SESSION_COOKIE_NAME, owner_token)
    client.cookies.set("deadhook_oauth_nonce", nonce_cookie)
    ok_resp = await client.get(
        f"/auth/oauth/github/callback?code=abc&state={state_token}",
        follow_redirects=False,
    )
    assert ok_resp.status_code == 302
    assert ok_resp.headers["location"] == "/endpoints-ui?oauth_linked=github#sec-security"

    async with TestSessionLocal() as session:
        oa = await session.scalar(
            select(OAuthAccount).where(
                OAuthAccount.user_id == "usr_link_owner",
                OAuthAccount.provider == "github",
            )
        )
        assert oa is not None
        assert oa.provider_user_id == "gh_link_123"

    # Another user cannot link an already-claimed provider_user_id
    other_nonce = "z" * 32
    other_state = create_oauth_state(
        "github",
        redirect_to="/endpoints-ui",
        nonce=other_nonce,
        link_user_id="usr_link_other",
    )
    client.cookies.set(settings.SESSION_COOKIE_NAME, other_token)
    client.cookies.set("deadhook_oauth_nonce", other_nonce)
    dup_resp = await client.get(
        f"/auth/oauth/github/callback?code=abc&state={other_state}",
        follow_redirects=False,
    )
    assert dup_resp.status_code == 302
    assert "error=oauth_already_linked_other_github" in dup_resp.headers["location"]


@pytest.mark.asyncio
async def test_oauth_unlink_prevents_lockout_and_unlinks_when_password_present(
    client, setup_test_db
):
    async with TestSessionLocal() as session:
        oauth_only = User(
            id="usr_oauth_only",
            email="oauth-only@example.com",
            hashed_password=None,
            is_active=True,
            email_verified=True,
            session_version=1,
        )
        pw_user = User(
            id="usr_pw_oauth",
            email="pw-oauth@example.com",
            hashed_password=hash_password("Password123!"),
            is_active=True,
            email_verified=True,
            session_version=1,
        )
        session.add_all([oauth_only, pw_user])
        await session.flush()
        session.add_all([
            OAuthAccount(
                user_id="usr_oauth_only",
                provider="github",
                provider_user_id="gh_only_1",
                provider_email="oauth-only@example.com",
            ),
            OAuthAccount(
                user_id="usr_pw_oauth",
                provider="github",
                provider_user_id="gh_pw_1",
                provider_email="pw-oauth@example.com",
            ),
        ])
        await session.commit()

    csrf_headers = {"X-Requested-With": "XMLHttpRequest"}

    client.cookies.set(
        settings.SESSION_COOKIE_NAME,
        create_session_token("usr_oauth_only", session_version=1),
    )
    lockout_resp = await client.post("/api/auth/oauth/github/unlink", headers=csrf_headers)
    assert lockout_resp.status_code == 400

    client.cookies.set(
        settings.SESSION_COOKIE_NAME,
        create_session_token("usr_pw_oauth", session_version=1),
    )
    ok_resp = await client.post("/api/auth/oauth/github/unlink", headers=csrf_headers)
    assert ok_resp.status_code == 200

    async with TestSessionLocal() as session:
        remaining = await session.scalar(
            select(OAuthAccount).where(OAuthAccount.user_id == "usr_pw_oauth")
        )
        assert remaining is None


@pytest.mark.asyncio
async def test_oauth_reclaim_unverified_squatter_clears_2fa_and_revokes_sockets(
    client, monkeypatch, setup_test_db
):
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret")

    from app.services import broadcaster as b_mod
    from app.services import tunnel as t_mod

    disconnect_calls = []

    async def fake_b_disc(user_id: str, code: int = 1008) -> int:
        disconnect_calls.append(("broadcaster", user_id, code))
        return 1

    async def fake_t_disc(user_id: str, code: int = 1008) -> int:
        disconnect_calls.append(("tunnel", user_id, code))
        return 1

    monkeypatch.setattr(b_mod.broadcaster, "disconnect_user", fake_b_disc, raising=False)
    monkeypatch.setattr(t_mod.tunnel_manager, "disconnect_user", fake_t_disc, raising=False)

    _, key_hash, key_prefix = generate_api_key()
    _, hashed_codes = generate_backup_codes(4)
    async with TestSessionLocal() as session:
        squatter = User(
            id="usr_squatter_2fa",
            email="reclaim2fa@example.com",
            hashed_password=hash_password("SquatterPass123!"),
            email_verified=False,
            is_active=True,
            is_totp_enabled=True,
            totp_last_used_step=12345,
            session_version=1,
        )
        squatter.totp_secret = generate_totp_secret()
        squatter.set_backup_codes(hashed_codes)
        squatter.totp_secret_pending = generate_totp_secret()
        squatter.set_pending_backup_codes(hashed_codes)
        session.add(squatter)
        await session.flush()
        session.add(
            ApiKey(
                id="key_squatter_2fa",
                user_id=squatter.id,
                name="Squatter Key",
                key_hash=key_hash,
                key_prefix=key_prefix,
                is_active=True,
            )
        )
        await session.commit()

    async def fake_exchange(code, redirect_uri):
        return {
            "provider": "github",
            "provider_user_id": "gh_reclaim_2fa",
            "email": "reclaim2fa@example.com",
            "name": "Real Owner",
        }

    monkeypatch.setattr("app.routers.auth.exchange_github_code", fake_exchange)
    nonce = "r" * 32
    state = create_oauth_state("github", redirect_to="/dashboard", nonce=nonce)
    client.cookies.set("deadhook_oauth_nonce", nonce)
    resp = await client.get(
        f"/auth/oauth/github/callback?code=abc&state={state}",
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/dashboard"
    assert settings.SESSION_COOKIE_NAME in resp.cookies
    assert "deadhook_2fa_pending" not in resp.cookies

    async with TestSessionLocal() as session:
        reclaimed = await session.get(User, "usr_squatter_2fa")
        assert reclaimed is not None
        assert reclaimed.hashed_password is None
        assert reclaimed.email_verified is True
        assert reclaimed.session_version == 2
        assert reclaimed.is_totp_enabled is False
        assert reclaimed.totp_secret_encrypted is None
        assert reclaimed.backup_codes_encrypted is None
        assert reclaimed.totp_secret_pending_encrypted is None
        assert reclaimed.backup_codes_pending_encrypted is None
        assert reclaimed.totp_last_used_step is None
        sq_key = await session.get(ApiKey, "key_squatter_2fa")
        assert sq_key is not None and sq_key.is_active is False

    assert ("broadcaster", "usr_squatter_2fa", 1008) in disconnect_calls
    assert ("tunnel", "usr_squatter_2fa", 1008) in disconnect_calls


@pytest.mark.asyncio
async def test_2fa_setup_and_enable_require_verified_email_when_active(
    auth_client, auth_user, monkeypatch
):
    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", True)

    setup_blocked = await auth_client.post("/api/auth/2fa/setup")
    assert setup_blocked.status_code == 403

    enable_blocked = await auth_client.post(
        "/api/auth/2fa/enable",
        json={"code": "123456", "password": "Password123!"},
    )
    assert enable_blocked.status_code == 403

    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", False)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_key")
    monkeypatch.setattr(settings, "EMAIL_FROM", "DeadHook <noreply@example.com>")

    setup_resend_blocked = await auth_client.post("/api/auth/2fa/setup")
    assert setup_resend_blocked.status_code == 403

    async with TestSessionLocal() as session:
        u = await session.get(User, auth_user.id)
        u.email_verified = True
        await session.commit()

    setup_ok = await auth_client.post("/api/auth/2fa/setup")
    assert setup_ok.status_code == 200
    secret = setup_ok.json()["secret"]
    enable_ok = await auth_client.post(
        "/api/auth/2fa/enable",
        json={"code": generate_totp_code(secret), "password": "Password123!"},
    )
    assert enable_ok.status_code == 200


@pytest.mark.asyncio
async def test_concurrent_oauth_unlink_prevents_last_signin_lockout(setup_test_db):
    async with TestSessionLocal() as session:
        user = User(
            id="usr_oauth_race",
            email="oauth-race@example.com",
            hashed_password=None,
            is_active=True,
            email_verified=True,
            session_version=1,
        )
        session.add(user)
        await session.flush()
        session.add_all([
            OAuthAccount(
                user_id=user.id,
                provider="github",
                provider_user_id="gh_race_1",
                provider_email="oauth-race@example.com",
            ),
            OAuthAccount(
                user_id=user.id,
                provider="google",
                provider_user_id="gg_race_1",
                provider_email="oauth-race@example.com",
            ),
        ])
        await session.commit()

    session_tok = create_session_token("usr_oauth_race", session_version=1)

    async def _unlink(provider: str):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={settings.SESSION_COOKIE_NAME: session_tok},
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as c:
            return await c.post(f"/api/auth/oauth/{provider}/unlink")

    responses = await asyncio.gather(_unlink("github"), _unlink("google"))
    assert sorted(r.status_code for r in responses) == [200, 400]

    async with TestSessionLocal() as session:
        remaining = (
            await session.execute(
                select(OAuthAccount).where(OAuthAccount.user_id == "usr_oauth_race")
            )
        ).scalars().all()
        assert len(remaining) == 1


@pytest.mark.asyncio
async def test_exchange_github_code_uses_shared_http_pool(monkeypatch):
    class _FakeResponse:
        def __init__(self, status_code: int, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, **kwargs):
            assert url == "https://github.com/login/oauth/access_token"
            return _FakeResponse(200, {"access_token": "gh_tok_123"})

        async def get(self, url, **kwargs):
            if url == "https://api.github.com/user":
                return _FakeResponse(200, {"id": 42, "name": "Octo User"})
            if url == "https://api.github.com/user/emails":
                return _FakeResponse(
                    200,
                    [{"email": "Octo@Example.com", "primary": True, "verified": True}],
                )
            raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    profile = await exchange_github_code(
        "code_gh", "https://deadhook.dev/auth/oauth/github/callback"
    )
    assert profile == {
        "provider": "github",
        "provider_user_id": "42",
        "email": "octo@example.com",
        "name": "Octo User",
    }


@pytest.mark.asyncio
async def test_exchange_google_code_uses_shared_http_pool(monkeypatch):
    class _FakeResponse:
        def __init__(self, status_code: int, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, **kwargs):
            assert url == "https://oauth2.googleapis.com/token"
            return _FakeResponse(200, {"access_token": "gg_tok_123"})

        async def get(self, url, **kwargs):
            assert url == "https://openidconnect.googleapis.com/v1/userinfo"
            return _FakeResponse(
                200,
                {
                    "sub": "sub_99",
                    "email": "GoogleUser@Example.com",
                    "email_verified": True,
                    "name": "Google User",
                },
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    profile = await exchange_google_code(
        "code_gg", "https://deadhook.dev/auth/oauth/google/callback"
    )
    assert profile == {
        "provider": "google",
        "provider_user_id": "sub_99",
        "email": "googleuser@example.com",
        "name": "Google User",
    }
