"""Regression tests for AUD-01 and AUD-05 (Redis state plane & quota seed)."""

from datetime import datetime, timezone

import pytest

from app.config import settings
from app.models import Endpoint, EventStatus, User, WebhookEvent
from app.services import redis_client as redis_client_module
from app.services.auth import hash_password
from app.services.circuit_breaker import CircuitBreaker, CircuitState
from app.services.deduplication import DeduplicationStore
from app.services.latency_sla import LatencySlaMonitor, STATE_INSUFFICIENT_DATA
from app.services.limiter import TokenBucketLimiter
from app.services.quota import DailyIngestQuota
from tests.conftest import TestSessionLocal


class _FakePipeline:
    """Minimal async Redis pipeline for LatencySlaMonitor."""

    def __init__(self, results):
        self._results = results

    def rpush(self, *args, **kwargs):
        return self

    def ltrim(self, *args, **kwargs):
        return self

    def expire(self, *args, **kwargs):
        return self

    def lrange(self, *args, **kwargs):
        return self

    def ttl(self, *args, **kwargs):
        return self

    def get(self, *args, **kwargs):
        return self

    async def execute(self):
        return self._results


class _FakeRedis:
    """Non-awaitable fake Redis client supporting async Redis operations."""

    def __init__(self, *, eval_results=None, kv=None, hgetall_result=None, pipe_results=None):
        self.eval_calls = []
        self._eval_results = list(eval_results or [[1, 1]])
        self.kv = dict(kv or {})
        self._hgetall_result = dict(hgetall_result or {})
        self._pipe_results = pipe_results
        self.deleted = []

    async def eval(self, script, numkeys, *args):
        self.eval_calls.append((script, numkeys, args))
        if len(self._eval_results) > 1:
            return self._eval_results.pop(0)
        return self._eval_results[0]

    async def get(self, key):
        return self.kv.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def delete(self, *keys):
        self.deleted.extend(keys)
        for k in keys:
            self.kv.pop(k, None)
        return len(keys)

    async def hgetall(self, key):
        return dict(self._hgetall_result)

    async def incr(self, key):
        val = int(self.kv.get(key, 0)) + 1
        self.kv[key] = str(val)
        return val

    async def expire(self, key, ttl):
        return True

    async def scan_iter(self, match="*"):
        prefix = match.rstrip("*")
        for k in list(self.kv.keys()):
            if k.startswith(prefix):
                yield k

    def pipeline(self):
        return _FakePipeline(self._pipe_results or [1, True, True, []])


@pytest.mark.asyncio
async def test_quota_redis_paths_do_not_await_get_redis_client(monkeypatch):
    """AUD-01: DailyIngestQuota uses sync get_redis_client() across all methods."""
    fake = _FakeRedis(
        eval_results=[[-1, 0], [1, 1], 0],
        kv={"deadhook:quota:ingest:user:u1:2026-11-20": "5"},
    )
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 10)
    monkeypatch.setattr(redis_client_module, "_redis_client", fake)

    quota = DailyIngestQuota()
    now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

    async with TestSessionLocal() as session:
        res = await quota.consume(
            session, user_id="u1", endpoint_id="ep1", plan="free", now=now
        )
        assert res.allowed is True
        assert res.consumed is True
        assert res.used == 1
        assert len(fake.eval_calls) == 2

        usage = await quota.get_usage(session, user_id="u1", plan="free", now=now)
        assert usage.used == 5

    await quota.release(user_id="u1", endpoint_id="ep1", day_key="2026-11-20")
    assert len(fake.eval_calls) == 3

    await quota.clear()
    assert "deadhook:quota:ingest:user:u1:2026-11-20" in fake.deleted


@pytest.mark.asyncio
async def test_quota_consume_none_client_fails_closed_outside_debug(monkeypatch):
    """AUD-01: When STATE_BACKEND=='redis', DEBUG=False, and client is None, fail closed."""
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 10)
    monkeypatch.setattr(redis_client_module, "_redis_client", None)

    quota = DailyIngestQuota()
    async with TestSessionLocal() as session:
        res = await quota.consume(
            session, user_id="u_none", endpoint_id="ep_none", plan="free"
        )
        assert res.allowed is False
        assert res.consumed is False
        assert res.retry_after_sec == 1
        assert quota._counts == {}


@pytest.mark.asyncio
async def test_quota_get_usage_none_client_falls_back_to_db_outside_debug(monkeypatch):
    """AUD-01: When STATE_BACKEND=='redis', DEBUG=False, and client is None, get_usage queries DB."""
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 10)
    monkeypatch.setattr(redis_client_module, "_redis_client", None)

    quota = DailyIngestQuota()
    async with TestSessionLocal() as session:
        usage = await quota.get_usage(session, user_id="u_none", plan="free")
        assert usage.used == 0
        assert usage.allowed is True


@pytest.mark.asyncio
async def test_quota_cold_start_excludes_duplicate_stubs(monkeypatch):
    """AUD-05: _count_today_events excludes is_duplicate=True rows for user and orphan endpoints."""
    monkeypatch.setattr(settings, "STATE_BACKEND", "memory")
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 10)

    now = datetime.now(timezone.utc)
    async with TestSessionLocal() as session:
        user = User(
            email="aud05@example.com",
            hashed_password=hash_password("StrongPass123!"),
            plan="free",
        )
        session.add(user)
        await session.flush()

        ep_user = Endpoint(
            user_id=user.id,
            name="User EP",
            slug="aud05-user-ep",
            target_url="http://localhost:9999/hook",
            secret_token="tok_aud05_user",
        )
        ep_orphan = Endpoint(
            user_id=None,
            name="Orphan EP",
            slug="aud05-orphan-ep",
            target_url="http://localhost:9999/hook",
            secret_token="tok_aud05_orphan",
        )
        session.add_all([ep_user, ep_orphan])
        await session.flush()

        session.add_all(
            [
                WebhookEvent(
                    endpoint_id=ep_user.id,
                    raw_payload=b"real-1",
                    status=EventStatus.DELIVERED,
                    is_duplicate=False,
                    created_at=now,
                ),
                WebhookEvent(
                    endpoint_id=ep_user.id,
                    raw_payload=b"",
                    status=EventStatus.DELIVERED,
                    is_duplicate=True,
                    created_at=now,
                ),
                WebhookEvent(
                    endpoint_id=ep_orphan.id,
                    raw_payload=b"orphan-real",
                    status=EventStatus.DELIVERED,
                    is_duplicate=False,
                    created_at=now,
                ),
                WebhookEvent(
                    endpoint_id=ep_orphan.id,
                    raw_payload=b"",
                    status=EventStatus.DELIVERED,
                    is_duplicate=True,
                    created_at=now,
                ),
            ]
        )
        await session.commit()

        quota = DailyIngestQuota()
        user_usage = await quota.get_usage(session, user_id=user.id, plan="free", now=now)
        assert user_usage.used == 1

        orphan_res = await quota.consume(
            session, user_id=None, endpoint_id=ep_orphan.id, plan="free", now=now
        )
        assert orphan_res.used == 2


@pytest.mark.asyncio
async def test_limiter_redis_paths_do_not_await_get_redis_client(monkeypatch):
    """AUD-01: TokenBucketLimiter uses sync get_redis_client() across all methods."""
    fake = _FakeRedis(
        eval_results=[[1, "0.0"]],
        kv={"deadhook:lim:ep1": "1"},
    )
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(redis_client_module, "_redis_client", fake)

    lim = TokenBucketLimiter(prefix="lim")
    allowed, retry_after = await lim.acquire("ep1", rate_per_minute=60, burst=10)
    assert allowed is True
    assert retry_after == 0.0

    await lim.reset("ep1")
    await lim.clear()
    assert "deadhook:lim:ep1" in fake.deleted


@pytest.mark.asyncio
async def test_circuit_breaker_redis_paths_do_not_await_get_redis_client(monkeypatch):
    """AUD-01: CircuitBreaker uses sync get_redis_client() across all methods."""
    fake = _FakeRedis(
        eval_results=[[1, "0.0", 0], 1, 1, 1],
        kv={"deadhook:cb:ep1": "1"},
        hgetall_result={"state": "closed", "failure_count": "0"},
    )
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "CIRCUIT_BREAKER_ENABLED", True)
    monkeypatch.setattr(redis_client_module, "_redis_client", fake)

    cb = CircuitBreaker()
    allowed, cooldown, is_probe = await cb.acquire_permit("ep1")
    assert (allowed, cooldown, is_probe) == (True, 0.0, False)

    await cb.record_result("ep1", is_success=True, is_circuit_error=False)
    await cb.release_probe_if_in_flight("ep1")
    await cb.reset("ep1")
    status = await cb.get_status("ep1")
    assert status["state"] == CircuitState.CLOSED.value
    await cb.clear()
    assert "deadhook:cb:ep1" in fake.deleted


@pytest.mark.asyncio
async def test_deduplication_redis_paths_do_not_await_get_redis_client(monkeypatch):
    """AUD-01: DeduplicationStore uses sync get_redis_client() without TypeError."""
    fake = _FakeRedis()
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(redis_client_module, "_redis_client", fake)

    store = DeduplicationStore()
    is_dup, orig = await store.check_and_record("ep1", "k1", 60, "evt_1")
    assert (is_dup, orig) == (False, None)

    is_dup2, orig2 = await store.check_and_record("ep1", "k1", 60, "evt_2")
    assert (is_dup2, orig2) == (True, "evt_1")

    await store.release("ep1", "k1", "evt_1")
    await store.clear("ep1")
    assert len(fake.eval_calls) == 1


@pytest.mark.asyncio
async def test_latency_sla_redis_paths_do_not_await_get_redis_client(monkeypatch):
    """AUD-01: LatencySlaMonitor uses sync get_redis_client() across async methods."""
    fake = _FakeRedis(
        kv={"deadhook:sla:samples:ep1": "1"},
        pipe_results=[["10.0"], 0, "0"],
    )
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "LATENCY_SLA_ENABLED", True)
    monkeypatch.setattr(settings, "LATENCY_SLA_MIN_SAMPLES", 20)
    monkeypatch.setattr(redis_client_module, "_redis_client", fake)

    monitor = LatencySlaMonitor()
    breach = await monitor.record("ep1", 10.0)
    assert breach is None

    status = await monitor.get_status_async("ep1")
    assert status["state"] == STATE_INSUFFICIENT_DATA
    assert status["samples"] == 1

    await monitor.reset_async("ep1")
    await monitor.reset_async(None)
    assert "deadhook:sla:samples:ep1" in fake.deleted
