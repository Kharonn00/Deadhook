"""HTTP router for Prometheus metrics scraping.

Exposes `GET /metrics` with optional `METRICS_SECRET_TOKEN` authentication.
"""

import gzip
import secrets
from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from typing import Optional

from app.config import settings

router = APIRouter(tags=["Observability"])


def _accepts_gzip(accept_encoding: Optional[str]) -> bool:
    """Parse Accept-Encoding header and return True when gzip is accepted with q > 0."""
    if not accept_encoding:
        return False
    for part in accept_encoding.split(","):
        tokens = [t.strip().lower() for t in part.split(";") if t.strip()]
        if not tokens or tokens[0] != "gzip":
            continue
        q_val = 1.0
        for param in tokens[1:]:
            if param.startswith("q="):
                try:
                    q_val = float(param[2:])
                except ValueError:
                    q_val = 0.0
        return q_val > 0.0
    return False


@router.get("/metrics", response_class=Response)
def get_metrics(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
    accept_encoding: Optional[str] = Header(default=None),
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

    configured_token = (settings.METRICS_SECRET_TOKEN or "").strip()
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
    base_headers = {
        "Vary": "Accept-Encoding",
        "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex",
    }
    if len(data) > 1024 and _accepts_gzip(accept_encoding):
        compressed = gzip.compress(data, compresslevel=6)
        return Response(
            content=compressed,
            media_type=CONTENT_TYPE_LATEST,
            headers={
                **base_headers,
                "Content-Encoding": "gzip",
            },
        )
    return Response(
        content=data,
        media_type=CONTENT_TYPE_LATEST,
        headers=base_headers,
    )
