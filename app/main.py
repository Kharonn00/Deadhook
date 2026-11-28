"""Configure the DeadHook FastAPI application, middleware, lifespan, and probes."""

import asyncio
from functools import lru_cache
import logging
import mimetypes
import os
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlparse
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
from pathlib import Path

from sqlalchemy import text

from app.config import settings
import app.database as db_module
from app.database import init_db
from app.services.partition import ensure_monthly_partitions
from app.services.redis_client import init_redis_client, close_redis_client
from app.services.auth import is_allowed_host, shutdown_scrypt_executor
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
    web_concurrency = settings.WEB_CONCURRENCY
    if web_concurrency > 1 and (
        settings.QUEUE_BACKEND == "builtin" or settings.STATE_BACKEND == "memory"
    ):
        message = (
            f"WEB_CONCURRENCY={web_concurrency} with process-local memory settings. "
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

    await broadcaster.stop()
    await broker.stop()
    await close_redis_client()
    # Wait for active latency SLA alert requests to finish before process exit.
    await latency_sla.flush()
    await close_shared_http_clients()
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
                        response = JSONResponse(
                            status_code=413,
                            content={
                                "detail": (
                                    "Request body exceeds maximum allowed "
                                    f"size of {self.max_body_bytes} bytes."
                                ),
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
                response = JSONResponse(
                    status_code=413,
                    content={
                        "detail": (
                            "Request body exceeds maximum allowed "
                            f"size of {self.max_body_bytes} bytes."
                        ),
                    },
                )
                await response(scope, receive, send)


app.add_middleware(
    RequestBodyLimitMiddleware,
    max_body_bytes=settings.MAX_BODY_BYTES,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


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
        if scope["type"] not in ("http", "websocket") or scope.get("path") in (
            "/healthz",
            "/readyz",
        ):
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


_NON_HTML_PREFIXES = ("/wh/", "/api/", "/static/")
_NON_HTML_EXACT = ("/metrics", "/favicon.ico", "/robots.txt", "/sitemap.xml")
_PROBE_PATHS = ("/healthz", "/readyz")
_NO_STORE_HTML_PREFIXES = ("/dashboard", "/endpoints-ui", "/events/", "/guide", "/auth/")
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
        is_docs = path in _DOCS_PATHS
        is_no_store_route = path.startswith(_NO_STORE_HTML_PREFIXES)
        is_api_route = path.startswith(("/api/", "/auth/")) and not path.startswith("/api/ws/")

        csp_nonce = ""
        if not is_non_html:
            csp_nonce = secrets.token_urlsafe(16)
            scope.setdefault("state", {})["csp_nonce"] = csp_nonce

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

                if not settings.DEBUG:
                    headers["Strict-Transport-Security"] = (
                        "max-age=31536000; includeSubDomains"
                    )
            await send(message)

        await self.app(scope, receive, send_with_headers)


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
        if path.replace("\\", "/").startswith("fonts/"):
            response.headers["Cache-Control"] = "public, max-age=2592000"
        elif any(
            part.startswith(b"v=")
            for part in scope.get("query_string", b"").split(b"&")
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


@app.get("/healthz", tags=["System"])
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


@app.get("/readyz", tags=["System"])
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
