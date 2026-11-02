import asyncio
import enum
import logging
import time
from typing import Dict, Optional, Tuple, Any

from app.config import settings

logger = logging.getLogger(__name__)


class CircuitState(str, enum.Enum):
    """Possible operational states for a circuit breaker."""
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class _CircuitEntry:
    __slots__ = (
        "state",
        "failure_count",
        "success_count",
        "last_failure_time",
        "cooldown_until",
        "probe_in_flight",
        "probe_started_at",
        "last_activity",
    )

    def __init__(self, now: float):
        self.state: CircuitState = CircuitState.CLOSED
        self.failure_count: int = 0
        self.success_count: int = 0
        self.last_failure_time: float = 0.0
        self.cooldown_until: float = 0.0
        self.probe_in_flight: bool = False
        self.probe_started_at: float = 0.0
        self.last_activity: float = now


class CircuitBreaker:
    """
    In-memory asynchronous Circuit Breaker per downstream target.
    
    Protects downstream servers, dispatch concurrency slots, and database locks.
    States:
      - CLOSED: Outbound requests dispatch normally.
      - OPEN: Outbound requests are blocked. Events fast-reschedule.
      - HALF_OPEN: Exactly one trial probe executes to test recovery.
    """

    def __init__(self, idle_ttl_sec: float = 3600.0):
        self._entries: Dict[str, _CircuitEntry] = {}
        self._lock = asyncio.Lock()
        self._idle_ttl = idle_ttl_sec
        self._ops_count = 0

    async def acquire_permit(self, key: str) -> Tuple[bool, float, bool]:
        """
        Check if an outbound request can proceed to the downstream target.

        Returns:
            Tuple[bool, float, bool]:
              - allowed (bool): True if dispatch can proceed.
              - cooldown_remaining (float): Seconds to wait if not allowed.
              - is_probe (bool): True if this dispatch is a HALF_OPEN trial probe.
        """
        if not settings.CIRCUIT_BREAKER_ENABLED:
            return True, 0.0, False

        async with self._lock:
            now = time.monotonic()
            self._ops_count += 1
            if self._ops_count >= 200:
                self._evict_stale_entries(now)
                self._ops_count = 0

            entry = self._entries.get(key)
            if entry is None:
                entry = _CircuitEntry(now)
                self._entries[key] = entry

            entry.last_activity = now

            if entry.state == CircuitState.CLOSED:
                return True, 0.0, False

            if entry.state == CircuitState.OPEN:
                if now >= entry.cooldown_until:
                    # Cooldown period completed. Switch to HALF_OPEN and permit trial probe.
                    entry.state = CircuitState.HALF_OPEN
                    entry.success_count = 0
                    entry.probe_in_flight = True
                    entry.probe_started_at = now
                    logger.info(f"Circuit Breaker for {key} transitioned to HALF_OPEN (trial probe initiated).")
                    return True, 0.0, True

                remaining = max(entry.cooldown_until - now, 0.5)
                return False, round(remaining, 2), False

            if entry.state == CircuitState.HALF_OPEN:
                if not entry.probe_in_flight:
                    entry.probe_in_flight = True
                    entry.probe_started_at = now
                    return True, 0.0, True

                # A probe is in flight. Reclaim the probe if it stopped reporting.
                # A dispatch that aborts unexpectedly never calls record_result.
                # Without this reclaim, the circuit stays in HALF_OPEN forever.
                probe_age = now - entry.probe_started_at
                if probe_age >= settings.CIRCUIT_PROBE_TIMEOUT_SEC:
                    logger.warning(
                        f"Trial probe for {key} did not report a result within "
                        f"{settings.CIRCUIT_PROBE_TIMEOUT_SEC}s. Reclaiming the probe."
                    )
                    entry.probe_started_at = now
                    return True, 0.0, True

                # A valid trial probe is currently in flight. Defer other concurrent webhooks.
                return False, 5.0, False

            return True, 0.0, False

    async def record_result(
        self,
        key: str,
        is_success: bool,
        is_circuit_error: bool = False,
    ) -> None:
        """
        Record the outcome of a dispatch attempt.

        Args:
            key: Target identifier (e.g. ep_{id} or dst_{id}).
            is_success: True if target returned 2xx.
            is_circuit_error: True if failure was 5xx, timeout, or network error.
        """
        if not settings.CIRCUIT_BREAKER_ENABLED:
            return

        async with self._lock:
            now = time.monotonic()
            entry = self._entries.get(key)
            if entry is None:
                entry = _CircuitEntry(now)
                self._entries[key] = entry

            entry.last_activity = now

            if is_success:
                if entry.state == CircuitState.HALF_OPEN:
                    entry.probe_in_flight = False
                    entry.probe_started_at = 0.0
                    entry.success_count += 1
                    if entry.success_count >= settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD:
                        entry.state = CircuitState.CLOSED
                        entry.failure_count = 0
                        entry.success_count = 0
                        entry.cooldown_until = 0.0
                        logger.info(f"Circuit Breaker for {key} closed after {entry.success_count} successful probes.")
                elif entry.state == CircuitState.CLOSED:
                    entry.failure_count = 0
                    entry.probe_in_flight = False
            elif is_circuit_error:
                if entry.state == CircuitState.HALF_OPEN:
                    # Probe failed. Return immediately to OPEN state.
                    entry.probe_in_flight = False
                    entry.probe_started_at = 0.0
                    entry.state = CircuitState.OPEN
                    entry.success_count = 0
                    entry.cooldown_until = now + settings.CIRCUIT_RECOVERY_TIME_SEC
                    logger.warning(
                        f"Trial probe failed for {key}. Circuit Breaker tripped to OPEN for {settings.CIRCUIT_RECOVERY_TIME_SEC}s."
                    )
                elif entry.state == CircuitState.CLOSED:
                    entry.failure_count += 1
                    entry.last_failure_time = now
                    if entry.failure_count >= settings.CIRCUIT_FAILURE_THRESHOLD:
                        entry.state = CircuitState.OPEN
                        entry.cooldown_until = now + settings.CIRCUIT_RECOVERY_TIME_SEC
                        logger.warning(
                            f"Circuit Breaker tripped to OPEN for {key} after {entry.failure_count} consecutive failures. "
                            f"Cooldown: {settings.CIRCUIT_RECOVERY_TIME_SEC}s."
                        )
            else:
                # Non-circuit failure (such as 4xx client rejection). Release probe if set.
                if entry.state == CircuitState.HALF_OPEN:
                    entry.probe_in_flight = False
                    entry.probe_started_at = 0.0

    async def release_probe_if_in_flight(self, key: str) -> None:
        """Release probe flag if unexpected exception aborted dispatch."""
        async with self._lock:
            entry = self._entries.get(key)
            if entry and entry.state == CircuitState.HALF_OPEN:
                entry.probe_in_flight = False
                entry.probe_started_at = 0.0

    async def reset(self, key: str) -> None:
        """Manually close the circuit and reset all failure counts."""
        async with self._lock:
            now = time.monotonic()
            entry = self._entries.get(key)
            if entry is None:
                entry = _CircuitEntry(now)
                self._entries[key] = entry
            entry.state = CircuitState.CLOSED
            entry.failure_count = 0
            entry.success_count = 0
            entry.cooldown_until = 0.0
            entry.probe_in_flight = False
            entry.probe_started_at = 0.0
            entry.last_activity = now
            logger.info(f"Circuit Breaker for {key} manually reset to CLOSED.")

    async def get_status(self, key: str) -> Dict[str, Any]:
        """Return the current circuit status for a target."""
        async with self._lock:
            now = time.monotonic()
            entry = self._entries.get(key)
            if entry is None:
                return {
                    "key": key,
                    "state": CircuitState.CLOSED.value,
                    "failure_count": 0,
                    "failure_threshold": settings.CIRCUIT_FAILURE_THRESHOLD,
                    "success_count": 0,
                    "success_threshold": settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD,
                    "cooldown_remaining_sec": 0.0,
                    "is_active": True,
                }

            remaining = 0.0
            if entry.state == CircuitState.OPEN:
                if now >= entry.cooldown_until:
                    # Transition to HALF_OPEN on query if cooldown expired
                    entry.state = CircuitState.HALF_OPEN
                    entry.success_count = 0
                    entry.probe_in_flight = False
                    entry.probe_started_at = 0.0
                else:
                    remaining = round(entry.cooldown_until - now, 1)

            return {
                "key": key,
                "state": entry.state.value,
                "failure_count": entry.failure_count,
                "failure_threshold": settings.CIRCUIT_FAILURE_THRESHOLD,
                "success_count": entry.success_count,
                "success_threshold": settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD,
                "cooldown_remaining_sec": max(0.0, remaining),
                "is_active": True,
            }

    def _evict_stale_entries(self, now: float) -> None:
        """Remove idle CLOSED entries to prevent memory growth."""
        stale_keys = [
            k for k, e in self._entries.items()
            if e.state == CircuitState.CLOSED
            and (now - e.last_activity) > self._idle_ttl
        ]
        for k in stale_keys:
            self._entries.pop(k, None)

    async def clear(self) -> None:
        """Clear all circuit breaker records."""
        async with self._lock:
            self._entries.clear()


# Global singleton instance
circuit_breaker = CircuitBreaker()
