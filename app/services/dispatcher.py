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
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, Tuple
from urllib.parse import urljoin, urlsplit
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
from app.services.redaction import redact_headers
from app.services.ssrf import resolve_and_validate, resolve_and_validate_proxy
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
    "trailers",
    "transfer-encoding",
    "upgrade",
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
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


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
        target_url=endpoint.target_url,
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
    await send_dead_letter_alert(
        event.id,
        endpoint.name,
        endpoint.target_url,
        attempt.attempt_number,
        None,
        error_msg,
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

    for key, value in original_headers.items():
        k_lower = key.lower()
        if k_lower not in DISALLOWED_FORWARD_HEADERS and not k_lower.startswith("x-deadhook-"):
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
            "trailers",
        }
        for k, v in custom_headers.items():
            if k.lower() not in disallowed_custom and not k.lower().startswith("x-deadhook-"):
                _set_header(k, str(v))

    return {k: v for k, v in headers_by_lower.values()}


async def dispatch_event(
    session: AsyncSession,
    event_id: str,
    is_manual_replay: bool = False,
    force_probe: bool = False,
) -> Tuple[bool, Optional[str]]:
    """Executes one delivery attempt for one event.

    The gate order matters. The event filter drops unwanted events before
    the rate limiter spends a token. The circuit breaker check precedes the
    attempt counter increment, so a refused attempt consumes no retry. The
    caller must hold the delivery lease already.

    Returns:
        (is_success: bool, error_message: Optional[str])
    """
    # Query event and related endpoint and destination
    query = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(
            selectinload(WebhookEvent.endpoint),
            selectinload(WebhookEvent.destination),
        )
    )
    res = await session.execute(query)
    event = res.scalar_one_or_none()

    if not event:
        logger.error(f"Cannot dispatch non-existent event: {event_id}")
        return False, "Event not found"

    endpoint = event.endpoint
    if not endpoint:
        logger.error(f"Cannot dispatch event {event_id}: Endpoint not found")
        return False, "Endpoint not found"

    effective_manual_replay = is_manual_replay or bool(
        getattr(event, "manual_replay_count", 0) and event.manual_replay_count > 0
    )
    # A manual replay bypasses the terminal-state guard and the event filter.
    # The row's own replay flag must count here, not only the call flag.

    if not endpoint.is_active:
        logger.warning(f"Endpoint {endpoint.slug} is inactive. Skipping dispatch for {event_id}")
        return False, "Endpoint inactive"

    if event.destination and not event.destination.is_active:
        logger.warning(f"Destination {event.destination.name} is inactive. Skipping dispatch for {event_id}")
        return False, "Destination inactive"

    if not effective_manual_replay and event.status in (
        EventStatus.DELIVERED,
        EventStatus.DEAD_LETTER,
        EventStatus.FILTERED,
    ):
        logger.info(f"Skipping dispatch for event {event_id}: already in terminal state {event.status}")
        return True, f"Event already in terminal state: {event.status}"

    started_at = utcnow()
    perf_start = time.perf_counter()

    # Fail closed on payload integrity verification failure
    try:
        decrypted_content = decrypt_payload(event.raw_payload)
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
            target_url=endpoint.target_url,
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
        await send_dead_letter_alert(
            event.id,
            endpoint.name,
            endpoint.target_url,
            attempt.attempt_number,
            None,
            integrity_err,
        )
        return False, integrity_err

    # Egress proxy resolution and fail-closed integrity check (Track 21)
    proxy_url: Optional[str] = None
    if endpoint.egress_proxy_url_encrypted:
        try:
            proxy_url = decrypt_value(endpoint.egress_proxy_url_encrypted)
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
                target_url=endpoint.target_url,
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
            await send_dead_letter_alert(
                event.id,
                endpoint.name,
                endpoint.target_url,
                attempt.attempt_number,
                None,
                integrity_err,
            )
            return False, integrity_err

    # Event Filtering Gate: Drop unwanted events before rate limiting and delivery attempts
    if not is_manual_replay:
        should_drop, filter_reason = evaluate_event_filter(
            endpoint=endpoint,
            headers=event.headers or {},
            payload=decrypted_content,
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
            return True, filter_reason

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
        return False, f"Rate limited: retry in {retry_after:.1f}s"

    # Resolve target URL and custom headers (destination overrides endpoint defaults if fan-out event)
    try:
        ep_custom_headers = endpoint.decrypt_custom_headers_strict()
        if event.destination:
            target_url = event.destination.target_url
            dest_custom_headers = event.destination.decrypt_custom_headers_strict()
            merged_custom_headers = {**ep_custom_headers, **dest_custom_headers} if dest_custom_headers else ep_custom_headers
        else:
            target_url = endpoint.target_url
            merged_custom_headers = ep_custom_headers
    except PayloadIntegrityError as pie:
        return await _fail_closed_dead_letter(
            session=session,
            event=event,
            endpoint=endpoint,
            started_at=started_at,
            perf_start=perf_start,
            error_msg=f"Custom headers decryption failed: {pie}",
            reason="custom_headers_integrity_error",
            effective_manual_replay=effective_manual_replay,
        )

    is_tunnel_target = (target_url == "tunnel" or target_url.startswith("tunnel://"))
    has_forwarder = tunnel_manager.has_active_forwarder(endpoint.id)

    # Destination Domain Global Egress Rate Limiting (Track 27: DDoS Defense)
    target_domain = ""
    if not (has_forwarder or is_tunnel_target):
        target_domain = (urlsplit(target_url).hostname or "").lower()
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
                return False, f"Domain rate limited: retry in {domain_retry_after:.1f}s"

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
            return False, f"Circuit breaker OPEN: retry in {cooldown_sec:.1f}s"

    event.attempts_count += 1
    attempt_num = event.attempts_count
    # Increment before the transform step: a fail-closed transform failure
    # records this attempt number. The egress concurrency guard decrements
    # the counter again when it refuses a connection slot.

    # Resolve payload transformation rules (destination rules take priority if present)
    active_rules = None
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
            dispatch_payload, was_transformed, transform_err = apply_transformations(decrypted_content, active_rules)
        except Exception as exc:
            dispatch_payload, was_transformed, transform_err = decrypted_content, False, f"Transform rejected: {exc}"
        if transform_err:
            if has_sensitive_rules:
                if is_probe:
                    await circuit_breaker.release_probe_if_in_flight(circuit_key)
                return await _fail_closed_dead_letter(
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
    delivery_span.set_attribute("http.url", target_url)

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
        return await _fail_closed_dead_letter(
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

    status_code: Optional[int] = None
    resp_headers: Optional[Dict[str, Any]] = None
    resp_body_snippet: Optional[str] = None
    error_msg: Optional[str] = None
    is_success = False

    attempt_target_url = f"tunnel://{endpoint.slug}" if (has_forwarder or is_tunnel_target) else target_url

    if has_forwarder or is_tunnel_target:
        if not has_forwarder:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)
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
                    endpoint_id=endpoint.id,
                    event_id=event.id,
                    http_method=event.http_method,
                    headers=forward_headers,
                    query_params=event.query_params or {},
                    raw_payload=dispatch_payload,
                    timeout_sec=timeout,
                )
                perf_end = time.perf_counter()
                finished_at = utcnow()
                if latency_ms <= 0:
                    latency_ms = round((perf_end - perf_start) * 1000, 2)
                if status_code and 200 <= status_code < 300:
                    is_success = True
                elif not error_msg and status_code:
                    error_msg = f"HTTP {status_code} from local tunnel target"
            except asyncio.TimeoutError:
                perf_end = time.perf_counter()
                finished_at = utcnow()
                latency_ms = round((perf_end - perf_start) * 1000, 2)
                status_code = None
                error_msg = f"Tunnel delivery timed out after {timeout}s"
            except Exception as exc:
                perf_end = time.perf_counter()
                finished_at = utcnow()
                latency_ms = round((perf_end - perf_start) * 1000, 2)
                status_code = None
                error_msg = f"Tunnel delivery failed: {str(exc)}"
    else:
        try:
            current_target = target_url
            max_hops = settings.MAX_REDIRECT_HOPS

            # Mutual TLS (mTLS) Resolution (Track 19) - fail closed if enabled but context is None
            ssl_ctx = None
            mtls_required = False
            if event.destination and event.destination.mtls_enabled:
                mtls_required = True
                ssl_ctx = mtls_manager.get_ssl_context(
                    target_key=f"dst_{event.destination.id}",
                    cert_pem=event.destination.mtls_certificate_pem,
                    key_pem=event.destination.mtls_private_key,
                    ca_pem=event.destination.mtls_ca_cert_pem,
                )
            elif endpoint.mtls_enabled:
                mtls_required = True
                ssl_ctx = mtls_manager.get_ssl_context(
                    target_key=f"ep_{endpoint.id}",
                    cert_pem=endpoint.mtls_certificate_pem,
                    key_pem=endpoint.mtls_private_key,
                    ca_pem=endpoint.mtls_ca_cert_pem,
                )

            if mtls_required and ssl_ctx is None:
                if is_probe:
                    await circuit_breaker.release_probe_if_in_flight(circuit_key)
                return await _fail_closed_dead_letter(
                    session=session,
                    event=event,
                    endpoint=endpoint,
                    started_at=started_at,
                    perf_start=perf_start,
                    error_msg="mTLS is enabled but client certificate or private key is missing or could not be decrypted",
                    reason="mtls_config_error",
                    effective_manual_replay=effective_manual_replay,
                    attempt_number=attempt_num,
                )

            client_verify = ssl_ctx if ssl_ctx is not None else get_default_ssl_context()
            # Enforce overall cumulative deadline across redirect hops
            attempt_deadline = time.monotonic() + (timeout * (max_hops + 1))

            client_kwargs: Dict[str, Any] = {
                "timeout": timeout,
                "follow_redirects": False,
                "verify": client_verify,
            }
            if proxy_url:
                pinned_proxy_url = await resolve_and_validate_proxy(proxy_url)
                client_kwargs["proxy"] = pinned_proxy_url

            throttling_enabled = getattr(settings, "EGRESS_DOMAIN_THROTTLING_ENABLED", True)
            guard_domain = target_domain if throttling_enabled else ""
            acquired_domains: list[str] = []
            if guard_domain:
                slot_acquired = await egress_guard.acquire(guard_domain)
                if not slot_acquired:
                    if is_probe:
                        await circuit_breaker.release_probe_if_in_flight(circuit_key)
                    event.attempts_count = max(0, event.attempts_count - 1)
                    event.status = EventStatus.RETRYING
                    event.next_retry_at = utcnow() + timedelta(seconds=1.5)
                    event.last_error = f"Destination domain '{target_domain}' concurrent connection cap reached. Rescheduled in 1.5s."
                    await session.commit()
                    logger.info(
                        f"Destination domain '{target_domain}' concurrency cap reached. Rescheduled event {event_id} in 1.5s."
                    )
                    return False, f"Domain concurrency cap reached for '{target_domain}'"
                acquired_domains.append(guard_domain)

            try:
                async with httpx.AsyncClient(**client_kwargs) as client:
                    for hop in range(max_hops + 1):
                        if (attempt_deadline - time.monotonic()) <= 0:
                            error_msg = f"Dispatch timed out across redirect chain ({max_hops} hops)"
                            break
                        resolved = await resolve_and_validate(current_target)
                        hop_headers = forward_headers
                        hop_extensions: Dict[str, Any] = {}
                        if proxy_url:
                            # For http:// targets under an egress proxy, use the pinned IP URL with Host header.
                            # Residual risk: https:// targets over proxy keep hostname for CONNECT/TLS SNI.
                            if resolved.pinned and urlsplit(current_target).scheme.lower() == "http":
                                connect_url = resolved.connect_url
                                hop_headers = {**forward_headers, "host": resolved.host_header}
                            else:
                                connect_url = current_target
                        else:
                            connect_url = resolved.connect_url
                            if resolved.pinned:
                                # Connect to the validated IP address.
                                # Host and TLS SNI keep the logical hostname.
                                hop_headers = {**forward_headers, "host": resolved.host_header}
                                if resolved.sni_hostname:
                                    hop_extensions = {"sni_hostname": resolved.sni_hostname}

                        # One send path for production and for tests: a prepared
                        # request with a bounded streaming read. Tests patch
                        # httpx.AsyncClient.send and return a real httpx.Response.
                        req_obj = client.build_request(
                            method=event.http_method,
                            url=connect_url,
                            headers=hop_headers,
                            params=event.query_params or {} if hop == 0 else {},
                            content=dispatch_payload,
                            extensions=hop_extensions,
                        )
                        response = await client.send(req_obj, stream=True)
                        try:
                            status_code = response.status_code
                            resp_headers = dict(response.headers)
                            body_chunks = bytearray()
                            # Keep only a bounded response body snippet. An
                            # unbounded read could exhaust worker memory on a
                            # large target response.
                            async for chunk in response.aiter_bytes():
                                body_chunks.extend(chunk)
                                if len(body_chunks) >= 4096:
                                    break
                            resp_body_snippet = body_chunks[:4096].decode("utf-8", errors="replace") if body_chunks else None
                        finally:
                            await response.aclose()

                        # Validate redirects explicitly with per-hop SSRF check
                        if 300 <= status_code < 400 and "location" in response.headers:
                            if hop >= max_hops:
                                error_msg = f"Exceeded maximum redirect limit ({max_hops} hops)"
                                break
                            location = response.headers["location"]
                            next_target = urljoin(current_target, location)

                            # Enforce domain rate limit and concurrency guard on redirect target domain
                            next_domain = (urlsplit(next_target).hostname or "").lower()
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

                            # Credential Leakage Guardrail: Strip auth and signature headers on
                            # cross-origin redirects or any https->http downgrade.
                            orig_origin = _origin_tuple(current_target)
                            next_origin = _origin_tuple(next_target)
                            is_downgrade = orig_origin[0] == "https" and next_origin[0] == "http"
                            if orig_origin != next_origin or is_downgrade:
                                sensitive_keys = set(_SENSITIVE_REDIRECT_HEADERS)
                                if merged_custom_headers:
                                    sensitive_keys.update(k.lower() for k in merged_custom_headers.keys())
                                forward_headers = {
                                    k: v for k, v in forward_headers.items()
                                    if k.lower() not in sensitive_keys
                                }

                            current_target = next_target
                            continue

                        if 200 <= status_code < 300:
                            is_success = True
                        else:
                            error_msg = f"HTTP {status_code}: {response.reason_phrase}"
                        break

                    perf_end = time.perf_counter()
                    finished_at = utcnow()
                    latency_ms = round((perf_end - perf_start) * 1000, 2)
            finally:
                for dom in acquired_domains:
                    egress_guard.release(dom)

        except ValueError as val_err:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)
            error_msg = f"Target security validation error: {str(val_err)}"
            logger.warning(f"SSRF guard blocked delivery for event {event_id}: {val_err}")
        except httpx.TimeoutException:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)
            error_msg = f"Delivery timed out after {timeout}s"
        except ssl.SSLError as ssl_err:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)
            error_msg = f"mTLS handshake error: {str(ssl_err)}"
        except httpx.RequestError as exc:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)
            error_msg = f"Network connection error: {str(exc)}"
        except Exception as exc:
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)
            error_msg = f"Unexpected dispatcher error: {str(exc)}"
            if is_probe:
                await circuit_breaker.release_probe_if_in_flight(circuit_key)

    # Record delivery attempt
    attempt = DeliveryAttempt(
        event_id=event.id,
        event_created_at=event.created_at,
        attempt_number=attempt_num,
        target_url=attempt_target_url,
        started_at=started_at,
        finished_at=finished_at,
        latency_ms=latency_ms,
        response_status_code=status_code,
        response_headers=redact_headers(resp_headers) if resp_headers is not None else None,
        response_body=resp_body_snippet,
        error_message=error_msg,
        is_success=is_success,
        is_manual_replay=effective_manual_replay,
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
        is_manual_replay=effective_manual_replay,
        latency_sec=latency_ms / 1000.0,
    )

    # Rolling latency SLA feedback (Track 22). This never blocks the delivery:
    # it appends one sample and, on a new breach, awaits one alert POST.
    await latency_sla.record(
        circuit_key,
        latency_ms,
        target_url=target_url,
        endpoint_name=(
            f"{endpoint.name} [{event.destination_name}]" if event.destination_name else endpoint.name
        ),
    )

    # State Transition Logic
    event.last_status_code = status_code
    event.last_error = error_msg

    # Downstream Circuit Breaker Feedback (Track 18)
    cb_state_val = None
    if not (has_forwarder or is_tunnel_target):
        if is_success:
            await circuit_breaker.record_result(circuit_key, is_success=True)
        else:
            is_circuit_err = (
                (status_code is not None and 500 <= status_code < 600)
                or ("timed out" in (error_msg or "").lower())
                or ("network connection error" in (error_msg or "").lower())
                or ("connection error" in (error_msg or "").lower())
            )
            await circuit_breaker.record_result(circuit_key, is_success=False, is_circuit_error=is_circuit_err)
            if is_circuit_err:
                cb_info = await circuit_breaker.get_status(circuit_key)
                if cb_info.get("state") == CircuitState.OPEN.value:
                    record_circuit_breaker_trip()
        cb_info = await circuit_breaker.get_status(circuit_key)
        cb_state_val = cb_info.get("state")

    if is_success:
        event.status = EventStatus.DELIVERED
        event.next_retry_at = None
        logger.info(f"Event {event.id} successfully delivered to {target_url} ({latency_ms}ms)")
    else:
        # Determine if failure is retryable
        # 4xx client errors (except 429 Too Many Requests) are permanent rejections by downstream
        is_permanent_4xx = (status_code is not None) and (400 <= status_code < 500) and (status_code != 429)

        alert_name = f"{endpoint.name} [{event.destination_name}]" if event.destination_name else endpoint.name

        if is_permanent_4xx:
            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            record_dead_letter(reason="permanent_4xx")
            logger.warning(f"Event {event.id} moved to DEAD_LETTER (non-retryable HTTP {status_code})")
            await send_dead_letter_alert(
                event.id, alert_name, target_url, attempt_num, status_code, error_msg
            )
        elif event.attempts_count >= endpoint.max_retries:
            # Retries exhausted
            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            record_dead_letter(reason="exhausted_retries")
            logger.warning(f"Event {event.id} moved to DEAD_LETTER (exhausted {endpoint.max_retries} retries)")
            await send_dead_letter_alert(
                event.id, alert_name, target_url, attempt_num, status_code, error_msg
            )
        else:
            # Schedule next retry with exponential backoff & jitter
            delay_sec = calculate_next_backoff(event.attempts_count)
            target_retry_at = utcnow() + timedelta(seconds=delay_sec)
            event.next_retry_at = target_retry_at
            event.status = EventStatus.RETRYING
            logger.info(
                f"Event {event.id} scheduled for retry #{attempt_num + 1} in {delay_sec}s "
                f"(Reason: {error_msg})"
            )
            # Enqueue to Redis retry sorted set if Redis broker is active
            broker = get_queue_broker()
            await broker.enqueue_retry(event.id, target_retry_at.timestamp())

    await session.commit()

    # Broadcast real-time delivery attempt update to web dashboard
    await broadcaster.broadcast_event(
        user_id=endpoint.user_id,
        event_data={
            "type": "event_updated",
            "event_id": event.id,
            "destination_name": event.destination_name,
            "status": event.status.value,
            "attempts_count": attempt_num,
            "max_retries": endpoint.max_retries,
            "last_status_code": status_code,
            "last_error": error_msg,
            "latency_ms": latency_ms,
            "is_success": is_success,
            "circuit_state": cb_state_val,
        },
    )

    if tunnel_manager.has_active_monitors(endpoint.id):
        await tunnel_manager.broadcast_monitor_event(
            endpoint.id,
            {
                "event_id": event.id,
                "attempt_number": attempt_num,
                "status": event.status.value,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "is_success": is_success,
                "error": error_msg,
            },
        )

    # Export OpenTelemetry delivery span
    delivery_span.set_attribute("http.status_code", status_code or 0)
    if is_success:
        delivery_span.set_status("OK")
    else:
        delivery_span.set_status("ERROR", error_msg)
    delivery_span.finish()
    otlp_exporter.record_span(delivery_span)

    return is_success, error_msg
