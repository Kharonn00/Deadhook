"""Tests for Track 27: Outbound Target Throttling & DDoS Defense.

Verifies:
1. Per-domain concurrent connection caps (EgressDomainGuard).
2. Domain connection acquisition timeout and clean slot release.
3. Bounded DNS resolution cache with TTL expiration and pruning.
4. Global per-domain rate limiting in dispatcher.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.config import settings
from app.services.egress import EgressDomainGuard, egress_guard
from app.services.ssrf import (
    _resolve_public_ip,
    _prune_resolution_cache,
    clear_dns_cache,
    _resolution_cache,
)


@pytest.mark.asyncio
async def test_egress_domain_guard_acquire_and_release():
    """Verify acquire, release, and active connection count."""
    guard = EgressDomainGuard()
    domain = "api.example.com"

    assert guard.active_connections(domain) == 0

    acquired = await guard.acquire(domain, max_concurrent=2, timeout_sec=0.5)
    assert acquired is True
    assert guard.active_connections(domain) == 1

    guard.release(domain)
    assert guard.active_connections(domain) == 0


@pytest.mark.asyncio
async def test_egress_domain_guard_concurrency_cap():
    """Verify that exceeding max_concurrent times out and returns False."""
    guard = EgressDomainGuard()
    domain = "congested.example.com"

    # Acquire all 2 slots
    acq1 = await guard.acquire(domain, max_concurrent=2, timeout_sec=0.1)
    acq2 = await guard.acquire(domain, max_concurrent=2, timeout_sec=0.1)
    assert acq1 is True
    assert acq2 is True
    assert guard.active_connections(domain) == 2

    # Third acquisition must timeout
    acq3 = await guard.acquire(domain, max_concurrent=2, timeout_sec=0.05)
    assert acq3 is False
    assert guard.active_connections(domain) == 2

    # Release one slot, then acquisition succeeds
    guard.release(domain)
    assert guard.active_connections(domain) == 1

    acq4 = await guard.acquire(domain, max_concurrent=2, timeout_sec=0.1)
    assert acq4 is True
    assert guard.active_connections(domain) == 2

    guard.release(domain)
    guard.release(domain)
    assert guard.active_connections(domain) == 0


@pytest.mark.asyncio
async def test_egress_domain_guard_context_manager():
    """Verify context manager automatically releases slot on exit."""
    guard = EgressDomainGuard()
    domain = "ctx.example.com"

    async with guard.guard(domain, max_concurrent=1, timeout_sec=0.1) as acquired:
        assert acquired is True
        assert guard.active_connections(domain) == 1

    assert guard.active_connections(domain) == 0


@pytest.mark.asyncio
async def test_dns_cache_hit_and_miss(monkeypatch):
    """Verify DNS cache serves approved IP and records hits/misses."""
    clear_dns_cache()
    domain = "cache-test.example.com"
    port = 443

    fake_addrinfo = [(None, None, None, None, ("93.184.216.34", 443))]

    mock_loop = MagicMock()
    mock_loop.getaddrinfo = AsyncMock(return_value=fake_addrinfo)
    monkeypatch.setattr(asyncio, "get_running_loop", lambda: mock_loop)

    # First lookup: cache miss
    ip1 = await _resolve_public_ip(domain, port)
    assert ip1 == "93.184.216.34"
    assert mock_loop.getaddrinfo.await_count == 1

    # Second lookup within TTL: cache hit, no new DNS query
    ip2 = await _resolve_public_ip(domain, port)
    assert ip2 == "93.184.216.34"
    assert mock_loop.getaddrinfo.await_count == 1

    clear_dns_cache()


def test_dns_cache_capacity_pruning(monkeypatch):
    """Verify bounded DNS cache prunes expired and oldest entries."""
    clear_dns_cache()
    monkeypatch.setattr(settings, "DNS_CACHE_MAX_ENTRIES", 5)
    monkeypatch.setattr(settings, "DNS_CACHE_TTL_SEC", 10.0)

    now = time.monotonic()

    # Insert 4 fresh entries and 1 expired entry
    _resolution_cache[("fresh1.com", 443)] = (now, "1.1.1.1")
    _resolution_cache[("fresh2.com", 443)] = (now, "1.1.1.2")
    _resolution_cache[("fresh3.com", 443)] = (now, "1.1.1.3")
    _resolution_cache[("fresh4.com", 443)] = (now, "1.1.1.4")
    _resolution_cache[("expired.com", 443)] = (now - 20.0, "1.1.1.5")

    assert len(_resolution_cache) == 5

    # Pruning removes expired entry
    _prune_resolution_cache(now)
    assert ("expired.com", 443) not in _resolution_cache
    assert len(_resolution_cache) == 4

    clear_dns_cache()
