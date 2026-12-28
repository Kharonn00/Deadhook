"""CLI WebSocket tunnel: relays buffered webhook payloads to a local listener.

A developer runs 'deadhook listen' locally. The service validates the API key
and the Host header, then forwards webhook payloads over one WebSocket.
Auth or policy failures close the socket with code 1008.
"""

import asyncio
import base64
import json
import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from fastapi import WebSocket
from app.config import settings

logger = logging.getLogger(__name__)

# The cap bounds memory and sockets for one user across all endpoints.
MAX_WS_CONNECTIONS_PER_USER = 10
# Upper bound for one tunnel frame write. A client that stops reading blocks
# send_text on TCP backpressure; the dispatch path holds a shared dispatch
# permit, so the write must never wait without a deadline.
TUNNEL_SEND_TIMEOUT_SEC: float = 5.0


async def _send_text_locked(client: "TunnelClient", text: str) -> None:
    """Send one text frame to a client while holding its send lock."""
    async with client.send_lock:
        await client.websocket.send_text(text)


class TunnelClient:
    """Represents a connected developer CLI client session."""

    def __init__(
        self,
        client_id: str,
        websocket: WebSocket,
        mode: str = "forward",
        user_id: Optional[str] = None,
    ):
        self.client_id = client_id
        self.websocket = websocket
        self.mode = mode  # "forward" or "monitor"
        self.user_id = user_id
        self.connected_at = datetime.now(timezone.utc)
        self.last_ping_at = datetime.now(timezone.utc)
        self.send_lock = asyncio.Lock()


class TunnelManager:
    """Manages active developer WebSocket tunnel connections per endpoint.

    State lives in process memory because delivery is endpoint-scoped and
    low-latency. The init warning covers split-process deployments.
    """

    def __init__(self):
        # endpoint_id -> Dict[client_id, TunnelClient]
        self._clients: Dict[str, Dict[str, TunnelClient]] = {}
        # delivery_id -> asyncio.Future
        self._pending_deliveries: Dict[str, asyncio.Future] = {}
        # delivery_id -> client_id
        self._delivery_clients: Dict[str, str] = {}
        self._lock = asyncio.Lock()
        if settings.PROCESS_MODE != "server" or settings.STATE_BACKEND == "redis":
            logger.warning(
                "TunnelManager is process-local and does not bridge across split processes "
                "(PROCESS_MODE=%s, STATE_BACKEND=%s). tunnel:// targets will return a retryable error "
                "when no local forwarder is connected.",
                settings.PROCESS_MODE,
                settings.STATE_BACKEND,
            )

    async def register_client(
        self,
        endpoint_id: str,
        websocket: WebSocket,
        mode: str = "forward",
        user_id: Optional[str] = None,
    ) -> str:
        """Register a new tunnel client connection for an endpoint."""
        client_id = f"tun_{uuid.uuid4().hex[:12]}"
        client = TunnelClient(client_id, websocket, mode, user_id=user_id)

        replaced_forwarders: list[TunnelClient] = []
        async with self._lock:
            # The lock makes the per-user count and the registration atomic.
            if user_id:
                user_count = sum(
                    1
                    for ep_clients in self._clients.values()
                    for c in ep_clients.values()
                    if c.user_id == user_id
                )
                if user_count >= MAX_WS_CONNECTIONS_PER_USER:
                    raise ValueError(
                        f"Maximum concurrent tunnel connections ({MAX_WS_CONNECTIONS_PER_USER}) reached"
                    )

            if endpoint_id not in self._clients:
                self._clients[endpoint_id] = {}

            # If registering a forwarder, collect previous forwarders to close outside the lock
            if mode == "forward":
                old_forwarder_ids = [
                    cid for cid, c in self._clients[endpoint_id].items()
                    if c.mode == "forward"
                ]
                for old_cid in old_forwarder_ids:
                    old_c = self._clients[endpoint_id].pop(old_cid)
                    replaced_forwarders.append(old_c)
                if replaced_forwarders:
                    replaced_ids = {c.client_id for c in replaced_forwarders}
                    abandoned = [
                        del_id for del_id, cid in self._delivery_clients.items()
                        if cid in replaced_ids
                    ]
                    for del_id in abandoned:
                        fut = self._pending_deliveries.pop(del_id, None)
                        self._delivery_clients.pop(del_id, None)
                        if fut and not fut.done():
                            fut.set_exception(ConnectionResetError("Replaced by new tunnel session"))

            self._clients[endpoint_id][client_id] = client

        for old_c in replaced_forwarders:
            try:
                await old_c.websocket.close(code=1000, reason="Replaced by new tunnel session")
            except Exception:
                pass

        logger.info(f"Tunnel client {client_id} registered for endpoint {endpoint_id} (mode={mode})")
        return client_id

    async def send_frame(self, endpoint_id: str, client_id: str, frame: dict) -> None:
        """Send a JSON frame to a registered tunnel client under its send lock."""
        async with self._lock:
            client = self._clients.get(endpoint_id, {}).get(client_id)
        if client is None:
            raise ConnectionResetError("Tunnel client not registered")
        await _send_text_locked(client, json.dumps(frame))

    async def stop(self) -> None:
        """Close all active tunnel sockets and fail pending deliveries on shutdown."""
        async with self._lock:
            all_clients = [
                c
                for ep_clients in self._clients.values()
                for c in ep_clients.values()
            ]
            self._clients.clear()
            for del_id, fut in list(self._pending_deliveries.items()):
                if not fut.done():
                    fut.set_exception(ConnectionResetError("Server shutting down"))
            self._pending_deliveries.clear()
            self._delivery_clients.clear()

        for client in all_clients:
            try:
                await client.websocket.close(code=1001, reason="Server shutting down")
            except Exception:
                pass

    async def disconnect_user(self, user_id: str, code: int = 1008) -> int:
        """Close and unregister all active tunnel sockets for a user.

        Code 1008 marks a policy failure: logout, a password reset, or key
        revocation. Abandoned deliveries fail fast so callers do not wait.
        """
        if not user_id:
            return 0
        removed: list[TunnelClient] = []
        async with self._lock:
            empty_eps = []
            for ep_id, ep_clients in self._clients.items():
                matching_ids = [cid for cid, c in ep_clients.items() if c.user_id == user_id]
                for cid in matching_ids:
                    removed.append(ep_clients.pop(cid))
                if not ep_clients:
                    empty_eps.append(ep_id)
            for ep_id in empty_eps:
                self._clients.pop(ep_id, None)

            removed_ids = {c.client_id for c in removed}
            abandoned = [
                del_id for del_id, cid in self._delivery_clients.items()
                if cid in removed_ids
            ]
            for del_id in abandoned:
                fut = self._pending_deliveries.pop(del_id, None)
                self._delivery_clients.pop(del_id, None)
                if fut and not fut.done():
                    fut.set_exception(ConnectionResetError("Tunnel client disconnected"))

        for client in removed:
            try:
                await client.websocket.close(code=code, reason="Session terminated")
            except Exception:
                pass
        return len(removed)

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

        # A unique delivery id lets the CLI answer for exactly one payload.
        delivery_id = f"del_{uuid.uuid4().hex[:12]}"
        # The tunnel uses JSON text frames, so raw bytes need base64 encoding.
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
            try:
                # Bound the frame write. Lock wait and send both count
                # against the deadline, so a stalled client cannot hold a
                # shared dispatch permit.
                write_timeout = min(max(float(timeout_sec), 0.1), TUNNEL_SEND_TIMEOUT_SEC)
                await asyncio.wait_for(
                    _send_text_locked(client, json.dumps(frame)),
                    timeout=write_timeout,
                )
            except Exception:
                await self.unregister_client(endpoint_id, client.client_id)
                raise
            # The future resolves when the CLI sends a delivery_result frame.
            # The timeout bounds the wait, because the target may not answer.
            result = await asyncio.wait_for(future, timeout=timeout_sec)
            # The CLI result is untrusted input, so clamp it to valid values.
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
            # Remove the registration even on timeout, to stop a state leak.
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
                    await asyncio.wait_for(
                        _send_text_locked(client, json.dumps(pong)),
                        timeout=1.0,
                    )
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
                # The deadline covers the lock wait and the write together.
                await asyncio.wait_for(
                    _send_text_locked(client, raw_text),
                    timeout=1.0,
                )
            except Exception:
                pass


tunnel_manager = TunnelManager()
