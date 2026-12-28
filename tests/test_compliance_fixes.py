"""Tests for the 6 legal-compliance and security alignment fixes."""

import re
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from sqlalchemy import select, update

from app import database
from app.config import settings
from app.models import (
    ApiKey,
    DeliveryAttempt,
    EmailOtp,
    Endpoint,
    EndpointDestination,
    EventStatus,
    OAuthAccount,
    PayloadSchemaDrift,
    PayloadSchemaField,
    User,
    WebhookEvent,
    utcnow,
)
from app.services.audit import AuditEventType
from app.services.auth import (
    generate_api_key,
    generate_totp_code,
    generate_totp_secret,
    hash_password,
)
from app.services.dispatcher import dispatch_event
from app.services.mtls import get_default_ssl_context
from app.services.partition import drop_expired_partitions
from app.services.ssrf import resolve_and_validate, validate_target_url


@pytest.mark.asyncio
async def test_account_deletion_validation_and_stripe_fail_closed(
    auth_client,
    auth_user,
    monkeypatch,
):
    """Verify CSRF, email, password, 2FA, and Stripe fail-closed checks on DELETE /api/auth/account."""
    monkeypatch.setattr(
        "app.routers.auth.auth_limiter.acquire",
        AsyncMock(return_value=(True, 0.0)),
    )
    # 1. Missing CSRF header -> 403
    saved_csrf = auth_client.headers.pop("X-Requested-With", None)
    try:
        res_no_csrf = await auth_client.request(
            "DELETE",
            "/api/auth/account",
            json={"confirm_email": auth_user.email, "password": "Password123!"},
        )
        assert res_no_csrf.status_code == 403
        assert "CSRF" in res_no_csrf.json()["detail"]
    finally:
        if saved_csrf is not None:
            auth_client.headers["X-Requested-With"] = saved_csrf

    csrf = {"X-Requested-With": "XMLHttpRequest"}

    # 2. Wrong confirmation email -> 400
    res_bad_email = await auth_client.request(
        "DELETE",
        "/api/auth/account",
        headers=csrf,
        json={"confirm_email": "wrong@example.com", "password": "Password123!"},
    )
    assert res_bad_email.status_code == 400

    # 3. Wrong password -> 403 (not 401 so UI does not show session-expired banner)
    res_bad_pw = await auth_client.request(
        "DELETE",
        "/api/auth/account",
        headers=csrf,
        json={"confirm_email": auth_user.email, "password": "WrongPassword999"},
    )
    assert res_bad_pw.status_code == 403

    # 4. Enable 2FA and verify wrong TOTP fails with 403
    totp_secret = generate_totp_secret()
    async with database.AsyncSessionLocal() as session:
        user_row = await session.scalar(select(User).where(User.id == auth_user.id))
        user_row.is_totp_enabled = True
        user_row.totp_secret = totp_secret
        user_row.stripe_subscription_id = "sub_live_fail"
        user_row.subscription_status = "active"
        await session.commit()

    res_bad_totp = await auth_client.request(
        "DELETE",
        "/api/auth/account",
        headers=csrf,
        json={
            "confirm_email": auth_user.email,
            "password": "Password123!",
            "totp_code": "000000",
        },
    )
    assert res_bad_totp.status_code == 403

    # 5. Stripe 500 fails closed with 502 and leaves user + subscription intact
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_live_test")
    valid_code = generate_totp_code(totp_secret)
    with patch.object(
        httpx.AsyncClient,
        "delete",
        new=AsyncMock(return_value=httpx.Response(500, text="stripe down")),
    ):
        res_stripe_fail = await auth_client.request(
            "DELETE",
            "/api/auth/account",
            headers=csrf,
            json={
                "confirm_email": auth_user.email,
                "password": "Password123!",
                "totp_code": valid_code,
            },
        )
    assert res_stripe_fail.status_code == 502

    async with database.AsyncSessionLocal() as session:
        still_there = await session.scalar(select(User).where(User.id == auth_user.id))
        assert still_there is not None


@pytest.mark.asyncio
async def test_account_deletion_cascades_all_data_and_cancels_stripe(
    auth_client,
    auth_user,
    monkeypatch,
):
    """Verify full cascade delete, Stripe cancel (including 404), socket close, and audit log."""
    monkeypatch.setattr(
        "app.routers.auth.auth_limiter.acquire",
        AsyncMock(return_value=(True, 0.0)),
    )
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_live_test")
    async with database.AsyncSessionLocal() as session:
        user_row = await session.scalar(select(User).where(User.id == auth_user.id))
        user_row.plan = "pro"
        user_row.stripe_customer_id = "cus_live_del"
        user_row.stripe_subscription_id = "sub_live_del"
        user_row.subscription_status = "active"

        ep = Endpoint(
            user_id=auth_user.id,
            name="Delete Cascade EP",
            slug="delete-cascade-ep",
            target_url="https://example.com/hook",
        )
        session.add(ep)
        await session.flush()

        dst = EndpointDestination(
            endpoint_id=ep.id,
            name="Delete Cascade Dst",
            target_url="https://example.com/dst",
        )
        session.add(dst)

        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=b'{"ok":true}',
            status=EventStatus.DELIVERED,
        )
        session.add(evt)
        await session.flush()

        att = DeliveryAttempt(
            event_id=evt.id,
            event_created_at=evt.created_at,
            attempt_number=1,
            target_url=ep.target_url,
            is_success=True,
        )
        session.add(att)
        session.add(
            PayloadSchemaField(
                endpoint_id=ep.id,
                field_path="ok",
                types="bool",
                first_seen=utcnow(),
                last_seen=utcnow(),
                seen_count=1,
            )
        )
        session.add(
            PayloadSchemaDrift(
                endpoint_id=ep.id,
                event_id=evt.id,
                change_type="field_added",
                field_path="ok",
                detected_at=utcnow(),
            )
        )
        _, key_hash, key_prefix = generate_api_key()
        session.add(
            ApiKey(
                user_id=auth_user.id,
                name="Temp Key",
                key_hash=key_hash,
                key_prefix=key_prefix,
            )
        )
        session.add(
            OAuthAccount(
                user_id=auth_user.id,
                provider="github",
                provider_user_id="gh_del_1",
                provider_email=auth_user.email,
            )
        )
        session.add(
            EmailOtp(
                user_id=auth_user.id,
                email=auth_user.email,
                code_hash="a" * 64,
                purpose="login",
                expires_at=utcnow(),
            )
        )
        await session.commit()
        ep_id = ep.id

    with (
        patch.object(
            httpx.AsyncClient,
            "delete",
            new=AsyncMock(return_value=httpx.Response(404, json={"error": "missing"})),
        ) as mock_stripe_del,
        patch("app.routers.auth._disconnect_user_sockets", new=AsyncMock()) as mock_ws,
        patch("app.routers.auth.record_audit_event") as mock_audit,
    ):
        res = await auth_client.request(
            "DELETE",
            "/api/auth/account",
            headers={"X-Requested-With": "XMLHttpRequest"},
            json={
                "confirm_email": auth_user.email.upper(),
                "password": "Password123!",
            },
        )

    assert res.status_code == 200
    assert mock_stripe_del.await_count == 1
    mock_ws.assert_awaited_once_with(auth_user.id)
    assert any(
        c.kwargs.get("event_type") == AuditEventType.ACCOUNT_DELETED
        for c in mock_audit.call_args_list
    )
    set_cookies = " ".join(res.headers.get_list("set-cookie"))
    assert settings.SESSION_COOKIE_NAME in set_cookies

    async with database.AsyncSessionLocal() as session:
        assert await session.scalar(select(User).where(User.id == auth_user.id)) is None
        assert await session.scalar(select(Endpoint).where(Endpoint.id == ep_id)) is None
        assert await session.scalar(select(WebhookEvent).where(WebhookEvent.endpoint_id == ep_id)) is None
        assert await session.scalar(select(DeliveryAttempt).where(DeliveryAttempt.target_url == "https://example.com/hook")) is None
        assert await session.scalar(select(ApiKey).where(ApiKey.user_id == auth_user.id)) is None
        assert await session.scalar(select(OAuthAccount).where(OAuthAccount.user_id == auth_user.id)) is None
        assert await session.scalar(select(EmailOtp).where(EmailOtp.user_id == auth_user.id)) is None


@pytest.mark.asyncio
async def test_oauth_only_user_can_delete_account_without_password(auth_client, auth_user):
    """Verify an OAuth-only user (no local password) can delete their account."""
    async with database.AsyncSessionLocal() as session:
        await session.execute(
            update(User).where(User.id == auth_user.id).values(hashed_password=None)
        )
        await session.commit()

    res = await auth_client.request(
        "DELETE",
        "/api/auth/account",
        headers={"X-Requested-With": "XMLHttpRequest"},
        json={"confirm_email": auth_user.email},
    )
    assert res.status_code == 200


@pytest.mark.asyncio
async def test_tls_minimum_version_and_production_https_enforcement(monkeypatch):
    """Verify TLS 1.2+ minimum version and production HTTPS-only target scheme enforcement."""
    ctx = get_default_ssl_context()
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)
    assert settings.is_production is True

    with pytest.raises(ValueError, match="Plain HTTP target URLs are not permitted in production"):
        validate_target_url("http://hooks.example.com/webhook")

    with pytest.raises(ValueError, match="Plain HTTP target URLs are not permitted in production"):
        await resolve_and_validate("http://hooks.example.com/webhook")

    assert validate_target_url("tunnel://my-ep") == "tunnel://my-ep"


@pytest.mark.asyncio
async def test_signing_secret_encrypted_at_rest_and_fails_closed(setup_test_db):
    """Verify Endpoint.signing_secret encrypts with DHG1 and fails closed on corruption."""
    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="Encrypted Sig EP",
            slug="encrypted-sig-ep",
            target_url="https://example.com/webhook",
            signing_secret="s" * 32,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        assert ep._signing_secret_legacy is None
        assert ep.signing_secret_encrypted is not None
        assert ep.signing_secret_encrypted.startswith(b"DHG1")
        assert ep.signing_secret == "s" * 32

        # Corrupt the ciphertext and verify dispatch fails closed to DLQ without sending.
        ep.signing_secret_encrypted = b"DHG1" + b"\x00" * 40
        evt = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=b'{"test":1}',
            status=EventStatus.PENDING,
        )
        session.add(evt)
        await session.commit()
        await session.refresh(evt)
        evt_id = evt.id

    with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_send:
        async with database.AsyncSessionLocal() as session:
            ok, err = await dispatch_event(session, evt_id)

    assert ok is False
    assert "signing secret" in err.lower()
    assert mock_send.await_count == 0


@pytest.mark.asyncio
async def test_drop_expired_partitions_skips_inflight_rows():
    """Verify expired partitions with pending/retrying rows are skipped before detach/drop."""
    session = AsyncMock()
    session.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    table_list_res = MagicMock()
    table_list_res.fetchall.return_value = [("webhook_events_y2020m01",)]

    inflight_present_res = MagicMock()
    inflight_present_res.scalar_one_or_none.return_value = 1

    ok_res = MagicMock()
    session.execute = AsyncMock(
        side_effect=[
            table_list_res,
            ok_res,
            ok_res,
            ok_res,
            inflight_present_res,
            ok_res,
        ]
    )
    dropped = await drop_expired_partitions(session, retention_months=4)
    assert dropped == []
    assert session.commit.await_count == 0

    # When no in-flight rows exist, the partition is detached and dropped.
    inflight_empty_res = MagicMock()
    inflight_empty_res.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(
        side_effect=[
            table_list_res,
            ok_res,
            ok_res,
            ok_res,
            inflight_empty_res,
            ok_res,
            ok_res,
            ok_res,
            ok_res,
        ]
    )
    dropped_ok = await drop_expired_partitions(session, retention_months=4)
    assert dropped_ok == ["webhook_events_y2020m01"]
    assert session.commit.await_count == 1


@pytest.mark.asyncio
async def test_terms_and_privacy_effective_dates_and_disclosures(client):
    """Verify /terms and /privacy share one effective date and state all technical disclosures."""
    terms_html = (await client.get("/terms")).text
    privacy_html = (await client.get("/privacy")).text

    terms_date = re.search(r"Effective Date:\s*([^·<]+)", terms_html)
    privacy_date = re.search(r"Effective Date:\s*([^·<]+)", privacy_html)
    assert terms_date and privacy_date
    assert terms_date.group(1).strip() == privacy_date.group(1).strip()

    assert "1 active secondary fan-out destination" in terms_html
    assert "10 active fan-out destinations" in terms_html
    assert "manually resolved" in terms_html.lower()

    for expected in (
        "TLS 1.2 / 1.3",
        "Railway",
        "deadhook_session",
        "deadhook_2fa_pending",
        "deadhook_oauth_nonce",
        "dh_flash",
        "DELETE /api/auth/account",
        "manually resolved",
        "ALERT_WEBHOOK_URL",
        "14 rolling snapshots",
    ):
        assert expected in privacy_html
