"""Prometheus metrics collection module for DeadHook.

All metric names follow Prometheus naming conventions.
Labels use low-cardinality values to avoid memory leaks.

This module owns the counters and histograms behind the /metrics surface.
The ingest gateway, dispatcher, queue broker, and retry worker call the
recorder functions here. Each recorder checks METRICS_ENABLED and catches
all exceptions, so a metrics failure cannot break the delivery path.
"""

import logging
from typing import Optional
from prometheus_client import Counter, Histogram

from app.config import settings

logger = logging.getLogger(__name__)

# --- Ingestion Metrics ---

INGEST_REQUESTS_TOTAL = Counter(
    "deadhook_ingest_requests_total",
    "Total number of incoming webhook requests received at the ingest gateway.",
    ["provider", "status_code"],
)

# Buckets cover sub-10ms through 1s
INGEST_DURATION_SECONDS = Histogram(
    "deadhook_ingest_duration_seconds",
    "Time taken to process and persist an incoming webhook request.",
    ["provider"],
    buckets=(0.002, 0.005, 0.010, 0.015, 0.025, 0.050, 0.100, 0.250, 0.500, 1.000),
)

INGEST_PAYLOAD_BYTES = Histogram(
    "deadhook_ingest_payload_bytes",
    "Size of incoming webhook payloads in bytes.",
    ["provider"],
    buckets=(128, 512, 1024, 4096, 16384, 65536, 262144, 1048576),
)

INGEST_QUOTA_EXCEEDED_TOTAL = Counter(
    "deadhook_ingest_quota_exceeded_total",
    "Total incoming webhook requests rejected by the daily per-user ingest quota.",
    ["plan"],
)

# --- Delivery & Dispatcher Metrics ---

DELIVERY_ATTEMPTS_TOTAL = Counter(
    "deadhook_delivery_attempts_total",
    "Total number of downstream delivery attempts.",
    ["status_code_class", "is_success", "is_manual_replay"],
)

DELIVERY_LATENCY_SECONDS = Histogram(
    "deadhook_delivery_latency_seconds",
    "Downstream target response latency in seconds.",
    ["is_success"],
    buckets=(0.025, 0.050, 0.100, 0.250, 0.500, 1.000, 2.500, 5.000, 10.000),
)

DEAD_LETTER_EVENTS_TOTAL = Counter(
    "deadhook_dead_letter_events_total",
    "Total events moved to the dead-letter queue.",
    ["reason"],
)

RATE_LIMIT_EXCEEDED_TOTAL = Counter(
    "deadhook_rate_limit_exceeded_total",
    "Total delivery attempts delayed by the token bucket rate limiter.",
)

EVENTS_FILTERED_TOTAL = Counter(
    "deadhook_events_filtered_total",
    "Total webhook events dropped by endpoint filtering rules.",
    ["provider"],
)

EVENTS_DUPLICATE_TOTAL = Counter(
    "deadhook_events_duplicate_total",
    "Total duplicate webhook events rejected by the idempotency engine.",
    ["provider"],
)

BATCH_REPLAY_EVENTS_TOTAL = Counter(
    "deadhook_batch_replay_events_total",
    "Total dead-letter events enqueued for batch replay.",
)

BATCH_REPLAY_OPERATIONS_TOTAL = Counter(
    "deadhook_batch_replay_operations_total",
    "Total batch replay operations executed.",
)

# --- Circuit Breaker Metrics (Track 18) ---

CIRCUIT_BREAKER_TRIPS_TOTAL = Counter(
    "deadhook_circuit_breaker_trips_total",
    "Total times downstream targets tripped circuit breaker to OPEN state.",
)

CIRCUIT_BREAKER_SHORT_CIRCUITS_TOTAL = Counter(
    "deadhook_circuit_breaker_short_circuits_total",
    "Total dispatches fast-rescheduled due to an OPEN circuit breaker.",
)


# --- Latency SLA Metrics (Track 22) ---

LATENCY_SLA_BREACHES_TOTAL = Counter(
    "deadhook_latency_sla_breaches_total",
    "Total latency SLA breaches that raised an alert.",
    ["target_kind"],
)


# --- Background Worker Metrics ---

WORKER_SWEEPS_TOTAL = Counter(
    "deadhook_worker_sweeps_total",
    "Total number of retry sweeper loop executions.",
)

WORKER_EVENTS_CLAIMED_TOTAL = Counter(
    "deadhook_worker_events_claimed_total",
    "Total retry events claimed with an atomic lease.",
)

WORKER_SWEEP_DURATION_SECONDS = Histogram(
    "deadhook_worker_sweep_duration_seconds",
    "Time taken to execute a retry sweeper scan in seconds.",
    buckets=(0.005, 0.010, 0.025, 0.050, 0.100, 0.250, 0.500, 1.000, 2.500),
)

# --- Queue Broker Metrics ---

QUEUE_ENQUEUED_TOTAL = Counter(
    "deadhook_queue_enqueued_total",
    "Total delivery events pushed to the queue broker.",
    ["backend", "status"],
)

QUEUE_DEQUEUED_TOTAL = Counter(
    "deadhook_queue_dequeued_total",
    "Total delivery events pulled from the queue broker.",
    ["backend"],
)

QUEUE_FALLBACK_TOTAL = Counter(
    "deadhook_queue_fallback_total",
    "Total times the queue fell back to in-memory dispatch or database sweep.",
    ["reason"],
)

# --- Egress Defense & DNS Metrics (Track 27) ---

EGRESS_DOMAIN_RATE_LIMIT_TOTAL = Counter(
    "deadhook_egress_domain_rate_limit_exceeded_total",
    "Total egress webhook dispatches delayed due to per-domain rate limits.",
)

EGRESS_DOMAIN_CONCURRENCY_LIMIT_TOTAL = Counter(
    "deadhook_egress_domain_concurrency_limit_total",
    "Total egress webhook dispatches delayed due to per-domain concurrent connection caps.",
)

DNS_CACHE_HITS_TOTAL = Counter(
    "deadhook_dns_cache_hits_total",
    "Total DNS resolution cache hits.",
)

DNS_CACHE_MISSES_TOTAL = Counter(
    "deadhook_dns_cache_misses_total",
    "Total DNS resolution cache misses.",
)


# --- Helper Functions for Instrumentation ---

# Each recorder checks METRICS_ENABLED first and then catches every exception.
# The ingest and delivery paths must stay alive when the metrics layer fails.

def record_ingest(
    provider: Optional[str],
    status_code: int,
    duration_sec: float,
    payload_bytes: int,
) -> None:
    """Record metrics for an incoming webhook ingest request."""
    if not settings.METRICS_ENABLED:
        return
    try:
        # Map an unknown provider to "generic" to bound the label cardinality.
        norm_provider = (provider or "generic").lower()
        INGEST_REQUESTS_TOTAL.labels(provider=norm_provider, status_code=str(status_code)).inc()
        INGEST_DURATION_SECONDS.labels(provider=norm_provider).observe(duration_sec)
        INGEST_PAYLOAD_BYTES.labels(provider=norm_provider).observe(payload_bytes)
    except Exception as exc:
        logger.debug(f"Failed to record ingest metric: {exc}")


def record_quota_exceeded(plan: Optional[str]) -> None:
    """Record a webhook request that the daily ingest quota rejects."""
    if not settings.METRICS_ENABLED:
        return
    try:
        # Collapse the plan to "pro" or "free" to bound the label cardinality.
        norm_plan = "pro" if (plan or "").lower() == "pro" else "free"
        INGEST_QUOTA_EXCEEDED_TOTAL.labels(plan=norm_plan).inc()
    except Exception as exc:
        logger.debug(f"Failed to record quota exceeded metric: {exc}")


def record_delivery_attempt(
    status_code_class: str,
    is_success: bool,
    is_manual_replay: bool,
    latency_sec: float,
) -> None:
    """Record metrics for a downstream delivery attempt."""
    if not settings.METRICS_ENABLED:
        return
    try:
        DELIVERY_ATTEMPTS_TOTAL.labels(
            status_code_class=status_code_class,
            is_success=str(is_success).lower(),
            is_manual_replay=str(is_manual_replay).lower(),
        ).inc()
        DELIVERY_LATENCY_SECONDS.labels(
            is_success=str(is_success).lower()
        ).observe(latency_sec)
    except Exception as exc:
        logger.debug(f"Failed to record delivery metric: {exc}")


def record_dead_letter(reason: str) -> None:
    """Record an event transition to the dead-letter queue."""
    if not settings.METRICS_ENABLED:
        return
    try:
        DEAD_LETTER_EVENTS_TOTAL.labels(reason=reason).inc()
    except Exception as exc:
        logger.debug(f"Failed to record dead letter metric: {exc}")


def record_rate_limit_exceeded() -> None:
    """Record a rate limit delay event."""
    if not settings.METRICS_ENABLED:
        return
    try:
        RATE_LIMIT_EXCEEDED_TOTAL.inc()
    except Exception as exc:
        logger.debug(f"Failed to record rate limit metric: {exc}")


def record_event_filtered(provider: Optional[str]) -> None:
    """Record an event dropped by endpoint filtering rules."""
    if not settings.METRICS_ENABLED:
        return
    try:
        norm_provider = (provider or "generic").lower()
        EVENTS_FILTERED_TOTAL.labels(provider=norm_provider).inc()
    except Exception as exc:
        logger.debug(f"Failed to record event filtered metric: {exc}")


def record_event_duplicate(provider: Optional[str]) -> None:
    """Record a duplicate webhook event rejected by the idempotency engine."""
    if not settings.METRICS_ENABLED:
        return
    try:
        norm_provider = (provider or "generic").lower()
        EVENTS_DUPLICATE_TOTAL.labels(provider=norm_provider).inc()
    except Exception as exc:
        logger.debug(f"Failed to record duplicate event metric: {exc}")


def record_circuit_breaker_trip() -> None:
    """Record a circuit breaker transition to OPEN state."""
    if not settings.METRICS_ENABLED:
        return
    try:
        CIRCUIT_BREAKER_TRIPS_TOTAL.inc()
    except Exception as exc:
        logger.debug(f"Failed to record circuit breaker trip metric: {exc}")


def record_circuit_breaker_short_circuit() -> None:
    """Record a dispatch fast-rescheduled due to an OPEN circuit breaker."""
    if not settings.METRICS_ENABLED:
        return
    try:
        CIRCUIT_BREAKER_SHORT_CIRCUITS_TOTAL.inc()
    except Exception as exc:
        logger.debug(f"Failed to record circuit breaker short circuit metric: {exc}")


def record_latency_sla_breach(target_kind: str) -> None:
    """Record a latency SLA breach that raised an alert."""
    if not settings.METRICS_ENABLED:
        return
    try:
        LATENCY_SLA_BREACHES_TOTAL.labels(target_kind=target_kind).inc()
    except Exception as exc:
        logger.debug(f"Failed to record latency SLA breach metric: {exc}")


def record_worker_sweep(duration_sec: float, claimed_count: int) -> None:
    """Record retry worker loop execution metrics."""
    if not settings.METRICS_ENABLED:
        return
    try:
        WORKER_SWEEPS_TOTAL.inc()
        if claimed_count > 0:
            WORKER_EVENTS_CLAIMED_TOTAL.inc(claimed_count)
        WORKER_SWEEP_DURATION_SECONDS.observe(duration_sec)
    except Exception as exc:
        logger.debug(f"Failed to record worker sweep metric: {exc}")


def record_queue_enqueue(backend: str, success: bool) -> None:
    """Record a delivery event enqueued to the broker."""
    if not settings.METRICS_ENABLED:
        return
    try:
        status_label = "success" if success else "failed"
        QUEUE_ENQUEUED_TOTAL.labels(backend=backend, status=status_label).inc()
    except Exception as exc:
        logger.debug(f"Failed to record queue enqueue metric: {exc}")


def record_queue_dequeue(backend: str, count: int = 1) -> None:
    """Record delivery events pulled from the broker."""
    if not settings.METRICS_ENABLED:
        return
    try:
        QUEUE_DEQUEUED_TOTAL.labels(backend=backend).inc(count)
    except Exception as exc:
        logger.debug(f"Failed to record queue dequeue metric: {exc}")


def record_queue_fallback(reason: str) -> None:
    """Record a fallback event from Redis to in-memory or database."""
    if not settings.METRICS_ENABLED:
        return
    try:
        QUEUE_FALLBACK_TOTAL.labels(reason=reason).inc()
    except Exception as exc:
        logger.debug(f"Failed to record queue fallback metric: {exc}")


def record_egress_domain_rate_limit(domain: Optional[str] = None) -> None:
    """Record an outbound delivery delayed due to domain egress rate limiting."""
    if not settings.METRICS_ENABLED:
        return
    try:
        EGRESS_DOMAIN_RATE_LIMIT_TOTAL.inc()
    except Exception as exc:
        logger.debug(f"Failed to record egress domain rate limit metric: {exc}")


def record_egress_domain_concurrency_limit(domain: Optional[str] = None) -> None:
    """Record an outbound delivery delayed due to domain concurrent connection caps."""
    if not settings.METRICS_ENABLED:
        return
    try:
        EGRESS_DOMAIN_CONCURRENCY_LIMIT_TOTAL.inc()
    except Exception as exc:
        logger.debug(f"Failed to record egress domain concurrency limit metric: {exc}")


def record_dns_cache_hit() -> None:
    """Record a DNS resolution served from the in-memory cache."""
    if not settings.METRICS_ENABLED:
        return
    try:
        DNS_CACHE_HITS_TOTAL.inc()
    except Exception as exc:
        logger.debug(f"Failed to record DNS cache hit metric: {exc}")


def record_dns_cache_miss() -> None:
    """Record a DNS resolution requiring network lookup."""
    if not settings.METRICS_ENABLED:
        return
    try:
        DNS_CACHE_MISSES_TOTAL.inc()
    except Exception as exc:
        logger.debug(f"Failed to record DNS cache miss metric: {exc}")


def record_batch_replay(events_count: int) -> None:
    """Record batch replay operation and number of queued events."""
    if not settings.METRICS_ENABLED:
        return
    try:
        BATCH_REPLAY_OPERATIONS_TOTAL.inc()
        if events_count > 0:
            BATCH_REPLAY_EVENTS_TOTAL.inc(events_count)
    except Exception as exc:
        logger.debug(f"Failed to record batch replay metrics: {exc}")


# --- Payload Schema Drift Metrics (Track 31) ---

PAYLOAD_SCHEMA_ANALYSIS_TOTAL = Counter(
    "deadhook_payload_schema_analysis_total",
    "Total number of webhook events processed by the payload schema analyzer.",
    ["status"],
)

PAYLOAD_SCHEMA_DRIFTS_TOTAL = Counter(
    "deadhook_payload_schema_drifts_total",
    "Total number of payload schema drift changes detected.",
    ["change_type"],
)


def record_payload_schema_analysis(status: str) -> None:
    """Record a payload schema analysis event status ('analyzed', 'skipped', 'error')."""
    if not settings.METRICS_ENABLED:
        return
    try:
        PAYLOAD_SCHEMA_ANALYSIS_TOTAL.labels(status=status).inc()
    except Exception as exc:
        logger.debug(f"Failed to record payload schema analysis metric: {exc}")


def record_payload_schema_drift(change_type: str) -> None:
    """Record a payload schema drift detection by change_type."""
    if not settings.METRICS_ENABLED:
        return
    try:
        PAYLOAD_SCHEMA_DRIFTS_TOTAL.labels(change_type=change_type).inc()
    except Exception as exc:
        logger.debug(f"Failed to record payload schema drift metric: {exc}")

