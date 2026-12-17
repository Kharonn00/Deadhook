"""Lifecycle-managed shared httpx.AsyncClient pool for fixed SaaS destinations."""

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator, Dict, Optional, Tuple

import httpx

from app.services.mtls import get_default_ssl_context

# Capture the unpatched AsyncClient class at import time so unit tests that
# monkeypatch httpx.AsyncClient bypass the shared singleton pool cleanly.
_ORIGINAL_ASYNC_CLIENT = httpx.AsyncClient

# Keyed by (service_name, id(running_loop), follow_redirects, timeout_sec)
_CLIENTS: Dict[Tuple[str, int, bool, float], httpx.AsyncClient] = {}
_LOOPS: Dict[int, asyncio.AbstractEventLoop] = {}


@asynccontextmanager
async def get_saas_http_client(
    service_name: str,
    *,
    timeout: float = 10.0,
    follow_redirects: bool = False,
) -> AsyncIterator[httpx.AsyncClient]:
    """Yield a shared loop-bound AsyncClient for a fixed SaaS integration."""
    if httpx.AsyncClient is not _ORIGINAL_ASYNC_CLIENT:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=follow_redirects,
            verify=get_default_ssl_context(),
            trust_env=False,
        ) as patched_client:
            yield patched_client
        return

    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    key = (service_name, loop_id, follow_redirects, float(timeout))
    client = _CLIENTS.get(key)
    if client is None or client.is_closed:
        client = _ORIGINAL_ASYNC_CLIENT(
            timeout=timeout,
            follow_redirects=follow_redirects,
            verify=get_default_ssl_context(),
            trust_env=False,
            limits=httpx.Limits(
                max_connections=10,
                max_keepalive_connections=5,
                keepalive_expiry=30.0,
            ),
        )
        _CLIENTS[key] = client
        _LOOPS[loop_id] = loop
    yield client


async def close_shared_http_clients() -> None:
    """Close all shared SaaS AsyncClient instances for the current event loop."""
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = None

    to_close: list[httpx.AsyncClient] = []
    for key in list(_CLIENTS.keys()):
        if loop_id is None or key[1] == loop_id:
            client = _CLIENTS.pop(key, None)
            if client is not None and not client.is_closed:
                to_close.append(client)
    if loop_id is not None:
        _LOOPS.pop(loop_id, None)

    for client in to_close:
        try:
            await client.aclose()
        except Exception:
            pass
