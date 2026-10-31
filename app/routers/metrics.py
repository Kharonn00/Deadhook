"""HTTP router exposing Prometheus metrics.

Provides the GET /metrics endpoint for Prometheus scrapers and Grafana.
Supports optional token authentication using METRICS_SECRET_TOKEN.
"""

import secrets
from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from typing import Optional

from app.config import settings

router = APIRouter(tags=["Observability"])


@router.get("/metrics", response_class=Response)
def get_metrics(
    authorization: Optional[str] = Header(None),
    token: Optional[str] = Query(None),
):
    """Expose Prometheus formatted metrics.

    If METRICS_SECRET_TOKEN is set in configuration, this endpoint requires
    a valid Bearer token in the Authorization header.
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
        elif token and (settings.DEBUG or settings.ALLOW_PRIVATE_TARGETS):
            provided_token = token.strip()

        if not provided_token or not secrets.compare_digest(provided_token, configured_token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing metrics scrape token",
            )
    elif not settings.DEBUG and not settings.ALLOW_PRIVATE_TARGETS:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Metrics scrape token is not configured.",
        )

    data = generate_latest()
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)
