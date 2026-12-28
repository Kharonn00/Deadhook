"""Receive, verify, buffer, and queue inbound webhook payloads.

Enforce payload size limits, rate limits, daily quotas, cryptographic
signatures, and idempotency checks before storing events.
"""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import secrets
import time
from typing import Any, Optional
from fastapi import APIRouter, Request, HTTPException, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, or_
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db, AsyncSessionLocal
from app.models import Endpoint, WebhookEvent, EventStatus, generate_id
from app.services.auth import is_allowed_host
from app.services.client_ip import get_client_ip, _is_trusted_proxy
from app.services.dispatcher import dispatch_event
from app.services.crypto import encrypt_payload
from app.services.limiter import limiter, TokenBucketLimiter
from app.services.provider import verify_provider_signature, extract_event_type
from app.services.deduplication import extract_idempotency_key, deduplication_store
from app.services.metrics import record_ingest, record_event_duplicate, record_quota_exceeded
from app.services.quota import daily_quota
from app.services.queue import get_queue_broker
from app.services.broadcaster import broadcaster
from app.services.tracing import extract_or_generate_trace_context, Span, otlp_exporter
import app.database as db_module

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Ingest Gateway"])


def _sanitize_forwarded_component(raw_value: Optional[str]) -> Optional[str]:
    """Return the rightmost header value when free of delimiters, userinfo, and control chars.

    The rightmost entry in a comma-separated forwarded header is the one written
    by the nearest trusted reverse proxy; leftmost entries can be spoofed by the
    client (L-16).

    Args:
        raw_value: Raw forwarded header string.

    Returns:
        Sanitized header component, or None when empty or unsafe.
    """
    if not raw_value:
        return None
    parts = [part.strip() for part in raw_value.split(",") if part.strip()]
    if not parts:
        return None
    candidate = parts[-1]
    if any(ch in candidate for ch in ("/", "?", "#", "@")) or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate
    ):
        return None
    return candidate


def _build_effective_url(request: Request) -> str:
    """Compute the effective request URL for Twilio signature verification.

    Use ``X-Forwarded-Proto`` and ``X-Forwarded-Host`` only when
    ``TRUST_PROXY_HEADERS`` is enabled and the peer is in ``TRUSTED_PROXY_CIDRS``.

    Args:
        request: Incoming FastAPI request.

    Returns:
        Effective URL string with scheme, host, path, and query.
    """
    effective_url = str(request.url)
    peer = request.client.host if request.client else ""
    if not (settings.TRUST_PROXY_HEADERS and _is_trusted_proxy(peer)):
        return effective_url

    proto_vals = request.headers.getlist("x-forwarded-proto")
    host_vals = request.headers.getlist("x-forwarded-host")
    fwd_proto = _sanitize_forwarded_component(proto_vals[-1] if proto_vals else None)
    if fwd_proto is not None:
        fwd_proto_lower = fwd_proto.lower()
        fwd_proto = fwd_proto_lower if fwd_proto_lower in ("http", "https") else None
    fwd_host = _sanitize_forwarded_component(host_vals[-1] if host_vals else None)
    if fwd_host is not None:
        try:
            if not is_allowed_host(fwd_host):
                fwd_host = None
        except ValueError:
            fwd_host = None
    if fwd_proto or fwd_host:
        scheme = fwd_proto or request.url.scheme
        host = fwd_host or request.url.netloc
        effective_url = f"{scheme}://{host}{request.url.path}"
        if request.url.query:
            effective_url = f"{effective_url}?{request.url.query}"
    return effective_url


MAX_BODY_BYTES = 1048576  # 1 MB maximum payload size.
MAX_DUPLICATE_STUB_HEADERS_BYTES = 16 * 1024  # 16 KB cap for persisted duplicate stubs (H-5).
MAX_DUPLICATE_STUB_QUERY_PARAMS_BYTES = 4 * 1024  # 4 KB cap for persisted duplicate stubs (H-5).
TWILIO_THREAD_OFFLOAD_THRESHOLD_BYTES = 8192  # Offload large Twilio form bodies to worker thread (H-6).

ingest_ip_limiter = TokenBucketLimiter(idle_ttl_seconds=300.0, prefix="limiter:ingest_ip")

# Daily per-endpoint duplicate stub counter for memory backend (H-5).
_DUP_STUB_COUNTS: OrderedDict[str, int] = OrderedDict()
_DUP_STUB_MAX_KEYS: int = 10_000


def clear_duplicate_stub_counts() -> None:
    """Clear in-memory daily duplicate stub counters (used by tests)."""
    _DUP_STUB_COUNTS.clear()


def _cap_json_dict(data: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Bound a JSON-serializable dict to at most ``max_bytes`` serialized UTF-8 bytes."""
    if not data:
        return {}
    encoded = json.dumps(data, separators=(",", ":")).encode("utf-8")
    if len(encoded) <= max_bytes:
        return data

    capped: dict[str, Any] = {}
    # Start with "{}" (2 bytes) and add items only while total stays within max_bytes.
    current_size = 2
    for key, val in data.items():
        k_str = str(key)[:256]
        v_val: Any = val
        if isinstance(v_val, str) and len(v_val) > 1024:
            v_val = v_val[:1024]
        item_json = json.dumps({k_str: v_val}, separators=(",", ":")).encode("utf-8")
        # Subtract enclosing "{}" (2 bytes); add 1 byte for comma if not first entry.
        added_bytes = (len(item_json) - 2) + (1 if capped else 0)
        if current_size + added_bytes > max_bytes:
            break
        capped[k_str] = v_val
        current_size += added_bytes
    return capped


async def _reserve_duplicate_stub_slot(endpoint_id: str) -> bool:
    """Return True if a duplicate stub row may still be persisted today for ``endpoint_id``."""
    max_stubs = int(getattr(settings, "INGEST_MAX_DUPLICATE_STUBS_PER_DAY", 100))
    if max_stubs <= 0:
        return False

    day_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    counter_key = f"dup_stub:{endpoint_id}:{day_str}"

    if settings.STATE_BACKEND == "redis":
        try:
            from app.services.redis_client import get_redis_client
            redis_client = get_redis_client()
            if redis_client is not None:
                redis_key = f"deadhook:{counter_key}"
                count = int(await redis_client.incr(redis_key))
                if count == 1:
                    await redis_client.expire(redis_key, 90000)
                return count <= max_stubs
            if not settings.DEBUG:
                return False
        except Exception as exc:
            logger.warning("Duplicate stub Redis counter error for %s: %s", endpoint_id, exc)
            if not settings.DEBUG:
                return False

    current = _DUP_STUB_COUNTS.get(counter_key, 0) + 1
    _DUP_STUB_COUNTS[counter_key] = current
    _DUP_STUB_COUNTS.move_to_end(counter_key)
    while len(_DUP_STUB_COUNTS) > _DUP_STUB_MAX_KEYS:
        _DUP_STUB_COUNTS.popitem(last=False)
    return current <= max_stubs


@dataclass(slots=True, frozen=True)
class CachedDestination:
    """Store immutable cached destination attributes for multi-destination fan-out."""

    id: str
    name: str
    target_url: str
    is_active: bool


@dataclass(slots=True, frozen=True)
class CachedEndpoint:
    """Store immutable cached endpoint attributes for ingest verification."""

    id: str
    slug: str
    secret_token: str
    provider: Optional[str]
    provider_secret: Optional[str]
    provider_secret_configured: bool = False
    is_active: bool = True
    user_id: Optional[str] = None
    user_plan: str = "free"
    name: str = ""
    max_retries: int = 5
    rate_limit_per_minute: int = 60
    rate_limit_burst: int = 10
    deduplication_enabled: bool = False
    deduplication_window_sec: int = 300
    deduplication_header: Optional[str] = None
    deduplication_json_path: Optional[str] = None
    deduplication_use_payload_hash: bool = False
    destinations: tuple[CachedDestination, ...] = ()


# In-memory TTL cache: {token_or_slug: (CachedEndpoint, expiry_monotonic)}.
_ENDPOINT_CACHE: OrderedDict[str, tuple[CachedEndpoint, float]] = OrderedDict()
CACHE_TTL_SEC: float = 30.0
_ENDPOINT_CACHE_MAX_ENTRIES: int = 10_000


def _is_multi_process_redis_mode() -> bool:
    return (
        settings.STATE_BACKEND == "redis"
        and (
            settings.effective_web_concurrency > 1
            or settings.PROCESS_MODE == "api"
        )
    )


def get_cached_endpoint(token_or_slug: str) -> Optional[CachedEndpoint]:
    """Read a cached endpoint if present and not expired.

    Args:
        token_or_slug: Endpoint secret token or URL slug.

    Returns:
        Cached endpoint record, or None when absent or expired.
    """
    if _is_multi_process_redis_mode():
        return None
    now = time.monotonic()
    entry = _ENDPOINT_CACHE.get(token_or_slug)
    if entry:
        cached_ep, expiry = entry
        if now < expiry:
            _ENDPOINT_CACHE.move_to_end(token_or_slug)
            return cached_ep
        _ENDPOINT_CACHE.pop(token_or_slug, None)
    return None


def set_cached_endpoint(endpoint: Endpoint) -> CachedEndpoint:
    """Store endpoint attributes and active destinations in the TTL cache.

    Cache the entry under both the endpoint slug and secret token.

    Args:
        endpoint: ORM endpoint record with loaded destinations and user.

    Returns:
        Immutable cached endpoint snapshot.
    """
    from sqlalchemy.orm import attributes

    dests_raw = []
    if "destinations" in attributes.instance_state(endpoint).dict:
        dests_raw = endpoint.destinations or []

    active_dests = tuple(
        CachedDestination(
            id=d.id,
            name=d.name,
            target_url=d.target_url,
            is_active=d.is_active,
        )
        for d in dests_raw
        if getattr(d, "is_active", True)
    )
    user_plan = "free"
    if (
        "user" in attributes.instance_state(endpoint).dict
        and endpoint.user is not None
    ):
        user_plan = (endpoint.user.plan or "free").lower()

    cached_ep = CachedEndpoint(
        id=endpoint.id,
        slug=endpoint.slug,
        secret_token=endpoint.secret_token,
        provider=endpoint.provider,
        provider_secret=endpoint.provider_secret,
        provider_secret_configured=endpoint.provider_secret_configured,
        is_active=endpoint.is_active,
        user_id=endpoint.user_id,
        user_plan=user_plan,
        name=endpoint.name or "",
        max_retries=getattr(endpoint, "max_retries", 5) or 5,
        rate_limit_per_minute=(
            getattr(endpoint, "rate_limit_per_minute", 60) or 60
        ),
        rate_limit_burst=getattr(endpoint, "rate_limit_burst", 10) or 10,
        deduplication_enabled=bool(
            getattr(endpoint, "deduplication_enabled", False),
        ),
        deduplication_window_sec=int(
            getattr(endpoint, "deduplication_window_sec", 300) or 300,
        ),
        deduplication_header=getattr(endpoint, "deduplication_header", None),
        deduplication_json_path=getattr(
            endpoint,
            "deduplication_json_path",
            None,
        ),
        deduplication_use_payload_hash=bool(
            getattr(endpoint, "deduplication_use_payload_hash", False),
        ),
        destinations=active_dests,
    )
    expiry = time.monotonic() + CACHE_TTL_SEC
    if endpoint.slug:
        _ENDPOINT_CACHE[endpoint.slug] = (cached_ep, expiry)
        _ENDPOINT_CACHE.move_to_end(endpoint.slug)
    if endpoint.secret_token:
        _ENDPOINT_CACHE[endpoint.secret_token] = (cached_ep, expiry)
        _ENDPOINT_CACHE.move_to_end(endpoint.secret_token)
    while len(_ENDPOINT_CACHE) > _ENDPOINT_CACHE_MAX_ENTRIES:
        _ENDPOINT_CACHE.popitem(last=False)
    return cached_ep


def invalidate_endpoint_cache(
    slug: Optional[str] = None,
    secret_token: Optional[str] = None,
) -> None:
    """Delete cached endpoint entries by slug, secret token, or both.

    Clear the entire endpoint cache when both arguments are omitted.

    Args:
        slug: Optional endpoint URL slug.
        secret_token: Optional endpoint secret token.
    """
    if slug:
        _ENDPOINT_CACHE.pop(slug, None)
    if secret_token:
        _ENDPOINT_CACHE.pop(secret_token, None)
    if not slug and not secret_token:
        _ENDPOINT_CACHE.clear()


def invalidate_user_endpoint_cache(user_id: str) -> None:
    """Delete all cached endpoints that belong to one user.

    Args:
        user_id: Owner user identifier.
    """
    if not user_id:
        return
    for key, (cached_ep, _) in list(_ENDPOINT_CACHE.items()):
        if cached_ep.user_id == user_id:
            _ENDPOINT_CACHE.pop(key, None)


@router.api_route(
    "/wh/{token_or_slug}",
    methods=["POST", "PUT", "PATCH", "DELETE"],
)
async def ingest_webhook(
    token_or_slug: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Receive, verify, store, and queue an inbound webhook payload.

    Enforce a 1 MB payload limit and verify credentials or HMAC signatures.
    Apply rate limits and quotas, store the encrypted event, and queue
    delivery. Return HTTP 202 after durable storage and queuing.

    Args:
        token_or_slug: Endpoint secret token or URL slug.
        request: Incoming FastAPI request.
        db: Async database session.

    Returns:
        JSON response with HTTP 202 Accepted and event metadata.

    Raises:
        HTTPException: When rate limits, payload size, auth, or quotas fail.
    """
    start_time = time.perf_counter()
    provider_name = "generic"
    payload_size = 0

    # Acquire pre-authentication client IP rate-limit token to block floods.
    client_ip = get_client_ip(request)
    ip_allowed, ip_retry_after = await ingest_ip_limiter.acquire(
        f"ingest_ip:{client_ip}",
        rate_per_minute=120,
        burst=30,
    )
    if not ip_allowed:
        record_ingest(
            provider_name,
            status.HTTP_429_TOO_MANY_REQUESTS,
            time.perf_counter() - start_time,
            0,
        )
        wait_sec = int(ip_retry_after) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                "Too many webhook requests from this IP address. "
                f"Retry after {wait_sec}s"
            ),
            headers={"Retry-After": str(wait_sec)},
        )

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_BODY_BYTES:
                record_ingest(
                    provider_name,
                    status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    time.perf_counter() - start_time,
                    0,
                )
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=(
                        "Payload exceeds maximum allowed size "
                        f"({MAX_BODY_BYTES} bytes)"
                    ),
                )
        except ValueError:
            pass

    # Read stream chunks up to MAX_BODY_BYTES to limit memory use.
    payload_buffer = bytearray()
    async for chunk in request.stream():
        payload_buffer.extend(chunk)
        if len(payload_buffer) > MAX_BODY_BYTES:
            record_ingest(
                provider_name,
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                time.perf_counter() - start_time,
                len(payload_buffer),
            )
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=(
                    "Payload exceeds maximum allowed size "
                    f"({MAX_BODY_BYTES} bytes)"
                ),
            )

    raw_payload = bytes(payload_buffer)
    payload_size = len(raw_payload)
    headers_dict = dict(request.headers)
    query_params_dict = dict(request.query_params)
    # Reuse the pre-auth client IP from the rate-limit step above.
    source_ip = client_ip
    raw_content_type = request.headers.get("content-type")
    content_type = raw_content_type[:255] if raw_content_type else raw_content_type

    # Read endpoint from TTL cache before querying the database.
    endpoint = get_cached_endpoint(token_or_slug)
    if not endpoint:
        stmt = (
            select(Endpoint)
            .where(
                or_(
                    Endpoint.secret_token == token_or_slug,
                    Endpoint.slug == token_or_slug,
                ),
            )
            .options(
                selectinload(Endpoint.destinations),
                selectinload(Endpoint.user),
            )
        )
        res = await db.execute(
            stmt.order_by(Endpoint.created_at.asc(), Endpoint.id.asc()).limit(
                2,
            ),
        )
        matches = res.scalars().all()

        if not matches:
            record_ingest(
                provider_name,
                status.HTTP_404_NOT_FOUND,
                time.perf_counter() - start_time,
                payload_size,
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Webhook endpoint not found",
            )
        db_endpoint = matches[0]
        if len(matches) > 1:
            # Legacy rows can have a slug equal to another endpoint token.
            # Return the oldest match instead of raising MultipleResultsFound.
            logger.critical(
                "Ambiguous ingest identifier matches more than one endpoint. "
                "Serving endpoint '%s'. Rename the colliding slug.",
                db_endpoint.slug,
            )
        endpoint = set_cached_endpoint(db_endpoint)
        # The remaining work uses only the cached snapshot. End the read
        # transaction now so Redis checks and to_thread verification do not
        # pin a pool connection.
        await db.rollback()

    provider_name = endpoint.provider or "generic"

    if not endpoint.is_active:
        record_ingest(
            provider_name,
            status.HTTP_403_FORBIDDEN,
            time.perf_counter() - start_time,
            payload_size,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook endpoint is inactive",
        )

    endpoint_secret = endpoint.provider_secret

    # Fail closed when a stored secret is unreadable.
    # A wrong encryption key must not downgrade authentication to token-only.
    if endpoint.provider_secret_configured and endpoint_secret is None:
        record_ingest(
            provider_name,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            time.perf_counter() - start_time,
            payload_size,
        )
        logger.critical(
            f"Endpoint '{endpoint.slug}' has a stored signing secret that "
            "cannot be decrypted. "
            "Ingest refused to prevent a silent authentication downgrade.",
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Endpoint signing secret is unreadable. "
                "Contact the administrator."
            ),
        )

    # Verify secret token in constant time when no provider secret exists.
    used_debug_query_token = False
    if not endpoint_secret:
        provided_token = None
        if token_or_slug == endpoint.secret_token:
            provided_token = token_or_slug
        else:
            provided_token = request.headers.get("x-deadhook-secret")
            if not provided_token and settings.DEBUG:
                provided_token = request.query_params.get("token")
                if provided_token is not None:
                    used_debug_query_token = True

        if not provided_token or not secrets.compare_digest(
            provided_token,
            endpoint.secret_token,
        ):
            record_ingest(
                provider_name,
                status.HTTP_401_UNAUTHORIZED,
                time.perf_counter() - start_time,
                payload_size,
            )
            logger.warning(
                f"Rejected unauthenticated ingest for generic endpoint "
                f"'{endpoint.slug}' without matching secret token",
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required for ingestion",
            )

    # Verify the provider HMAC signature when a provider secret exists.
    if endpoint_secret:
        effective_url = _build_effective_url(request)

        if (
            (endpoint.provider or "").lower() == "twilio"
            and len(raw_payload) > TWILIO_THREAD_OFFLOAD_THRESHOLD_BYTES
        ):
            is_valid = await asyncio.to_thread(
                verify_provider_signature,
                provider=endpoint.provider,
                payload=raw_payload,
                headers=headers_dict,
                secret=endpoint_secret,
                url=effective_url,
            )
        else:
            is_valid = verify_provider_signature(
                provider=endpoint.provider,
                payload=raw_payload,
                headers=headers_dict,
                secret=endpoint_secret,
                url=effective_url,
            )
        if not is_valid:
            record_ingest(
                provider_name,
                status.HTTP_401_UNAUTHORIZED,
                time.perf_counter() - start_time,
                payload_size,
            )
            logger.warning(
                f"Rejected forged or unverified webhook for endpoint "
                f"'{endpoint.slug}' (provider: {endpoint.provider})",
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Cryptographic signature verification failed",
            )

    # Acquire per-endpoint rate-limit token after authentication succeeds.
    allowed, retry_after = await limiter.acquire(
        endpoint.id,
        rate_per_minute=endpoint.rate_limit_per_minute,
        burst=endpoint.rate_limit_burst,
    )
    if not allowed:
        record_ingest(
            provider_name,
            status.HTTP_429_TOO_MANY_REQUESTS,
            time.perf_counter() - start_time,
            payload_size,
        )
        wait_sec = int(retry_after) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Rate limit exceeded for endpoint '{endpoint.slug}'. "
                f"Retry after {wait_sec}s"
            ),
            headers={"Retry-After": str(wait_sec)},
        )

    # Consume daily user quota after auth and rate limits, before writes.
    quota_result = await daily_quota.consume(
        db,
        user_id=endpoint.user_id,
        endpoint_id=endpoint.id,
        plan=endpoint.user_plan,
    )
    quota_headers = {
        "X-DeadHook-Quota-Limit": str(quota_result.limit),
        "X-DeadHook-Quota-Remaining": str(quota_result.remaining),
        "X-DeadHook-Quota-Reset": str(
            int(quota_result.reset_at.timestamp()),
        ),
    }
    if not quota_result.allowed:
        record_ingest(
            provider_name,
            status.HTTP_429_TOO_MANY_REQUESTS,
            time.perf_counter() - start_time,
            payload_size,
        )
        record_quota_exceeded(endpoint.user_plan)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Daily ingest quota exceeded ({quota_result.limit} "
                f"events/day on {endpoint.user_plan} plan). Resets at "
                f"{quota_result.reset_at.strftime('%Y-%m-%d %H:%M:%S UTC')}."
            ),
            headers={
                "Retry-After": str(quota_result.retry_after_sec),
                **quota_headers,
            },
        )

    # Mask sensitive headers and debug tokens before storing metadata.
    sensitive_ingest_headers = {
        "authorization",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-deadhook-secret",
        "x-amz-security-token",
        "x-api-key",
    }
    stored_headers = {
        k: ("[redacted]" if k.lower() in sensitive_ingest_headers else v)
        for k, v in headers_dict.items()
    }
    if used_debug_query_token:
        stored_query_params = {
            k: v
            for k, v in query_params_dict.items()
            if not (
                k == "token"
                and secrets.compare_digest(v, endpoint.secret_token)
            )
        }
    else:
        stored_query_params = dict(query_params_dict)

    # Extract or create W3C trace context for OpenTelemetry.
    trace_ctx, is_new_root = extract_or_generate_trace_context(headers_dict)
    stored_headers["traceparent"] = trace_ctx.to_traceparent()
    if trace_ctx.tracestate:
        stored_headers["tracestate"] = trace_ctx.tracestate

    # Extract the provider event type once. It is persisted on every stored
    # row (root, fan-out children, duplicate stubs) and reused by the
    # WebSocket broadcasts below, so later dispatch stages skip re-parsing.
    extracted_event_type = extract_event_type(
        provider_name,
        stored_headers,
        raw_payload,
    )

    ingest_span = Span(
        name="webhook.ingest",
        trace_id=trace_ctx.trace_id,
        span_id=trace_ctx.span_id,
        parent_span_id=trace_ctx.parent_id,
        kind=2,  # OpenTelemetry SERVER span kind.
    )
    ingest_span.set_attribute("deadhook.endpoint_slug", endpoint.slug)
    ingest_span.set_attribute("deadhook.provider", provider_name)
    ingest_span.set_attribute("http.method", request.method)

    event_id = generate_id("evt")
    endpoint_slug = endpoint.slug

    # Verify idempotency key to detect duplicate webhooks.
    idempotency_key: Optional[str] = None
    if getattr(endpoint, "deduplication_enabled", False):
        idempotency_key = extract_idempotency_key(
            provider=provider_name,
            headers=headers_dict,
            payload=raw_payload,
            custom_header=getattr(endpoint, "deduplication_header", None),
            json_path=getattr(endpoint, "deduplication_json_path", None),
            use_payload_hash=bool(
                getattr(endpoint, "deduplication_use_payload_hash", False),
            ),
        )
        if idempotency_key:
            (
                is_dup,
                existing_event_id,
            ) = await deduplication_store.check_and_record(
                endpoint_id=endpoint.id,
                idempotency_key=idempotency_key,
                window_sec=int(
                    getattr(endpoint, "deduplication_window_sec", 300) or 300,
                ),
                event_id=event_id,
            )
            if is_dup:
                record_event_duplicate(provider_name)
                persist_stub = await _reserve_duplicate_stub_slot(endpoint.id)
                if persist_stub:
                    # Store duplicate events as bounded empty stubs to limit storage (H-5).
                    # The idempotency key links the stub to the original event.
                    dup_headers = _cap_json_dict(
                        stored_headers, MAX_DUPLICATE_STUB_HEADERS_BYTES
                    )
                    dup_query_params = _cap_json_dict(
                        stored_query_params, MAX_DUPLICATE_STUB_QUERY_PARAMS_BYTES
                    )
                    dup_event = WebhookEvent(
                        id=event_id,
                        endpoint_id=endpoint.id,
                        destination_id=None,
                        destination_name=None,
                        parent_event_id=None,
                        http_method=request.method,
                        headers=dup_headers,
                        raw_payload=b"",
                        content_type=content_type,
                        query_params=dup_query_params,
                        source_ip=source_ip,
                        status=EventStatus.FILTERED,
                        idempotency_key=idempotency_key,
                        is_duplicate=True,
                        event_type=extracted_event_type,
                        last_error=(
                            "Duplicate webhook ignored "
                            f"(idempotency key: {idempotency_key})"
                        ),
                    )
                    db.add(dup_event)
                    try:
                        await db.commit()
                    except Exception:
                        # Release daily quota unit when stub storage fails.
                        if quota_result.consumed:
                            await daily_quota.release(
                                user_id=endpoint.user_id,
                                endpoint_id=endpoint.id,
                                day_key=quota_result.day_key,
                            )
                        raise

                # Release daily quota unit because duplicates skip delivery.
                if quota_result.consumed:
                    await daily_quota.release(
                        user_id=endpoint.user_id,
                        endpoint_id=endpoint.id,
                        day_key=quota_result.day_key,
                    )
                    quota_headers["X-DeadHook-Quota-Remaining"] = str(
                        min(quota_result.limit, quota_result.remaining + 1),
                    )

                if persist_stub:
                    await broadcaster.broadcast_event(
                        user_id=endpoint.user_id,
                        event_data={
                            "type": "event_ingested",
                            "event": {
                                "id": event_id,
                                "endpoint_id": endpoint.id,
                                "endpoint_name": endpoint.name or endpoint.slug,
                                "endpoint_slug": endpoint_slug,
                                "destination_name": None,
                                "provider": provider_name,
                                "event_type": extracted_event_type,
                                "status": "filtered",
                                "is_duplicate": True,
                                "idempotency_key": idempotency_key,
                                "http_method": request.method,
                                "attempts_count": 0,
                                "max_retries": (
                                    getattr(endpoint, "max_retries", 5) or 5
                                ),
                                "created_at": (
                                    dup_event.created_at.strftime(
                                        "%Y-%m-%d %H:%M:%S UTC",
                                    )
                                    if dup_event.created_at
                                    else None
                                ),
                            },
                        },
                    )

                record_ingest(
                    provider_name,
                    status.HTTP_202_ACCEPTED,
                    time.perf_counter() - start_time,
                    payload_size,
                )
                ingest_span.set_attribute(
                    "http.status_code",
                    status.HTTP_202_ACCEPTED,
                )
                ingest_span.set_attribute("deadhook.duplicate", True)
                ingest_span.set_status("OK")
                ingest_span.finish()
                otlp_exporter.record_span(ingest_span)

                return JSONResponse(
                    status_code=status.HTTP_202_ACCEPTED,
                    headers={
                        "X-DeadHook-Duplicate": "true",
                        "traceparent": trace_ctx.to_traceparent(),
                        **quota_headers,
                    },
                    content={
                        "status": "accepted",
                        "duplicate": True,
                        "event_id": event_id,
                        "original_event_id": existing_event_id,
                        "idempotency_key": idempotency_key,
                        "endpoint": endpoint_slug,
                        "message": (
                            "Duplicate webhook received; "
                            "downstream dispatch skipped"
                        ),
                    },
                )

    # Encrypt payload and persist root + child events; release quota/dedup on any failure.
    try:
        encrypted_payload = encrypt_payload(raw_payload, purpose="webhook_payload")
        event = WebhookEvent(
            id=event_id,
            endpoint_id=endpoint.id,
            destination_id=None,
            destination_name=None,
            parent_event_id=None,
            http_method=request.method,
            headers=stored_headers,
            raw_payload=encrypted_payload,
            content_type=content_type,
            query_params=stored_query_params,
            source_ip=source_ip,
            status=EventStatus.PENDING,
            idempotency_key=idempotency_key,
            is_duplicate=False,
            event_type=extracted_event_type,
        )
        db.add(event)

        # Create atomic fan-out child events gated by active user plan (M-4):
        # Pro plan allows up to 10 active fan-out destinations; Free plan allows 1.
        max_fanout = 10 if endpoint.user_plan == "pro" else 1
        fanout_destinations = endpoint.destinations[:max_fanout]
        child_ids: list[str] = []
        child_events: list[WebhookEvent] = []
        for dest in fanout_destinations:
            cid = generate_id("evt")
            child_ids.append(cid)
            child_evt = WebhookEvent(
                id=cid,
                endpoint_id=endpoint.id,
                destination_id=dest.id,
                destination_name=dest.name,
                parent_event_id=event_id,
                http_method=request.method,
                headers=stored_headers,
                raw_payload=encrypted_payload,
                content_type=content_type,
                query_params=stored_query_params,
                source_ip=source_ip,
                status=EventStatus.PENDING,
                idempotency_key=idempotency_key,
                is_duplicate=False,
                event_type=extracted_event_type,
            )
            child_events.append(child_evt)
            db.add(child_evt)

        await db.commit()
    except Exception:
        # Release reserved quota and idempotency units on storage/encryption failure.
        if quota_result.consumed:
            await daily_quota.release(
                user_id=endpoint.user_id,
                endpoint_id=endpoint.id,
                day_key=quota_result.day_key,
            )
        if idempotency_key:
            await deduplication_store.release(
                endpoint.id,
                idempotency_key,
                event_id,
            )
        raise
    # Pre-created event IDs avoid extra SELECT round-trips from db.refresh.

    # Queue the root event and all fan-out child events for delivery.
    broker = get_queue_broker()
    all_dispatch_ids = [event_id] + child_ids
    for eid in all_dispatch_ids:
        await broker.enqueue_dispatch(eid)

    # Send real-time root event notification to connected dashboard clients.
    await broadcaster.broadcast_event(
        user_id=endpoint.user_id,
        event_data={
            "type": "event_ingested",
            "event": {
                "id": event_id,
                "endpoint_id": endpoint.id,
                "endpoint_name": endpoint.name or endpoint.slug,
                "endpoint_slug": endpoint_slug,
                "destination_name": None,
                "provider": provider_name,
                "event_type": extracted_event_type,
                "status": "pending",
                "http_method": request.method,
                "attempts_count": 0,
                "max_retries": getattr(endpoint, "max_retries", 5) or 5,
                "created_at": (
                    event.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
                    if event.created_at
                    else None
                ),
            },
        },
    )

    # Send real-time notifications for each fan-out destination event.
    for dest, cid in zip(fanout_destinations, child_ids):
        await broadcaster.broadcast_event(
            user_id=endpoint.user_id,
            event_data={
                "type": "event_ingested",
                "event": {
                    "id": cid,
                    "endpoint_id": endpoint.id,
                    "endpoint_name": endpoint.name or endpoint.slug,
                    "endpoint_slug": endpoint_slug,
                    "destination_name": dest.name,
                    "parent_event_id": event_id,
                    "provider": provider_name,
                    "event_type": extracted_event_type,
                    "status": "pending",
                    "http_method": request.method,
                    "attempts_count": 0,
                    "max_retries": getattr(endpoint, "max_retries", 5) or 5,
                    "created_at": (
                        event.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
                        if event.created_at
                        else None
                    ),
                },
            },
        )

    record_ingest(
        provider_name,
        status.HTTP_202_ACCEPTED,
        time.perf_counter() - start_time,
        payload_size,
    )
    ingest_span.set_attribute("http.status_code", status.HTTP_202_ACCEPTED)
    ingest_span.set_attribute("deadhook.duplicate", False)
    ingest_span.set_status("OK")
    ingest_span.finish()
    otlp_exporter.record_span(ingest_span)

    resp_content: dict[str, Any] = {
        "status": "accepted",
        "event_id": event_id,
        "endpoint": endpoint_slug,
        "message": "Webhook received, buffered, and queued for delivery",
    }
    if child_ids:
        resp_content["fanout_count"] = len(child_ids) + 1
        resp_content["child_event_ids"] = child_ids

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        headers={"traceparent": trace_ctx.to_traceparent(), **quota_headers},
        content=resp_content,
    )
