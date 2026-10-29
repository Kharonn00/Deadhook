import logging
import random
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, Tuple
from urllib.parse import urljoin
import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import settings
from app.models import WebhookEvent, Endpoint, DeliveryAttempt, EventStatus, utcnow
from app.services.alert import send_dead_letter_alert
from app.services.limiter import limiter
from app.services.crypto import decrypt_payload, PayloadIntegrityError
from app.services.ssrf import validate_target_url
from app.services.filter import evaluate_event_filter
from app.services.queue import get_queue_broker
from app.services.metrics import (
    record_delivery_attempt,
    record_dead_letter,
    record_rate_limit_exceeded,
    record_event_filtered,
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


def prepare_forward_headers(
    original_headers: Dict[str, Any],
    event_id: str,
    attempt_number: int,
    is_manual_replay: bool,
) -> Dict[str, str]:
    """Prepares sanitized headers for forwarding, preserving provider webhook signatures."""
    clean_headers = {}
    for key, value in original_headers.items():
        k_lower = key.lower()
        if k_lower not in DISALLOWED_FORWARD_HEADERS and not k_lower.startswith("x-deadhook-"):
            clean_headers[key] = str(value)

    # Attach DeadHook tracing headers
    clean_headers["X-DeadHook-Event-ID"] = event_id
    clean_headers["X-DeadHook-Attempt"] = str(attempt_number)
    clean_headers["X-DeadHook-Delivery"] = "manual_replay" if is_manual_replay else "live"
    return clean_headers


async def dispatch_event(
    session: AsyncSession,
    event_id: str,
    is_manual_replay: bool = False,
) -> Tuple[bool, Optional[str]]:
    """Executes a single delivery attempt for the given WebhookEvent.
    
    Returns:
        (is_success: bool, error_message: Optional[str])
    """
    # Query event and related endpoint
    query = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(selectinload(WebhookEvent.endpoint))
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

    if not endpoint.is_active:
        logger.warning(f"Endpoint {endpoint.slug} is inactive. Skipping dispatch for {event_id}")
        return False, "Endpoint inactive"

    if not is_manual_replay and event.status in (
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
            is_manual_replay=is_manual_replay,
        )
        session.add(attempt)
        await session.commit()
        record_delivery_attempt(
            status_code_class="integrity_error",
            is_success=False,
            is_manual_replay=is_manual_replay,
            latency_sec=latency_ms / 1000.0,
        )
        record_dead_letter(reason="integrity_error")
        await send_dead_letter_alert(event, endpoint, attempt)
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

    # Token Bucket Rate Limiting per Endpoint
    rpm = getattr(endpoint, "rate_limit_per_minute", 60) or 60
    burst = getattr(endpoint, "rate_limit_burst", 10) or 10
    allowed, retry_after = await limiter.acquire(endpoint.id, rpm, burst)
    if not allowed:
        record_rate_limit_exceeded()
        event.status = EventStatus.RETRYING
        event.next_retry_at = utcnow() + timedelta(seconds=max(retry_after, 0.5))
        event.last_error = f"Rate limited ({rpm} req/min). Rescheduled in {retry_after:.1f}s"
        await session.commit()
        logger.info(
            f"Endpoint {endpoint.slug} rate limited. Rescheduled event {event_id} in {retry_after:.1f}s"
        )
        return False, f"Rate limited: retry in {retry_after:.1f}s"

    event.attempts_count += 1
    attempt_num = event.attempts_count

    target_url = endpoint.target_url
    timeout = endpoint.timeout_sec or settings.DEFAULT_TIMEOUT_SEC
    forward_headers = prepare_forward_headers(
        event.headers or {},
        event.id,
        attempt_num,
        is_manual_replay,
    )

    status_code: Optional[int] = None
    resp_headers: Optional[Dict[str, Any]] = None
    resp_body_snippet: Optional[str] = None
    error_msg: Optional[str] = None
    is_success = False

    try:
        current_target = target_url
        max_hops = 3
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            for hop in range(max_hops + 1):
                validate_target_url(current_target)

                response = await client.request(
                    method=event.http_method,
                    url=current_target,
                    headers=forward_headers,
                    params=event.query_params or {} if hop == 0 else {},
                    content=decrypted_content,
                )
                status_code = response.status_code
                resp_headers = dict(response.headers)

                # Validate redirects explicitly with per-hop SSRF check
                if 300 <= status_code < 400 and "location" in response.headers:
                    if hop >= max_hops:
                        error_msg = f"Exceeded maximum redirect limit ({max_hops} hops)"
                        break
                    location = response.headers["location"]
                    current_target = urljoin(current_target, location)
                    continue

                resp_body_snippet = response.text[:4096] if response.text else None

                if 200 <= status_code < 300:
                    is_success = True
                else:
                    error_msg = f"HTTP {status_code}: {response.reason_phrase}"
                break

            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)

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

    # Record delivery attempt
    attempt = DeliveryAttempt(
        event_id=event.id,
        attempt_number=attempt_num,
        target_url=target_url,
        started_at=started_at,
        finished_at=finished_at,
        latency_ms=latency_ms,
        response_status_code=status_code,
        response_headers=resp_headers,
        response_body=resp_body_snippet,
        error_message=error_msg,
        is_success=is_success,
        is_manual_replay=is_manual_replay,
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
    elif "timed out" in (error_msg or ""):
        status_code_class = "timeout"
    elif "Network connection error" in (error_msg or ""):
        status_code_class = "network_error"
    else:
        status_code_class = "error"

    record_delivery_attempt(
        status_code_class=status_code_class,
        is_success=is_success,
        is_manual_replay=is_manual_replay,
        latency_sec=latency_ms / 1000.0,
    )

    # State Transition Logic
    event.last_status_code = status_code
    event.last_error = error_msg

    if is_success:
        event.status = EventStatus.DELIVERED
        event.next_retry_at = None
        logger.info(f"Event {event.id} successfully delivered to {target_url} ({latency_ms}ms)")
    else:
        # Determine if failure is retryable
        # 4xx client errors (except 429 Too Many Requests) are permanent rejections by downstream
        is_permanent_4xx = (status_code is not None) and (400 <= status_code < 500) and (status_code != 429)

        if is_permanent_4xx:
            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            record_dead_letter(reason="permanent_4xx")
            logger.warning(f"Event {event.id} moved to DEAD_LETTER (non-retryable HTTP {status_code})")
            await send_dead_letter_alert(
                event.id, endpoint.name, target_url, attempt_num, status_code, error_msg
            )
        elif event.attempts_count >= endpoint.max_retries:
            # Retries exhausted
            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            record_dead_letter(reason="exhausted_retries")
            logger.warning(f"Event {event.id} moved to DEAD_LETTER (exhausted {endpoint.max_retries} retries)")
            await send_dead_letter_alert(
                event.id, endpoint.name, target_url, attempt_num, status_code, error_msg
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
    return is_success, error_msg
