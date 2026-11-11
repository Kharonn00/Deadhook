"""Tests for Track 20: Inbound Webhook Deduplication & Idempotency Engine."""

import asyncio
import json
import pytest

from app.config import settings
from app.services.deduplication import (
    DeduplicationStore,
    deduplication_store,
    extract_idempotency_key,
)


def test_extract_key_provider_defaults():
    """Verify key extraction for Stripe, GitHub, Shopify, and Twilio defaults."""
    # 1. Stripe extracts top-level JSON 'id'
    stripe_payload = json.dumps({"id": "evt_stripe_12345", "type": "invoice.paid"}).encode("utf-8")
    assert extract_idempotency_key("stripe", {}, stripe_payload) == "evt_stripe_12345"

    # 2. GitHub extracts X-GitHub-Delivery header
    gh_headers = {"X-GitHub-Delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0958"}
    assert extract_idempotency_key("github", gh_headers, b"{}") == "72d3162e-cc78-11e3-81ab-4c9367dc0958"

    # 3. Shopify extracts X-Shopify-Webhook-Id header
    sh_headers = {"x-shopify-webhook-id": "sh_wh_998877"}
    assert extract_idempotency_key("shopify", sh_headers, b"{}") == "sh_wh_998877"

    # 4. Twilio extracts MessageSid from form-encoded body
    tw_payload = b"MessageSid=SM1234567890abcdef&MessageStatus=delivered"
    assert extract_idempotency_key("twilio", {}, tw_payload) == "SM1234567890abcdef"


def test_extract_key_custom_header_and_json_path():
    """Verify custom header and dot-separated JSON path override provider defaults."""
    payload = json.dumps({
        "id": "root_id_1",
        "data": {"object": {"transaction_id": "txn_custom_999"}},
    }).encode("utf-8")
    headers = {"X-Custom-Idempotency": "hdr_key_777"}

    # Custom header takes top priority
    key_hdr = extract_idempotency_key(
        provider="generic",
        headers=headers,
        payload=payload,
        custom_header="X-Custom-Idempotency",
        json_path="data.object.transaction_id",
    )
    assert key_hdr == "hdr_key_777"

    # Custom JSON path takes priority when custom header is not set
    key_json = extract_idempotency_key(
        provider="generic",
        headers={},
        payload=payload,
        json_path="data.object.transaction_id",
    )
    assert key_json == "txn_custom_999"


def test_extract_key_payload_hash_fallback():
    """Verify SHA-256 payload digest is returned only when use_payload_hash is True."""
    raw_bytes = b'{"status": "heartbeat_ping"}'

    # Without payload hash flag and without ID fields, returns None
    assert extract_idempotency_key("generic", {}, raw_bytes, use_payload_hash=False) is None

    # With payload hash flag enabled, returns deterministic sha256 digest
    digest_key = extract_idempotency_key("generic", {}, raw_bytes, use_payload_hash=True)
    assert digest_key is not None
    assert digest_key.startswith("sha256:")


@pytest.mark.asyncio
async def test_sliding_window_store_and_expiry():
    """Verify atomic check_and_record detects duplicates and respects TTL expiration."""
    store = DeduplicationStore(max_entries=100)

    # First arrival: not a duplicate
    is_dup1, orig1 = await store.check_and_record("ep_1", "key_abc", window_sec=2, event_id="evt_first")
    assert is_dup1 is False
    assert orig1 is None

    # Second arrival within window: detected as duplicate referencing evt_first
    is_dup2, orig2 = await store.check_and_record("ep_1", "key_abc", window_sec=2, event_id="evt_second")
    assert is_dup2 is True
    assert orig2 == "evt_first"

    # Different endpoint with same key: isolated, not a duplicate
    is_dup_other, _ = await store.check_and_record("ep_2", "key_abc", window_sec=2, event_id="evt_other")
    assert is_dup_other is False

    # Wait for 1-second window expiration
    await store.clear("ep_1")
    is_dup3, _ = await store.check_and_record("ep_1", "key_abc", window_sec=1, event_id="evt_third")
    assert is_dup3 is False


@pytest.mark.asyncio
async def test_release_revokes_own_reservation_only():
    """Verify release() removes the reservation that the caller created.

    The event was never stored, so the key must go away. A later retry with the
    same key must then be accepted as a new event, not rejected as a duplicate.
    """
    store = DeduplicationStore(max_entries=100)

    is_dup, _ = await store.check_and_record("ep_rel", "key_rel", 300, "evt_owner")
    assert is_dup is False

    # A foreign event_id must not revoke the reservation.
    await store.release("ep_rel", "key_rel", "evt_intruder")
    is_dup, orig = await store.check_and_record("ep_rel", "key_rel", 300, "evt_other")
    assert is_dup is True
    assert orig == "evt_owner"

    # The owner can revoke its own reservation.
    await store.release("ep_rel", "key_rel", "evt_owner")
    is_dup, orig = await store.check_and_record("ep_rel", "key_rel", 300, "evt_retry")
    assert is_dup is False
    assert orig is None


class _FakeRedis:
    """Minimal async Redis stand-in for SET NX EX, GET, and EVAL."""

    def __init__(self):
        self.data = {}
        self.eval_calls = []

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def get(self, key):
        return self.data.get(key)

    async def eval(self, script, numkeys, key, arg):
        self.eval_calls.append((key, arg))
        if self.data.get(key) == arg:
            self.data.pop(key, None)
            return 1
        return 0


class _FakeBroker:
    """Broker stand-in that exposes the Redis client attribute used by the queue."""

    def __init__(self, client):
        self._client = client


@pytest.mark.asyncio
async def test_redis_backed_deduplication_uses_broker_client(monkeypatch):
    """Verify the distributed SET NX EX path reaches RedisQueueBroker._client.

    The earlier code read a `_redis` attribute that the broker never defines, so
    the distributed path was dead and every deployment silently used local
    memory.
    """
    from app.services import queue as queue_module

    fake_redis = _FakeRedis()
    monkeypatch.setattr(settings, "QUEUE_BACKEND", "redis")
    monkeypatch.setattr(queue_module, "get_queue_broker", lambda: _FakeBroker(fake_redis))

    store = DeduplicationStore(max_entries=10)

    is_dup, _ = await store.check_and_record("ep_redis", "key_r", 60, "evt_r1")
    assert is_dup is False
    assert "deadhook:dedup:ep_redis:key_r" in fake_redis.data
    assert fake_redis.data["deadhook:dedup:ep_redis:key_r"] == "evt_r1"

    is_dup, orig = await store.check_and_record("ep_redis", "key_r", 60, "evt_r2")
    assert is_dup is True
    assert orig == "evt_r1"

    # Local memory must stay empty when Redis holds the reservation.
    assert store._entries == {}

    # Release goes through the guarded Lua script.
    await store.release("ep_redis", "key_r", "evt_intruder")
    assert "deadhook:dedup:ep_redis:key_r" in fake_redis.data

    await store.release("ep_redis", "key_r", "evt_r1")
    assert "deadhook:dedup:ep_redis:key_r" not in fake_redis.data
    assert fake_redis.eval_calls[-1][1] == "evt_r1"


@pytest.mark.asyncio
async def test_ingest_commit_failure_releases_reservation(auth_client, setup_test_db, monkeypatch):
    """Verify a failed ingest commit does not poison the idempotency window."""
    from sqlalchemy.ext.asyncio import AsyncSession

    await deduplication_store.clear()

    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Commit Failure EP",
            "slug": "commit-failure-ep",
            "target_url": "https://example.com/webhook",
            "provider": "generic",
            "deduplication_enabled": True,
            "deduplication_window_sec": 300,
            "deduplication_header": "X-Idempotency-Key",
        },
    )
    assert create_res.status_code == 201
    secret_token = create_res.json()["secret_token"]

    original_commit = AsyncSession.commit
    state = {"arm": False}

    async def _flaky_commit(session_self):
        if state["arm"]:
            state["arm"] = False
            raise RuntimeError("simulated commit failure")
        return await original_commit(session_self)

    monkeypatch.setattr(AsyncSession, "commit", _flaky_commit)

    headers = {
        "Content-Type": "application/json",
        "X-Idempotency-Key": "order-commit-fail-1",
    }

    # The first delivery fails at commit time.
    state["arm"] = True
    with pytest.raises(RuntimeError):
        await auth_client.post(f"/wh/{secret_token}", content=b'{"order_id": 7001}', headers=headers)

    # The provider retries the same payload. It must not be called a duplicate.
    retry_res = await auth_client.post(f"/wh/{secret_token}", content=b'{"order_id": 7001}', headers=headers)
    assert retry_res.status_code == 202
    assert "x-deadhook-duplicate" not in {k.lower() for k in retry_res.headers.keys()}
    assert retry_res.json().get("duplicate") is not True


@pytest.mark.asyncio
async def test_ingest_deduplication_end_to_end(auth_client, setup_test_db):
    """Verify duplicate webhooks receive 202 Accepted with X-DeadHook-Duplicate header and skip dispatch."""
    await deduplication_store.clear()

    # 1. Create endpoint with deduplication enabled
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Dedup Test Endpoint",
            "slug": "dedup-test-ep",
            "target_url": "https://example.com/webhook",
            "provider": "generic",
            "deduplication_enabled": True,
            "deduplication_window_sec": 300,
            "deduplication_header": "X-Idempotency-Key",
        },
    )
    assert create_res.status_code == 201
    ep_data = create_res.json()
    secret_token = ep_data["secret_token"]

    # 2. Send initial webhook
    first_res = await auth_client.post(
        f"/wh/{secret_token}",
        content=b'{"order_id": 5001}',
        headers={
            "Content-Type": "application/json",
            "X-Idempotency-Key": "order-5001-v1",
        },
    )
    assert first_res.status_code == 202
    assert "x-deadhook-duplicate" not in {k.lower() for k in first_res.headers.keys()}
    first_json = first_res.json()
    first_event_id = first_json["event_id"]
    assert first_json.get("duplicate") is not True

    # 3. Send duplicate webhook with identical X-Idempotency-Key
    second_res = await auth_client.post(
        f"/wh/{secret_token}",
        content=b'{"order_id": 5001}',
        headers={
            "Content-Type": "application/json",
            "X-Idempotency-Key": "order-5001-v1",
        },
    )
    assert second_res.status_code == 202
    assert second_res.headers.get("X-DeadHook-Duplicate") == "true"
    second_json = second_res.json()
    assert second_json["duplicate"] is True
    assert second_json["original_event_id"] == first_event_id
    assert second_json["idempotency_key"] == "order-5001-v1"
    second_event_id = second_json["event_id"]

    # 4. Inspect duplicate event in management API
    detail_res = await auth_client.get(f"/api/events/{second_event_id}")
    assert detail_res.status_code == 200
    detail_data = detail_res.json()
    assert detail_data["status"] == "filtered"
    assert detail_data["is_duplicate"] is True
    assert detail_data["idempotency_key"] == "order-5001-v1"
    assert detail_data["attempts_count"] == 0


# --- Audit RES-2 / RES-3: duplicate stubs and capacity eviction ---

@pytest.mark.asyncio
async def test_duplicate_stub_row_stores_no_payload_and_rejects_replay(auth_client, setup_test_db):
    """Audit RES-2: a duplicate row is a stub without a payload, so a
    duplicate storm cannot amplify storage. The original keeps its payload.
    The replay route refuses the stub: replaying it would dispatch an empty
    body."""
    await deduplication_store.clear()

    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Stub Dup Endpoint",
            "slug": "stub-dup-ep",
            "target_url": "https://example.com/webhook",
            "provider": "generic",
            "deduplication_enabled": True,
            "deduplication_window_sec": 300,
            "deduplication_header": "X-Idempotency-Key",
        },
    )
    assert create_res.status_code == 201
    secret_token = create_res.json()["secret_token"]

    body = b'{"order_id": 6001}'
    first_res = await auth_client.post(
        f"/wh/{secret_token}",
        content=body,
        headers={"Content-Type": "application/json", "X-Idempotency-Key": "order-6001-v1"},
    )
    assert first_res.status_code == 202
    original_id = first_res.json()["event_id"]

    dup_res = await auth_client.post(
        f"/wh/{secret_token}",
        content=body,
        headers={"Content-Type": "application/json", "X-Idempotency-Key": "order-6001-v1"},
    )
    assert dup_res.status_code == 202
    dup_id = dup_res.json()["event_id"]
    assert dup_id != original_id

    from sqlalchemy import select

    from app import database
    from app.models import EventStatus, WebhookEvent

    async with database.AsyncSessionLocal() as session:
        original = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == original_id)
        )
        dup = await session.scalar(select(WebhookEvent).where(WebhookEvent.id == dup_id))
    assert original is not None and dup is not None
    assert original.payload_text == '{"order_id": 6001}'
    assert dup.raw_payload == b""
    assert dup.is_duplicate is True
    assert dup.idempotency_key == "order-6001-v1"

    replay_res = await auth_client.post(f"/api/events/{dup_id}/replay")
    assert replay_res.status_code == 409

    async with database.AsyncSessionLocal() as session:
        still_dup = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == dup_id)
        )
    assert still_dup is not None
    assert still_dup.status == EventStatus.FILTERED


@pytest.mark.asyncio
async def test_dedup_capacity_evicts_expired_before_live():
    """Audit RES-3: at capacity, expired entries are swept before any live
    reservation is touched. (The store clamps max_entries to a floor of 100,
    so the test runs at that real capacity.)"""
    # Capacity 100: 99 live entries + 1 aged entry. The 100th insert must
    # sweep the aged entry instead of evicting a live one.
    store = DeduplicationStore(max_entries=100)
    for i in range(1, 100):
        await store.check_and_record("ep", f"k{i}", 300, f"evt_{i}")

    # Age k0 past its window (inserted first so it is also the FIFO head).
    await store.check_and_record("ep", "k0", 300, "evt_0")
    import time as time_mod

    store._entries["ep:k0"] = (time_mod.monotonic() - 1.0, "evt_0")

    is_dup, _ = await store.check_and_record("ep", "k_new", 300, "evt_new")
    assert is_dup is False
    assert "ep:k0" not in store._entries
    # Every live reservation survived.
    for i in range(1, 100):
        assert f"ep:k{i}" in store._entries
    assert "ep:k_new" in store._entries
    assert len(store._entries) == 100


@pytest.mark.asyncio
async def test_dedup_capacity_falls_back_to_fifo_when_all_live():
    """Audit RES-3, last resort: with every entry live, the oldest reservation
    is evicted. The residual replay gap equals the evicted entry's remaining
    TTL; the hard cap keeps memory bounded."""
    store = DeduplicationStore(max_entries=100)
    for i in range(100):
        await store.check_and_record("ep", f"k{i}", 300, f"evt_{i}")

    is_dup, _ = await store.check_and_record("ep", "k_new", 300, "evt_new")
    assert is_dup is False
    assert "ep:k0" not in store._entries
    assert "ep:k1" in store._entries
    assert "ep:k_new" in store._entries
    assert len(store._entries) == 100
