import logging
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from app.config import settings
from app.database import init_db
from app.services.worker import retry_worker
from app.services.archival import archival_sweeper
from app.services.queue import get_queue_broker
from app.services.latency_sla import latency_sla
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
    if web_concurrency > 1 and settings.QUEUE_BACKEND == "builtin":
        logger.warning(
            f"WEB_CONCURRENCY={web_concurrency} detected with QUEUE_BACKEND='builtin'. "
            "In-memory rate limiters, circuit breakers, and deduplication state will not be shared across processes. "
            "Set QUEUE_BACKEND='redis' for multi-process deployments."
        )

    logger.info("Initializing DeadHook storage & database...")
    await init_db()

    broker = get_queue_broker()
    await broker.start()

    logger.info("Starting DeadHook background retry worker...")
    await retry_worker.start()

    logger.info("Starting DeadHook archival sweeper...")
    await archival_sweeper.start()

    yield

    logger.info("Shutting down DeadHook archival sweeper...")
    await archival_sweeper.stop()

    logger.info("Shutting down DeadHook background retry worker...")
    await retry_worker.stop()
    await broker.stop()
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
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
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
