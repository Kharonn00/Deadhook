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

    async def register(self, user_id: Optional[str], websocket: WebSocket) -> str:
        """Register a new dashboard client connection and start its drain task."""
        client_id = f"dash_{uuid.uuid4().hex[:12]}"
        queue: "asyncio.Queue[str]" = asyncio.Queue(maxsize=CLIENT_QUEUE_MAX_SIZE)
        task = asyncio.create_task(self._drain(user_id, client_id, websocket, queue))
        client = _Client(websocket, queue, task)

        async with self._lock:
            if user_id:
                if user_id not in self._connections:
                    self._connections[user_id] = {}
                self._connections[user_id][client_id] = client
            else:
                self._anon_connections[client_id] = client

        logger.debug(f"Dashboard client {client_id} connected (user={user_id})")
        return client_id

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

    async def broadcast_event(self, user_id: Optional[str], event_data: dict) -> None:
        """Queue an event update for all active dashboard sessions of the user.

        This method never awaits a socket write, so the caller keeps its latency
        budget even when a client stops reading.
        """
        raw_text = json.dumps(event_data)
        targets: List[_Client] = []

        async with self._lock:
            if user_id and user_id in self._connections:
                targets.extend(list(self._connections[user_id].values()))
            if not user_id:
                # If the event has no user_id, send to all connected anon dashboards
                targets.extend(list(self._anon_connections.values()))

        for client in targets:
            self._enqueue(client, raw_text)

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
