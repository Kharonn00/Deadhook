"""Configure the DeadHook FastAPI application, middleware, lifespan, and probes."""

import asyncio
from functools import lru_cache
import ipaddress
import logging
import mimetypes
import os
import time
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlparse, urlsplit
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
from pathlib import Path
from typing import Any

from sqlalchemy import text

from app.config import settings
import app.database as db_module
from app.database import init_db
from app.services.i18n import (
    DEFAULT_LOCALE,
    LOCALE_COOKIE_NAME,
    LocalizedHTTPException,
    NON_DEFAULT_LOCALES,
    TIER1_PUBLIC_PATHS,
    has_plural_key,
    has_translation_key,
    is_supported_locale,
    parse_accept_language,
    resolve_error_detail,
    t,
    tn,
    validate_locale,
)
from app.services.partition import ensure_monthly_partitions
from app.services.redis_client import init_redis_client, close_redis_client
from app.services.auth import (
    create_session_token,
    extract_host_name,
    is_allowed_host,
    set_session_cookie,
    shutdown_scrypt_executor,
)
from app.services.http_pool import close_shared_http_clients
from app.services.mtls import get_default_ssl_context
from app.services.worker import retry_worker
from app.services.archival import archival_sweeper
from app.services.queue import get_queue_broker
from app.services.latency_sla import latency_sla
from app.services.broadcaster import broadcaster
from app.routers import ingest, api, dashboard, auth, billing, metrics, tunnel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("deadhook")


async def ensure_partitions_on_startup() -> None:
    """Create current and upcoming monthly PostgreSQL partitions before traffic arrives.

    PostgreSQL routes rows to the `DEFAULT` partition when no monthly partition
    exists. Rows in `DEFAULT` prevent creating a partition for that month later.
    Log any failure and continue startup because partitioning is an optimization.
    """
    try:
        async with db_module.AsyncSessionLocal() as session:
            ensured = await ensure_monthly_partitions(session)
    except Exception as exc:
        logger.error("Startup partition check failed: %s", exc, exc_info=True)
        return

    if ensured:
        logger.info("Startup partition check ready: %s", ensured)
    else:
        logger.info("Startup partition check: no partitions required")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage startup and shutdown for storage, broker, broadcaster, and workers.

    Verify that multi-worker deployments use Redis for queue and state backends.
    Start background retry and archival loops only in unified `server` mode.

    Args:
        app: FastAPI application instance.

    Raises:
        RuntimeError: If `WEB_CONCURRENCY > 1` uses local backends outside `DEBUG`.
    """
    web_concurrency = settings.effective_web_concurrency
    if web_concurrency > 1 and (
        settings.QUEUE_BACKEND == "builtin" or settings.STATE_BACKEND == "memory"
    ):
        message = (
            f"WEB_CONCURRENCY/UVICORN_WORKERS={web_concurrency} with process-local memory settings. "
            "Rate limiters, circuit breakers, and deduplication state are not shared "
            "across processes. Set QUEUE_BACKEND='redis' and STATE_BACKEND='redis' "
            "for multi-process deployments."
        )
        if settings.DEBUG:
            logger.warning(message)
        else:
            logger.critical(message)
            raise RuntimeError(message)

    await init_redis_client()

    # Warm the default TLS CA bundle once at startup instead of on first outbound call.
    get_default_ssl_context()

    logger.info("Initializing DeadHook storage & database...")
    await init_db()

    await ensure_partitions_on_startup()

    broker = get_queue_broker()
    await broker.start()
    await broadcaster.start()

    if settings.PROCESS_MODE == "server":
        logger.info("Starting DeadHook background retry worker...")
        await retry_worker.start()

        logger.info("Starting DeadHook archival sweeper...")
        await archival_sweeper.start()
    else:
        logger.info(
            f"DeadHook starting in '{settings.PROCESS_MODE}' mode. "
            "Background retry worker and archival sweeper loops are disabled."
        )

    yield

    if settings.PROCESS_MODE == "server":
        logger.info("Shutting down DeadHook archival sweeper...")
        await archival_sweeper.stop()

        logger.info("Shutting down DeadHook background retry worker...")
        await retry_worker.stop()

    await broker.stop()
    await broadcaster.stop()
    from app.services.tunnel import tunnel_manager
    await tunnel_manager.stop()
    await close_redis_client()
    # Wait for active latency SLA alert requests and OTLP spans before HTTP pool close.
    await latency_sla.flush()
    from app.services.dispatcher import flush_dlq_alerts

    await flush_dlq_alerts()
    from app.services.tracing import otlp_exporter
    await otlp_exporter.stop()
    await close_shared_http_clients()
    await db_module.engine.dispose()
    shutdown_scrypt_executor()
    logger.info("DeadHook stopped.")


# Register font and media MIME types missing from some platform registries.
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description=(
        "DeadHook: The Smart Mailbox, Webhook Buffer, and Dead-Letter Queue."
    ),
    lifespan=lifespan,
    # Serve OpenAPI docs only in DEBUG to avoid exposing routes and CDN scripts.
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    openapi_url="/openapi.json" if settings.DEBUG else None,
)

# Allow only explicit origins because CORS with credentials rejects wildcards.
allowed_origins = [settings.BASE_URL]
if settings.DEBUG:
    allowed_origins.extend(
        [
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "http://localhost:3000",
            "http://localhost:8001",
            "http://127.0.0.1:8001",
            "http://localhost:8002",
            "http://127.0.0.1:8002",
        ]
    )


class _BodyTooLargeException(Exception):
    """Signal that an HTTP request body exceeded the configured byte limit."""

    pass


class RequestBodyLimitMiddleware:
    """Reject HTTP requests whose body exceeds the configured byte limit."""

    def __init__(self, app: ASGIApp, max_body_bytes: int):
        """Store the wrapped ASGI app and maximum request body size.

        Args:
            app: Wrapped ASGI application.
            max_body_bytes: Maximum allowed request body size in bytes.
        """
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        """Enforce the body byte limit on `Content-Length` and streamed chunks.

        Meter the ASGI `receive` channel so chunked transfer encoding cannot
        bypass the size limit.

        Args:
            scope: ASGI connection scope.
            receive: ASGI receive callable.
            send: ASGI send callable.
        """
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        has_body_header = False
        # Reject early when Content-Length already exceeds the body byte limit.
        for key, value in scope.get("headers", []):
            key_lower = key.lower()
            if key_lower == b"transfer-encoding":
                has_body_header = True
            elif key_lower == b"content-length":
                has_body_header = True
                try:
                    if int(value) > self.max_body_bytes:
                        req_locale = scope.get("state", {}).get(
                            "locale", DEFAULT_LOCALE
                        )
                        response = JSONResponse(
                            status_code=413,
                            content={
                                "detail": t(
                                    req_locale,
                                    "errors.api.body_too_large",
                                    max_bytes=self.max_body_bytes,
                                ),
                                "error_code": "errors.api.body_too_large",
                            },
                        )
                        await response(scope, receive, send)
                        return
                except ValueError:
                    pass
                break

        if method in ("GET", "HEAD", "OPTIONS") and not has_body_header:
            await self.app(scope, receive, send)
            return

        # Meter streamed chunks to prevent chunked transfer encoding bypasses.
        bytes_received = 0

        async def metered_receive():
            nonlocal bytes_received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body", b"")
                bytes_received += len(body)
                if bytes_received > self.max_body_bytes:
                    raise _BodyTooLargeException()
            return message

        response_started = False

        async def tracked_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, metered_receive, tracked_send)
        except _BodyTooLargeException:
            if not response_started:
                req_locale = scope.get("state", {}).get("locale", DEFAULT_LOCALE)
                response = JSONResponse(
                    status_code=413,
                    content={
                        "detail": t(
                            req_locale,
                            "errors.api.body_too_large",
                            max_bytes=self.max_body_bytes,
                        ),
                        "error_code": "errors.api.body_too_large",
                    },
                )
                await response(scope, receive, send)


_LOCALE_SKIP_PREFIXES = ("/wh/", "/static/", "/i18n/")
_LOCALE_SKIP_EXACT = frozenset(
    {
        "/healthz",
        "/readyz",
        "/metrics",
        "/favicon.ico",
        "/robots.txt",
        "/sitemap.xml",
        "/llms.txt",
        "/llms-full.txt",
        "/.well-known/security.txt",
        "/site.webmanifest",
        "/docs",
        "/redoc",
        "/openapi.json",
    }
)
_TIER1_SUBPATHS = frozenset(p for p in TIER1_PUBLIC_PATHS if p != "/")
_QUERY_LANG_PATHS = frozenset(
    {"/login", "/auth/verify-email", "/auth/reset-password", "/auth/forgot-password", "/auth/otp", "/auth/2fa"}
)


def _is_tier1_trailing_slash_path(path: str) -> str | None:
    """Return the slash-stripped canonical target for Tier 1 trailing-slash paths."""
    if not path or path == "/" or not path.endswith("/"):
        return None
    stripped = path.rstrip("/") or "/"
    if stripped in TIER1_PUBLIC_PATHS:
        return stripped
    for loc in NON_DEFAULT_LOCALES:
        prefix = f"/{loc}"
        if stripped == prefix:
            return prefix
        if stripped.startswith(f"{prefix}/"):
            rest = stripped[len(prefix) :]
            if rest in _TIER1_SUBPATHS:
                return stripped
    return None


def _match_tier1_path_locale(path: str) -> str | None:
    """Return the path-locked locale for a Tier 1 public route, or None."""
    if path in TIER1_PUBLIC_PATHS:
        return DEFAULT_LOCALE
    for loc in NON_DEFAULT_LOCALES:
        prefix = f"/{loc}"
        if path == prefix or path == f"{prefix}/":
            return loc
        if path.startswith(f"{prefix}/"):
            rest = path[len(prefix) :].rstrip("/")
            if rest in _TIER1_SUBPATHS:
                return loc
    return None


def _extract_cookie_locale(scope: Scope) -> str | None:
    """Read and validate the locale cookie from raw ASGI headers."""
    for key, value in scope.get("headers", []):
        if key.lower() != b"cookie":
            continue
        jar = SimpleCookie()
        try:
            jar.load(value.decode("latin-1"))
        except Exception:
            continue
        morsel = jar.get(LOCALE_COOKIE_NAME)
        if morsel is not None and is_supported_locale(morsel.value):
            return validate_locale(morsel.value)
    return None


def _extract_accept_language_locale(scope: Scope) -> str | None:
    """Negotiate a supported locale from the ASGI Accept-Language header."""
    for key, value in scope.get("headers", []):
        if key.lower() == b"accept-language":
            return parse_accept_language(value.decode("latin-1"))
    return None


class LocaleMiddleware:
    """Resolve `request.state.locale` once per HTTP request.

    Tier 1 public routes lock locale strictly to the URL path so shared caches
    cannot mix languages. Tier 2 and API routes use query, cookie, and
    Accept-Language negotiation.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        locale = DEFAULT_LOCALE

        if not (
            path.startswith(_LOCALE_SKIP_PREFIXES) or path in _LOCALE_SKIP_EXACT
        ):
            tier1_locale = _match_tier1_path_locale(path)
            if tier1_locale is not None:
                locale = tier1_locale
            else:
                resolved: str | None = None
                if path in _QUERY_LANG_PATHS:
                    qs = scope.get("query_string", b"").decode("latin-1")
                    if qs:
                        lang_vals = parse_qs(qs, keep_blank_values=False).get("lang")
                        if lang_vals and is_supported_locale(lang_vals[0]):
                            resolved = validate_locale(lang_vals[0])
                if resolved is None:
                    resolved = _extract_cookie_locale(scope)
                if resolved is None:
                    resolved = _extract_accept_language_locale(scope)
                locale = resolved or DEFAULT_LOCALE

        scope.setdefault("state", {})["locale"] = locale
        await self.app(scope, receive, send)


app.add_middleware(
    RequestBodyLimitMiddleware,
    max_body_bytes=settings.MAX_BODY_BYTES,
)

# Register LocaleMiddleware outside RequestBodyLimitMiddleware so 413 responses
# read the resolved locale before entering route handlers.
app.add_middleware(LocaleMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


_PROBE_PATHS = ("/healthz", "/readyz")


class HostHeaderValidationMiddleware:
    """Reject HTTP and WebSocket requests whose `Host` header is not allowed.

    Exempt `/healthz` and `/readyz` because platform probes may send internal
    hostnames not listed in `ALLOWED_HOSTS`. Neither probe returns tenant data.
    """

    def __init__(self, app: ASGIApp):
        """Store the wrapped ASGI application.

        Args:
            app: Wrapped ASGI application.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        """Verify the `Host` header for HTTP and WebSocket connections.

        Args:
            scope: ASGI connection scope.
            receive: ASGI receive callable.
            send: ASGI send callable.
        """
        if scope["type"] not in ("http", "websocket") or scope.get("path") in _PROBE_PATHS:
            await self.app(scope, receive, send)
            return

        host = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"host":
                host = value.decode("latin-1")
                break

        if not is_allowed_host(host):
            if scope["type"] == "websocket":
                await send(
                    {
                        "type": "websocket.close",
                        "code": 1008,
                        "reason": "Invalid Host header",
                    }
                )
                return
            response = JSONResponse(
                status_code=400,
                content={"detail": "Invalid Host header"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


def _canonical_www_redirect_url(
    base_url: str,
    host: str | None,
    path: str,
    query_string: bytes,
) -> str | None:
    """Return the canonical apex URL when a `www.` host mirrors `BASE_URL`."""
    parsed_base = urlparse(base_url)
    base_host = extract_host_name(parsed_base.hostname)
    if (
        not base_host
        or parsed_base.scheme not in ("http", "https")
        or not parsed_base.netloc
        or base_host == "localhost"
        or base_host.startswith("www.")
    ):
        return None
    try:
        ipaddress.ip_address(base_host)
        return None
    except ValueError:
        pass

    req_host = extract_host_name(host)
    if req_host != f"www.{base_host}":
        return None

    raw_path = path or "/"
    target_path = _is_tier1_trailing_slash_path(raw_path) or raw_path
    qs = query_string.decode("latin-1")
    candidate = f"{target_path}?{qs}" if qs else target_path
    if (
        any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate)
        or "\\" in candidate
        or not candidate.startswith("/")
        or candidate.startswith("//")
    ):
        safe_rel = "/"
    else:
        parsed_rel = urlsplit(candidate)
        safe_rel = "/" if (parsed_rel.scheme or parsed_rel.netloc) else candidate

    return f"{parsed_base.scheme}://{parsed_base.netloc}{safe_rel}"


class WwwRedirectMiddleware:
    """Issue permanent 301 redirects from `www.<apex>` to `BASE_URL`."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        path = scope.get("path", "")
        if (
            scope["type"] == "http"
            and scope.get("method") in ("GET", "HEAD")
            and path not in _PROBE_PATHS
        ):
            host = None
            for key, value in scope.get("headers", []):
                if key.lower() == b"host":
                    host = value.decode("latin-1")
                    break
            target = _canonical_www_redirect_url(
                settings.BASE_URL,
                host,
                path,
                scope.get("query_string", b""),
            )
            if target is not None:
                response = RedirectResponse(url=target, status_code=301)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class TrailingSlashRedirectMiddleware:
    """Issue permanent 301 redirects for trailing slashes on Tier 1 public paths."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http" and scope.get("method") in ("GET", "HEAD"):
            target = _is_tier1_trailing_slash_path(scope.get("path", ""))
            if target is not None:
                qs = scope.get("query_string", b"").decode("latin-1")
                loc = f"{target}?{qs}" if qs else target
                response = RedirectResponse(url=loc, status_code=301)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(TrailingSlashRedirectMiddleware)
app.add_middleware(WwwRedirectMiddleware)
app.add_middleware(HostHeaderValidationMiddleware)


@lru_cache(maxsize=16)
def _ws_connect_sources_cached(base_url: str, debug: bool) -> str:
    """Return allowed WebSocket origins for the CSP `connect-src` directive."""
    sources = ["'self'"]
    parsed = urlparse(base_url)
    if parsed.netloc:
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        sources.append(f"{ws_scheme}://{parsed.netloc}")
    if debug:
        sources.append("ws:")
    return " ".join(sources)


def _ws_connect_sources() -> str:
    """Return cached allowed WebSocket origins for the current settings."""
    return _ws_connect_sources_cached(settings.BASE_URL, bool(settings.DEBUG))


_NON_HTML_PREFIXES = ("/wh/", "/api/", "/static/", "/i18n/")
_NON_HTML_EXACT = (
    "/metrics",
    "/favicon.ico",
    "/robots.txt",
    "/sitemap.xml",
    "/llms.txt",
    "/llms-full.txt",
    "/.well-known/security.txt",
    "/site.webmanifest",
)
_NO_STORE_HTML_PREFIXES = (
    "/dashboard",
    "/endpoints-ui",
    "/events/",
    "/auth/",
    "/login",
)
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")
_COMPACT_API_CSP = "default-src 'none'; frame-ancestors 'none';"
_PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=()"


class SecurityHeadersMiddleware:
    """Pure ASGI middleware attaching CSP nonces, HSTS, and security headers."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_probe = path in _PROBE_PATHS
        is_non_html = is_probe or path.startswith(_NON_HTML_PREFIXES) or path in _NON_HTML_EXACT
        is_docs = settings.DEBUG and path in _DOCS_PATHS
        is_no_store_route = path.startswith(_NO_STORE_HTML_PREFIXES)
        is_api_route = path.startswith(("/api/", "/auth/")) and not path.startswith("/api/ws/")

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
                headers["Permissions-Policy"] = _PERMISSIONS_POLICY

                if is_no_store_route:
                    headers["X-Robots-Tag"] = "noindex, nofollow"
                    headers.setdefault("Cache-Control", "no-store")
                    headers.setdefault("Pragma", "no-cache")
                elif is_docs:
                    headers["X-Robots-Tag"] = "noindex, nofollow"
                elif is_probe:
                    headers["X-Robots-Tag"] = "noindex"

                if is_api_route:
                    headers.setdefault("Cache-Control", "no-store")

                if is_probe:
                    connect_src = _ws_connect_sources()
                    headers["Content-Security-Policy"] = (
                        "default-src 'self'; "
                        f"connect-src {connect_src}; "
                        "frame-ancestors 'none';"
                    )
                elif is_non_html:
                    headers["Content-Security-Policy"] = _COMPACT_API_CSP
                elif is_docs:
                    connect_src = _ws_connect_sources()
                    headers["Content-Security-Policy"] = (
                        "default-src 'self'; "
                        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                        "style-src 'self' 'unsafe-inline' "
                        "https://fonts.googleapis.com https://cdn.jsdelivr.net; "
                        "font-src 'self' https://fonts.gstatic.com; "
                        "img-src 'self' data: https: https://fastapi.tiangolo.com; "
                        f"connect-src {connect_src}; "
                        "object-src 'none'; "
                        "base-uri 'self'; "
                        "frame-ancestors 'none';"
                    )
                else:
                    connect_src = _ws_connect_sources()
                    headers["Content-Security-Policy"] = (
                        "default-src 'self'; "
                        # All page scripts are external files (page-*.js), so
                        # inline <script> is no longer permitted at all.
                        "script-src 'self'; "
                        "style-src 'self' 'unsafe-inline'; "
                        "font-src 'self'; "
                        "img-src 'self' data: https:; "
                        "media-src 'self'; "
                        f"connect-src {connect_src}; "
                        "object-src 'none'; "
                        "base-uri 'self'; "
                        "form-action 'self'; "
                        "frame-ancestors 'none';"
                    )
                    req_locale = scope.get("state", {}).get("locale", DEFAULT_LOCALE)
                    headers.setdefault("Content-Language", req_locale)

                if not settings.DEBUG:
                    headers["Strict-Transport-Security"] = (
                        "max-age=31536000; includeSubDomains"
                    )

                _maybe_append_sliding_session_cookie(
                    scope=scope,
                    path=path,
                    status_code=message.get("status", 200),
                    headers=headers,
                )
            await send(message)

        await self.app(scope, receive, send_with_headers)


_IDLE_EXCLUDED_PATHS = frozenset(
    {
        "/api/endpoints/telemetry",
        "/auth/logout",
        "/api/auth/account",
        "/api/auth/sessions/revoke-all",
    }
)


def _is_idle_refresh_excluded(path: str, scope: Scope) -> bool:
    """Return True for routes and background polls that must not slide idle expiry."""
    if path in _IDLE_EXCLUDED_PATHS:
        return True
    if path == "/api/stats":
        qs = scope.get("query_string", b"").decode("latin-1")
        if qs:
            vals = parse_qs(qs, keep_blank_values=False).get("summary_only")
            if vals and any(v.lower() in ("true", "1", "yes", "on") for v in vals):
                return True
    return False


def _maybe_append_sliding_session_cookie(
    *,
    scope: Scope,
    path: str,
    status_code: int,
    headers: MutableHeaders,
) -> None:
    """Refresh the sliding idle deadline for active cookie-authenticated users."""
    if status_code >= 400 or _is_idle_refresh_excluded(path, scope):
        return
    state = scope.get("state")
    if not isinstance(state, dict):
        return
    session_payload = state.get("session_payload")
    session_user_id = state.get("session_user_id")
    if not isinstance(session_payload, dict) or not session_user_id:
        return

    cookie_prefix = f"{settings.session_cookie_name}="
    if any(
        k.lower() == "set-cookie" and cookie_prefix in v for k, v in headers.items()
    ):
        return

    idle_exp = session_payload.get("idle")
    abs_exp = session_payload.get("exp")
    token_ver = session_payload.get("ver")
    if not (
        isinstance(idle_exp, int)
        and isinstance(abs_exp, int)
        and isinstance(token_ver, int)
    ):
        return

    now = int(time.time())
    if idle_exp >= abs_exp or idle_exp < now:
        return

    idle_timeout = settings.SESSION_IDLE_TIMEOUT_SECONDS
    refresh_interval = min(
        settings.SESSION_SLIDING_REFRESH_INTERVAL_SECONDS,
        max(1, idle_timeout // 4),
    )
    if (idle_exp - now) > (idle_timeout - refresh_interval):
        return

    remember_me = bool(session_payload.get("rem", False))
    refreshed_token = create_session_token(
        user_id=session_user_id,
        session_version=token_ver,
        remember_me=remember_me,
        issued_at=session_payload.get("iat"),
        absolute_exp=abs_exp,
        jti=session_payload.get("jti"),
    )
    tmp_response = Response()
    set_session_cookie(
        tmp_response,
        refreshed_token,
        remember_me=remember_me,
        max_age_seconds=max(1, abs_exp - now),
    )
    set_cookie_headers = tmp_response.headers.getlist("set-cookie")
    if set_cookie_headers:
        for cookie_header in set_cookie_headers:
            headers.append("set-cookie", cookie_header)
        # Defensively prevent any shared or private cache from storing a response
        # carrying a refreshed session cookie.
        headers["Cache-Control"] = "no-store"
        headers.setdefault("Pragma", "no-cache")
        existing_vary = headers.get("vary")
        if not existing_vary:
            headers["Vary"] = "Cookie"
        else:
            vary_tokens = {
                tok.strip().lower() for tok in existing_vary.split(",") if tok.strip()
            }
            if "cookie" not in vary_tokens and "*" not in vary_tokens:
                headers["Vary"] = f"{existing_vary}, Cookie"


app.add_middleware(SecurityHeadersMiddleware)

if settings.ENABLE_GZIP_COMPRESSION:
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=1000)


# Omit GZipMiddleware because the reverse proxy already compresses HTTP responses.
# Add GZipMiddleware only when deploying uvicorn directly without a proxy.
class VersionedStaticFiles(StaticFiles):
    """Serve static assets with cache lifetimes matched to asset versioning."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Return a static asset response with version-aware `Cache-Control` headers.

        Cache font files for 30 days and `?v=` versioned assets as immutable
        for 1 year. Cache unversioned assets for 1 hour.

        Args:
            path: Relative asset path under `app/static`.
            scope: ASGI request scope.

        Returns:
            Static file response with `Cache-Control` set for non-error statuses.
        """
        response = await super().get_response(path, scope)
        if response.status_code >= 400:
            return response
        normalized_path = path.replace("\\", "/").lstrip("/")
        if normalized_path.startswith("fonts/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            qs = scope.get("query_string", b"").decode("latin-1")
            v_vals = parse_qs(qs, keep_blank_values=False).get("v") if qs else None
            version_param = v_vals[0] if v_vals else None
            expected_version = dashboard._static_version(normalized_path)
            if (
                version_param
                and expected_version != "0"
                and version_param == expected_version
            ):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=3600"
        return response


app.mount(
    "/static",
    VersionedStaticFiles(directory=str(Path(__file__).resolve().parent / "static")),
    name="static",
)

app.include_router(auth.router)
app.include_router(billing.router)
app.include_router(ingest.router)
app.include_router(api.router)
app.include_router(dashboard.router)
app.include_router(metrics.router)
app.include_router(tunnel.router)


def _translate_validation_error(err: dict[str, Any], locale: str) -> dict[str, Any]:
    """Translate a single Pydantic v2 validation error entry for non-English locales."""
    err_type = str(err.get("type") or "")
    if not err_type:
        return err

    key = f"errors.validation.{err_type}"
    ctx = err.get("ctx") if isinstance(err.get("ctx"), dict) else {}
    translated: str | None = None

    if err_type == "string_too_short" and "min_length" in ctx and has_plural_key(
        locale, key
    ):
        translated = tn(locale, key, ctx["min_length"], **ctx)
    elif err_type == "string_too_long" and "max_length" in ctx and has_plural_key(
        locale, key
    ):
        translated = tn(locale, key, ctx["max_length"], **ctx)
    elif "count" in ctx and has_plural_key(locale, key):
        rest = {k: v for k, v in ctx.items() if k != "count"}
        translated = tn(locale, key, ctx["count"], **rest)
    elif has_translation_key(locale, key):
        translated = t(locale, key, **ctx)

    if translated is None:
        return err

    updated = dict(err)
    updated["msg"] = translated
    return updated


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request,
    exc: StarletteHTTPException,
) -> Response:
    """Render the localized 404 page for HTML navigation, keep JSON elsewhere.

    Browsers send ``Accept: text/html`` and get the branded 404 template;
    API clients and tests (no such header) receive the default JSON body, so
    every existing JSON error contract is preserved.
    """
    wants_html = (
        "text/html" in request.headers.get("accept", "")
        and not request.url.path.startswith(("/api/", "/wh/"))
    )
    if exc.status_code == 404 and wants_html:
        from app.routers.dashboard import render_404_page

        return render_404_page(request)
    json_headers = dict(exc.headers or {})
    if exc.status_code == 404:
        json_headers.setdefault("Cache-Control", "no-store")
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=json_headers,
    )


@app.exception_handler(LocalizedHTTPException)
async def localized_http_exception_handler(
    request: Request,
    exc: LocalizedHTTPException,
) -> Response:
    """Resolve `LocalizedHTTPException` into a localized JSON error or 404 HTML page."""
    if (
        exc.status_code == 404
        and "text/html" in request.headers.get("accept", "")
        and not request.url.path.startswith(("/api/", "/wh/"))
    ):
        from app.routers.dashboard import render_404_page

        return render_404_page(request)
    locale = getattr(request.state, "locale", DEFAULT_LOCALE)
    detail = resolve_error_detail(
        locale,
        exc.error_code,
        exc.error_params,
        fallback=exc.detail if isinstance(exc.detail, str) else None,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": detail,
            "error_code": exc.error_code,
            "error_params": jsonable_encoder(exc.error_params),
        },
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Translate 422 validation errors for non-English locales.

    English requests return FastAPI's exact default 422 structure untouched.
    """
    raw_errors = jsonable_encoder(exc.errors())
    locale = getattr(request.state, "locale", DEFAULT_LOCALE)
    if locale == DEFAULT_LOCALE:
        return JSONResponse(status_code=422, content={"detail": raw_errors})
    translated = [_translate_validation_error(err, locale) for err in raw_errors]
    return JSONResponse(status_code=422, content={"detail": translated})


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    request: Request,
    exc: Exception,
) -> Response:
    """Convert unhandled server exceptions into localized 500 responses.

    Browsers send `Accept: text/html` and get the branded 500 template; API
    clients and tests (no such header) receive a generic JSON body that never
    leaks exception internals. Responses are never cacheable. The catch-all
    handler runs outside `SecurityHeadersMiddleware`, so the HTML response
    carries its own no-store headers from `render_500_page`.
    """
    logger.error(
        "Unhandled server error on %s %s: %s",
        request.method,
        request.url.path,
        exc,
        exc_info=exc,
    )
    locale = getattr(request.state, "locale", DEFAULT_LOCALE)
    if (
        "text/html" in request.headers.get("accept", "")
        and not request.url.path.startswith(("/api/", "/wh/"))
    ):
        from app.routers.dashboard import render_500_page

        resp = render_500_page(request)
        if not settings.DEBUG:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return resp
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": _PERMISSIONS_POLICY,
        "Content-Security-Policy": _COMPACT_API_CSP,
    }
    if not settings.DEBUG:
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return JSONResponse(
        status_code=500,
        content={"detail": t(locale, "errors.server_error.body")},
        headers=headers,
    )


@app.api_route("/healthz", methods=["GET", "HEAD"], tags=["System"])
async def health_check():
    """Return process liveness metadata without querying external dependencies.

    Returns:
        Dictionary with service status, name, version, and worker state.
    """
    return {
        "status": "healthy",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "worker_running": retry_worker.is_running,
    }


@app.api_route("/readyz", methods=["GET", "HEAD"], tags=["System"])
async def readiness_check():
    """Verify database reachability and return service readiness status.

    Use `/readyz` for load-balancer readiness probes instead of `/healthz`.
    Return HTTP 503 when `SELECT 1` fails or exceeds the 3-second timeout.

    Returns:
        Readiness dictionary on HTTP 200, or a `JSONResponse` on HTTP 503.
    """

    async def _probe() -> None:
        async with db_module.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_probe(), timeout=3.0)
    except Exception as exc:  # noqa: BLE001 - Treat any probe error as not ready.
        logger.warning(
            "Readiness probe failed: database unreachable (%s)",
            type(exc).__name__,
        )
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "db": "unreachable"},
        )
    return {
        "status": "ready",
        "db": "reachable",
        "worker_running": retry_worker.is_running,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=True,
    )
