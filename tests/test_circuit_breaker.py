import pytest
import time
from unittest.mock import patch, AsyncMock
import httpx
from sqlalchemy import select

from app.models import Endpoint, WebhookEvent, EventStatus, EndpointDestination
from app.services.circuit_breaker import (
    circuit_breaker,
    CircuitState,
    _LUA_ACQUIRE_PERMIT,
    _LUA_RECORD_RESULT,
    _LUA_RESET,
)
from app.services.dispatcher import dispatch_event
from app.config import settings


@pytest.mark.asyncio
async def test_circuit_breaker_state_transitions():
    """Verify CLOSED -> OPEN -> HALF_OPEN -> CLOSED state machine transitions."""
    key = "test_target_transitions"
    await circuit_breaker.reset(key)

    # 1. Initial state is CLOSED
    allowed, cooldown, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True
    assert cooldown == 0.0
    assert is_probe is False
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.CLOSED.value

    # 2. 4 failures do not trip circuit (threshold is 5)
    for _ in range(4):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.CLOSED.value
    assert status["failure_count"] == 4

    # 3. 5th failure trips circuit to OPEN
    await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.OPEN.value
    assert status["cooldown_remaining_sec"] > 0

    # 4. Immediate dispatch attempt is rejected with remaining cooldown
    allowed, cooldown, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is False
    assert cooldown > 0
    assert is_probe is False

    # 5. Simulate cooldown expiration -> transitions to HALF_OPEN probe
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0

    allowed, cooldown, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True
    assert is_probe is True

    # 6. While probe is in flight, concurrent dispatches are deferred
    allowed_concurrent, wait_sec, _ = await circuit_breaker.acquire_permit(key)
    assert allowed_concurrent is False
    assert wait_sec == 5.0

    # 7. First successful probe increments probe success count
    await circuit_breaker.record_result(key, is_success=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.HALF_OPEN.value
    assert status["success_count"] == 1

    # Second probe permit
    allowed, _, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True
    assert is_probe is True

    # 8. Second successful probe closes circuit (threshold is 2)
    await circuit_breaker.record_result(key, is_success=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.CLOSED.value
    assert status["failure_count"] == 0

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_circuit_breaker_probe_failure_trips_to_open():
    """Verify that a failed probe in HALF_OPEN immediately returns to OPEN state."""
    key = "test_target_probe_fail"
    await circuit_breaker.reset(key)

    # Trip to OPEN
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)

    # Expire cooldown
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0

    # Acquire trial probe
    allowed, _, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True
    assert is_probe is True

    # Probe fails with 500 / timeout
    await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.OPEN.value
    assert status["cooldown_remaining_sec"] > 0

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_non_circuit_errors_do_not_trip_breaker():
    """Verify client errors (4xx) and successful deliveries do not increment circuit failures."""
    key = "test_target_client_errors"
    await circuit_breaker.reset(key)

    # 10 client 400 errors (is_circuit_error=False)
    for _ in range(10):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=False)

    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.CLOSED.value
    assert status["failure_count"] == 0

    # 5 successful 200 dispatches
    for _ in range(5):
        await circuit_breaker.record_result(key, is_success=True)

    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.CLOSED.value
    assert status["failure_count"] == 0

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_dispatcher_fast_reschedule_without_burning_retries(client, setup_test_db):
    """Verify dispatcher fast-reschedules events when circuit is OPEN without incrementing attempts."""
    from app import database
    from app.services.crypto import encrypt_payload

    async with database.AsyncSessionLocal() as session:
        ep = Endpoint(
            name="Circuit Protected Target",
            slug="circuit-target",
            target_url="http://mock-failing-backend.local/webhook",
            secret_token="sec_circuit_test",
            max_retries=5,
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        event = WebhookEvent(
            endpoint_id=ep.id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypt_payload(b'{"order_id": 123}'),
            status=EventStatus.PENDING,
            attempts_count=0,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)

        ep_id = ep.id
        event_id = event.id

    circuit_key = f"ep_{ep_id}"

    # Force circuit to OPEN
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(circuit_key, is_success=False, is_circuit_error=True)

    # Dispatch event
    async with database.AsyncSessionLocal() as session:
        success, err = await dispatch_event(session, event_id)
        assert success is False
        assert "Circuit breaker OPEN" in err

    # Verify event state in database: must be RETRYING, but attempts_count must remain 0!
    async with database.AsyncSessionLocal() as session:
        res = await session.execute(select(WebhookEvent).where(WebhookEvent.id == event_id))
        updated_event = res.scalar_one()
        assert updated_event.status == EventStatus.RETRYING
        assert updated_event.attempts_count == 0  # Did not burn retry budget!
        assert updated_event.next_retry_at is not None
        assert "Circuit breaker OPEN" in updated_event.last_error

    await circuit_breaker.reset(circuit_key)


@pytest.mark.asyncio
async def test_abandoned_probe_is_reclaimed_so_circuit_cannot_wedge():
    """Verify an abandoned HALF_OPEN probe cannot stall a target forever.

    A dispatch that raises between acquire_permit() and record_result() never
    releases the probe. Without a reclaim rule, every later event is deferred
    indefinitely and the target stays dead until a manual reset.
    """
    key = "test_target_abandoned_probe"
    await circuit_breaker.reset(key)

    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)

    # Expire the cooldown so the breaker grants the first trial probe.
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0

    allowed, _, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True
    assert is_probe is True

    # A live probe still throttles other events.
    allowed, wait_sec, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is False
    assert wait_sec == 5.0
    assert is_probe is False

    # Age the probe past the reclaim timeout. This models a dispatch that aborted.
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].probe_started_at = (
            time.monotonic() - (settings.CIRCUIT_PROBE_TIMEOUT_SEC + 1.0)
        )

    allowed, cooldown, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True
    assert cooldown == 0.0
    assert is_probe is True

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_live_probe_within_timeout_is_not_reclaimed():
    """Verify the reclaim rule does not steal a probe that is still in flight."""
    key = "test_target_live_probe"
    await circuit_breaker.reset(key)

    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)

    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0

    allowed, _, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True
    assert is_probe is True

    # The probe started now, so it must still throttle.
    allowed, wait_sec, _ = await circuit_breaker.acquire_permit(key)
    assert allowed is False
    assert wait_sec == 5.0

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_circuit_breaker_management_api(auth_client, setup_test_db):
    """Verify GET and POST /api/endpoints/{id}/circuit endpoints."""
    from app import database

    # 1. Create endpoint
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "API Circuit Endpoint",
            "slug": "api-circuit-endpoint",
            "target_url": "https://api.example.com/webhooks",
        },
    )
    assert create_res.status_code == 201
    ep_data = create_res.json()
    ep_id = ep_data["id"]

    # 2. Query circuit status
    circuit_res = await auth_client.get(f"/api/endpoints/{ep_id}/circuit")
    assert circuit_res.status_code == 200
    circuit_data = circuit_res.json()
    assert circuit_data["endpoint_id"] == ep_id
    assert circuit_data["primary_target"]["state"] == "closed"
    assert circuit_data["primary_target"]["failure_count"] == 0

    # 3. Trip circuit for this endpoint
    ep_key = f"ep_{ep_id}"
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(ep_key, is_success=False, is_circuit_error=True)

    # Re-query status
    circuit_res2 = await auth_client.get(f"/api/endpoints/{ep_id}/circuit")
    assert circuit_res2.status_code == 200
    assert circuit_res2.json()["primary_target"]["state"] == "open"

    # 4. Operator manual reset
    reset_res = await auth_client.post(f"/api/endpoints/{ep_id}/circuit/reset")
    assert reset_res.status_code == 200
    assert reset_res.json()["state"] == "closed"

    # Verify state is back to CLOSED
    circuit_res3 = await auth_client.get(f"/api/endpoints/{ep_id}/circuit")
    assert circuit_res3.json()["primary_target"]["state"] == "closed"
    assert circuit_res3.json()["primary_target"]["failure_count"] == 0


@pytest.mark.asyncio
async def test_fanout_destination_circuit_isolation():
    """Verify circuit state is isolated between primary endpoint and fan-out destinations."""
    ep_key = "ep_test_isolation_parent"
    dst1_key = "dst_test_isolation_search"
    dst2_key = "dst_test_isolation_analytics"

    await circuit_breaker.reset(ep_key)
    await circuit_breaker.reset(dst1_key)
    await circuit_breaker.reset(dst2_key)

    # Trip only dst1
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(dst1_key, is_success=False, is_circuit_error=True)

    dst1_status = await circuit_breaker.get_status(dst1_key)
    assert dst1_status["state"] == CircuitState.OPEN.value

    # ep and dst2 must remain CLOSED
    ep_status = await circuit_breaker.get_status(ep_key)
    dst2_status = await circuit_breaker.get_status(dst2_key)
    assert ep_status["state"] == CircuitState.CLOSED.value
    assert dst2_status["state"] == CircuitState.CLOSED.value

    await circuit_breaker.reset(dst1_key)


@pytest.mark.asyncio
async def test_circuit_breaker_flap_escalates_cooldown():
    """Track 34: a quick close->re-trip cycle doubles the cooldown."""
    key = "test_flap_escalation"
    await circuit_breaker.reset(key)

    # Trip 1 from a pristine entry: closed_at unset -> base cooldown.
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.OPEN.value
    assert status["flap_count"] == 0
    assert status["is_flapping"] is False
    assert status["cooldown_remaining_sec"] == pytest.approx(
        settings.CIRCUIT_RECOVERY_TIME_SEC, abs=2.0
    )

    # Expire the cooldown and close through the probe threshold.
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0
    allowed, _, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True and is_probe is True
    await circuit_breaker.record_result(key, is_success=True)
    allowed, _, is_probe = await circuit_breaker.acquire_permit(key)
    assert allowed is True and is_probe is True
    await circuit_breaker.record_result(key, is_success=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.CLOSED.value

    # Re-trip within the flap window: flap cycle 1, doubled cooldown.
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.OPEN.value
    assert status["flap_count"] == 1
    assert status["is_flapping"] is True
    assert status["cooldown_remaining_sec"] == pytest.approx(
        2 * settings.CIRCUIT_RECOVERY_TIME_SEC, abs=2.0
    )

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_circuit_breaker_flap_cooldown_is_capped(monkeypatch):
    """Track 34: the escalated cooldown never exceeds the configured cap."""
    key = "test_flap_cap"
    await circuit_breaker.reset(key)
    monkeypatch.setattr(settings, "CIRCUIT_FLAP_MAX_COOLDOWN_SEC", 45.0)

    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0
    await circuit_breaker.acquire_permit(key)
    await circuit_breaker.record_result(key, is_success=True)
    await circuit_breaker.acquire_permit(key)
    await circuit_breaker.record_result(key, is_success=True)

    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)

    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.OPEN.value
    assert status["flap_count"] == 1
    # min(30 * 2, 45) -> the cap wins.
    assert status["cooldown_remaining_sec"] == pytest.approx(45.0, abs=2.0)

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_circuit_breaker_flap_resets_after_stable_closed_period():
    """Track 34: a CLOSED period beyond the window resets the flap cycle."""
    key = "test_flap_stable"
    await circuit_breaker.reset(key)

    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0
    await circuit_breaker.acquire_permit(key)
    await circuit_breaker.record_result(key, is_success=True)
    await circuit_breaker.acquire_permit(key)
    await circuit_breaker.record_result(key, is_success=True)

    # Simulate a CLOSED period longer than the 300s default window.
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].closed_at = time.monotonic() - 400.0

    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)

    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.OPEN.value
    assert status["flap_count"] == 0
    assert status["is_flapping"] is False
    assert status["cooldown_remaining_sec"] == pytest.approx(
        settings.CIRCUIT_RECOVERY_TIME_SEC, abs=2.0
    )

    await circuit_breaker.reset(key)


@pytest.mark.asyncio
async def test_circuit_breaker_manual_reset_clears_flap_state():
    """Track 34: the manual reset route clears closed_at and flap_count."""
    key = "test_flap_manual_reset"
    await circuit_breaker.reset(key)

    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)
    async with circuit_breaker._lock:
        circuit_breaker._entries[key].cooldown_until = time.monotonic() - 1.0
    await circuit_breaker.acquire_permit(key)
    await circuit_breaker.record_result(key, is_success=True)
    await circuit_breaker.acquire_permit(key)
    await circuit_breaker.record_result(key, is_success=True)
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)

    status = await circuit_breaker.get_status(key)
    assert status["flap_count"] == 1

    await circuit_breaker.reset(key)
    status = await circuit_breaker.get_status(key)
    assert status["state"] == CircuitState.CLOSED.value
    assert status["flap_count"] == 0
    assert status["is_flapping"] is False


# --- Audit CB-01: cooldown unit contract between the two Lua scripts ---
# _LUA_ACQUIRE_PERMIT compares epoch now >= cooldown_until. _LUA_RECORD_RESULT
# must therefore store cooldown_until as an ABSOLUTE epoch instant
# (now + cooldown). Storing the bare duration makes the comparison always
# true: the OPEN cooldown and Track 34 flap escalation become no-ops in Redis
# mode, and the acquire script's remaining-window math clamps to 0.5s.


def test_lua_record_result_stores_absolute_expiry_at_both_trip_sites():
    script = _LUA_RECORD_RESULT
    fixed = '"cooldown_until", string.format("%.3f", now + cooldown)'
    assert script.count(fixed) == 2  # half_open trip + closed-state trip
    assert '"cooldown_until", string.format("%.3f", cooldown)' not in script


def test_lua_acquire_permit_compares_absolute_epoch():
    assert "if now >= cooldown_until then" in _LUA_ACQUIRE_PERMIT


def test_lua_success_paths_reset_expiry_to_zero():
    # Half-open success-close resets the expiry inside record_result;
    # the manual reset script also clears it to an absolute 0.
    assert _LUA_RECORD_RESULT.count('"cooldown_until", "0.0"') == 1
    assert _LUA_RESET.count('"cooldown_until", "0.0"') == 1


@pytest.mark.asyncio
async def test_inmemory_trip_deadline_is_absolute_monotonic_value():
    """Mirror contract for the in-memory backend: cooldown_until is a
    future deadline (monotonic now + cooldown), not a duration."""
    key = "test_cb_inmemory_abs_expiry"
    await circuit_breaker.reset(key)

    start = time.monotonic()
    for _ in range(settings.CIRCUIT_FAILURE_THRESHOLD):
        await circuit_breaker.record_result(key, is_success=False, is_circuit_error=True)

    async with circuit_breaker._lock:
        entry = circuit_breaker._entries[key]
        assert entry.state == CircuitState.OPEN
        assert entry.cooldown_until > start
        assert entry.cooldown_until - start >= settings.CIRCUIT_RECOVERY_TIME_SEC - 0.1

    await circuit_breaker.reset(key)
