"""Regression tests for the Round 5 audit remediation.

Each test names the finding it covers and proves the exploit or bug is
blocked at the real call site.
"""

from unittest.mock import AsyncMock, patch

import asyncio
import json
import pathlib
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.models import (
    DeliveryAttempt,
    Endpoint,
    EventStatus,
    OAuthAccount,
    User,
    WebhookEvent,
)
from app.services.auth import create_session_token, hash_password
from app.services.dispatcher import dispatch_event, prepare_forward_headers
from app.services.oauth import create_oauth_state
from tests.conftest import TestSessionLocal


# ---------------------------------------------------------------------------
# F-01: unbounded response decompression (httpx MultiDecoder)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f01_dispatch_reads_raw_body_and_requests_identity(auth_user):
    """Dispatcher asks for identity encoding and never decodes the body."""
    inbound = {
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip, gzip, gzip",
    }
    prepared = prepare_forward_headers(inbound, "evt_f01", 1, False)
    lowered = {k.lower(): v for k, v in prepared.items()}
    assert lowered["accept-encoding"] == "identity"

    async with TestSessionLocal() as session:
        session.add(
            Endpoint(
                id="ep_f01",
                user_id=auth_user.id,
                name="F01 Endpoint",
                slug="f01-endpoint",
                target_url="https://httpbin.local/bomb",
                timeout_sec=5.0,
            )
        )
        session.add(
            WebhookEvent(
                id="evt_f01",
                endpoint_id="ep_f01",
                http_method="POST",
                headers=inbound,
                raw_payload=b'{"ping": true}',
                status=EventStatus.PENDING,
            )
        )
        await session.commit()

    captured = {}
    raw_body = b"\x1f\x8b\x08\x00nested-gzip-bomb"

    class BombResponse:
        status_code = 200
        headers = {"Content-Encoding": "gzip, gzip, gzip", "Content-Type": "text/plain"}
        reason_phrase = "OK"

        async def aiter_bytes(self):
            raise AssertionError("dispatcher must not call aiter_bytes()")
            yield b""  # pragma: no cover

        async def aiter_raw(self):
            yield raw_body

        async def aclose(self):
            pass

    async def fake_send(self, request, *, stream=False, **kwargs):
        captured["headers"] = {k.lower(): v for k, v in request.headers.items()}
        return BombResponse()

    with patch.object(httpx.AsyncClient, "send", new=fake_send):
        async with TestSessionLocal() as session:
            await dispatch_event(session, "evt_f01")

    assert captured["headers"]["accept-encoding"] == "identity"
    async with TestSessionLocal() as session:
        attempt = (
            await session.execute(
                select(DeliveryAttempt).where(DeliveryAttempt.event_id == "evt_f01")
            )
        ).scalar_one()
        assert attempt.is_success is True
        assert attempt.response_body == raw_body.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# F-02: public OAuth login must not auto-link a verified passwordless account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f02_public_oauth_login_refuses_verified_passwordless_account(
    client, monkeypatch, setup_test_db
):
    """A verified passwordless account must not be auto-linked on login."""
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh_id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh_secret")

    async with TestSessionLocal() as session:
        session.add(
            User(
                id="usr_f02_passwordless",
                email="passwordless@example.com",
                hashed_password=None,
                is_active=True,
                email_verified=True,
                session_version=1,
            )
        )
        await session.commit()

    async def fake_exchange(code, redirect_uri):
        return {
            "provider": "github",
            "provider_user_id": "gh_f02_attacker",
            "email": "passwordless@example.com",
            "name": "Attacker",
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
    assert resp.headers["location"] == "/login?error=oauth_email_exists_password"
    assert settings.session_cookie_name not in resp.cookies
    async with TestSessionLocal() as session:
        links = (
            await session.execute(
                select(OAuthAccount).where(
                    OAuthAccount.provider_user_id == "gh_f02_attacker"
                )
            )
        ).scalars().all()
        assert links == []


# ---------------------------------------------------------------------------
# F-03: tunnel frame writes are bounded (no unbounded hold of a dispatch slot)
# ---------------------------------------------------------------------------


class _StalledWebSocket:
    """WebSocket double whose send_text never completes."""

    async def send_text(self, text: str) -> None:
        await asyncio.Event().wait()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass


@pytest.mark.asyncio
async def test_f03_tunnel_frame_write_is_bounded():
    """A stalled tunnel client cannot block dispatch or ping past its deadline."""
    from app.services.tunnel import TunnelManager

    manager = TunnelManager()
    stalled = _StalledWebSocket()
    monitor_id = await manager.register_client(
        "ep_f03_monitor", stalled, mode="monitor", user_id="usr_f03"
    )
    forward_id = await manager.register_client(
        "ep_f03_forward", _StalledWebSocket(), mode="forward", user_id="usr_f03"
    )

    started = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await manager.dispatch_to_tunnel(
            endpoint_id="ep_f03_forward",
            event_id="evt_f03",
            http_method="POST",
            headers={},
            query_params={},
            raw_payload=b"{}",
            timeout_sec=0.3,
        )
    assert time.monotonic() - started < 2.0
    assert manager.has_active_forwarder("ep_f03_forward") is False

    started = time.monotonic()
    await manager.handle_client_message("ep_f03_monitor", monitor_id, {"type": "ping"})
    assert time.monotonic() - started < 2.0

    started = time.monotonic()
    await manager.broadcast_monitor_event("ep_f03_monitor", {"event_id": "evt_f03"})
    assert time.monotonic() - started < 2.0
    assert forward_id  # the stalled forwarder was registered before the timeout


# ---------------------------------------------------------------------------
# F-04: extract_root must not deep-copy per rule; sandbox runs off-loop
# ---------------------------------------------------------------------------


def test_f04_extract_root_does_not_recopy_per_rule(monkeypatch):
    """Stacked extract_root rules copy the payload once, not once per rule."""
    from app.services import transform as transform_module

    real_deepcopy = transform_module.copy.deepcopy
    calls = []

    def counting_deepcopy(obj, *args, **kwargs):
        calls.append(type(obj).__name__)
        return real_deepcopy(obj, *args, **kwargs)

    monkeypatch.setattr(transform_module.copy, "deepcopy", counting_deepcopy)

    payload = {"root": {"nested": {"value": 42}}, "other": 1}
    rules = [{"action": "extract_root", "path": "root"}] * 31
    out, modified, err = transform_module.apply_transformations(payload, rules)

    assert err is None
    assert modified is True
    assert json.loads(out.decode("utf-8")) == {"nested": {"value": 42}}
    # One copy of the caller's input object; no copy inside the rule loop.
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_f04_transform_sandbox_runs_outside_event_loop_thread(
    auth_client, monkeypatch
):
    """POST /api/transform/test applies rules in a worker thread."""
    import threading

    from app.services import transform as transform_module

    main_thread = threading.get_ident()
    seen_threads = []
    real_apply = transform_module.apply_transformations

    def recording_apply(*args, **kwargs):
        seen_threads.append(threading.get_ident())
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(transform_module, "apply_transformations", recording_apply)

    res = await auth_client.post(
        "/api/transform/test",
        json={
            "payload": {"user": {"email": "a@example.com"}},
            "rules": [{"action": "extract_root", "path": "user"}],
        },
    )
    assert res.status_code == 200
    assert seen_threads and seen_threads[0] != main_thread


# ---------------------------------------------------------------------------
# F-05: lease fencing in phase 3 and slot-aware retry claims
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f05_phase3_fence_rejects_overwritten_lease(auth_user):
    """A worker whose lease was re-claimed cannot overwrite the new owner."""
    from app.services.dispatcher import dispatch_event_detached
    from app.models import utcnow

    async with TestSessionLocal() as session:
        session.add(
            Endpoint(
                id="ep_f05",
                user_id=auth_user.id,
                name="F05 Endpoint",
                slug="f05-endpoint",
                target_url="https://httpbin.local/f05",
                timeout_sec=5.0,
            )
        )
        session.add(
            WebhookEvent(
                id="evt_f05",
                endpoint_id="ep_f05",
                http_method="POST",
                headers={"Content-Type": "application/json"},
                raw_payload=b'{"ping": true}',
                status=EventStatus.PENDING,
                next_retry_at=None,
            )
        )
        await session.commit()

    async def fake_send(self, request, *, stream=False, **kwargs):
        from sqlalchemy import update as sa_update

        # Another worker re-claims the row during this worker's HTTP call.
        async with TestSessionLocal() as other:
            await other.execute(
                sa_update(WebhookEvent)
                .where(WebhookEvent.id == "evt_f05")
                .values(next_retry_at=utcnow() + timedelta(seconds=510))
            )
            await other.commit()
        return httpx.Response(200, content=b"ok")

    with patch.object(httpx.AsyncClient, "send", new=fake_send):
        ok, err = await dispatch_event_detached("evt_f05")

    assert ok is False
    assert err == "Event state changed during dispatch"
    async with TestSessionLocal() as session:
        attempts = (
            await session.execute(
                select(DeliveryAttempt).where(DeliveryAttempt.event_id == "evt_f05")
            )
        ).scalars().all()
        assert attempts == []


@pytest.mark.asyncio
async def test_f05_free_slots_include_broker_permits_and_lease_release(auth_user):
    """Slot count reflects every holder, and a stopped worker releases its lease."""
    from app.services.queue import free_dispatch_slots, get_shared_dispatch_semaphore
    from app.services.worker import RetryWorker, release_event_lease

    max_slots = settings.BUILTIN_MAX_DISPATCH_CONCURRENCY
    sem = get_shared_dispatch_semaphore()
    assert free_dispatch_slots(max_slots) == max_slots
    for _ in range(max_slots):
        await sem.acquire()
    try:
        assert free_dispatch_slots(max_slots) == 0
    finally:
        for _ in range(max_slots):
            sem.release()

    async with TestSessionLocal() as session:
        session.add(
            WebhookEvent(
                id="evt_f05_lease",
                endpoint_id="ep_missing_ok",
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.RETRYING,
                next_retry_at=datetime.now(timezone.utc) + timedelta(seconds=510),
            )
        )
        await session.commit()

    worker = RetryWorker()
    worker.is_running = False
    await worker._dispatch_claimed_retry("evt_f05_lease")

    async with TestSessionLocal() as session:
        row = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == "evt_f05_lease")
        )
        assert row.next_retry_at is not None
        lease = row.next_retry_at
        if lease.tzinfo is None:
            lease = lease.replace(tzinfo=timezone.utc)
        assert lease <= datetime.now(timezone.utc) + timedelta(seconds=1)


# ---------------------------------------------------------------------------
# F-06: replayed events age out by last_replayed_at, not updated_at
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f06_replayed_event_ages_out_despite_lease_updated_at(auth_user, monkeypatch):
    """A replayed event whose updated_at is fresh still ages out."""
    from app.services import worker as worker_module
    from app.services.worker import RetryWorker

    monkeypatch.setattr(worker_module, "AsyncSessionLocal", TestSessionLocal)

    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as session:
        session.add(
            Endpoint(
                id="ep_f06",
                user_id=auth_user.id,
                name="F06 Endpoint",
                slug="f06-endpoint",
                target_url="https://httpbin.local/f06",
            )
        )
        session.add(
            WebhookEvent(
                id="evt_f06_old_replay",
                endpoint_id="ep_f06",
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.RETRYING,
                manual_replay_count=1,
                last_replayed_at=now - timedelta(days=2),
                next_retry_at=now - timedelta(seconds=5),
                updated_at=now,
            )
        )
        session.add(
            WebhookEvent(
                id="evt_f06_fresh_replay",
                endpoint_id="ep_f06",
                http_method="POST",
                headers={},
                raw_payload=b"{}",
                status=EventStatus.RETRYING,
                manual_replay_count=1,
                last_replayed_at=now,
                next_retry_at=now - timedelta(seconds=5),
                updated_at=now - timedelta(days=30),
            )
        )
        await session.commit()

    worker = RetryWorker()
    worker.is_running = True
    await worker._fetch_and_claim_due_retries(5, run_aging=True)

    async with TestSessionLocal() as session:
        aged = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == "evt_f06_old_replay")
        )
        fresh = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == "evt_f06_fresh_replay")
        )
        assert aged.status == EventStatus.DEAD_LETTER
        # The fresh replay's old updated_at must not age it out.
        assert fresh.status != EventStatus.DEAD_LETTER


# ---------------------------------------------------------------------------
# F-07: a paid checkout replaces a non-entitled subscription
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f07_paid_events_replace_incomplete_or_unpaid_subscription(auth_user):
    """Paid checkout and live subscription events replace non-entitled ones."""
    from app.services.billing import process_billing_event, reset_billing_state

    reset_billing_state()
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.plan = "free"
        user.subscription_status = "incomplete"
        user.stripe_customer_id = "cus_f07"
        user.stripe_subscription_id = "sub_old"
        await session.commit()

    checkout_event = {
        "id": "evt_f07_checkout",
        "type": "checkout.session.completed",
        "created": 1700000000,
        "data": {
            "object": {
                "mode": "subscription",
                "subscription": "sub_new",
                "payment_status": "paid",
                "customer": "cus_f07",
                "client_reference_id": auth_user.id,
            }
        },
    }
    async with TestSessionLocal() as session:
        await process_billing_event(session, checkout_event)

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.plan == "pro"
        assert user.subscription_status == "active"
        assert user.stripe_subscription_id == "sub_new"

    # An unpaid stored subscription must also be replaceable by a live one.
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.plan = "free"
        user.subscription_status = "unpaid"
        user.stripe_subscription_id = "sub_unpaid"
        await session.commit()

    sub_event = {
        "id": "evt_f07_sub",
        "type": "customer.subscription.created",
        "created": 1700000100,
        "data": {
            "object": {
                "id": "sub_live",
                "customer": "cus_f07",
                "status": "active",
                "metadata": {"user_id": auth_user.id},
            }
        },
    }
    async with TestSessionLocal() as session:
        await process_billing_event(session, sub_event)

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.plan == "pro"
        assert user.stripe_subscription_id == "sub_live"


# ---------------------------------------------------------------------------
# F-08: Stripe Redis state helpers fail closed outside DEBUG
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f08_stripe_state_helpers_fail_closed_when_redis_fails(monkeypatch):
    """A Redis fault in production raises so Stripe retries the event."""
    from app.services import billing as billing_module
    from app.services import redis_client as redis_module

    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(settings, "DEBUG", False)

    def broken_client():
        raise ConnectionError("redis down")

    monkeypatch.setattr(redis_module, "get_redis_client", broken_client)

    with pytest.raises(RuntimeError):
        await billing_module._is_duplicate_stripe_event_async("evt_f08_dedup")
    with pytest.raises(RuntimeError):
        await billing_module._mark_stripe_event_processed_async("evt_f08_mark")
    with pytest.raises(RuntimeError):
        await billing_module._is_subscription_terminated_async("sub_f08_term")
    with pytest.raises(RuntimeError):
        await billing_module._mark_subscription_terminated_async("sub_f08_mark")
    with pytest.raises(RuntimeError):
        await billing_module._get_last_event_ts_async("usr_f08")
    with pytest.raises(RuntimeError):
        await billing_module._record_last_event_ts_async("usr_f08", 1700000200)

    # A missing client is also a failure, not an empty answer.
    monkeypatch.setattr(redis_module, "get_redis_client", lambda: None)
    with pytest.raises(RuntimeError):
        await billing_module._is_duplicate_stripe_event_async("evt_f08_none")
    billing_module.reset_billing_state()


# ---------------------------------------------------------------------------
# F-09: unverified accounts cannot start billing; reclaim clears Stripe fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f09_unverified_account_cannot_start_billing_and_reclaim_clears_stripe(
    auth_user, monkeypatch
):
    """Checkout and portal require a verified email; reclaim severs Stripe."""
    from app.main import app
    from app.routers.auth import _reclaim_unverified_account

    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", True)
    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.email_verified = False
        await session.commit()

    token = create_session_token(auth_user.id, session_version=auth_user.session_version)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={settings.SESSION_COOKIE_NAME: token},
        headers={"X-Requested-With": "XMLHttpRequest"},
    ) as billing_client:
        for path in ("/api/billing/checkout", "/api/billing/portal"):
            res = await billing_client.post(path)
            assert res.status_code == 403, path
            assert res.json().get("error_code") == "errors.api.verify_email_required"

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        user.stripe_customer_id = "cus_squatter_f09"
        user.stripe_subscription_id = "sub_squatter_f09"
        user.plan = "pro"
        user.subscription_status = "active"
        user.full_name = "Squatter"
        await session.commit()

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        await _reclaim_unverified_account(session, user, clear_password=True)
        await session.commit()

    async with TestSessionLocal() as session:
        user = await session.get(User, auth_user.id)
        assert user.email_verified is True
        assert user.stripe_customer_id is None
        assert user.stripe_subscription_id is None
        assert user.plan == "free"
        assert user.full_name is None


# ---------------------------------------------------------------------------
# F-10: UVICORN_WORKERS counts as a worker process count
# ---------------------------------------------------------------------------


def test_f10_uvicorn_workers_env_triggers_multi_worker_guard(monkeypatch):
    """UVICORN_WORKERS=4 with local backends is refused, like WEB_CONCURRENCY."""
    from pydantic import ValidationError

    from app.config import Settings

    monkeypatch.setenv("UVICORN_WORKERS", "4")
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DEBUG=False,
            DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/deadhook",
            SECRET_KEY="s" * 40,
            PAYLOAD_ENCRYPTION_KEY="k" * 40,
            ALLOWED_HOSTS=["prod.deadhook.test"],
            BASE_URL="https://prod.deadhook.test",
            METRICS_SECRET_TOKEN="prod_metrics_secret_123",
            ALLOW_PRIVATE_TARGETS=False,
            COOKIE_SECURE=True,
            ENCRYPT_PAYLOADS_AT_REST=True,
            EMAIL_PROVIDER="none",
            QUEUE_BACKEND="builtin",
            STATE_BACKEND="memory",
            PROCESS_MODE="server",
            WEB_CONCURRENCY=1,
        )

    monkeypatch.setenv("UVICORN_WORKERS", "1")
    config = Settings(_env_file=None, DEBUG=True, WEB_CONCURRENCY=1)
    assert config.effective_web_concurrency == 1


# ---------------------------------------------------------------------------
# F-11: form parsing in dedup and schema extraction is capped
# ---------------------------------------------------------------------------


def test_f11_form_parsing_is_field_capped():
    """A '&'-packed form body yields no key and no schema instead of a stall."""
    from app.services.deduplication import extract_idempotency_key
    from app.services.schema_extractor import extract_payload_schema

    huge_form = b"&".join(b"f%d=v" % i for i in range(5000))
    assert (
        extract_idempotency_key(
            provider="twilio", headers={}, payload=huge_form
        )
        is None
    )
    assert (
        extract_payload_schema(huge_form, "application/x-www-form-urlencoded")
        is None
    )

    small_form = b"MessageSid=SM123&From=%2B1555"
    assert (
        extract_idempotency_key(provider="twilio", headers={}, payload=small_form)
        == "SM123"
    )
    schema = extract_payload_schema(small_form, "application/x-www-form-urlencoded")
    assert schema is not None and "MessageSid" in schema


# ---------------------------------------------------------------------------
# F-12: DLQ alert cooldown key is the endpoint key, not name + URL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f12_dlq_alert_cooldown_ignores_renamed_endpoint(monkeypatch):
    """Renaming an endpoint cannot bypass its DLQ alert cooldown."""
    from app.services import alert as alert_module
    from app.services import dispatcher as dispatcher_module

    alert_module.clear_dlq_alert_cooldowns()
    monkeypatch.setattr(settings, "ALERT_WEBHOOK_URL", "https://alerts.example.com/hook")
    sent = []

    async def fake_post(payload, label, *, return_validation_status=False):
        sent.append(payload)
        return True

    monkeypatch.setattr(alert_module, "_post_alert_webhook", fake_post)
    key = "ep_ep_f12"
    first = await alert_module.send_dead_letter_alert(
        "evt_f12_1", "Name A", "https://t.example/x?a=1", 1, 400, "e", cooldown_key=key
    )
    second = await alert_module.send_dead_letter_alert(
        "evt_f12_2", "Renamed B", "https://t.example/x?a=2", 1, 400, "e", cooldown_key=key
    )
    other = await alert_module.send_dead_letter_alert(
        "evt_f12_3", "Other", "https://t.example/x?a=1", 1, 400, "e", cooldown_key="ep_other"
    )
    assert (first, second, other) == (True, False, True)

    captured = {}

    async def fake_alert(*args, **kwargs):
        captured["kwargs"] = kwargs
        return True

    monkeypatch.setattr(dispatcher_module, "send_dead_letter_alert", fake_alert)
    task = dispatcher_module._schedule_dead_letter_alert(
        "evt_f12_4", "Name", "https://x.example", 1, 400, "err", cooldown_key=key
    )
    await task
    assert captured["kwargs"]["cooldown_key"] == key


# ---------------------------------------------------------------------------
# F-13: SSRF URL validation rejects control characters and invalid ports
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f13_ssrf_rejects_control_chars_and_invalid_ports():
    """IP-literal URLs cannot carry CR/LF or an out-of-range port."""
    from app.services.ssrf import (
        SSRFValidationError,
        resolve_and_validate_target_url,
        validate_proxy_url,
        validate_target_url,
    )

    bad_urls = [
        "https://93.184.216.34:99999/hook",
        "https://93.184.216.34:0/hook",
        "https://93.184.216.34/hook\r\nX-Injected: 1",
    ]
    for url in bad_urls:
        with pytest.raises(SSRFValidationError):
            validate_target_url(url)
        with pytest.raises(SSRFValidationError):
            await resolve_and_validate_target_url(url)

    with pytest.raises(SSRFValidationError):
        validate_proxy_url("http://93.184.216.34:99999/")

    assert validate_target_url("https://93.184.216.34:8443/hook") == (
        "https://93.184.216.34:8443/hook"
    )


# ---------------------------------------------------------------------------
# F-14: delivery attempt target URLs never expose query secrets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f14_attempt_target_url_redacts_query_secrets(auth_user):
    """Stored and serialized attempt target URLs mask secret query values."""
    from app.schemas import DeliveryAttemptResponse

    async with TestSessionLocal() as session:
        session.add(
            Endpoint(
                id="ep_f14",
                user_id=auth_user.id,
                name="F14 Endpoint",
                slug="f14-endpoint",
                target_url="https://httpbin.local/hook?api_key=f14secret&tag=keep",
                timeout_sec=5.0,
            )
        )
        session.add(
            WebhookEvent(
                id="evt_f14",
                endpoint_id="ep_f14",
                http_method="POST",
                headers={"Content-Type": "application/json"},
                raw_payload=b'{"a": 1}',
                status=EventStatus.PENDING,
            )
        )
        await session.commit()

    with patch.object(
        httpx.AsyncClient,
        "send",
        new=AsyncMock(return_value=httpx.Response(200, content=b"ok")),
    ):
        async with TestSessionLocal() as session:
            await dispatch_event(session, "evt_f14")

    async with TestSessionLocal() as session:
        attempt = (
            await session.execute(
                select(DeliveryAttempt).where(DeliveryAttempt.event_id == "evt_f14")
            )
        ).scalar_one()
        assert "f14secret" not in attempt.target_url
        assert "tag=keep" in attempt.target_url
        dumped = DeliveryAttemptResponse.model_validate(attempt).model_dump()
        assert "f14secret" not in dumped["target_url"]

        # A legacy row stored before redaction is still masked on read.
        attempt.target_url = "https://httpbin.local/hook?api_key=legacysecret"
        await session.commit()
        legacy = DeliveryAttemptResponse.model_validate(attempt).model_dump()
        assert "legacysecret" not in legacy["target_url"]


# ---------------------------------------------------------------------------
# F-15: partition drop locks the partition before re-checking active rows
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def fetchall(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._scalar


class _FakeSession:
    def __init__(self, has_inflight: bool):
        self.sql: list[str] = []
        self.has_inflight = has_inflight
        self.committed = 0
        self.rolled_back = 0

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql.append(sql)
        if "pg_tables" in sql:
            return _FakeResult(rows=[("webhook_events_y2024m01",)])
        if sql.strip().startswith("SELECT 1 FROM webhook_events_y"):
            return _FakeResult(scalar=1 if self.has_inflight else None)
        return _FakeResult()

    async def commit(self):
        self.committed += 1

    async def rollback(self):
        self.rolled_back += 1


@pytest.mark.asyncio
async def test_f15_partition_drop_locks_before_recheck_and_respects_active_rows(monkeypatch):
    """The active-row check runs under the lock, before any delete or detach."""
    from app.services import partition as partition_module

    monkeypatch.setattr(partition_module, "is_partitioning_supported", lambda s: True)

    inflight_session = _FakeSession(has_inflight=True)
    dropped = await partition_module.drop_expired_partitions(
        inflight_session, retention_months=1
    )
    assert dropped == []
    joined = " | ".join(inflight_session.sql)
    assert "DETACH PARTITION" not in joined
    assert "DROP TABLE" not in joined
    idx_timeout = next(
        i for i, s in enumerate(inflight_session.sql) if "lock_timeout" in s
    )
    idx_lock = next(
        i for i, s in enumerate(inflight_session.sql) if "LOCK TABLE" in s
    )
    idx_check = next(
        i for i, s in enumerate(inflight_session.sql) if s.strip().startswith("SELECT 1 FROM")
    )
    assert idx_timeout < idx_lock < idx_check

    clean_session = _FakeSession(has_inflight=False)
    dropped = await partition_module.drop_expired_partitions(
        clean_session, retention_months=1
    )
    assert dropped == ["webhook_events_y2024m01"]
    joined = " | ".join(clean_session.sql)
    assert "ALTER TABLE webhook_events DETACH PARTITION webhook_events_y2024m01" in joined
    assert "DROP TABLE IF EXISTS webhook_events_y2024m01" in joined


# ---------------------------------------------------------------------------
# F-16: Redis dispatch queue is FIFO (RPUSH producer, LPOP consumer)
# ---------------------------------------------------------------------------


def test_f16_redis_queue_producers_append_to_the_tail():
    """Both producers use RPUSH while the consumer pops the head."""
    from app.services import queue as queue_module

    assert "RPUSH" in queue_module.LUA_PROMOTE_DUE_RETRIES
    assert "LPUSH" not in queue_module.LUA_PROMOTE_DUE_RETRIES
    source = pathlib.Path(queue_module.__file__).read_text(encoding="utf-8")
    assert "self._client.rpush(self.dispatch_queue, event_id)" in source
    assert "self._client.lpush(" not in source
    assert "self._client.lpop(self.dispatch_queue" in source


# ---------------------------------------------------------------------------
# F-17: archival serialization runs off-loop and in bounded batches
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f17_archival_serializes_off_loop_and_caps_batch(monkeypatch):
    """JSONL lines are built in a worker thread and the batch has a row cap."""
    import threading

    from app.services import archival as archival_module

    assert archival_module.ARCHIVE_BATCH_MAX_ROWS <= 100

    main_thread = threading.get_ident()
    seen_threads = []
    real_build = archival_module._build_jsonl_lines

    def recording_build(events, clean_slug):
        seen_threads.append(threading.get_ident())
        return real_build(events, clean_slug)

    monkeypatch.setattr(archival_module, "_build_jsonl_lines", recording_build)
    monkeypatch.setattr(
        archival_module, "_append_jsonl_records_sync", lambda path, lines: None
    )
    monkeypatch.setattr(
        archival_module,
        "_validate_archive_token",
        lambda token, label="": str(token),
    )

    event = SimpleNamespace(
        id="evt_f17",
        endpoint_id="ep_f17",
        http_method="POST",
        headers={"Content-Type": "application/json"},
        query_params={},
        source_ip="203.0.113.5",
        status=EventStatus.DELIVERED,
        attempts_count=1,
        last_error=None,
        last_status_code=200,
        manual_replay_count=0,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        raw_payload=b"payload",
        attempts=[],
    )
    path = await archival_module.export_events_to_jsonl(
        events=[event],
        endpoint_slug="f17-slug",
        archive_dir_path=str(pathlib.Path(archival_module.__file__).parent),
        endpoint_id="ep_1234567890abcdef",
    )
    assert path.name.startswith("archive_ep_1234567890abcdef_")
    assert seen_threads and seen_threads[0] != main_thread


# ---------------------------------------------------------------------------
# F-18: ingest releases its read transaction before non-DB work
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f18_ingest_releases_read_transaction_after_cache_miss(
    auth_user, monkeypatch
):
    """A cache-miss ingest does not hold an open transaction during ingest."""
    from app.database import get_db
    from app.main import app

    async with TestSessionLocal() as session:
        session.add(
            Endpoint(
                id="ep_f18",
                user_id=auth_user.id,
                name="F18 Endpoint",
                slug="f18-endpoint",
                target_url="https://httpbin.local/f18",
                secret_token="tok_f18_secret",
                provider="generic",
                provider_secret="f18_provider_secret_" + "s" * 20,
                is_active=True,
            )
        )
        await session.commit()

    captured = {}

    async def override_get_db():
        async with TestSessionLocal() as session:
            captured["session"] = session
            yield session

    in_tx_states = []

    def fake_verify_signature(*args, **kwargs):
        in_tx_states.append(captured["session"].in_transaction())
        return True

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(
        "app.routers.ingest.verify_provider_signature", fake_verify_signature
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as bare_client:
            res = await bare_client.post(
                "/wh/tok_f18_secret",
                json={"hello": "world"},
                headers={"Content-Type": "application/json"},
            )
        assert res.status_code == 202, res.text
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert in_tx_states == [False]


# ---------------------------------------------------------------------------
# F-19: limiter capacity eviction removes a batch per sweep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f19_limiter_capacity_eviction_removes_a_batch():
    """One capacity sweep frees about 5% of the table, not a single entry."""
    from app.services.limiter import TokenBucketLimiter

    limiter = TokenBucketLimiter(
        idle_ttl_seconds=600.0, prefix="test:limiter:f19", max_entries=200
    )
    for i in range(200):
        allowed, _ = await limiter.acquire(f"k{i}", rate_per_minute=60, burst=2)
        assert allowed
    assert len(limiter._buckets) == 200

    allowed, _ = await limiter.acquire("k_new", rate_per_minute=60, burst=2)
    assert allowed
    # A batch of about 5% (10) was evicted in the single capacity sweep.
    assert len(limiter._buckets) <= 200 - 9


# ---------------------------------------------------------------------------
# F-20: .dockerignore patterns are recursive
# ---------------------------------------------------------------------------


def test_f20_dockerignore_excludes_nested_secrets_and_caches():
    """Nested .pyc, env, DB, log, and archive files stay out of the context."""
    lines = {
        line.strip()
        for line in (
            pathlib.Path(__file__).resolve().parent.parent / ".dockerignore"
        )
        .read_text(encoding="utf-8")
        .splitlines()
    }
    for pattern in (
        "**/__pycache__/",
        "**/*.py[cod]",
        "**/.env",
        "**/.env.*",
        "**/*.db",
        "**/*.log",
        "**/*.jsonl",
        "**/*.copy",
        "**/GEMINI.md",
        "**/gemini.md",
        "**/logs/",
        "**/*.bak",
        "!README.md",
    ):
        assert pattern in lines, pattern


# ---------------------------------------------------------------------------
# F-21: `deadhook listen` exits when the server replaces its session
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f21_cli_exits_on_replaced_tunnel_session(monkeypatch):
    """A WS 1000 replacement close ends the CLI instead of reconnecting."""
    from websockets.exceptions import ConnectionClosedOK
    from websockets.frames import Close

    from app import cli as cli_module

    connect_calls = []

    class RaisingSocket:
        close_code = 1000
        close_reason = "Replaced by new tunnel session"

        def __aiter__(self):
            async def gen():
                raise ConnectionClosedOK(
                    Close(1000, "Replaced by new tunnel session"), None
                )
                yield ""  # pragma: no cover

            return gen()

    class CleanSocket:
        close_code = 1000
        close_reason = "Replaced by new tunnel session"

        def __aiter__(self):
            async def gen():
                return
                yield ""  # pragma: no cover

            return gen()

    for socket_cls in (RaisingSocket, CleanSocket):
        connect_calls.clear()

        class FakeConnect:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                connect_calls.append(1)
                return socket_cls()

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(cli_module.websockets, "connect", FakeConnect)
        await asyncio.wait_for(
            cli_module.run_tunnel(
                "https://example.test", "f21-slug", "key", mode="monitor"
            ),
            timeout=5,
        )
        assert len(connect_calls) == 1, socket_cls.__name__


# ---------------------------------------------------------------------------
# F-22: DLQ alerts flush on shutdown; failed Redis client is closed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f22_flush_dlq_alerts_and_redis_failure_cleanup(monkeypatch):
    """Shutdown drains alert tasks, and a failed Redis ping closes the client."""
    from app.services import dispatcher as dispatcher_module
    from app.services import redis_client as redis_module

    finished = []

    async def slow_alert(*args, **kwargs):
        await asyncio.sleep(0.05)
        finished.append(True)
        return True

    monkeypatch.setattr(dispatcher_module, "send_dead_letter_alert", slow_alert)
    task = dispatcher_module._schedule_dead_letter_alert(
        "evt_f22", "Name", "https://x.example", 1, 400, "err", cooldown_key="ep_f22"
    )
    assert task is not None
    await dispatcher_module.flush_dlq_alerts(timeout=2.0)
    assert finished == [True]

    closed = []

    class FailingRedis:
        async def ping(self):
            raise redis_module.RedisError("down")

        async def aclose(self):
            closed.append(True)

    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(settings, "DEBUG", True)
    monkeypatch.setattr(
        redis_module.aioredis, "from_url", lambda *a, **k: FailingRedis()
    )
    await redis_module.init_redis_client()
    assert closed == [True]
    assert redis_module._redis_client is None


# ---------------------------------------------------------------------------
# F-23: CSRF Origin check compares ports, not only hostnames
# ---------------------------------------------------------------------------


def test_f23_csrf_origin_rejects_other_port_of_same_host(monkeypatch):
    """A different port on the same hostname is a different origin."""
    from starlette.requests import Request

    from app.services.auth import validate_csrf_request

    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["deadhook.dev"])
    monkeypatch.setattr(settings, "BASE_URL", "https://deadhook.dev")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)

    def make_request(origin: str, host: str) -> Request:
        headers = [(b"host", host.encode())]
        if origin:
            headers.append((b"origin", origin.encode()))
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": headers,
                "query_string": b"",
            }
        )

    assert validate_csrf_request(
        make_request("https://deadhook.dev:8443", "deadhook.dev")
    ) is False
    assert validate_csrf_request(
        make_request("https://deadhook.dev:443", "deadhook.dev:8443")
    ) is False
    assert validate_csrf_request(
        make_request("https://deadhook.dev", "deadhook.dev")
    ) is True
    assert validate_csrf_request(
        make_request("https://deadhook.dev:443", "deadhook.dev")
    ) is True


# ---------------------------------------------------------------------------
# F-24: MAX_BODY_BYTES has a lower bound
# ---------------------------------------------------------------------------


def test_f24_max_body_bytes_rejects_values_below_one_kib():
    """A zero or tiny MAX_BODY_BYTES is refused at configuration time."""
    from pydantic import ValidationError

    from app.config import Settings

    for bad in (0, -1, 512):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, DEBUG=True, MAX_BODY_BYTES=bad)
    assert Settings(_env_file=None, DEBUG=True, MAX_BODY_BYTES=1024).MAX_BODY_BYTES == 1024


# ---------------------------------------------------------------------------
# F-25: audit file writes and archive purge run off the event loop
# ---------------------------------------------------------------------------


def test_f25_audit_file_write_runs_on_writer_thread(tmp_path, monkeypatch):
    """record_audit_event queues the file write to a background thread."""
    import threading

    from app.services import audit as audit_module

    log_file = tmp_path / "audit_f25.jsonl"
    monkeypatch.setattr(settings, "AUDIT_LOG_FILE", str(log_file))
    monkeypatch.setattr(settings, "AUDIT_LOG_ENABLED", True)

    threads = []
    real_write = audit_module._write_audit_line

    def recording_write(path, line):
        threads.append(threading.get_ident())
        real_write(path, line)

    monkeypatch.setattr(audit_module, "_write_audit_line", recording_write)

    audit_module.record_audit_event(
        event_type="test.f25", actor_user_id="usr_f25", resource_type="user"
    )
    assert audit_module.flush_audit_file_queue(timeout=2.0) is True
    assert threads and threads[0] != threading.get_ident()
    assert log_file.exists()


# ---------------------------------------------------------------------------
# F-26: transient schema errors leave the event eligible for the next sweep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f26_transient_schema_error_does_not_mark_event_analyzed(
    auth_user, monkeypatch
):
    """A database error during schema analysis must not poison the event."""
    from sqlalchemy.exc import OperationalError

    from app.services import worker as worker_module

    monkeypatch.setattr(worker_module, "AsyncSessionLocal", TestSessionLocal)
    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as session:
        session.add(
            Endpoint(
                id="ep_f26",
                user_id=auth_user.id,
                name="F26 Endpoint",
                slug="f26-endpoint",
                target_url="https://httpbin.local/f26",
            )
        )
        session.add(
            WebhookEvent(
                id="evt_f26",
                endpoint_id="ep_f26",
                http_method="POST",
                headers={"Content-Type": "application/json"},
                raw_payload=b'{"a": 1}',
                status=EventStatus.DELIVERED,
                created_at=now,
            )
        )
        await session.commit()

    async def boom(session, event, pre_extracted=None):
        raise OperationalError("SELECT 1", {}, Exception("database unavailable"))

    monkeypatch.setattr(worker_module, "analyze_event_schema", boom)
    await worker_module.RetryWorker()._process_schema_batch()

    async with TestSessionLocal() as session:
        row = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == "evt_f26")
        )
        assert row.schema_analyzed_at is None


# ---------------------------------------------------------------------------
# F-27: API and ingest errors stay JSON for HTML-accepting clients
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f27_api_and_ingest_errors_stay_json_for_html_clients(client):
    """HTML error pages are only for non-/api/ and non-/wh/ paths."""
    html_accept = {"Accept": "text/html, */*"}
    api_res = await client.get("/api/definitely-missing-route", headers=html_accept)
    assert api_res.status_code == 404
    assert "application/json" in api_res.headers["content-type"]

    ingest_res = await client.post(
        "/wh/no-such-token-f27", json={"a": 1}, headers=html_accept
    )
    assert ingest_res.status_code == 404
    assert "application/json" in ingest_res.headers["content-type"]

    page_res = await client.get("/definitely-missing-page", headers={"Accept": "text/html"})
    assert page_res.status_code == 404
    assert "text/html" in page_res.headers["content-type"]


# ---------------------------------------------------------------------------
# F-28: plain HTTP proxy URLs with embedded login data fail closed in prod
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f28_plain_http_proxy_with_embedded_secret_rejected_in_production(
    monkeypatch,
):
    """A prod egress proxy with embedded login data must use HTTPS."""
    from app.services.ssrf import (
        SSRFValidationError,
        resolve_and_validate_proxy,
        validate_proxy_url,
    )

    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "ALLOW_PRIVATE_TARGETS", False)

    proxy_url = "http://user:pw@93.184.216.34:8080/"
    with pytest.raises(SSRFValidationError):
        validate_proxy_url(proxy_url)
    with pytest.raises(SSRFValidationError):
        await resolve_and_validate_proxy(proxy_url)

    secure_proxy = "https://user:pw@93.184.216.34:8443/"
    assert validate_proxy_url(secure_proxy) == secure_proxy


# ---------------------------------------------------------------------------
# F-29: privacy page cookie names follow the active settings; OAuth strip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f29_privacy_page_shows_active_cookie_names(client, monkeypatch):
    """The privacy page lists the __Host- cookie names active in production."""
    from app.services.auth import get_2fa_pending_cookie_name, get_oauth_nonce_cookie_name

    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    res = await client.get("/privacy")
    assert res.status_code == 200
    assert get_2fa_pending_cookie_name() == "__Host-deadhook_2fa_pending"
    assert "__Host-deadhook_2fa_pending" in res.text
    assert get_oauth_nonce_cookie_name() == "__Host-deadhook_oauth_nonce"
    assert "__Host-deadhook_oauth_nonce" in res.text


def test_f29_is_oauth_configured_ignores_whitespace_values(monkeypatch):
    """Whitespace-only OAuth client settings do not count as configured."""
    from app.services.oauth import is_oauth_configured

    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "   ")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "secret")
    assert is_oauth_configured("github") is False
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "client-id")
    assert is_oauth_configured("github") is True
