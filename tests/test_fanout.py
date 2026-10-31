import pytest
from unittest.mock import patch, AsyncMock
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models import Endpoint, WebhookEvent, EndpointDestination, EventStatus, User
from app.services.auth import hash_password, create_session_token
from app.config import settings
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_destination_crud_and_ssrf(auth_client):
    """Test destination creation, SSRF validation, updating, listing, and deletion."""
    # 1. Create Endpoint
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "E-Commerce Ingress",
            "slug": "ecom-ingress",
            "target_url": "https://api.ecommerce.example.com/webhooks",
            "provider": "generic",
        },
    )
    assert ep_res.status_code == 201
    ep_data = ep_res.json()
    ep_id = ep_data["id"]

    # 2. Add Valid Destination
    dest_res = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={
            "name": "Analytics Pipeline",
            "target_url": "https://analytics.example.com/webhooks",
            "custom_headers": {"Authorization": "Bearer analytics_token_123"},
        },
    )
    assert dest_res.status_code == 201
    dest_data = dest_res.json()
    assert dest_data["name"] == "Analytics Pipeline"
    assert dest_data["target_url"] == "https://analytics.example.com/webhooks"
    dest_id = dest_data["id"]

    # 3. Add Invalid SSRF Destination (Blocked Loopback when ALLOW_PRIVATE_TARGETS is False)
    with patch("app.services.ssrf.settings.ALLOW_PRIVATE_TARGETS", False), patch("app.services.ssrf.settings.DEBUG", False):
        ssrf_res = await auth_client.post(
            f"/api/endpoints/{ep_id}/destinations",
            json={
                "name": "Malicious Metadata",
                "target_url": "http://169.254.169.254/latest/meta-data",
            },
        )
        assert ssrf_res.status_code == 400
        assert "Invalid destination target URL" in ssrf_res.json()["detail"]

    # 4. List Destinations
    list_res = await auth_client.get(f"/api/endpoints/{ep_id}/destinations")
    assert list_res.status_code == 200
    dests = list_res.json()
    assert len(dests) == 1
    assert dests[0]["id"] == dest_id

    # 5. Update Destination
    update_res = await auth_client.put(
        f"/api/endpoints/{ep_id}/destinations/{dest_id}",
        json={"name": "Analytics Pipeline v2", "is_active": True},
    )
    assert update_res.status_code == 200
    assert update_res.json()["name"] == "Analytics Pipeline v2"

    # 6. Verify Endpoint Response bundles destinations
    ep_get = await auth_client.get(f"/api/endpoints/{ep_id}")
    assert ep_get.status_code == 200
    ep_get_data = ep_get.json()
    assert len(ep_get_data["destinations"]) == 1
    assert ep_get_data["destinations"][0]["name"] == "Analytics Pipeline v2"

    # 7. Delete Destination
    del_res = await auth_client.delete(f"/api/endpoints/{ep_id}/destinations/{dest_id}")
    assert del_res.status_code == 204

    # Verify deletion
    list_after = await auth_client.get(f"/api/endpoints/{ep_id}/destinations")
    assert len(list_after.json()) == 0


@pytest.mark.asyncio
async def test_destination_tenant_isolation(auth_client, client):
    """Test that a user cannot access or modify another user's destinations."""
    # User B
    async with TestSessionLocal() as session:
        user_b = User(
            id="usr_intruder",
            email="intruder@example.com",
            hashed_password=hash_password("Pass123!"),
            full_name="Intruder",
        )
        session.add(user_b)
        await session.commit()

    token_b = create_session_token("usr_intruder")
    client.cookies.set(settings.SESSION_COOKIE_NAME, token_b)

    # User A creates endpoint
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Secret Endpoint",
            "slug": "secret-endpoint",
            "target_url": "https://secret.example.com/hook",
        },
    )
    ep_id = ep_res.json()["id"]

    # User B attempts to add destination to User A's endpoint -> 404
    bad_add = await client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Spy Target", "target_url": "https://spy.example.com"},
    )
    assert bad_add.status_code == 404


@pytest.mark.asyncio
async def test_fanout_ingest_atomic_child_events(auth_client, client, auth_user):
    """Test that ingesting to an endpoint with multiple destinations creates atomic child events."""
    # Set user plan to Pro to allow multiple active fan-out destinations (M-06)
    async with TestSessionLocal() as session:
        u = await session.get(User, auth_user.id)
        u.plan = "pro"
        await session.commit()

    # Create endpoint
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Fanout Hub",
            "slug": "fanout-hub",
            "target_url": "https://primary.example.com/webhooks",
        },
    )
    ep_data = ep_res.json()
    ep_id = ep_data["id"]

    # Add 2 destinations: Analytics and Staging
    await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Analytics Service", "target_url": "https://analytics.example.com/webhooks"},
    )
    await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Staging Environment", "target_url": "https://staging.example.com/webhooks"},
    )

    # Ingest a webhook
    payload = b'{"event": "order.completed", "amount": 99.00}'
    with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
        mock_broker = AsyncMock()
        mock_broker_fn.return_value = mock_broker

        ingest_res = await client.post(
            f"/wh/{ep_data['secret_token']}",
            content=payload,
            headers={"Content-Type": "application/json", "X-Custom-Emitter": "Vendor123"},
        )
        assert ingest_res.status_code == 202
        res_data = ingest_res.json()
        assert res_data["status"] == "accepted"
        assert res_data["fanout_count"] == 3
        assert len(res_data["child_event_ids"]) == 2

        root_id = res_data["event_id"]
        child_ids = res_data["child_event_ids"]

        # Broker should have enqueued all 3 events
        assert mock_broker.enqueue_dispatch.call_count == 3

    # Verify DB records
    async with TestSessionLocal() as session:
        stmt = (
            select(WebhookEvent)
            .where(WebhookEvent.endpoint_id == ep_id)
            .options(selectinload(WebhookEvent.child_events))
        )
        res = await session.execute(stmt)
        all_events = res.scalars().all()
        assert len(all_events) == 3

        root_evt = next(e for e in all_events if e.id == root_id)
        assert root_evt.parent_event_id is None
        assert root_evt.destination_id is None
        assert root_evt.destination_name is None
        assert len(root_evt.child_events) == 2
        assert root_evt.decrypted_payload == payload

        for cid in child_ids:
            child_evt = next(e for e in all_events if e.id == cid)
            assert child_evt.parent_event_id == root_id
            assert child_evt.destination_name in ("Analytics Service", "Staging Environment")
            assert child_evt.decrypted_payload == payload
            assert child_evt.headers.get("x-custom-emitter") == "Vendor123"


@pytest.mark.asyncio
async def test_fanout_dispatcher_independent_states():
    """Test that root and child fan-out events dispatch independently to their respective target URLs."""
    from app.services.dispatcher import dispatch_event

    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            name="Billing Fanout",
            slug="billing-fanout",
            target_url="https://prod.billing.com/hooks",
            is_active=True,
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)

        dest_analytics = EndpointDestination(
            endpoint_id=endpoint.id,
            name="Analytics",
            target_url="https://analytics.billing.com/hooks",
        )
        dest_staging = EndpointDestination(
            endpoint_id=endpoint.id,
            name="Staging",
            target_url="https://staging.billing.com/hooks",
        )
        session.add_all([dest_analytics, dest_staging])
        await session.commit()
        await session.refresh(dest_analytics)
        await session.refresh(dest_staging)

        from app.services.crypto import encrypt_payload
        payload_encrypted = encrypt_payload(b'{"charge": "ch_123"}')

        root_evt = WebhookEvent(
            endpoint_id=endpoint.id,
            raw_payload=payload_encrypted,
            status=EventStatus.PENDING,
        )
        session.add(root_evt)
        await session.commit()
        await session.refresh(root_evt)

        child_analytics = WebhookEvent(
            endpoint_id=endpoint.id,
            destination_id=dest_analytics.id,
            destination_name=dest_analytics.name,
            parent_event_id=root_evt.id,
            raw_payload=payload_encrypted,
            status=EventStatus.PENDING,
        )
        child_staging = WebhookEvent(
            endpoint_id=endpoint.id,
            destination_id=dest_staging.id,
            destination_name=dest_staging.name,
            parent_event_id=root_evt.id,
            raw_payload=payload_encrypted,
            status=EventStatus.PENDING,
        )
        session.add_all([child_analytics, child_staging])
        await session.commit()
        await session.refresh(child_analytics)
        await session.refresh(child_staging)

        root_id = root_evt.id
        analytics_id = child_analytics.id
        staging_id = child_staging.id

    # Mock HTTP client responses:
    # prod -> 200 OK
    # analytics -> 503 Service Unavailable (retrying)
    # staging -> 404 Not Found (permanent 4xx -> dead letter)
    def mock_request_handler(*args, **kwargs):
        url = kwargs.get("url") or (args[1] if len(args) > 1 else "")
        mock_resp = AsyncMock()
        mock_resp.headers = {}
        if "prod.billing.com" in url:
            mock_resp.status_code = 200
            mock_resp.text = '{"status": "ok"}'
            mock_resp.reason_phrase = "OK"
        elif "analytics.billing.com" in url:
            mock_resp.status_code = 503
            mock_resp.text = '{"error": "busy"}'
            mock_resp.reason_phrase = "Service Unavailable"
        else:
            mock_resp.status_code = 404
            mock_resp.text = '{"error": "route not found"}'
            mock_resp.reason_phrase = "Not Found"
        return mock_resp

    with patch("httpx.AsyncClient.request", new_callable=AsyncMock, side_effect=mock_request_handler):
        async with TestSessionLocal() as session:
            ok_root, _ = await dispatch_event(session, root_id)
            assert ok_root is True

            ok_analytics, _ = await dispatch_event(session, analytics_id)
            assert ok_analytics is False

            ok_staging, _ = await dispatch_event(session, staging_id)
            assert ok_staging is False

    # Verify states in database
    async with TestSessionLocal() as session:
        r_evt = await session.get(WebhookEvent, root_id)
        c_analytics = await session.get(WebhookEvent, analytics_id)
        c_staging = await session.get(WebhookEvent, staging_id)

        assert r_evt.status == EventStatus.DELIVERED
        assert r_evt.last_status_code == 200

        assert c_analytics.status == EventStatus.RETRYING
        assert c_analytics.last_status_code == 503
        assert c_analytics.next_retry_at is not None

        assert c_staging.status == EventStatus.DEAD_LETTER
        assert c_staging.last_status_code == 404
        assert c_staging.next_retry_at is None


@pytest.mark.asyncio
async def test_single_destination_manual_replay(auth_client, client):
    """Test replaying a specific failed child fan-out destination without re-dispatching parent."""
    # Create endpoint
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Replay Ep",
            "slug": "replay-ep",
            "target_url": "https://primary.replay.com",
        },
    )
    ep_id = ep_res.json()["id"]

    dest_res = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Analytics Replay", "target_url": "https://analytics.replay.com"},
    )
    dest_id = dest_res.json()["id"]

    # Ingest webhook
    with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
        mock_broker = AsyncMock()
        mock_broker_fn.return_value = mock_broker
        ingest_res = await client.post(f"/wh/{ep_res.json()['secret_token']}", content=b'{"action": "sync"}')
        data = ingest_res.json()
        child_id = data["child_event_ids"][0]

    # Replay only the child event
    with patch("app.routers.api.dispatch_event", new_callable=AsyncMock) as mock_dispatch:
        replay_res = await auth_client.post(f"/api/events/{child_id}/replay")
        assert replay_res.status_code == 200
        assert replay_res.json()["event_id"] == child_id
        mock_dispatch.assert_called_once()
        # Verify first call arg was the child_id
        called_event_id = mock_dispatch.call_args[0][1]
        assert called_event_id == child_id


@pytest.mark.asyncio
async def test_backward_compatibility_no_destinations(auth_client, client):
    """Test that endpoints without secondary destinations behave identically to existing standard endpoints."""
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Single Target Ep",
            "slug": "single-target-ep",
            "target_url": "https://single.example.com/webhooks",
        },
    )
    assert ep_res.status_code == 201

    with patch("app.routers.ingest.get_queue_broker") as mock_broker_fn:
        mock_broker = AsyncMock()
        mock_broker_fn.return_value = mock_broker

        ingest_res = await client.post(f"/wh/{ep_res.json()['secret_token']}", content=b'{"single": true}')
        assert ingest_res.status_code == 202
        res_data = ingest_res.json()
        assert res_data["status"] == "accepted"
        assert "fanout_count" not in res_data
        assert "child_event_ids" not in res_data
        assert mock_broker.enqueue_dispatch.call_count == 1
