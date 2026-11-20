from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, settings
from app.models import Endpoint, EndpointDestination, EventStatus, User, WebhookEvent
from app.routers.ingest import ingest_ip_limiter
from app.services.auth import hash_password
from app.services.billing import process_billing_event
from app.services.quota import daily_quota
from tests.conftest import TestSessionLocal


@pytest_asyncio.fixture(autouse=True)
async def _isolate_quota_tests():
    """Clear IP rate limiter and stub queue dispatch for quota tests."""
    await ingest_ip_limiter.clear()
    fake_broker = MagicMock()
    fake_broker.enqueue_dispatch = AsyncMock(return_value=None)
    with patch("app.routers.ingest.get_queue_broker", return_value=fake_broker):
        yield
    await ingest_ip_limiter.clear()


async def _create_endpoint(
    *,
    user_id: str | None,
    slug: str,
    secret_token: str,
    is_active: bool = True,
    provider: str = "generic",
    provider_secret: str | None = None,
    with_destination: bool = False,
) -> Endpoint:
    """Insert an endpoint row directly for fast deterministic tests."""
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=user_id,
            name=f"Ep {slug}",
            slug=slug,
            target_url="http://localhost:9999/hook",
            secret_token=secret_token,
            is_active=is_active,
            rate_limit_per_minute=1000,
            rate_limit_burst=100,
            provider=provider,
        )
        if provider_secret:
            ep.provider_secret = provider_secret
        session.add(ep)
        await session.flush()

        if with_destination:
            dest = EndpointDestination(
                endpoint_id=ep.id,
                name="Secondary",
                target_url="http://localhost:9999/secondary",
                is_active=True,
            )
            session.add(dest)

        await session.commit()
        await session.refresh(ep)
        return ep


@pytest.mark.asyncio
async def test_free_plan_quota_enforced_with_headers(client, auth_user, monkeypatch):
    """Verify Free plan caps daily ingest and emits standard quota headers."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 3)
    ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-free-ep",
        secret_token="tok_quota_free_1",
    )

    for idx in range(3):
        resp = await client.post(
            f"/wh/{ep.secret_token}",
            json={"seq": idx},
        )
        assert resp.status_code == 202
        assert resp.headers["X-DeadHook-Quota-Limit"] == "3"
        assert resp.headers["X-DeadHook-Quota-Remaining"] == str(2 - idx)
        assert int(resp.headers["X-DeadHook-Quota-Reset"]) > 0

    blocked = await client.post(
        f"/wh/{ep.secret_token}",
        json={"seq": 99},
    )
    assert blocked.status_code == 429
    assert blocked.headers["X-DeadHook-Quota-Limit"] == "3"
    assert blocked.headers["X-DeadHook-Quota-Remaining"] == "0"
    assert int(blocked.headers["Retry-After"]) >= 1
    assert "Daily ingest quota exceeded" in blocked.json()["detail"]


@pytest.mark.asyncio
async def test_quota_shared_across_all_user_endpoints(client, auth_user, monkeypatch):
    """Verify the daily quota applies per user across multiple endpoints."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 3)

    ep_a = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-shared-a",
        secret_token="tok_quota_shared_a",
    )
    ep_b = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-shared-b",
        secret_token="tok_quota_shared_b",
    )

    assert (await client.post(f"/wh/{ep_a.secret_token}", json={"n": 1})).status_code == 202
    assert (await client.post(f"/wh/{ep_a.secret_token}", json={"n": 2})).status_code == 202
    res_b = await client.post(f"/wh/{ep_b.secret_token}", json={"n": 3})
    assert res_b.status_code == 202
    assert res_b.headers["X-DeadHook-Quota-Remaining"] == "0"

    blocked = await client.post(f"/wh/{ep_b.secret_token}", json={"n": 4})
    assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_pro_plan_uses_higher_quota(client, monkeypatch):
    """Verify Pro users receive the Pro daily quota limit."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 2)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_PRO", 5)

    async with TestSessionLocal() as session:
        pro_user = User(
            id="usr_pro_quota",
            email="pro@example.com",
            hashed_password=hash_password("Password123!"),
            plan="pro",
            is_active=True,
            session_version=1,
        )
        session.add(pro_user)
        await session.commit()

    ep = await _create_endpoint(
        user_id="usr_pro_quota",
        slug="quota-pro-ep",
        secret_token="tok_quota_pro_1",
    )

    for idx in range(5):
        resp = await client.post(f"/wh/{ep.secret_token}", json={"i": idx})
        assert resp.status_code == 202
        assert resp.headers["X-DeadHook-Quota-Limit"] == "5"
        assert resp.headers["X-DeadHook-Quota-Remaining"] == str(4 - idx)

    blocked = await client.post(f"/wh/{ep.secret_token}", json={"i": 6})
    assert blocked.status_code == 429
    assert blocked.headers["X-DeadHook-Quota-Limit"] == "5"


@pytest.mark.asyncio
async def test_plan_upgrade_invalidates_cached_endpoint_immediately(
    client, auth_client, auth_user, monkeypatch
):
    """Verify upgrading from Free to Pro clears cached endpoint limits at once."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 2)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_PRO", 5)

    ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-upgrade-ep",
        secret_token="tok_quota_upgrade",
    )

    assert (await client.post(f"/wh/{ep.secret_token}", json={"n": 1})).status_code == 202
    assert (await client.post(f"/wh/{ep.secret_token}", json={"n": 2})).status_code == 202
    assert (await client.post(f"/wh/{ep.secret_token}", json={"n": 3})).status_code == 429

    # Upgrade via simulate-upgrade (DEBUG=True in test harness)
    upgrade_res = await auth_client.post("/api/billing/simulate-upgrade")
    assert upgrade_res.status_code == 200
    assert upgrade_res.json()["plan"] == "pro"

    after_upgrade = await client.post(f"/wh/{ep.secret_token}", json={"n": 4})
    assert after_upgrade.status_code == 202
    assert after_upgrade.headers["X-DeadHook-Quota-Limit"] == "5"
    assert after_upgrade.headers["X-DeadHook-Quota-Remaining"] == "2"

    # Also verify Stripe webhook handler invalidates cache on downgrade
    async with TestSessionLocal() as session:
        await session.merge(
            User(
                id=auth_user.id,
                email=auth_user.email,
                hashed_password=auth_user.hashed_password,
                plan="pro",
                stripe_customer_id="cus_quota_test",
                is_active=True,
                session_version=1,
            )
        )
        await session.commit()
        await process_billing_event(
            session,
            {
                "type": "customer.subscription.deleted",
                "data": {"object": {"customer": "cus_quota_test"}},
            },
        )

    after_downgrade = await client.post(f"/wh/{ep.secret_token}", json={"n": 5})
    assert after_downgrade.status_code == 429
    assert after_downgrade.headers["X-DeadHook-Quota-Limit"] == "2"


@pytest.mark.asyncio
async def test_unauthenticated_and_inactive_requests_do_not_consume_quota(
    client, auth_user, monkeypatch
):
    """Verify failed auth (401) and inactive endpoint (403) leave quota intact."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 2)

    active_ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-auth-check",
        secret_token="tok_quota_auth_check",
    )
    inactive_ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-inactive-ep",
        secret_token="tok_quota_inactive",
        is_active=False,
    )

    # Wrong token via slug URL -> 401
    for _ in range(3):
        bad_auth = await client.post(
            f"/wh/{active_ep.slug}",
            json={"bad": True},
            headers={"X-DeadHook-Secret": "wrong_secret"},
        )
        assert bad_auth.status_code == 401

    # Inactive endpoint -> 403
    for _ in range(2):
        inactive_resp = await client.post(
            f"/wh/{inactive_ep.secret_token}",
            json={"inactive": True},
        )
        assert inactive_resp.status_code == 403

    # Full quota of 2 must still remain for valid requests
    r1 = await client.post(f"/wh/{active_ep.secret_token}", json={"ok": 1})
    r2 = await client.post(f"/wh/{active_ep.secret_token}", json={"ok": 2})
    assert r1.status_code == 202
    assert r1.headers["X-DeadHook-Quota-Remaining"] == "1"
    assert r2.status_code == 202
    assert r2.headers["X-DeadHook-Quota-Remaining"] == "0"


@pytest.mark.asyncio
async def test_fanout_counts_as_one_unit_and_cold_start_hydrates_root_only(
    client, auth_user, monkeypatch
):
    """Verify fan-out consumes 1 unit and DB cold-start seed counts root events only."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 3)

    ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-fanout-ep",
        secret_token="tok_quota_fanout",
        with_destination=True,
    )

    r1 = await client.post(f"/wh/{ep.secret_token}", json={"event": 1})
    assert r1.status_code == 202
    assert r1.json()["fanout_count"] == 2
    assert r1.headers["X-DeadHook-Quota-Remaining"] == "2"

    r2 = await client.post(f"/wh/{ep.secret_token}", json={"event": 2})
    assert r2.status_code == 202
    assert r2.headers["X-DeadHook-Quota-Remaining"] == "1"

    # Simulate process restart by clearing in-memory quota counters
    await daily_quota.clear()

    # Cold-start DB seed should count 2 root events (not 4 total rows with children)
    r3 = await client.post(f"/wh/{ep.secret_token}", json={"event": 3})
    assert r3.status_code == 202
    assert r3.headers["X-DeadHook-Quota-Remaining"] == "0"

    r4 = await client.post(f"/wh/{ep.secret_token}", json={"event": 4})
    assert r4.status_code == 429


@pytest.mark.asyncio
async def test_commit_failure_releases_consumed_quota(client, auth_user, monkeypatch):
    """Verify failed database commit releases the reserved quota unit."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 1)

    ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-rollback-ep",
        secret_token="tok_quota_rollback",
    )

    with patch.object(AsyncSession, "commit", new=AsyncMock(side_effect=RuntimeError("db down"))):
        with pytest.raises(RuntimeError, match="db down"):
            await client.post(f"/wh/{ep.secret_token}", json={"fail": True})

    # The 1 unit must still be available after rollback
    ok_resp = await client.post(f"/wh/{ep.secret_token}", json={"ok": True})
    assert ok_resp.status_code == 202
    assert ok_resp.headers["X-DeadHook-Quota-Remaining"] == "0"


@pytest.mark.asyncio
async def test_orphan_endpoint_uses_endpoint_scoped_free_quota(client, monkeypatch):
    """Verify endpoints with user_id=None still enforce the Free cap safely."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 2)

    ep = await _create_endpoint(
        user_id=None,
        slug="quota-orphan-ep",
        secret_token="tok_quota_orphan",
    )

    assert (await client.post(f"/wh/{ep.secret_token}", json={"a": 1})).status_code == 202
    assert (await client.post(f"/wh/{ep.secret_token}", json={"a": 2})).status_code == 202
    blocked = await client.post(f"/wh/{ep.secret_token}", json={"a": 3})
    assert blocked.status_code == 429


@pytest.mark.asyncio
async def test_stats_endpoint_reports_daily_quota_usage(client, auth_client, auth_user, monkeypatch):
    """Verify GET /api/stats exposes plan and daily quota usage fields."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 10)

    ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-stats-ep",
        secret_token="tok_quota_stats",
    )

    await client.post(f"/wh/{ep.secret_token}", json={"n": 1})
    await client.post(f"/wh/{ep.secret_token}", json={"n": 2})

    stats_res = await auth_client.get("/api/stats")
    assert stats_res.status_code == 200
    data = stats_res.json()
    assert data["plan"] == "free"
    assert data["daily_ingest_used"] == 2
    assert data["daily_ingest_limit"] == 10
    assert data["daily_quota_resets_at"] is not None


@pytest.mark.asyncio
async def test_quota_disabled_bypasses_limit(client, auth_user, monkeypatch):
    """Verify INGEST_QUOTA_ENABLED=False allows requests past the daily limit."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", False)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 1)

    ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-disabled-ep",
        secret_token="tok_quota_disabled",
    )

    for idx in range(3):
        resp = await client.post(f"/wh/{ep.secret_token}", json={"n": idx})
        assert resp.status_code == 202


@pytest.mark.asyncio
async def test_redis_outage_fails_closed_in_production(monkeypatch):
    """Verify Redis errors fail closed with Retry-After=1 when DEBUG is False."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 100)

    async with TestSessionLocal() as session:
        with patch(
            "app.services.quota.get_redis_client",
            new=AsyncMock(side_effect=ConnectionError("redis down")),
        ):
            res = await daily_quota.consume(
                session,
                user_id="usr_redis_down",
                endpoint_id="ep_redis_down",
                plan="free",
            )
            assert res.allowed is False
            assert res.retry_after_sec == 1
            assert res.consumed is False


@pytest.mark.asyncio
async def test_cold_start_seed_ignores_yesterday_events(client, auth_user, monkeypatch):
    """Verify cold-start hydration counts only events from the current UTC day."""
    monkeypatch.setattr(settings, "INGEST_QUOTA_ENABLED", True)
    monkeypatch.setattr(settings, "INGEST_DAILY_QUOTA_FREE", 2)

    ep = await _create_endpoint(
        user_id=auth_user.id,
        slug="quota-yesterday-ep",
        secret_token="tok_quota_yesterday",
    )

    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    async with TestSessionLocal() as session:
        old_evt = WebhookEvent(
            endpoint_id=ep.id,
            raw_payload=b"old",
            status=EventStatus.DELIVERED,
            created_at=yesterday,
        )
        session.add(old_evt)
        await session.commit()

    await daily_quota.clear()
    r1 = await client.post(f"/wh/{ep.secret_token}", json={"today": 1})
    r2 = await client.post(f"/wh/{ep.secret_token}", json={"today": 2})
    assert r1.status_code == 202
    assert r1.headers["X-DeadHook-Quota-Remaining"] == "1"
    assert r2.status_code == 202
    assert r2.headers["X-DeadHook-Quota-Remaining"] == "0"


def test_quota_config_validation_rejects_non_positive():
    """Verify Settings rejects daily quotas smaller than 1."""
    with pytest.raises(ValueError, match="INGEST_DAILY_QUOTA_FREE"):
        Settings(DEBUG=True, INGEST_DAILY_QUOTA_FREE=0)
    with pytest.raises(ValueError, match="INGEST_DAILY_QUOTA_PRO"):
        Settings(DEBUG=True, INGEST_DAILY_QUOTA_PRO=0)
