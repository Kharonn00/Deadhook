"""Outbound destination domain egress defense and concurrent connection governance.

Protects downstream servers from being flooded with excessive concurrent connections.
Prevents DeadHook from being used as a DDoS amplification proxy.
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
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_semaphore(self, domain: str, max_concurrent: int) -> asyncio.Semaphore:
        """Retrieves or creates the semaphore for the destination domain on the current loop."""
        current_loop = asyncio.get_running_loop()
        if self._loop != current_loop:
            self._semaphores.clear()
            self._active_counts.clear()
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
        """Attempts to acquire a connection slot for the domain within timeout."""
        limit = max_concurrent or getattr(settings, "EGRESS_DOMAIN_MAX_CONCURRENT", 20)
        timeout = timeout_sec or getattr(settings, "EGRESS_DOMAIN_ACQUIRE_TIMEOUT_SEC", 2.0)

        sem = self._get_semaphore(domain, limit)
        try:
            await asyncio.wait_for(sem.acquire(), timeout=timeout)
            self._active_counts[domain] = self._active_counts.get(domain, 0) + 1
            return True
        except asyncio.TimeoutError:
            record_egress_domain_concurrency_limit(domain)
            logger.warning(
                f"Domain '{domain}' reached concurrent connection cap ({limit}). "
                f"Timed out after {timeout:.1f}s waiting for available slot."
            )
            return False

    def release(self, domain: str) -> None:
        """Releases an active connection slot for the destination domain."""
        sem = self._semaphores.get(domain)
        if sem is not None:
            sem.release()
            current = self._active_counts.get(domain, 1)
            self._active_counts[domain] = max(0, current - 1)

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
        self._loop = None


egress_guard = EgressDomainGuard()
