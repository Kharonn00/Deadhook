"""Tests for audit findings AUD-03, AUD-04, AUD-05, AUD-10, AUD-21, AUD-22, AUD-37."""

import asyncio
import base64
import hashlib
import hmac
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from starlette.requests import Request

from app.config import settings
from app.models import Endpoint, EventStatus, WebhookEvent, utcnow
from app.routers.ingest import _build_effective_url
from app.services.filter import evaluate_event_filter, extract_event_type
from app.services.queue import _BoundedTaskSpawner
from app.services.quota import daily_quota
from app.services.schema_extractor import extract_payload_schema
from app.services.worker import RetryWorker
from tests.conftest import TestSessionLocal


def _make_twilio_signature(secret: str, url: str, params: dict[str, str]) -> str:
    sorted_params = sorted(params.items(), key=lambda kv: kv[0])
    data = (url + "".join(k + v for k, v in sorted_params)).encode("utf-8")
    mac = hmac.new(secret.encode("utf-8"), data, hashlib.sha1).digest()
    return base64.b64encode(mac).decode("utf-8")


# ---------------------------------------------------------------------------
# AUD-03: RecursionError in schema_extractor & worker failure marking
# ---------------------------------------------------------------------------


def test_schema_extractor_deep_nesting_recursion_error_returns_none(monkeypatch):
    def _raise_recursion(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr("app.services.schema_extractor.json.loads", _raise_recursion)
    deep_payload = b'{"a": 1}'
    assert extract_payload_schema(deep_payload, "application/json") is None
    assert extract_payload_schema(deep_payload, None) is None


@pytest.mark.asyncio
async def test_worker_process_schema_event_marks_analyzed_on_unexpected_error(
    setup_test_db, auth_user, monkeypatch
):
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)

    async def _boom(session, event):
        raise RuntimeError("unexpected schema analysis failure")

    monkeypatch.setattr("app.services.worker.analyze_event_schema", _boom)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_aud03",
            user_id=auth_user.id,
            name="AUD03",
            slug="aud03-ep",
            target_url="http://localhost:9999/aud03",
            secret_token="tok_aud03_0123456789abcdef012345",
        )
        evt = WebhookEvent(
            id="evt_aud03",
            endpoint_id=ep.id,
            status=EventStatus.DELIVERED,
            raw_payload=b'{"a": 1}',
            headers={"content-type": "application/json"},
            schema_analyzed_at=None,
        )
        session.add_all([ep, evt])
        await session.commit()
        created_at = evt.created_at

    worker = RetryWorker()
    await worker._process_schema_event("evt_aud03", created_at)

    async with TestSessionLocal() as session:
        refreshed = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == "evt_aud03")
        )
        assert refreshed is not None
        assert refreshed.schema_analyzed_at is not None


# ---------------------------------------------------------------------------
# AUD-04: Aging sweeper excludes manually replayed events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sweeper_skips_manually_replayed_aged_events(
    setup_test_db, auth_user, monkeypatch
):
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    worker = RetryWorker()
    worker.is_running = True

    old_created_at = utcnow() - timedelta(seconds=settings.MAX_EVENT_RETRY_AGE_SEC + 120)
    due_at = utcnow() - timedelta(seconds=1)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_aud04",
            user_id=auth_user.id,
            name="AUD04",
            slug="aud04-ep",
            target_url="http://localhost:9999/aud04",
            secret_token="tok_aud04_0123456789abcdef012345",
        )
        never_replayed = WebhookEvent(
            id="evt_aud04_aged",
            endpoint_id=ep.id,
            status=EventStatus.RETRYING,
            created_at=old_created_at,
            next_retry_at=due_at,
            manual_replay_count=0,
            raw_payload=b"{}",
            headers={},
        )
        manually_replayed = WebhookEvent(
            id="evt_aud04_replayed",
            endpoint_id=ep.id,
            status=EventStatus.RETRYING,
            created_at=old_created_at,
            next_retry_at=due_at,
            manual_replay_count=1,
            raw_payload=b"{}",
            headers={},
        )
        session.add_all([ep, never_replayed, manually_replayed])
        await session.commit()

    claimed = await worker._fetch_and_claim_due_retries(10)

    assert "evt_aud04_aged" not in claimed
    assert "evt_aud04_replayed" in claimed

    async with TestSessionLocal() as session:
        aged_row = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == "evt_aud04_aged")
        )
        replayed_row = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == "evt_aud04_replayed")
        )
        assert aged_row.status == EventStatus.DEAD_LETTER
        assert aged_row.next_retry_at is None
        assert replayed_row.status == EventStatus.RETRYING
        next_at = replayed_row.next_retry_at
        if next_at.tzinfo is None:
            next_at = next_at.replace(tzinfo=timezone.utc)
        assert next_at > utcnow()


# ---------------------------------------------------------------------------
# AUD-05: Duplicate webhooks do not consume daily quota
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_webhooks_do_not_consume_quota(client, auth_client, auth_user):
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "AUD05 Dedup",
            "slug": "aud05-dedup",
            "target_url": "http://localhost:9999/aud05",
            "deduplication_enabled": True,
            "deduplication_header": "X-Idem-Key",
            "deduplication_window_sec": 300,
        },
    )
    assert create_res.status_code == 201, create_res.text
    secret_token = create_res.json()["secret_token"]

    # First delivery consumes 1 unit
    res1 = await client.post(
        f"/wh/{secret_token}",
        content=b'{"ok": true}',
        headers={"content-type": "application/json", "X-Idem-Key": "idem-aud05-1"},
    )
    assert res1.status_code == 202
    assert res1.json().get("duplicate") is not True
    limit = int(res1.headers["X-DeadHook-Quota-Limit"])
    assert int(res1.headers["X-DeadHook-Quota-Remaining"]) == limit - 1

    # Duplicates must release the consumed unit and not burn quota
    for _ in range(3):
        dup_res = await client.post(
            f"/wh/{secret_token}",
            content=b'{"ok": true}',
            headers={"content-type": "application/json", "X-Idem-Key": "idem-aud05-1"},
        )
        assert dup_res.status_code == 202
        assert dup_res.headers.get("X-DeadHook-Duplicate") == "true"
        assert dup_res.json()["duplicate"] is True
        assert int(dup_res.headers["X-DeadHook-Quota-Remaining"]) == limit - 1

    async with TestSessionLocal() as db:
        usage = await daily_quota.get_usage(db, user_id=auth_user.id, plan="free")
    assert usage.used == 1


# ---------------------------------------------------------------------------
# AUD-10: Twilio forwarded headers only honored from trusted proxies
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_twilio_forwarded_headers_ignored_when_untrusted(
    client, auth_client, monkeypatch
):
    twilio_secret = "twilio_auth_token_aud10"
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "AUD10 Twilio",
            "slug": "aud10-twilio",
            "target_url": "http://localhost:9999/aud10",
            "provider": "twilio",
            "provider_secret": twilio_secret,
        },
    )
    assert create_res.status_code == 201, create_res.text
    slug = create_res.json()["slug"]

    spoofed_url = f"https://spoofed.example.com/wh/{slug}"
    sig = _make_twilio_signature(twilio_secret, spoofed_url, {"Body": "hello"})

    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", False)
    res = await client.post(
        f"/wh/{slug}",
        content=b"Body=hello",
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "x-twilio-signature": sig,
            "x-forwarded-proto": "https",
            "x-forwarded-host": "spoofed.example.com",
        },
    )
    assert res.status_code == 401


def test_build_effective_url_validates_proxy_and_sanitizes_headers(monkeypatch):
    def _make_request(peer_host: str, extra_headers: list[tuple[bytes, bytes]]) -> Request:
        scope = {
            "type": "http",
            "scheme": "http",
            "server": ("internal.local", 80),
            "path": "/wh/ep1",
            "query_string": b"a=1",
            "headers": [(b"host", b"internal.local")] + extra_headers,
            "client": (peer_host, 12345),
        }
        return Request(scope)

    # Untrusted peer even with TRUST_PROXY_HEADERS=True -> uses request.url
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.0.0.0/8")
    req_untrusted = _make_request(
        "192.0.2.55",
        [(b"x-forwarded-proto", b"https"), (b"x-forwarded-host", b"pub.example.com")],
    )
    assert _build_effective_url(req_untrusted) == "http://internal.local/wh/ep1?a=1"

    # Trusted peer: takes the rightmost comma-separated value (nearest proxy).
    req_trusted = _make_request(
        "10.1.2.3",
        [
            (b"x-forwarded-proto", b"http, https"),
            (b"x-forwarded-host", b"proxy.internal, pub.example.com"),
        ],
    )
    assert _build_effective_url(req_trusted) == "https://pub.example.com/wh/ep1?a=1"

    # Rejects values containing '/', '?', '#', or whitespace
    for bad_host in (b"evil.com/path", b"evil.com?q=1", b"evil.com#frag", b"evil.com bad"):
        req_bad = _make_request(
            "10.1.2.3",
            [(b"x-forwarded-proto", b"https"), (b"x-forwarded-host", bad_host)],
        )
        assert _build_effective_url(req_bad) == "https://internal.local/wh/ep1?a=1"


# ---------------------------------------------------------------------------
# AUD-21: filter.py reuses provider.extract_event_type
# ---------------------------------------------------------------------------


def test_filter_uses_provider_extract_event_type_github_and_twilio():
    # Generic header fallback inside provider.extract_event_type
    assert (
        extract_event_type("generic", {"X-Event-Type": "invoice.paid"}, b"")
        == "invoice.paid"
    )

    # GitHub: extract_event_type returns '{event}.{action}', include matches both '{event}' and '{event}.{action}'
    gh_headers = {"X-GitHub-Event": "issues"}
    gh_payload = b'{"action": "opened"}'
    assert extract_event_type("github", gh_headers, gh_payload) == "issues.opened"

    ep_gh_base = Endpoint(
        name="GH Base",
        slug="gh-base",
        target_url="http://localhost:9999/gh",
        provider="github",
        filter_events_include="issues",
    )
    drop, _ = evaluate_event_filter(ep_gh_base, gh_headers, gh_payload)
    assert drop is False

    ep_gh_action = Endpoint(
        name="GH Action",
        slug="gh-action",
        target_url="http://localhost:9999/gh",
        provider="github",
        filter_events_include="issues.closed",
    )
    drop_closed, _ = evaluate_event_filter(ep_gh_action, gh_headers, gh_payload)
    assert drop_closed is True

    # Twilio: form-urlencoded status extraction
    ep_twilio = Endpoint(
        name="Twilio Filter",
        slug="twilio-filter",
        target_url="http://localhost:9999/tw",
        provider="twilio",
        filter_events_include="twilio.messagestatus.delivered",
    )
    drop_ok, _ = evaluate_event_filter(
        ep_twilio, {}, b"MessageStatus=delivered&Body=hello"
    )
    drop_fail, _ = evaluate_event_filter(
        ep_twilio, {}, b"MessageStatus=failed&Body=hello"
    )
    assert drop_ok is False
    assert drop_fail is True


# ---------------------------------------------------------------------------
# AUD-22: Query params stored raw (except DEBUG auth token) and redacted on read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_query_params_stored_raw_and_redacted_on_read(
    client, auth_client, monkeypatch
):
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "AUD22 Query",
            "slug": "aud22-query",
            "target_url": "http://localhost:9999/aud22",
        },
    )
    assert create_res.status_code == 201, create_res.text
    ep_data = create_res.json()
    secret_token = ep_data["secret_token"]
    slug = ep_data["slug"]

    # 1. Downstream token/api_key query params are stored raw and redacted on read
    res = await client.post(
        f"/wh/{secret_token}?token=downstream_tok&api_key=downstream_key&foo=bar",
        content=b'{"ok": true}',
        headers={"content-type": "application/json"},
    )
    assert res.status_code == 202
    evt_id = res.json()["event_id"]

    async with TestSessionLocal() as session:
        stored = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == evt_id)
        )
        assert stored.query_params == {
            "token": "downstream_tok",
            "api_key": "downstream_key",
            "foo": "bar",
        }

    detail = await auth_client.get(f"/api/events/{evt_id}")
    assert detail.status_code == 200
    detail_qp = detail.json()["query_params"]
    assert detail_qp["token"] == "[redacted]"
    assert detail_qp["api_key"] == "[redacted]"
    assert detail_qp["foo"] == "bar"

    # 2. DEBUG ?token=<endpoint.secret_token> fallback strips only DeadHook's auth token
    monkeypatch.setattr(settings, "DEBUG", True)
    res2 = await client.post(
        f"/wh/{slug}?token={secret_token}&api_key=downstream_key&foo=baz",
        content=b'{"ok": true}',
        headers={"content-type": "application/json"},
    )
    assert res2.status_code == 202
    evt2_id = res2.json()["event_id"]

    async with TestSessionLocal() as session:
        stored2 = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == evt2_id)
        )
        assert "token" not in stored2.query_params
        assert stored2.query_params["api_key"] == "downstream_key"
        assert stored2.query_params["foo"] == "baz"


# ---------------------------------------------------------------------------
# AUD-37: Short grace for unclaimed PENDING rows & _refusal_logged reset
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_claims_unclaimed_pending_after_short_grace(
    setup_test_db, auth_user, monkeypatch
):
    monkeypatch.setattr("app.services.worker.AsyncSessionLocal", TestSessionLocal)
    worker = RetryWorker()
    worker.is_running = True

    now = utcnow()
    async with TestSessionLocal() as session:
        ep = Endpoint(
            id="ep_aud37",
            user_id=auth_user.id,
            name="AUD37",
            slug="aud37-ep",
            target_url="http://localhost:9999/aud37",
            secret_token="tok_aud37_0123456789abcdef012345",
        )
        stale_unclaimed = WebhookEvent(
            id="evt_aud37_stale",
            endpoint_id=ep.id,
            status=EventStatus.PENDING,
            created_at=now - timedelta(seconds=20),
            next_retry_at=None,
            manual_replay_count=0,
            raw_payload=b"{}",
            headers={},
        )
        fresh_unclaimed = WebhookEvent(
            id="evt_aud37_fresh",
            endpoint_id=ep.id,
            status=EventStatus.PENDING,
            created_at=now - timedelta(seconds=2),
            next_retry_at=None,
            manual_replay_count=0,
            raw_payload=b"{}",
            headers={},
        )
        session.add_all([ep, stale_unclaimed, fresh_unclaimed])
        await session.commit()

    claimed = await worker._fetch_and_claim_due_retries(10)
    assert "evt_aud37_stale" in claimed
    assert "evt_aud37_fresh" not in claimed


@pytest.mark.asyncio
async def test_bounded_task_spawner_resets_refusal_logged_below_ceiling():
    spawner = _BoundedTaskSpawner(ceiling=1, backend="builtin")
    gate = asyncio.Event()

    async def _hold():
        await gate.wait()

    async def _noop():
        return None

    assert spawner.spawn(_hold()) is True
    assert spawner.spawn(_noop()) is False
    assert spawner._refusal_logged is True

    gate.set()
    await spawner.wait_idle()
    assert spawner.pending == 0
    assert spawner._refusal_logged is False
