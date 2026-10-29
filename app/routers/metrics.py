"""HTTP router exposing Prometheus metrics.

Provides the GET /metrics endpoint for Prometheus scrapers and Grafana.
Supports optional token authentication using METRICS_SECRET_TOKEN.
"""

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
    a valid Bearer token in the Authorization header or a token query parameter.
    """
    configured_token = settings.METRICS_SECRET_TOKEN
    if configured_token:
        provided_token = None
        if authorization and authorization.startswith("Bearer "):
            provided_token = authorization.split(" ", 1)[1].strip()
        elif token:
            provided_token = token.strip()

        if provided_token != configured_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing metrics scrape token",
            )

    data = generate_latest()
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)
