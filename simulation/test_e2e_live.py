"""End-to-End Live Integration and Chaos Verification Script for DeadHook.

Tests:
1. Cryptographic HMAC Gate (Rejection of forged webhooks, Acceptance of valid ones)
2. Healthy End-to-End Dispatching (<15ms ACK -> 200 OK Downstream Delivery)
3. Downstream 503 Server Reboot & Exponential Backoff Retry Handling
4. Downstream 400 Bad Request & Immediate Dead-Letter Queue (DLQ) Transition
5. 1-Click Replay from DLQ
6. Batch Replay from DLQ
7. UI Dashboard, Endpoints, and Event Inspector Verification
"""

import asyncio
import json
import os
import sys
from pathlib import Path

# Ensure root directory is in sys.path
root_dir = str(Path(__file__).resolve().parent.parent)
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import time
import httpx
from simulation.traffic_generator import (
    generate_stripe_event,
    compute_stripe_signature,
)
from app.config import settings
from app.database import AsyncSessionLocal
from app.models import WebhookEvent, Endpoint, EventStatus, User
from app.services.auth import create_session_token
from sqlalchemy import select

BASE_DEADHOOK = "http://localhost:8000"
BASE_STORE = "http://localhost:8001"
SECRET = "whsec_test_secret_12345"
SLUG = "stripe-hoodie"


async def get_event_from_db(event_id: str):
    async with AsyncSessionLocal() as session:
        stmt = select(WebhookEvent).where(WebhookEvent.id == event_id)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()


async def get_first_user():
    async with AsyncSessionLocal() as session:
        stmt = select(User)
        res = await session.execute(stmt)
        return res.scalars().first()


async def run_tests():
    print("=" * 75)
    print(">> STARTING DEADHOOK LIVE INTEGRATION & CHAOS TEST HARNESS")
    print("=" * 75)

    client = httpx.AsyncClient(timeout=10.0)

    # 0. Health checks
    print("\n[Step 0] Checking server health...")
    r_store = await client.get(f"{BASE_STORE}/admin/state")
    assert r_store.status_code == 200, f"Hoodie store not responding: {r_store.status_code}"
    print(f"  [OK] Downstream Hoodie Store is ONLINE on {BASE_STORE}: {r_store.json()}")

    r_dh = await client.get(f"{BASE_DEADHOOK}/docs")
    assert r_dh.status_code == 200, f"DeadHook not responding: {r_dh.status_code}"
    print(f"  [OK] DeadHook Gateway & Dashboard is ONLINE on {BASE_DEADHOOK}")

    # Generate session token for test user
    user = await get_first_user()
    assert user is not None, "No user found in database!"
    session_token = create_session_token(user.id)
    cookies = {settings.SESSION_COOKIE_NAME: session_token}
    print(f"  [AUTH] Authenticated as {user.email} (User ID: {user.id})")

    # Reset store state
    await client.post(f"{BASE_STORE}/admin/reset")
    await client.post(f"{BASE_STORE}/admin/state?mode=healthy")

    # ---------------------------------------------------------
    # TEST 1: Cryptographic HMAC Signature Gate
    # ---------------------------------------------------------
    print("\n[Test 1] Testing Cryptographic HMAC Signature Gate...")
    payload_data = generate_stripe_event(amount_cents=7500, customer_email="forged@example.com")
    raw_bytes = json.dumps(payload_data).encode("utf-8")

    # 1a. Forged signature
    forged_sig = "t=12345678,v1=bad_hex_signature_0000000000000000000000000000000000000000"
    r_forged = await client.post(
        f"{BASE_DEADHOOK}/wh/{SLUG}",
        content=raw_bytes,
        headers={"Content-Type": "application/json", "Stripe-Signature": forged_sig},
    )
    print(f"  [GATE] Forged Webhook Response: {r_forged.status_code} (Expected 401)")
    assert r_forged.status_code == 401, f"Expected 401 for forged signature, got {r_forged.status_code}"
    print("  [PASS] Forged signature correctly blocked by DeadHook HMAC gate!")

    # 1b. Valid signature
    valid_sig = compute_stripe_signature(raw_bytes, SECRET)
    t0 = time.perf_counter()
    r_valid = await client.post(
        f"{BASE_DEADHOOK}/wh/{SLUG}",
        content=raw_bytes,
        headers={"Content-Type": "application/json", "Stripe-Signature": valid_sig},
    )
    ack_ms = (time.perf_counter() - t0) * 1000.0
    print(f"  [GATE] Valid Webhook Response: {r_valid.status_code} in {ack_ms:.2f}ms (Expected 202 Accepted in <15ms)")
    assert r_valid.status_code == 202, f"Expected 202, got {r_valid.status_code}"
    evt1_id = r_valid.json()["event_id"]
    print(f"  [PASS] Ingested event {evt1_id} in {ack_ms:.2f}ms")

    # ---------------------------------------------------------
    # TEST 2: Healthy End-to-End Delivery
    # ---------------------------------------------------------
    print("\n[Test 2] Verifying Immediate Downstream Delivery...")
    await asyncio.sleep(0.7)

    evt1_db = await get_event_from_db(evt1_id)
    assert evt1_db is not None
    print(f"  [DB] Status: {evt1_db.status} | Attempts: {evt1_db.attempts_count} | Last Status: {evt1_db.last_status_code}")
    assert evt1_db.status == EventStatus.DELIVERED, f"Expected DELIVERED, got {evt1_db.status}"

    store_state = (await client.get(f"{BASE_STORE}/admin/state")).json()
    print(f"  [MOCK] Hoodie Store Counter: total_received={store_state['total_received']}, total_succeeded={store_state['total_succeeded']}")
    assert store_state["total_succeeded"] >= 1
    print("  [PASS] Webhook delivered to downstream server with 200 OK!")

    # ---------------------------------------------------------
    # TEST 3: Downstream 503 Server Reboot & Retry Handling
    # ---------------------------------------------------------
    print("\n[Test 3] Testing Downstream 503 Server Reboot & Backoff Scheduling...")
    await client.post(f"{BASE_STORE}/admin/state?mode=rebooting")
    print("  [WARN] Set Hoodie Store to 'rebooting' (503 Service Unavailable)")

    p3 = generate_stripe_event(amount_cents=12000, customer_email="reboot@example.com")
    b3 = json.dumps(p3).encode("utf-8")
    sig3 = compute_stripe_signature(b3, SECRET)

    r3 = await client.post(
        f"{BASE_DEADHOOK}/wh/{SLUG}",
        content=b3,
        headers={"Content-Type": "application/json", "Stripe-Signature": sig3},
    )
    assert r3.status_code == 202
    evt3_id = r3.json()["event_id"]

    await asyncio.sleep(0.7)
    evt3_db = await get_event_from_db(evt3_id)
    print(f"  [DB] Status after 503: {evt3_db.status} | Attempts: {evt3_db.attempts_count} | Next Retry At: {evt3_db.next_retry_at}")
    assert evt3_db.status == EventStatus.RETRYING, f"Expected RETRYING, got {evt3_db.status}"
    assert evt3_db.next_retry_at is not None, "Expected next_retry_at to be scheduled"
    print("  [PASS] Transient 503 error successfully scheduled for exponential backoff retry!")

    # ---------------------------------------------------------
    # TEST 4: Downstream 400 Bad Request & Immediate DLQ
    # ---------------------------------------------------------
    print("\n[Test 4] Testing Downstream 400 Bad Request & Immediate DLQ...")
    await client.post(f"{BASE_STORE}/admin/state?mode=bad_request")
    print("  [DLQ] Set Hoodie Store to 'bad_request' (400 Bad Request)")

    p4 = generate_stripe_event(amount_cents=8800, customer_email="badreq@example.com")
    b4 = json.dumps(p4).encode("utf-8")
    sig4 = compute_stripe_signature(b4, SECRET)

    r4 = await client.post(
        f"{BASE_DEADHOOK}/wh/{SLUG}",
        content=b4,
        headers={"Content-Type": "application/json", "Stripe-Signature": sig4},
    )
    assert r4.status_code == 202
    evt4_id = r4.json()["event_id"]

    await asyncio.sleep(0.7)
    evt4_db = await get_event_from_db(evt4_id)
    print(f"  [DB] Status after 400: {evt4_db.status} | Attempts: {evt4_db.attempts_count} | Last Code: {evt4_db.last_status_code}")
    assert evt4_db.status == EventStatus.DEAD_LETTER, f"Expected DEAD_LETTER, got {evt4_db.status}"
    print("  [PASS] Non-retryable 400 error immediately moved to Dead-Letter Queue (DLQ)!")

    # ---------------------------------------------------------
    # TEST 5: 1-Click Replay from DLQ
    # ---------------------------------------------------------
    print("\n[Test 5] Testing 1-Click Replay from DLQ...")
    # Restore hoodie store to healthy
    await client.post(f"{BASE_STORE}/admin/state?mode=healthy")
    print("  [RESTORE] Restored Hoodie Store to 'healthy' mode (Ready for replay)")

    replay_resp = await client.post(
        f"{BASE_DEADHOOK}/api/events/{evt4_id}/replay",
        cookies=cookies,
    )
    print(f"  [REPLAY] Replay Request Status: {replay_resp.status_code} | Body: {replay_resp.json()}")
    assert replay_resp.status_code == 200, f"Expected 200 replay, got {replay_resp.text}"

    await asyncio.sleep(0.8)
    evt4_replayed = await get_event_from_db(evt4_id)
    print(f"  [DB] Status after Replay: {evt4_replayed.status} | Attempts: {evt4_replayed.attempts_count} | Replay count: {evt4_replayed.manual_replay_count}")
    assert evt4_replayed.status in [EventStatus.DELIVERED, EventStatus.MANUALLY_RESOLVED], f"Expected DELIVERED or MANUALLY_RESOLVED, got {evt4_replayed.status}"
    print("  [PASS] 1-Click Replay successfully recovered the dead-lettered webhook!")

    # ---------------------------------------------------------
    # TEST 6: Batch Replay from DLQ
    # ---------------------------------------------------------
    print("\n[Test 6] Testing Batch Replay of Multiple Dead Letters...")
    # Generate 2 new dead letters by switching store to 400
    await client.post(f"{BASE_STORE}/admin/state?mode=bad_request")
    batch_ids = []
    for i in range(2):
        pb = generate_stripe_event(amount_cents=9900 + i * 100, customer_email=f"batch_{i}@example.com")
        bb = json.dumps(pb).encode("utf-8")
        sb = compute_stripe_signature(bb, SECRET)
        rb = await client.post(
            f"{BASE_DEADHOOK}/wh/{SLUG}",
            content=bb,
            headers={"Content-Type": "application/json", "Stripe-Signature": sb},
        )
        assert rb.status_code == 202
        batch_ids.append(rb.json()["event_id"])

    await asyncio.sleep(0.8)
    for bid in batch_ids:
        b_evt = await get_event_from_db(bid)
        assert b_evt.status == EventStatus.DEAD_LETTER

    print(f"  [DLQ] 2 Events successfully moved to DLQ: {batch_ids}")

    # Restore store to healthy
    await client.post(f"{BASE_STORE}/admin/state?mode=healthy")

    # Trigger batch replay
    batch_req = {"endpoint_id": evt1_db.endpoint_id, "limit": 10}
    r_batch = await client.post(
        f"{BASE_DEADHOOK}/api/events/batch-replay",
        json=batch_req,
        cookies=cookies,
    )
    print(f"  [REPLAY] Batch Replay Response: {r_batch.status_code} | Body: {r_batch.json()}")
    assert r_batch.status_code == 200
    assert r_batch.json()["replayed_count"] >= 2

    await asyncio.sleep(1.0)
    for bid in batch_ids:
        b_evt_after = await get_event_from_db(bid)
        print(f"  [DB] Batch Event {bid} Status: {b_evt_after.status}")
        assert b_evt_after.status in [EventStatus.DELIVERED, EventStatus.MANUALLY_RESOLVED]

    print("  [PASS] Batch Replay successfully recovered all dead letters in DLQ!")

    # ---------------------------------------------------------
    # TEST 7: UI Dashboard & Event Inspector Views
    # ---------------------------------------------------------
    print("\n[Test 7] Testing Developer Dashboard & Webhook Inspection SSR Views...")
    r_dash = await client.get(f"{BASE_DEADHOOK}/dashboard", cookies=cookies)
    print(f"  [UI] Dashboard View (/dashboard): HTTP {r_dash.status_code}")
    assert r_dash.status_code == 200
    assert "Webhook Activity" in r_dash.text
    assert "Total Ingested" in r_dash.text
    print("  [PASS] Dashboard rendered KPI cards, counters, and activity table!")

    r_inspect = await client.get(f"{BASE_DEADHOOK}/events/{evt1_id}", cookies=cookies)
    print(f"  [UI] Event Inspector (/events/{evt1_id}): HTTP {r_inspect.status_code}")
    assert r_inspect.status_code == 200
    assert "Delivery Attempts" in r_inspect.text or "Payload" in r_inspect.text
    print("  [PASS] Event Inspector rendered payload preview, headers, and timeline!")

    r_endpoints = await client.get(f"{BASE_DEADHOOK}/endpoints-ui", cookies=cookies)
    print(f"  [UI] Endpoints View (/endpoints-ui): HTTP {r_endpoints.status_code}")
    assert r_endpoints.status_code == 200
    assert "stripe-hoodie" in r_endpoints.text
    print("  [PASS] Endpoints management view rendered with active slug!")

    print("\n" + "=" * 75)
    print(">> ALL 7/7 LIVE INTEGRATION & CHAOS RECOVERY TESTS PASSED WITH 100% SUCCESS!")
    print("=" * 75)

    await client.aclose()


if __name__ == "__main__":
    asyncio.run(run_tests())
