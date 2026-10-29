import logging
import random
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, Tuple
import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import settings
from app.models import WebhookEvent, Endpoint, DeliveryAttempt, EventStatus, utcnow
from app.services.alert import send_dead_letter_alert
from app.services.limiter import limiter
from app.services.crypto import decrypt_payload

logger = logging.getLogger(__name__)

# Headers that must not be blindly forwarded (hop-by-hop headers or managed by httpx)
HOP_BY_HOP_HEADERS = {
    "host",
    "content-length",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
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
    """Prepares clean headers for forwarding, preserving original webhook signatures."""
    clean_headers = {}
    for key, value in original_headers.items():
        if key.lower() not in HOP_BY_HOP_HEADERS:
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

    # Token Bucket Rate Limiting per Endpoint
    rpm = getattr(endpoint, "rate_limit_per_minute", 60) or 60
    burst = getattr(endpoint, "rate_limit_burst", 10) or 10
    allowed, retry_after = await limiter.acquire(endpoint.id, rpm, burst)
    if not allowed:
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

    started_at = utcnow()
    perf_start = time.perf_counter()

    status_code: Optional[int] = None
    resp_headers: Optional[Dict[str, Any]] = None
    resp_body_snippet: Optional[str] = None
    error_msg: Optional[str] = None
    is_success = False

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.request(
                method=event.http_method,
                url=target_url,
                headers=forward_headers,
                params=event.query_params or {},
                content=decrypt_payload(event.raw_payload),  # Byte-for-byte exact payload (decrypted if at rest)
            )
            perf_end = time.perf_counter()
            finished_at = utcnow()
            latency_ms = round((perf_end - perf_start) * 1000, 2)

            status_code = response.status_code
            resp_headers = dict(response.headers)
            # Truncate response body preview to 4096 characters to save DB space
            resp_body_snippet = response.text[:4096] if response.text else None

            if 200 <= status_code < 300:
                is_success = True
            else:
                error_msg = f"HTTP {status_code}: {response.reason_phrase}"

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
            logger.warning(f"Event {event.id} moved to DEAD_LETTER (non-retryable HTTP {status_code})")
            await send_dead_letter_alert(
                event.id, endpoint.name, target_url, attempt_num, status_code, error_msg
            )
        elif event.attempts_count >= endpoint.max_retries:
            # Retries exhausted
            event.status = EventStatus.DEAD_LETTER
            event.next_retry_at = None
            logger.warning(f"Event {event.id} moved to DEAD_LETTER (exhausted {endpoint.max_retries} retries)")
            await send_dead_letter_alert(
                event.id, endpoint.name, target_url, attempt_num, status_code, error_msg
            )
        else:
            # Schedule next retry with exponential backoff & jitter
            delay_sec = calculate_next_backoff(event.attempts_count)
            event.next_retry_at = utcnow() + timedelta(seconds=delay_sec)
            event.status = EventStatus.RETRYING
            logger.info(
                f"Event {event.id} scheduled for retry #{attempt_num + 1} in {delay_sec}s "
                f"(Reason: {error_msg})"
            )

    await session.commit()
    return is_success, error_msg
