"""Token bucket rate limiting for inbound and egress traffic.

The limiter caps how fast one identifier can consume tokens. It serves
in-memory buckets in a single process and Redis buckets across workers. The
Redis path runs one Lua script per acquire, so the read, refill, and write
steps stay atomic between concurrent workers.
"""
import asyncio
from collections import OrderedDict
import logging
import math
import time
from typing import Dict, Tuple

from app.config import settings
from app.services.redis_client import get_redis_client

logger = logging.getLogger(__name__)


class _Bucket:
    # __slots__ keeps each bucket small. The dict can hold one bucket per
    # endpoint, IP address, or user.
    __slots__ = ("tokens", "last_refill", "burst", "refill_rate")

    def __init__(
        self,
        tokens: float,
        last_refill: float,
        burst: float = 10.0,
        refill_rate: float = 1.0,
    ):
        self.tokens: float = tokens
        self.last_refill: float = last_refill
        self.burst: float = burst
        self.refill_rate: float = refill_rate


# Atomic Lua script for token bucket rate limiting in Redis
# The script takes the timestamp from the caller. All app instances must
# share one clock source, or a skewed instance refills buckets wrongly.
_LUA_ACQUIRE_TOKEN = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local refill_rate = tonumber(ARGV[3])
local ttl_sec = tonumber(ARGV[4])

local data = redis.call("HMGET", key, "tokens", "last_refill")
local tokens = tonumber(data[1])
local last_refill = tonumber(data[2])

if not tokens or not last_refill then
    tokens = burst
    last_refill = now
else
    local elapsed = now - last_refill
    if elapsed > 0 then
        tokens = math.min(burst, tokens + (elapsed * refill_rate))
        last_refill = now
    end
end

if tokens >= 1.0 then
    tokens = tokens - 1.0
    redis.call("HMSET", key, "tokens", tostring(tokens), "last_refill", tostring(last_refill))
    redis.call("EXPIRE", key, ttl_sec)
    return {1, "0.0"}
else
    local deficit = 1.0 - tokens
    local retry_after = deficit / refill_rate
    if retry_after < 0.1 then
        retry_after = 0.1
    end
    redis.call("HMSET", key, "tokens", tostring(tokens), "last_refill", tostring(last_refill))
    redis.call("EXPIRE", key, ttl_sec)
    return {0, string.format("%.3f", retry_after)}
end
"""


class TokenBucketLimiter:
    """
    Token Bucket rate limiter per key (endpoint ID, IP address, or user ID).
    Supports in-memory backend and distributed Redis backend with atomic Lua scripts.
    Guarantees that traffic does not exceed configured rate limits.
    """

    def __init__(
        self,
        idle_ttl_seconds: float = 600.0,
        prefix: str = "limiter",
        max_entries: int = 50_000,
    ):
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()
        self._lock = asyncio.Lock()
        self._idle_ttl = idle_ttl_seconds
        self._prefix = prefix
        self._max_entries = max(100, int(max_entries))
        self._ops_count = 0

    def _evict_for_capacity(self, now: float) -> bool:
        """Evict expired or unthrottled buckets first; fail closed if all are throttled.

        The sweep removes a batch of idle buckets (about 5% of the table) so a
        table at capacity does not run a full scan on every new key.
        """
        self._evict_stale_buckets(now)
        if len(self._buckets) < self._max_entries:
            return True
        evict_batch = max(1, self._max_entries // 20)
        evicted = 0
        for k in list(self._buckets.keys()):
            b = self._buckets[k]
            elapsed = max(0.0, now - b.last_refill)
            effective_tokens = min(b.burst, b.tokens + elapsed * b.refill_rate)
            if effective_tokens >= max(0.0, b.burst - 1.0):
                self._buckets.pop(k, None)
                evicted += 1
                if evicted >= evict_batch:
                    break
        return len(self._buckets) < self._max_entries

    def _redis_key(self, key: str) -> str:
        return f"deadhook:{self._prefix}:{key}"

    async def acquire(
        self,
        endpoint_id: str,
        rate_per_minute: int = 60,
        burst: int = 10,
    ) -> Tuple[bool, float]:
        """
        Attempt to acquire 1 token for an identifier.

        Returns:
            Tuple[bool, float]: (allowed, retry_after_seconds)
            If allowed is True, 1 token was consumed, retry_after is 0.0.
            If allowed is False, retry_after indicates wait seconds until 1 token is available.
        """
        safe_rate = max(rate_per_minute, 1)
        safe_burst = max(burst, 1)
        refill_rate = safe_rate / 60.0  # tokens per second

        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    now = time.time()
                    # Keep the key alive for the time a full refill needs,
                    # plus a margin. A short TTL would drop the bucket and
                    # reset the refill state mid-stream.
                    ttl_sec = int(max(self._idle_ttl, math.ceil(safe_burst / refill_rate) + 60))
                    res = await client.eval(
                        _LUA_ACQUIRE_TOKEN,
                        1,
                        self._redis_key(endpoint_id),
                        str(now),
                        str(safe_burst),
                        str(refill_rate),
                        str(ttl_sec),
                    )
                    allowed = bool(res[0])
                    retry_after = float(res[1])
                    return allowed, retry_after
                if not settings.DEBUG:
                    return False, 1.0
            except Exception as e:
                logger.error("Redis error in limiter.acquire for %s: %s", endpoint_id, e)
                if not settings.DEBUG:
                    # In production, fail-closed to prevent abuse during Redis outages
                    return False, 1.0

        # Debug builds fall through to the local memory path after a Redis
        # failure, so a developer can run without Redis. Production fails
        # closed above instead.
        # In-memory execution path
        async with self._lock:
            now = time.monotonic()
            self._ops_count += 1

            if self._ops_count >= 200:
                self._evict_stale_buckets(now)
                self._ops_count = 0

            bucket = self._buckets.get(endpoint_id)
            if bucket is None:
                if len(self._buckets) >= self._max_entries and not self._evict_for_capacity(now):
                    # Fail closed if every tracked bucket is actively throttled.
                    return False, 1.0
                bucket = _Bucket(
                    tokens=float(safe_burst),
                    last_refill=now,
                    burst=float(safe_burst),
                    refill_rate=refill_rate,
                )
                self._buckets[endpoint_id] = bucket
            else:
                self._buckets.move_to_end(endpoint_id)
                elapsed = max(0.0, now - bucket.last_refill)
                bucket.tokens = min(float(safe_burst), bucket.tokens + (elapsed * refill_rate))
                bucket.last_refill = now
                bucket.burst = float(safe_burst)
                bucket.refill_rate = refill_rate

            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0.0

            deficit = 1.0 - bucket.tokens
            retry_after = deficit / refill_rate
            return False, max(retry_after, 0.1)

    def _evict_stale_buckets(self, now: float) -> None:
        """Remove idle buckets to prevent memory leaks."""
        stale_keys = [
            k for k, b in self._buckets.items()
            if (now - b.last_refill) > self._idle_ttl
        ]
        for k in stale_keys:
            self._buckets.pop(k, None)

    async def reset(self, endpoint_id: str) -> None:
        """Reset the bucket for a given identifier."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    await client.delete(self._redis_key(endpoint_id))
            except Exception as e:
                logger.error("Redis error in limiter.reset for %s: %s", endpoint_id, e)

        async with self._lock:
            self._buckets.pop(endpoint_id, None)

    async def clear(self) -> None:
        """Clear all rate limiting buckets in this namespace."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    keys = []
                    async for k in client.scan_iter(f"deadhook:{self._prefix}:*"):
                        keys.append(k)
                    if keys:
                        await client.delete(*keys)
            except Exception as e:
                logger.error("Redis error in limiter.clear: %s", e)

        async with self._lock:
            self._buckets.clear()


# Global singleton limiter with dedicated Redis namespace prefix.
limiter = TokenBucketLimiter(prefix="limiter:endpoint")
