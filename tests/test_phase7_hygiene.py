"""Phase 7 tests: bounded egress map and fail-closed email OTP.

The egress guard must not keep an entry for every domain a tenant ever used.
An entry is evicted when its last connection is released and no caller waits.
The email OTP request route must not claim a dispatch when no transport exists.
"""

import asyncio

import pytest

from app.services.egress import EgressDomainGuard


@pytest.mark.asyncio
async def test_idle_domain_entry_is_evicted():
    guard = EgressDomainGuard()
    assert await guard.acquire("idle.example", max_concurrent=2) is True
    guard.release("idle.example")

    assert "idle.example" not in guard._semaphores
    assert guard.active_connections("idle.example") == 0


@pytest.mark.asyncio
async def test_waiter_keeps_entry_until_the_last_release():
    guard = EgressDomainGuard()
    assert await guard.acquire("busy.example", max_concurrent=1) is True

    waiter = asyncio.create_task(
        guard.acquire("busy.example", max_concurrent=1, timeout_sec=1.0)
    )
    await asyncio.sleep(0.05)

    guard.release("busy.example")
    assert "busy.example" in guard._semaphores
    assert await waiter is True

    guard.release("busy.example")
    assert "busy.example" not in guard._semaphores


@pytest.mark.asyncio
async def test_email_otp_request_fails_closed(client):
    response = await client.post(
        "/auth/otp/request",
        json={"email": "user@example.com"},
    )
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]
