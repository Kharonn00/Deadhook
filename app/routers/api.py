"""Provide management API routes for endpoints, destinations, events, and replays.

This module handles endpoint configuration, fan-out destinations, event inspection,
replay scheduling, retention sweeps, schema drift queries, and credential checks.
"""

import asyncio
import logging
import os
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, and_, desc, delete, update, tuple_, case
from sqlalchemy.orm import selectinload, defer

from app.database import get_db
from app.models import Endpoint, WebhookEvent, DeliveryAttempt, EventStatus, User, EndpointDestination, PayloadSchemaField, PayloadSchemaDrift, utcnow
from app.schemas import (
    EndpointCreate,
    EndpointUpdate,
    EndpointResponse,
    DestinationCreate,
    DestinationUpdate,
    DestinationResponse,
    EventResponse,
    EventDetailResponse,
    DeliveryAttemptResponse,
    ReplayResponse,
    BatchReplayRequest,
    BatchReplayResponse,
    SystemStatsResponse,
    RetentionSweepResponse,
    TransformTestRequest,
    TransformTestResponse,
    EndpointCircuitResponse,
    CircuitBreakerStatus,
    CircuitResetResponse,
    EndpointLatencyResponse,
    EndpointsTelemetryResponse,
    EndpointTelemetryEntry,
    LatencySlaStatus,
    MTLSValidateRequest,
    MTLSValidateResponse,
    PayloadSchemaFieldResponse,
    EndpointSchemaResponse,
    PayloadSchemaDriftResponse,
    SchemaResetResponse,
)
from app.services.dispatcher import dispatch_event
from app.services.circuit_breaker import circuit_breaker, CircuitState
from app.services.latency_sla import latency_sla
from app.services.mtls import mtls_manager, validate_mtls_credentials
from app.services.redaction import is_sensitive_key, redact_url_query
from app.services.auth import get_current_user
from app.services.email import is_email_configured
from app.services.client_ip import get_client_ip
from app.services.archival import execute_retention_sweep, purge_endpoint_archives
from app.services.audit import record_audit_event, AuditEventType
from app.services.tunnel import tunnel_manager
from app.services.limiter import TokenBucketLimiter, limiter
from app.services.queue import get_queue_broker
from app.services.quota import daily_quota
from app.services.metrics import record_batch_replay
from urllib.parse import urlparse, urlunparse
from app.services.ssrf import (
    resolve_and_validate_proxy,
    resolve_and_validate_target_url,
)
from app.services.i18n import (
    DEFAULT_LOCALE,
    LocalizedHTTPException,
    format_number,
    resolve_request_locale,
    t,
    tn,
)
from app.routers.ingest import invalidate_endpoint_cache
from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Management API"])


def _request_locale(request: Optional[Request]) -> str:
    """Return the active locale for a management API request."""
    if request is None:
        return DEFAULT_LOCALE
    return getattr(request.state, "locale", None) or resolve_request_locale(request)


def _translate_value_error(exc: Exception, locale: str) -> str:
    """Translate a typed validation exception into the active locale."""
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        params = getattr(exc, "params", {}) or {}
        return t(locale, code, **params)
    return str(exc)


def mask_ingest_url(secret_token: Optional[str]) -> str:
    """Return a masked ingest URL suitable for UI rendering without exposing tokens."""
    if not secret_token:
        return f"{settings.BASE_URL}/wh/"
    masked = f"{secret_token[:6]}...{secret_token[-4:]}" if len(secret_token) > 10 else "********"
    return f"{settings.BASE_URL}/wh/{masked}"


def _format_destination(
    d: EndpointDestination,
    mask_secret: bool = False,
    include_pem: bool = True,
) -> DestinationResponse:
    """Format a destination record into an API response with optional masking.

    Args:
        d: Destination ORM model instance.
        mask_secret: When True, mask sensitive header values before returning.

    Returns:
        Serialized destination response model.
    """
    d_headers = d.custom_headers
    if mask_secret and d_headers:
        display_d_headers = {}
        for k, v in d_headers.items():
            if is_sensitive_key(k):
                display_d_headers[k] = (
                    f"{v[:4]}...{v[-4:]}" if len(v) > 8 else "********"
                )
            else:
                display_d_headers[k] = v
    else:
        display_d_headers = d_headers if d_headers else None

    return DestinationResponse(
        id=d.id,
        endpoint_id=d.endpoint_id,
        name=d.name,
        target_url=d.target_url,
        is_active=d.is_active,
        custom_headers=display_d_headers,
        transformation_rules=d.parsed_transformation_rules,
        mtls_enabled=d.mtls_enabled,
        mtls_certificate_pem=d.mtls_certificate_pem if include_pem else None,
        mtls_ca_cert_pem=d.mtls_ca_cert_pem if include_pem else None,
        has_mtls_certificate=bool(d.mtls_certificate_pem),
        has_mtls_private_key=bool(d.mtls_private_key_encrypted),
        has_mtls_ca_cert=bool(d.mtls_ca_cert_pem),
        created_at=d.created_at,
        updated_at=d.updated_at,
    )


def _mask_proxy_url(proxy_url: Optional[str]) -> Optional[str]:
    """Mask proxy URL credentials before returning the URL in an API response."""
    if not proxy_url:
        return proxy_url
    try:
        parsed = urlparse(proxy_url)
        if parsed.username is None and parsed.password is None:
            return proxy_url
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parsed.username and parsed.password:
            masked_auth = f"{parsed.username}:****@"
        elif parsed.username:
            masked_auth = "****@"
        else:
            masked_auth = ":****@"
        masked_netloc = f"{masked_auth}{host}"
        if parsed.port:
            masked_netloc = f"{masked_netloc}:{parsed.port}"
        return urlunparse(parsed._replace(netloc=masked_netloc))
    except ValueError:
        # Mask the full string on malformed URLs so no credentials leak.
        return "********"


async def _validate_effective_mtls(
    mtls_enabled: bool,
    cert_pem: Optional[str],
    key_pem: Optional[str],
    ca_pem: Optional[str],
    *,
    user_id: Optional[str] = None,
    locale: str = DEFAULT_LOCALE,
) -> None:
    """Validate mTLS PEM credentials off the event loop with per-user rate limiting."""
    if not mtls_enabled:
        return
    if user_id:
        allowed, retry_after = await limiter.acquire(
            f"mtls_mutate:{user_id}",
            rate_per_minute=30,
            burst=10,
        )
        if not allowed:
            wait_sec = int(retry_after) + 1
            raise LocalizedHTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                error_code="errors.api.sandbox_rate_limited",
                error_params={"seconds": wait_sec},
                headers={"Retry-After": str(wait_sec)},
            )
    valid, err = await asyncio.to_thread(
        validate_mtls_credentials,
        cert_pem=cert_pem or "",
        key_pem=key_pem or "",
        ca_pem=ca_pem,
        locale=locale,
    )
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=err or "Invalid mTLS credentials.",
        )


async def _disconnect_endpoint_tunnels(endpoint_id: str) -> int:
    """Close and unregister all active CLI tunnel clients for a deleted endpoint."""
    if hasattr(tunnel_manager, "disconnect_endpoint"):
        return await tunnel_manager.disconnect_endpoint(endpoint_id)
    async with tunnel_manager._lock:
        clients_snapshot = list(tunnel_manager._clients.get(endpoint_id, {}).values())
    for client in clients_snapshot:
        await tunnel_manager.unregister_client(endpoint_id, client.client_id)
        try:
            await client.websocket.close(code=1008, reason="Endpoint deleted")
        except Exception:
            pass
    return len(clients_snapshot)


def _format_endpoint(
    endpoint: Endpoint,
    mask_secret: bool = False,
    mask_signing_secret: bool = True,
    include_pem: bool = True,
) -> EndpointResponse:
    """Format an endpoint record into an API response with optional secret masking.

    Args:
        endpoint: Endpoint ORM model instance.
        mask_secret: When True, mask tokens, headers, and provider secrets.
        mask_signing_secret: When True and mask_secret is True, mask signing_secret.

    Returns:
        Serialized endpoint response model.

    Raises:
        HTTPException: If decrypting the stored egress proxy URL fails.
    """
    if mask_secret and endpoint.secret_token:
        secret_display = f"{endpoint.secret_token[:6]}...{endpoint.secret_token[-4:]}"
        ingest_url = mask_ingest_url(endpoint.secret_token)
    else:
        secret_display = endpoint.secret_token
        ingest_url = f"{settings.BASE_URL}/wh/{endpoint.secret_token}"

    headers = endpoint.custom_headers
    if mask_secret and headers:
        display_headers = {}
        for k, v in headers.items():
            if is_sensitive_key(k):
                display_headers[k] = (
                    f"{v[:4]}...{v[-4:]}" if len(v) > 8 else "********"
                )
            else:
                display_headers[k] = v
    else:
        display_headers = headers if headers else None

    dests = []
    from sqlalchemy.orm import attributes

    if "destinations" in attributes.instance_state(endpoint).dict:
        dests = [
            _format_destination(d, mask_secret=mask_secret, include_pem=include_pem)
            for d in (endpoint.destinations or [])
        ]

    ps = endpoint.provider_secret
    if mask_secret and ps:
        provider_secret_display = (
            f"{ps[:4]}...{ps[-4:]}" if len(ps) > 10 else "********"
        )
    else:
        provider_secret_display = ps

    # Mask signing_secret by default; rotation responses pass False so the
    # caller can read the new secret one time.
    ss = getattr(endpoint, "signing_secret", None)
    if mask_secret and mask_signing_secret and ss:
        signing_secret_display = f"{ss[:6]}...{ss[-4:]}" if len(ss) > 10 else "********"
    else:
        signing_secret_display = ss

    egress_proxy_display = None
    if endpoint.egress_proxy_url_encrypted:
        try:
            from app.services.crypto import decrypt_value

            egress_proxy_display = _mask_proxy_url(
                decrypt_value(
                    endpoint.egress_proxy_url_encrypted,
                    purpose="egress_proxy_url",
                ),
            )
        except Exception as exc:
            logger.critical(
                f"Failed to decrypt egress proxy for endpoint {endpoint.id}: {exc}",
            )
            raise LocalizedHTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="errors.api.egress_proxy_decrypt_failed",
            )

    return EndpointResponse(
        id=endpoint.id,
        user_id=endpoint.user_id,
        name=endpoint.name,
        slug=endpoint.slug,
        target_url=endpoint.target_url,
        secret_token=secret_display,
        signing_secret=signing_secret_display,
        ingest_url=ingest_url,
        description=endpoint.description,
        is_active=endpoint.is_active,
        max_retries=endpoint.max_retries,
        timeout_sec=endpoint.timeout_sec,
        rate_limit_per_minute=endpoint.rate_limit_per_minute,
        rate_limit_burst=endpoint.rate_limit_burst,
        provider=endpoint.provider,
        provider_secret=provider_secret_display,
        filter_events_include=endpoint.filter_events_include,
        filter_events_exclude=endpoint.filter_events_exclude,
        retention_days_delivered=endpoint.retention_days_delivered,
        retention_days_dead_letter=endpoint.retention_days_dead_letter,
        archive_cold_storage=endpoint.archive_cold_storage,
        custom_headers=display_headers,
        transformation_rules=endpoint.parsed_transformation_rules,
        mtls_enabled=endpoint.mtls_enabled,
        mtls_certificate_pem=endpoint.mtls_certificate_pem if include_pem else None,
        mtls_ca_cert_pem=endpoint.mtls_ca_cert_pem if include_pem else None,
        has_mtls_certificate=bool(endpoint.mtls_certificate_pem),
        has_mtls_private_key=bool(endpoint.mtls_private_key_encrypted),
        has_mtls_ca_cert=bool(endpoint.mtls_ca_cert_pem),
        egress_proxy_url=egress_proxy_display,
        deduplication_enabled=bool(getattr(endpoint, "deduplication_enabled", False)),
        deduplication_window_sec=int(
            getattr(endpoint, "deduplication_window_sec", 300) or 300,
        ),
        deduplication_header=getattr(endpoint, "deduplication_header", None),
        deduplication_json_path=getattr(endpoint, "deduplication_json_path", None),
        deduplication_use_payload_hash=bool(
            getattr(endpoint, "deduplication_use_payload_hash", False),
        ),
        has_active_tunnel=tunnel_manager.has_active_forwarder(endpoint.id),
        destinations=dests,
        created_at=endpoint.created_at,
        updated_at=endpoint.updated_at,
    )


@router.get("/stats", response_model=SystemStatsResponse)
async def get_system_stats(
    endpoint_id: Optional[str] = None,
    summary_only: bool = Query(
        False,
        description=(
            "Status counts only: skips the latency, endpoint-count, and quota "
            "queries. The skipped fields return zero values."
        ),
    ),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return event counts, delivery rates, latency, and quota usage for the user.

    Args:
        endpoint_id: Optional endpoint ID to filter event and latency metrics.
        summary_only: Opt-in polling variant. Runs only the status
            `GROUP BY` query; `avg_latency_ms`, `total_endpoints`, and the
            quota fields are zeros. The default response is unchanged.
        user: Authenticated user from the request session or API key.
        db: Async database session.

    Returns:
        Aggregated system metrics and daily quota usage for the user.
    """
    user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)
    if endpoint_id:
        user_ep_subquery = user_ep_subquery.where(Endpoint.id == endpoint_id)

    status_counts_stmt = (
        select(WebhookEvent.status, func.count(WebhookEvent.id))
        .where(WebhookEvent.endpoint_id.in_(user_ep_subquery))
        .group_by(WebhookEvent.status)
    )
    counts_res = await db.execute(status_counts_stmt)
    counts_map = dict(counts_res.all())

    delivered = counts_map.get(EventStatus.DELIVERED, 0)
    retrying = counts_map.get(EventStatus.RETRYING, 0)
    dead_letter = counts_map.get(EventStatus.DEAD_LETTER, 0)
    pending = counts_map.get(EventStatus.PENDING, 0)
    filtered = counts_map.get(EventStatus.FILTERED, 0)
    total_events = sum(counts_map.values())

    resolved_total = delivered + dead_letter
    success_rate = (delivered / resolved_total * 100.0) if resolved_total > 0 else 100.0

    user_plan = (getattr(user, "plan", "free") or "free").lower()

    if summary_only:
        # One query instead of four. The zero fields are opt-in and
        # documented; the default response never truncates them.
        return SystemStatsResponse(
            total_events=total_events,
            delivered_events=delivered,
            retrying_events=retrying,
            dead_letter_events=dead_letter,
            pending_events=pending,
            filtered_events=filtered,
            success_rate_percent=round(success_rate, 1),
            avg_latency_ms=0.0,
            total_endpoints=0,
            plan=user_plan,
            daily_ingest_used=0,
            daily_ingest_limit=0,
            daily_quota_resets_at=None,
        )

    # Join attempts to events on the composite key so PostgreSQL prunes
    # partitions and uses the covering success-rate index.
    avg_latency_stmt = (
        select(func.avg(DeliveryAttempt.latency_ms))
        .join(
            WebhookEvent,
            and_(
                DeliveryAttempt.event_id == WebhookEvent.id,
                DeliveryAttempt.event_created_at == WebhookEvent.created_at,
            ),
        )
        .where(
            DeliveryAttempt.is_success == True,
            WebhookEvent.endpoint_id.in_(user_ep_subquery),
        )
    )
    avg_lat_res = await db.execute(avg_latency_stmt)
    avg_latency = avg_lat_res.scalar() or 0.0

    endpoints_stmt = select(func.count(Endpoint.id)).where(Endpoint.user_id == user.id)
    ep_res = await db.execute(endpoints_stmt)
    total_endpoints = ep_res.scalar() or 0

    user_plan = (getattr(user, "plan", "free") or "free").lower()
    quota_usage = await daily_quota.get_usage(db, user_id=user.id, plan=user_plan)

    return SystemStatsResponse(
        total_events=total_events,
        delivered_events=delivered,
        retrying_events=retrying,
        dead_letter_events=dead_letter,
        pending_events=pending,
        filtered_events=filtered,
        success_rate_percent=round(success_rate, 1),
        avg_latency_ms=round(avg_latency, 1),
        total_endpoints=total_endpoints,
        plan=user_plan,
        daily_ingest_used=quota_usage.used,
        daily_ingest_limit=quota_usage.limit,
        daily_quota_resets_at=quota_usage.reset_at,
    )


def _require_verified_email(user: User) -> None:
    """Reject mutations with HTTP 403 when email verification is required.

    Args:
        user: Authenticated user performing a mutation.

    Raises:
        HTTPException: If email verification is enforced and the user is unverified.
    """
    if (
        settings.REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS or is_email_configured()
    ) and not user.email_verified:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.verify_email_required",
        )


async def _lock_user_for_plan_check(db: AsyncSession, user_id: str) -> Optional[User]:
    """Claim the parent User row with FOR UPDATE to serialize plan-limit checks.

    Args:
        db: Async database session.
        user_id: Identifier of the user row to lock.

    Returns:
        Locked User model instance, or None if not found.
    """
    res = await db.execute(select(User).where(User.id == user_id).with_for_update())
    return res.scalar_one_or_none()


@router.post(
    "/endpoints",
    response_model=EndpointResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_endpoint(
    payload: EndpointCreate,
    request: Request,
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new endpoint and return its unmasked ingest URL and secrets.

    Args:
        payload: Endpoint creation parameters.
        request: Incoming HTTP request for client IP extraction.
        response: Optional HTTP response for cache-control headers.
        user: Authenticated user creating the endpoint.
        db: Async database session.

    Returns:
        Created endpoint response with unmasked secrets.

    Raises:
        HTTPException: If URL verification fails, slug conflicts, or plan limits apply.
    """
    _require_verified_email(user)
    locale = _request_locale(request)

    # Verify target URL via async DNS resolution to prevent SSRF.
    try:
        await resolve_and_validate_target_url(payload.target_url)
    except ValueError as exc:
        raise LocalizedHTTPException(
            status_code=400,
            error_code="errors.api.invalid_target_url",
            error_params={"reason": _translate_value_error(exc, locale)},
        )

    if payload.egress_proxy_url:
        try:
            await resolve_and_validate_proxy(payload.egress_proxy_url)
        except ValueError as exc:
            raise LocalizedHTTPException(
                status_code=400,
                error_code="errors.api.invalid_egress_proxy_url",
                error_params={"reason": _translate_value_error(exc, locale)},
            )

    stmt = select(Endpoint).where(Endpoint.slug == payload.slug)
    res = await db.execute(stmt)
    if res.scalar_one_or_none():
        raise LocalizedHTTPException(
            status_code=400,
            error_code="errors.api.slug_exists",
            error_params={"slug": payload.slug},
        )

    # Reject slugs that match any existing secret_token because the ingest
    # route reads both identifiers from the same URL path segment.
    overlap_stmt = (
        select(Endpoint.id).where(Endpoint.secret_token == payload.slug).limit(1)
    )
    if (await db.execute(overlap_stmt)).scalar_one_or_none():
        raise LocalizedHTTPException(
            status_code=400,
            error_code="errors.api.slug_matches_token",
        )

    # Lock the User row with FOR UPDATE so concurrent requests cannot bypass
    # the free-plan limits of 10 total and 3 active endpoints.
    locked_user = await _lock_user_for_plan_check(db, user.id)
    is_free = getattr(locked_user or user, "plan", "free") == "free"
    if is_free:
        total_count_stmt = select(func.count(Endpoint.id)).where(
            Endpoint.user_id == user.id,
        )
        total_count_res = await db.execute(total_count_stmt)
        total_count = total_count_res.scalar() or 0
        if total_count >= 10:
            raise LocalizedHTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                error_code="errors.api.free_total_endpoints_limit",
            )

        if payload.is_active:
            ep_count_stmt = select(func.count(Endpoint.id)).where(
                Endpoint.user_id == user.id,
                Endpoint.is_active == True,
            )
            ep_count_res = await db.execute(ep_count_stmt)
            active_count = ep_count_res.scalar() or 0
            if active_count >= 3:
                raise LocalizedHTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    error_code="errors.api.free_active_endpoints_limit",
                )

    archive_cold_storage = False if is_free else payload.archive_cold_storage
    if is_free and payload.transformation_rules:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.pro_transforms_required",
        )

    await _validate_effective_mtls(
        bool(payload.mtls_enabled),
        payload.mtls_certificate_pem,
        payload.mtls_private_key,
        payload.mtls_ca_cert_pem,
        user_id=user.id,
        locale=locale,
    )

    endpoint = Endpoint(
        user_id=user.id,
        name=payload.name,
        slug=payload.slug,
        target_url=payload.target_url,
        description=payload.description,
        is_active=payload.is_active,
        max_retries=payload.max_retries,
        timeout_sec=payload.timeout_sec,
        rate_limit_per_minute=payload.rate_limit_per_minute,
        rate_limit_burst=payload.rate_limit_burst,
        provider=payload.provider,
        provider_secret=payload.provider_secret,
        filter_events_include=payload.filter_events_include,
        filter_events_exclude=payload.filter_events_exclude,
        retention_days_delivered=payload.retention_days_delivered,
        retention_days_dead_letter=payload.retention_days_dead_letter,
        archive_cold_storage=archive_cold_storage,
        mtls_enabled=payload.mtls_enabled,
        mtls_certificate_pem=payload.mtls_certificate_pem,
        mtls_ca_cert_pem=payload.mtls_ca_cert_pem,
        deduplication_enabled=payload.deduplication_enabled,
        deduplication_window_sec=payload.deduplication_window_sec,
        deduplication_header=payload.deduplication_header,
        deduplication_json_path=payload.deduplication_json_path,
        deduplication_use_payload_hash=payload.deduplication_use_payload_hash,
    )
    if payload.mtls_private_key:
        endpoint.mtls_private_key = payload.mtls_private_key
    if payload.custom_headers:
        endpoint.set_custom_headers(payload.custom_headers)
    if payload.transformation_rules:
        endpoint.set_transformation_rules(payload.transformation_rules)
    if payload.signing_secret:
        endpoint.signing_secret = payload.signing_secret
    if payload.egress_proxy_url:
        endpoint.egress_proxy_url = payload.egress_proxy_url
    db.add(endpoint)
    try:
        await db.commit()
    except IntegrityError as exc:
        # The slug pre-check above is not atomic; a concurrent create with the
        # same slug can win the UNIQUE race. Surface a localized 400 instead
        # of a 500. Any other constraint violation is not a slug conflict.
        await db.rollback()
        if "slug" in str(getattr(exc, "orig", exc)).lower():
            raise LocalizedHTTPException(
                status_code=400,
                error_code="errors.api.slug_exists",
                error_params={"slug": payload.slug},
            )
        raise
    await db.refresh(endpoint, ["destinations"])

    record_audit_event(
        event_type=AuditEventType.ENDPOINT_CREATED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="endpoint",
        resource_id=endpoint.id,
        resource_name=endpoint.name,
        details={
            "slug": endpoint.slug,
            "target_url": redact_url_query(endpoint.target_url),
            "provider": endpoint.provider,
        },
    )

    if response is not None:
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, private"
        )

    return _format_endpoint(endpoint, mask_secret=False)


@router.get("/endpoints", response_model=List[EndpointResponse])
async def list_endpoints(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=1_000_000),
    include_pem: bool = Query(True, description="Include PEM certificate strings in response"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List endpoints owned by the authenticated user with masked secrets.

    Args:
        limit: Maximum number of endpoints to return.
        offset: Number of endpoints to skip.
        user: Authenticated user.
        db: Async database session.

    Returns:
        List of endpoint responses ordered by creation time descending.
    """
    stmt = (
        select(Endpoint)
        .where(Endpoint.user_id == user.id)
        .options(selectinload(Endpoint.destinations))
        .order_by(Endpoint.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    res = await db.execute(stmt)
    endpoints = res.scalars().all()
    return [_format_endpoint(ep, mask_secret=True, include_pem=include_pem) for ep in endpoints]


@router.get("/endpoints/telemetry", response_model=EndpointsTelemetryResponse)
async def get_endpoints_telemetry(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read primary-target circuit and latency telemetry for all endpoints.

    Collapses the per-endpoint `/circuit` + `/latency` polling fan-out
    (2N requests per refresh) into one request. Only primary-target state is
    returned; destination detail stays on the per-endpoint routes.

    Args:
        user: Authenticated user.
        db: Async database session.

    Returns:
        Mapping of endpoint ID to primary-target circuit and latency state.
    """
    ep_res = await db.execute(select(Endpoint.id).where(Endpoint.user_id == user.id))
    ep_ids = [row[0] for row in ep_res.all()]

    telemetry: Dict[str, EndpointTelemetryEntry] = {}
    if ep_ids:
        cb_statuses = await asyncio.gather(
            *(circuit_breaker.get_status(f"ep_{ep_id}") for ep_id in ep_ids)
        )
        sla_statuses = await asyncio.gather(
            *(latency_sla.get_status_async(f"ep_{ep_id}") for ep_id in ep_ids)
        )
        for ep_id, cb_stats, sla_stats in zip(ep_ids, cb_statuses, sla_statuses):
            telemetry[ep_id] = EndpointTelemetryEntry(
                circuit={"primary_target": cb_stats},
                latency={"primary_target": sla_stats},
            )

    return EndpointsTelemetryResponse(endpoints=telemetry)


@router.get("/endpoints/{id_or_slug}/ingest-url")
async def get_endpoint_ingest_url(
    id_or_slug: str,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return only the unmasked ingest URL for an owned endpoint."""
    endpoint = await _get_owned_endpoint(db, user, id_or_slug)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    return {
        "endpoint_id": endpoint.id,
        "ingest_url": f"{settings.BASE_URL}/wh/{endpoint.secret_token}",
    }


@router.get("/endpoints/{id_or_slug}/latest-payload")
async def get_endpoint_latest_payload(
    id_or_slug: str,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the latest non-duplicate payload preview (capped at 256 KB) for transform testing."""
    endpoint = await _get_owned_endpoint(db, user, id_or_slug)
    stmt = (
        select(WebhookEvent.id, WebhookEvent.raw_payload)
        .where(
            WebhookEvent.endpoint_id == endpoint.id,
            WebhookEvent.is_duplicate.is_(False),
        )
        .order_by(desc(WebhookEvent.created_at))
        .limit(1)
    )
    row = (await db.execute(stmt)).first()
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    if row is None:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.no_non_duplicate_events",
        )
    from app.services.crypto import decrypt_payload, PayloadIntegrityError

    try:
        raw_bytes = decrypt_payload(row.raw_payload, purpose="webhook_payload")
    except PayloadIntegrityError:
        raw_bytes = b""
    max_bytes = 262144
    truncated = len(raw_bytes) > max_bytes
    text = raw_bytes[:max_bytes].decode("utf-8", errors="replace")
    return {
        "event_id": row.id,
        "payload_preview": text,
        "truncated": truncated,
    }


@router.get("/endpoints/{id_or_slug}", response_model=EndpointResponse)
async def get_endpoint(
    id_or_slug: str,
    reveal: bool = Query(False, description="Reveal secret token and provider secret"),
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return one endpoint by ID or slug for the authenticated user.

    Args:
        id_or_slug: Endpoint ID or slug.
        reveal: When True, return unmasked secrets and set no-store headers.
        response: Optional HTTP response for cache-control headers.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Endpoint response with masked or revealed secrets.

    Raises:
        HTTPException: If the endpoint does not exist for this user.
    """
    stmt = (
        select(Endpoint)
        .where(
            or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(Endpoint.destinations))
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    if response is not None:
        response.headers["Cache-Control"] = "no-store"

    return _format_endpoint(endpoint, mask_secret=not reveal)


@router.put("/endpoints/{id_or_slug}", response_model=EndpointResponse)
async def update_endpoint(
    id_or_slug: str,
    payload: EndpointUpdate,
    request: Request,
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update an existing endpoint and invalidate cached routing and TLS state.

    Args:
        id_or_slug: Endpoint ID or slug.
        payload: Partial endpoint update fields.
        request: Incoming HTTP request for client IP extraction.
        response: Optional HTTP response for cache-control headers.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Updated endpoint response with masked secrets.

    Raises:
        HTTPException: If the endpoint is missing, URL fails, or limits apply.
    """
    _require_verified_email(user)
    locale = _request_locale(request)
    update_data = payload.model_dump(exclude_unset=True)

    if "target_url" in update_data and update_data["target_url"] is not None:
        try:
            await resolve_and_validate_target_url(update_data["target_url"])
        except ValueError as exc:
            raise LocalizedHTTPException(
                status_code=400,
                error_code="errors.api.invalid_target_url",
                error_params={"reason": _translate_value_error(exc, locale)},
            )

    if update_data.get("egress_proxy_url"):
        try:
            await resolve_and_validate_proxy(update_data["egress_proxy_url"])
        except ValueError as exc:
            raise LocalizedHTTPException(
                status_code=400,
                error_code="errors.api.invalid_egress_proxy_url",
                error_params={"reason": _translate_value_error(exc, locale)},
            )

    stmt = (
        select(Endpoint)
        .where(
            or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(Endpoint.destinations))
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    old_slug = endpoint.slug
    old_secret = endpoint.secret_token

    secret_fields_changed = [
        field
        for field in (
            "signing_secret",
            "provider_secret",
            "custom_headers",
            "mtls_private_key",
            "egress_proxy_url",
        )
        if field in update_data
    ]

    # Lock the User row with FOR UPDATE before counting active endpoints on
    # reactivation so concurrent requests cannot exceed the free-plan limit.
    is_free = getattr(user, "plan", "free") == "free"
    if update_data.get("is_active") is True and not endpoint.is_active:
        locked_user = await _lock_user_for_plan_check(db, user.id)
        is_free = getattr(locked_user or user, "plan", "free") == "free"
        if is_free:
            ep_count_stmt = select(func.count(Endpoint.id)).where(
                Endpoint.user_id == user.id,
                Endpoint.is_active == True,
            )
            ep_count_res = await db.execute(ep_count_stmt)
            active_count = ep_count_res.scalar() or 0
            if active_count >= 3:
                raise LocalizedHTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    error_code="errors.api.free_active_endpoints_limit",
                )

    if is_free and "archive_cold_storage" in update_data:
        update_data["archive_cold_storage"] = False

    if "custom_headers" in update_data:
        custom_hdrs = update_data.pop("custom_headers")
        endpoint.set_custom_headers(custom_hdrs)
    if "transformation_rules" in update_data:
        rules = update_data.pop("transformation_rules")
        if rules:
            locked_user = await _lock_user_for_plan_check(db, user.id)
            is_free_for_transforms = getattr(locked_user or user, "plan", "free") == "free"
            if is_free_for_transforms:
                raise LocalizedHTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    error_code="errors.api.pro_transforms_required",
                )
        endpoint.set_transformation_rules(rules)
    if "mtls_private_key" in update_data:
        pk_val = update_data.pop("mtls_private_key")
        if pk_val:
            endpoint.mtls_private_key = pk_val
    if "egress_proxy_url" in update_data:
        proxy_val = update_data.pop("egress_proxy_url")
        if proxy_val:
            # DNS validation already ran above, before the plan-check lock.
            endpoint.egress_proxy_url = proxy_val
        else:
            endpoint.egress_proxy_url_encrypted = None

    for field, value in update_data.items():
        setattr(endpoint, field, value)

    await _validate_effective_mtls(
        bool(endpoint.mtls_enabled),
        endpoint.mtls_certificate_pem,
        endpoint.mtls_private_key,
        endpoint.mtls_ca_cert_pem,
        user_id=user.id,
        locale=locale,
    )

    await db.commit()
    await db.refresh(endpoint, ["destinations"])

    client_ip = get_client_ip(request)
    record_audit_event(
        event_type=AuditEventType.ENDPOINT_UPDATED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=client_ip,
        resource_type="endpoint",
        resource_id=endpoint.id,
        resource_name=endpoint.name,
        details={
            "slug": endpoint.slug,
            "target_url": redact_url_query(endpoint.target_url),
            "is_active": endpoint.is_active,
        },
    )

    # Record a dedicated audit event with changed field names only when secret
    # fields change; secret values are never written to audit logs.
    if secret_fields_changed:
        record_audit_event(
            event_type=AuditEventType.ENDPOINT_SECRETS_UPDATED,
            actor_user_id=user.id,
            actor_email=user.email,
            actor_ip=client_ip,
            resource_type="endpoint",
            resource_id=endpoint.id,
            resource_name=endpoint.name,
            details={
                "slug": endpoint.slug,
                "changed_fields": secret_fields_changed,
            },
        )

    invalidate_endpoint_cache(slug=old_slug, secret_token=old_secret)
    invalidate_endpoint_cache(slug=endpoint.slug, secret_token=endpoint.secret_token)
    mtls_manager.invalidate(f"ep_{endpoint.id}")

    if response is not None:
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, private"
        )

    return _format_endpoint(endpoint, mask_secret=True)


@router.delete("/endpoints/{id_or_slug}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_endpoint(
    id_or_slug: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete an endpoint and its events, attempts, and schema metadata.

    Args:
        id_or_slug: Endpoint ID or slug.
        request: Incoming HTTP request for client IP extraction.
        user: Authenticated user.
        db: Async database session.

    Returns:
        None on successful deletion.

    Raises:
        HTTPException: If the endpoint does not exist for this user.
    """
    stmt = select(Endpoint).where(
        or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
        Endpoint.user_id == user.id,
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    slug = endpoint.slug
    secret = endpoint.secret_token
    ep_id = endpoint.id

    dst_ids_res = await db.execute(
        select(EndpointDestination.id).where(EndpointDestination.endpoint_id == ep_id)
    )
    dst_ids = list(dst_ids_res.scalars().all())

    # Delete child events in bulk before deleting the endpoint so ORM cascades
    # do not load large payload histories into memory. Delivery attempts cascade
    # from the event foreign key.
    await db.execute(delete(WebhookEvent).where(WebhookEvent.endpoint_id == ep_id))
    # Delete schema rows explicitly because no ORM cascade exists and SQLite
    # test engines may not enforce foreign-key cascades.
    await db.execute(
        delete(PayloadSchemaField).where(PayloadSchemaField.endpoint_id == ep_id),
    )
    await db.execute(
        delete(PayloadSchemaDrift).where(PayloadSchemaDrift.endpoint_id == ep_id),
    )
    # Bulk delete destinations and the endpoint row. Database foreign keys
    # cascade the remaining owned rows; no ORM cascade load runs.
    await db.execute(
        delete(EndpointDestination).where(EndpointDestination.endpoint_id == ep_id),
    )
    await db.execute(delete(Endpoint).where(Endpoint.id == ep_id))
    await db.commit()

    record_audit_event(
        event_type=AuditEventType.ENDPOINT_DELETED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="endpoint",
        resource_id=ep_id,
        resource_name=endpoint.name,
        details={"slug": slug},
    )

    invalidate_endpoint_cache(slug=slug, secret_token=secret)
    await _disconnect_endpoint_tunnels(ep_id)
    mtls_manager.invalidate(f"ep_{ep_id}")
    await circuit_breaker.remove(f"ep_{ep_id}")
    await latency_sla.reset_async(f"ep_{ep_id}")
    for dst_id in dst_ids:
        mtls_manager.invalidate(f"dst_{dst_id}")
        await circuit_breaker.remove(f"dst_{dst_id}")
        await latency_sla.reset_async(f"dst_{dst_id}")
    await asyncio.to_thread(purge_endpoint_archives, ep_id, slug)

    return None


async def _get_owned_endpoint(
    db: AsyncSession,
    user: User,
    id_or_slug: str,
) -> Endpoint:
    """Read an endpoint owned by the user or raise HTTP 404.

    Args:
        db: Async database session.
        user: Authenticated user.
        id_or_slug: Endpoint ID or slug.

    Returns:
        Matching Endpoint ORM model instance.

    Raises:
        HTTPException: If no matching endpoint exists for this user.
    """
    stmt = select(Endpoint).where(
        or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
        Endpoint.user_id == user.id,
    )
    endpoint = await db.scalar(stmt)
    if endpoint is None:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )
    return endpoint


def _split_type_names(raw: Optional[str]) -> List[str]:
    """Split a comma-separated schema type string into a clean list.

    Args:
        raw: Comma-separated type string or None.

    Returns:
        List of non-empty stripped type names.
    """
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


_SCHEMA_CHANGE_TYPES = {
    "field_added",
    "field_removed",
    "field_readded",
    "type_changed",
}


@router.get("/endpoints/{id_or_slug}/schema", response_model=EndpointSchemaResponse)
async def get_endpoint_schema(
    id_or_slug: str,
    response: Response,
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    drifts_limit: Optional[int] = Query(None, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the stored payload schema baseline for one endpoint.

    Args:
        id_or_slug: Endpoint ID or slug.
        response: HTTP response for cache-control headers.
        limit: Maximum number of schema fields to return per page (1-500).
        offset: Number of schema fields to skip.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Endpoint schema summary and paginated field list.
    """
    endpoint = await _get_owned_endpoint(db, user, id_or_slug)
    agg_stmt = select(
        func.count(PayloadSchemaField.field_path),
        func.sum(case((PayloadSchemaField.is_active.is_(True), 1), else_=0)),
        func.max(PayloadSchemaField.last_seen),
    ).where(PayloadSchemaField.endpoint_id == endpoint.id)
    agg_row = (await db.execute(agg_stmt)).one()
    total_field_count = int(agg_row[0] or 0)
    active_field_count = int(agg_row[1] or 0)
    last_observed = agg_row[2]

    result = await db.execute(
        select(PayloadSchemaField)
        .where(PayloadSchemaField.endpoint_id == endpoint.id)
        .order_by(
            PayloadSchemaField.is_active.desc(),
            PayloadSchemaField.field_path.asc(),
        )
        .offset(offset)
        .limit(limit),
    )
    fields = list(result.scalars().all())
    recent_drifts = None
    if drifts_limit is not None:
        drift_stmt = (
            select(PayloadSchemaDrift)
            .where(PayloadSchemaDrift.endpoint_id == endpoint.id)
            .order_by(
                desc(PayloadSchemaDrift.detected_at),
                desc(PayloadSchemaDrift.id),
            )
            .limit(drifts_limit)
        )
        drift_rows = list((await db.execute(drift_stmt)).scalars().all())
        recent_drifts = [
            PayloadSchemaDriftResponse(
                id=drift.id,
                endpoint_id=drift.endpoint_id,
                event_id=drift.event_id,
                change_type=drift.change_type,
                field_path=drift.field_path,
                previous_types=_split_type_names(drift.previous_types),
                current_types=_split_type_names(drift.current_types),
                detected_at=drift.detected_at,
                notified_at=drift.notified_at,
            )
            for drift in drift_rows
        ]
    response.headers["Cache-Control"] = "no-store"
    return EndpointSchemaResponse(
        endpoint_id=endpoint.id,
        field_count=total_field_count,
        active_field_count=active_field_count,
        last_observed_at=last_observed,
        fields=[
            PayloadSchemaFieldResponse(
                path=field.field_path,
                types=_split_type_names(field.types),
                is_baseline=field.is_baseline,
                first_seen=field.first_seen,
                last_seen=field.last_seen,
                seen_count=field.seen_count,
                missing_streak=field.missing_streak,
                is_active=field.is_active,
            )
            for field in fields
        ],
        recent_drifts=recent_drifts,
    )


@router.get(
    "/endpoints/{id_or_slug}/schema/drifts",
    response_model=List[PayloadSchemaDriftResponse],
)
async def list_endpoint_schema_drifts(
    id_or_slug: str,
    response: Response,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1_000_000),
    change_type: Optional[str] = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return recent schema drift records for one endpoint, newest first.

    Args:
        id_or_slug: Endpoint ID or slug.
        response: HTTP response for cache-control headers.
        limit: Maximum number of drift records to return.
        offset: Number of drift records to skip.
        change_type: Optional drift change type filter.
        user: Authenticated user.
        db: Async database session.

    Returns:
        List of schema drift response records.

    Raises:
        HTTPException: If change_type is not a recognized drift type.
    """
    endpoint = await _get_owned_endpoint(db, user, id_or_slug)
    if change_type is not None and change_type not in _SCHEMA_CHANGE_TYPES:
        raise LocalizedHTTPException(
            status_code=400,
            error_code="errors.api.unknown_change_type",
        )
    stmt = select(PayloadSchemaDrift).where(
        PayloadSchemaDrift.endpoint_id == endpoint.id,
    )
    if change_type is not None:
        stmt = stmt.where(PayloadSchemaDrift.change_type == change_type)
    stmt = (
        stmt.order_by(
            desc(PayloadSchemaDrift.detected_at),
            desc(PayloadSchemaDrift.id),
        )
        .offset(offset)
        .limit(limit)
    )
    result = await db.execute(stmt)
    drifts = list(result.scalars().all())
    response.headers["Cache-Control"] = "no-store"
    return [
        PayloadSchemaDriftResponse(
            id=drift.id,
            endpoint_id=drift.endpoint_id,
            event_id=drift.event_id,
            change_type=drift.change_type,
            field_path=drift.field_path,
            previous_types=_split_type_names(drift.previous_types),
            current_types=_split_type_names(drift.current_types),
            detected_at=drift.detected_at,
            notified_at=drift.notified_at,
        )
        for drift in drifts
    ]


@router.post(
    "/endpoints/{id_or_slug}/schema/reset",
    response_model=SchemaResetResponse,
)
async def reset_endpoint_schema(
    id_or_slug: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete the endpoint schema baseline while keeping the drift history.

    Args:
        id_or_slug: Endpoint ID or slug.
        request: Incoming HTTP request for client IP extraction.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Count of deleted baseline fields and status message.
    """
    endpoint = await _get_owned_endpoint(db, user, id_or_slug)
    # Serialize against the schema worker, which claims events under the
    # endpoint row lock, so a concurrent reset and analysis cannot interleave.
    await db.execute(
        select(Endpoint.id).where(Endpoint.id == endpoint.id).with_for_update()
    )
    result = await db.execute(
        delete(PayloadSchemaField).where(
            PayloadSchemaField.endpoint_id == endpoint.id,
        ),
    )
    await db.commit()
    deleted = max(0, getattr(result, "rowcount", 0) or 0)
    record_audit_event(
        event_type=AuditEventType.SCHEMA_BASELINE_RESET,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="endpoint",
        resource_id=endpoint.id,
        resource_name=endpoint.name,
        details={"deleted_fields": deleted},
    )
    locale = _request_locale(request)
    return SchemaResetResponse(
        deleted_fields=deleted,
        message=t(locale, "errors.api.schema_baseline_reset"),
    )


@router.get("/endpoints/{id_or_slug}/circuit", response_model=EndpointCircuitResponse)
async def get_endpoint_circuit(
    id_or_slug: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read circuit breaker state for an endpoint and its destinations.

    Args:
        id_or_slug: Endpoint ID or slug.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Circuit breaker status for the primary target and all destinations.

    Raises:
        HTTPException: If the endpoint does not exist for this user.
    """
    stmt = (
        select(Endpoint)
        .where(
            or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(Endpoint.destinations))
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    primary_key = f"ep_{endpoint.id}"
    ep_status = await circuit_breaker.get_status(primary_key)
    primary_cb = CircuitBreakerStatus(
        key=primary_key,
        target_name=endpoint.name,
        target_url=endpoint.target_url,
        state=ep_status["state"],
        failure_count=ep_status["failure_count"],
        failure_threshold=ep_status["failure_threshold"],
        success_count=ep_status["success_count"],
        success_threshold=ep_status["success_threshold"],
        cooldown_remaining_sec=ep_status["cooldown_remaining_sec"],
        is_active=endpoint.is_active,
        flap_count=ep_status.get("flap_count", 0),
        is_flapping=ep_status.get("is_flapping", False),
    )

    dests = list(endpoint.destinations)
    dst_statuses = (
        await asyncio.gather(*(circuit_breaker.get_status(f"dst_{dst.id}") for dst in dests))
        if dests
        else []
    )
    destinations_cb = []
    for dst, dst_status in zip(dests, dst_statuses):
        dst_key = f"dst_{dst.id}"
        destinations_cb.append(
            CircuitBreakerStatus(
                key=dst_key,
                target_name=dst.name,
                target_url=dst.target_url,
                state=dst_status["state"],
                failure_count=dst_status["failure_count"],
                failure_threshold=dst_status["failure_threshold"],
                success_count=dst_status["success_count"],
                success_threshold=dst_status["success_threshold"],
                cooldown_remaining_sec=dst_status["cooldown_remaining_sec"],
                is_active=dst.is_active,
                flap_count=dst_status.get("flap_count", 0),
                is_flapping=dst_status.get("is_flapping", False),
            ),
        )

    return EndpointCircuitResponse(
        endpoint_id=endpoint.id,
        slug=endpoint.slug,
        primary_target=primary_cb,
        destinations=destinations_cb,
    )


@router.get("/endpoints/{id_or_slug}/latency", response_model=EndpointLatencyResponse)
async def get_endpoint_latency(
    id_or_slug: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read rolling latency SLA metrics for an endpoint and its destinations.

    Metrics cover deliveries executed by this process. Targets with no recorded
    samples return `insufficient_data`.

    Args:
        id_or_slug: Endpoint ID or slug.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Latency SLA metrics for the primary target and all destinations.

    Raises:
        HTTPException: If the endpoint does not exist for this user.
    """
    stmt = (
        select(Endpoint)
        .where(
            or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(Endpoint.destinations))
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    primary_key = f"ep_{endpoint.id}"
    primary_stats = await latency_sla.get_status_async(primary_key)
    primary_sla = LatencySlaStatus(
        target_name=endpoint.name,
        target_url=endpoint.target_url,
        **primary_stats,
    )

    dests = list(endpoint.destinations)
    dst_stats_list = (
        await asyncio.gather(*(latency_sla.get_status_async(f"dst_{dst.id}") for dst in dests))
        if dests
        else []
    )
    destinations_sla = []
    for dst, dst_stats in zip(dests, dst_stats_list):
        destinations_sla.append(
            LatencySlaStatus(
                target_name=dst.name,
                target_url=dst.target_url,
                **dst_stats,
            ),
        )

    return EndpointLatencyResponse(
        endpoint_id=endpoint.id,
        slug=endpoint.slug,
        sla_enabled=settings.LATENCY_SLA_ENABLED,
        primary_target=primary_sla,
        destinations=destinations_sla,
    )


@router.post(
    "/endpoints/{id_or_slug}/circuit/reset",
    response_model=CircuitResetResponse,
)
async def reset_endpoint_circuit(
    id_or_slug: str,
    request: Request,
    destination_id: Optional[str] = Query(
        None,
        description="Optional fan-out destination ID to reset",
    ),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Reset the circuit breaker for an endpoint or destination to CLOSED.

    Args:
        id_or_slug: Endpoint ID or slug.
        request: Incoming HTTP request for locale resolution.
        destination_id: Optional destination ID to reset instead of the primary target.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Circuit reset confirmation with the updated CLOSED state.

    Raises:
        LocalizedHTTPException: If the endpoint or destination does not exist.
    """
    locale = _request_locale(request)
    stmt = (
        select(Endpoint)
        .where(
            or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(Endpoint.destinations))
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    if destination_id:
        target_dst = next(
            (d for d in endpoint.destinations if d.id == destination_id),
            None,
        )
        if not target_dst:
            raise LocalizedHTTPException(
                status_code=404,
                error_code="errors.api.destination_not_on_endpoint",
            )
        reset_key = f"dst_{target_dst.id}"
        reset_message = t(
            locale,
            "errors.api.circuit_reset_destination",
            name=target_dst.name,
        )
    else:
        reset_key = f"ep_{endpoint.id}"
        reset_message = t(
            locale,
            "errors.api.circuit_reset_endpoint",
            name=endpoint.name,
        )

    await circuit_breaker.reset(reset_key)
    return CircuitResetResponse(
        success=True,
        message=reset_message,
        key=reset_key,
        state=CircuitState.CLOSED.value,
    )


@router.post(
    "/endpoints/{id_or_slug}/rotate-signing-secret",
    response_model=EndpointResponse,
)
async def rotate_endpoint_signing_secret(
    id_or_slug: str,
    request: Request,
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new outbound HMAC signing secret for an endpoint.

    Args:
        id_or_slug: Endpoint ID or slug.
        request: Incoming HTTP request for client IP extraction.
        response: Optional HTTP response for cache-control headers.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Endpoint response with the new signing secret unmasked one time.

    Raises:
        HTTPException: If the endpoint does not exist for this user.
    """
    stmt = (
        select(Endpoint)
        .where(
            or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(Endpoint.destinations))
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    endpoint.signing_secret = uuid.uuid4().hex
    await db.commit()
    await db.refresh(endpoint, ["destinations"])

    record_audit_event(
        event_type=AuditEventType.SIGNING_SECRET_ROTATED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="endpoint",
        resource_id=endpoint.id,
        resource_name=endpoint.name,
        details={"slug": endpoint.slug},
    )

    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    # Return the new signing secret unmasked one time while keeping the ingest
    # token and all other stored secrets masked.
    return _format_endpoint(endpoint, mask_secret=True, mask_signing_secret=False)


@router.get(
    "/endpoints/{endpoint_id}/destinations",
    response_model=List[DestinationResponse],
)
async def list_destinations(
    endpoint_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List secondary fan-out destinations for an endpoint.

    Args:
        endpoint_id: Endpoint ID or slug.
        user: Authenticated user.
        db: Async database session.

    Returns:
        List of destination responses with masked secrets.

    Raises:
        HTTPException: If the endpoint does not exist for this user.
    """
    stmt = (
        select(Endpoint)
        .where(
            or_(Endpoint.id == endpoint_id, Endpoint.slug == endpoint_id),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(Endpoint.destinations))
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    return [_format_destination(d, mask_secret=True) for d in endpoint.destinations]


@router.post(
    "/endpoints/{endpoint_id}/destinations",
    response_model=DestinationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_destination(
    endpoint_id: str,
    payload: DestinationCreate,
    request: Request,
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a secondary fan-out destination for an endpoint.

    Args:
        endpoint_id: Endpoint ID or slug.
        payload: Destination creation parameters.
        request: Incoming HTTP request for client IP extraction.
        response: Optional HTTP response for cache-control headers.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Created destination response with unmasked headers.

    Raises:
        HTTPException: If the endpoint is missing, URL check fails, or limits apply.
    """
    _require_verified_email(user)
    locale = _request_locale(request)

    # Verify target URL via async DNS resolution before opening a DB transaction.
    try:
        await resolve_and_validate_target_url(payload.target_url)
    except ValueError as exc:
        raise LocalizedHTTPException(
            status_code=400,
            error_code="errors.api.invalid_destination_target_url",
            error_params={"reason": _translate_value_error(exc, locale)},
        )

    stmt = select(Endpoint).where(
        or_(Endpoint.id == endpoint_id, Endpoint.slug == endpoint_id),
        Endpoint.user_id == user.id,
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.endpoint_not_found",
        )

    # Lock the User row with FOR UPDATE so concurrent requests cannot exceed
    # per-plan fan-out destination limits.
    locked_user = await _lock_user_for_plan_check(db, user.id)
    is_free = getattr(locked_user or user, "plan", "free") == "free"
    if is_free:
        total_dest_stmt = select(func.count(EndpointDestination.id)).where(
            EndpointDestination.endpoint_id == endpoint.id,
        )
        total_dest_res = await db.execute(total_dest_stmt)
        total_dest_count = total_dest_res.scalar() or 0
        if total_dest_count >= 3:
            raise LocalizedHTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                error_code="errors.api.free_total_destinations_limit",
            )

    if payload.is_active:
        max_destinations = 1 if is_free else 10
        dest_count_stmt = select(func.count(EndpointDestination.id)).where(
            EndpointDestination.endpoint_id == endpoint.id,
            EndpointDestination.is_active.is_(True),
        )
        dest_count_res = await db.execute(dest_count_stmt)
        current_dest_count = dest_count_res.scalar() or 0
        if current_dest_count >= max_destinations:
            if is_free:
                raise LocalizedHTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    error_code="errors.api.free_active_destinations_limit",
                )
            else:
                raise LocalizedHTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    error_code="errors.api.max_active_destinations_limit",
                )

    if is_free and payload.transformation_rules:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.pro_transforms_required",
        )

    await _validate_effective_mtls(
        bool(payload.mtls_enabled),
        payload.mtls_certificate_pem,
        payload.mtls_private_key,
        payload.mtls_ca_cert_pem,
        user_id=user.id,
        locale=locale,
    )

    dest = EndpointDestination(
        endpoint_id=endpoint.id,
        name=payload.name,
        target_url=payload.target_url,
        is_active=payload.is_active,
        mtls_enabled=payload.mtls_enabled,
        mtls_certificate_pem=payload.mtls_certificate_pem,
        mtls_ca_cert_pem=payload.mtls_ca_cert_pem,
    )
    if payload.mtls_private_key:
        dest.mtls_private_key = payload.mtls_private_key
    if payload.custom_headers:
        dest.set_custom_headers(payload.custom_headers)
    if payload.transformation_rules:
        dest.set_transformation_rules(payload.transformation_rules)

    db.add(dest)
    await db.commit()
    await db.refresh(dest)

    record_audit_event(
        event_type=AuditEventType.DESTINATION_CREATED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="destination",
        resource_id=dest.id,
        resource_name=dest.name,
        details={
            "endpoint_id": endpoint.id,
            "endpoint_slug": endpoint.slug,
            "target_url": redact_url_query(dest.target_url),
        },
    )

    # Clear the in-memory endpoint cache so inbound requests see the new route.
    invalidate_endpoint_cache(endpoint.slug, endpoint.secret_token)

    if response is not None:
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, private"
        )

    return _format_destination(dest, mask_secret=False)


@router.put(
    "/endpoints/{endpoint_id}/destinations/{destination_id}",
    response_model=DestinationResponse,
)
async def update_destination(
    endpoint_id: str,
    destination_id: str,
    payload: DestinationUpdate,
    request: Request,
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update a secondary fan-out destination for an endpoint.

    Args:
        endpoint_id: Endpoint ID or slug.
        destination_id: Destination ID.
        payload: Destination update fields.
        request: Incoming HTTP request for client IP extraction.
        response: Optional HTTP response for cache-control headers.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Updated destination response with masked secrets.

    Raises:
        HTTPException: If the destination is missing, URL fails, or limits apply.
    """
    _require_verified_email(user)
    locale = _request_locale(request)

    if payload.target_url is not None:
        try:
            await resolve_and_validate_target_url(payload.target_url)
        except ValueError as exc:
            raise LocalizedHTTPException(
                status_code=400,
                error_code="errors.api.invalid_destination_target_url",
                error_params={"reason": _translate_value_error(exc, locale)},
            )

    stmt = (
        select(EndpointDestination)
        .join(Endpoint, EndpointDestination.endpoint_id == Endpoint.id)
        .where(
            EndpointDestination.id == destination_id,
            or_(Endpoint.id == endpoint_id, Endpoint.slug == endpoint_id),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(EndpointDestination.endpoint))
    )
    res = await db.execute(stmt)
    dest = res.scalar_one_or_none()
    if not dest:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.destination_not_found",
        )

    if payload.target_url is not None:
        dest.target_url = payload.target_url

    if payload.name is not None:
        dest.name = payload.name
    if payload.is_active is not None:
        if payload.is_active is True and not dest.is_active:
            locked_user = await _lock_user_for_plan_check(db, user.id)
            is_free = getattr(locked_user or user, "plan", "free") == "free"
            max_destinations = 1 if is_free else 10
            dest_count_stmt = select(func.count(EndpointDestination.id)).where(
                EndpointDestination.endpoint_id == dest.endpoint_id,
                EndpointDestination.is_active.is_(True),
            )
            dest_count_res = await db.execute(dest_count_stmt)
            current_dest_count = dest_count_res.scalar() or 0
            if current_dest_count >= max_destinations:
                if is_free:
                    raise LocalizedHTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        error_code="errors.api.free_active_destinations_limit",
                    )
                else:
                    raise LocalizedHTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        error_code="errors.api.max_active_destinations_limit",
                    )
        dest.is_active = payload.is_active
    if payload.custom_headers is not None:
        dest.set_custom_headers(payload.custom_headers)
    if payload.transformation_rules:
        locked_user = await _lock_user_for_plan_check(db, user.id)
        is_free_for_transforms = getattr(locked_user or user, "plan", "free") == "free"
        if is_free_for_transforms:
            raise LocalizedHTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                error_code="errors.api.pro_transforms_required",
            )
    if payload.transformation_rules is not None:
        dest.set_transformation_rules(payload.transformation_rules)
    if payload.mtls_enabled is not None:
        dest.mtls_enabled = payload.mtls_enabled
    if payload.mtls_certificate_pem is not None:
        dest.mtls_certificate_pem = payload.mtls_certificate_pem
    if payload.mtls_private_key is not None:
        dest.mtls_private_key = payload.mtls_private_key
    if payload.mtls_ca_cert_pem is not None:
        dest.mtls_ca_cert_pem = payload.mtls_ca_cert_pem

    await _validate_effective_mtls(
        bool(dest.mtls_enabled),
        dest.mtls_certificate_pem,
        dest.mtls_private_key,
        dest.mtls_ca_cert_pem,
        user_id=user.id,
        locale=locale,
    )

    dest.updated_at = utcnow()
    await db.commit()
    await db.refresh(dest)

    record_audit_event(
        event_type=AuditEventType.DESTINATION_UPDATED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="destination",
        resource_id=dest.id,
        resource_name=dest.name,
        details={
            "endpoint_id": dest.endpoint_id,
            "target_url": redact_url_query(dest.target_url),
            "is_active": dest.is_active,
        },
    )

    invalidate_endpoint_cache(dest.endpoint.slug, dest.endpoint.secret_token)
    mtls_manager.invalidate(f"dst_{dest.id}")

    if response is not None:
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, private"
        )

    return _format_destination(dest, mask_secret=True)


@router.delete(
    "/endpoints/{endpoint_id}/destinations/{destination_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_destination(
    endpoint_id: str,
    destination_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a secondary fan-out destination from an endpoint.

    Args:
        endpoint_id: Endpoint ID or slug.
        destination_id: Destination ID.
        request: Incoming HTTP request for client IP extraction.
        user: Authenticated user.
        db: Async database session.

    Returns:
        None on successful deletion.

    Raises:
        HTTPException: If the destination does not exist for this user.
    """
    stmt = (
        select(EndpointDestination)
        .join(Endpoint, EndpointDestination.endpoint_id == Endpoint.id)
        .where(
            EndpointDestination.id == destination_id,
            or_(Endpoint.id == endpoint_id, Endpoint.slug == endpoint_id),
            Endpoint.user_id == user.id,
        )
        .options(selectinload(EndpointDestination.endpoint))
    )
    res = await db.execute(stmt)
    dest = res.scalar_one_or_none()
    if not dest:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.destination_not_found",
        )

    slug = dest.endpoint.slug
    token = dest.endpoint.secret_token
    dst_id = dest.id
    dst_name = dest.name
    ep_id = dest.endpoint_id

    await db.delete(dest)
    await db.commit()

    record_audit_event(
        event_type=AuditEventType.DESTINATION_DELETED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="destination",
        resource_id=dst_id,
        resource_name=dst_name,
        details={"endpoint_id": ep_id, "endpoint_slug": slug},
    )

    invalidate_endpoint_cache(slug, token)
    mtls_manager.invalidate(f"dst_{dst_id}")
    await circuit_breaker.remove(f"dst_{dst_id}")
    await latency_sla.reset_async(f"dst_{dst_id}")
    return None


@router.get("/events", response_model=List[EventResponse])
async def list_events(
    endpoint_id: Optional[str] = None,
    status: Optional[EventStatus] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=1_000_000),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List webhook events owned by the user with optional filters.

    Args:
        endpoint_id: Optional endpoint ID filter.
        status: Optional event status filter.
        limit: Maximum number of events to return.
        offset: Number of events to skip.
        user: Authenticated user.
        db: Async database session.

    Returns:
        List of webhook event responses ordered by creation time descending.
    """
    user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)
    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.endpoint_id.in_(user_ep_subquery))
        .options(
            selectinload(WebhookEvent.endpoint),
            # Skip the payload and query-param BLOBs/JSON in list responses;
            # `EventResponse` reads only scalar columns plus `provider` and
            # `event_type`, both safe without them.
            defer(WebhookEvent.raw_payload),
            defer(WebhookEvent.query_params),
        )
        .order_by(WebhookEvent.created_at.desc())
    )

    if endpoint_id:
        stmt = stmt.where(WebhookEvent.endpoint_id == endpoint_id)
    if status:
        stmt = stmt.where(WebhookEvent.status == status)

    stmt = stmt.offset(offset).limit(limit)
    res = await db.execute(stmt)
    events = res.scalars().all()
    return events


@router.get("/events/{event_id}", response_model=EventDetailResponse)
async def get_event_detail(
    event_id: str,
    response: Response,
    preview_bytes: Optional[int] = Query(
        None,
        ge=1024,
        le=1048576,
        description="Truncate payload_preview to this many UTF-8 bytes.",
    ),
    include_attempt_bodies: bool = Query(
        True,
        description="Set false to omit delivery attempt response bodies.",
    ),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Read full details and delivery attempts for one webhook event.

    Args:
        event_id: Webhook event ID.
        response: HTTP response for cache-control headers.
        preview_bytes: Optional cap on the decrypted payload preview. When
            set and the payload is larger, `payload_truncated` is true and
            `payload_total_bytes` reports the full size.
        include_attempt_bodies: When false, attempt `response_body` fields
            are omitted (the drawer never renders them).
        user: Authenticated user.
        db: Async database session.

    Returns:
        Detailed webhook event response including headers, payload, and attempts.

    Raises:
        HTTPException: If the event does not exist for this user.
    """
    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(
            selectinload(WebhookEvent.attempts),
            selectinload(WebhookEvent.endpoint),
        )
    )
    res = await db.execute(stmt)
    event = res.scalar_one_or_none()
    if not event or not event.endpoint or event.endpoint.user_id != user.id:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.event_not_found",
        )

    response.headers["Cache-Control"] = "no-store"

    # One decrypt via the model property; truncate on UTF-8 bytes so the
    # reported sizes match the wire payload, not the character count.
    payload_text = event.payload_text
    payload_raw = payload_text.encode("utf-8")
    preview = payload_text
    truncated = False
    if preview_bytes is not None and len(payload_raw) > preview_bytes:
        preview = payload_raw[:preview_bytes].decode("utf-8", errors="ignore")
        truncated = True

    attempts = [DeliveryAttemptResponse.model_validate(a) for a in event.attempts]
    if not include_attempt_bodies:
        attempts = [a.model_copy(update={"response_body": None}) for a in attempts]

    return EventDetailResponse(
        id=event.id,
        endpoint_id=event.endpoint_id,
        destination_id=event.destination_id,
        destination_name=event.destination_name,
        parent_event_id=event.parent_event_id,
        http_method=event.http_method,
        content_type=event.content_type,
        status=event.status,
        attempts_count=event.attempts_count,
        next_retry_at=event.next_retry_at,
        last_error=event.last_error,
        last_status_code=event.last_status_code,
        manual_replay_count=event.manual_replay_count,
        idempotency_key=getattr(event, "idempotency_key", None),
        is_duplicate=bool(getattr(event, "is_duplicate", False)),
        provider=event.provider,
        event_type=event.event_type,
        created_at=event.created_at,
        updated_at=event.updated_at,
        headers=event.headers or {},
        query_params=event.query_params or {},
        payload_preview=preview,
        payload_truncated=truncated,
        payload_total_bytes=len(payload_raw),
        attempts=attempts,
    )


replay_limiter = TokenBucketLimiter(idle_ttl_seconds=300.0, prefix="limiter:replay")


@router.post("/events/{event_id}/replay", response_model=ReplayResponse)
async def replay_single_event(
    event_id: str,
    request: Request,
    force: bool = False,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Atomically claim and queue one webhook event for immediate delivery.

    Args:
        event_id: Webhook event ID to replay.
        request: Incoming HTTP request for locale resolution.
        force: When True, allow replaying an already delivered event.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Replay status response indicating replaying or in_flight.

    Raises:
        LocalizedHTTPException: If rate-limited, missing, duplicate, or already delivered.
    """
    _require_verified_email(user)
    locale = _request_locale(request)
    allowed, retry_after = await replay_limiter.acquire(
        f"user_replay:{user.id}",
        rate_per_minute=60,
        burst=15,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="errors.api.replay_rate_limited",
            error_params={"seconds": wait_sec},
            headers={"Retry-After": str(wait_sec)},
        )

    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(selectinload(WebhookEvent.endpoint))
    )
    res = await db.execute(stmt)
    event = res.scalar_one_or_none()
    if not event or not event.endpoint or event.endpoint.user_id != user.id:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.event_not_found",
        )

    # Reject duplicate stubs because they store an empty payload; callers
    # must replay the original event identified by the idempotency key.
    if getattr(event, "is_duplicate", False):
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            error_code="errors.api.replay_duplicate_blocked",
        )

    if event.status == EventStatus.DELIVERED and not force:
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            error_code="errors.api.replay_already_delivered",
        )

    # Set a short REPLAY_ENQUEUE_GUARD_SEC lease so the queue consumer can
    # claim the event while the sweeper waits; a concurrent click sees a
    # future next_retry_at and returns in_flight.
    claim_now = utcnow()
    enqueue_lease = claim_now + timedelta(seconds=settings.REPLAY_ENQUEUE_GUARD_SEC)
    claimable_states = [
        EventStatus.DEAD_LETTER,
        EventStatus.MANUALLY_RESOLVED,
        EventStatus.FILTERED,
    ]
    if force:
        claimable_states.append(EventStatus.DELIVERED)

    claim_stmt = (
        update(WebhookEvent)
        .where(
            WebhookEvent.id == event_id,
            # Bind the partition key so PostgreSQL prunes to one partition.
            WebhookEvent.created_at == event.created_at,
            or_(
                WebhookEvent.status.in_(claimable_states),
                and_(
                    WebhookEvent.status.in_(
                        [EventStatus.PENDING, EventStatus.RETRYING],
                    ),
                    or_(
                        WebhookEvent.next_retry_at.is_(None),
                        WebhookEvent.next_retry_at <= claim_now,
                    ),
                ),
            ),
        )
        .values(
            status=EventStatus.PENDING,
            next_retry_at=enqueue_lease,
            manual_replay_count=WebhookEvent.manual_replay_count + 1,
            last_replayed_at=utcnow(),
        )
        .execution_options(synchronize_session=False)
    )
    claim_res = await db.execute(claim_stmt)
    await db.commit()

    if claim_res.rowcount == 0:
        return ReplayResponse(
            event_id=event.id,
            status="in_flight",
            message=t(locale, "errors.api.replay_in_flight", event_id=event.id),
        )

    # Queue the event for immediate delivery through the broker.
    broker = get_queue_broker()
    await broker.enqueue_dispatch(event.id, is_manual_replay=True)

    return ReplayResponse(
        event_id=event.id,
        status="replaying",
        message=t(locale, "errors.api.replay_queued", event_id=event.id),
    )


@router.post("/events/batch-replay", response_model=BatchReplayResponse)
async def batch_replay_events(
    payload: BatchReplayRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Claim and queue dead-letter events with paced rate scheduling.

    Args:
        payload: Batch replay filter, limit, and pacing parameters.
        request: Incoming HTTP request for locale resolution.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Summary of queued events, scheduling window, and effective rate.

    Raises:
        LocalizedHTTPException: If rate-limited, status is not dead_letter, or endpoint missing.
    """
    _require_verified_email(user)
    locale = _request_locale(request)
    allowed, retry_after = await replay_limiter.acquire(
        f"user_batch_replay:{user.id}",
        rate_per_minute=10,
        burst=2,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="errors.api.batch_replay_rate_limited",
            error_params={"seconds": wait_sec},
            headers={"Retry-After": str(wait_sec)},
        )

    target_status = payload.status or EventStatus.DEAD_LETTER
    if target_status != EventStatus.DEAD_LETTER:
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.api.batch_replay_dead_letter_only",
        )

    target_endpoint: Optional[Endpoint] = None
    if payload.endpoint_id:
        ep_stmt = select(Endpoint).where(
            Endpoint.id == payload.endpoint_id,
            Endpoint.user_id == user.id,
        )
        ep_res = await db.execute(ep_stmt)
        target_endpoint = ep_res.scalar_one_or_none()
        if not target_endpoint:
            raise LocalizedHTTPException(
                status_code=404,
                error_code="errors.api.endpoint_not_found",
            )

    user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)
    stmt = select(WebhookEvent.id, WebhookEvent.created_at).where(
        WebhookEvent.status == target_status,
        WebhookEvent.endpoint_id.in_(user_ep_subquery),
        WebhookEvent.is_duplicate.is_(False),
    )

    if payload.endpoint_id:
        stmt = stmt.where(WebhookEvent.endpoint_id == payload.endpoint_id)

    if payload.destination_id:
        stmt = stmt.where(WebhookEvent.destination_id == payload.destination_id)

    if payload.from_date:
        stmt = stmt.where(WebhookEvent.created_at >= payload.from_date)

    if payload.to_date:
        stmt = stmt.where(WebhookEvent.created_at <= payload.to_date)

    safe_limit = min(payload.limit, getattr(settings, "BATCH_REPLAY_MAX_LIMIT", 1000))
    stmt = stmt.order_by(WebhookEvent.created_at.asc()).limit(safe_limit)

    res = await db.execute(stmt)
    candidates = list(res.all())

    if not candidates:
        return BatchReplayResponse(
            replayed_count=0,
            message=t(
                locale,
                "errors.api.batch_replay_none_found",
                status=target_status.value,
            ),
            scheduled_window_sec=0.0,
            rate_per_sec=0.0,
        )

    max_rate = getattr(settings, "BATCH_REPLAY_MAX_RATE_PER_SEC", 50.0)
    default_rate = getattr(settings, "BATCH_REPLAY_DEFAULT_RATE_PER_SEC", 5.0)

    if payload.rate_limit_per_second is not None:
        effective_rate = min(max(payload.rate_limit_per_second, 0.1), max_rate)
    elif target_endpoint is not None:
        ep_rpm = getattr(target_endpoint, "rate_limit_per_minute", 60) or 60
        effective_rate = min(ep_rpm / 60.0, default_rate)
    else:
        effective_rate = default_rate

    effective_rate = max(effective_rate, 0.1)
    interval_sec = 1.0 / effective_rate
    claim_now = utcnow()

    claimed_events: List[tuple[str, float]] = []

    # Space scheduled timestamps by interval_sec so the broker sends replayed
    # events at effective_rate without overwhelming the target. Claim in
    # chunks with one CASE update per chunk instead of one UPDATE per event.
    chunk_size = 100
    for chunk_start in range(0, len(candidates), chunk_size):
        chunk = candidates[chunk_start : chunk_start + chunk_size]
        schedule_by_id: dict[str, datetime] = {}
        for offset, candidate in enumerate(chunk):
            index = chunk_start + offset
            eid = candidate[0]
            schedule_by_id[eid] = claim_now + timedelta(seconds=index * interval_sec)

        next_retry_expr = case(
            *[
                (WebhookEvent.id == eid, scheduled_at)
                for eid, scheduled_at in schedule_by_id.items()
            ],
            else_=WebhookEvent.next_retry_at,
        )
        claim_stmt = (
            update(WebhookEvent)
            .where(
                # Composite key match: exact row plus the partition key so
                # PostgreSQL prunes partitions during the update.
                tuple_(WebhookEvent.id, WebhookEvent.created_at).in_(
                    [(eid, cand[1]) for cand, eid in zip(chunk, schedule_by_id)]
                ),
                WebhookEvent.status == EventStatus.DEAD_LETTER,
            )
            .values(
                status=EventStatus.PENDING,
                next_retry_at=next_retry_expr,
                manual_replay_count=WebhookEvent.manual_replay_count + 1,
                last_replayed_at=utcnow(),
            )
            .returning(WebhookEvent.id)
            .execution_options(synchronize_session=False)
        )
        claim_res = await db.execute(claim_stmt)
        claimed_ids = set(claim_res.scalars().all())
        await db.commit()

        for eid, scheduled_at in schedule_by_id.items():
            if eid in claimed_ids:
                claimed_events.append((eid, scheduled_at.timestamp()))

    # Queue each claimed event at its paced timestamp.
    broker = get_queue_broker()
    await broker.enqueue_scheduled_batch(
        claimed_events,
        is_manual_replay=True,
    )

    replayed_count = len(claimed_events)
    scheduled_window_sec = (
        round((replayed_count - 1) * interval_sec, 2) if replayed_count > 1 else 0.0
    )

    record_batch_replay(replayed_count)

    rate_display = format_number(effective_rate, locale, max_dec=1, min_dec=1)
    return BatchReplayResponse(
        replayed_count=replayed_count,
        message=tn(
            locale,
            "errors.api.batch_replay_queued",
            replayed_count,
            rate=rate_display,
        ),
        scheduled_window_sec=scheduled_window_sec,
        rate_per_sec=round(effective_rate, 2),
    )


@router.post("/retention/sweep", response_model=RetentionSweepResponse)
async def trigger_retention_sweep(
    request: Request,
    dry_run: bool = False,
    endpoint_id: Optional[str] = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Run a retention sweep for the authenticated user endpoints.

    Args:
        request: Incoming HTTP request for locale resolution.
        dry_run: When True, count expired events without deleting or archiving.
        endpoint_id: Optional endpoint ID to limit the sweep scope.
        user: Authenticated user.
        db: Async database session.

    Returns:
        Retention sweep summary with scanned, deleted, and archived counts.

    Raises:
        LocalizedHTTPException: If rate-limited or the endpoint does not exist.
    """
    locale = _request_locale(request)
    allowed, retry_after = await limiter.acquire(
        f"retention_sweep:{user.id}",
        rate_per_minute=5,
        burst=2,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="errors.api.retention_sweep_rate_limited",
            error_params={"seconds": wait_sec},
            headers={"Retry-After": str(wait_sec)},
        )

    if endpoint_id:
        ep = await db.scalar(
            select(Endpoint).where(
                Endpoint.id == endpoint_id,
                Endpoint.user_id == user.id,
            ),
        )
        if not ep:
            raise LocalizedHTTPException(
                status_code=404,
                error_code="errors.api.endpoint_not_found",
            )

    summary = await execute_retention_sweep(
        session=db,
        dry_run=dry_run,
        endpoint_id=endpoint_id,
        user_id=user.id,
    )

    sweep_key = (
        "errors.api.retention_sweep_simulated"
        if dry_run
        else "errors.api.retention_sweep_executed"
    )
    message = tn(
        locale,
        sweep_key,
        summary.total_scanned,
        deleted=summary.total_deleted,
        archived=summary.total_archived,
    )

    safe_archive_files = [os.path.basename(f) for f in summary.archive_files]

    return RetentionSweepResponse(
        total_scanned=summary.total_scanned,
        total_deleted=summary.total_deleted,
        total_archived=summary.total_archived,
        archive_files=safe_archive_files,
        elapsed_ms=summary.elapsed_ms,
        dry_run=summary.dry_run,
        message=message,
    )


@router.post("/transform/test", response_model=TransformTestResponse)
async def test_transformations(
    payload: TransformTestRequest,
    request: Request,
    user: User = Depends(get_current_user),
):
    """Test transformation rules against a sample payload without storing state.

    Args:
        payload: Sample payload and declarative transformation rules.
        request: Incoming HTTP request for locale resolution.
        user: Authenticated user.

    Returns:
        Transformed payload, modification flag, error string, and latency.

    Raises:
        LocalizedHTTPException: If the sandbox rate limit is exceeded.
    """
    locale = _request_locale(request)
    allowed, retry_after = await limiter.acquire(
        f"sandbox:{user.id}",
        rate_per_minute=30,
        burst=10,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="errors.api.sandbox_rate_limited",
            error_params={"seconds": wait_sec},
            headers={"Retry-After": str(wait_sec)},
        )

    import json
    import time
    from app.services.transform import apply_transformations

    start_time = time.perf_counter()
    try:
        raw_input = payload.payload
        if not isinstance(raw_input, (dict, list, str)):
            raw_input = str(raw_input)

        transformed_bytes, was_mod, err = await asyncio.to_thread(
            apply_transformations,
            raw_input,
            payload.rules,
            compact=False,
            locale=locale,
        )
        latency_ms = round((time.perf_counter() - start_time) * 1000, 2)

        try:
            result_payload = json.loads(transformed_bytes.decode("utf-8"))
        except Exception:
            result_payload = transformed_bytes.decode("utf-8", errors="replace")

        return TransformTestResponse(
            success=True,
            transformed_payload=result_payload,
            was_modified=was_mod,
            error=err,
            latency_ms=latency_ms,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start_time) * 1000, 2)
        return TransformTestResponse(
            success=False,
            transformed_payload=payload.payload,
            was_modified=False,
            error=_translate_value_error(exc, locale),
            latency_ms=latency_ms,
        )


@router.post("/mtls/validate", response_model=MTLSValidateResponse)
async def validate_mtls(
    payload: MTLSValidateRequest,
    request: Request,
    user: User = Depends(get_current_user),
):
    """Verify client certificate, private key, and CA PEM formatting and pairing.

    Args:
        payload: Client certificate, private key, and optional CA certificate PEMs.
        request: Incoming HTTP request for locale resolution.
        user: Authenticated user.

    Returns:
        Validation result with error details if verification fails.

    Raises:
        LocalizedHTTPException: If the sandbox rate limit is exceeded.
    """
    locale = _request_locale(request)
    allowed, retry_after = await limiter.acquire(
        f"sandbox:{user.id}",
        rate_per_minute=30,
        burst=10,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="errors.api.sandbox_rate_limited",
            error_params={"seconds": wait_sec},
            headers={"Retry-After": str(wait_sec)},
        )

    is_valid, err = await asyncio.to_thread(
        validate_mtls_credentials,
        cert_pem=payload.certificate_pem,
        key_pem=payload.private_key_pem,
        ca_pem=payload.ca_cert_pem,
        locale=locale,
    )
    if not is_valid:
        return MTLSValidateResponse(
            valid=False,
            error=err,
            message=t(locale, "errors.api.mtls_validation_failed"),
        )
    return MTLSValidateResponse(
        valid=True,
        error=None,
        message=t(locale, "errors.api.mtls_validation_valid"),
    )
