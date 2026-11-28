"""Daily per-user webhook ingest quota service.

Tracks daily UTC webhook counts with atomic memory or Redis Lua counters.
Hydrates missing counters once from PostgreSQL or SQLite on cold start.

Redis keeps the limit consistent across worker processes. The database seed
stops a restart from resetting the usage that a user already paid for.
"""

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Endpoint, WebhookEvent
from app.services.redis_client import get_redis_client

logger = logging.getLogger(__name__)


# Redis runs each Lua script as one atomic block. A plain GET and INCR would let
# concurrent workers consume the same quota unit twice.
_LUA_CONSUME_QUOTA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl_sec = tonumber(ARGV[2])

local raw = redis.call("GET", key)
if not raw then
    return {-1, 0}
end

local current = tonumber(raw) or 0
if current >= limit then
    return {0, current}
end

local next_val = redis.call("INCR", key)
redis.call("EXPIRE", key, ttl_sec)
return {1, next_val}
"""

# The seed script writes the database count and the increment in one atomic block.
# A separate GET and SET would race with other workers and double-spend the quota.
_LUA_SEED_AND_CONSUME_QUOTA = """
local key = KEYS[1]
local seed_count = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local ttl_sec = tonumber(ARGV[3])

local raw = redis.call("GET", key)
local current
if not raw then
    redis.call("SET", key, tostring(seed_count), "EX", ttl_sec)
    current = seed_count
else
    current = tonumber(raw) or 0
end

if current >= limit then
    return {0, current}
end

local next_val = redis.call("INCR", key)
redis.call("EXPIRE", key, ttl_sec)
return {1, next_val}
"""

# Release must target the same counter that consume used, or a duplicate webhook
# would free a unit from the wrong store. The DECR stops at zero, so a release
# without a matching consume cannot create free quota.
_LUA_RELEASE_QUOTA = """
local key = KEYS[1]
local raw = redis.call("GET", key)
if not raw then
    return 0
end

local current = tonumber(raw) or 0
if current <= 0 then
    return 0
end

return redis.call("DECR", key)
"""


@dataclass(slots=True, frozen=True)
class QuotaResult:
    """Result of one daily ingest quota check or usage query."""

    allowed: bool
    used: int
    limit: int
    remaining: int
    reset_at: datetime
    retry_after_sec: int
    day_key: str
    consumed: bool = False


def get_daily_quota_limit(plan: Optional[str]) -> int:
    """Return the daily ingest limit for the given user plan."""
    if (plan or "free").lower() == "pro":
        return max(1, int(settings.INGEST_DAILY_QUOTA_PRO))
    return max(1, int(settings.INGEST_DAILY_QUOTA_FREE))


def build_quota_scope_key(user_id: Optional[str], endpoint_id: str) -> str:
    """Build the quota scope key for a user or an unowned endpoint."""
    if user_id:
        return f"user:{user_id}"
    return f"endpoint:{endpoint_id}"


def _utc_day_window(
    now: Optional[datetime] = None,
) -> Tuple[str, datetime, datetime, int]:
    """Return the UTC day key, day bounds, and seconds until UTC midnight.

    The quota resets at UTC midnight for every user, independent of the server
    time zone. A naive datetime counts as UTC, so callers cannot create a
    local-time window by accident.
    """
    if now is None:
        current = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=timezone.utc)
    else:
        current = now.astimezone(timezone.utc)

    day_str = current.strftime("%Y-%m-%d")
    day_start = datetime(current.year, current.month, current.day, tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)
    seconds_until_reset = max(1, math.ceil((day_end - current).total_seconds()))
    return day_str, day_start, day_end, seconds_until_reset


async def _count_today_events(
    db: AsyncSession,
    user_id: Optional[str],
    endpoint_id: Optional[str],
    day_start: datetime,
    day_end: datetime,
) -> int:
    """Count root webhook events stored today for one user or orphan endpoint.

    Only root events count. Duplicate payloads are free, so the buffer does not
    charge one inbound webhook payload many times.
    """
    if user_id:
        stmt = (
            select(func.count(WebhookEvent.id))
            .join(Endpoint, WebhookEvent.endpoint_id == Endpoint.id)
            .where(
                Endpoint.user_id == user_id,
                WebhookEvent.parent_event_id.is_(None),
                WebhookEvent.is_duplicate.is_(False),
                WebhookEvent.created_at >= day_start,
                WebhookEvent.created_at < day_end,
            )
        )
    else:
        stmt = select(func.count(WebhookEvent.id)).where(
            WebhookEvent.endpoint_id == endpoint_id,
            WebhookEvent.parent_event_id.is_(None),
            WebhookEvent.is_duplicate.is_(False),
            WebhookEvent.created_at >= day_start,
            WebhookEvent.created_at < day_end,
        )

    result = await db.execute(stmt)
    return int(result.scalar() or 0)


def _build_usage_result(
    used: int,
    limit: int,
    day_end: datetime,
    day_str: str,
    seconds_until_reset: int,
) -> QuotaResult:
    """Build a read-only QuotaResult from an observed daily count."""
    allowed = used < limit
    return QuotaResult(
        allowed=allowed,
        used=used,
        limit=limit,
        remaining=max(0, limit - used),
        reset_at=day_end,
        retry_after_sec=0 if allowed else seconds_until_reset,
        day_key=day_str,
        consumed=False,
    )


class DailyIngestQuota:
    """Enforces daily UTC ingest limits with memory or Redis atomic counters."""

    def __init__(self, prefix: str = "quota:ingest"):
        self._counts: Dict[Tuple[str, str], int] = {}
        self._lock = asyncio.Lock()
        self._seed_locks: Dict[Tuple[str, str], asyncio.Lock] = {}
        self._last_evict_day: str = ""
        self._prefix = prefix

    def _redis_key(self, scope_key: str, day_str: str) -> str:
        return f"deadhook:{self._prefix}:{scope_key}:{day_str}"

    def _try_consume_memory_locked(
        self,
        cache_key: Tuple[str, str],
        limit: int,
        day_end: datetime,
        day_str: str,
        seconds_until_reset: int,
    ) -> QuotaResult:
        """Check and increment a hydrated memory counter under self._lock.

        The asyncio lock gives single-process correctness. A multi-process
        deployment needs the Redis path for the same guarantee.
        """
        current = self._counts.get(cache_key, 0)
        if current >= limit:
            return QuotaResult(
                allowed=False,
                used=current,
                limit=limit,
                remaining=0,
                reset_at=day_end,
                retry_after_sec=seconds_until_reset,
                day_key=day_str,
                consumed=False,
            )
        next_count = current + 1
        self._counts[cache_key] = next_count
        return QuotaResult(
            allowed=True,
            used=next_count,
            limit=limit,
            remaining=max(0, limit - next_count),
            reset_at=day_end,
            retry_after_sec=0,
            day_key=day_str,
            consumed=True,
        )

    def _evict_previous_days(self, day_str: str) -> None:
        """Remove counters from earlier UTC days while holding self._lock.

        The guard makes eviction run once per day, not once per request. The
        worker keeps seed locks that another task still holds.
        """
        if day_str == self._last_evict_day:
            return
        stale_count_keys = [k for k in self._counts if k[1] < day_str]
        for k in stale_count_keys:
            self._counts.pop(k, None)

        stale_lock_keys = [
            k
            for k, lock in self._seed_locks.items()
            if k[1] < day_str and not lock.locked()
        ]
        for k in stale_lock_keys:
            self._seed_locks.pop(k, None)

        self._last_evict_day = day_str

    async def _ensure_memory_seeded(
        self,
        db: AsyncSession,
        *,
        seed_lock: asyncio.Lock,
        cache_key: Tuple[str, str],
        user_id: Optional[str],
        endpoint_id: Optional[str],
        day_start: datetime,
        day_end: datetime,
    ) -> int:
        """Hydrate one memory counter from the database once under seed_lock.

        The seed lock serializes hydration for one user and day, so concurrent
        requests do not run the count query twice.
        """
        async with seed_lock:
            async with self._lock:
                if cache_key in self._counts:
                    return self._counts[cache_key]

            # Query the database outside self._lock so other users do not stall.
            db_count = await _count_today_events(
                db,
                user_id=user_id,
                endpoint_id=endpoint_id,
                day_start=day_start,
                day_end=day_end,
            )
            async with self._lock:
                return self._counts.setdefault(cache_key, db_count)

    async def consume(
        self,
        db: AsyncSession,
        *,
        user_id: Optional[str],
        endpoint_id: str,
        plan: Optional[str],
        now: Optional[datetime] = None,
    ) -> QuotaResult:
        """Consume one daily quota unit if usage is below the plan limit."""
        day_str, day_start, day_end, seconds_until_reset = _utc_day_window(now)
        limit = get_daily_quota_limit(plan)
        scope_key = build_quota_scope_key(user_id, endpoint_id)

        if not settings.INGEST_QUOTA_ENABLED:
            return QuotaResult(
                allowed=True,
                used=0,
                limit=limit,
                remaining=limit,
                reset_at=day_end,
                retry_after_sec=0,
                day_key=day_str,
                consumed=False,
            )

        if settings.STATE_BACKEND == "redis":
            redis_key = self._redis_key(scope_key, day_str)
            # The extra hour absorbs clock skew between workers before the day resets.
            ttl_sec = seconds_until_reset + 3600
            try:
                client = get_redis_client()
                if client is not None:
                    res = await client.eval(
                        _LUA_CONSUME_QUOTA,
                        1,
                        redis_key,
                        str(limit),
                        str(ttl_sec),
                    )
                    status_code = int(res[0])
                    used_count = int(res[1])

                    # A missing key returns -1. The seed count then comes from the
                    # database, so a Redis restart does not reset paid usage.
                    if status_code == -1:
                        seed_count = await _count_today_events(
                            db,
                            user_id=user_id,
                            endpoint_id=endpoint_id,
                            day_start=day_start,
                            day_end=day_end,
                        )
                        res = await client.eval(
                            _LUA_SEED_AND_CONSUME_QUOTA,
                            1,
                            redis_key,
                            str(seed_count),
                            str(limit),
                            str(ttl_sec),
                        )
                        status_code = int(res[0])
                        used_count = int(res[1])

                    allowed = status_code == 1
                    return QuotaResult(
                        allowed=allowed,
                        used=used_count,
                        limit=limit,
                        remaining=max(0, limit - used_count),
                        reset_at=day_end,
                        retry_after_sec=0 if allowed else seconds_until_reset,
                        day_key=day_str,
                        consumed=allowed,
                    )
                if not settings.DEBUG:
                    # AUD-01: no Redis client outside DEBUG -> fail closed, no memory fallthrough.
                    raise RuntimeError("Redis client unavailable")
            except Exception as exc:
                logger.error("Redis error in daily_quota.consume for %s: %s", scope_key, exc)
                if not settings.DEBUG:
                    # Fail closed in production so Redis outages do not allow unbounded ingest.
                    return QuotaResult(
                        allowed=False,
                        used=limit,
                        limit=limit,
                        remaining=0,
                        reset_at=day_end,
                        retry_after_sec=1,
                        day_key=day_str,
                        consumed=False,
                    )

        # In DEBUG, or without Redis, the request falls through to memory counters.
        cache_key = (scope_key, day_str)
        seed_lock: Optional[asyncio.Lock] = None
        async with self._lock:
            self._evict_previous_days(day_str)
            if cache_key in self._counts:
                return self._try_consume_memory_locked(
                    cache_key, limit, day_end, day_str, seconds_until_reset
                )
            seed_lock = self._seed_locks.setdefault(cache_key, asyncio.Lock())

        await self._ensure_memory_seeded(
            db,
            seed_lock=seed_lock,
            cache_key=cache_key,
            user_id=user_id,
            endpoint_id=endpoint_id,
            day_start=day_start,
            day_end=day_end,
        )

        async with self._lock:
            return self._try_consume_memory_locked(
                cache_key, limit, day_end, day_str, seconds_until_reset
            )

    async def release(
        self,
        *,
        user_id: Optional[str],
        endpoint_id: str,
        day_key: str,
    ) -> None:
        """Return one consumed quota unit when event persistence fails.

        Callers release on duplicate webhook payloads and failed persistence, so
        a blocked payload does not spend the quota. Redis errors stay logged;
        release is best effort and never raises to the caller.
        """
        scope_key = build_quota_scope_key(user_id, endpoint_id)

        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    await client.eval(
                        _LUA_RELEASE_QUOTA,
                        1,
                        self._redis_key(scope_key, day_key),
                    )
                    return
            except Exception as exc:
                logger.error("Redis error in daily_quota.release for %s: %s", scope_key, exc)

        cache_key = (scope_key, day_key)
        async with self._lock:
            current = self._counts.get(cache_key)
            if current is not None and current > 0:
                self._counts[cache_key] = current - 1

    async def get_usage(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        plan: Optional[str],
        now: Optional[datetime] = None,
    ) -> QuotaResult:
        """Return the current daily usage and limit without consuming a unit."""
        day_str, day_start, day_end, seconds_until_reset = _utc_day_window(now)
        limit = get_daily_quota_limit(plan)
        scope_key = f"user:{user_id}"

        if settings.STATE_BACKEND == "redis":
            redis_key = self._redis_key(scope_key, day_str)
            # The extra hour absorbs clock skew between workers before the day resets.
            ttl_sec = seconds_until_reset + 3600
            try:
                client = get_redis_client()
                if client is not None:
                    raw = await client.get(redis_key)
                    if raw is not None:
                        used = int(raw)
                    else:
                        used = await _count_today_events(
                            db,
                            user_id=user_id,
                            endpoint_id=None,
                            day_start=day_start,
                            day_end=day_end,
                        )
                        # NX stops two workers from overwriting each other during
                        # the cold-start seed. The loser re-reads the winner's count.
                        was_set = await client.set(redis_key, str(used), ex=ttl_sec, nx=True)
                        if not was_set:
                            latest = await client.get(redis_key)
                            if latest is not None:
                                used = int(latest)
                    return _build_usage_result(
                        used, limit, day_end, day_str, seconds_until_reset
                    )
                if not settings.DEBUG:
                    raise RuntimeError("Redis client unavailable")  # DB count below
            except Exception as exc:
                logger.error("Redis error in daily_quota.get_usage for %s: %s", scope_key, exc)
                # Usage is read-only, so an outage falls back to the database
                # count instead of failing closed like consume does.
                if not settings.DEBUG:
                    used = await _count_today_events(
                        db,
                        user_id=user_id,
                        endpoint_id=None,
                        day_start=day_start,
                        day_end=day_end,
                    )
                    return _build_usage_result(
                        used, limit, day_end, day_str, seconds_until_reset
                    )

        cache_key = (scope_key, day_str)
        seed_lock: Optional[asyncio.Lock] = None
        async with self._lock:
            self._evict_previous_days(day_str)
            if cache_key in self._counts:
                return _build_usage_result(
                    self._counts[cache_key],
                    limit,
                    day_end,
                    day_str,
                    seconds_until_reset,
                )
            seed_lock = self._seed_locks.setdefault(cache_key, asyncio.Lock())

        used = await self._ensure_memory_seeded(
            db,
            seed_lock=seed_lock,
            cache_key=cache_key,
            user_id=user_id,
            endpoint_id=None,
            day_start=day_start,
            day_end=day_end,
        )
        return _build_usage_result(
            used, limit, day_end, day_str, seconds_until_reset
        )

    async def clear(self) -> None:
        """Clear all quota counters in memory and Redis."""
        if settings.STATE_BACKEND == "redis":
            try:
                client = get_redis_client()
                if client is not None:
                    keys = []
                    async for key in client.scan_iter(f"deadhook:{self._prefix}:*"):
                        keys.append(key)
                    if keys:
                        await client.delete(*keys)
            except Exception as exc:
                logger.error("Redis error in daily_quota.clear: %s", exc)

        async with self._lock:
            self._counts.clear()
            self._seed_locks.clear()
            self._last_evict_day = ""


daily_quota = DailyIngestQuota()
