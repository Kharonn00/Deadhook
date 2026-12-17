"""WebSocket routes for CLI webhook tunnels and live dashboard event streams."""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
import app.database as db_module
from app.models import ApiKey, Endpoint, User
from app.services.auth import extract_host_name, hash_api_key, verify_session_token, is_allowed_host
from app.services.client_ip import _is_trusted_proxy, get_client_ip
from app.services.tunnel import tunnel_manager
from app.services.broadcaster import broadcaster

logger = logging.getLogger(__name__)

_MAX_TUNNEL_WS_BYTES = 65536
_MAX_DASHBOARD_WS_BYTES = 4096
WS_CONNECT_RATE_LIMIT_PER_MINUTE = 60
WS_CONNECT_BURST = 20


def _exceeds_ws_limit(raw_text: str, limit_bytes: int) -> bool:
    return len(raw_text.encode("utf-8", errors="ignore")) > limit_bytes


router = APIRouter(tags=["Tunnel"])


def _origin_parts(url: str) -> Optional[tuple[str, str, int]]:
    """Extract normalized scheme, host, and port from a URL.

    Args:
        url: Raw HTTP or WebSocket origin URL.

    Returns:
        Optional[tuple[str, str, int]]: Lowercased `(scheme, host, port)` tuple,
            or None if the URL or port is malformed.
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url.rstrip("/").lower())
        scheme = parsed.scheme
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme in ("https", "wss") else 80
    return (scheme, host, port)


def _get_header_list(headers, name: str) -> list[str]:
    """Read all values of a header from Starlette Headers or a plain mapping."""
    if hasattr(headers, "getlist"):
        return list(headers.getlist(name))
    val = headers.get(name)
    return [val] if val else []


def _extract_rightmost_header_token(headers, name: str) -> Optional[str]:
    """Return the rightmost non-empty comma-separated value for a forwarded header."""
    vals = _get_header_list(headers, name)
    if not vals:
        return None
    raw = vals[-1]
    if not raw:
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts[-1] if parts else None


def _extract_host_and_port(
    host_header: str, default_scheme: str
) -> Optional[tuple[str, int]]:
    """Parse a Host or X-Forwarded-Host header into (normalized_host, port).

    Guards against non-ASCII digits (e.g. '\\xb2') and out-of-range ports.
    """
    if not host_header:
        return None
    h = host_header.strip().lower()
    if not h or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "/?@#"
        for ch in h
    ):
        return None

    default_port = 443 if default_scheme in ("https", "wss") else 80
    port: Optional[int] = None

    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return None
        rest = h[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port_str = rest[1:]
            if not (port_str.isascii() and port_str.isdigit()):
                return None
            port = int(port_str)
            if not (1 <= port <= 65535):
                return None
    elif h.count(":") == 1:
        _, port_str = h.rsplit(":", 1)
        if not (port_str.isascii() and port_str.isdigit()):
            return None
        port = int(port_str)
        if not (1 <= port <= 65535):
            return None

    try:
        req_host = extract_host_name(h)
    except ValueError:
        return None
    if not req_host:
        return None
    return (req_host, port if port is not None else default_port)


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
    if origin_tuple is None or base_tuple is None:
        return False

    if not settings.DEBUG and origin_tuple == base_tuple:
        return True

    # Trust X-Forwarded-Host / X-Forwarded-Proto only when the peer IP is a configured trusted proxy.
    host_header = None
    peer_host = websocket.client.host if websocket.client else ""
    trusted_proxy = bool(
        settings.TRUST_PROXY_HEADERS and peer_host and _is_trusted_proxy(peer_host)
    )
    req_scheme: Optional[str] = None
    if trusted_proxy:
        host_header = _extract_rightmost_header_token(
            websocket.headers, "x-forwarded-host"
        ) or websocket.headers.get("host")
        fwd_proto = _extract_rightmost_header_token(
            websocket.headers, "x-forwarded-proto"
        )
        if fwd_proto and fwd_proto.lower() in ("http", "https"):
            req_scheme = fwd_proto.lower()
    else:
        host_header = websocket.headers.get("host")

    if not req_scheme:
        scope = getattr(websocket, "scope", None)
        raw_scope_scheme = scope.get("scheme") if isinstance(scope, dict) else None
        if raw_scope_scheme in ("wss", "https"):
            req_scheme = "https"
        elif raw_scope_scheme in ("ws", "http"):
            req_scheme = "http"
        else:
            req_scheme = base_tuple[0]

    # Prevent CSWSH by matching the Origin host and port against the validated request host.
    if host_header:
        parsed_req = _extract_host_and_port(host_header, req_scheme)
        if parsed_req is not None:
            req_host, req_port = parsed_req
            try:
                host_allowed = is_allowed_host(host_header)
                origin_host = extract_host_name(parsed.hostname)
            except ValueError:
                host_allowed = False
                origin_host = None
            if (
                host_allowed
                and origin_host
                and origin_host == req_host
                and origin_tuple[2] == req_port
            ):
                if settings.DEBUG or origin_tuple[0] == base_tuple[0]:
                    return True

    if settings.DEBUG:
        if parsed.hostname in ("localhost", "127.0.0.1", "::1", "testserver", "test"):
            return True

    return False


async def _enforce_ws_pre_auth_rate_limit(websocket: WebSocket) -> bool:
    """Apply per-IP pre-auth rate limiting before websocket.accept() or DB access."""
    from app.routers.auth import auth_limiter

    client_ip = get_client_ip(websocket)
    allowed, _ = await auth_limiter.acquire(
        f"ws_connect:{client_ip}",
        rate_per_minute=WS_CONNECT_RATE_LIMIT_PER_MINUTE,
        burst=WS_CONNECT_BURST,
    )
    if not allowed:
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Too many WebSocket connection attempts. Retry later.",
        )
        return False
    return True


async def _authenticate_websocket(
    websocket: WebSocket, db: AsyncSession
) -> Tuple[Optional[User], Optional[float]]:
    """Authenticate a WebSocket client using an API key or session cookie.

    Args:
        websocket: Incoming WebSocket connection.
        db: Async database session.

    Returns:
        Tuple of `(User, session_exp)` when authentication succeeds, or `(None, None)`.
        `session_exp` is the Unix timestamp when a cookie-authenticated session
        expires (the earlier of the signed idle and absolute deadlines), or
        `None` for API-key authentication.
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
                raw_exp = payload.get("exp")
                raw_idle = payload.get("idle")
                if not isinstance(raw_exp, (int, float)) or not isinstance(
                    raw_idle, (int, float)
                ):
                    return None, None
                session_exp = float(min(raw_exp, raw_idle))
                result = await db.execute(
                    select(User).where(
                        User.id == user_id,
                        User.is_active.is_(True),
                        User.session_version == token_ver,
                    )
                )
                user = result.scalar_one_or_none()
                if user is not None:
                    return user, session_exp
                return None, None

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
            return user, None

    return None, None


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
    if not await _enforce_ws_pre_auth_rate_limit(websocket):
        return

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
    session_exp: Optional[float] = None

    async with db_module.AsyncSessionLocal() as db:
        user, session_exp = await _authenticate_websocket(websocket, db)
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
                Endpoint.user_id == user.id,
                Endpoint.is_active.is_(True),
            )
        )
        endpoint = result.scalar_one_or_none()

        if not endpoint:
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
            if session_exp is not None:
                remaining = session_exp - time.time()
                if remaining <= 0:
                    await websocket.close(
                        code=status.WS_1008_POLICY_VIOLATION,
                        reason="Session expired.",
                    )
                    break
                try:
                    raw_text = await asyncio.wait_for(
                        websocket.receive_text(),
                        timeout=min(remaining, 30.0),
                    )
                except asyncio.TimeoutError:
                    continue
                if time.time() >= session_exp:
                    await websocket.close(
                        code=status.WS_1008_POLICY_VIOLATION,
                        reason="Session expired.",
                    )
                    break
            else:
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
    if not await _enforce_ws_pre_auth_rate_limit(websocket):
        return

    await websocket.accept()

    # Reject cross-origin browser connections before reading credentials.
    if not _is_valid_websocket_origin(websocket):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="Cross-origin WebSocket connections are rejected.",
        )
        return

    user_id: Optional[str] = None
    session_exp: Optional[float] = None
    async with db_module.AsyncSessionLocal() as db:
        user, session_exp = await _authenticate_websocket(websocket, db)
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
            if session_exp is not None:
                remaining = session_exp - time.time()
                if remaining <= 0:
                    await websocket.close(
                        code=status.WS_1008_POLICY_VIOLATION,
                        reason="Session expired.",
                    )
                    break
                try:
                    raw_text = await asyncio.wait_for(
                        websocket.receive_text(),
                        timeout=min(remaining, 30.0),
                    )
                except asyncio.TimeoutError:
                    continue
                if time.time() >= session_exp:
                    await websocket.close(
                        code=status.WS_1008_POLICY_VIOLATION,
                        reason="Session expired.",
                    )
                    break
            else:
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
