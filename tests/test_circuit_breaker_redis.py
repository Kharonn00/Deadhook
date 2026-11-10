"""Track 34: flap escalation in the Redis Lua backend.

The Lua scripts have no CI coverage by default (no Redis in the test env).
Set DEADHOOK_REDIS_TEST_URL to a disposable Redis instance to run this file;
it executes the real scripts against a real server, mirroring the
DEADHOOK_PG_TEST_URL pattern used by the PostgreSQL schema test.
"""

import os
import time
import uuid

import pytest
import redis.asyncio as aioredis

from app.config import settings
from app.services import circuit_breaker as cb_module

pytestmark = pytest.mark.skipif(
    not os.environ.get("DEADHOOK_REDIS_TEST_URL"),
    reason="Set DEADHOOK_REDIS_TEST_URL to run the Lua scripts against a real Redis.",
)


@pytest.fixture
async def redis_client():
    client = aioredis.from_url(
        os.environ["DEADHOOK_REDIS_TEST_URL"], decode_responses=True
    )
    try:
        await client.ping()
    except Exception as exc:
        await client.close()
        pytest.skip(f"Redis unavailable: {exc}")
    yield client
    await client.close()


def _record_args(now: float, is_success: bool, is_circuit_error: bool) -> list:
    return [
        str(now),
        "1" if is_success else "0",
        "1" if is_circuit_error else "0",
        str(settings.CIRCUIT_FAILURE_THRESHOLD),
        str(settings.CIRCUIT_RECOVERY_TIME_SEC),
        str(settings.CIRCUIT_HALF_OPEN_SUCCESS_THRESHOLD),
        "3600",
        str(settings.CIRCUIT_FLAP_WINDOW_SEC),
        str(settings.CIRCUIT_FLAP_MAX_COOLDOWN_SEC),
    ]


def _key() -> str:
    return f"deadhook:cb:test_{uuid.uuid4().hex[:8]}"


@pytest.mark.asyncio
async def test_lua_close_then_quick_retrip_escalates_cooldown(redis_client):
    """A close->re-trip cycle within the window doubles the cooldown."""
    key = _key()
    now = time.time()

    # Trip 1 from a pristine hash: no closed_at -> base cooldown.
    for _ in range(5):
        await redis_client.eval(
            cb_module._LUA_RECORD_RESULT, 1, key, *_record_args(now, False, True)
        )
    state = await redis_client.hgetall(key)
    assert state["state"] == "open"
    assert state["flap_count"] == "0"
    assert 29.0 < float(state["cooldown_until"]) - now < 31.0

    # Simulate the close transition the success script would make.
    await redis_client.hset(
        key,
        mapping={"state": "closed", "closed_at": str(now + 2), "failure_count": "0"},
    )

    # Trip 2 within the window: flap cycle 1 -> doubled cooldown.
    for i in range(5):
        await redis_client.eval(
            cb_module._LUA_RECORD_RESULT,
            1,
            key,
            *_record_args(now + 3 + i * 0.01, False, True),
        )
    state = await redis_client.hgetall(key)
    assert state["state"] == "open"
    assert state["flap_count"] == "1"
    assert 59.0 < float(state["cooldown_until"]) - (now + 3) < 61.0

    await redis_client.delete(key)


@pytest.mark.asyncio
async def test_lua_legacy_hash_defaults_to_base_cooldown(redis_client):
    """Pre-Track-34 hashes (no closed_at/flap_count) get a base cooldown."""
    key = _key()
    now = time.time()

    await redis_client.hset(
        key, mapping={"state": "closed", "failure_count": "4"}
    )
    await redis_client.eval(
        cb_module._LUA_RECORD_RESULT, 1, key, *_record_args(now, False, True)
    )

    state = await redis_client.hgetall(key)
    assert state["state"] == "open"
    assert state["flap_count"] == "0"
    assert 29.0 < float(state["cooldown_until"]) - now < 31.0

    await redis_client.delete(key)


@pytest.mark.asyncio
async def test_lua_success_close_stamps_closed_at(redis_client):
    """Reaching the probe threshold stamps closed_at for flap detection."""
    key = _key()
    now = time.time()

    await redis_client.hset(
        key,
        mapping={
            "state": "half_open",
            "success_count": "1",
            "probe_in_flight": "1",
            "probe_started_at": str(now),
            "closed_at": "0",
            "flap_count": "0",
        },
    )
    await redis_client.eval(
        cb_module._LUA_RECORD_RESULT, 1, key, *_record_args(now, True, False)
    )

    state = await redis_client.hgetall(key)
    assert state["state"] == "closed"
    assert state["success_count"] == "0"
    assert float(state["closed_at"]) == pytest.approx(now, abs=1.0)

    await redis_client.delete(key)
