import asyncio
import base64
import json
import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from fastapi import WebSocket

logger = logging.getLogger(__name__)


class TunnelClient:
    """Represents a connected developer CLI client session."""

    def __init__(self, client_id: str, websocket: WebSocket, mode: str = "forward"):
        self.client_id = client_id
        self.websocket = websocket
        self.mode = mode  # "forward" or "monitor"
        self.connected_at = datetime.now(timezone.utc)
        self.last_ping_at = datetime.now(timezone.utc)


class TunnelManager:
    """Manages active developer WebSocket tunnel connections per endpoint."""

    def __init__(self):
        # endpoint_id -> Dict[client_id, TunnelClient]
        self._clients: Dict[str, Dict[str, TunnelClient]] = {}
        # delivery_id -> asyncio.Future
        self._pending_deliveries: Dict[str, asyncio.Future] = {}
        # delivery_id -> client_id
        self._delivery_clients: Dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def register_client(
        self,
        endpoint_id: str,
        websocket: WebSocket,
        mode: str = "forward",
    ) -> str:
        """Register a new tunnel client connection for an endpoint."""
        client_id = f"tun_{uuid.uuid4().hex[:12]}"
        client = TunnelClient(client_id, websocket, mode)

        async with self._lock:
            if endpoint_id not in self._clients:
                self._clients[endpoint_id] = {}

            # If registering a forwarder, disconnect previous forwarders cleanly
            if mode == "forward":
                old_forwarder_ids = [
                    cid for cid, c in self._clients[endpoint_id].items()
                    if c.mode == "forward"
                ]
                for old_cid in old_forwarder_ids:
                    old_c = self._clients[endpoint_id].pop(old_cid)
                    try:
                        await old_c.websocket.close(code=1000, reason="Replaced by new tunnel session")
                    except Exception:
                        pass

            self._clients[endpoint_id][client_id] = client

        logger.info(f"Tunnel client {client_id} registered for endpoint {endpoint_id} (mode={mode})")
        return client_id

    async def unregister_client(self, endpoint_id: str, client_id: str):
        """Unregister a disconnected tunnel client and fail in-flight deliveries."""
        async with self._lock:
            clients = self._clients.get(endpoint_id, {})
            client = clients.pop(client_id, None)
            if not clients and endpoint_id in self._clients:
                self._clients.pop(endpoint_id, None)

            # Cancel any pending deliveries waiting on this client
            abandoned_deliveries = [
                del_id for del_id, cid in self._delivery_clients.items()
                if cid == client_id
            ]
            for del_id in abandoned_deliveries:
                fut = self._pending_deliveries.pop(del_id, None)
                self._delivery_clients.pop(del_id, None)
                if fut and not fut.done():
                    fut.set_exception(ConnectionResetError("Tunnel client disconnected"))

        if client:
            logger.info(f"Tunnel client {client_id} unregistered from endpoint {endpoint_id}")

    def has_active_forwarder(self, endpoint_id: str) -> bool:
        """Check if an endpoint has an active forwarding client connected."""
        clients = self._clients.get(endpoint_id, {})
        return any(c.mode == "forward" for c in clients.values())

    def has_active_monitors(self, endpoint_id: str) -> bool:
        """Check if an endpoint has active monitor clients connected."""
        clients = self._clients.get(endpoint_id, {})
        return any(c.mode == "monitor" for c in clients.values())

    def _get_forwarder(self, endpoint_id: str) -> Optional[TunnelClient]:
        """Retrieve the active forwarding client for an endpoint."""
        clients = self._clients.get(endpoint_id, {})
        for client in clients.values():
            if client.mode == "forward":
                return client
        return None

    async def dispatch_to_tunnel(
        self,
        endpoint_id: str,
        event_id: str,
        http_method: str,
        headers: Dict[str, str],
        query_params: Dict[str, Any],
        raw_payload: bytes,
        timeout_sec: float = 10.0,
    ) -> Tuple[int, Optional[str], Optional[str], float]:
        """Dispatch a webhook payload through the active WebSocket tunnel."""
        client = self._get_forwarder(endpoint_id)
        if not client:
            raise ConnectionError(f"No active tunnel forwarder for endpoint {endpoint_id}")

        delivery_id = f"del_{uuid.uuid4().hex[:12]}"
        b64_payload = base64.b64encode(raw_payload).decode("ascii")

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()

        self._pending_deliveries[delivery_id] = future
        self._delivery_clients[delivery_id] = client.client_id

        frame = {
            "type": "webhook_event",
            "delivery_id": delivery_id,
            "event_id": event_id,
            "http_method": http_method,
            "headers": headers,
            "query_params": query_params,
            "payload_base64": b64_payload,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        try:
            await client.websocket.send_text(json.dumps(frame))
            result = await asyncio.wait_for(future, timeout=timeout_sec)
            raw_code = result.get("status_code", 200)
            try:
                status_code = int(raw_code)
                if not (100 <= status_code <= 599):
                    status_code = 502
            except (ValueError, TypeError):
                status_code = 502

            raw_body = result.get("response_body")
            body = str(raw_body)[:4096] if raw_body is not None else None

            raw_error = result.get("error")
            error = str(raw_error)[:4096] if raw_error is not None else None

            try:
                latency_ms = float(result.get("latency_ms", 0.0))
                if not math.isfinite(latency_ms) or latency_ms < 0:
                    latency_ms = 0.0
            except (ValueError, TypeError):
                latency_ms = 0.0

            return status_code, body, error, latency_ms
        finally:
            self._pending_deliveries.pop(delivery_id, None)
            self._delivery_clients.pop(delivery_id, None)

    async def handle_client_message(self, endpoint_id: str, client_id: str, data: dict):
        """Process messages received from the CLI client."""
        msg_type = data.get("type")

        if msg_type == "delivery_result":
            delivery_id = data.get("delivery_id")
            if delivery_id and delivery_id in self._pending_deliveries:
                # L-05: Ensure the client reporting result is the forwarder assigned to this delivery
                assigned_client_id = self._delivery_clients.get(delivery_id)
                if assigned_client_id == client_id:
                    fut = self._pending_deliveries[delivery_id]
                    if not fut.done():
                        fut.set_result(data)
                else:
                    logger.warning(
                        f"Tunnel client {client_id} attempted to report delivery {delivery_id} "
                        f"assigned to {assigned_client_id}"
                    )

        elif msg_type == "ping":
            clients = self._clients.get(endpoint_id, {})
            client = clients.get(client_id)
            if client:
                client.last_ping_at = datetime.now(timezone.utc)
                pong = {
                    "type": "pong",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                try:
                    await client.websocket.send_text(json.dumps(pong))
                except Exception:
                    pass

    async def broadcast_monitor_event(self, endpoint_id: str, event_data: dict):
        """Broadcast event notifications to connected monitor clients."""
        clients = self._clients.get(endpoint_id, {})
        monitor_clients = [c for c in clients.values() if c.mode == "monitor"]
        if not monitor_clients:
            return

        frame = {
            "type": "event_monitored",
            "data": event_data,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        raw_text = json.dumps(frame)

        for client in monitor_clients:
            try:
                await client.websocket.send_text(raw_text)
            except Exception:
                pass


tunnel_manager = TunnelManager()
