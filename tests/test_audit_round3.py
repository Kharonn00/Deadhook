"""Regression tests for Round 3 full-stack audit remediation (P0 + P1 + P2)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.exc import IntegrityError

from app.config import LEGAL_EFFECTIVE_DATE, Settings, settings
from app.main import app
from app.models import OAuthAccount, User
from app.routers.auth import auth_limiter
from app.services.auth import create_2fa_pending_token, create_session_token, hash_password
from app.services.billing import _processed_stripe_events, process_billing_event
from tests.conftest import TestSessionLocal


def test_partial_stripe_config_rejected_in_production():
    """P0-2e: Production boot must fail closed when only a subset of Stripe vars is set."""
    base_kwargs = dict(
        ENVIRONMENT="production",
        DEBUG=False,
        DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/deadhook",
        SECRET_KEY="a" * 40,
        PAYLOAD_ENCRYPTION_KEY="b" * 40,
        METRICS_SECRET_TOKEN="m" * 20,
        ALLOWED_HOSTS=["deadhook.dev"],
        BASE_URL="https://deadhook.dev",
        COOKIE_SECURE=True,
        ENCRYPT_PAYLOADS_AT_REST=True,
        ALLOW_PRIVATE_TARGETS=False,
        STRIPE_SECRET_KEY="sk_live_test_only",
        STRIPE_PRO_PRICE_ID="",
        STRIPE_WEBHOOK_SECRET="",
    )
    with pytest.raises(ValueError, match="STRIPE_"):
        Settings(**base_kwargs)

    # All three unset is valid (Stripe disabled), and all three set is valid.
    Settings(**{**base_kwargs, "STRIPE_SECRET_KEY": ""})
    Settings(
        **{
            **base_kwargs,
            "STRIPE_PRO_PRICE_ID": "price_123",
            "STRIPE_WEBHOOK_SECRET": "whsec_123",
        }
    )


@pytest.mark.asyncio
async def test_checkout_session_metadata_and_automatic_tax_flag(auth_user, monkeypatch):
    """P0-2a & P1-1: Checkout sends subscription_data[metadata][user_id] and gates automatic_tax."""
    from types import SimpleNamespace
    from app.services.billing import create_checkout_session

    captured: list[dict] = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"url": "https://checkout.stripe.com/c/pay/cs_test_1"}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data=None, auth=None, headers=None):
            captured.append(dict(data or {}))
            return FakeResp()

    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_123")
    monkeypatch.setattr(settings, "STRIPE_PRO_PRICE_ID", "price_test_123")
    monkeypatch.setattr("app.services.billing.get_saas_http_client", lambda *a, **kw: FakeClient())

    snap = SimpleNamespace(id=auth_user.id, email=auth_user.email, plan="free", stripe_customer_id="cus_ret_1")

    monkeypatch.setattr(settings, "STRIPE_AUTOMATIC_TAX", False)
    await create_checkout_session(snap, "https://deadhook.dev/ok", "https://deadhook.dev/cancel")
    assert captured[-1]["subscription_data[metadata][user_id]"] == auth_user.id
    assert "automatic_tax[enabled]" not in captured[-1]

    monkeypatch.setattr(settings, "STRIPE_AUTOMATIC_TAX", True)
    await create_checkout_session(snap, "https://deadhook.dev/ok", "https://deadhook.dev/cancel")
    assert captured[-1]["automatic_tax[enabled]"] == "true"
    assert captured[-1]["customer_update[address]"] == "auto"


@pytest.mark.asyncio
async def test_canceled_returning_customer_can_resubscribe(auth_user):
    """P0-1: customer.subscription.deleted clears stripe_subscription_id so re-subscribing works."""
    _processed_stripe_events.clear()
    async with TestSessionLocal() as db:
        user = await db.get(User, auth_user.id)
        user.plan = "pro"
        user.subscription_status = "active"
        user.stripe_customer_id = "cus_resub_1"
        user.stripe_subscription_id = "sub_old_1"
        await db.commit()

        await process_billing_event(
            db,
            {
                "id": "evt_del_resub_1",
                "type": "customer.subscription.deleted",
                "data": {"object": {"id": "sub_old_1", "customer": "cus_resub_1"}},
            },
        )
        refreshed = await db.get(User, auth_user.id)
        assert refreshed.plan == "free"
        assert refreshed.subscription_status == "canceled"
        assert refreshed.stripe_subscription_id is None

        # Returning customer re-subscribes via Customer Portal (no checkout.session.completed).
        await process_billing_event(
            db,
            {
                "id": "evt_created_resub_2",
                "type": "customer.subscription.created",
                "data": {"object": {"id": "sub_new_2", "status": "active", "customer": "cus_resub_1"}},
            },
        )
        refreshed2 = await db.get(User, auth_user.id)
        assert refreshed2.plan == "pro"
        assert refreshed2.subscription_status == "active"
        assert refreshed2.stripe_subscription_id == "sub_new_2"


@pytest.mark.asyncio
async def test_out_of_order_subscription_created_links_via_metadata(auth_user):
    """P0-2b: First-time customer.subscription.created arriving before checkout.session.completed links user."""
    _processed_stripe_events.clear()
    async with TestSessionLocal() as db:
        await process_billing_event(
            db,
            {
                "id": "evt_ooo_sub_1",
                "type": "customer.subscription.created",
                "data": {
                    "object": {
                        "id": "sub_ooo_1",
                        "status": "active",
                        "customer": "cus_ooo_1",
                        "metadata": {"user_id": auth_user.id},
                    }
                },
            },
        )
        refreshed = await db.get(User, auth_user.id)
        assert refreshed.plan == "pro"
        assert refreshed.stripe_customer_id == "cus_ooo_1"
        assert refreshed.stripe_subscription_id == "sub_ooo_1"


@pytest.mark.asyncio
async def test_invoice_binding_paused_status_and_payment_succeeded(auth_user):
    """P0-2c: invoice.payment_failed binds to subscription, paused downgrades, invoice.payment_succeeded recovers."""
    _processed_stripe_events.clear()
    async with TestSessionLocal() as db:
        user = await db.get(User, auth_user.id)
        user.plan = "pro"
        user.subscription_status = "active"
        user.stripe_customer_id = "cus_inv_1"
        user.stripe_subscription_id = "sub_inv_1"
        await db.commit()

        # Wrong subscription id must not mark active user past_due.
        await process_billing_event(
            db,
            {
                "id": "evt_inv_wrong_1",
                "type": "invoice.payment_failed",
                "data": {"object": {"id": "in_1", "customer": "cus_inv_1", "subscription": "sub_other"}},
            },
        )
        assert (await db.get(User, auth_user.id)).subscription_status == "active"

        # Matching subscription marks past_due; invoice.payment_succeeded restores active.
        await process_billing_event(
            db,
            {
                "id": "evt_inv_fail_1",
                "type": "invoice.payment_failed",
                "data": {"object": {"id": "in_2", "customer": "cus_inv_1", "subscription": "sub_inv_1"}},
            },
        )
        assert (await db.get(User, auth_user.id)).subscription_status == "past_due"

        await process_billing_event(
            db,
            {
                "id": "evt_inv_ok_1",
                "type": "invoice.payment_succeeded",
                "data": {"object": {"id": "in_3", "customer": "cus_inv_1", "subscription": "sub_inv_1"}},
            },
        )
        restored = await db.get(User, auth_user.id)
        assert restored.subscription_status == "active"
        assert restored.plan == "pro"

        # Paused subscription downgrades plan to free.
        await process_billing_event(
            db,
            {
                "id": "evt_sub_paused_1",
                "type": "customer.subscription.updated",
                "data": {"object": {"id": "sub_inv_1", "status": "paused", "customer": "cus_inv_1"}},
            },
        )
        paused_user = await db.get(User, auth_user.id)
        assert paused_user.plan == "free"
        assert paused_user.subscription_status == "paused"


@pytest.mark.asyncio
async def test_charge_refunded_full_downgrades_partial_keeps_pro(auth_user):
    """P0-2d: Full charge.refunded resets to free; partial refund does not."""
    _processed_stripe_events.clear()
    async with TestSessionLocal() as db:
        user = await db.get(User, auth_user.id)
        user.plan = "pro"
        user.subscription_status = "active"
        user.stripe_customer_id = "cus_ref_1"
        user.stripe_subscription_id = "sub_ref_1"
        await db.commit()

        await process_billing_event(
            db,
            {
                "id": "evt_ref_partial",
                "type": "charge.refunded",
                "data": {"object": {"id": "ch_1", "customer": "cus_ref_1", "amount_refunded": 500, "refunded": False}},
            },
        )
        assert (await db.get(User, auth_user.id)).plan == "pro"

        await process_billing_event(
            db,
            {
                "id": "evt_ref_full",
                "type": "charge.refunded",
                "data": {"object": {"id": "ch_2", "customer": "cus_ref_1", "amount_refunded": 1900, "refunded": True}},
            },
        )
        refunded_user = await db.get(User, auth_user.id)
        assert refunded_user.plan == "free"
        assert refunded_user.subscription_status == "canceled"
        assert refunded_user.stripe_subscription_id is None


@pytest.mark.asyncio
async def test_billing_checkout_error_mapping_and_rate_limit(auth_client, monkeypatch):
    """P1-6: Stripe 4xx maps to 400 (not 500) and billing routes enforce rate limiting."""
    from app.services.billing import BillingUpstreamError

    with patch(
        "app.routers.billing.create_checkout_session",
        AsyncMock(side_effect=BillingUpstreamError(400, "invalid_request_error", "resource_missing", "No such customer")),
    ):
        res_400 = await auth_client.post("/api/billing/checkout")
    assert res_400.status_code == 400

    with patch(
        "app.routers.billing.create_checkout_session",
        AsyncMock(side_effect=BillingUpstreamError(500, "api_error", "", "Stripe down")),
    ):
        res_502 = await auth_client.post("/api/billing/checkout")
    assert res_502.status_code == 502

    with patch(
        "app.routers.billing.billing_limiter.acquire",
        AsyncMock(return_value=(False, 9)),
    ):
        res_429 = await auth_client.post("/api/billing/checkout")
    assert res_429.status_code == 429
    assert res_429.headers.get("retry-after") == "10"


@pytest.mark.asyncio
async def test_register_integrity_error_returns_409(client):
    """P0-6: Concurrent duplicate email IntegrityError returns 409 instead of 500."""
    await auth_limiter.clear()
    with patch("sqlalchemy.ext.asyncio.AsyncSession.commit", AsyncMock(side_effect=IntegrityError("stmt", {}, Exception("UNIQUE")))):
        res = await client.post(
            "/auth/register",
            json={"email": "race_dup@example.com", "password": "Password123!", "terms_accepted": True},
        )
    assert res.status_code == 409
    assert res.json().get("error_code") == "errors.auth.email_already_exists"


@pytest.mark.asyncio
async def test_2fa_rate_limit_copy_not_doubled(client, auth_user):
    """P1-10a: 2FA 429 detail must not repeat 'Please try again later. Please try again in N seconds.'."""
    token = create_2fa_pending_token(auth_user.id, session_version=1)
    client.cookies.set("deadhook_2fa_pending", token)
    with patch("app.routers.auth.auth_limiter.acquire", AsyncMock(return_value=(False, 7))):
        res = await client.post("/auth/2fa", json={"code": "000000"})
    assert res.status_code == 429
    detail = res.json()["detail"]
    assert "Please try again later. Please try again" not in detail
    assert "8" in detail


@pytest.mark.asyncio
async def test_oauth_state_plan_pro_and_unverified_link_redirect(client, auth_client, auth_user, monkeypatch):
    """P1-3 & P1-5: OAuth redirect/callback preserves plan=pro & 2FA ?next=, and unverified /link redirects cleanly."""
    from urllib.parse import parse_qs, urlparse

    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_test_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_test_secret")

    init_res = await client.get(
        "/auth/oauth/github?plan=pro&redirect=/endpoints-ui",
        follow_redirects=False,
    )
    assert init_res.status_code == 302
    auth_loc = urlparse(init_res.headers["location"])
    state_val = parse_qs(auth_loc.query)["state"][0]
    nonce_cookie = init_res.cookies.get("deadhook_oauth_nonce")
    assert nonce_cookie

    monkeypatch.setattr(
        "app.routers.auth.exchange_github_code",
        AsyncMock(
            return_value={
                "provider_user_id": "gh_round3_totp",
                "email": auth_user.email,
                "name": "Round 3 User",
            }
        ),
    )
    async with TestSessionLocal() as db:
        user = await db.get(User, auth_user.id)
        user.email_verified = True
        user.hashed_password = None
        user.is_totp_enabled = True
        # Public OAuth login only signs in an already-linked provider.
        db.add(
            OAuthAccount(
                user_id=user.id,
                provider="github",
                provider_user_id="gh_round3_totp",
                provider_email=user.email,
            )
        )
        await db.commit()

    client.cookies.set("deadhook_oauth_nonce", nonce_cookie)
    cb_res = await client.get(
        f"/auth/oauth/github/callback?code=ok&state={state_val}",
        follow_redirects=False,
    )
    assert cb_res.status_code == 302
    assert cb_res.headers["location"] == "/auth/2fa?next=%2Fendpoints-ui%3Fplan%3Dpro"

    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", True)
    async with TestSessionLocal() as db:
        user = await db.get(User, auth_user.id)
        user.email_verified = False
        await db.commit()

    res = await auth_client.post(
        "/auth/oauth/github/link",
        headers={"Accept": "application/json"},
        follow_redirects=False,
    )
    assert res.status_code == 403
    assert "verify_email_required" in res.text


@pytest.mark.asyncio
async def test_prod_docs_404_strict_csp_html_404_and_head_routes(client, auth_client, monkeypatch):
    """P0-7 & P1-3 & P1-10: Prod /docs 404 has strict CSP; JSON 404 is no-store; /events/missing renders HTML 404; HEAD works."""
    monkeypatch.setattr(settings, "DEBUG", False)
    docs_res = await client.get("/docs", headers={"Accept": "text/html"})
    csp = docs_res.headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
    assert "cdn.jsdelivr.net" not in csp

    json_404 = await client.get("/this-does-not-exist-404")
    assert json_404.status_code == 404
    assert json_404.headers.get("cache-control") == "no-store"

    ev_404 = await auth_client.get("/events/evt_does_not_exist", headers={"Accept": "text/html"})
    assert ev_404.status_code == 404
    assert "text/html" in ev_404.headers.get("content-type", "")

    for path in ("/", "/healthz", "/readyz", "/privacy", "/terms", "/robots.txt", "/sitemap.xml"):
        head_res = await client.head(path)
        assert head_res.status_code == 200, f"HEAD {path} returned {head_res.status_code}"


@pytest.mark.asyncio
async def test_public_header_unified_mobile_menu_and_guide_scroll_offsets(client):
    """P0-3 & P0-4 & P2-1: Unified public_header has lg:hidden mobile menu on / and /guide; h3 anchors have scroll-mt-24."""
    for path in ("/", "/es", "/fr", "/guide", "/tools"):
        res = await client.get(path)
        assert res.status_code == 200
        assert "data-mobile-nav-menu" in res.text
        assert "lg:hidden" in res.text

    guide_res = await client.get("/guide")
    for sec_id in ("section-1-1", "section-1-2", "section-1-3", "section-1-4"):
        assert f'id="{sec_id}" class="scroll-mt-24' in guide_res.text

    backoff_res = await client.get("/tools/backoff-calculator")
    assert backoff_res.status_code == 200
    assert 'class="dh-table-wrapper"' in backoff_res.text


@pytest.mark.asyncio
async def test_authenticated_ui_parity_edit_modal_and_event_detail_heading(auth_client, auth_user):
    """P1-2, P1-8, P1-9: Endpoints UI exposes Edit modal + Actions menu; event_detail puts h1 before any h2."""
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={"name": "Edit UI EP", "slug": "edit-ui-ep", "target_url": "https://example.com/hook"},
    )
    assert ep_res.status_code == 201
    ep_id = ep_res.json()["id"]

    ui_res = await auth_client.get("/endpoints-ui")
    assert ui_res.status_code == 200
    assert 'id="edit-endpoint-modal"' in ui_res.text
    assert 'data-card-actions-menu' in ui_res.text
    assert 'data-action="open-edit-ep"' in ui_res.text
    assert 'id="transform-modal-error"' in ui_res.text
    assert 'id="schema-modal-error"' in ui_res.text

    from app.models import Endpoint, EventStatus, WebhookEvent

    async with TestSessionLocal() as db:
        db.add(
            WebhookEvent(
                id="evt_heading_check",
                endpoint_id=ep_id,
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.DELIVERED,
            )
        )
        await db.commit()

    ev_res = await auth_client.get("/events/evt_heading_check")
    assert ev_res.status_code == 200
    h1_pos = ev_res.text.find("<h1 ")
    h2_pos = ev_res.text.find("<h2 ")
    assert h1_pos != -1 and (h2_pos == -1 or h1_pos < h2_pos)


def test_js_otp_reenable_and_transform_unknown_action_validation():
    """P0-5 & YELLOW-4: page-otp-login.js re-enables otpInput; page-tool-transform.js rejects unknown actions."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    otp_js = (root / "app" / "static" / "js" / "page-otp-login.js").read_text(encoding="utf-8")
    assert "otpInput.disabled = remainingAttempts === 0;" in otp_js

    tf_js = (root / "app" / "static" / "js" / "page-tool-transform.js").read_text(encoding="utf-8")
    assert "err_unknown_action" in tf_js


@pytest.mark.asyncio
async def test_legal_localized_jurisdiction_and_tax_copy(client):
    """P0-2a & P2: Terms reflect conditional tax collection and localized US jurisdiction on non-EN pages."""
    terms_en = await client.get("/terms")
    assert terms_en.status_code == 200
    assert "exclusive of taxes" in terms_en.text
    assert "Once a downgrade or cancellation takes effect" in terms_en.text

    priv_es = await client.get("/es/privacy")
    assert priv_es.status_code == 200
    assert "Estados Unidos" in priv_es.text
    assert "United States" not in priv_es.text

    priv_fr = await client.get("/fr/privacy")
    assert priv_fr.status_code == 200
    assert "les États-Unis" in priv_fr.text
    assert "en les États-Unis" not in priv_fr.text

    priv_nl = await client.get("/nl/privacy")
    assert priv_nl.status_code == 200
    assert "de Verenigde Staten" in priv_nl.text
