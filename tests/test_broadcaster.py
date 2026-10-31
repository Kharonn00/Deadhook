import asyncio
import json
from unittest.mock import AsyncMock, patch
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.models import Endpoint, WebhookEvent, EventStatus, User, ApiKey
from app.services.auth import generate_api_key, create_session_token
from app.services.crypto import encrypt_payload
from app.services.dispatcher import dispatch_event
from app.services.broadcaster import DashboardBroadcaster, broadcaster
from app.config import settings
from tests.conftest import TestSessionLocal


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

    assert len(received_user_1) == 1
    assert received_user_1[0]["event_id"] == "evt_alpha_1"
    assert len(received_user_2) == 0  # Beta must NOT receive Alpha's event

    # Clean up
    await b.unregister("usr_alpha", cid1)
    await b.unregister("usr_beta", cid2)
    assert b.has_active_clients("usr_alpha") is False
    assert b.has_active_clients("usr_beta") is False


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
