"""Outbound destination domain egress defense and concurrent connection governance.

Protects downstream servers from being flooded with excessive concurrent connections.
Prevents DeadHook from being used as a DDoS amplification proxy.

The guard limits concurrency per destination domain, not per endpoint. An
emitter or an attacker can create many endpoints that share one target, and
a per-endpoint limit would not stop that fan-out. Callers acquire a slot
before each dispatch and release it after the connection closes. A caller
that cannot acquire a slot skips the dispatch. A slow target then delays one
delivery and never blocks other domains.
"""

import asyncio
from contextlib import asynccontextmanager
import logging
from typing import AsyncGenerator, Dict, Optional

from app.config import settings
from app.services.metrics import record_egress_domain_concurrency_limit

logger = logging.getLogger(__name__)


class EgressDomainGuard:
    """Manages active concurrent HTTP connections per destination domain."""

    def __init__(self):
        self._semaphores: Dict[str, asyncio.Semaphore] = {}
        self._active_counts: Dict[str, int] = {}
        self._waiting_counts: Dict[str, int] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_semaphore(self, domain: str, max_concurrent: int) -> asyncio.Semaphore:
        """Retrieves or creates the semaphore for the destination domain on the current loop."""
        current_loop = asyncio.get_running_loop()
        # A semaphore binds to the event loop that created it. A new loop
        # must get fresh state, or await calls raise a wrong-loop error.
        if self._loop != current_loop:
            self._semaphores.clear()
            self._active_counts.clear()
            self._waiting_counts.clear()
            self._loop = current_loop

        if domain not in self._semaphores:
            self._semaphores[domain] = asyncio.Semaphore(max_concurrent)
            self._active_counts[domain] = 0
        return self._semaphores[domain]

    async def acquire(
        self,
        domain: str,
        max_concurrent: Optional[int] = None,
        timeout_sec: Optional[float] = None,
    ) -> bool:
        """Attempts to acquire a connection slot for the domain within timeout.

        The timeout bounds the queue of waiting callers. Without it, a slow
        target would grow the wait queue and delay the event loop.
        """
        limit = max_concurrent or getattr(settings, "EGRESS_DOMAIN_MAX_CONCURRENT", 20)
        timeout = timeout_sec or getattr(settings, "EGRESS_DOMAIN_ACQUIRE_TIMEOUT_SEC", 2.0)

        sem = self._get_semaphore(domain, limit)
        self._waiting_counts[domain] = self._waiting_counts.get(domain, 0) + 1
        try:
            await asyncio.wait_for(sem.acquire(), timeout=timeout)
        except asyncio.TimeoutError:
            record_egress_domain_concurrency_limit(domain)
            logger.warning(
                f"Domain '{domain}' reached concurrent connection cap ({limit}). "
                f"Timed out after {timeout:.1f}s waiting for available slot."
            )
            return False
        finally:
            waiting = self._waiting_counts.get(domain, 1) - 1
            if waiting > 0:
                self._waiting_counts[domain] = waiting
            else:
                self._waiting_counts.pop(domain, None)

        self._active_counts[domain] = self._active_counts.get(domain, 0) + 1
        return True

    def release(self, domain: str) -> None:
        """Releases a connection slot and evicts an idle domain entry."""
        sem = self._semaphores.get(domain)
        if sem is None:
            return
        sem.release()
        current = self._active_counts.get(domain, 1)
        remaining = max(0, current - 1)
        self._active_counts[domain] = remaining
        # Evict a domain only when no connection is active and no caller is
        # waiting. A bounded map stops attacker-chosen domains from growing
        # process memory without limit.
        if remaining == 0 and self._waiting_counts.get(domain, 0) == 0:
            self._semaphores.pop(domain, None)
            self._active_counts.pop(domain, None)

    @asynccontextmanager
    async def guard(
        self,
        domain: str,
        max_concurrent: Optional[int] = None,
        timeout_sec: Optional[float] = None,
    ) -> AsyncGenerator[bool, None]:
        """Context manager to guard a dispatch attempt with a connection cap."""
        acquired = await self.acquire(domain, max_concurrent=max_concurrent, timeout_sec=timeout_sec)
        if not acquired:
            yield False
            return

        try:
            yield True
        finally:
            self.release(domain)

    def active_connections(self, domain: str) -> int:
        """Returns the number of active in-flight connections for a domain."""
        return self._active_counts.get(domain, 0)

    def clear(self) -> None:
        """Reset all tracking semaphores and counts."""
        self._semaphores.clear()
        self._active_counts.clear()
        # Drop waiting counts too. A stale count would block the eviction check
        # in release() and keep an unused domain entry in memory.
        self._waiting_counts.clear()
        self._loop = None


egress_guard = EgressDomainGuard()
