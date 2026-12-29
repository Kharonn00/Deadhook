"""Tests for AUD-15, AUD-16, AUD-17, AUD-18, AUD-32, AUD-34, AUD-35, AUD-38, AUD-46."""

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import (
    Endpoint,
    EndpointDestination,
    EventStatus,
    User,
    WebhookEvent,
)
from app.services.audit import AuditEventType, redact_sensitive_data
from app.services.billing import _processed_stripe_events, process_billing_event
from app.services.circuit_breaker import circuit_breaker
from tests.conftest import TestSessionLocal


def _sign_stripe(payload_bytes: bytes, secret: str, ts: int | None = None) -> str:
    timestamp = ts if ts is not None else int(time.time())
    signed = f"{timestamp}.".encode("utf-8") + payload_bytes
    sig = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={sig}"


@pytest.mark.asyncio
async def test_billing_unpaid_checkout_does_not_upgrade(auth_user):
    """AUD-15: checkout.session.completed with payment_status != paid/no_payment_required is ignored."""
    _processed_stripe_events.clear()
    async with TestSessionLocal() as db:
        await process_billing_event(
            db,
            {
                "id": "evt_unpaid_1",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "client_reference_id": auth_user.id,
                        "customer": "cus_unpaid",
                        "subscription": "sub_unpaid",
                        "payment_status": "unpaid",
                    }
                },
            },
        )
        user_row = await db.get(User, auth_user.id)
        assert user_row.plan == "free"
        assert user_row.stripe_customer_id is None


@pytest.mark.asyncio
async def test_billing_stale_subscription_deleted_ignored(auth_user):
    """AUD-15: customer.subscription.deleted for a different subscription id is ignored."""
    _processed_stripe_events.clear()
    async with TestSessionLocal() as db:
        user_row = await db.get(User, auth_user.id)
        user_row.plan = "pro"
        user_row.subscription_status = "active"
        user_row.stripe_customer_id = "cus_active_1"
        user_row.stripe_subscription_id = "sub_current_99"
        await db.commit()

        await process_billing_event(
            db,
            {
                "id": "evt_stale_del_1",
                "type": "customer.subscription.deleted",
                "data": {
                    "object": {
                        "id": "sub_old_11",
                        "customer": "cus_active_1",
                    }
                },
            },
        )
        refreshed = await db.get(User, auth_user.id)
        assert refreshed.plan == "pro"
        assert refreshed.subscription_status == "active"
        assert refreshed.stripe_subscription_id == "sub_current_99"


@pytest.mark.asyncio
async def test_billing_duplicate_event_id_noop(auth_user):
    """AUD-15: duplicate Stripe event id within TTL window is a no-op."""
    _processed_stripe_events.clear()
    event_payload = {
        "id": "evt_dup_123",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "client_reference_id": auth_user.id,
                "customer": "cus_dup_1",
                "subscription": "sub_dup_1",
                "payment_status": "paid",
            }
        },
    }
    async with TestSessionLocal() as db:
        await process_billing_event(db, event_payload)
        user_row = await db.get(User, auth_user.id)
        assert user_row.plan == "pro"

        # Manually revert plan; replaying the same event_id must be a no-op
        user_row.plan = "free"
        await db.commit()

        await process_billing_event(db, event_payload)
        refreshed = await db.get(User, auth_user.id)
        assert refreshed.plan == "free"


@pytest.mark.asyncio
async def test_billing_webhook_http_signatures_and_unconfigured_503(client, auth_user, monkeypatch):
    """AUD-15: HTTP POST /api/billing/webhook validates sig, rejects stale/bad sig, 503 when unconfigured."""
    _processed_stripe_events.clear()
    body = json.dumps(
        {
            "id": "evt_http_1",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "client_reference_id": auth_user.id,
                    "customer": "cus_http_1",
                    "subscription": "sub_http_1",
                    "payment_status": "paid",
                }
            },
        }
    ).encode("utf-8")

    # 1. Unconfigured secret + not DEBUG -> 503
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "")
    res_503 = await client.post("/api/billing/webhook", content=body)
    assert res_503.status_code == 503

    # 2. Configured secret: bad signature -> 400
    secret = "whsec_test_audit_billing_secret_123"
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", secret)
    res_bad = await client.post(
        "/api/billing/webhook",
        content=body,
        headers={"stripe-signature": _sign_stripe(body, "wrong_secret")},
    )
    assert res_bad.status_code == 400

    # 3. Stale timestamp (> 300s) -> 400
    stale_ts = int(time.time()) - 600
    res_stale = await client.post(
        "/api/billing/webhook",
        content=body,
        headers={"stripe-signature": _sign_stripe(body, secret, ts=stale_ts)},
    )
    assert res_stale.status_code == 400

    # 4. Valid signature -> 200 and upgrades user
    res_ok = await client.post(
        "/api/billing/webhook",
        content=body,
        headers={"stripe-signature": _sign_stripe(body, secret)},
    )
    assert res_ok.status_code == 200
    assert res_ok.json() == {"received": True}

    async with TestSessionLocal() as db:
        user_row = await db.get(User, auth_user.id)
        assert user_row.plan == "pro"


@pytest.mark.asyncio
async def test_audit_endpoint_secrets_and_destination_mutations(auth_client, auth_user, monkeypatch):
    """AUD-16: secret update via custom_headers emits ENDPOINT_SECRETS_UPDATED; destination CRUD audits with actor_ip."""
    recorded = []

    def capture_audit(*args, **kwargs):
        recorded.append(kwargs if kwargs else args)
        return None

    monkeypatch.setattr("app.routers.api.record_audit_event", capture_audit)

    # Create endpoint
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Audit EP",
            "slug": "audit-ep",
            "target_url": "http://localhost:9999/wh",
        },
    )
    assert ep_res.status_code == 201
    ep_id = ep_res.json()["id"]
    assert recorded[-1]["event_type"] == AuditEventType.ENDPOINT_CREATED
    assert recorded[-1]["actor_ip"] is not None

    # Update custom_headers -> must emit ENDPOINT_UPDATED and ENDPOINT_SECRETS_UPDATED
    recorded.clear()
    upd_res = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"custom_headers": {"X-Api-Key": "supersecret123"}},
    )
    assert upd_res.status_code == 200
    event_types = [r["event_type"] for r in recorded]
    assert AuditEventType.ENDPOINT_UPDATED in event_types
    assert AuditEventType.ENDPOINT_SECRETS_UPDATED in event_types
    sec_evt = next(r for r in recorded if r["event_type"] == AuditEventType.ENDPOINT_SECRETS_UPDATED)
    assert "custom_headers" in sec_evt["details"]["changed_fields"]
    assert sec_evt["actor_ip"] is not None

    # Destination create / update / delete audits
    recorded.clear()
    dst_create = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Audit Dst", "target_url": "http://localhost:9998/dst"},
    )
    assert dst_create.status_code == 201
    dst_id = dst_create.json()["id"]
    assert recorded[-1]["event_type"] == AuditEventType.DESTINATION_CREATED
    assert recorded[-1]["actor_ip"] is not None

    recorded.clear()
    dst_upd = await auth_client.put(
        f"/api/endpoints/{ep_id}/destinations/{dst_id}",
        json={"name": "Audit Dst Updated"},
    )
    assert dst_upd.status_code == 200
    assert recorded[-1]["event_type"] == AuditEventType.DESTINATION_UPDATED
    assert recorded[-1]["actor_ip"] is not None

    recorded.clear()
    dst_del = await auth_client.delete(f"/api/endpoints/{ep_id}/destinations/{dst_id}")
    assert dst_del.status_code == 204
    assert recorded[-1]["event_type"] == AuditEventType.DESTINATION_DELETED
    assert recorded[-1]["actor_ip"] is not None


def test_audit_redacts_proxy_and_credentials():
    """AUD-16: redact_sensitive_data masks proxy URLs and credentials."""
    cleaned = redact_sensitive_data(
        {
            "egress_proxy_url": "http://user:pass@proxy.internal:8080",
            "credential": "secret_cred",
            "safe": "visible",
        }
    )
    assert cleaned["egress_proxy_url"] == "[redacted]"
    assert cleaned["credential"] == "[redacted]"
    assert cleaned["safe"] == "visible"


@pytest.mark.asyncio
async def test_verified_email_gate_on_mutations_and_free_cold_storage(auth_client, auth_user, monkeypatch):
    """AUD-17: verified-email gate covers update/destination/replay; free plan forces archive_cold_storage=False."""
    # Create endpoint while gate is off and verify free-plan cold storage coercion
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Gate EP",
            "slug": "gate-ep",
            "target_url": "http://localhost:9999/wh",
            "archive_cold_storage": True,
        },
    )
    assert create_res.status_code == 201
    ep_id = create_res.json()["id"]
    assert create_res.json()["archive_cold_storage"] is False

    upd_cold = await auth_client.put(
        f"/api/endpoints/{ep_id}",
        json={"archive_cold_storage": True},
    )
    assert upd_cold.status_code == 200
    assert upd_cold.json()["archive_cold_storage"] is False

    # Seed destination and event
    dst_res = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Gate Dst", "target_url": "http://localhost:9998/dst"},
    )
    assert dst_res.status_code == 201
    dst_id = dst_res.json()["id"]

    async with TestSessionLocal() as db:
        evt = WebhookEvent(
            id="evt_gate_1",
            endpoint_id=ep_id,
            http_method="POST",
            headers={},
            raw_payload=b"{}",
            status=EventStatus.DEAD_LETTER,
        )
        db.add(evt)
        user_row = await db.get(User, auth_user.id)
        user_row.email_verified = False
        await db.commit()

    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", True)

    assert (await auth_client.put(f"/api/endpoints/{ep_id}", json={"name": "X"})).status_code == 403
    assert (
        await auth_client.post(
            f"/api/endpoints/{ep_id}/destinations",
            json={"name": "D2", "target_url": "http://localhost:9998/d2"},
        )
    ).status_code == 403
    assert (
        await auth_client.put(
            f"/api/endpoints/{ep_id}/destinations/{dst_id}",
            json={"name": "D1b"},
        )
    ).status_code == 403
    assert (await auth_client.post("/api/events/evt_gate_1/replay")).status_code == 403
    assert (await auth_client.post("/api/events/batch-replay", json={})).status_code == 403


@pytest.mark.asyncio
async def test_schema_validation_limits_and_null_rejection(auth_client):
    """AUD-18/32/35/38: PEM length, transform payload size, short signing_secret, disallowed headers, null fields."""
    oversized_pem = "A" * 65537
    # PEM too long on create endpoint
    res_pem = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "PEM EP",
            "slug": "pem-ep",
            "target_url": "http://localhost:9999/wh",
            "mtls_certificate_pem": oversized_pem,
        },
    )
    assert res_pem.status_code == 422

    # PEM too long on /api/mtls/validate
    res_mtls = await auth_client.post(
        "/api/mtls/validate",
        json={
            "certificate_pem": oversized_pem,
            "private_key_pem": "key",
        },
    )
    assert res_mtls.status_code == 422

    # Transform payload > 256 KB -> 422
    res_tf = await auth_client.post(
        "/api/transform/test",
        json={
            "payload": {"blob": "x" * 270000},
            "rules": [{"action": "set", "path": "a", "value": 1}],
        },
    )
    assert res_tf.status_code == 422

    # Short signing_secret on create -> 422
    res_short_sec = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Short Sec EP",
            "slug": "short-sec-ep",
            "target_url": "http://localhost:9999/wh",
            "signing_secret": "too_short",
        },
    )
    assert res_short_sec.status_code == 422

    # Disallowed proxy-authorization / proxy-authenticate headers -> 422
    for bad_hdr in ("Proxy-Authorization", "Proxy-Authenticate"):
        res_hdr = await auth_client.post(
            "/api/endpoints",
            json={
                "name": "Hdr EP",
                "slug": f"hdr-ep-{bad_hdr.lower()}",
                "target_url": "http://localhost:9999/wh",
                "custom_headers": {bad_hdr: "val"},
            },
        )
        assert res_hdr.status_code == 422

    # Create valid endpoint & destination, then reject explicit null for non-nullable fields
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={"name": "Null Test EP", "slug": "null-test-ep", "target_url": "http://localhost:9999/wh"},
    )
    assert ep_res.status_code == 201
    ep_id = ep_res.json()["id"]

    dst_res = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Null Test Dst", "target_url": "http://localhost:9998/dst"},
    )
    assert dst_res.status_code == 201
    dst_id = dst_res.json()["id"]

    assert (await auth_client.put(f"/api/endpoints/{ep_id}", json={"name": None})).status_code == 422
    assert (await auth_client.put(f"/api/endpoints/{ep_id}", json={"is_active": None})).status_code == 422
    assert (
        await auth_client.put(f"/api/endpoints/{ep_id}/destinations/{dst_id}", json={"target_url": None})
    ).status_code == 422


@pytest.mark.asyncio
async def test_circuit_flap_fields_and_event_detail_fanout_and_batch_replay_dedup(auth_client, auth_user, monkeypatch):
    """AUD-34 & AUD-35: circuit flap fields, event detail fanout + Cache-Control, batch replay excludes duplicates."""
    ep_res = await auth_client.post(
        "/api/endpoints",
        json={"name": "Circuit EP", "slug": "circuit-ep", "target_url": "http://localhost:9999/wh"},
    )
    assert ep_res.status_code == 201
    ep_id = ep_res.json()["id"]

    dst_res = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Fanout Dst", "target_url": "http://localhost:9998/dst"},
    )
    assert dst_res.status_code == 201
    dst_id = dst_res.json()["id"]

    async def fake_get_status(key: str):
        return {
            "state": "OPEN",
            "failure_count": 5,
            "failure_threshold": 5,
            "success_count": 0,
            "success_threshold": 2,
            "cooldown_remaining_sec": 12.5,
            "flap_count": 2,
            "is_flapping": True,
        }

    monkeypatch.setattr(circuit_breaker, "get_status", fake_get_status)
    cb_res = await auth_client.get(f"/api/endpoints/{ep_id}/circuit")
    assert cb_res.status_code == 200
    cb_data = cb_res.json()
    assert cb_data["primary_target"]["flap_count"] == 2
    assert cb_data["primary_target"]["is_flapping"] is True
    assert cb_data["destinations"][0]["flap_count"] == 2
    assert cb_data["destinations"][0]["is_flapping"] is True

    # Seed fan-out event and duplicate DLQ event
    async with TestSessionLocal() as db:
        root_evt = WebhookEvent(
            id="evt_root_fanout",
            endpoint_id=ep_id,
            http_method="POST",
            headers={},
            raw_payload=b'{"ok":true}',
            status=EventStatus.DEAD_LETTER,
            is_duplicate=False,
            created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        child_evt = WebhookEvent(
            id="evt_child_fanout",
            endpoint_id=ep_id,
            destination_id=dst_id,
            destination_name="Fanout Dst",
            parent_event_id="evt_root_fanout",
            http_method="POST",
            headers={},
            raw_payload=b'{"ok":true}',
            status=EventStatus.DELIVERED,
            is_duplicate=False,
        )
        dup_evt = WebhookEvent(
            id="evt_dup_dlq",
            endpoint_id=ep_id,
            http_method="POST",
            headers={},
            raw_payload=b"",
            status=EventStatus.DEAD_LETTER,
            is_duplicate=True,
            created_at=datetime.now(timezone.utc) - timedelta(minutes=2),
        )
        db.add_all([root_evt, child_evt, dup_evt])
        await db.commit()

    detail_res = await auth_client.get("/api/events/evt_child_fanout")
    assert detail_res.status_code == 200
    assert detail_res.headers.get("cache-control") == "no-store"
    detail_json = detail_res.json()
    assert detail_json["destination_id"] == dst_id
    assert detail_json["destination_name"] == "Fanout Dst"
    assert detail_json["parent_event_id"] == "evt_root_fanout"

    with patch("app.services.queue.BuiltinQueueBroker.enqueue_scheduled", new_callable=AsyncMock):
        batch_res = await auth_client.post(
            "/api/events/batch-replay",
            json={
                "endpoint_id": ep_id,
                "from_date": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                "to_date": datetime.now(timezone.utc).isoformat(),
            },
        )
    assert batch_res.status_code == 200
    assert batch_res.json()["replayed_count"] == 1

    async with TestSessionLocal() as db:
        dup_row = (await db.execute(select(WebhookEvent).where(WebhookEvent.id == "evt_dup_dlq"))).scalar_one()
        assert dup_row.status == EventStatus.DEAD_LETTER


@pytest.mark.asyncio
async def test_billing_webhook_rejects_malformed_envelopes_without_500(client, monkeypatch):
    """Fuzzed malformed Stripe event envelopes return 400/200 cleanly instead of 500."""
    _processed_stripe_events.clear()
    secret = "whsec_test_malformed_envelope_secret_123"
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", secret)

    cases = [
        ({"type": None}, 400),
        ({"type": "checkout.session.completed", "data": "bad"}, 400),
        ({"type": "checkout.session.completed", "data": {"object": "bad"}}, 400),
        ({"type": "checkout.session.completed", "data": None}, 200),
        ({"type": "checkout.session.completed", "data": {"object": None}}, 200),
        (
            {
                "id": "evt_bad_types",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "mode": "subscription",
                        "metadata": "not-a-dict",
                        "customer": {"nested": 1},
                    }
                },
            },
            200,
        ),
    ]
    for payload, expected_status in cases:
        raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        res = await client.post(
            "/api/billing/webhook",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "stripe-signature": _sign_stripe(raw_body, secret),
            },
        )
        assert res.status_code == expected_status, f"payload={payload!r} got {res.status_code}: {res.text}"
