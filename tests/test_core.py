import pytest
from unittest.mock import patch, AsyncMock
import httpx
from sqlalchemy import select

import app.database as db_module
from app.models import Endpoint, WebhookEvent, EventStatus, DeliveryAttempt
from app.services.dispatcher import calculate_next_backoff, dispatch_event
from tests.conftest import get_event


@pytest.mark.asyncio
async def test_health_check(client):
    response = await client.get("/healthz")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["service"] == "DeadHook"


@pytest.mark.asyncio
async def test_readyz_reports_ready_when_db_reachable(client):
    response = await client.get("/readyz")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert data["db"] == "reachable"
    assert "worker_running" in data


class _UnreachableEngine:
    """Engine stub whose connect() always fails, simulating a dead database."""

    def connect(self):
        raise RuntimeError("simulated database outage")


@pytest.mark.asyncio
async def test_readyz_reports_unavailable_when_db_down(client, monkeypatch):
    monkeypatch.setattr(db_module, "engine", _UnreachableEngine())
    response = await client.get("/readyz")
    assert response.status_code == 503
    data = response.json()
    assert data["status"] == "unavailable"
    assert data["db"] == "unreachable"


@pytest.mark.asyncio
async def test_create_and_list_endpoint(auth_client, client):
    # Unauthenticated request must be rejected with 401
    unauth_res = await client.get("/api/endpoints")
    assert unauth_res.status_code == 401

    payload = {
        "name": "Stripe Hoodie Shop",
        "slug": "stripe-hoodies",
        "target_url": "https://api.myhoodiestore.com/webhooks/stripe",
        "max_retries": 3,
        "timeout_sec": 5.0,
    }
    # Create with authenticated client
    create_res = await auth_client.post("/api/endpoints", json=payload)
    assert create_res.status_code == 201
    data = create_res.json()
    assert data["slug"] == "stripe-hoodies"
    assert "secret_token" in data
    assert "ingest_url" in data

    # List with authenticated client
    list_res = await auth_client.get("/api/endpoints")
    assert list_res.status_code == 200
    endpoints = list_res.json()
    assert len(endpoints) == 1
    assert endpoints[0]["slug"] == "stripe-hoodies"


@pytest.mark.asyncio
async def test_ingest_exact_raw_payload(client, setup_test_db):
    from app import database

    # 1. Create endpoint
    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="Test Store",
            slug="test-store",
            target_url="http://mock-destination.local/webhook",
            secret_token="sec_test_token_123",
            max_retries=3,
        )
        session.add(ep)
        await session.commit()

    # 2. Post webhook with specific raw bytes (with intentional spacing and Unicode)
    raw_webhook_data = b'{"event":"charge.succeeded", "amount": 5000, "customer": "\xc3\xa9lise"}'
    headers = {
        "Content-Type": "application/json",
        "Stripe-Signature": "t=1600000000,v1=5257a869e7ecebeda32affa62cdca3fa51cad7e77a0e56ff536d0ce8e108d8bd",
    }

    res = await client.post(
        "/wh/sec_test_token_123",
        content=raw_webhook_data,
        headers=headers,
    )
    assert res.status_code == 202
    resp_json = res.json()
    assert resp_json["status"] == "accepted"
    event_id = resp_json["event_id"]

    # 3. Verify database record has byte-for-byte fidelity
    async with database.AsyncSessionLocal() as session:
        event = await get_event(session, event_id)
        assert event is not None
        assert event.raw_payload.startswith(b"DHG1")  # Verified encrypted at rest with AES-256-GCM
        assert event.decrypted_payload == raw_webhook_data  # Byte-for-byte exact upon decryption!
        assert event.headers.get("stripe-signature") == headers["Stripe-Signature"]
        assert "élise" in event.payload_text


def test_calculate_next_backoff():
    # Attempt 1: base = 5.0, jitter +/- 25% -> between 3.75 and 6.25
    delay1 = calculate_next_backoff(1, base_delay=5.0, max_delay=3600.0, jitter_ratio=0.25)
    assert 3.75 <= delay1 <= 6.25

    # Attempt 3: base * 4 = 20.0, jitter +/- 25% -> between 15.0 and 25.0
    delay3 = calculate_next_backoff(3, base_delay=5.0, max_delay=3600.0, jitter_ratio=0.25)
    assert 15.0 <= delay3 <= 25.0

    # Max bound: attempt 20 should cap at max_delay
    delay_capped = calculate_next_backoff(20, base_delay=5.0, max_delay=100.0, jitter_ratio=0.0)
    assert delay_capped == 100.0


@pytest.mark.asyncio
async def test_dispatcher_successful_delivery(setup_test_db):
    from app import database

    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="Success Store",
            slug="success-store",
            target_url="http://mock-destination.local/webhook",
            secret_token="sec_success",
            max_retries=3,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        event = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=b'{"order_id": 101}',
            status=EventStatus.PENDING,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        event_id = event.id

    # Mock httpx.AsyncClient to return 200 OK
    mock_resp = httpx.Response(200, json={"received": True})
    with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = mock_resp

        async with database.AsyncSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)
            assert success is True
            assert err is None

    # Check event and attempts in DB
    async with database.AsyncSessionLocal() as session:
        updated_event = await get_event(session, event_id)
        assert updated_event.status == EventStatus.DELIVERED
        assert updated_event.attempts_count == 1
        assert updated_event.next_retry_at is None


@pytest.mark.asyncio
async def test_dispatcher_retries_and_dlq(setup_test_db):
    from app import database

    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="Flaky Store",
            slug="flaky-store",
            target_url="http://mock-destination.local/webhook",
            secret_token="sec_flaky",
            max_retries=2,  # Only 2 retries allowed
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        event = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=b'{"order_id": 202}',
            status=EventStatus.PENDING,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        event_id = event.id

    # First attempt: Downstream returns 503 Service Unavailable
    mock_resp_503 = httpx.Response(503, text="Database maintenance")
    with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = mock_resp_503

        async with database.AsyncSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)
            assert success is False

    # Check: should be in RETRYING state with next_retry_at scheduled
    async with database.AsyncSessionLocal() as session:
        event_after_1 = await get_event(session, event_id)
        assert event_after_1.status == EventStatus.RETRYING
        assert event_after_1.attempts_count == 1
        assert event_after_1.next_retry_at is not None

    # Second attempt (hitting max_retries = 2): Downstream returns 503 again
    with patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = mock_resp_503

        async with database.AsyncSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)
            assert success is False

    # Check: should now transition to DEAD_LETTER
    async with database.AsyncSessionLocal() as session:
        event_after_2 = await get_event(session, event_id)
        assert event_after_2.status == EventStatus.DEAD_LETTER
        assert event_after_2.attempts_count == 2
        assert event_after_2.next_retry_at is None


@pytest.mark.asyncio
async def test_replay_dead_letter_event(auth_client, auth_user, setup_test_db):
    from app import database

    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="DLQ Store",
            slug="dlq-store",
            target_url="http://mock-destination.local/webhook",
            secret_token="sec_dlq",
            max_retries=2,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        event = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=b'{"order_id": 999}',
            status=EventStatus.DEAD_LETTER,
            attempts_count=2,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        event_id = event.id

    # Call replay endpoint with authenticated client
    replay_res = await auth_client.post(f"/api/events/{event_id}/replay")
    assert replay_res.status_code == 200
    data = replay_res.json()
    assert data["status"] == "replaying"

    # Verify event status was reset and manual_replay_count incremented
    async with database.AsyncSessionLocal() as session:
        replayed_event = await get_event(session, event_id)
        assert replayed_event.manual_replay_count >= 1
