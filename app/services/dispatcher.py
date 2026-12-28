"""Delivery dispatcher for the DeadHook pipeline.

This file has one responsibility: one delivery attempt for one event.
``dispatch_event`` decrypts the stored payload, applies the event filter and
the transform rules, and sends the stored raw bytes to the target through
httpx. It then records a DeliveryAttempt row and moves the event to
DELIVERED, RETRYING, or DEAD_LETTER.

Delivery always re-sends the stored raw payload bytes. The target can
verify its provider signature against the original bytes, so the pipeline
never re-serializes the body for delivery.
"""

import asyncio
import logging
import random
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, Tuple, Union, List
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
import httpx
import ssl
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import settings
from app.models import WebhookEvent, Endpoint, DeliveryAttempt, EventStatus, utcnow
from app.services.alert import send_dead_letter_alert
from app.services.limiter import limiter
from app.services.egress import egress_guard
from app.services.crypto import decrypt_payload, decrypt_value, PayloadIntegrityError
from app.services.redaction import is_sensitive_key, redact_headers, redact_url_query
from app.services.response_body import read_raw_limited
from app.services.ssrf import (
    install_ssrf_network_backend,
    resolve_and_validate,
    resolve_and_validate_proxy,
)
from app.services.filter import evaluate_event_filter
from app.services.queue import get_queue_broker
from app.services.tunnel import tunnel_manager
from app.services.broadcaster import broadcaster
from app.services.circuit_breaker import circuit_breaker, CircuitState
from app.services.latency_sla import latency_sla
from app.services.mtls import mtls_manager, get_default_ssl_context
from app.services.tracing import (
    extract_or_generate_trace_context,
    create_child_trace_context,
    Span,
    TraceContext,
    otlp_exporter,
)
from app.services.metrics import (
    record_delivery_attempt,
    record_dead_letter,
    record_rate_limit_exceeded,
    record_egress_domain_rate_limit,
    record_event_filtered,
    record_circuit_breaker_trip,
    record_circuit_breaker_short_circuit,
)

logger = logging.getLogger(__name__)

# Headers that must not be forwarded downstream (hop-by-hop headers, auth, or spoofable network IPs)
DISALLOWED_FORWARD_HEADERS = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "authorization",
    "cookie",
    "set-cookie",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "x-api-key",
    "x-amz-security-token",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "forwarded",
    "cf-connecting-ip",
    "true-client-ip",
    "x-client-ip",
    "via",
    "x-deadhook-secret",
    # Never forward an inbound Accept-Encoding to the target. A stacked
    # Content-Encoding response can expand without bound on the event loop.
    "accept-encoding",
}


def calculate_next_backoff(
    attempt_number: int,
    base_delay: float = settings.DEFAULT_BASE_RETRY_DELAY_SEC,
    max_delay: float = settings.DEFAULT_MAX_RETRY_DELAY_SEC,
    jitter_ratio: float = settings.DEFAULT_RETRY_JITTER_RATIO,
) -> float:
    """Calculates exponential backoff with full jitter.
    
    Formula: delay = min(max_delay, base_delay * (2 ** (attempt - 1))) +/- jitter
    """
    exponent = max(0, attempt_number - 1)
    base_backoff = min(max_delay, base_delay * (2 ** exponent))
    jitter_range = base_backoff * jitter_ratio
    jitter = random.uniform(-jitter_range, jitter_range)
    final_delay = max(1.0, base_backoff + jitter)
    return round(final_delay, 2)


_SENSITIVE_REDIRECT_HEADERS = {
    "authorization",
    "x-deadhook-signature",
    "stripe-signature",
    "x-shopify-hmac-sha256",
    "x-hub-signature-256",
    "x-hub-signature",
    "x-twilio-signature",
}


def _origin_tuple(url: str) -> Tuple[str, str, int]:
    """Return (scheme, hostname, effective_port) for origin/downgrade comparison."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _normalize_egress_domain(url: str) -> str:
    """Normalize target hostname for egress rate/concurrency keys (strip trailing dot)."""
    return (urlsplit(url).hostname or "").lower().rstrip(".")


class _EgressThrottleError(Exception):
    """Internal signal when a resolved IP hits egress rate or concurrency caps."""


# Bounded background tasks for DLQ alerts so slow/throttled alert webhooks
# never hold the global delivery dispatch semaphore (M-10).
_DLQ_ALERT_MAX_IN_FLIGHT = 16
_dlq_alert_tasks: set[asyncio.Task] = set()


def _schedule_dead_letter_alert(
    event_id: str,
    endpoint_name: str,
    target_url: str,
    attempts: int,
    status_code: Optional[int],
    error_message: Optional[str],
    cooldown_key: Optional[str] = None,
) -> Optional[asyncio.Task]:
    """Schedule a DLQ alert on a bounded background task outside the dispatch semaphore."""
    if len(_dlq_alert_tasks) >= _DLQ_ALERT_MAX_IN_FLIGHT:
        logger.warning(
            "Dropping DLQ alert for event %s: max in-flight alerts (%d) reached",
            event_id,
            _DLQ_ALERT_MAX_IN_FLIGHT,
        )
        return None

    coro = send_dead_letter_alert(
        event_id,
        endpoint_name,
        target_url,
        attempts,
        status_code,
        error_message,
        cooldown_key=cooldown_key,
    )

    async def _run() -> None:
        try:
            await coro
        except Exception as exc:
            logger.debug("Background DLQ alert failed for event %s: %s", event_id, exc)

    task = asyncio.create_task(_run())
    _dlq_alert_tasks.add(task)
    task.add_done_callback(_dlq_alert_tasks.discard)
    return task


async def flush_dlq_alerts(timeout: float = 5.0) -> None:
    """Await pending background DLQ alert tasks on shutdown.

    Args:
        timeout: Seconds to wait before cancelling the remaining tasks.
    """
    tasks = [task for task in _dlq_alert_tasks if not task.done()]
    if not tasks:
        return
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        for task in tasks:
            if not task.done():
                task.cancel()


@dataclass
class _DispatchSnapshot:
    """Immutable inputs for one dispatch I/O execution.

    Phase 1 builds this while the database session is open. Phase 2 executes
    the outbound I/O holding zero database connections. Phase 3 persists the
    outcome in a fresh short transaction and re-verifies the status fence.
    """

    event_id: str
    created_at: datetime
    endpoint_id: str
    endpoint_name: str
    endpoint_slug: str
    endpoint_user_id: Optional[str]
    endpoint_max_retries: int
    destination_id: Optional[str]
    destination_name: Optional[str]
    target_url: str
    timeout_sec: float
    circuit_key: str
    is_probe: bool
    has_forwarder: bool
    is_tunnel_target: bool
    throttling_enabled: bool
    target_domain: str
    effective_manual_replay: bool
    attempt_num: int
    started_at: datetime
    perf_start: float
    http_method: str
    stored_headers: Dict[str, Any]
    query_params: Dict[str, Any]
    dispatch_payload: bytes
    forward_headers: Dict[str, str]
    merged_custom_headers: Dict[str, str]
    proxy_url: Optional[str]
    ssl_ctx: Optional[ssl.SSLContext]
    delivery_span: Span
    attempt_target_url: str
    # Domain concurrency slots acquired in phase 1; phase 2 appends redirect
    # domains and releases every slot in its `finally` block.
    acquired_domains: List[str] = field(default_factory=list)
    # Lease timestamp read in phase 1 (`next_retry_at`). Phase 3 compares it
    # with the row so a stale worker cannot overwrite a re-claimed lease.
    lease_expiry: Optional[datetime] = None


@dataclass
class _DispatchIOResult:
    """Pure I/O outcome of phase 2; carries no database state."""

    status_code: Optional[int]
    resp_headers: Optional[Dict[str, Any]]
    resp_body_snippet: Optional[str]
    error_msg: Optional[str]
    is_success: bool
    latency_ms: float
    finished_at: datetime


@dataclass
class _EarlyOutcome:
    """Phase-1 short circuit: the dispatch resolved before any outbound I/O."""

    success: bool
    error_message: Optional[str]


async def _fail_closed_dead_letter(
    session: AsyncSession,
    event: WebhookEvent,
    endpoint: Endpoint,
    started_at: datetime,
    perf_start: float,
    error_msg: str,
    reason: str,
    effective_manual_replay: bool,
    attempt_number: Optional[int] = None,
) -> Tuple[bool, str]:
    """Records the failed attempt, dead-letters the event, and sends an alert.

    Use this helper for fail-closed errors that occur before any HTTP
    request: an integrity failure, a transform failure, or missing mTLS
    material. A retry cannot fix these errors.
    """
    perf_end = time.perf_counter()
    finished_at = utcnow()
    latency_ms = round((perf_end - perf_start) * 1000, 2)
    logger.critical(f"Aborting delivery of event {event.id}: {error_msg}")

    event.status = EventStatus.DEAD_LETTER
    event.next_retry_at = None
    event.last_error = error_msg

    attempt = DeliveryAttempt(
        event_id=event.id,
        event_created_at=event.created_at,
        attempt_number=attempt_number if attempt_number is not None else (event.attempts_count + 1),
        target_url=redact_url_query(endpoint.target_url),
        started_at=started_at,
        finished_at=finished_at,
        latency_ms=latency_ms,
        response_status_code=None,
        response_headers=None,
        response_body=None,
        error_message=error_msg,
        is_success=False,
        is_manual_replay=effective_manual_replay,
    )
    session.add(attempt)
    await session.commit()
    record_delivery_attempt(
        status_code_class="integrity_error",
        is_success=False,
        is_manual_replay=effective_manual_replay,
        latency_sec=latency_ms / 1000.0,
    )
    record_dead_letter(reason=reason)
    _schedule_dead_letter_alert(
        event.id,
        endpoint.name,
        endpoint.target_url,
        attempt.attempt_number,
        None,
        error_msg,
        cooldown_key=f"ep_{endpoint.id}",
    )
    return False, error_msg


def prepare_forward_headers(
    original_headers: Dict[str, Any],
    event_id: str,
    attempt_number: int,
    is_manual_replay: bool,
    custom_headers: Optional[Dict[str, str]] = None,
    trace_context: Optional[TraceContext] = None,
) -> Dict[str, str]:
    """Prepares sanitized headers for forwarding, preserving provider webhook signatures
    and injecting configured outbound custom authentication headers.

    Header keys are folded to lowercase in one map, so a later duplicate
    key replaces an earlier one. httpx then sees one value per header.
    """
    headers_by_lower: Dict[str, Tuple[str, str]] = {}

    def _set_header(k: str, v: str) -> None:
        headers_by_lower[k.lower()] = (k, v)

    connection_nominated: set[str] = set()
    for key, value in original_headers.items():
        if key.lower() == "connection" and isinstance(value, str):
            for token in value.split(","):
                t_clean = token.strip().lower()
                if t_clean:
                    connection_nominated.add(t_clean)

    for key, value in original_headers.items():
        k_lower = key.lower()
        if (
            k_lower not in DISALLOWED_FORWARD_HEADERS
            and k_lower not in connection_nominated
            and not k_lower.startswith("x-deadhook-")
        ):
            _set_header(key, str(value))

    # Attach DeadHook tracing headers
    _set_header("X-DeadHook-Event-ID", event_id)
    _set_header("X-DeadHook-Attempt", str(attempt_number))
    _set_header("X-DeadHook-Delivery", "manual_replay" if is_manual_replay else "live")

    # W3C Distributed Tracing header propagation (Track 28)
    if trace_context:
        _set_header("traceparent", trace_context.to_traceparent())
        if trace_context.tracestate:
            _set_header("tracestate", trace_context.tracestate)

    # Inject configured outbound custom headers (tokens, api keys, environment tags)
    if custom_headers:
        disallowed_custom = {
            "host",
            "content-length",
            "connection",
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "transfer-encoding",
            "upgrade",
            "te",
            "trailer",
            "trailers",
        }
        for k, v in custom_headers.items():
            if k.lower() not in disallowed_custom and not k.lower().startswith("x-deadhook-"):
                _set_header(k, str(v))

    # Ask for an uncompressed response. The dispatcher reads the body with
    # aiter_raw() and never decodes an untrusted Content-Encoding.
    _set_header("Accept-Encoding", "identity")

    return {k: v for k, v in headers_by_lower.values()}


async def _load_dispatch_snapshot(
    session: AsyncSession,
    event_id: str,
    is_manual_replay: bool,
    force_probe: bool,
) -> Union[_DispatchSnapshot, _EarlyOutcome]:
    """Phase 1: load the event, run every pre-I/O gate, and build the snapshot.

    The event filter drops unwanted events before the rate limiter spends a
    token. The circuit breaker check precedes the attempt counter increment,
    so a refused attempt consumes no retry. The caller must hold the delivery
    lease already. Gates that mutate the event persist through the passed
    session before any outbound I/O starts.

    Returns:
        A `_DispatchSnapshot` when outbound I/O must run, or an `_EarlyOutcome`
        when the dispatch resolved without it.
    """
    # Query event and related endpoint (including owner user for plan gating) and destination
    query = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(
            selectinload(WebhookEvent.endpoint).selectinload(Endpoint.user),
            selectinload(WebhookEvent.destination),
        )
    )
    res = await session.execute(query)
    event = res.scalar_one_or_none()

    if not event:
        logger.error(f"Cannot dispatch non-existent event: {event_id}")
        return _EarlyOutcome(False, "Event not found")

    endpoint = event.endpoint
    if not endpoint:
        logger.error(f"Cannot dispatch event {event_id}: Endpoint not found")
        return _EarlyOutcome(False, "Endpoint not found")

    effective_manual_replay = is_manual_replay or bool(
        getattr(event, "manual_replay_count", 0) and event.manual_replay_count > 0
    )
    # A manual replay bypasses the terminal-state guard and the event filter.
    # The row's own replay flag must count here, not only the call flag.

    if not endpoint.is_active:
        logger.warning(f"Endpoint {endpoint.slug} is inactive. Skipping dispatch for {event_id}")
        return _EarlyOutcome(False, "Endpoint inactive")

    if event.destination and not event.destination.is_active:
        logger.warning(f"Destination {event.destination.name} is inactive. Skipping dispatch for {event_id}")
        return _EarlyOutcome(False, "Destination inactive")

    if event.parent_event_id is not None and event.destination is None:
        fail_closed_res = await _fail_closed_dead_letter(
            session=session,
            event=event,
            endpoint=endpoint,
            started_at=utcnow(),
            perf_start=time.perf_counter(),
            error_msg="Fan-out destination was deleted; delivery aborted.",
            reason="destination_deleted",
            effective_manual_replay=effective_manual_replay,
        )
        return _EarlyOutcome(*fail_closed_res)

    if not effective_manual_replay and event.status in (
        EventStatus.DELIVERED,
        EventStatus.DEAD_LETTER,
        EventStatus.FILTERED,
    ):
        logger.info(f"Skipping dispatch for event {event_id}: already in terminal state {event.status}")
        return _EarlyOutcome(True, f"Event already in terminal state: {event.status}")

    started_at = utcnow()
    perf_start = time.perf_counter()

    # Fail closed on payload integrity verification failure
    try:
        decrypted_content = decrypt_payload(event.raw_payload, purpose="webhook_payload")
    except PayloadIntegrityError as pie:
        perf_end = time.perf_counter()
        finished_at = utcnow()
        latency_ms = round((perf_end - perf_start) * 1000, 2)
        integrity_err = f"Integrity check failed: {pie}"
        logger.critical(f"Aborting delivery of event {event_id}: {integrity_err}")

        event.status = EventStatus.DEAD_LETTER
        event.next_retry_at = None
        event.last_error = integrity_err

        attempt = DeliveryAttempt(
            event_id=event.id,
            event_created_at=event.created_at,
            attempt_number=event.attempts_count + 1,
            target_url=redact_url_query(endpoint.target_url),
            started_at=started_at,
            finished_at=finished_at,
            latency_ms=latency_ms,
            response_status_code=None,
            response_headers=None,
            response_body=None,
            error_message=integrity_err,
            is_success=False,
            is_manual_replay=effective_manual_replay,
        )
        session.add(attempt)
        await session.commit()
        record_delivery_attempt(
            status_code_class="integrity_error",
            is_success=False,
            is_manual_replay=effective_manual_replay,
            latency_sec=latency_ms / 1000.0,
        )
        record_dead_letter(reason="integrity_error")
        _schedule_dead_letter_alert(
            event.id,
            endpoint.name,
            endpoint.target_url,
            attempt.attempt_number,
            None,
            integrity_err,
            cooldown_key=f"ep_{endpoint.id}",
        )
        return _EarlyOutcome(False, integrity_err)

    # Egress proxy resolution and fail-closed integrity check (Track 21)
    proxy_url: Optional[str] = None
    if endpoint.egress_proxy_url_encrypted:
        try:
            proxy_url = decrypt_value(
                endpoint.egress_proxy_url_encrypted,
                purpose="egress_proxy_url",
            )
        except Exception as pie:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)
            integrity_err = f"Egress proxy decryption failed: {pie}"
            logger.critical(f"Aborting delivery of event {event_id}: {integrity_err}")

            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            event.last_error = integrity_err

            attempt = DeliveryAttempt(
                event_id=event.id,
                event_created_at=event.created_at,
                attempt_number=event.attempts_count + 1,
                target_url=redact_url_query(endpoint.target_url),
                started_at=started_at,
                finished_at=finished_at,
                latency_ms=latency_ms,
                response_status_code=None,
                response_headers=None,
                response_body=None,
                error_message=integrity_err,
                is_success=False,
                is_manual_replay=effective_manual_replay,
            )
            session.add(attempt)
            await session.commit()
            record_delivery_attempt(
                status_code_class="integrity_error",
                is_success=False,
                is_manual_replay=effective_manual_replay,
                latency_sec=latency_ms / 1000.0,
            )
            record_dead_letter(reason="proxy_integrity_error")
            _schedule_dead_letter_alert(
                event.id,
                endpoint.name,
                endpoint.target_url,
                attempt.attempt_number,
                None,
                integrity_err,
                cooldown_key=f"ep_{endpoint.id}",
            )
            return _EarlyOutcome(False, integrity_err)

    # Event Filtering Gate: Drop unwanted events before rate limiting and delivery attempts
    if not effective_manual_replay:
        # Pass the event type persisted at ingest so the filter skips payload
        # re-parsing. `None` (legacy rows) keeps on-demand extraction with the
        # endpoint provider, preserving the previous semantics exactly.
        should_drop, filter_reason = evaluate_event_filter(
            endpoint=endpoint,
            headers=event.headers or {},
            payload=decrypted_content,
            persisted_event_type=getattr(event, "_event_type", None),
        )
        if should_drop:
            event.status = EventStatus.FILTERED
            event.next_retry_at = None
            event.last_error = filter_reason
            await session.commit()
            record_event_filtered(endpoint.provider)
            logger.info(
                f"Event {event.id} dropped by filter for endpoint '{endpoint.slug}': {filter_reason}"
            )
            return _EarlyOutcome(True, filter_reason)

    # Token Bucket Rate Limiting (per destination if fan-out child, otherwise per endpoint)
    rpm = getattr(endpoint, "rate_limit_per_minute", 60) or 60
    burst = getattr(endpoint, "rate_limit_burst", 10) or 10
    rate_limit_key = f"dst_{event.destination_id}" if event.destination_id else f"ep_{endpoint.id}"
    allowed, retry_after = await limiter.acquire(rate_limit_key, rpm, burst)
    if not allowed:
        record_rate_limit_exceeded()
        event.status = EventStatus.RETRYING
        event.next_retry_at = utcnow() + timedelta(seconds=max(retry_after, 0.5))
        event.last_error = f"Rate limited ({rpm} req/min). Rescheduled in {retry_after:.1f}s"
        await session.commit()
        logger.info(
            f"Endpoint {endpoint.slug} (key {rate_limit_key}) rate limited. Rescheduled event {event_id} in {retry_after:.1f}s"
        )
        return _EarlyOutcome(False, f"Rate limited: retry in {retry_after:.1f}s")

    # Resolve target URL and custom headers.
    # For fan-out destinations, only inherit primary endpoint custom headers when
    # the destination shares the exact same origin (scheme, host, port) (H-3).
    try:
        if event.destination is not None:
            target_url = event.destination.target_url
            dest_custom_headers = event.destination.decrypt_custom_headers_strict()
            ep_origin = _origin_tuple(endpoint.target_url)
            dest_origin = _origin_tuple(target_url)
            same_origin = bool(ep_origin[0] and ep_origin[1] and ep_origin == dest_origin)
            if same_origin:
                ep_custom_headers = endpoint.decrypt_custom_headers_strict()
                merged_custom_headers = (
                    {**ep_custom_headers, **dest_custom_headers}
                    if dest_custom_headers
                    else ep_custom_headers
                )
            else:
                merged_custom_headers = dest_custom_headers
        else:
            target_url = endpoint.target_url
            merged_custom_headers = endpoint.decrypt_custom_headers_strict()
    except PayloadIntegrityError as pie:
        fail_closed_res = await _fail_closed_dead_letter(
            session=session,
            event=event,
            endpoint=endpoint,
            started_at=started_at,
            perf_start=perf_start,
            error_msg=f"Custom headers decryption failed: {pie}",
            reason="custom_headers_integrity_error",
            effective_manual_replay=effective_manual_replay,
        )
        return _EarlyOutcome(*fail_closed_res)

    is_tunnel_target = (target_url == "tunnel" or target_url.startswith("tunnel://"))
    has_forwarder = tunnel_manager.has_active_forwarder(endpoint.id)

    # Destination Domain Global Egress Rate Limiting (Track 27: DDoS Defense)
    target_domain = ""
    if not (has_forwarder or is_tunnel_target):
        target_domain = _normalize_egress_domain(target_url)
        if target_domain and getattr(settings, "EGRESS_DOMAIN_THROTTLING_ENABLED", True):
            egress_rpm = getattr(settings, "EGRESS_DOMAIN_RATE_LIMIT_PER_MINUTE", 1200)
            egress_burst = getattr(settings, "EGRESS_DOMAIN_BURST", 50)
            domain_allowed, domain_retry_after = await limiter.acquire(
                f"egress_domain_{target_domain}", egress_rpm, egress_burst
            )
            if not domain_allowed:
                record_egress_domain_rate_limit(target_domain)
                event.status = EventStatus.RETRYING
                event.next_retry_at = utcnow() + timedelta(seconds=max(domain_retry_after, 0.5))
                event.last_error = f"Destination domain '{target_domain}' egress rate limit exceeded ({egress_rpm} req/min). Rescheduled in {domain_retry_after:.1f}s"
                await session.commit()
                logger.info(
                    f"Destination domain '{target_domain}' rate limited. Rescheduled event {event_id} in {domain_retry_after:.1f}s"
                )
                return _EarlyOutcome(False, f"Domain rate limited: retry in {domain_retry_after:.1f}s")

    # Downstream Circuit Breaker Check (Track 18)
    circuit_key = f"dst_{event.destination_id}" if event.destination_id else f"ep_{endpoint.id}"
    is_probe = False
    if not (has_forwarder or is_tunnel_target) and not force_probe:
        can_dispatch, cooldown_sec, is_probe = await circuit_breaker.acquire_permit(circuit_key)
        if not can_dispatch:
            record_circuit_breaker_short_circuit()
            event.status = EventStatus.RETRYING
            event.next_retry_at = utcnow() + timedelta(seconds=max(cooldown_sec, 1.0))
            event.last_error = f"Circuit breaker OPEN for target (cooldown: {cooldown_sec:.1f}s). Delivery paused."
            await session.commit()
            logger.info(
                f"Target {circuit_key} circuit breaker is OPEN. Fast-rescheduled event {event_id} in {cooldown_sec:.1f}s"
            )
            await broadcaster.broadcast_event(
                user_id=endpoint.user_id,
                event_data={
                    "type": "event_updated",
                    "event_id": event.id,
                    "destination_name": event.destination_name,
                    "status": event.status.value,
                    "attempts_count": event.attempts_count,
                    "max_retries": endpoint.max_retries,
                    "last_status_code": None,
                    "last_error": event.last_error,
                    "latency_ms": 0,
                    "is_success": False,
                    "circuit_state": CircuitState.OPEN.value,
                },
            )
            return _EarlyOutcome(False, f"Circuit breaker OPEN: retry in {cooldown_sec:.1f}s")

    # Destination domain concurrency slot: acquire before the attempt counter
    # increments so a refusal consumes no attempt. The slot releases in the
    # phase-2 `finally` block. (Previously acquired after the counter with a
    # compensating decrement; the net effect is identical.)
    throttling_enabled = getattr(settings, "EGRESS_DOMAIN_THROTTLING_ENABLED", True)
    acquired_domains: list[str] = []
    transferred_to_io = False
    probe_released = False
    try:
        if not (has_forwarder or is_tunnel_target):
            guard_domain = target_domain if throttling_enabled else ""
            if guard_domain:
                slot_acquired = await egress_guard.acquire(guard_domain)
                if not slot_acquired:
                    if is_probe:
                        await circuit_breaker.release_probe_if_in_flight(circuit_key)
                        probe_released = True
                    event.status = EventStatus.RETRYING
                    event.next_retry_at = utcnow() + timedelta(seconds=1.5)
                    event.last_error = f"Destination domain '{target_domain}' concurrent connection cap reached. Rescheduled in 1.5s."
                    await session.commit()
                    logger.info(
                        f"Destination domain '{target_domain}' concurrency cap reached. Rescheduled event {event_id} in 1.5s."
                    )
                    return _EarlyOutcome(
                        False, f"Domain concurrency cap reached for '{target_domain}'"
                    )
                acquired_domains.append(guard_domain)

        event.attempts_count += 1
        attempt_num = event.attempts_count
        # Increment before the transform step: a fail-closed transform failure
        # records this attempt number. The egress concurrency guard decrements
        # the counter again when it refuses a connection slot.

        # Resolve payload transformation rules gated on Pro plan at runtime (M-4)
        user_plan = (
            (endpoint.user.plan or "free").lower()
            if getattr(endpoint, "user", None) is not None
            else "free"
        )
        active_rules = None
        if user_plan == "pro":
            if event.destination and event.destination.parsed_transformation_rules:
                active_rules = event.destination.parsed_transformation_rules
            elif endpoint.parsed_transformation_rules:
                active_rules = endpoint.parsed_transformation_rules

        # Apply transformations if configured without altering raw payload stored in DB
        dispatch_payload = decrypted_content
        was_transformed = False
        if active_rules:
            from app.services.transform import apply_transformations
            has_sensitive_rules = any(
                isinstance(r, dict) and str(r.get("action", "")).lower().strip() in ("remove", "delete", "mask")
                for r in active_rules
            )
            try:
                # Transform large JSON payloads in a worker thread so the
                # event loop stays responsive for other requests.
                dispatch_payload, was_transformed, transform_err = await asyncio.to_thread(
                    apply_transformations, decrypted_content, active_rules
                )
            except Exception as exc:
                dispatch_payload, was_transformed, transform_err = decrypted_content, False, f"Transform rejected: {exc}"
            if transform_err:
                if has_sensitive_rules:
                    if is_probe:
                        await circuit_breaker.release_probe_if_in_flight(circuit_key)
                        probe_released = True
                    fail_closed_res = await _fail_closed_dead_letter(
                        session=session,
                        event=event,
                        endpoint=endpoint,
                        started_at=started_at,
                        perf_start=perf_start,
                        error_msg=f"Transformation failed (fail-closed for remove/mask rule): {transform_err}",
                        reason="transform_error",
                        effective_manual_replay=effective_manual_replay,
                        attempt_number=attempt_num,
                    )
                    return _EarlyOutcome(*fail_closed_res)
                logger.warning(f"Transformation notice for event {event.id}: {transform_err}")

        timeout = endpoint.timeout_sec or settings.DEFAULT_TIMEOUT_SEC

        # OpenTelemetry distributed trace context propagation (Track 28)
        inbound_trace_ctx, _ = extract_or_generate_trace_context(event.headers or {})
        delivery_trace_ctx = create_child_trace_context(inbound_trace_ctx)

        delivery_span = Span(
            name="webhook.deliver",
            trace_id=delivery_trace_ctx.trace_id,
            span_id=delivery_trace_ctx.span_id,
            parent_span_id=delivery_trace_ctx.parent_id,
            kind=3,  # CLIENT
        )
        delivery_span.set_attribute("deadhook.event_id", event.id)
        delivery_span.set_attribute("deadhook.endpoint_id", endpoint.id)
        delivery_span.set_attribute("deadhook.attempt", attempt_num)
        delivery_span.set_attribute("http.url", redact_url_query(target_url))

        forward_headers = prepare_forward_headers(
            event.headers or {},
            event.id,
            attempt_num,
            effective_manual_replay,
            custom_headers=merged_custom_headers,
            trace_context=delivery_trace_ctx,
        )
        if was_transformed:
            # A transformed body no longer matches the provider Content-Type from
            # ingest, so the dispatcher sets the JSON type explicitly.
            forward_headers = {
                k: v for k, v in forward_headers.items() if k.lower() != "content-type"
            }
            forward_headers["X-DeadHook-Transformed"] = "true"
            forward_headers["Content-Type"] = "application/json"

        # Cryptographic Outbound Signing: sign the final dispatch payload with the
        # dedicated signing secret only. The ingest token travels in the URL, so it
        # must never be a signing key.
        signing_secret = endpoint.signing_secret
        if signing_secret is None and endpoint.signing_secret_configured:
            if is_probe:
                await circuit_breaker.release_probe_if_in_flight(circuit_key)
                probe_released = True
            fail_closed_res = await _fail_closed_dead_letter(
                session=session,
                event=event,
                endpoint=endpoint,
                started_at=started_at,
                perf_start=perf_start,
                error_msg="Endpoint signing secret could not be decrypted",
                reason="signing_secret_decrypt_error",
                effective_manual_replay=effective_manual_replay,
                attempt_number=attempt_num,
            )
            return _EarlyOutcome(*fail_closed_res)
        if signing_secret:
            from app.services.signature import generate_deadhook_signature
            forward_headers["X-DeadHook-Signature"] = generate_deadhook_signature(
                dispatch_payload,
                signing_secret,
            )
        else:
            logger.warning(
                "Endpoint '%s' has no signing secret. Outbound delivery is unsigned.",
                endpoint.id,
            )

        attempt_target_url = (
            f"tunnel://{endpoint.slug}"
            if (has_forwarder or is_tunnel_target)
            else redact_url_query(target_url)
        )

        # Mutual TLS (mTLS) Resolution (Track 19) - fail closed if enabled but the
        # context is unavailable or invalid.
        ssl_ctx = None
        mtls_required = False
        mtls_error_detail: Optional[str] = None
        try:
            if event.destination is not None:
                # Never fall back to primary endpoint mTLS credentials for a fan-out destination (H-3).
                if event.destination.mtls_enabled:
                    mtls_required = True
                    dest = event.destination
                    ssl_ctx = await mtls_manager.get_ssl_context_for_target(
                        target_key=f"dst_{dest.id}",
                        cert_pem=dest.mtls_certificate_pem,
                        encrypted_key=dest.mtls_private_key_encrypted,
                        ca_pem=dest.mtls_ca_cert_pem,
                        decrypt_fn=lambda: dest.mtls_private_key,
                    )
            elif endpoint.mtls_enabled:
                mtls_required = True
                ssl_ctx = await mtls_manager.get_ssl_context_for_target(
                    target_key=f"ep_{endpoint.id}",
                    cert_pem=endpoint.mtls_certificate_pem,
                    encrypted_key=endpoint.mtls_private_key_encrypted,
                    ca_pem=endpoint.mtls_ca_cert_pem,
                    decrypt_fn=lambda: endpoint.mtls_private_key,
                )
        except Exception as mtls_exc:
            mtls_error_detail = f"mTLS configuration invalid: {mtls_exc}"
            ssl_ctx = None

        if mtls_required and ssl_ctx is None:
            if is_probe:
                await circuit_breaker.release_probe_if_in_flight(circuit_key)
                probe_released = True
            fail_closed_res = await _fail_closed_dead_letter(
                session=session,
                event=event,
                endpoint=endpoint,
                started_at=started_at,
                perf_start=perf_start,
                error_msg=mtls_error_detail or "mTLS is enabled but client certificate or private key is missing or could not be decrypted",
                reason="mtls_config_error",
                effective_manual_replay=effective_manual_replay,
                attempt_number=attempt_num,
            )
            return _EarlyOutcome(*fail_closed_res)

        snapshot = _DispatchSnapshot(
            event_id=event.id,
            created_at=event.created_at,
            endpoint_id=endpoint.id,
            endpoint_name=endpoint.name,
            endpoint_slug=endpoint.slug,
            endpoint_user_id=endpoint.user_id,
            endpoint_max_retries=endpoint.max_retries,
            destination_id=event.destination_id,
            destination_name=event.destination_name,
            target_url=target_url,
            timeout_sec=timeout,
            circuit_key=circuit_key,
            is_probe=is_probe,
            has_forwarder=has_forwarder,
            is_tunnel_target=is_tunnel_target,
            throttling_enabled=throttling_enabled,
            target_domain=target_domain,
            effective_manual_replay=effective_manual_replay,
            attempt_num=attempt_num,
            started_at=started_at,
            perf_start=perf_start,
            http_method=event.http_method,
            stored_headers=event.headers or {},
            query_params=event.query_params or {},
            dispatch_payload=dispatch_payload,
            forward_headers=forward_headers,
            merged_custom_headers=merged_custom_headers,
            proxy_url=proxy_url,
            ssl_ctx=ssl_ctx,
            delivery_span=delivery_span,
            attempt_target_url=attempt_target_url,
            acquired_domains=acquired_domains,
            lease_expiry=event.next_retry_at,
        )
        transferred_to_io = True
        return snapshot
    finally:
        if not transferred_to_io:
            for dom in acquired_domains:
                egress_guard.release(dom)
            if is_probe and not probe_released:
                try:
                    await circuit_breaker.release_probe_if_in_flight(circuit_key)
                except Exception:
                    pass


async def _execute_dispatch_io(snapshot: _DispatchSnapshot) -> _DispatchIOResult:
    """Phase 2: execute the outbound delivery I/O without any database session.

    The tunnel and HTTP paths only touch in-memory services, Redis-backed
    limiters, DNS, and httpx. Latency and timestamps derive from the phase-1
    `perf_start` so the measured window still covers the full attempt.

    Args:
        snapshot: Gate-checked dispatch inputs from phase 1.

    Returns:
        A `_DispatchIOResult` with the HTTP outcome, ready for phase 3.
    """
    forward_headers = snapshot.forward_headers
    status_code: Optional[int] = None
    resp_headers: Optional[Dict[str, Any]] = None
    resp_body_snippet: Optional[str] = None
    error_msg: Optional[str] = None
    is_success = False
    max_hops = settings.MAX_REDIRECT_HOPS
    timeout = snapshot.timeout_sec
    latency_ms = 0.0
    finished_at = utcnow()
    acquired_domains = snapshot.acquired_domains
    is_probe = snapshot.is_probe
    circuit_key = snapshot.circuit_key
    target_url = snapshot.target_url
    has_forwarder = snapshot.has_forwarder
    is_tunnel_target = snapshot.is_tunnel_target
    throttling_enabled = snapshot.throttling_enabled
    target_domain = snapshot.target_domain
    proxy_url = snapshot.proxy_url
    merged_custom_headers = snapshot.merged_custom_headers

    if has_forwarder or is_tunnel_target:
        if not has_forwarder:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
            status_code = 503
            if settings.PROCESS_MODE != "server" or settings.STATE_BACKEND == "redis":
                error_msg = (
                    "Developer tunnel unavailable: TunnelManager is process-local and cannot route "
                    "across split processes or Redis state backend"
                )
            else:
                error_msg = "No active developer tunnel connected for endpoint"
        else:
            try:
                status_code, resp_body_snippet, error_msg, latency_ms = await tunnel_manager.dispatch_to_tunnel(
                    endpoint_id=snapshot.endpoint_id,
                    event_id=snapshot.event_id,
                    http_method=snapshot.http_method,
                    headers=forward_headers,
                    query_params=snapshot.query_params,
                    raw_payload=snapshot.dispatch_payload,
                    timeout_sec=timeout,
                )
                perf_end = time.perf_counter()
                finished_at = utcnow()
                if latency_ms <= 0:
                    latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
                if status_code and 200 <= status_code < 300:
                    is_success = True
                elif not error_msg and status_code:
                    error_msg = f"HTTP {status_code} from local tunnel target"
            except asyncio.TimeoutError:
                perf_end = time.perf_counter()
                finished_at = utcnow()
                latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
                status_code = None
                error_msg = f"Tunnel delivery timed out after {timeout}s"
            except Exception as exc:
                perf_end = time.perf_counter()
                finished_at = utcnow()
                latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
                status_code = None
                error_msg = f"Tunnel delivery failed: {str(exc)}"
    else:
        try:
            current_target = target_url
            current_method = snapshot.http_method
            current_payload = snapshot.dispatch_payload
            max_hops = settings.MAX_REDIRECT_HOPS

            client_verify = snapshot.ssl_ctx if snapshot.ssl_ctx is not None else get_default_ssl_context()
            # Enforce overall cumulative deadline across redirect hops
            attempt_deadline = time.monotonic() + (timeout * (max_hops + 1))

            client_kwargs: Dict[str, Any] = {
                "timeout": timeout,
                "follow_redirects": False,
                "verify": client_verify,
                "limits": httpx.Limits(max_keepalive_connections=0),
                "trust_env": False,
            }
            try:
                if proxy_url:
                    pinned_proxy_url = await resolve_and_validate_proxy(proxy_url)
                    client_kwargs["proxy"] = pinned_proxy_url

                async with httpx.AsyncClient(**client_kwargs) as client:
                    install_ssrf_network_backend(client)
                    for hop in range(max_hops + 1):
                        remaining_budget = attempt_deadline - time.monotonic()
                        if remaining_budget <= 0:
                            error_msg = f"Dispatch timed out across redirect chain ({max_hops} hops)"
                            break
                        hop_timeout = min(timeout, remaining_budget)

                        async def _execute_hop():
                            resolved = await resolve_and_validate(current_target)
                            # Enforce egress rate and concurrency guard on resolved IP as well (M-8).
                            resolved_ip = (resolved.ip or "").strip().lower()
                            if throttling_enabled and resolved_ip and resolved_ip not in acquired_domains:
                                egress_rpm = getattr(settings, "EGRESS_DOMAIN_RATE_LIMIT_PER_MINUTE", 1200)
                                egress_burst = getattr(settings, "EGRESS_DOMAIN_BURST", 50)
                                ip_allowed, _ = await limiter.acquire(
                                    f"egress_ip_{resolved_ip}", egress_rpm, egress_burst
                                )
                                if not ip_allowed:
                                    record_egress_domain_rate_limit(resolved_ip)
                                    raise _EgressThrottleError(
                                        f"Destination IP '{resolved_ip}' egress rate limit exceeded ({egress_rpm} req/min)"
                                    )
                                if not await egress_guard.acquire(resolved_ip):
                                    raise _EgressThrottleError(
                                        f"Destination IP '{resolved_ip}' concurrent connection cap reached"
                                    )
                                acquired_domains.append(resolved_ip)

                            hop_headers = forward_headers
                            hop_extensions: Dict[str, Any] = {}
                            if proxy_url:
                                if resolved.pinned and urlsplit(current_target).scheme.lower() == "http":
                                    connect_url = resolved.connect_url
                                    hop_headers = {**forward_headers, "host": resolved.host_header}
                                else:
                                    connect_url = current_target
                            else:
                                connect_url = resolved.connect_url
                                if resolved.pinned:
                                    hop_headers = {**forward_headers, "host": resolved.host_header}
                                    if resolved.sni_hostname:
                                        hop_extensions = {"sni_hostname": resolved.sni_hostname}

                            if hop == 0 and snapshot.query_params:
                                parsed_connect = urlsplit(connect_url)
                                target_pairs = parse_qsl(parsed_connect.query, keep_blank_values=True)
                                target_keys = {k for k, _ in target_pairs}
                                merged_pairs = [
                                    (str(k), str(v))
                                    for k, v in snapshot.query_params.items()
                                    if str(k) not in target_keys
                                ] + target_pairs
                                connect_url = urlunsplit(
                                    parsed_connect._replace(query=urlencode(merged_pairs))
                                )

                            req_obj = client.build_request(
                                method=current_method,
                                url=connect_url,
                                headers=hop_headers,
                                params=None,
                                content=current_payload,
                                extensions=hop_extensions,
                            )
                            response = await client.send(req_obj, stream=True)
                            try:
                                sc = response.status_code
                                rh = dict(response.headers)
                                body_chunks = bytearray()
                                # Read raw bytes only. aiter_bytes() decodes
                                # Content-Encoding (for example stacked gzip)
                                # and can expand without bound.
                                body_chunks.extend(
                                    await read_raw_limited(response, 4096)
                                )
                                snippet = (
                                    body_chunks[:4096].decode("utf-8", errors="replace")
                                    if body_chunks
                                    else None
                                )
                                return sc, rh, snippet, response.reason_phrase
                            finally:
                                await response.aclose()

                        try:
                            status_code, resp_headers, resp_body_snippet, reason_phrase = (
                                await asyncio.wait_for(_execute_hop(), timeout=hop_timeout)
                            )
                        except _EgressThrottleError as throttle_err:
                            error_msg = str(throttle_err)
                            break

                        # Validate redirects explicitly with per-hop SSRF check
                        location = next(
                            (v for k, v in (resp_headers or {}).items() if k.lower() == "location"),
                            None,
                        )
                        if (
                            status_code in (301, 302, 303, 307, 308)
                            and location is not None
                        ):
                            if hop >= max_hops:
                                error_msg = f"Exceeded maximum redirect limit ({max_hops} hops)"
                                break
                            next_target = urljoin(current_target, location)

                            # Credential & mTLS Leakage Guardrail
                            orig_origin = _origin_tuple(current_target)
                            next_origin = _origin_tuple(next_target)
                            is_downgrade = orig_origin[0] == "https" and next_origin[0] == "http"
                            if orig_origin != next_origin and snapshot.ssl_ctx is not None:
                                error_msg = (
                                    "Target security validation error: Cross-origin redirect "
                                    "blocked for mTLS-enabled target"
                                )
                                break

                            # Enforce domain rate limit and concurrency guard on redirect target domain
                            next_domain = _normalize_egress_domain(next_target)
                            if next_domain and throttling_enabled:
                                egress_rpm = getattr(settings, "EGRESS_DOMAIN_RATE_LIMIT_PER_MINUTE", 1200)
                                egress_burst = getattr(settings, "EGRESS_DOMAIN_BURST", 50)
                                domain_allowed, domain_retry_after = await limiter.acquire(
                                    f"egress_domain_{next_domain}", egress_rpm, egress_burst
                                )
                                if not domain_allowed:
                                    record_egress_domain_rate_limit(next_domain)
                                    error_msg = f"Redirect target domain '{next_domain}' egress rate limit exceeded ({egress_rpm} req/min)"
                                    break
                                if next_domain not in acquired_domains:
                                    if not await egress_guard.acquire(next_domain):
                                        error_msg = f"Redirect target domain '{next_domain}' concurrent connection cap reached"
                                        break
                                    acquired_domains.append(next_domain)

                            if orig_origin != next_origin or is_downgrade:
                                sensitive_keys = set(_SENSITIVE_REDIRECT_HEADERS)
                                if merged_custom_headers:
                                    sensitive_keys.update(k.lower() for k in merged_custom_headers.keys())
                                forward_headers = {
                                    k: v for k, v in forward_headers.items()
                                    if k.lower() not in sensitive_keys
                                    and not is_sensitive_key(k)
                                    and k.lower() != "x-deadhook-signature"
                                }

                            if status_code == 303:
                                current_method = "GET"
                                current_payload = b""
                                forward_headers = {
                                    k: v for k, v in forward_headers.items()
                                    if k.lower() not in ("content-type", "content-length")
                                }

                            current_target = next_target
                            continue

                        if 200 <= status_code < 300:
                            is_success = True
                        else:
                            error_msg = f"HTTP {status_code}: {reason_phrase}"
                        break

                    perf_end = time.perf_counter()
                    finished_at = utcnow()
                    latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
            finally:
                for dom in acquired_domains:
                    egress_guard.release(dom)

        except ValueError as val_err:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
            error_msg = f"Target security validation error: {str(val_err)}"
            logger.warning(f"SSRF guard blocked delivery for event {snapshot.event_id}: {val_err}")
        except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError):
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
            error_msg = f"Delivery timed out after {timeout}s"
        except ssl.SSLError as ssl_err:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
            error_msg = f"mTLS handshake error: {str(ssl_err)}"
        except httpx.RequestError as exc:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
            error_msg = f"Network connection error: {str(exc)}"
        except Exception as exc:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - snapshot.perf_start) * 1000, 2)
            error_msg = f"Unexpected dispatcher error: {str(exc)}"
            if is_probe:
                await circuit_breaker.release_probe_if_in_flight(circuit_key)

    return _DispatchIOResult(
        status_code=status_code,
        resp_headers=resp_headers,
        resp_body_snippet=resp_body_snippet,
        error_msg=error_msg,
        is_success=is_success,
        latency_ms=latency_ms,
        finished_at=finished_at,
    )


async def _persist_dispatch_outcome(
    session: AsyncSession,
    snapshot: _DispatchSnapshot,
    io: _DispatchIOResult,
    enforce_fence: bool,
) -> Tuple[bool, Optional[str]]:
    """Phase 3: persist the attempt, transition the event, run post-commit effects.

    With `enforce_fence` (the detached path), the row is re-read first and the
    outcome is written only when the row still exists and its status is
    PENDING or RETRYING. A concurrent retention delete or sweeper transition
    wins and the in-flight outcome is dropped.

    Args:
        session: Database session; a fresh short session on the detached path.
        snapshot: Phase-1 snapshot with event and endpoint identity.
        io: Phase-2 I/O outcome.
        enforce_fence: Re-verify the `(id, created_at)` status fence first.

    Returns:
        (is_success: bool, error_message: Optional[str])
    """
    attempt_num = snapshot.attempt_num
    circuit_key = snapshot.circuit_key
    target_url = snapshot.target_url
    status_code = io.status_code
    resp_headers = io.resp_headers
    resp_body_snippet = io.resp_body_snippet
    error_msg = io.error_msg
    is_success = io.is_success
    latency_ms = io.latency_ms

    stmt = select(WebhookEvent).where(
        WebhookEvent.id == snapshot.event_id,
        WebhookEvent.created_at == snapshot.created_at,
    )
    if enforce_fence:
        stmt = stmt.with_for_update()

    event = (await session.execute(stmt)).scalar_one_or_none()
    if event is None:
        logger.warning(
            "Event %s was deleted during dispatch; dropping delivery outcome.",
            snapshot.event_id,
        )
        return False, "Event deleted during dispatch"

    if enforce_fence and (
        event.status not in (EventStatus.PENDING, EventStatus.RETRYING)
        or event.next_retry_at != snapshot.lease_expiry
    ):
        logger.info(
            "Event %s left the dispatchable state during dispatch (%s, lease=%s); "
            "dropping delivery outcome.",
            snapshot.event_id,
            event.status,
            event.next_retry_at,
        )
        return False, "Event state changed during dispatch"

    # Record delivery attempt
    attempt = DeliveryAttempt(
        event_id=snapshot.event_id,
        event_created_at=snapshot.created_at,
        attempt_number=attempt_num,
        target_url=snapshot.attempt_target_url,
        started_at=snapshot.started_at,
        finished_at=io.finished_at,
        latency_ms=io.latency_ms,
        response_status_code=io.status_code,
        response_headers=redact_headers(io.resp_headers) if io.resp_headers is not None else None,
        response_body=io.resp_body_snippet,
        error_message=io.error_msg,
        is_success=io.is_success,
        is_manual_replay=snapshot.effective_manual_replay,
    )
    session.add(attempt)

    # Classify status code class and record delivery attempt metric
    if status_code is not None:
        if 200 <= status_code < 300:
            status_code_class = "2xx"
        elif 400 <= status_code < 500:
            status_code_class = "4xx"
        elif 500 <= status_code < 600:
            status_code_class = "5xx"
        else:
            status_code_class = str(status_code)
    elif "Target security validation error" in (error_msg or ""):
        status_code_class = "security_error"
    elif "mTLS handshake error" in (error_msg or ""):
        status_code_class = "tls_error"
    elif "timed out" in (error_msg or ""):
        status_code_class = "timeout"
    elif "Network connection error" in (error_msg or ""):
        status_code_class = "network_error"
    else:
        status_code_class = "error"

    record_delivery_attempt(
        status_code_class=status_code_class,
        is_success=is_success,
        is_manual_replay=snapshot.effective_manual_replay,
        latency_sec=latency_ms / 1000.0,
    )

    # State Transition Logic
    event.last_status_code = status_code
    event.last_error = error_msg
    event.attempts_count = attempt_num

    # Deferred post-commit side effects, collected during the transition.
    dead_letter_alert_args: Optional[Tuple[Any, ...]] = None
    retry_execute_at: Optional[float] = None

    if is_success:
        event.status = EventStatus.DELIVERED
        event.next_retry_at = None
        logger.info(
            f"Event {snapshot.event_id} successfully delivered to {redact_url_query(target_url)} ({latency_ms}ms)"
        )
    else:
        # Determine if failure is retryable
        # 4xx client errors (except 429 Too Many Requests) are permanent rejections by downstream
        is_permanent_4xx = (status_code is not None) and (400 <= status_code < 500) and (status_code != 429)

        alert_name = (
            f"{snapshot.endpoint_name} [{snapshot.destination_name}]"
            if snapshot.destination_name
            else snapshot.endpoint_name
        )

        if is_permanent_4xx:
            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            record_dead_letter(reason="permanent_4xx")
            logger.warning(f"Event {snapshot.event_id} moved to DEAD_LETTER (non-retryable HTTP {status_code})")
            dead_letter_alert_args = (
                snapshot.event_id, alert_name, target_url, attempt_num, status_code,
                error_msg, snapshot.circuit_key,
            )
        elif event.attempts_count >= snapshot.endpoint_max_retries:
            # Retries exhausted
            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            record_dead_letter(reason="exhausted_retries")
            logger.warning(
                f"Event {snapshot.event_id} moved to DEAD_LETTER (exhausted {snapshot.endpoint_max_retries} retries)"
            )
            dead_letter_alert_args = (
                snapshot.event_id, alert_name, target_url, attempt_num, status_code,
                error_msg, snapshot.circuit_key,
            )
        else:
            # Schedule next retry with exponential backoff & jitter
            delay_sec = calculate_next_backoff(event.attempts_count)
            target_retry_at = utcnow() + timedelta(seconds=delay_sec)
            event.next_retry_at = target_retry_at
            event.status = EventStatus.RETRYING
            retry_execute_at = target_retry_at.timestamp()
            logger.info(
                f"Event {snapshot.event_id} scheduled for retry #{attempt_num + 1} in {delay_sec}s "
                f"(Reason: {error_msg})"
            )

    await session.commit()

    # ---- Post-commit effects. No database connection is required past this
    # point, so alert POSTs and broker calls cannot block persistence.

    # Downstream Circuit Breaker Feedback (Track 18)
    cb_state_val = None
    if not (snapshot.has_forwarder or snapshot.is_tunnel_target):
        if is_success:
            cb_res = await circuit_breaker.record_result(circuit_key, is_success=True)
        else:
            is_circuit_err = (
                (status_code is not None and 500 <= status_code < 600)
                or ("timed out" in (error_msg or "").lower())
                or ("network connection error" in (error_msg or "").lower())
                or ("connection error" in (error_msg or "").lower())
            )
            cb_res = await circuit_breaker.record_result(
                circuit_key, is_success=False, is_circuit_error=is_circuit_err
            )
            if is_circuit_err and cb_res and cb_res.get("tripped"):
                record_circuit_breaker_trip()
        cb_state_val = cb_res.get("state") if cb_res else None

    # Rolling latency SLA feedback (Track 22). Moving the sample (and a
    # possible breach-alert POST) after the commit keeps the persist
    # transaction free of outbound HTTP.
    await latency_sla.record(
        circuit_key,
        latency_ms,
        target_url=target_url,
        endpoint_name=(
            f"{snapshot.endpoint_name} [{snapshot.destination_name}]"
            if snapshot.destination_name
            else snapshot.endpoint_name
        ),
    )

    if dead_letter_alert_args is not None:
        _schedule_dead_letter_alert(*dead_letter_alert_args)

    if retry_execute_at is not None:
        broker = get_queue_broker()
        await broker.enqueue_retry(snapshot.event_id, retry_execute_at)

    # Broadcast real-time delivery attempt update to web dashboard
    await broadcaster.broadcast_event(
        user_id=snapshot.endpoint_user_id,
        event_data={
            "type": "event_updated",
            "event_id": snapshot.event_id,
            "destination_name": snapshot.destination_name,
            "status": event.status.value,
            "attempts_count": attempt_num,
            "max_retries": snapshot.endpoint_max_retries,
            "last_status_code": status_code,
            "last_error": error_msg,
            "latency_ms": latency_ms,
            "is_success": is_success,
            "circuit_state": cb_state_val,
        },
    )

    if tunnel_manager.has_active_monitors(snapshot.endpoint_id):
        await tunnel_manager.broadcast_monitor_event(
            snapshot.endpoint_id,
            {
                "event_id": snapshot.event_id,
                "attempt_number": attempt_num,
                "status": event.status.value,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "is_success": is_success,
                "error": error_msg,
            },
        )

    # Export OpenTelemetry delivery span
    snapshot.delivery_span.set_attribute("http.status_code", status_code or 0)
    if is_success:
        snapshot.delivery_span.set_status("OK")
    else:
        snapshot.delivery_span.set_status("ERROR", error_msg)
    snapshot.delivery_span.finish()
    otlp_exporter.record_span(snapshot.delivery_span)

    return is_success, error_msg


async def dispatch_event(
    session: AsyncSession,
    event_id: str,
    is_manual_replay: bool = False,
    force_probe: bool = False,
) -> Tuple[bool, Optional[str]]:
    """Backward-compatible dispatch entry point that keeps the caller's session.

    Legacy behavior: the passed session stays open across the outbound I/O.
    Production call paths use `dispatch_event_detached`, which holds no
    database connection during delivery. `dispatch_event` skips the status
    fence to preserve the exact pre-refactor persist semantics for tests.

    Returns:
        (is_success: bool, error_message: Optional[str])
    """
    loaded = await _load_dispatch_snapshot(session, event_id, is_manual_replay, force_probe)
    if isinstance(loaded, _EarlyOutcome):
        return loaded.success, loaded.error_message
    io_started = False
    probe_resolved = False
    try:
        io_started = True
        io_result = await _execute_dispatch_io(loaded)
        res = await _persist_dispatch_outcome(session, loaded, io_result, enforce_fence=False)
        probe_resolved = True
        return res
    finally:
        if not io_started:
            for dom in loaded.acquired_domains:
                egress_guard.release(dom)
        if loaded.is_probe and not probe_resolved and not (loaded.has_forwarder or loaded.is_tunnel_target):
            try:
                await circuit_breaker.release_probe_if_in_flight(loaded.circuit_key)
            except Exception:
                pass


async def dispatch_event_detached(
    event_id: str,
    is_manual_replay: bool = False,
    force_probe: bool = False,
) -> Tuple[bool, Optional[str]]:
    """Dispatch one event with two short sessions and zero DB held during I/O.

    Phase 1 loads and gates the event in its own session. Phase 2 runs the
    outbound delivery without any database connection. Phase 3 persists the
    outcome in a fresh session after re-verifying the `(id, created_at)` and
    status fence, so a concurrent retention delete or sweeper transition wins
    over an in-flight delivery instead of resurrecting a stale row.

    Returns:
        (is_success: bool, error_message: Optional[str])
    """
    from app.database import AsyncSessionLocal

    async with AsyncSessionLocal() as snapshot_session:
        loaded = await _load_dispatch_snapshot(
            snapshot_session, event_id, is_manual_replay, force_probe
        )
    if isinstance(loaded, _EarlyOutcome):
        return loaded.success, loaded.error_message

    io_started = False
    probe_resolved = False
    try:
        io_started = True
        io_result = await _execute_dispatch_io(loaded)

        async with AsyncSessionLocal() as persist_session:
            success, err = await _persist_dispatch_outcome(
                persist_session, loaded, io_result, enforce_fence=True
            )
        # Only mark probe_resolved when Phase 3 did not abort on a fence check
        if err not in ("Event deleted during dispatch", "Event state changed during dispatch"):
            probe_resolved = True
        return success, err
    finally:
        if not io_started:
            for dom in loaded.acquired_domains:
                egress_guard.release(dom)
        if loaded.is_probe and not probe_resolved and not (loaded.has_forwarder or loaded.is_tunnel_target):
            try:
                await circuit_breaker.release_probe_if_in_flight(loaded.circuit_key)
            except Exception:
                pass
