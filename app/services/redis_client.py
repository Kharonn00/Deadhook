"""Shared Redis client and connection lifecycle manager (Track 24).

Provides a centralized Redis connection pool for distributed services:
1. Distributed Circuit Breaker
2. Distributed Token Bucket Rate Limiter
3. Inbound Deduplication Engine
4. Distributed Latency SLA Monitor
"""

import logging
import time
from typing import Optional
from urllib.parse import urlparse, urlunparse

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from app.config import settings

logger = logging.getLogger(__name__)

_redis_client: Optional[aioredis.Redis] = None


def redact_redis_url(url: Optional[str]) -> str:
    """Return a Redis URL with username/password credentials masked."""
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        if parsed.username is None and parsed.password is None:
            return url
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"***@{host}"
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        return "redis://***"


async def init_redis_client() -> None:
    """Initializes the shared Redis connection pool."""
    global _redis_client

    if settings.STATE_BACKEND.lower() != "redis":
        logger.info("State backend set to 'memory'. Redis state plane is inactive.")
        return

    if not settings.REDIS_URL:
        msg = "STATE_BACKEND is 'redis' but REDIS_URL is not set."
        if not settings.DEBUG:
            raise ValueError(msg)
        logger.warning(f"{msg} Operating with in-memory fallback.")
        return

    try:
        _redis_client = aioredis.from_url(
            settings.REDIS_URL,
            max_connections=settings.REDIS_MAX_CONNECTIONS,
            decode_responses=True,
            # Audit RES-1: bound every blocking Redis operation so a
            # blackholed Redis cannot hang limiter, dedup, circuit-breaker,
            # or broadcast awaits. No blocking commands (BLPOP etc.) are
            # used anywhere in the codebase, so a 3s socket timeout is safe.
            socket_connect_timeout=3.0,
            socket_timeout=3.0,
            retry_on_timeout=True,
            # The periodic health check drops dead connections before a
            # command fails on them.
            health_check_interval=30,
        )
        await _redis_client.ping()
        safe_url = redact_redis_url(settings.REDIS_URL)
        logger.info(f"Connected to shared Redis state plane at {safe_url}.")
    except (RedisError, OSError) as exc:
        # Close the failed client so its connection pool does not leak.
        if _redis_client is not None:
            try:
                await _redis_client.aclose()
            except Exception:
                pass
        _redis_client = None
        safe_url = redact_redis_url(settings.REDIS_URL)
        msg = f"Failed to connect to Redis at {safe_url}: {exc}"
        # Fail closed in production. A silent fallback to process-local
        # memory would split limiter and dedup state across workers.
        if not settings.DEBUG:
            raise RuntimeError(f"Fail-closed: {msg}") from exc
        logger.warning(f"{msg}. Operating with in-memory fallback.")


async def close_redis_client() -> None:
    """Closes the shared Redis connection pool."""
    global _redis_client
    if _redis_client is not None:
        try:
            await _redis_client.aclose()
            logger.info("Closed shared Redis state plane connection pool.")
        except Exception as exc:
            logger.debug(f"Error closing Redis client: {exc}")
        finally:
            _redis_client = None


def get_redis_client() -> Optional[aioredis.Redis]:
    """Returns the shared Redis client, or None if inactive or failed."""
    return _redis_client


async def get_redis_time() -> float:
    """Returns current UNIX timestamp in seconds.
    
    Reads time directly from Redis server to eliminate cross-worker clock drift.
    Falls back to system time if Redis is unavailable.
    """
    client = get_redis_client()
    if client is not None:
        try:
            sec, microsec = await client.time()
            return float(sec) + (float(microsec) / 1_000_000.0)
        except Exception as exc:
            logger.debug(f"Redis time query failed ({exc}), falling back to local time.")
    return time.time()
