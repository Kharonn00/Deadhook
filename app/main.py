import logging
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send
from pathlib import Path

from app.config import settings
from app.database import init_db
from app.services.redis_client import init_redis_client, close_redis_client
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


@asynccontextmanager
async def lifespan(app: FastAPI):
    web_concurrency = int(os.environ.get("WEB_CONCURRENCY", "1"))
    if web_concurrency > 1 and (settings.QUEUE_BACKEND == "builtin" or settings.STATE_BACKEND == "memory"):
        logger.warning(
            f"WEB_CONCURRENCY={web_concurrency} detected with process-local memory settings. "
            "Rate limiters, circuit breakers, and deduplication state will not be shared across processes. "
            "Set QUEUE_BACKEND='redis' and STATE_BACKEND='redis' for multi-process deployments."
        )

    await init_redis_client()

    logger.info("Initializing DeadHook storage & database...")
    await init_db()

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


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="DeadHook: The Smart Mailbox, Webhook Buffer, and Dead-Letter Queue.",
    lifespan=lifespan,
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

        try:
            await self.app(scope, metered_receive, send)
        except _BodyTooLargeException:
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


@app.middleware("http")
async def add_security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.url.path.startswith(("/dashboard", "/endpoints-ui", "/events/", "/auth/")):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if request.url.path in ("/docs", "/redoc", "/openapi.json"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data: https: https://fastapi.tiangolo.com; "
            "connect-src 'self' ws: wss:; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-ancestors 'none';"
        )
    else:
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; "
            "img-src 'self' data: https:; "
            "connect-src 'self' ws: wss:; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'none';"
        )
    if not settings.DEBUG:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

# Serve the CSS files from app/static.
app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")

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


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app.main:app",
        host=settings.APP_HOST,
        port=settings.APP_PORT,
        reload=True,
    )
