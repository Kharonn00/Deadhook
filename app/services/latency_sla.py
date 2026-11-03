"""Rolling latency SLA monitor (Track 22 & Track 24).

Each downstream target keeps a bounded window of delivery latencies. The
monitor reports a breach when p95 reaches the threshold and the window holds
enough samples. A per-target cooldown suppresses repeat alerts.

Supports process memory backend and distributed Redis backend with atomic
cooldown locking across worker processes.
"""

import asyncio
import logging
import math
import time
from collections import deque
from typing import Deque, Dict, List, Optional, Set

from app.config import settings
from app.services import metrics
from app.services.alert import send_latency_sla_alert

logger = logging.getLogger(__name__)

STATE_HEALTHY = "healthy"
STATE_BREACHING = "breaching"
STATE_INSUFFICIENT_DATA = "insufficient_data"


def percentile(sorted_values: List[float], pct: float) -> float:
    """Returns the percentile of an ascending list. Uses linear interpolation."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])

    rank = (len(sorted_values) - 1) * (pct / 100.0)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return float(sorted_values[lower])

    weight = rank - lower
    return float(sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * weight)


def target_kind(circuit_key: str) -> str:
    """Maps a circuit key to a low-cardinality metric label value."""
    if circuit_key.startswith("dst_"):
        return "destination"
    if circuit_key.startswith("ep_"):
        return "endpoint"
    return "other"


class _TargetWindow:
    """Latency samples and alert state for one target."""

    __slots__ = ("samples", "last_alert_ts", "breach_count")

    def __init__(self) -> None:
        self.samples: Deque[float] = deque(maxlen=int(settings.LATENCY_SLA_WINDOW_SIZE))
        self.last_alert_ts: float = 0.0
        self.breach_count: int = 0


class LatencySlaMonitor:
    """Collects delivery latency per target and reports threshold breaches."""

    def __init__(self) -> None:
        self._windows: Dict[str, _TargetWindow] = {}
        # Strong references to in-flight alert tasks. Without a reference the
        # event loop may collect a task before it runs.
        self._alert_tasks: Set["asyncio.Task"] = set()

    def _window(self, key: str) -> _TargetWindow:
        """Returns the window for a target. Rebuilds it if the size setting changed."""
        window = self._windows.get(key)
        if window is None or window.samples.maxlen != int(settings.LATENCY_SLA_WINDOW_SIZE):
            window = _TargetWindow()
            self._windows[key] = window
        return window

    def _stats(self, key: str, window: _TargetWindow, now: float) -> dict:
        """Computes the current statistics and state for one target."""
        values = sorted(window.samples)
        samples = len(values)
        threshold_ms = float(settings.LATENCY_SLA_P95_MS)
        min_samples = int(settings.LATENCY_SLA_MIN_SAMPLES)
        p50 = percentile(values, 50)
        p95 = percentile(values, 95)

        if samples < min_samples:
            state = STATE_INSUFFICIENT_DATA
        elif p95 >= threshold_ms:
            state = STATE_BREACHING
        else:
            state = STATE_HEALTHY

        cooldown_sec = float(settings.LATENCY_SLA_COOLDOWN_SEC)
        if window.last_alert_ts <= 0.0:
            cooldown_remaining = 0.0
        else:
            cooldown_remaining = max(0.0, cooldown_sec - (now - window.last_alert_ts))

        return {
            "key": key,
            "state": state,
            "p50_ms": round(p50, 2),
            "p95_ms": round(p95, 2),
            "samples": samples,
            "threshold_ms": threshold_ms,
            "min_samples": min_samples,
            "breach_count": window.breach_count,
            "cooldown_remaining_sec": round(cooldown_remaining, 2),
        }

    def observe(self, key: str, latency_ms: float, now: Optional[float] = None) -> Optional[dict]:
        """Records one sample. Returns breach details when a new alert is due.

        A return value of None means one of: monitoring is disabled, the target
        is healthy, the window is too small, or the cooldown is active.
        """
        if not settings.LATENCY_SLA_ENABLED:
            return None

        current = time.monotonic() if now is None else now
        window = self._window(key)
        window.samples.append(float(latency_ms))

        stats = self._stats(key, window, current)
        if stats["state"] != STATE_BREACHING:
            return None

        cooldown_sec = float(settings.LATENCY_SLA_COOLDOWN_SEC)
        if window.last_alert_ts > 0.0 and (current - window.last_alert_ts) < cooldown_sec:
            return None

        window.last_alert_ts = current
        window.breach_count += 1
        stats["breach_count"] = window.breach_count
        return stats

    async def record(
        self,
        key: str,
        latency_ms: float,
        target_url: Optional[str] = None,
        endpoint_name: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Optional[dict]:
        """Records one delivery latency and sends an alert on a new breach."""
        if not settings.LATENCY_SLA_ENABLED:
            return None

        if getattr(settings, "STATE_BACKEND", "memory").lower() == "redis":
            try:
                from app.services.redis_client import get_redis_client
                client = await get_redis_client()
                if client is not None:
                    samples_key = f"deadhook:sla:samples:{key}"
                    cooldown_key = f"deadhook:sla:cooldown:{key}"
                    breach_count_key = f"deadhook:sla:breaches:{key}"

                    window_size = int(settings.LATENCY_SLA_WINDOW_SIZE)
                    min_samples = int(settings.LATENCY_SLA_MIN_SAMPLES)
                    threshold_ms = float(settings.LATENCY_SLA_P95_MS)
                    cooldown_sec = int(settings.LATENCY_SLA_COOLDOWN_SEC)

                    pipe = client.pipeline()
                    pipe.rpush(samples_key, str(latency_ms))
                    pipe.ltrim(samples_key, -window_size, -1)
                    pipe.expire(samples_key, 86400)
                    pipe.lrange(samples_key, 0, -1)
                    _, _, _, raw_samples = await pipe.execute()

                    float_samples = sorted([float(s) for s in raw_samples])
                    num_samples = len(float_samples)
                    p50 = percentile(float_samples, 50)
                    p95 = percentile(float_samples, 95)

                    if num_samples >= min_samples and p95 >= threshold_ms:
                        # Attempt to acquire alert cooldown lock atomically
                        locked = await client.set(cooldown_key, "1", nx=True, ex=cooldown_sec)
                        if locked:
                            breach_count = await client.incr(breach_count_key)
                            await client.expire(breach_count_key, 86400)
                            metrics.record_latency_sla_breach(target_kind(key))
                            logger.warning(
                                f"Latency SLA breach on {key}: p95 {round(p95, 2)}ms "
                                f">= {threshold_ms}ms over {num_samples} samples (Redis)"
                            )
                            breach = {
                                "key": key,
                                "state": STATE_BREACHING,
                                "p50_ms": round(p50, 2),
                                "p95_ms": round(p95, 2),
                                "samples": num_samples,
                                "threshold_ms": threshold_ms,
                                "min_samples": min_samples,
                                "breach_count": breach_count,
                                "cooldown_remaining_sec": float(cooldown_sec),
                            }
                            task = asyncio.create_task(
                                send_latency_sla_alert(
                                    target_key=key,
                                    endpoint_name=endpoint_name or key,
                                    target_url=target_url or "unknown",
                                    p50_ms=breach["p50_ms"],
                                    p95_ms=breach["p95_ms"],
                                    samples=breach["samples"],
                                    threshold_ms=breach["threshold_ms"],
                                )
                            )
                            self._alert_tasks.add(task)
                            task.add_done_callback(self._on_alert_done)
                            return breach
                        return None
                    return None
            except Exception as exc:
                logger.error("Redis error in latency_sla.record for %s: %s. Falling back to local memory.", key, exc)

        # In-memory execution path
        breach = self.observe(key, latency_ms, now=now)
        if breach is None:
            return None

        metrics.record_latency_sla_breach(target_kind(key))
        logger.warning(
            f"Latency SLA breach on {key}: p95 {breach['p95_ms']}ms "
            f">= {breach['threshold_ms']}ms over {breach['samples']} samples"
        )

        task = asyncio.create_task(
            send_latency_sla_alert(
                target_key=key,
                endpoint_name=endpoint_name or key,
                target_url=target_url or "unknown",
                p50_ms=breach["p50_ms"],
                p95_ms=breach["p95_ms"],
                samples=breach["samples"],
                threshold_ms=breach["threshold_ms"],
            )
        )
        self._alert_tasks.add(task)
        task.add_done_callback(self._on_alert_done)
        return breach

    def _on_alert_done(self, task: "asyncio.Task") -> None:
        """Releases the task reference and logs an unexpected failure."""
        self._alert_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f"Latency SLA alert task failed: {exc}")

    async def flush(self, timeout: float = 5.0) -> None:
        """Waits for in-flight alert tasks. Call at shutdown."""
        pending = list(self._alert_tasks)
        if not pending:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Latency SLA alert tasks did not finish before the flush timeout.")

    def get_status(self, key: str) -> dict:
        """Returns the current statistics for one target from local memory without adding a sample."""
        window = self._windows.get(key)
        if window is None:
            empty = _TargetWindow()
            return self._stats(key, empty, time.monotonic())
        return self._stats(key, window, time.monotonic())

    async def get_status_async(self, key: str) -> dict:
        """Returns current statistics for one target, reading from Redis if active."""
        if getattr(settings, "STATE_BACKEND", "memory").lower() == "redis":
            try:
                from app.services.redis_client import get_redis_client
                client = await get_redis_client()
                if client is not None:
                    samples_key = f"deadhook:sla:samples:{key}"
                    cooldown_key = f"deadhook:sla:cooldown:{key}"
                    breach_count_key = f"deadhook:sla:breaches:{key}"

                    pipe = client.pipeline()
                    pipe.lrange(samples_key, 0, -1)
                    pipe.ttl(cooldown_key)
                    pipe.get(breach_count_key)
                    raw_samples, ttl_val, raw_breach_count = await pipe.execute()

                    float_samples = sorted([float(s) for s in raw_samples]) if raw_samples else []
                    num_samples = len(float_samples)
                    threshold_ms = float(settings.LATENCY_SLA_P95_MS)
                    min_samples = int(settings.LATENCY_SLA_MIN_SAMPLES)
                    p50 = percentile(float_samples, 50)
                    p95 = percentile(float_samples, 95)

                    if num_samples < min_samples:
                        state = STATE_INSUFFICIENT_DATA
                    elif p95 >= threshold_ms:
                        state = STATE_BREACHING
                    else:
                        state = STATE_HEALTHY

                    cooldown_remaining = max(0.0, float(ttl_val)) if ttl_val and ttl_val > 0 else 0.0
                    breach_count = int(raw_breach_count) if raw_breach_count else 0

                    return {
                        "key": key,
                        "state": state,
                        "p50_ms": round(p50, 2),
                        "p95_ms": round(p95, 2),
                        "samples": num_samples,
                        "threshold_ms": threshold_ms,
                        "min_samples": min_samples,
                        "breach_count": breach_count,
                        "cooldown_remaining_sec": round(cooldown_remaining, 2),
                    }
            except Exception as exc:
                logger.error("Redis error in latency_sla.get_status_async for %s: %s", key, exc)

        # In-memory fallback
        return self.get_status(key)

    def reset(self, key: Optional[str] = None) -> None:
        """Clears samples and alert state in local memory."""
        if key is None:
            self._windows.clear()
            return
        self._windows.pop(key, None)

    async def reset_async(self, key: Optional[str] = None) -> None:
        """Clears samples and alert state in Redis and local memory."""
        if getattr(settings, "STATE_BACKEND", "memory").lower() == "redis":
            try:
                from app.services.redis_client import get_redis_client
                client = await get_redis_client()
                if client is not None:
                    if key is None:
                        keys = []
                        async for k in client.scan_iter("deadhook:sla:*"):
                            keys.append(k)
                        if keys:
                            await client.delete(*keys)
                    else:
                        await client.delete(
                            f"deadhook:sla:samples:{key}",
                            f"deadhook:sla:cooldown:{key}",
                            f"deadhook:sla:breaches:{key}",
                        )
            except Exception as exc:
                logger.error("Redis error in latency_sla.reset_async: %s", exc)

        self.reset(key)


latency_sla = LatencySlaMonitor()
