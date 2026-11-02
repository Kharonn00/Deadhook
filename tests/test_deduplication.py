"""Tests for Track 20: Inbound Webhook Deduplication & Idempotency Engine."""

import asyncio
import json
import pytest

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
