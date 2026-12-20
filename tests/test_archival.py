import asyncio
import contextlib
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
import pytest
from sqlalchemy import select

from app.models import Endpoint, WebhookEvent, EventStatus, User, DeliveryAttempt, utcnow
from app.services import archival as archival_module
from app.services.archival import execute_retention_sweep, purge_endpoint_archives
from app.services.auth import hash_password, create_session_token
from app.config import settings
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_retention_sweep_delivered_and_in_flight_safety(tmp_path):
    """Verifies that expired delivered events are deleted while in-flight events are preserved."""
    settings.RETENTION_ARCHIVE_DIR = str(tmp_path)
    now = utcnow()

    async with TestSessionLocal() as session:
        pro_user = User(
            email="archival_pro@example.com",
            hashed_password=hash_password("TestPass123!"),
            plan="pro",
        )
        session.add(pro_user)
        await session.commit()
        await session.refresh(pro_user)

        endpoint = Endpoint(
            user_id=pro_user.id,
            name="Test Endpoint",
            slug="test-ep",
            target_url="http://localhost:9999/webhook",
            retention_days_delivered=5,
            retention_days_dead_letter=30,
            archive_cold_storage=True,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        # 1. Old delivered event (10 days old) -> Should be deleted
        evt_old_delivered = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=b'{"event": "old_delivered"}',
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=10),
        )
        # 2. Recent delivered event (1 day old) -> Should be kept
        evt_recent_delivered = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=b'{"event": "recent_delivered"}',
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=1),
        )
        # 3. Old retrying event (10 days old) -> IN-FLIGHT SAFETY: Must NEVER be deleted
        evt_old_retrying = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=b'{"event": "old_retrying"}',
            status=EventStatus.RETRYING,
            created_at=now - timedelta(days=10),
        )
        # 4. Old dead-letter event (10 days old, but DLQ retention is 30 days) -> Should be kept
        evt_old_dlq = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=b'{"event": "old_dlq"}',
            status=EventStatus.DEAD_LETTER,
            created_at=now - timedelta(days=10),
        )
        # 5. Very old dead-letter event (35 days old) -> Should be deleted
        evt_expired_dlq = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=b'{"event": "expired_dlq"}',
            status=EventStatus.DEAD_LETTER,
            created_at=now - timedelta(days=35),
        )

        session.add_all([
            evt_old_delivered,
            evt_recent_delivered,
            evt_old_retrying,
            evt_old_dlq,
            evt_expired_dlq,
        ])
        await session.commit()

        # Add an attempt record to evt_old_delivered
        att = DeliveryAttempt(
            event_id=evt_old_delivered.id,
            event_created_at=evt_old_delivered.created_at,
            attempt_number=1,
            target_url="http://localhost:9999/webhook",
            is_success=True,
            response_status_code=200,
        )
        session.add(att)
        await session.commit()

        # Execute sweep
        summary = await execute_retention_sweep(session=session, dry_run=False, endpoint_id=endpoint.id)

        assert summary.total_deleted == 2  # evt_old_delivered and evt_expired_dlq
        assert summary.total_archived == 2
        assert len(summary.archive_files) > 0

        # Verify database state
        all_events_res = await session.execute(select(WebhookEvent))
        remaining_ids = {e.id for e in all_events_res.scalars().all()}

        assert evt_old_delivered.id not in remaining_ids
        assert evt_expired_dlq.id not in remaining_ids
        assert evt_recent_delivered.id in remaining_ids
        assert evt_old_retrying.id in remaining_ids
        assert evt_old_dlq.id in remaining_ids

        # Verify JSONL cold storage content
        archive_path = Path(summary.archive_files[0])
        assert archive_path.exists()
        lines = archive_path.read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 2

        parsed_records = [json.loads(line) for line in lines]
        event_ids_in_file = {r["event_id"] for r in parsed_records}
        assert evt_old_delivered.id in event_ids_in_file
        assert evt_expired_dlq.id in event_ids_in_file


@pytest.mark.asyncio
async def test_retention_sweep_dry_run():
    """Verifies that dry-run mode scans matching records without deleting them."""
    now = utcnow()
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            name="Dry Run Endpoint",
            slug="dry-run-ep",
            target_url="http://localhost:9999/webhook",
            retention_days_delivered=3,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        evt = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=b'{"dry": "run"}',
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=10),
        )
        session.add(evt)
        await session.commit()

        summary = await execute_retention_sweep(session=session, dry_run=True, endpoint_id=endpoint.id)
        assert summary.dry_run is True
        assert summary.total_deleted == 1
        assert summary.total_archived == 0

        # Record must still exist in DB
        res = await session.execute(select(WebhookEvent).where(WebhookEvent.id == evt.id))
        assert res.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_retention_sweep_api_tenant_isolation(auth_client, auth_user):
    """Verifies that the management API only sweeps endpoints belonging to the caller."""
    now = utcnow()
    async with TestSessionLocal() as session:
        # Endpoint 1 belongs to auth_user
        ep_user1 = Endpoint(
            name="User 1 Endpoint",
            slug="user1-ep",
            target_url="http://localhost:9999/webhook",
            user_id=auth_user.id,
            retention_days_delivered=2,
        )
        # Endpoint 2 belongs to another user
        other_user = User(
            id="usr_other456",
            email="other@example.com",
            hashed_password=hash_password("OtherPassword123!"),
            plan="free",
        )
        ep_other = Endpoint(
            name="Other Endpoint",
            slug="other-ep",
            target_url="http://localhost:9999/webhook",
            user_id=other_user.id,
            retention_days_delivered=2,
        )
        session.add_all([ep_user1, other_user, ep_other])
        await session.commit()

        # Add expired events to both endpoints
        evt_user1 = WebhookEvent(
            endpoint_id=ep_user1.id,
            raw_payload=b"user1 payload",
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=5),
        )
        evt_other = WebhookEvent(
            endpoint_id=ep_other.id,
            raw_payload=b"other payload",
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=5),
        )
        session.add_all([evt_user1, evt_other])
        await session.commit()

    # User 1 calls sweep API
    response = await auth_client.post("/api/retention/sweep")
    assert response.status_code == 200
    data = response.json()
    assert data["total_deleted"] == 1

    # Verify that other user's event was NOT deleted
    async with TestSessionLocal() as session:
        res1 = await session.execute(select(WebhookEvent).where(WebhookEvent.id == evt_user1.id))
        res2 = await session.execute(select(WebhookEvent).where(WebhookEvent.id == evt_other.id))
        assert res1.scalar_one_or_none() is None  # Deleted
        assert res2.scalar_one_or_none() is not None  # Preserved!

    # Attempting to sweep another user's endpoint explicitly returns 404
    forbidden_resp = await auth_client.post(f"/api/retention/sweep?endpoint_id={ep_other.id}")
    assert forbidden_resp.status_code == 404


@pytest.mark.asyncio
async def test_sweeper_runs_maintenance_before_first_sleep(monkeypatch):
    """The first sweep must run immediately, not one interval after start."""
    order: list[str] = []

    class _SessionCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_exc):
            return False

    async def fake_sweep(session, dry_run):
        order.append("sweep")
        return SimpleNamespace(total_deleted=0, total_archived=0, elapsed_ms=1)

    monkeypatch.setattr(archival_module, "execute_retention_sweep", fake_sweep)
    monkeypatch.setattr(archival_module.db_module, "AsyncSessionLocal", _SessionCtx)
    monkeypatch.setattr(archival_module.settings, "PARTITION_MAINTENANCE_ENABLED", False)
    monkeypatch.setattr(archival_module.settings, "RETENTION_SWEEPER_INTERVAL_SEC", 3600.0)

    sweeper = archival_module.archival_sweeper
    sweeper.is_running = True
    task = asyncio.create_task(sweeper._run_loop())
    try:
        for _ in range(100):
            if order:
                break
            await asyncio.sleep(0.01)
        assert order == ["sweep"]
    finally:
        sweeper.is_running = False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def test_purge_endpoint_archives_blocks_prefix_and_id_namespace_collisions(tmp_path):
    """Ensure slug prefix matching and endpoint-ID-shaped slugs cannot delete other tenants' archives."""
    victim_a = tmp_path / "archive_ep_deadbeef12345678_2026-12-19.jsonl"
    victim_b = tmp_path / "archive_ep_0123456789abcdef_2026-12-19.jsonl"
    legacy_other = tmp_path / "archive_stripe_prod_2026-12-18.jsonl"
    own_modern = tmp_path / "archive_ep_aaaaaaaaaaaaaaaa_2026-12-19.jsonl"
    own_legacy = tmp_path / "archive_stripe_2026-12-18.jsonl"

    for p in (victim_a, victim_b, legacy_other, own_modern, own_legacy):
        p.write_text('{"ok":true}\n', encoding="utf-8")

    # slug="ep" must delete only own modern archive, never other tenants' archive_ep_* files.
    assert purge_endpoint_archives("ep_aaaaaaaaaaaaaaaa", slug="ep", archive_dir_path=str(tmp_path)) == 1
    assert not own_modern.exists()
    assert victim_a.exists()
    assert victim_b.exists()

    # Endpoint-ID-shaped slugs (lower or upper case) must never act as legacy archive prefixes.
    assert purge_endpoint_archives("ep_bbbbbbbbbbbbbbbb", slug="ep_deadbeef12345678", archive_dir_path=str(tmp_path)) == 0
    assert purge_endpoint_archives("ep_bbbbbbbbbbbbbbbb", slug="EP_DEADBEEF12345678", archive_dir_path=str(tmp_path)) == 0
    assert victim_a.exists()

    # slug="stripe" must delete only archive_stripe_<YYYY-MM-DD>.jsonl, not archive_stripe_prod_*.jsonl.
    assert purge_endpoint_archives("ep_cccccccccccccccc", slug="stripe", archive_dir_path=str(tmp_path)) == 1
    assert not own_legacy.exists()
    assert legacy_other.exists()


@pytest.mark.asyncio
async def test_delete_endpoint_slug_ep_and_victim_id_preserve_other_tenants_archives(
    auth_client, auth_user, tmp_path, monkeypatch
):
    """End-to-end API regression test for cross-tenant archive deletion via slug='ep' or victim endpoint_id."""
    monkeypatch.setattr(settings, "RETENTION_ARCHIVE_DIR", str(tmp_path))
    now = utcnow()

    async with TestSessionLocal() as session:
        victim_user = User(
            email="victim_archive_pro@example.com",
            hashed_password=hash_password("VictimPass123!"),
            plan="pro",
        )
        session.add(victim_user)
        await session.commit()
        await session.refresh(victim_user)

        victim_ep = Endpoint(
            user_id=victim_user.id,
            name="Victim Pro EP",
            slug="victim-pro-ep",
            target_url="https://example.com/victim",
            retention_days_delivered=1,
            archive_cold_storage=True,
        )
        session.add(victim_ep)
        await session.commit()
        await session.refresh(victim_ep)

        victim_evt = WebhookEvent(
            endpoint_id=victim_ep.id,
            raw_payload=b'{"secret": "victim"}',
            status=EventStatus.DELIVERED,
            created_at=now - timedelta(days=5),
        )
        session.add(victim_evt)
        await session.commit()

        summary = await execute_retention_sweep(session=session, dry_run=False, endpoint_id=victim_ep.id)
        assert summary.total_archived == 1
        victim_archive = Path(summary.archive_files[0])
        assert victim_archive.exists()
        victim_ep_id = victim_ep.id

    # Vector 1: create & delete endpoint with slug="ep"
    res_ep = await auth_client.post(
        "/api/endpoints",
        json={"name": "Prefix Test", "slug": "ep", "target_url": "https://example.com/hook"},
    )
    assert res_ep.status_code == 201
    del_ep = await auth_client.delete("/api/endpoints/ep")
    assert del_ep.status_code == 204
    assert victim_archive.exists()

    # Vector 2: create & delete endpoint with slug matching victim's endpoint_id
    res_id = await auth_client.post(
        "/api/endpoints",
        json={"name": "ID Collision Test", "slug": victim_ep_id, "target_url": "https://example.com/hook"},
    )
    assert res_id.status_code == 201
    del_id = await auth_client.delete(f"/api/endpoints/{res_id.json()['id']}")
    assert del_id.status_code == 204
    assert victim_archive.exists()
