import json
import pytest
from unittest.mock import AsyncMock, patch
from sqlalchemy import select, update

from app.models import Endpoint, WebhookEvent, EventStatus, User
from app.services.transform import (
    parse_path,
    get_path,
    set_path,
    delete_path,
    apply_transformations,
)
from app.services.dispatcher import dispatch_event
from app.services.crypto import encrypt_payload, decrypt_payload
from tests.conftest import TestSessionLocal, http_response as httpx_response


def test_path_parsing_and_operations():
    """Verify dot notation and bracket indexing path operations."""
    assert parse_path("user.profile.name") == ["user", "profile", "name"]
    assert parse_path("items[0].sku") == ["items", 0, "sku"]
    assert parse_path("items.1.price") == ["items", 1, "price"]

    data = {
        "user": {"profile": {"name": "Alice"}},
        "items": [{"sku": "SKU-001", "price": 19.99}],
    }

    found, val = get_path(data, ["user", "profile", "name"])
    assert found is True
    assert val == "Alice"

    found, val = get_path(data, ["items", 0, "sku"])
    assert found is True
    assert val == "SKU-001"

    # Set new nested value
    data = set_path(data, ["meta", "version"], "v2")
    assert data["meta"]["version"] == "v2"

    # Delete path
    assert delete_path(data, ["user", "profile", "name"]) is True
    assert "name" not in data["user"]["profile"]
    assert delete_path(data, ["items", 0]) is True
    assert len(data["items"]) == 0


def test_apply_transformations_rules():
    """Verify extract_root, rename, remove, set, and mask rules."""
    raw = {
        "event": "order.completed",
        "data": {
            "object": {
                "id": "ord_12345",
                "customer": {
                    "name": "Bob",
                    "email": "bob@example.com",
                    "ssn": "123-45-6789",
                },
                "secret_token": "tok_xyz",
            }
        },
    }

    rules = [
        {"action": "extract_root", "path": "data.object"},
        {"action": "rename", "from_path": "id", "to_path": "order_id"},
        {"action": "remove", "path": "secret_token"},
        {"action": "set", "path": "source", "value": "deadhook-proxy"},
        {"action": "mask", "path": "customer.ssn", "keep_last": 4, "mask_char": "*"},
    ]

    out_bytes, was_mod, err = apply_transformations(json.dumps(raw).encode("utf-8"), rules)
    assert was_mod is True
    assert err is None

    out = json.loads(out_bytes.decode("utf-8"))
    assert out["order_id"] == "ord_12345"
    assert "id" not in out
    assert "secret_token" not in out
    assert out["source"] == "deadhook-proxy"
    assert out["customer"]["ssn"] == "*******6789"
    assert out["customer"]["name"] == "Bob"


def test_non_json_payload_passthrough():
    """Verify that non-JSON payloads pass through unmodified without exceptions."""
    raw_text = b"plain text webhook notification"
    rules = [{"action": "rename", "from_path": "a", "to_path": "b"}]

    out_bytes, was_mod, err = apply_transformations(raw_text, rules)
    assert was_mod is False
    assert out_bytes == raw_text
    assert "not valid JSON" in err


@pytest.mark.asyncio
async def test_transform_test_api_route(auth_client):
    """Verify POST /api/transform/test executes rules and returns preview."""
    payload = {
        "payload": {
            "id": "item_42",
            "sensitive": "confidential_data",
        },
        "rules": [
            {"action": "rename", "from_path": "id", "to_path": "external_id"},
            {"action": "mask", "path": "sensitive"},
        ],
    }

    res = await auth_client.post("/api/transform/test", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["success"] is True
    assert data["was_modified"] is True
    assert data["transformed_payload"]["external_id"] == "item_42"
    assert data["transformed_payload"]["sensitive"] == "*****************"
    assert data["latency_ms"] >= 0


@pytest.mark.asyncio
async def test_endpoint_and_destination_crud_transform_rules(auth_client, auth_user):
    """Verify transformation rules persistence in Endpoint and EndpointDestination."""
    async with TestSessionLocal() as session:
        await session.execute(
            update(User).where(User.id == auth_user.id).values(plan="pro")
        )
        await session.commit()

    ep_payload = {
        "name": "Transform Test Endpoint",
        "slug": "transform-test-ep",
        "target_url": "https://api.example.com/webhook",
        "transformation_rules": [
            {"action": "rename", "from_path": "old_id", "to_path": "new_id"}
        ],
    }

    create_res = await auth_client.post("/api/endpoints", json=ep_payload)
    assert create_res.status_code == 201
    ep_data = create_res.json()
    assert ep_data["transformation_rules"] == ep_payload["transformation_rules"]

    ep_id = ep_data["id"]

    # Update rules
    new_rules = [
        {"action": "set", "path": "environment", "value": "production"}
    ]
    update_res = await auth_client.put(f"/api/endpoints/{ep_id}", json={"transformation_rules": new_rules})
    assert update_res.status_code == 200
    assert update_res.json()["transformation_rules"] == new_rules

    # Add destination with destination-specific rules
    dst_payload = {
        "name": "Secondary Transform Target",
        "target_url": "https://secondary.example.com/webhook",
        "transformation_rules": [
            {"action": "remove", "path": "internal_notes"}
        ],
    }
    dst_res = await auth_client.post(f"/api/endpoints/{ep_id}/destinations", json=dst_payload)
    assert dst_res.status_code == 201
    dst_data = dst_res.json()
    assert dst_data["transformation_rules"] == dst_payload["transformation_rules"]


@pytest.mark.asyncio
async def test_dispatcher_with_transformations(auth_client, auth_user):
    """Verify that dispatcher delivers transformed JSON but preserves raw DB storage."""
    async with TestSessionLocal() as session:
        await session.execute(
            update(User).where(User.id == auth_user.id).values(plan="pro")
        )
        await session.commit()

    # 1. Create endpoint with transform rule
    ep_payload = {
        "name": "Dispatch Transform EP",
        "slug": "dispatch-transform-ep",
        "target_url": "https://service.example.com/webhook",
        "transformation_rules": [
            {"action": "rename", "from_path": "account_id", "to_path": "accountId"},
            {"action": "set", "path": "injected_by", "value": "deadhook"},
        ],
    }
    ep_res = await auth_client.post("/api/endpoints", json=ep_payload)
    assert ep_res.status_code == 201
    ep_id = ep_res.json()["id"]

    # 2. Insert event with raw payload
    original_dict = {"account_id": "acc_777", "amount": 5000}
    original_bytes = json.dumps(original_dict).encode("utf-8")
    encrypted_bytes = encrypt_payload(original_bytes)

    async with TestSessionLocal() as session:
        event = WebhookEvent(
            endpoint_id=ep_id,
            http_method="POST",
            headers={"Content-Type": "application/json"},
            raw_payload=encrypted_bytes,
            status=EventStatus.PENDING,
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        event_id = event.id

    # 3. Mock HTTP client and execute dispatch
    captured_requests = []

    async def mock_send(request, **kwargs):
        captured_requests.append(request)
        return httpx_response(200, content=b'{"status": "ok"}', headers={"Content-Type": "application/json"})

    with patch("httpx.AsyncClient.send", side_effect=mock_send):
        async with TestSessionLocal() as session:
            success, err = await dispatch_event(session, event_id)

    assert success is True
    assert len(captured_requests) == 1
    sent_request = captured_requests[0]

    # Verify downstream received transformed JSON
    sent_content = sent_request.content
    sent_data = json.loads(sent_content.decode("utf-8"))
    assert sent_data["accountId"] == "acc_777"
    assert sent_data["injected_by"] == "deadhook"
    assert "account_id" not in sent_data

    # Verify custom tracing header was injected
    assert sent_request.headers["X-DeadHook-Transformed"] == "true"

    # 4. Verify durable storage: raw_payload in DB must still equal original raw bytes!
    async with TestSessionLocal() as session:
        stored_event = await session.scalar(select(WebhookEvent).where(WebhookEvent.id == event_id))
        decrypted_stored = decrypt_payload(stored_event.raw_payload)
        assert decrypted_stored == original_bytes
        stored_dict = json.loads(decrypted_stored.decode("utf-8"))
        assert "account_id" in stored_dict
        assert "accountId" not in stored_dict


@pytest.mark.asyncio
async def test_free_plan_rejects_saving_transformation_rules(auth_client):
    """Verify Free users cannot save non-empty rules, but can clear rules and test transforms."""
    rule = [{"action": "mask", "path": "secret"}]
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Free Transform Blocked",
            "slug": "free-transform-blocked",
            "target_url": "https://api.example.com/webhook",
            "transformation_rules": rule,
        },
    )
    assert ep_res.status_code == 403
    assert "Pro plan" in ep_res.json()["detail"]

    # Create endpoint without rules, then verify PUT with rules is blocked and PUT [] is allowed.
    ok_ep = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Free Endpoint",
            "slug": "free-ep-no-rules",
            "target_url": "https://api.example.com/webhook",
        },
    )
    assert ok_ep.status_code == 201
    ep_id = ok_ep.json()["id"]

    put_blocked = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"transformation_rules": rule},
    )
    assert put_blocked.status_code == 403

    put_clear = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"transformation_rules": []},
    )
    assert put_clear.status_code == 200

    dst_blocked = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={
            "name": "Free Dest Blocked",
            "target_url": "https://secondary.example.com/webhook",
            "transformation_rules": rule,
        },
    )
    assert dst_blocked.status_code == 403

    ok_dst = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={
            "name": "Free Dest",
            "target_url": "https://secondary.example.com/webhook",
        },
    )
    assert ok_dst.status_code == 201
    dst_id = ok_dst.json()["id"]

    dst_put_blocked = await auth_client.put(
        f"/api/endpoints/{ep_id}/destinations/{dst_id}",
        json={"transformation_rules": rule},
    )
    assert dst_put_blocked.status_code == 403

    dst_put_clear = await auth_client.put(
        f"/api/endpoints/{ep_id}/destinations/{dst_id}",
        json={"transformation_rules": []},
    )
    assert dst_put_clear.status_code == 200

    test_res = await auth_client.post(
        "/api/transform/test",
        json={"payload": {"secret": "abc"}, "rules": rule},
    )
    assert test_res.status_code == 200
