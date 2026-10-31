import asyncio
import base64
import json
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.models import Endpoint, WebhookEvent, EventStatus, User, ApiKey
from app.services.auth import generate_api_key, create_session_token
from app.services.crypto import encrypt_payload
from app.services.dispatcher import dispatch_event
from app.services.tunnel import TunnelManager, tunnel_manager
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_tunnel_manager_lifecycle():
    """Verify TunnelManager registers and unregisters clients accurately."""
    tm = TunnelManager()
    endpoint_id = "ep_test_lifecycle"

    class DummyWS:
        async def close(self, code=1000, reason=""):
            pass

    dummy1 = DummyWS()
    dummy2 = DummyWS()

    cid1 = await tm.register_client(endpoint_id, dummy1, mode="forward")
    assert tm.has_active_forwarder(endpoint_id) is True
    assert tm.has_active_monitors(endpoint_id) is False

    cid2 = await tm.register_client(endpoint_id, dummy2, mode="monitor")
    assert tm.has_active_monitors(endpoint_id) is True

    await tm.unregister_client(endpoint_id, cid1)
    assert tm.has_active_forwarder(endpoint_id) is False
    assert tm.has_active_monitors(endpoint_id) is True

    await tm.unregister_client(endpoint_id, cid2)
    assert tm.has_active_monitors(endpoint_id) is False


@pytest.mark.asyncio
async def test_tunnel_manager_dispatch_and_response():
    """Verify TunnelManager dispatches frames and correlates client response."""
    tm = TunnelManager()
    endpoint_id = "ep_test_dispatch"

    received_frames = []

    class MockWebSocket:
        def __init__(self):
            self.client_id = None

        async def send_text(self, text: str):
            data = json.loads(text)
            received_frames.append(data)
            # Simulate client sending back delivery result after 10ms
            delivery_id = data.get("delivery_id")
            asyncio.create_task(self._reply_result(delivery_id))

        async def _reply_result(self, delivery_id: str):
            await asyncio.sleep(0.01)
            await tm.handle_client_message(
                endpoint_id,
                self.client_id,
                {
                    "type": "delivery_result",
                    "delivery_id": delivery_id,
                    "status_code": 200,
                    "response_body": '{"ok": true}',
                    "latency_ms": 12.5,
                    "error": None,
                },
            )

        async def close(self, code=1000, reason=""):
            pass

    mock_ws = MockWebSocket()
    cid = await tm.register_client(endpoint_id, mock_ws, mode="forward")
    mock_ws.client_id = cid

    status_code, body, error, latency_ms = await tm.dispatch_to_tunnel(
        endpoint_id=endpoint_id,
        event_id="evt_test_123",
        http_method="POST",
        headers={"Content-Type": "application/json"},
        query_params={"foo": "bar"},
        raw_payload=b'{"hello": "world"}',
        timeout_sec=5.0,
    )

    assert status_code == 200
    assert body == '{"ok": true}'
    assert error is None
    assert latency_ms == 12.5
    assert len(received_frames) == 1
    assert received_frames[0]["event_id"] == "evt_test_123"
    assert received_frames[0]["payload_base64"] == base64.b64encode(b'{"hello": "world"}').decode("ascii")

    await tm.unregister_client(endpoint_id, cid)


def test_websocket_unauthorized_rejection():
    """Verify WebSocket tunnel closes unauthenticated requests with code 1008."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/ws/tunnel/ep_nonexistent") as ws:
            ws.receive_text()

    assert exc_info.value.code == 1008


@pytest.mark.asyncio
async def test_websocket_tenant_isolation_rejection(auth_user):
    """Verify WebSocket tunnel rejects clients targeting endpoints owned by other users."""
    async with TestSessionLocal() as session:
        # Create other user and endpoint
        other_user = User(
            id="usr_other_456",
            email="other@example.com",
            hashed_password="...",
            plan="free",
            is_active=True,
        )
        session.add(other_user)

        endpoint = Endpoint(
            id="ep_other_789",
            user_id="usr_other_456",
            name="Other Endpoint",
            slug="other-ep",
            target_url="https://example.com/wh",
            secret_token="sec_other_123",
        )
        session.add(endpoint)

        # Create API key for auth_user
        secret_key, key_hash, prefix = generate_api_key()
        api_key = ApiKey(
            id="key_auth_user",
            user_id=auth_user.id,
            name="Test Key",
            key_hash=key_hash,
            key_prefix=prefix,
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    client = TestClient(app)
    # auth_user tries to connect to other_user's endpoint
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/api/ws/tunnel/other-ep?api_key={secret_key}") as ws:
            ws.receive_text()

    assert exc_info.value.code == 1008


@pytest.mark.asyncio
async def test_websocket_handshake_success(auth_user):
    """Verify valid API key establishes tunnel and returns connected frame."""
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            id="ep_my_tunnel",
            user_id=auth_user.id,
            name="My Tunnel EP",
            slug="my-tunnel-ep",
            target_url="tunnel",
            secret_token="sec_my_tunnel_123",
        )
        session.add(endpoint)

        secret_key, key_hash, prefix = generate_api_key()
        api_key = ApiKey(
            id="key_success",
            user_id=auth_user.id,
            name="My Key",
            key_hash=key_hash,
            key_prefix=prefix,
            is_active=True,
        )
        session.add(api_key)
        await session.commit()

    client = TestClient(app)
    with client.websocket_connect(f"/api/ws/tunnel/my-tunnel-ep?api_key={secret_key}") as ws:
        frame_text = ws.receive_text()
        frame = json.loads(frame_text)
        assert frame["type"] == "connected"
        assert frame["endpoint_id"] == "ep_my_tunnel"
        assert frame["endpoint_slug"] == "my-tunnel-ep"
        assert frame["mode"] == "forward"


@pytest.mark.asyncio
async def test_dispatcher_tunnel_delivery_success(auth_user):
    """Verify dispatch_event routes payload through active tunnel and records DELIVERED."""
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            id="ep_dispatch_tun",
            user_id=auth_user.id,
            name="Dispatch Tunnel EP",
            slug="dispatch-tunnel-ep",
            target_url="tunnel",
            secret_token="sec_dispatch_tun",
            max_retries=3,
        )
        session.add(endpoint)

        event = WebhookEvent(
            id="evt_dispatch_tun",
            endpoint_id="ep_dispatch_tun",
            http_method="POST",
            headers={"content-type": "application/json", "stripe-signature": "t=123,v1=abc"},
            raw_payload=encrypt_payload(b'{"order_id": 999}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()

    # Register mock client on global tunnel_manager
    received_frames = []

    class MockTunnelWS:
        def __init__(self):
            self.client_id = None

        async def send_text(self, text: str):
            data = json.loads(text)
            received_frames.append(data)
            del_id = data.get("delivery_id")
            asyncio.create_task(self._reply(del_id))

        async def _reply(self, del_id: str):
            await asyncio.sleep(0.01)
            await tunnel_manager.handle_client_message(
                "ep_dispatch_tun",
                self.client_id,
                {
                    "type": "delivery_result",
                    "delivery_id": del_id,
                    "status_code": 200,
                    "response_body": '{"status": "ok_local"}',
                    "latency_ms": 15.0,
                    "error": None,
                },
            )

        async def close(self, code=1000, reason=""):
            pass

    mock_ws = MockTunnelWS()
    cid = await tunnel_manager.register_client("ep_dispatch_tun", mock_ws, mode="forward")
    mock_ws.client_id = cid

    try:
        async with TestSessionLocal() as session:
            is_success, error = await dispatch_event(session, "evt_dispatch_tun")

        assert is_success is True
        assert error is None
        assert len(received_frames) == 1
        assert received_frames[0]["event_id"] == "evt_dispatch_tun"
        assert received_frames[0]["headers"]["stripe-signature"] == "t=123,v1=abc"

        async with TestSessionLocal() as session:
            ev = await session.get(WebhookEvent, "evt_dispatch_tun")
            assert ev.status == EventStatus.DELIVERED
            assert ev.last_status_code == 200
            assert ev.attempts_count == 1
    finally:
        await tunnel_manager.unregister_client("ep_dispatch_tun", cid)


@pytest.mark.asyncio
async def test_dispatcher_tunnel_missing_client_failover(auth_user):
    """Verify endpoint with target_url='tunnel' marks 503 and RETRYING when no client is active."""
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            id="ep_no_client",
            user_id=auth_user.id,
            name="No Client EP",
            slug="no-client-ep",
            target_url="tunnel",
            secret_token="sec_no_client",
            max_retries=3,
        )
        session.add(endpoint)

        event = WebhookEvent(
            id="evt_no_client",
            endpoint_id="ep_no_client",
            http_method="POST",
            headers={"content-type": "application/json"},
            raw_payload=encrypt_payload(b'{"test": 1}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()

        is_success, error = await dispatch_event(session, "evt_no_client")

        assert is_success is False
        assert "No active developer tunnel connected" in error

        ev = await session.get(WebhookEvent, "evt_no_client")
        assert ev.status == EventStatus.RETRYING
        assert ev.last_status_code == 503
        assert ev.attempts_count == 1
