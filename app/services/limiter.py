import asyncio
import time
from typing import Dict, Tuple


class _Bucket:
    __slots__ = ("tokens", "last_refill")

    def __init__(self, tokens: float, last_refill: float):
        self.tokens: float = tokens
        self.last_refill: float = last_refill


class TokenBucketLimiter:
    """
    Asynchronous in-memory Token Bucket rate limiter per endpoint.
    Guarantees that downstream delivery does not exceed configured rate limits.
    """

    def __init__(self, idle_ttl_seconds: float = 600.0):
        self._buckets: Dict[str, _Bucket] = {}
        self._lock = asyncio.Lock()
        self._idle_ttl = idle_ttl_seconds
        self._ops_count = 0

    async def acquire(
        self,
        endpoint_id: str,
        rate_per_minute: int = 60,
        burst: int = 10,
    ) -> Tuple[bool, float]:
        """
        Attempt to acquire 1 token for an endpoint.

        Returns:
            Tuple[bool, float]: (allowed, retry_after_seconds)
            If allowed is True, 1 token was consumed, retry_after is 0.0.
            If allowed is False, retry_after indicates wait seconds until 1 token is available.
        """
        safe_rate = max(rate_per_minute, 1)
        safe_burst = max(burst, 1)
        refill_rate = safe_rate / 60.0  # tokens per second

        async with self._lock:
            now = time.monotonic()
            self._ops_count += 1

            # Opportunistic eviction of stale buckets every 200 operations
            if self._ops_count >= 200:
                self._evict_stale_buckets(now)
                self._ops_count = 0

            bucket = self._buckets.get(endpoint_id)
            if bucket is None:
                # Initialize bucket with full burst capacity
                bucket = _Bucket(tokens=float(safe_burst), last_refill=now)
                self._buckets[endpoint_id] = bucket
            else:
                # Refill tokens based on elapsed time
                elapsed = max(0.0, now - bucket.last_refill)
                bucket.tokens = min(float(safe_burst), bucket.tokens + (elapsed * refill_rate))
                bucket.last_refill = now

            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0.0

            # Calculate exact seconds until 1 full token is refilled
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
        """Reset the bucket for a given endpoint."""
        async with self._lock:
            self._buckets.pop(endpoint_id, None)

    async def clear(self) -> None:
        """Clear all rate limiting buckets."""
        async with self._lock:
            self._buckets.clear()


# Global singleton limiter
limiter = TokenBucketLimiter()
