import asyncio
import json
import logging
import uuid
from typing import Dict, List, Optional
from fastapi import WebSocket

logger = logging.getLogger(__name__)


class DashboardBroadcaster:
    """Manages active browser WebSocket connections to push real-time dashboard updates."""

    def __init__(self):
        # user_id -> Dict[client_id, WebSocket]
        self._connections: Dict[str, Dict[str, WebSocket]] = {}
        # Connections without user_id (local development / debug mode)
        self._anon_connections: Dict[str, WebSocket] = {}
        self._lock = asyncio.Lock()

    async def register(self, user_id: Optional[str], websocket: WebSocket) -> str:
        """Register a new dashboard client connection."""
        client_id = f"dash_{uuid.uuid4().hex[:12]}"
        async with self._lock:
            if user_id:
                if user_id not in self._connections:
                    self._connections[user_id] = {}
                self._connections[user_id][client_id] = websocket
            else:
                self._anon_connections[client_id] = websocket
        logger.debug(f"Dashboard client {client_id} connected (user={user_id})")
        return client_id

    async def unregister(self, user_id: Optional[str], client_id: str):
        """Unregister a disconnected dashboard client."""
        async with self._lock:
            if user_id and user_id in self._connections:
                self._connections[user_id].pop(client_id, None)
                if not self._connections[user_id]:
                    self._connections.pop(user_id, None)
            else:
                self._anon_connections.pop(client_id, None)
        logger.debug(f"Dashboard client {client_id} disconnected (user={user_id})")

    def has_active_clients(self, user_id: Optional[str] = None) -> bool:
        """Check if any dashboard clients are actively connected."""
        if user_id:
            return bool(self._connections.get(user_id))
        return bool(self._anon_connections) or bool(self._connections)

    async def broadcast_event(self, user_id: Optional[str], event_data: dict):
        """Broadcast an event update to all active dashboard sessions for the user."""
        raw_text = json.dumps(event_data)
        targets: List[WebSocket] = []

        async with self._lock:
            if user_id and user_id in self._connections:
                targets.extend(list(self._connections[user_id].values()))
            if not user_id:
                # If event has no user_id, send to all connected anon dashboards
                targets.extend(list(self._anon_connections.values()))

        if not targets:
            return

        for ws in targets:
            try:
                await ws.send_text(raw_text)
            except Exception as exc:
                logger.debug(f"Failed to push frame to dashboard client: {exc}")


broadcaster = DashboardBroadcaster()
