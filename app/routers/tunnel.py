"""WebSocket routes for CLI webhook tunnels and live dashboard event streams."""

import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
import app.database as db_module
from app.models import ApiKey, Endpoint, User
from app.services.auth import extract_host_name, hash_api_key, verify_session_token, is_allowed_host
from app.services.client_ip import _is_trusted_proxy
from app.services.tunnel import tunnel_manager
from app.services.broadcaster import broadcaster

logger = logging.getLogger(__name__)

_MAX_TUNNEL_WS_BYTES = 65536
_MAX_DASHBOARD_WS_BYTES = 4096


def _exceeds_ws_limit(raw_text: str, limit_bytes: int) -> bool:
    return len(raw_text.encode("utf-8", errors="ignore")) > limit_bytes


router = APIRouter(tags=["Tunnel"])


def _origin_parts(url: str) -> tuple[str, str, int]:
    """Extract normalized scheme, host, and port from a URL.

    Args:
        url: Raw HTTP or WebSocket origin URL.

    Returns:
        tuple[str, str, int]: Lowercased `(scheme, host, port)` tuple.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url.rstrip("/").lower())
    scheme = parsed.scheme
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _is_valid_websocket_origin(websocket: WebSocket) -> bool:
    """Verify the WebSocket Origin header against allowed application hosts.

    Args:
        websocket: Incoming WebSocket connection.

    Returns:
        bool: True when the origin is valid or omitted by a non-browser client.
    """
    origin = websocket.headers.get("origin")
    if not origin:
        # Allow non-browser clients (such as CLI tools) that omit the Origin header.
        return True

    origin_clean = origin.rstrip("/").lower()
    base_clean = settings.BASE_URL.rstrip("/").lower()

    if origin_clean == base_clean:
        return True

    from urllib.parse import urlparse

    parsed = urlparse(origin_clean)
    origin_tuple = _origin_parts(origin_clean)
    base_tuple = _origin_parts(base_clean)

    if not settings.DEBUG and origin_tuple == base_tuple:
        return True

    # Trust X-Forwarded-Host only when the peer IP is a configured trusted proxy.
    host_header = None
    peer_host = websocket.client.host if websocket.client else ""
    if settings.TRUST_PROXY_HEADERS and peer_host and _is_trusted_proxy(peer_host):
        host_header = (
            websocket.headers.get("x-forwarded-host")
            or websocket.headers.get("host")
        )
    else:
        host_header = websocket.headers.get("host")

    # Prevent CSWSH by matching the Origin host against the validated request host.
    if host_header:
        req_host = extract_host_name(host_header)
        if req_host and is_allowed_host(host_header):
            origin_host = extract_host_name(parsed.hostname)
            if origin_host and origin_host == req_host:
                if settings.DEBUG or origin_tuple[0] == base_tuple[0]:
                    return True

    if settings.DEBUG:
        if parsed.hostname in ("localhost", "127.0.0.1", "::1", "testserver", "test"):
            return True

    return False


async def _authenticate_websocket(
    websocket: WebSocket, db: AsyncSession
) -> Optional[User]:
    """Authenticate a WebSocket client using an API key or session cookie.

    Args:
        websocket: Incoming WebSocket connection.
        db: Async database session.

    Returns:
        Optional[User]: Active `User` record when authentication succeeds, or `None`.
    """
    secret_key: Optional[str] = None
    api_key_header = websocket.headers.get("x-api-key")
    auth_header = websocket.headers.get("authorization")
    if api_key_header:
        secret_key = api_key_header
    elif auth_header and auth_header.lower().startswith("bearer "):
        secret_key = auth_header[7:].strip()
    # Accept query-string credentials only in DEBUG mode.
    elif settings.DEBUG:
        secret_key = (
            websocket.query_params.get("api_key")
            or websocket.query_params.get("token")
        )

    if not secret_key:
        session_cookie = websocket.cookies.get(settings.session_cookie_name)
        if session_cookie:
            payload = verify_session_token(session_cookie)
            if payload:
                user_id = payload.get("sub")
                token_ver = payload.get("ver", 1)
                result = await db.execute(
                    select(User).where(
                        User.id == user_id,
                        User.is_active.is_(True),
                        User.session_version == token_ver,
                    )
                )
                return result.scalar_one_or_none()

    if secret_key:
        key_hash = hash_api_key(secret_key)
        result = await db.execute(
            select(ApiKey, User)
            .join(User, ApiKey.user_id == User.id)
            .where(
                ApiKey.key_hash == key_hash,
                ApiKey.is_active.is_(True),
                User.is_active.is_(True),
            )
        )
        row = result.first()
        if row:
            api_key, user = row
            now = datetime.now(timezone.utc)
            last_used = api_key.last_used_at
            # Throttle last_used_at writes to once per 60 seconds to reduce DB load.
            if (
                not last_used
                or (
                    now
                    - (
                        last_used
                        if last_used.tzinfo
                        else last_used.replace(tzinfo=timezone.utc)
                    )
                ).total_seconds()
                >= 60.0
            ):
                from sqlalchemy import update

                await db.execute(
                    update(ApiKey)
                    .where(ApiKey.id == api_key.id)
                    .values(last_used_at=now)
                )
                await db.commit()
            return user

    return None


@router.websocket("/api/ws/tunnel/{endpoint_identifier}")
async def websocket_tunnel_endpoint(
    websocket: WebSocket,
    endpoint_identifier: str,
):
    """Stream incoming webhooks to a connected CLI tunnel client.

    Args:
        websocket: Incoming WebSocket connection from the CLI client.
        endpoint_identifier: Target endpoint ID or slug.
    """
    await websocket.accept()

    # Reject cross-origin browser connections before reading credentials.
    if not _is_valid_websocket_origin(websocket):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Cross-origin WebSocket connections are rejected.",
        )
        return

    mode = websocket.query_params.get("mode", "forward").lower()
    if mode not in ("forward", "monitor"):
        mode = "forward"

    # Authenticate the client and verify endpoint ownership in a scoped session.
    endpoint_id: Optional[str] = None
    endpoint_slug: Optional[str] = None

    async with db_module.AsyncSessionLocal() as db:
        user = await _authenticate_websocket(websocket, db)
        if not user:
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION,
                reason=(
                    "Authentication required. Provide a valid API key or session cookie."
                ),
            )
            return

        result = await db.execute(
            select(Endpoint).where(
                (Endpoint.id == endpoint_identifier)
                | (Endpoint.slug == endpoint_identifier),
                Endpoint.is_active.is_(True),
            )
        )
        endpoint = result.scalar_one_or_none()

        if not endpoint or endpoint.user_id != user.id:
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="Endpoint not found or permission denied.",
            )
            return

        endpoint_id = endpoint.id
        endpoint_slug = endpoint.slug

    # Register the client with the in-memory tunnel manager.
    try:
        client_id = await tunnel_manager.register_client(
            endpoint_id=endpoint_id,
            websocket=websocket,
            mode=mode,
            user_id=user.id,
        )
    except ValueError as exc:
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason=str(exc),
        )
        return

    # Send the initial handshake confirmation frame and read frames until disconnect.
    connected_frame = {
        "type": "connected",
        "client_id": client_id,
        "endpoint_id": endpoint_id,
        "endpoint_slug": endpoint_slug,
        "mode": mode,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        await tunnel_manager.send_frame(endpoint_id, client_id, connected_frame)
        msg_window_start = time.monotonic()
        msg_count = 0
        while True:
            raw_text = await websocket.receive_text()
            if _exceeds_ws_limit(raw_text, _MAX_TUNNEL_WS_BYTES):
                await websocket.close(
                    code=status.WS_1009_MESSAGE_TOO_BIG,
                    reason="WebSocket frame exceeds maximum size limit.",
                )
                break
            now = time.monotonic()
            if now - msg_window_start >= 1.0:
                msg_window_start = now
                msg_count = 0
            msg_count += 1
            if msg_count > 120:
                await websocket.close(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason="WebSocket message rate limit exceeded.",
                )
                break
            try:
                data = json.loads(raw_text)
            except Exception:
                continue

            await tunnel_manager.handle_client_message(endpoint_id, client_id, data)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning(f"Tunnel client {client_id} encountered exception: {exc}")
    finally:
        await tunnel_manager.unregister_client(endpoint_id, client_id)


@router.websocket("/api/ws/events")
async def websocket_dashboard_events(websocket: WebSocket):
    """Stream real-time webhook events and delivery updates to dashboard clients.

    Args:
        websocket: Incoming WebSocket connection from the browser dashboard.
    """
    await websocket.accept()

    # Reject cross-origin browser connections before reading credentials.
    if not _is_valid_websocket_origin(websocket):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Cross-origin WebSocket connections are rejected.",
        )
        return

    user_id: Optional[str] = None
    async with db_module.AsyncSessionLocal() as db:
        user = await _authenticate_websocket(websocket, db)
        if not user:
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION,
                reason=(
                    "Authentication required. Provide a valid session cookie or API key."
                ),
            )
            return
        user_id = user.id

    try:
        client_id = await broadcaster.register(user_id, websocket)
    except ValueError as exc:
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason=str(exc),
        )
        return

    # Send the initial stream handshake confirmation frame and read pings.
    connected_frame = {
        "type": "stream_connected",
        "client_id": client_id,
        "user_id": user_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        await broadcaster.send_to_client(user_id, client_id, connected_frame)
        msg_window_start = time.monotonic()
        msg_count = 0
        while True:
            raw_text = await websocket.receive_text()
            if _exceeds_ws_limit(raw_text, _MAX_DASHBOARD_WS_BYTES):
                await websocket.close(
                    code=status.WS_1009_MESSAGE_TOO_BIG,
                    reason="WebSocket frame exceeds maximum size limit.",
                )
                break
            now = time.monotonic()
            if now - msg_window_start >= 1.0:
                msg_window_start = now
                msg_count = 0
            msg_count += 1
            if msg_count > 60:
                await websocket.close(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason="WebSocket message rate limit exceeded.",
                )
                break
            try:
                data = json.loads(raw_text)
                if data.get("type") == "ping":
                    pong = {
                        "type": "pong",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                    await broadcaster.send_to_client(user_id, client_id, pong)
            except Exception:
                continue
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug(f"Dashboard stream client {client_id} disconnected: {exc}")
    finally:
        await broadcaster.unregister(user_id, client_id)
