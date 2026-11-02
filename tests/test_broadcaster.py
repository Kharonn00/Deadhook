import asyncio
import json
from typing import cast
from unittest.mock import AsyncMock, patch
import pytest
from fastapi import WebSocket
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.models import Endpoint, WebhookEvent, EventStatus, User, ApiKey
from app.services.auth import generate_api_key, create_session_token
from app.services.crypto import encrypt_payload
from app.services.dispatcher import dispatch_event
from app.services.broadcaster import (
    CLIENT_QUEUE_MAX_SIZE,
    DashboardBroadcaster,
    broadcaster,
)
from app.config import settings
from tests.conftest import TestSessionLocal


async def _wait_for_frames(received: list, expected: int, timeout: float = 1.0) -> bool:
    """Waits until a client received the expected number of frames."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while len(received) < expected and loop.time() < deadline:
        await asyncio.sleep(0.005)
    return len(received) >= expected


@pytest.mark.asyncio
async def test_broadcaster_unit_tenant_isolation():
    """Verify broadcaster pushes events strictly to matching user connections."""
    b = DashboardBroadcaster()

    received_user_1 = []
    received_user_2 = []

    class MockWS:
        def __init__(self, target_list):
            self.target_list = target_list

        async def send_text(self, text: str):
            self.target_list.append(json.loads(text))

    ws1 = MockWS(received_user_1)
    ws2 = MockWS(received_user_2)

    cid1 = await b.register("usr_alpha", ws1)
    cid2 = await b.register("usr_beta", ws2)

    assert b.has_active_clients("usr_alpha") is True
    assert b.has_active_clients("usr_beta") is True

    # Broadcast to user_alpha
    await b.broadcast_event(
        "usr_alpha",
        {"type": "event_ingested", "event_id": "evt_alpha_1"},
    )

    assert await _wait_for_frames(received_user_1, 1)
    assert received_user_1[0]["event_id"] == "evt_alpha_1"
    assert len(received_user_2) == 0  # Beta must NOT receive Alpha's event

    # Clean up
    await b.unregister("usr_alpha", cid1)
    await b.unregister("usr_beta", cid2)
    assert b.has_active_clients("usr_alpha") is False
    assert b.has_active_clients("usr_beta") is False


@pytest.mark.asyncio
async def test_slow_client_does_not_block_broadcast():
    """Verify a stalled dashboard socket cannot delay the caller.

    Ingest and dispatch await broadcast_event. A client that stops reading must
    not add its latency to the webhook response.
    """

    class StalledWS:
        def __init__(self):
            self.calls = 0

        async def send_text(self, text: str):
            self.calls += 1
            await asyncio.sleep(10)

    b = DashboardBroadcaster()
    user_id = "usr_stalled"
    client_id = await b.register(user_id, cast(WebSocket, StalledWS()))

    loop = asyncio.get_running_loop()
    started = loop.time()
    for _ in range(20):
        await b.broadcast_event(user_id, {"type": "event_ingested", "event_id": "evt_x"})
    elapsed = loop.time() - started

    assert elapsed < 0.5, f"broadcast blocked for {elapsed:.2f}s on a stalled client"

    await b.unregister(user_id, client_id)
    assert b.has_active_clients(user_id) is False


@pytest.mark.asyncio
async def test_full_client_queue_drops_oldest_frame():
    """Verify a full client queue drops frames instead of growing without limit."""

    class StalledWS:
        async def send_text(self, text: str):
            await asyncio.sleep(10)

    b = DashboardBroadcaster()
    user_id = "usr_overflow"
    client_id = await b.register(user_id, cast(WebSocket, StalledWS()))

    for index in range(CLIENT_QUEUE_MAX_SIZE + 5):
        await b.broadcast_event(user_id, {"type": "event_ingested", "event_id": f"evt_{index}"})

    assert b.dropped_frames >= 1

    await b.unregister(user_id, client_id)


def test_websocket_events_unauthorized():
    """Verify unauthenticated connections to /api/ws/events are rejected with code 1008."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/ws/events") as ws:
            ws.receive_text()

    assert exc_info.value.code == 1008


@pytest.mark.asyncio
async def test_websocket_events_handshake_with_api_key(auth_user):
    """Verify valid credentials establish dashboard stream and return connected frame."""
    secret_key, key_hash, prefix = generate_api_key()
    async with TestSessionLocal() as session:
        api_key = ApiKey(
            id="key_broadcaster_test",
            user_id=auth_user.id,
            name="Broadcaster Key",
            key_hash=key_hash,
            key_prefix=prefix,
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    client = TestClient(app)
    with client.websocket_connect(f"/api/ws/events?api_key={secret_key}") as ws:
        msg = ws.receive_text()
        frame = json.loads(msg)
        assert frame["type"] == "stream_connected"
        assert frame["user_id"] == auth_user.id

        # Test keepalive ping/pong
        ws.send_text(json.dumps({"type": "ping"}))
        pong_msg = ws.receive_text()
        pong = json.loads(pong_msg)
        assert pong["type"] == "pong"


@pytest.mark.asyncio
async def test_websocket_events_live_ingest_and_update_stream(auth_user):
    """Verify live ingest and dispatcher delivery push frames to the dashboard stream."""
    secret_key, key_hash, prefix = generate_api_key()
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            id="ep_stream_test",
            user_id=auth_user.id,
            name="Stream Test EP",
            slug="stream-test-ep",
            target_url="https://example.com/wh",
            secret_token="sec_stream_test",
        )
        session.add(endpoint)

        api_key = ApiKey(
            id="key_stream_test",
            user_id=auth_user.id,
            name="Stream Key",
            key_hash=key_hash,
            key_prefix=prefix,
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    client = TestClient(app)
    with client.websocket_connect(f"/api/ws/events?api_key={secret_key}") as ws:
        connected = json.loads(ws.receive_text())
        assert connected["type"] == "stream_connected"

        # Ingest a webhook to this endpoint
        with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
            mock_broker = AsyncMock()
            mock_broker_fn.return_value = mock_broker
            resp = client.post(
                "/wh/sec_stream_test",
                content=b'{"event": "payment_received"}',
                headers={"Content-Type": "application/json"},
            )
            assert resp.status_code == 202
            event_id = resp.json()["event_id"]

        # Read live ingestion frame from WebSocket stream
        ingest_frame = json.loads(ws.receive_text())
        assert ingest_frame["type"] == "event_ingested"
        assert ingest_frame["event"]["id"] == event_id
        assert ingest_frame["event"]["endpoint_slug"] == "stream-test-ep"
        assert ingest_frame["event"]["status"] == "pending"

        # Simulate dispatcher delivery update
        await broadcaster.broadcast_event(
            auth_user.id,
            {
                "type": "event_updated",
                "event_id": event_id,
                "status": "delivered",
                "attempts_count": 1,
                "max_retries": 5,
                "last_status_code": 200,
                "last_error": None,
                "latency_ms": 18.4,
                "is_success": True,
            },
        )

        update_frame = json.loads(ws.receive_text())
        assert update_frame["type"] == "event_updated"
        assert update_frame["event_id"] == event_id
        assert update_frame["status"] == "delivered"
        assert update_frame["last_status_code"] == 200
