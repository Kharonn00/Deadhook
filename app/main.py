import asyncio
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
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
from pathlib import Path

from sqlalchemy import text

from app.config import settings
import app.database as db_module
from app.database import init_db
from app.services.partition import ensure_monthly_partitions
from app.services.redis_client import init_redis_client, close_redis_client
from app.services.auth import is_allowed_host
from app.services.worker import retry_worker
from app.services.archival import archival_sweeper
from app.services.queue import get_queue_broker
from app.services.latency_sla import latency_sla
from app.services.broadcaster import broadcaster
from app.routers import ingest, api, dashboard, auth, billing, metrics, tunnel

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("deadhook")


async def ensure_partitions_on_startup() -> None:
    """Creates the current and upcoming PostgreSQL partitions before traffic.

    PostgreSQL routes rows to the DEFAULT partition when no month partition
    covers them. Rows already in DEFAULT block CREATE TABLE ... PARTITION OF
    for that month, so the month stays unpartitioned. Partitioning is an
    optimisation: log the failure and keep serving.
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
    web_concurrency = settings.WEB_CONCURRENCY
    if web_concurrency > 1 and (settings.QUEUE_BACKEND == "builtin" or settings.STATE_BACKEND == "memory"):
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
    # Give in-flight latency SLA alerts a chance to reach the webhook.
    await latency_sla.flush()
    logger.info("DeadHook stopped.")


# Python does not know font or streaming video MIME types on every platform.
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/avif", ".avif")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="DeadHook: The Smart Mailbox, Webhook Buffer, and Dead-Letter Queue.",
    lifespan=lifespan,
    # Audit NET-1: the interactive API docs expose the full route surface and
    # pull Swagger assets from a third-party CDN. Serve them in DEBUG only.
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    openapi_url="/openapi.json" if settings.DEBUG else None,
)

# CORS: Explicit origin allowlist (disallows wildcard with credentials)
allowed_origins = [settings.BASE_URL]
if settings.DEBUG:
    allowed_origins.extend([
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",
        "http://localhost:8001",
        "http://127.0.0.1:8001",
        "http://localhost:8002",
        "http://127.0.0.1:8002",
    ])

class _BodyTooLargeException(Exception):
    """Internal sentinel exception for request body exceeding configured cap."""
    pass


class RequestBodyLimitMiddleware:
    """Enforces request body size bounds across all HTTP endpoints (F-1)."""

    def __init__(self, app: ASGIApp, max_body_bytes: int):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Fast rejection on Content-Length header
        for key, value in scope.get("headers", []):
            if key.lower() == b"content-length":
                try:
                    if int(value) > self.max_body_bytes:
                        response = JSONResponse(
                            status_code=413,
                            content={"detail": f"Request body exceeds maximum allowed size of {self.max_body_bytes} bytes."},
                        )
                        await response(scope, receive, send)
                        return
                except ValueError:
                    pass
                break

        # Metered receive channel to block chunked transfer encoding bypass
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
                    content={"detail": f"Request body exceeds maximum allowed size of {self.max_body_bytes} bytes."},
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
    """Rejects requests whose Host header is not an allowed domain (F-10).

    /healthz and /readyz are exempt. A platform health probe can use an
    internal host name that is not in ALLOWED_HOSTS. Neither response
    carries tenant data.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] not in ("http", "websocket") or scope.get("path") in ("/healthz", "/readyz"):
            await self.app(scope, receive, send)
            return

        host = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"host":
                host = value.decode("latin-1")
                break

        if not is_allowed_host(host):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008, "reason": "Invalid Host header"})
                return
            response = JSONResponse(
                status_code=400,
                content={"detail": "Invalid Host header"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


app.add_middleware(HostHeaderValidationMiddleware)


def _ws_connect_sources() -> str:
    sources = ["'self'"]
    parsed = urlparse(settings.BASE_URL)
    if parsed.netloc:
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        sources.append(f"{ws_scheme}://{parsed.netloc}")
    if settings.DEBUG:
        sources.append("ws:")
    return " ".join(sources)


@app.middleware("http")
async def add_security_headers(request, call_next):
    csp_nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = csp_nonce
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    connect_src = _ws_connect_sources()
    if request.url.path.startswith(("/dashboard", "/endpoints-ui", "/events/", "/guide", "/auth/")):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Pragma", "no-cache")
    elif request.url.path in ("/docs", "/redoc", "/openapi.json"):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if request.url.path in ("/docs", "/redoc", "/openapi.json"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data: https: https://fastapi.tiangolo.com; "
            f"connect-src {connect_src}; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-ancestors 'none';"
        )
    else:
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{csp_nonce}'; "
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
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

# Compression: the live Render deployment already sends Content-Encoding: gzip for HTML
# and CSS. A proxy sits in front of uvicorn and passes those bytes through, so app-level
# compression only adds CPU work. Add GZipMiddleware only for direct self-hosting with no
# compressing proxy.
class VersionedStaticFiles(StaticFiles):
    """Serve static files with cache headers. Give a long cache only to versioned URLs."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code >= 400:
            return response
        if path.replace("\\", "/").startswith("fonts/"):
            response.headers["Cache-Control"] = "public, max-age=2592000"
        elif any(part.startswith(b"v=") for part in scope.get("query_string", b"").split(b"&")):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=3600"
        return response


# Serve the CSS, JS and font files from app/static.
app.mount("/static", VersionedStaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")

# Mount Routers
app.include_router(auth.router)
app.include_router(billing.router)
app.include_router(ingest.router)
app.include_router(api.router)
app.include_router(dashboard.router)
app.include_router(metrics.router)
app.include_router(tunnel.router)


@app.get("/healthz", tags=["System"])
async def health_check():
    return {
        "status": "healthy",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "worker_running": retry_worker.is_running,
    }


@app.get("/readyz", tags=["System"])
async def readiness_check():
    """Readiness probe: verifies the database accepts queries.

    /healthz stays a cheap liveness signal for the platform. Monitors that
    need to know the service can serve traffic point at /readyz: a database
    outage answers 503 instead of a stale 200.
    """

    async def _probe() -> None:
        async with db_module.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_probe(), timeout=3.0)
    except Exception as exc:  # noqa: BLE001 - any failure means not ready
        logger.warning(
            "Readiness probe failed: database unreachable (%s)", type(exc).__name__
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
