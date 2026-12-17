"""Dashboard WebSocket fan-out with per-client bounded queues.

Ingest and dispatch must not wait on a browser socket. A stalled dashboard
client would otherwise add its latency to the 202 Accepted response.

Each client owns a bounded queue and one drain task. When a queue is full, the
oldest frame is dropped. A slow reader then loses frames instead of blocking
the server.
"""

import asyncio
import json
import logging
import uuid
from typing import Dict, List, Optional

from fastapi import WebSocket

logger = logging.getLogger(__name__)

# Frames held per client before the oldest frame is dropped.
CLIENT_QUEUE_MAX_SIZE = 100
# The cap bounds concurrent sockets for one user and stops socket leaks.
MAX_WS_CONNECTIONS_PER_USER = 10


class _Client:
    """One dashboard connection with its outbound queue and drain task."""

    __slots__ = ("websocket", "queue", "task")

    def __init__(self, websocket: WebSocket, queue: "asyncio.Queue[str]", task: "asyncio.Task"):
        self.websocket = websocket
        self.queue = queue
        self.task = task


class DashboardBroadcaster:
    """Manages active browser WebSocket connections to push real-time dashboard updates."""

    def __init__(self):
        # user_id -> Dict[client_id, _Client]
        self._connections: Dict[str, Dict[str, _Client]] = {}
        # Connections without user_id (local development / debug mode)
        self._anon_connections: Dict[str, _Client] = {}
        self._lock = asyncio.Lock()
        # Frames dropped because a client queue was full.
        self.dropped_frames = 0
        self._instance_id = f"proc_{uuid.uuid4().hex[:8]}"
        self._pubsub_task: Optional[asyncio.Task] = None
        self.is_running = False

    async def start(self) -> None:
        """Start the Redis Pub/Sub listener if Redis is configured."""
        self.is_running = True
        try:
            from app.services.redis_client import get_redis_client
            client = get_redis_client()
            if client and self._pubsub_task is None:
                self._pubsub_task = asyncio.create_task(self._listen_redis())
                logger.info("DashboardBroadcaster Redis Pub/Sub listener started.")
        except Exception as exc:
            logger.debug(f"DashboardBroadcaster Redis listener could not be started: {exc}")

    async def stop(self) -> None:
        """Stop the Redis Pub/Sub listener and cancel active client drain tasks."""
        self.is_running = False
        if self._pubsub_task is not None:
            self._pubsub_task.cancel()
            try:
                await self._pubsub_task
            except asyncio.CancelledError:
                pass
            self._pubsub_task = None
        async with self._lock:
            clients = [
                client
                for conns in self._connections.values()
                for client in conns.values()
            ] + list(self._anon_connections.values())
            self._connections.clear()
            self._anon_connections.clear()
        for client in clients:
            if not client.task.done():
                client.task.cancel()
        if clients:
            await asyncio.gather(*(c.task for c in clients), return_exceptions=True)
        for client in clients:
            try:
                await client.websocket.close(code=1001, reason="Server shutting down")
            except Exception:
                pass

    async def _listen_redis(self) -> None:
        """Listen for broadcast frames published by other processes (e.g. workers)."""
        from app.services.redis_client import get_redis_client
        while self.is_running:
            client = get_redis_client()
            if not client:
                await asyncio.sleep(2.0)
                continue
            try:
                pubsub = client.pubsub()
                await pubsub.subscribe("deadhook:broadcast:events")
                while self.is_running:
                    # The 1 second timeout lets the loop check is_running
                    # between messages instead of blocking forever.
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    # Yield to the loop only when no message arrived; a
                    # delivered message already returned control promptly.
                    if msg is None:
                        await asyncio.sleep(0.01)
                    if msg and msg.get("type") == "message":
                        raw = msg.get("data")
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8")
                        try:
                            payload = json.loads(raw)
                            # Redis also delivers the publisher's own message,
                            # so skip the echo to avoid a double broadcast.
                            if payload.get("sender_id") != self._instance_id:
                                if payload.get("type") == "disconnect_user":
                                    target_user_id = payload.get("user_id")
                                    close_code = int(payload.get("code", 1008))
                                    if target_user_id:
                                        await self._local_disconnect_user(
                                            target_user_id, code=close_code
                                        )
                                        try:
                                            from app.services.tunnel import tunnel_manager
                                            await tunnel_manager.disconnect_user(
                                                target_user_id, code=close_code
                                            )
                                        except Exception:
                                            pass
                                else:
                                    user_id = payload.get("user_id")
                                    event_data = payload.get("event_data", {})
                                    await self._local_broadcast(user_id, event_data)
                        except Exception as parse_err:
                            logger.debug(f"Invalid Pub/Sub broadcast payload: {parse_err}")
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug(f"Redis Pub/Sub subscriber connection interrupted: {exc}")
                await asyncio.sleep(2.0)
            finally:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass

    async def register(self, user_id: Optional[str], websocket: WebSocket) -> str:
        """Register a new dashboard client connection and start its drain task."""
        client_id = f"dash_{uuid.uuid4().hex[:12]}"
        queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=CLIENT_QUEUE_MAX_SIZE)

        async with self._lock:
            if user_id:
                existing = self._connections.get(user_id, {})
                if len(existing) >= MAX_WS_CONNECTIONS_PER_USER:
                    raise ValueError(
                        f"Maximum concurrent dashboard connections ({MAX_WS_CONNECTIONS_PER_USER}) reached"
                    )
                if user_id not in self._connections:
                    self._connections[user_id] = {}
                task = asyncio.create_task(self._drain(user_id, client_id, websocket, queue))
                self._connections[user_id][client_id] = _Client(websocket, queue, task)
            else:
                task = asyncio.create_task(self._drain(user_id, client_id, websocket, queue))
                self._anon_connections[client_id] = _Client(websocket, queue, task)

        logger.debug(f"Dashboard client {client_id} connected (user={user_id})")
        return client_id

    async def _local_disconnect_user(self, user_id: str, code: int = 1008) -> int:
        """Close and unregister all local active dashboard sockets for a user."""
        if not user_id:
            return 0
        async with self._lock:
            clients = list(self._connections.pop(user_id, {}).values())

        for client in clients:
            if not client.task.done():
                client.task.cancel()
            try:
                await client.websocket.close(code=code, reason="Session terminated")
            except Exception:
                pass
        return len(clients)

    async def disconnect_user(self, user_id: str, code: int = 1008) -> int:
        """Close and unregister all active dashboard sockets for a user.

        Code 1008 marks a policy failure: logout, a password reset, or key
        revocation. Closes local sockets and publishes a control message over
        Redis Pub/Sub so peer workers also disconnect the user's sockets.
        """
        if not user_id:
            return 0
        closed = await self._local_disconnect_user(user_id, code=code)

        try:
            from app.services.redis_client import get_redis_client
            client = get_redis_client()
            if client:
                envelope = json.dumps({
                    "type": "disconnect_user",
                    "sender_id": self._instance_id,
                    "user_id": user_id,
                    "code": code,
                })
                await client.publish("deadhook:broadcast:events", envelope)
        except Exception as exc:
            logger.debug(f"Failed to publish disconnect_user control event to Redis: {exc}")

        return closed

    async def unregister(self, user_id: Optional[str], client_id: str) -> None:
        """Unregister a disconnected dashboard client and stop its drain task."""
        client: Optional[_Client] = None

        async with self._lock:
            if user_id and user_id in self._connections:
                client = self._connections[user_id].pop(client_id, None)
                if not self._connections[user_id]:
                    self._connections.pop(user_id, None)
            else:
                client = self._anon_connections.pop(client_id, None)

        if client is not None and not client.task.done():
            client.task.cancel()

        logger.debug(f"Dashboard client {client_id} disconnected (user={user_id})")

    def has_active_clients(self, user_id: Optional[str] = None) -> bool:
        """Check if any dashboard clients are actively connected."""
        if user_id:
            return bool(self._connections.get(user_id))
        return bool(self._anon_connections) or bool(self._connections)

    async def _local_broadcast(self, user_id: Optional[str], event_data: dict) -> None:
        """Enqueues the frame to local client queues.

        Targets are collected first; with no local clients the JSON
        serialization is skipped entirely. Redis publication still happens in
        `broadcast_event` for cross-process delivery.
        """
        targets: List[_Client] = []

        async with self._lock:
            if user_id and user_id in self._connections:
                targets.extend(list(self._connections[user_id].values()))
            if not user_id:
                targets.extend(list(self._anon_connections.values()))

        if not targets:
            return

        raw_text = json.dumps(event_data)
        for client in targets:
            self._enqueue(client, raw_text)

    async def broadcast_event(self, user_id: Optional[str], event_data: dict) -> None:
        """Queue an event update for active dashboard sessions.

        Enqueues to local client sockets and publishes to Redis Pub/Sub for cross-process delivery.
        This method never awaits a socket write, preserving the latency budget.
        """
        await self._local_broadcast(user_id, event_data)

        try:
            from app.services.redis_client import get_redis_client
            client = get_redis_client()
            if client:
                envelope = json.dumps({
                    "sender_id": self._instance_id,
                    "user_id": user_id,
                    "event_data": event_data,
                })
                await client.publish("deadhook:broadcast:events", envelope)
        except Exception as exc:
            logger.debug(f"Failed to publish broadcast event to Redis: {exc}")

    async def send_to_client(
        self,
        user_id: Optional[str],
        client_id: str,
        event_data: dict,
    ) -> bool:
        """Enqueue a frame onto one registered client's drain queue."""
        async with self._lock:
            if user_id and user_id in self._connections:
                client = self._connections[user_id].get(client_id)
            else:
                client = self._anon_connections.get(client_id)
        if client is None:
            return False
        self._enqueue(client, json.dumps(event_data))
        return True

    def _enqueue(self, client: _Client, raw_text: str) -> None:
        """Adds one frame to a client queue. Drops the oldest frame when full."""
        try:
            client.queue.put_nowait(raw_text)
            return
        except asyncio.QueueFull:
            pass

        self.dropped_frames += 1
        try:
            client.queue.get_nowait()
        except asyncio.QueueEmpty:
            pass

        try:
            client.queue.put_nowait(raw_text)
        except asyncio.QueueFull:
            pass

    async def _drain(
        self,
        user_id: Optional[str],
        client_id: str,
        websocket: WebSocket,
        queue: "asyncio.Queue[str]",
    ) -> None:
        """Sends queued frames to one client until the socket fails or the task is cancelled."""
        while True:
            raw_text = await queue.get()
            try:
                await websocket.send_text(raw_text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(f"Failed to push frame to dashboard client {client_id}: {exc}")
                await self.unregister(user_id, client_id)
                return


broadcaster = DashboardBroadcaster()
