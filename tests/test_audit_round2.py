"""Regression tests for the P0/P1 audit remediation round 2.

Each test maps 1:1 to an audit finding ID. Backend coverage here; frontend
copy/i18n parity is asserted via the locale catalogs.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from tests.conftest import TestSessionLocal
from app.models import (
    ApiKey,
    Endpoint,
    User,
    EndpointDestination,
    WebhookEvent,
    EventStatus,
    utcnow,
)


# --- P0-1: GET /auth/oauth/{provider} must not 500 (NameError on undefined user) ---

@pytest.mark.asyncio
async def test_oauth_redirect_does_not_raise_name_error(client):
    """The login-flow OAuth entry route has no user context, so the orphaned
    email-verification gate raised NameError -> 500 on every request."""
    for provider in ("github", "google"):
        res = await client.get(f"/auth/oauth/{provider}", follow_redirects=False)
        assert res.status_code in (302, 307), (
            f"GET /auth/oauth/{provider} returned {res.status_code}, expected a redirect"
        )

    res = await client.get("/auth/oauth/bogus", follow_redirects=False)
    assert res.status_code == 400


# --- P0-2: unhandled server exceptions return localized 500s, never leaks ---

def _raise_boom(*args, **kwargs):
    raise RuntimeError("boom-internals-leak-check")


@pytest.mark.asyncio
async def test_unhandled_exception_returns_localized_500_json(client):
    """API clients get a generic localized JSON 500 with no-store caching."""
    from starlette.testclient import TestClient
    from app.main import app
    from app.services.i18n import t

    tc = TestClient(app, raise_server_exceptions=False)
    with patch("app.routers.auth.is_oauth_configured", side_effect=_raise_boom):
        res = tc.get("/auth/oauth/github", follow_redirects=False)

    assert res.status_code == 500
    assert res.headers.get("cache-control") == "no-store"
    body = res.json()
    assert body["detail"] == t("en", "errors.server_error.body")
    assert "boom-internals-leak-check" not in json.dumps(body)


@pytest.mark.asyncio
async def test_unhandled_exception_returns_branded_500_html(client):
    """HTML navigation (Accept: text/html) gets the branded 500 template."""
    from starlette.testclient import TestClient
    from app.main import app

    tc = TestClient(app, raise_server_exceptions=False)
    with patch("app.routers.auth.is_oauth_configured", side_effect=_raise_boom):
        res = tc.get(
            "/auth/oauth/github",
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )

    assert res.status_code == 500
    assert "text/html" in res.headers.get("content-type", "")
    assert res.headers.get("cache-control") == "no-store"
    assert res.headers.get("x-robots-tag") == "noindex, nofollow"
    assert "500" in res.text
    assert "boom-internals-leak-check" not in res.text


# --- P0-3: public bundle must bind the data-password-toggle attribute ---

def _repo_path(*parts):
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / "app" / "static" / "js"
    return base.joinpath(*parts)


def test_public_core_binds_password_toggle_attribute():
    """public-core.js must bind [data-password-toggle]; [data-pw-toggle] is a
    dead attribute that no template emits, leaving password fields stuck."""
    public_core = _repo_path("public-core.js").read_text(encoding="utf-8")
    app_core = _repo_path("app-core.js").read_text(encoding="utf-8")

    assert "[data-password-toggle]" in public_core
    assert "data-password-toggle" in public_core
    # The dead attribute must not remain in any shipped bundle.
    for text in (public_core, app_core):
        assert "data-pw-toggle" not in text

    # Every toggle emitted by templates must be bindable by one bundle.
    js_text = public_core + app_core
    templates_dir = (
        Path(__file__).resolve().parent.parent / "app" / "templates"
    )
    for template in templates_dir.glob("*.html"):
        if "data-password-toggle" in template.read_text(encoding="utf-8"):
            assert "data-password-toggle" in js_text, template.name


# --- P0-6: endpoint slug UNIQUE race must return 400, not 500 ---

@pytest.mark.asyncio
async def test_create_endpoint_slug_race_returns_400(auth_client, auth_user):
    """A concurrent create with the same slug wins the UNIQUE race after the
    non-atomic pre-check; the commit must surface errors.api.slug_exists."""
    slug = "race-slug-ep"

    async def insert_racer_and_return_user(db, user_id):
        # Simulate the concurrent request: the row lands between the route's
        # pre-check and its commit.
        async with TestSessionLocal() as session:
            session.add(
                Endpoint(
                    user_id=auth_user.id,
                    name="Racer EP",
                    slug=slug,
                    secret_token="sec_racer_ep_123",
                    target_url="http://localhost:9999/racer",
                )
            )
            await session.commit()
        return auth_user

    with patch(
        "app.routers.api._lock_user_for_plan_check",
        side_effect=insert_racer_and_return_user,
    ):
        res = await auth_client.post(
            "/api/endpoints",
            json={
                "name": "Race Victim EP",
                "slug": slug,
                "target_url": "http://localhost:9999/victim",
            },
        )

    assert res.status_code == 400
    body = res.json()
    assert body.get("error_code") == "errors.api.slug_exists"

    # Exactly one endpoint with the slug exists afterwards.
    from sqlalchemy import select as sa_select

    async with TestSessionLocal() as session:
        rows = (
            await session.execute(
                sa_select(Endpoint.id).where(Endpoint.slug == slug)
            )
        ).all()
    assert len(rows) == 1


# --- P0-7: duplicate checkout guard + Stripe idempotency keys ---

@pytest.mark.asyncio
async def test_checkout_rejects_active_subscriber(auth_client, auth_user):
    """A Pro user with an active subscription cannot open a second checkout;
    a second completed session would orphan the first paid subscription."""
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.plan = "pro"
        user.subscription_status = "active"
        await session.commit()

    res = await auth_client.post("/api/billing/checkout")
    assert res.status_code == 409
    assert res.json().get("error_code") == "errors.billing.already_subscribed"


def test_stripe_writes_carry_idempotency_key_header():
    """All three Stripe write calls must send an Idempotency-Key header."""
    import inspect

    from app.services import billing as svc

    for fn_name in ("create_checkout_session", "create_customer_portal_session", "cancel_stripe_subscription"):
        source = inspect.getsource(getattr(svc, fn_name))
        assert "Idempotency-Key" in source, fn_name


# --- P1-4: Stripe webhook lifecycle ---

def _billing_event(event_type: str, data_obj: dict) -> dict:
    return {"id": f"evt_{event_type}_{data_obj.get('id', 'x')}", "type": event_type, "data": {"object": data_obj}}


@pytest.mark.asyncio
async def test_webhook_async_payment_succeeded_links_customer(client, auth_user, monkeypatch):
    """checkout.session.async_payment_succeeded must upgrade the plan and
    store customer + subscription ids."""
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    event = _billing_event(
        "checkout.session.async_payment_succeeded",
        {
            "id": "cs_async_1",
            "payment_status": "paid",
            "client_reference_id": auth_user.id,
            "customer": "cus_async_1",
            "subscription": "sub_async_1",
        },
    )
    res = await client.post("/api/billing/webhook", json=event)
    assert res.status_code == 200

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.plan == "pro"
        assert user.stripe_customer_id == "cus_async_1"
        assert user.stripe_subscription_id == "sub_async_1"


@pytest.mark.asyncio
async def test_webhook_unpaid_checkout_not_marked_processed(client, auth_user, monkeypatch):
    """An unpaid session must not burn the event id, so the follow-up async
    payment event can still complete the upgrade."""
    from app.services.billing import _processed_stripe_events

    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    event = _billing_event(
        "checkout.session.completed",
        {
            "id": "cs_unpaid_1",
            "payment_status": "unpaid",
            "client_reference_id": auth_user.id,
        },
    )
    res = await client.post("/api/billing/webhook", json=event)
    assert res.status_code == 200

    assert event["id"] not in _processed_stripe_events

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.plan == "free"


@pytest.mark.asyncio
async def test_webhook_subscription_created_stale_guard(client, auth_user, monkeypatch):
    """customer.subscription.created with a stale id must not overwrite the
    stored active subscription."""
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.plan = "pro"
        user.subscription_status = "active"
        user.stripe_customer_id = "cus_stored_1"
        user.stripe_subscription_id = "sub_stored_1"
        await session.commit()

    event = _billing_event(
        "customer.subscription.created",
        {
            "id": "sub_stale_9",
            "status": "active",
            "customer": "cus_stored_1",
        },
    )
    res = await client.post("/api/billing/webhook", json=event)
    assert res.status_code == 200

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.stripe_subscription_id == "sub_stored_1"


@pytest.mark.asyncio
async def test_webhook_invoice_payment_failed_sets_past_due(client, auth_user, monkeypatch):
    """invoice.payment_failed marks the subscription past_due and keeps the
    Pro plan until the subscription lifecycle downgrades it."""
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.plan = "pro"
        user.subscription_status = "active"
        user.stripe_customer_id = "cus_pd_1"
        user.stripe_subscription_id = "sub_pd_1"
        await session.commit()

    event = _billing_event(
        "invoice.payment_failed",
        {"id": "in_pd_1", "customer": "cus_pd_1", "subscription": "sub_pd_1"},
    )
    res = await client.post("/api/billing/webhook", json=event)
    assert res.status_code == 200

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.subscription_status == "past_due"
        assert user.plan == "pro"


@pytest.mark.asyncio
async def test_webhook_transient_error_returns_500(client, monkeypatch):
    """Server faults return 500 so Stripe retries them; 400 stays for
    malformed payloads."""
    from unittest.mock import patch as sync_patch

    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    event = _billing_event(
        "customer.subscription.updated",
        {"id": "sub_err_1", "status": "active", "customer": "cus_err_1"},
    )
    with sync_patch("app.routers.billing.process_billing_event", side_effect=RuntimeError("stripe outage")):
        res = await client.post("/api/billing/webhook", json=event)
    assert res.status_code == 500


@pytest.mark.asyncio
async def test_webhook_malformed_json_returns_400(client, monkeypatch):
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    res = await client.post(
        "/api/billing/webhook",
        content=b"not-json{",
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code == 400


# --- P1-7: 429 responses carry wait seconds + Retry-After ---

@pytest.mark.asyncio
async def test_2fa_rate_limit_detail_includes_wait_seconds(client, auth_user):
    """The 2FA challenge 429 detail carries an exact wait window and the
    Retry-After header, instead of a vague 'try again later'."""
    from app.services.auth import create_2fa_pending_token

    token = create_2fa_pending_token(auth_user.id, session_version=1)
    client.cookies.set("deadhook_2fa_pending", token)

    # Force the challenge limiter to trip deterministically: the invalid-code
    # path shares the fail bucket, whose burst trips first in real traffic.
    from unittest.mock import AsyncMock

    with patch(
        "app.routers.auth.auth_limiter.acquire",
        AsyncMock(return_value=(False, 7)),
    ):
        res = await client.post("/auth/2fa", json={"code": "000000"})

    assert res.status_code == 429
    body = res.json()
    # The route sends int(retry_after) + 1, so the mocked 7 becomes 8.
    assert res.headers.get("retry-after") == "8"
    assert body.get("error_code") == "errors.auth.rate_limit_try_again"
    detail = str(body.get("detail", ""))
    assert any(ch.isdigit() for ch in detail), (
        f"429 detail must contain the wait seconds, got: {detail!r}"
    )


@pytest.mark.asyncio
async def test_2fa_lockout_returns_retry_after(client, auth_user):
    """The 2fa_fail lockout response must include a Retry-After header."""
    from app.services.auth import create_2fa_pending_token, generate_totp_secret

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.is_totp_enabled = True
        user.totp_secret = generate_totp_secret()
        await session.commit()

    token = create_2fa_pending_token(auth_user.id, session_version=1)
    client.cookies.set("deadhook_2fa_pending", token)

    lock_res = None
    for _ in range(6):
        res = await client.post("/auth/2fa", json={"code": "000000"})
        if res.status_code == 429 and res.headers.get("retry-after") is not None:
            lock_res = res
            break
    assert lock_res is not None, "expected the 2fa_fail lockout to return Retry-After"
    assert lock_res.json().get("error_code") == "errors.auth.rate_limit_2fa_locked"
