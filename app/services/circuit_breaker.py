"""Protect targets with a per-target circuit breaker.

The breaker keeps state in memory or in Redis. Redis state uses atomic Lua
scripts so that many processes share one view of each target.
"""

import asyncio
from collections import OrderedDict
import enum
import logging
import time
from typing import Dict, Tuple, Any

from app.config import settings
from app.services.redis_client import get_redis_client

logger = logging.getLogger(__name__)


class CircuitState(str, enum.Enum):
    """Define the operational states of a circuit breaker."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


def _flap_escalated_cooldown(
    now: float,
    closed_at: float,
    flap_count: int,
    *,
    recovery_sec: float,
    window_sec: float,
    max_cooldown_sec: float,
) -> Tuple[int, float]:
    """Compute the flap count and cooldown for a trip to OPEN.

    A trip within `window_sec` of the last CLOSED transition belongs to a flap
    cycle. Each cycle doubles the recovery cooldown (2^flap_count) up to
    `max_cooldown_sec`. A CLOSED period longer than the window resets the cycle.

    The Lua scripts in this module use the same formula. Update both together.

    Args:
        now: Current time in seconds.
        closed_at: Time of the last CLOSED transition, or 0.0 if none.
        flap_count: Current flap count.
        recovery_sec: Base cooldown in seconds.
        window_sec: Flap detection window in seconds.
        max_cooldown_sec: Maximum cooldown in seconds.

    Returns:
        A tuple of the new flap count and the cooldown in seconds.
    """
    if closed_at > 0.0 and (now - closed_at) < window_sec:
        new_flap_count = flap_count + 1
    else:
        new_flap_count = 0
    cooldown = min(recovery_sec * (2.0**new_flap_count), max_cooldown_sec)
    return new_flap_count, cooldown


class _CircuitEntry:
    """Hold the in-memory state of one circuit."""

    __slots__ = (
        "state",
        "failure_count",
        "success_count",
        "last_failure_time",
        "cooldown_until",
        "probe_in_flight",
        "probe_started_at",
        "last_activity",
        "closed_at",
        "flap_count",
    )

    def __init__(self, now: float):
        """Create a CLOSED entry.

        Args:
            now: Current time in seconds, used as the first activity time.
        """
        self.state: CircuitState = CircuitState.CLOSED
        self.failure_count: int = 0
        self.success_count: int = 0
        self.last_failure_time: float = 0.0
        self.cooldown_until: float = 0.0
        self.probe_in_flight: bool = False
        self.probe_started_at: float = 0.0
        self.last_activity: float = now
        self.closed_at: float = 0.0
        self.flap_count: int = 0


# Lua script: acquire a permit atomically in Redis.
_LUA_ACQUIRE_PERMIT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local failure_threshold = tonumber(ARGV[2])
local recovery_time_sec = tonumber(ARGV[3])
local half_open_success_threshold = tonumber(ARGV[4])
local probe_timeout_sec = tonumber(ARGV[5])
local ttl_sec = tonumber(ARGV[6])

local state = redis.call("HGET", key, "state")
if not state or state == "closed" then
    return {1, "0.0", 0}
end

if state == "open" then
    local cooldown_until = tonumber(redis.call("HGET", key, "cooldown_until") or "0")
    if now >= cooldown_until then
        -- Cooldown period completed. Switch to half_open and permit trial probe.
        redis.call("HMSET", key,
            "state", "half_open",
            "success_count", "0",
            "probe_in_flight", "1",
            "probe_started_at", tostring(now),
            "last_activity", tostring(now)
        )
        redis.call("EXPIRE", key, ttl_sec)
        return {1, "0.0", 1}
    end
    local remaining = cooldown_until - now
    if remaining < 0.5 then
        remaining = 0.5
    end
    return {0, string.format("%.2f", remaining), 0}
end

if state == "half_open" then
    local probe_in_flight = redis.call("HGET", key, "probe_in_flight")
    if probe_in_flight ~= "1" then
        redis.call("HMSET", key,
            "probe_in_flight", "1",
            "probe_started_at", tostring(now),
            "last_activity", tostring(now)
        )
        redis.call("EXPIRE", key, ttl_sec)
        return {1, "0.0", 1}
    end

    local probe_started_at = tonumber(redis.call("HGET", key, "probe_started_at") or "0")
    local probe_age = now - probe_started_at
    if probe_age >= probe_timeout_sec then
        -- Reclaim probe if it expired without reporting
        redis.call("HMSET", key,
            "probe_started_at", tostring(now),
            "last_activity", tostring(now)
        )
        redis.call("EXPIRE", key, ttl_sec)
        return {1, "0.0", 1}
    end

    -- Valid trial probe is in flight. Defer concurrent dispatch.
    return {0, "5.0", 0}
end

return {1, "0.0", 0}
"""

# Lua script: store an attempt result atomically in Redis.
_LUA_RECORD_RESULT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local is_success = (ARGV[2] == "1")
local is_circuit_error = (ARGV[3] == "1")
local failure_threshold = tonumber(ARGV[4])
local recovery_time_sec = tonumber(ARGV[5])
local half_open_success_threshold = tonumber(ARGV[6])
local ttl_sec = tonumber(ARGV[7])
local flap_window_sec = tonumber(ARGV[8])
local flap_max_cooldown_sec = tonumber(ARGV[9])

local state = redis.call("HGET", key, "state") or "closed"
local new_state = state
local tripped = 0

if is_success then
    if state == "half_open" then
        local success_count = tonumber(redis.call("HGET", key, "success_count") or "0") + 1
        if success_count >= half_open_success_threshold then
            new_state = "closed"
            redis.call("HMSET", key,
                "state", "closed",
                "failure_count", "0",
                "success_count", "0",
                "cooldown_until", "0.0",
                "closed_at", tostring(now),
                "probe_in_flight", "0",
                "probe_started_at", "0.0",
                "last_activity", tostring(now)
            )
        else
            redis.call("HMSET", key,
                "success_count", tostring(success_count),
                "probe_in_flight", "0",
                "probe_started_at", "0.0",
                "last_activity", tostring(now)
            )
        end
    elseif state == "closed" then
        redis.call("HMSET", key,
            "failure_count", "0",
            "probe_in_flight", "0",
            "last_activity", tostring(now)
        )
    end
elseif is_circuit_error then
    if state == "half_open" then
        new_state = "open"
        tripped = 1
        -- Flap escalation (Track 34): mirror of _flap_escalated_cooldown.
        local closed_at = tonumber(redis.call("HGET", key, "closed_at") or "0")
        local flap_count = tonumber(redis.call("HGET", key, "flap_count") or "0")
        local new_flap = 0
        if closed_at > 0 and (now - closed_at) < flap_window_sec then
            new_flap = flap_count + 1
        end
        local cooldown = recovery_time_sec * (2 ^ new_flap)
        if cooldown > flap_max_cooldown_sec then
            cooldown = flap_max_cooldown_sec
        end
        redis.call("HMSET", key,
            "state", "open",
            "success_count", "0",
            "cooldown_until", string.format("%.3f", now + cooldown),
            "flap_count", tostring(new_flap),
            "probe_in_flight", "0",
            "probe_started_at", "0.0",
            "last_activity", tostring(now)
        )
    elseif state == "closed" then
        local failure_count = tonumber(redis.call("HGET", key, "failure_count") or "0") + 1
        if failure_count >= failure_threshold then
            new_state = "open"
            tripped = 1
            -- Flap escalation (Track 34): mirror of _flap_escalated_cooldown.
            local closed_at = tonumber(redis.call("HGET", key, "closed_at") or "0")
            local flap_count = tonumber(redis.call("HGET", key, "flap_count") or "0")
            local new_flap = 0
            if closed_at > 0 and (now - closed_at) < flap_window_sec then
                new_flap = flap_count + 1
            end
            local cooldown = recovery_time_sec * (2 ^ new_flap)
            if cooldown > flap_max_cooldown_sec then
                cooldown = flap_max_cooldown_sec
            end
            redis.call("HMSET", key,
                "state", "open",
                "failure_count", tostring(failure_count),
                "cooldown_until", string.format("%.3f", now + cooldown),
                "flap_count", tostring(new_flap),
                "last_activity", tostring(now)
            )
        else
            redis.call("HMSET", key,
                "failure_count", tostring(failure_count),
                "last_activity", tostring(now)
            )
        end
    end
else
    -- Non-circuit failure (such as 4xx). Release probe if set.
    if state == "half_open" then
        redis.call("HMSET", key,
            "probe_in_flight", "0",
            "probe_started_at", "0.0",
            "last_activity", tostring(now)
        )
    end
end

redis.call("EXPIRE", key, ttl_sec)
return {new_state, tripped}
"""

# Lua script: reset the circuit state atomically in Redis.
_LUA_RESET = """
local key = KEYS[1]
local now = ARGV[1]
local ttl_sec = tonumber(ARGV[2])
redis.call("HMSET", key,
    "state", "closed",
    "failure_count", "0",
    "success_count", "0",
    "cooldown_until", "0.0",
    "closed_at", "0.0",
    "flap_count", "0",
    "probe_in_flight", "0",
    "probe_started_at", "0.0",
    "last_activity", now
)
redis.call("EXPIRE", key, ttl_sec)
return 1
"""

# Lua script: release a probe atomically in Redis.
_LUA_RELEASE_PROBE = """
local key = KEYS[1]
local state = redis.call("HGET", key, "state")
if state == "half_open" then
    redis.call("HMSET", key, "probe_in_flight", "0", "probe_started_at", "0.0")
end
return 1
"""


class CircuitBreaker:
    """
    Circuit Breaker per downstream target.
    Supports in-memory backend and distributed Redis backend with atomic Lua scripts.

    States:
      - CLOSED: Outbound requests dispatch normally.
      - OPEN: Outbound requests are blocked. Events fast-reschedule.
      - HALF_OPEN: Exactly one trial probe executes to test recovery.
    """

    def __init__(self, idle_ttl_sec: float = 3600.0, max_entries: int = 10_000):
        self._entries: OrderedDict[str, _CircuitEntry] = OrderedDict()
        self._lock = asyncio.Lock()
        self._idle_ttl = idle_ttl_sec
        self._max_entries = max(100, int(max_entries))
        self._ops_count = 0

    def _evict_if_full(self) -> None:
        """Evict only idle CLOSED entries when at capacity; never evict OPEN/HALF_OPEN."""
        if len(self._entries) < self._max_entries:
            return
        for k in list(self._entries.keys()):
            e = self._entries[k]
            if e.state == CircuitState.CLOSED and e.failure_count == 0 and e.flap_count == 0:
                self._entries.pop(k, None)
                if len(self._entries) < self._max_entries:
                    return
        for k in list(self._entries.keys()):
            if self._entries[k].state == CircuitState.CLOSED:
                self._entries.pop(k, None)
                if len(self._entries) < self._max_entries:
                    return

    def _redis_key(self, key: str) -> str:
        return f"deadhook:cb:{key}"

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

        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    now = time.time()
                    res = await client.eval(
                        _LUA_ACQUIRE_PERMIT,
                        1,
                        self._redis_key(key),
                        str(now),
                        str(settings.CIRCUIT_FAILURE_THRESHOLD),
                        str(settings.CIRCUIT_RECOVERY_TIME_SEC),
                        str(settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD),
                        str(settings.CIRCUIT_PROBE_TIMEOUT_SEC),
                        str(int(self._idle_ttl)),
                    )
                    allowed = bool(res[0])
                    cooldown = float(res[1])
                    is_probe = bool(res[2])
                    return allowed, cooldown, is_probe
                if not settings.DEBUG:
                    return False, 5.0, False
            except Exception as e:
                logger.error("Redis error in circuit_breaker.acquire_permit for %s: %s", key, e)
                if not settings.DEBUG:
                    # In production, fail-closed to protect downstream servers
                    return False, 5.0, False

        # In-memory execution path
        async with self._lock:
            now = time.monotonic()
            self._ops_count += 1
            if self._ops_count >= 200:
                self._evict_stale_entries(now)
                self._ops_count = 0

            entry = self._entries.get(key)
            if entry is None:
                self._evict_if_full()
                entry = _CircuitEntry(now)
                self._entries[key] = entry
            else:
                self._entries.move_to_end(key)

            entry.last_activity = now

            if entry.state == CircuitState.CLOSED:
                return True, 0.0, False

            if entry.state == CircuitState.OPEN:
                if now >= entry.cooldown_until:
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

                probe_age = now - entry.probe_started_at
                if probe_age >= settings.CIRCUIT_PROBE_TIMEOUT_SEC:
                    logger.warning(
                        f"Trial probe for {key} did not report a result within "
                        f"{settings.CIRCUIT_PROBE_TIMEOUT_SEC}s. Reclaiming the probe."
                    )
                    entry.probe_started_at = now
                    return True, 0.0, True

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

        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    now = time.time()
                    res = await client.eval(
                        _LUA_RECORD_RESULT,
                        1,
                        self._redis_key(key),
                        str(now),
                        "1" if is_success else "0",
                        "1" if is_circuit_error else "0",
                        str(settings.CIRCUIT_FAILURE_THRESHOLD),
                        str(settings.CIRCUIT_RECOVERY_TIME_SEC),
                        str(settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD),
                        str(int(self._idle_ttl)),
                        str(settings.CIRCUIT_FLAP_WINDOW_SEC),
                        str(settings.CIRCUIT_FLAP_MAX_COOLDOWN_SEC),
                    )
                    if isinstance(res, (list, tuple)) and len(res) >= 2:
                        raw_state = res[0].decode("utf-8") if isinstance(res[0], bytes) else str(res[0])
                        return {"state": raw_state, "tripped": bool(int(res[1]))}
                    return {"state": CircuitState.CLOSED.value, "tripped": False}
            except Exception as e:
                logger.error("Redis error in circuit_breaker.record_result for %s: %s", key, e)
                if not settings.DEBUG:
                    return {"state": CircuitState.OPEN.value, "tripped": False}

        # In-memory execution path
        async with self._lock:
            now = time.monotonic()
            entry = self._entries.get(key)
            if entry is None:
                self._evict_if_full()
                entry = _CircuitEntry(now)
                self._entries[key] = entry
            else:
                self._entries.move_to_end(key)

            entry.last_activity = now
            tripped = False

            if is_success:
                if entry.state == CircuitState.HALF_OPEN:
                    entry.probe_in_flight = False
                    entry.probe_started_at = 0.0
                    entry.success_count += 1
                    if entry.success_count >= settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD:
                        closed_after = entry.success_count
                        entry.state = CircuitState.CLOSED
                        entry.failure_count = 0
                        entry.success_count = 0
                        entry.cooldown_until = 0.0
                        entry.closed_at = now
                        logger.info(f"Circuit Breaker for {key} closed after {closed_after} successful probes.")
                elif entry.state == CircuitState.CLOSED:
                    entry.failure_count = 0
                    entry.probe_in_flight = False
            elif is_circuit_error:
                if entry.state == CircuitState.HALF_OPEN:
                    entry.probe_in_flight = False
                    entry.probe_started_at = 0.0
                    entry.state = CircuitState.OPEN
                    tripped = True
                    entry.success_count = 0
                    new_flap_count, cooldown_sec = _flap_escalated_cooldown(
                        now,
                        entry.closed_at,
                        entry.flap_count,
                        recovery_sec=settings.CIRCUIT_RECOVERY_TIME_SEC,
                        window_sec=settings.CIRCUIT_FLAP_WINDOW_SEC,
                        max_cooldown_sec=settings.CIRCUIT_FLAP_MAX_COOLDOWN_SEC,
                    )
                    entry.flap_count = new_flap_count
                    entry.cooldown_until = now + cooldown_sec
                    if new_flap_count > 0:
                        logger.warning(
                            f"Trial probe failed for {key}. Circuit Breaker tripped to OPEN for "
                            f"{cooldown_sec:.1f}s (flap cycle {new_flap_count} within the "
                            f"{settings.CIRCUIT_FLAP_WINDOW_SEC:.0f}s window)."
                        )
                    else:
                        logger.warning(
                            f"Trial probe failed for {key}. Circuit Breaker tripped to OPEN for {cooldown_sec:.1f}s."
                        )
                elif entry.state == CircuitState.CLOSED:
                    entry.failure_count += 1
                    entry.last_failure_time = now
                    if entry.failure_count >= settings.CIRCUIT_FAILURE_THRESHOLD:
                        entry.state = CircuitState.OPEN
                        tripped = True
                        new_flap_count, cooldown_sec = _flap_escalated_cooldown(
                            now,
                            entry.closed_at,
                            entry.flap_count,
                            recovery_sec=settings.CIRCUIT_RECOVERY_TIME_SEC,
                            window_sec=settings.CIRCUIT_FLAP_WINDOW_SEC,
                            max_cooldown_sec=settings.CIRCUIT_FLAP_MAX_COOLDOWN_SEC,
                        )
                        entry.flap_count = new_flap_count
                        entry.cooldown_until = now + cooldown_sec
                        if new_flap_count > 0:
                            logger.warning(
                                f"Circuit Breaker tripped to OPEN for {key} after {entry.failure_count} consecutive "
                                f"failures. Cooldown: {cooldown_sec:.1f}s (flap cycle {new_flap_count} within the "
                                f"{settings.CIRCUIT_FLAP_WINDOW_SEC:.0f}s window)."
                            )
                        else:
                            logger.warning(
                                f"Circuit Breaker tripped to OPEN for {key} after {entry.failure_count} consecutive "
                                f"failures. Cooldown: {cooldown_sec:.1f}s."
                            )
            else:
                if entry.state == CircuitState.HALF_OPEN:
                    entry.probe_in_flight = False
                    entry.probe_started_at = 0.0

            return {"state": entry.state.value, "tripped": tripped}

    async def release_probe_if_in_flight(self, key: str) -> None:
        """Release probe flag if unexpected exception aborted dispatch."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    await client.eval(_LUA_RELEASE_PROBE, 1, self._redis_key(key))
                    return
            except Exception as e:
                logger.error("Redis error in circuit_breaker.release_probe_if_in_flight for %s: %s", key, e)
                if not settings.DEBUG:
                    return

        async with self._lock:
            entry = self._entries.get(key)
            if entry and entry.state == CircuitState.HALF_OPEN:
                entry.probe_in_flight = False
                entry.probe_started_at = 0.0

    async def reset(self, key: str) -> None:
        """Manually close the circuit and reset all failure counts."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    now = time.time()
                    await client.eval(
                        _LUA_RESET,
                        1,
                        self._redis_key(key),
                        str(now),
                        str(int(self._idle_ttl)),
                    )
                    logger.info(f"Circuit Breaker for {key} manually reset to CLOSED (Redis).")
                    return
            except Exception as e:
                logger.error("Redis error in circuit_breaker.reset for %s: %s", key, e)
                if not settings.DEBUG:
                    return

        async with self._lock:
            now = time.monotonic()
            entry = self._entries.get(key)
            if entry is None:
                self._evict_if_full()
                entry = _CircuitEntry(now)
                self._entries[key] = entry
            else:
                self._entries.move_to_end(key)
            entry.state = CircuitState.CLOSED
            entry.failure_count = 0
            entry.success_count = 0
            entry.cooldown_until = 0.0
            entry.probe_in_flight = False
            entry.probe_started_at = 0.0
            entry.closed_at = 0.0
            entry.flap_count = 0
            entry.last_activity = now
            logger.info(f"Circuit Breaker for {key} manually reset to CLOSED.")

    async def get_status(self, key: str) -> Dict[str, Any]:
        """Return the current circuit status for a target."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    now = time.time()
                    raw = await client.hgetall(self._redis_key(key))
                    if not raw:
                        return {
                            "key": key,
                            "state": CircuitState.CLOSED.value,
                            "failure_count": 0,
                            "failure_threshold": settings.CIRCUIT_FAILURE_THRESHOLD,
                            "success_count": 0,
                            "success_threshold": settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD,
                            "cooldown_remaining_sec": 0.0,
                            "is_active": True,
                            "flap_count": 0,
                            "is_flapping": False,
                        }

                    state_str = raw.get("state", CircuitState.CLOSED.value)
                    failure_count = int(raw.get("failure_count", 0))
                    success_count = int(raw.get("success_count", 0))
                    cooldown_until = float(raw.get("cooldown_until", 0.0))
                    closed_at = float(raw.get("closed_at", 0.0) or 0.0)
                    flap_count = int(raw.get("flap_count", 0) or 0)
                    is_flapping = (
                        flap_count > 0
                        and closed_at > 0.0
                        and (now - closed_at) < settings.CIRCUIT_FLAP_WINDOW_SEC
                    )

                    remaining = 0.0
                    if state_str == CircuitState.OPEN.value:
                        if now >= cooldown_until:
                            state_str = CircuitState.HALF_OPEN.value
                            success_count = 0
                        else:
                            remaining = round(cooldown_until - now, 1)

                    return {
                        "key": key,
                        "state": state_str,
                        "failure_count": failure_count,
                        "failure_threshold": settings.CIRCUIT_FAILURE_THRESHOLD,
                        "success_count": success_count,
                        "success_threshold": settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD,
                        "cooldown_remaining_sec": max(0.0, remaining),
                        "is_active": True,
                        "flap_count": flap_count,
                        "is_flapping": is_flapping,
                    }
            except Exception as e:
                logger.error("Redis error in circuit_breaker.get_status for %s: %s", key, e)
                if not settings.DEBUG:
                    return {
                        "key": key,
                        "state": CircuitState.OPEN.value,
                        "failure_count": settings.CIRCUIT_FAILURE_THRESHOLD,
                        "failure_threshold": settings.CIRCUIT_FAILURE_THRESHOLD,
                        "success_count": 0,
                        "success_threshold": settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD,
                        "cooldown_remaining_sec": 5.0,
                        "is_active": False,
                        "flap_count": 0,
                        "is_flapping": False,
                    }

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
                    "flap_count": 0,
                    "is_flapping": False,
                }

            state_str = entry.state.value
            success_count = entry.success_count
            remaining = 0.0
            if entry.state == CircuitState.OPEN:
                if now >= entry.cooldown_until:
                    state_str = CircuitState.HALF_OPEN.value
                    success_count = 0
                else:
                    remaining = round(entry.cooldown_until - now, 1)

            return {
                "key": key,
                "state": state_str,
                "failure_count": entry.failure_count,
                "failure_threshold": settings.CIRCUIT_FAILURE_THRESHOLD,
                "success_count": success_count,
                "success_threshold": settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD,
                "cooldown_remaining_sec": max(0.0, remaining),
                "is_active": True,
                "flap_count": entry.flap_count,
                "is_flapping": (
                    entry.flap_count > 0
                    and entry.closed_at > 0.0
                    and (now - entry.closed_at) < settings.CIRCUIT_FLAP_WINDOW_SEC
                ),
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

    async def remove(self, key: str) -> None:
        """Delete a circuit entry completely (used on endpoint/destination deletion)."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    await client.delete(self._redis_key(key))
            except Exception as e:
                logger.error("Redis error in circuit_breaker.remove for %s: %s", key, e)
        async with self._lock:
            self._entries.pop(key, None)

    async def clear(self) -> None:
        """Clear all circuit breaker records."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    keys = []
                    async for k in client.scan_iter("deadhook:cb:*"):
                        keys.append(k)
                    if keys:
                        await client.delete(*keys)
            except Exception as e:
                logger.error("Redis error in circuit_breaker.clear: %s", e)

        async with self._lock:
            self._entries.clear()


# Global singleton instance
circuit_breaker = CircuitBreaker()
