"""HTTP router for Prometheus metrics scraping.

Exposes `GET /metrics` with optional `METRICS_SECRET_TOKEN` authentication.
"""

import secrets
from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from typing import Optional

from app.config import settings

router = APIRouter(tags=["Observability"])


@router.get("/metrics", response_class=Response)
def get_metrics(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
):
    """Return Prometheus metrics in text exposition format.

    Requires a valid Bearer token in `Authorization` when `METRICS_SECRET_TOKEN`
    is configured.

    Args:
        authorization: Optional `Authorization` header containing a Bearer token.
        token: Optional query parameter token accepted only in `DEBUG` mode.

    Returns:
        Response: Prometheus metrics payload with `CONTENT_TYPE_LATEST` media type.

    Raises:
        HTTPException: With 404 when metrics are disabled, 401 when the token is
            missing or invalid, or 503 when no token is configured outside `DEBUG`.
    """
    if not settings.METRICS_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Metrics endpoint is disabled.",
        )

    configured_token = settings.METRICS_SECRET_TOKEN
    if configured_token:
        provided_token = None
        if authorization and authorization.lower().startswith("bearer "):
            provided_token = authorization.split(" ", 1)[1].strip()
        # Allow query-string token authentication only in DEBUG mode.
        elif token and settings.DEBUG:
            provided_token = token.strip()

        # Use constant-time comparison to prevent timing side-channel attacks.
        if not provided_token or not secrets.compare_digest(
            provided_token, configured_token
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing metrics scrape token",
            )
    elif not settings.DEBUG:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Metrics scrape token is not configured.",
        )

    data = generate_latest()
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)
