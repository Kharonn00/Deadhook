"""Tests for Step 3: Resend email, OTP, verification, password reset, legal pages, and billing."""

import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings, settings
from app.main import app
from app.models import EmailOtp, User
from app.services.auth import create_session_token, hash_password
from app.services.billing import process_billing_event
from app.services.email import EmailDeliveryError, EmailMessage, ResendEmailTransport
from tests.conftest import TestSessionLocal


def _prod_settings(**overrides) -> Settings:
    """Build non-debug production Settings without reading local .env."""
    values = dict(
        _env_file=None,
        ENVIRONMENT="production",
        DEBUG=False,
        DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/deadhook",
        SECRET_KEY="s" * 64,
        PAYLOAD_ENCRYPTION_KEY="k" * 64,
        METRICS_SECRET_TOKEN="metrics-token",
        ALLOWED_HOSTS=["deadhook.example"],
    )
    values.update(overrides)
    return Settings(**values)


def _enable_resend(monkeypatch, *, status_code: int = 200) -> list[dict]:
    """Configure Resend settings and intercept only outbound Resend HTTP calls."""
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_key_123")
    monkeypatch.setattr(settings, "EMAIL_FROM", "DeadHook <onboarding@resend.dev>")
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", "support@deadhook.example")

    sent_payloads: list[dict] = []
    orig_post = httpx.AsyncClient.post

    async def fake_post(self, url, json=None, headers=None, **kwargs):
        if str(url) == "https://api.resend.com/emails":
            sent_payloads.append({"url": url, "json": json, "headers": headers})
            if status_code >= 400:
                return httpx.Response(status_code, json={"error": "simulated failure"})
            return httpx.Response(status_code, json={"id": "em_test_123"})
        return await orig_post(self, url, json=json, headers=headers, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return sent_payloads


def test_email_config_validation_guards():
    """Validate EMAIL_PROVIDER options, missing API keys, and production sender guards."""
    with pytest.raises(ValueError, match="EMAIL_PROVIDER"):
        Settings(_env_file=None, DEBUG=True, EMAIL_PROVIDER="smtp")

    with pytest.raises(ValueError, match="RESEND_API_KEY"):
        Settings(_env_file=None, DEBUG=True, EMAIL_PROVIDER="resend", RESEND_API_KEY="")

    with pytest.raises(ValueError, match="onboarding@resend.dev"):
        _prod_settings(
            EMAIL_PROVIDER="resend",
            RESEND_API_KEY="re_live_123",
            EMAIL_FROM="DeadHook <onboarding@resend.dev>",
        )

    dev_cfg = Settings(
        _env_file=None,
        ENVIRONMENT="development",
        DEBUG=True,
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY="re_dev_123",
        EMAIL_FROM="DeadHook <onboarding@resend.dev>",
    )
    assert dev_cfg.EMAIL_PROVIDER == "resend"


@pytest.mark.asyncio
async def test_resend_transport_payload_and_error_handling(monkeypatch):
    """ResendEmailTransport posts expected JSON/headers and raises on non-2xx responses."""
    captured: list[dict] = []

    async def ok_post(self, url, json=None, headers=None, **kwargs):
        captured.append({"url": url, "json": json, "headers": headers})
        return httpx.Response(201, json={"id": "em_abc"})

    monkeypatch.setattr(httpx.AsyncClient, "post", ok_post)
    transport = ResendEmailTransport(
        api_key="re_secret_abc",
        from_addr="DeadHook <noreply@mail.example.com>",
    )
    await transport.send(
        EmailMessage(
            to="alice@example.com",
            subject="Test Subject",
            text_body="Hello plain",
            html_body="<p>Hello HTML</p>",
            reply_to="help@example.com",
        )
    )

    assert len(captured) == 1
    assert captured[0]["url"] == "https://api.resend.com/emails"
    assert captured[0]["headers"]["Authorization"] == "Bearer re_secret_abc"
    assert captured[0]["json"]["from"] == "DeadHook <noreply@mail.example.com>"
    assert captured[0]["json"]["to"] == ["alice@example.com"]
    assert captured[0]["json"]["reply_to"] == "help@example.com"

    async def fail_post(self, url, json=None, headers=None, **kwargs):
        return httpx.Response(403, json={"message": "Domain not verified"})

    monkeypatch.setattr(httpx.AsyncClient, "post", fail_post)
    with pytest.raises(EmailDeliveryError, match="HTTP 403"):
        await transport.send(
            EmailMessage(
                to="bob@example.com",
                subject="Fail",
                text_body="Fail",
                html_body="<p>Fail</p>",
            )
        )


@pytest.mark.asyncio
async def test_active_otp_flow_rate_limit_and_provider_rollback(client, auth_user, monkeypatch):
    """Active OTP sends PIN, sets email_verified on login, enforces 429, and revokes on 503."""
    sent = _enable_resend(monkeypatch)

    # Unknown email returns uniform 200 without sending an email.
    unknown_res = await client.post("/auth/otp/request", json={"email": "nobody@example.com"})
    assert unknown_res.status_code == 200
    assert len(sent) == 0

    # Active user receives a 6-digit PIN email.
    req_res = await client.post("/auth/otp/request", json={"email": auth_user.email})
    assert req_res.status_code == 200
    assert len(sent) == 1
    match = re.search(r"\b(\d{6})\b", sent[0]["json"]["text"])
    assert match is not None
    pin = match.group(1)

    verify_res = await client.post(
        "/auth/otp/verify",
        json={"email": auth_user.email, "code": pin},
    )
    assert verify_res.status_code == 200
    assert verify_res.json()["email_verified"] is True

    async with TestSessionLocal() as db:
        refreshed = await db.get(User, auth_user.id)
        assert refreshed.email_verified is True

    # Per-IP/email burst allows third rapid request to trip 429 with Retry-After.
    res_second = await client.post("/auth/otp/request", json={"email": auth_user.email})
    assert res_second.status_code == 200
    res_third = await client.post("/auth/otp/request", json={"email": auth_user.email})
    assert res_third.status_code == 429
    assert "Retry-After" in res_third.headers


@pytest.mark.asyncio
async def test_otp_provider_failure_revokes_otp(client, auth_user, monkeypatch):
    """If Resend fails, /auth/otp/request returns uniform 200 and invalidates the issued OTP row."""
    _enable_resend(monkeypatch)

    async def broken_send(self, message):
        raise EmailDeliveryError("Email provider returned HTTP 500.")

    monkeypatch.setattr(ResendEmailTransport, "send", broken_send)

    fail_res = await client.post("/auth/otp/request", json={"email": auth_user.email})
    assert fail_res.status_code == 200
    assert "If an account exists" in fail_res.json()["message"]

    async with TestSessionLocal() as db:
        otp_rows = (
            await db.execute(
                select(EmailOtp).where(
                    EmailOtp.email == auth_user.email,
                    EmailOtp.purpose == "login",
                )
            )
        ).scalars().all()
        assert len(otp_rows) == 1
        assert otp_rows[0].is_used is True


@pytest.mark.asyncio
async def test_signup_verification_and_endpoint_gate(monkeypatch):
    """Signup sends link, GET leaves token valid, POST verifies once, and optional gate works."""
    sent = _enable_resend(monkeypatch)
    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", True)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-Requested-With": "XMLHttpRequest"},
    ) as session_client:
        reg_res = await session_client.post(
            "/auth/register",
            json={
                "email": "newdev@example.com",
                "password": "StrongPassword123!",
                "full_name": "New Dev",
                "terms_accepted": True,
            },
        )
        assert reg_res.status_code == 201
        assert reg_res.json()["email_verified"] is False
        assert len(sent) == 1

        # Blocked from creating endpoints until email is verified.
        blocked_ep = await session_client.post(
            "/api/endpoints",
            json={
                "name": "Gated Ep",
                "slug": "gated-ep",
                "target_url": "http://localhost:9999/wh",
            },
        )
        assert blocked_ep.status_code == 403
        assert "Verify your email" in blocked_ep.json()["detail"]

        # Resend issues a new link.
        resend_res = await session_client.post("/auth/verify-email/resend")
        assert resend_res.status_code == 200
        assert len(sent) == 2

        url_match = re.search(r"https?://\S+/auth/verify-email\?token=\S+", sent[1]["json"]["text"])
        assert url_match is not None
        token = parse_qs(urlparse(url_match.group(0)).query)["token"][0]

        # GET confirmation page does not consume the token.
        get_page = await session_client.get(f"/auth/verify-email?token={token}")
        assert get_page.status_code == 200
        assert "Verify Email Address" in get_page.text

        # POST verifies email once and rejects replay.
        verify_res = await session_client.post("/auth/verify-email", json={"token": token})
        assert verify_res.status_code == 200
        assert verify_res.json()["email_verified"] is True

        replay_res = await session_client.post("/auth/verify-email", json={"token": token})
        assert replay_res.status_code == 400

        # Endpoint creation now succeeds.
        ok_ep = await session_client.post(
            "/api/endpoints",
            json={
                "name": "Unlocked Ep",
                "slug": "unlocked-ep",
                "target_url": "http://localhost:9999/wh",
            },
        )
        assert ok_ep.status_code == 201

        already_res = await session_client.post("/auth/verify-email/resend")
        assert already_res.status_code == 200
        assert already_res.json()["email_verified"] is True


@pytest.mark.asyncio
async def test_password_reset_flow_revokes_sessions_and_preserves_2fa(client, auth_user, monkeypatch):
    """Password reset fails closed without mail, revokes prior sessions, and keeps 2FA active."""
    # Fails closed with 503 when EMAIL_PROVIDER=none.
    unconfigured = await client.post(
        "/auth/password-reset/request",
        json={"email": auth_user.email},
    )
    assert unconfigured.status_code == 503

    sent = _enable_resend(monkeypatch)

    # Enable TOTP 2FA on a verified user to confirm password reset preserves 2FA.
    async with TestSessionLocal() as db:
        user_row = await db.get(User, auth_user.id)
        user_row.email_verified = True
        user_row.is_totp_enabled = True
        user_row.totp_secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
        await db.commit()

    old_cookie = create_session_token(auth_user.id, session_version=1)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={settings.SESSION_COOKIE_NAME: old_cookie},
        headers={"X-Requested-With": "XMLHttpRequest"},
    ) as old_session_client:
        assert (await old_session_client.get("/auth/me")).status_code == 200

        # Request reset link for unknown and known emails.
        assert (await client.post("/auth/password-reset/request", json={"email": "missing@example.com"})).status_code == 200
        assert len(sent) == 0

        req_res = await client.post("/auth/password-reset/request", json={"email": auth_user.email})
        assert req_res.status_code == 200
        assert len(sent) == 1

        url_match = re.search(r"https?://\S+/auth/reset-password\?token=\S+", sent[0]["json"]["text"])
        assert url_match is not None
        reset_token = parse_qs(urlparse(url_match.group(0)).query)["token"][0]

        # GET form does not consume token.
        form_res = await client.get(f"/auth/reset-password?token={reset_token}")
        assert form_res.status_code == 200
        assert "Update Password" in form_res.text

        # Confirm reset with new password.
        confirm_res = await client.post(
            "/auth/password-reset/confirm",
            json={"token": reset_token, "new_password": "UpdatedPassword456!"},
        )
        assert confirm_res.status_code == 200

        # Old session cookie is now revoked via session_version increment.
        assert (await old_session_client.get("/auth/me")).status_code == 401

        # Token cannot be reused.
        replay_res = await client.post(
            "/auth/password-reset/confirm",
            json={"token": reset_token, "new_password": "AnotherPassword789!"},
        )
        assert replay_res.status_code == 400

    # Old password fails; new password succeeds and still requires 2FA.
    bad_login = await client.post(
        "/auth/login",
        json={"email": auth_user.email, "password": "Password123!"},
    )
    assert bad_login.status_code == 401

    ok_login = await client.post(
        "/auth/login",
        json={"email": auth_user.email, "password": "UpdatedPassword456!"},
    )
    assert ok_login.status_code == 200
    assert ok_login.json()["requires_2fa"] is True


@pytest.mark.asyncio
async def test_legal_pages_sitemap_and_dynamic_retention_copy(client, monkeypatch):
    """Terms, Privacy, Landing, and Sitemap reflect brand metadata and true retention/quotas."""
    monkeypatch.setattr(settings, "APP_NAME", "HookGuard")
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", "legal@hookguard.dev")

    terms_res = await client.get("/terms")
    assert terms_res.status_code == 200
    terms_html = terms_res.text
    assert "Terms of Service" in terms_html
    assert "HookGuard" in terms_html
    assert "legal@hookguard.dev" in terms_html
    assert "1,000" in terms_html
    assert "50,000" in terms_html
    assert "14 days" in terms_html
    assert "90 days" in terms_html

    privacy_res = await client.get("/privacy")
    assert privacy_res.status_code == 200
    privacy_html = privacy_res.text
    assert "HookGuard" in privacy_html
    assert "legal@hookguard.dev" in privacy_html
    assert "14 days" in privacy_html
    assert "90 days" in privacy_html
    assert "Resend" in privacy_html
    assert "Stripe" in privacy_html

    landing_res = await client.get("/landing")
    assert landing_res.status_code == 200
    landing_html = landing_res.text
    assert "14d delivered" in landing_html
    assert "90d DLQ" in landing_html
    assert "1,000 webhooks/day" in landing_html
    assert "50,000 webhooks/day" in landing_html
    assert 'href="/terms"' in landing_html

    sitemap_res = await client.get("/sitemap.xml")
    assert sitemap_res.status_code == 200
    assert "/terms</loc>" in sitemap_res.text
    assert "/privacy</loc>" in sitemap_res.text


@pytest.mark.asyncio
async def test_stripe_go_live_hardening(auth_client, auth_user, monkeypatch):
    """Billing endpoints fail closed in production without keys, fix URL query, and downgrade."""
    # 1. Production with unset Stripe keys returns 503.
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "")
    monkeypatch.setattr(settings, "STRIPE_PRO_PRICE_ID", "")

    checkout_503 = await auth_client.post("/api/billing/checkout")
    assert checkout_503.status_code == 503

    portal_503 = await auth_client.post("/api/billing/portal")
    assert portal_503.status_code == 503

    # 2. DEBUG simulation uses '&simulated=true' after '?billing=success'.
    monkeypatch.setattr(settings, "DEBUG", True)
    checkout_sim = await auth_client.post("/api/billing/checkout")
    assert checkout_sim.status_code == 200
    sim_url = checkout_sim.json()["checkout_url"]
    assert sim_url.count("?") == 1
    assert "?billing=success&simulated=true" in sim_url

    # 3. customer.subscription.updated downgrades unpaid or canceled subscriptions to free.
    async with TestSessionLocal() as db:
        user_row = await db.get(User, auth_user.id)
        user_row.plan = "pro"
        user_row.stripe_customer_id = "cus_sub_downgrade"
        user_row.subscription_status = "active"
        await db.commit()

        await process_billing_event(
            db,
            {
                "type": "customer.subscription.updated",
                "data": {
                    "object": {
                        "id": "sub_123",
                        "customer": "cus_sub_downgrade",
                        "status": "unpaid",
                    }
                },
            },
        )

        refreshed = await db.get(User, auth_user.id)
        assert refreshed.plan == "free"
        assert refreshed.subscription_status == "unpaid"


@pytest.mark.asyncio
async def test_dashboard_ws_close_1008_reveals_session_banner(auth_client):
    """Dashboard WebSocket retries once on close code 1008, then shows the banner."""
    res = await auth_client.get("/dashboard")
    assert res.status_code == 200
    html = res.text
    assert 'id="session-banner" role="alert" hidden' in html
    assert "Session expired — live stream paused." in html

    # Wave 3 externalization: the WS handler lives in the versioned page
    # script, not in inline HTML.
    from pathlib import Path

    page_js = (Path(__file__).resolve().parent.parent / "app" / "static" / "js" / "page-index.js").read_text(encoding="utf-8")
    assert "event.code === 1008" in page_js
    assert "banner.hidden = false" in page_js
    assert "wsExpiryRetried" in page_js
    # The first 1008 schedules one reconnect with the slid cookie; the banner
    # branch runs only after the retry closes 1008 again.
    close_block = page_js.split("ws.onclose = (event) => {", 1)[1]
    expiry_block = close_block.split("if (event && event.code === 1008)", 1)[1]
    retry_branch, banner_rest = expiry_block.split("banner.hidden = false", 1)
    assert "!wsExpiryRetried" in retry_branch
    assert "window.setTimeout(connectWebSocket" in retry_branch
    assert "return;" in retry_branch
    assert "ws_expired" in banner_rest
