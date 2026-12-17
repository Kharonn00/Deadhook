"""Regression tests for Round 4 Security Audit remediations (Data, API, Schema, Dedup,
Redaction, Audit, Limiter, Archival, Config, Metrics, Dockerfile & Backup Script).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import Settings, settings
from app.models import (
    Endpoint,
    EndpointDestination,
    EventStatus,
    PayloadSchemaField,
    User,
    WebhookEvent,
    utcnow,
)
from app.routers import api as api_router
from app.routers.api import replay_limiter
from app.schemas import DestinationUpdate, EndpointUpdate
from app.services import archival as archival_module
from app.services import audit as audit_module
from app.services import deduplication as dedup_module
from app.services.archival import export_events_to_jsonl, purge_endpoint_archives
from app.services.audit import AuditEventType, redact_sensitive_data
from app.services.circuit_breaker import circuit_breaker
from app.services.deduplication import (
    DeduplicationStore,
    DeduplicationUnavailableError,
    deduplication_store,
    extract_idempotency_key,
)
from app.services.latency_sla import latency_sla
from app.services.limiter import limiter
from app.services.mtls import mtls_manager
from app.services.redaction import (
    REDACTED,
    is_sensitive_key,
    redact_headers,
    redact_query_params,
    redact_url_query,
)
from app.services.schema_drift import analyze_event_schema
from app.services.transform import apply_transformations, parse_path
from app.services.tunnel import tunnel_manager
from scripts import backup_prod_db
from tests.conftest import TestSessionLocal


def _make_self_signed_pem() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    subject = issuer = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "r4-test.deadhook.local")]
    )
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("utf-8")
    return cert_pem, key_pem


# ---------------------------------------------------------------------------
# 1. H-4: Per-endpoint PayloadSchemaField cap & paginated /schema endpoint
# ---------------------------------------------------------------------------


def test_h4_config_defaults():
    cfg = Settings(_env_file=None, DEBUG=True)
    assert cfg.SCHEMA_DRIFT_MAX_TOTAL_FIELDS == 2000
    assert cfg.INGEST_MAX_DUPLICATE_STUBS_PER_DAY == 100


@pytest.mark.asyncio
async def test_h4_schema_drift_enforces_total_field_cap_and_updates_existing(
    auth_user, monkeypatch
):
    monkeypatch.setattr(settings, "SCHEMA_DRIFT_MAX_TOTAL_FIELDS", 5)

    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Schema Cap EP",
            slug="schema-cap-ep",
            target_url="https://example.com/hook",
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)

        # Baseline payload with 8 keys -> capped to 5 rows.
        evt1 = WebhookEvent(
            endpoint_id=ep.id,
            raw_payload=json.dumps({f"k{i}": i for i in range(8)}).encode("utf-8"),
            content_type="application/json",
            status=EventStatus.DELIVERED,
        )
        session.add(evt1)
        await session.commit()
        await analyze_event_schema(session, evt1)
        await session.commit()

        count1 = await session.scalar(
            select(func.count(PayloadSchemaField.field_path)).where(
                PayloadSchemaField.endpoint_id == ep.id
            )
        )
        assert count1 == 5

        # Subsequent payload has 1 tracked field (k0) with type change + 10 brand new keys.
        evt2 = WebhookEvent(
            endpoint_id=ep.id,
            raw_payload=json.dumps(
                {"k0": "now-a-string", **{f"extra_{i}": i for i in range(10)}}
            ).encode("utf-8"),
            content_type="application/json",
            status=EventStatus.DELIVERED,
        )
        session.add(evt2)
        await session.commit()
        drifts = await analyze_event_schema(session, evt2)
        await session.commit()

        count2 = await session.scalar(
            select(func.count(PayloadSchemaField.field_path)).where(
                PayloadSchemaField.endpoint_id == ep.id
            )
        )
        assert count2 == 5
        # Existing tracked field k0 was still updated cleanly.
        k0_row = await session.scalar(
            select(PayloadSchemaField).where(
                PayloadSchemaField.endpoint_id == ep.id,
                PayloadSchemaField.field_path == "k0",
            )
        )
        assert k0_row is not None
        assert k0_row.seen_count == 2
        assert "string" in k0_row.types
        assert any(d.change_type == "type_changed" and d.field_path == "k0" for d in drifts)


@pytest.mark.asyncio
async def test_h4_schema_endpoint_pagination(auth_user, auth_client):
    async with TestSessionLocal() as session:
        ep = Endpoint(
            user_id=auth_user.id,
            name="Paginated Schema EP",
            slug="paginated-schema-ep",
            target_url="https://example.com/hook",
        )
        session.add(ep)
        await session.commit()
        await session.refresh(ep)
        now = utcnow()
        for i in range(15):
            session.add(
                PayloadSchemaField(
                    endpoint_id=ep.id,
                    field_path=f"field_{i:02d}",
                    types="string",
                    is_baseline=True,
                    first_seen=now,
                    last_seen=now,
                    seen_count=1,
                    missing_streak=0,
                    is_active=True,
                )
            )
        await session.commit()
        ep_id = ep.id

    page1 = await auth_client.get(f"/api/endpoints/{ep_id}/schema?limit=5&offset=0")
    assert page1.status_code == 200
    body1 = page1.json()
    assert body1["field_count"] == 15
    assert body1["active_field_count"] == 15
    assert len(body1["fields"]) == 5
    assert [f["path"] for f in body1["fields"]] == [f"field_{i:02d}" for i in range(5)]

    page2 = await auth_client.get(f"/api/endpoints/{ep_id}/schema?limit=5&offset=5")
    assert page2.status_code == 200
    body2 = page2.json()
    assert body2["field_count"] == 15
    assert [f["path"] for f in body2["fields"]] == [f"field_{i:02d}" for i in range(5, 10)]

    too_big = await auth_client.get(f"/api/endpoints/{ep_id}/schema?limit=501")
    assert too_big.status_code == 422


# ---------------------------------------------------------------------------
# 2. M-6: Redaction coverage for auth/bearer/cookie/hmac
# ---------------------------------------------------------------------------


def test_m6_redaction_covers_auth_bearer_cookie_hmac_without_breaking_benign():
    headers = {
        "X-Auth": "secret1",
        "X-Bearer": "secret2",
        "X-Session-Cookie": "sid=abc",
        "X-Shopify-Hmac-Sha256": "hmacval",
        "X-Custom-Hmac": "hmacval2",
        "X-Authorization": "Basic xyz",
        "X-Sig": "sigval",
        "Content-Type": "application/json",
        "X-Author": "alice",
    }
    redacted_h = redact_headers(headers)
    for sensitive in (
        "X-Auth",
        "X-Bearer",
        "X-Session-Cookie",
        "X-Shopify-Hmac-Sha256",
        "X-Custom-Hmac",
        "X-Authorization",
        "X-Sig",
    ):
        assert redacted_h[sensitive] == REDACTED, f"{sensitive} should be redacted"
    assert redacted_h["Content-Type"] == "application/json"
    assert redacted_h["X-Author"] == "alice"

    params = redact_query_params(
        {
            "auth_code": "c123",
            "hmac": "h456",
            "bearer_id": "b789",
            "session_cookie": "ck",
            "author": "ariel",
            "page": "1",
        }
    )
    assert params["auth_code"] == REDACTED
    assert params["hmac"] == REDACTED
    assert params["bearer_id"] == REDACTED
    assert params["session_cookie"] == REDACTED
    assert params["author"] == "ariel"
    assert params["page"] == "1"
    assert is_sensitive_key("design") is False


# ---------------------------------------------------------------------------
# 3. M-11 & M-12: Redis dedup fail-closed & per-endpoint memory isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_m11_redis_dedup_fails_closed_outside_debug(monkeypatch):
    store = DeduplicationStore(max_entries=100)
    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "DEBUG", False)

    # Case 1: Redis client is None
    async def _none_client():
        return None

    monkeypatch.setattr(dedup_module, "_get_dedup_redis_client", _none_client)
    with pytest.raises(DeduplicationUnavailableError) as exc_info:
        await store.check_and_record("ep_1", "k1", 300, "evt_1")
    assert exc_info.value.status_code == 503
    assert isinstance(exc_info.value, RuntimeError)
    assert store._entries == {}

    # Case 2: Redis raises connection error
    class _BrokenRedis:
        async def set(self, *args, **kwargs):
            raise ConnectionError("redis down")

    async def _broken_client():
        return _BrokenRedis()

    monkeypatch.setattr(dedup_module, "_get_dedup_redis_client", _broken_client)
    with pytest.raises(DeduplicationUnavailableError) as exc_info2:
        await store.check_and_record("ep_1", "k2", 300, "evt_2")
    assert exc_info2.value.status_code == 503
    assert store._entries == {}


@pytest.mark.asyncio
async def test_m11_ingest_returns_503_when_redis_dedup_unavailable(
    auth_client, monkeypatch
):
    await deduplication_store.clear()
    create_res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Fail Closed Dedup",
            "slug": "fail-closed-dedup",
            "target_url": "https://example.com/hook",
            "deduplication_enabled": True,
            "deduplication_header": "X-Idempotency-Key",
        },
    )
    assert create_res.status_code == 201
    token = create_res.json()["secret_token"]

    monkeypatch.setattr(settings, "STATE_BACKEND", "redis")
    monkeypatch.setattr(settings, "DEBUG", False)
    # Bypass limiter/quota Redis checks so this specifically exercises dedup fail-closed
    from app.routers import ingest as ingest_module

    monkeypatch.setattr(
        ingest_module.ingest_ip_limiter,
        "acquire",
        AsyncMock(return_value=(True, 0.0)),
    )
    monkeypatch.setattr(
        ingest_module.limiter,
        "acquire",
        AsyncMock(return_value=(True, 0.0)),
    )
    from app.services.quota import QuotaResult

    monkeypatch.setattr(
        ingest_module.daily_quota,
        "consume",
        AsyncMock(
            return_value=QuotaResult(
                allowed=True,
                used=1,
                limit=1000,
                remaining=999,
                reset_at=utcnow(),
                retry_after_sec=0,
                day_key="2026-12-17",
                consumed=True,
            )
        ),
    )

    async def _none_client():
        return None

    monkeypatch.setattr(dedup_module, "_get_dedup_redis_client", _none_client)

    res = await auth_client.post(
        f"/wh/{token}",
        content=b'{"ok":true}',
        headers={"Content-Type": "application/json", "X-Idempotency-Key": "k-503"},
    )
    assert res.status_code == 503


@pytest.mark.asyncio
async def test_m12_memory_dedup_per_endpoint_cap_prevents_cross_tenant_eviction():
    store = DeduplicationStore(max_entries=120, max_entries_per_endpoint=30)

    # Victim tenant records a live key
    is_dup, _ = await store.check_and_record("ep_victim", "vital_key", 600, "evt_victim")
    assert is_dup is False

    # Attacker floods 200 unique keys on one endpoint (exceeding both per-endpoint and global cap)
    for i in range(200):
        await store.check_and_record("ep_attacker", f"atk_{i}", 600, f"evt_atk_{i}")

    assert len(store._endpoint_keys["ep_attacker"]) == 30
    # Victim's reservation MUST still be live and recognized as a duplicate!
    is_dup_again, orig = await store.check_and_record(
        "ep_victim", "vital_key", 600, "evt_victim_replay"
    )
    assert is_dup_again is True
    assert orig == "evt_victim"

    # Even if multiple attacker endpoints fill the global 120-entry cap, fair eviction
    # evicts from heavy endpoints rather than the victim's single entry.
    for ep_idx in range(6):
        for i in range(30):
            await store.check_and_record(
                f"ep_flood_{ep_idx}", f"k_{i}", 600, f"evt_f_{ep_idx}_{i}"
            )

    assert len(store._entries) <= 120
    is_dup_after_flood, orig2 = await store.check_and_record(
        "ep_victim", "vital_key", 600, "evt_victim_replay2"
    )
    assert is_dup_after_flood is True
    assert orig2 == "evt_victim"


# ---------------------------------------------------------------------------
# 4. M-13: Target URL query-string secret redaction in audit logs
# ---------------------------------------------------------------------------


def test_m13_audit_redact_sensitive_data_masks_url_query_params():
    cleaned = redact_sensitive_data(
        {
            "target_url": "https://hooks.example.com/in?api_key=supersecret&hmac=abc&ok=1",
            "url": "https://example.com/cb?token=tok123&page=2",
            "proxy_url": "http://user:pass@proxy.example.com:8080",
            "nested": {"webhook_url": "https://example.com/w?auth_code=xyz&env=prod"},
        }
    )
    assert "supersecret" not in cleaned["target_url"]
    assert "abc" not in cleaned["target_url"]
    assert "ok=1" in cleaned["target_url"]
    assert "tok123" not in cleaned["url"]
    assert "page=2" in cleaned["url"]
    assert cleaned["proxy_url"] == "[redacted]"
    assert "xyz" not in cleaned["nested"]["webhook_url"]
    assert "env=prod" in cleaned["nested"]["webhook_url"]


@pytest.mark.asyncio
async def test_m13_api_endpoint_and_destination_audit_redacts_target_url(
    auth_client, monkeypatch
):
    recorded = []
    orig_record = audit_module.record_audit_event

    def _capture(*args, **kwargs):
        rec = orig_record(*args, **kwargs)
        recorded.append(rec)
        return rec

    monkeypatch.setattr(api_router, "record_audit_event", _capture)

    secret_url = "https://example.com/hook?api_key=TOP_SECRET_1&ok=yes"
    res = await auth_client.post(
        "/api/endpoints",
        json={"name": "Audit URL EP", "slug": "audit-url-ep", "target_url": secret_url},
    )
    assert res.status_code == 201
    ep_id = res.json()["id"]
    ep_created = [r for r in recorded if r.event_type == AuditEventType.ENDPOINT_CREATED.value][-1]
    assert "TOP_SECRET_1" not in ep_created.details["target_url"]
    assert "ok=yes" in ep_created.details["target_url"]

    upd_url = "https://example.com/hook2?token=TOP_SECRET_2&mode=live"
    res_upd = await auth_client.put(f"/api/endpoints/{ep_id}", json={"target_url": upd_url})
    assert res_upd.status_code == 200
    ep_updated = [r for r in recorded if r.event_type == AuditEventType.ENDPOINT_UPDATED.value][-1]
    assert "TOP_SECRET_2" not in ep_updated.details["target_url"]
    assert "mode=live" in ep_updated.details["target_url"]

    dst_url = "https://example.com/dst?hmac=TOP_SECRET_3&v=1"
    res_dst = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Dst 1", "target_url": dst_url},
    )
    assert res_dst.status_code == 201
    dst_id = res_dst.json()["id"]
    dst_created = [r for r in recorded if r.event_type == AuditEventType.DESTINATION_CREATED.value][-1]
    assert "TOP_SECRET_3" not in dst_created.details["target_url"]

    dst_upd_url = "https://example.com/dst2?auth_code=TOP_SECRET_4&v=2"
    res_dst_upd = await auth_client.put(
        f"/api/endpoints/{ep_id}/destinations/{dst_id}",
        json={"target_url": dst_upd_url},
    )
    assert res_dst_upd.status_code == 200
    dst_updated = [r for r in recorded if r.event_type == AuditEventType.DESTINATION_UPDATED.value][-1]
    assert "TOP_SECRET_4" not in dst_updated.details["target_url"]


# ---------------------------------------------------------------------------
# 5. M-14 (dedup/transform) & I-1 (transform decode inside try)
# ---------------------------------------------------------------------------


def test_m14_and_i1_unicode_superscript_and_non_utf8_transform():
    # Unicode superscript \xb2 (²) must never raise ValueError in dedup or transform.
    payload = json.dumps({"items": [{"id": "a"}, {"id": "b"}]}).encode("utf-8")
    assert (
        extract_idempotency_key(
            "generic", {}, payload, json_path="items.\xb2.id"
        )
        is None
    )
    assert parse_path("items.\xb2.id") == ["items", "\xb2", "id"]
    assert parse_path("items[\xb2].id") == ["items[\xb2]", "id"]
    assert parse_path("items[0].id") == ["items", 0, "id"]

    # Non-UTF-8 binary payload must return gracefully instead of raising UnicodeDecodeError.
    raw_bin = b"\xff\xfe\x00\x80invalid-utf8"
    out_bytes, modified, err = apply_transformations(
        raw_bin, [{"action": "set", "path": "a", "value": 1}]
    )
    assert out_bytes == raw_bin
    assert modified is False
    assert err is not None


# ---------------------------------------------------------------------------
# 6. I-2: Distinct Redis prefixes on module-level TokenBucketLimiter instances
# ---------------------------------------------------------------------------


def test_i2_distinct_limiter_redis_prefixes():
    assert limiter._prefix == "limiter:endpoint"
    assert replay_limiter._prefix == "limiter:replay"
    assert limiter._redis_key("k") == "deadhook:limiter:endpoint:k"
    assert replay_limiter._redis_key("k") == "deadhook:limiter:replay:k"
    assert limiter._redis_key("k") != replay_limiter._redis_key("k")


# ---------------------------------------------------------------------------
# 7. L-7: _require_verified_email checks is_email_configured()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l7_require_verified_email_enforced_when_email_configured(
    auth_client, auth_user, monkeypatch
):
    async with TestSessionLocal() as session:
        user_row = await session.get(User, auth_user.id)
        user_row.email_verified = False
        await session.commit()

    # With EMAIL_PROVIDER=none and REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS=False -> allowed
    monkeypatch.setattr(settings, "REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS", False)
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "none")
    ok_res = await auth_client.post(
        "/api/endpoints",
        json={"name": "Allowed Unverified", "slug": "allowed-unv", "target_url": "https://example.com/a"},
    )
    assert ok_res.status_code == 201

    # When Resend email is configured -> blocked with 403 even if REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS=False
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test_key")
    monkeypatch.setattr(settings, "EMAIL_FROM", "DeadHook <no-reply@deadhook.dev>")
    blocked_res = await auth_client.post(
        "/api/endpoints",
        json={"name": "Blocked Unverified", "slug": "blocked-unv", "target_url": "https://example.com/b"},
    )
    assert blocked_res.status_code == 403


# ---------------------------------------------------------------------------
# 8. L-10: Archival filenames include endpoint_id & safe purge_endpoint_archives
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l10_archival_filename_uses_endpoint_id_and_purge_is_safe(tmp_path):
    evt_a = WebhookEvent(
        id="evt_a",
        endpoint_id="ep_tenant_a",
        http_method="POST",
        headers={},
        raw_payload=b"a",
        status=EventStatus.DELIVERED,
        attempts=[],
    )
    evt_b = WebhookEvent(
        id="evt_b",
        endpoint_id="ep_tenant_b",
        http_method="POST",
        headers={},
        raw_payload=b"b",
        status=EventStatus.DELIVERED,
        attempts=[],
    )

    path_a = await export_events_to_jsonl([evt_a], "shared-slug", str(tmp_path), endpoint_id="ep_tenant_a")
    path_b = await export_events_to_jsonl([evt_b], "shared-slug", str(tmp_path), endpoint_id="ep_tenant_b")

    assert "ep_tenant_a" in path_a.name
    assert "ep_tenant_b" in path_b.name
    assert path_a != path_b
    assert path_a.exists() and path_b.exists()

    # Legacy slug archive file + unrelated archive file
    legacy_a = tmp_path / "archive_shared-slug_2026-12-17.jsonl"
    legacy_a.write_text('{"legacy":true}\n', encoding="utf-8")
    outside_file = tmp_path.parent / "archive_ep_tenant_a_2026-12-17.jsonl"
    outside_file.write_text("keep", encoding="utf-8")
    try:
        removed = purge_endpoint_archives(
            "ep_tenant_a", slug="shared-slug", archive_dir_path=str(tmp_path)
        )
        assert removed == 2
        assert not path_a.exists()
        assert not legacy_a.exists()
        assert path_b.exists()
        assert outside_file.exists()

        # Traversal attempts must remove 0 files
        assert purge_endpoint_archives("../outside", slug="../outside", archive_dir_path=str(tmp_path)) == 0
        assert outside_file.exists()
    finally:
        outside_file.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 9. L-15: Reject empty target_url & clean tunnels/destination caches on delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l15_empty_target_url_rejected_and_delete_cleans_tunnels_and_dest_caches(
    auth_client, auth_user, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "RETENTION_ARCHIVE_DIR", str(tmp_path))

    with pytest.raises(ValidationError):
        EndpointUpdate(target_url="")
    with pytest.raises(ValidationError):
        EndpointUpdate(target_url="   ")
    with pytest.raises(ValidationError):
        DestinationUpdate(target_url="")

    create_res = await auth_client.post(
        "/api/endpoints",
        json={"name": "L15 EP", "slug": "l15-ep", "target_url": "https://example.com/hook"},
    )
    assert create_res.status_code == 201
    ep_id = create_res.json()["id"]

    empty_upd = await auth_client.put(f"/api/endpoints/{ep_id}", json={"target_url": ""})
    assert empty_upd.status_code == 422
    blank_upd = await auth_client.put(f"/api/endpoints/{ep_id}", json={"target_url": "   "})
    assert blank_upd.status_code == 422

    # Create a child destination and populate caches + tunnel + archive
    dst_res = await auth_client.post(
        f"/api/endpoints/{ep_id}/destinations",
        json={"name": "Child Dst", "target_url": "https://example.com/child"},
    )
    assert dst_res.status_code == 201
    dst_id = dst_res.json()["id"]

    # Register active tunnel for ep_id and another unrelated endpoint
    fake_ws = MagicMock()
    fake_ws.close = AsyncMock()
    other_ws = MagicMock()
    other_ws.close = AsyncMock()
    cid_deleted = await tunnel_manager.register_client(ep_id, fake_ws, mode="forward", user_id=auth_user.id)
    cid_other = await tunnel_manager.register_client("ep_other_keep", other_ws, mode="forward", user_id=auth_user.id)

    # Seed destination caches (mtls_manager, circuit_breaker, latency_sla)
    cert_pem, key_pem = _make_self_signed_pem()
    dst_key = f"dst_{dst_id}"
    mtls_manager.get_ssl_context(dst_key, cert_pem, key_pem)
    assert dst_key in mtls_manager._cache
    await circuit_breaker.record_result(dst_key, is_success=False, is_circuit_error=True)
    await latency_sla.record(dst_key, 123.0)

    # Seed archive file for ep_id
    ep_archive = tmp_path / f"archive_{ep_id}_2026-12-17.jsonl"
    ep_archive.write_text('{"x":1}\n', encoding="utf-8")

    try:
        del_res = await auth_client.delete(f"/api/endpoints/{ep_id}")
        assert del_res.status_code == 204

        # Tunnel on deleted endpoint closed & unregistered; other endpoint's tunnel untouched
        assert not tunnel_manager.has_active_forwarder(ep_id)
        fake_ws.close.assert_awaited_once()
        assert tunnel_manager.has_active_forwarder("ep_other_keep")
        other_ws.close.assert_not_awaited()

        # Child destination caches evicted
        assert dst_key not in mtls_manager._cache
        cb_status = await circuit_breaker.get_status(dst_key)
        assert cb_status["failure_count"] == 0
        sla_status = await latency_sla.get_status_async(dst_key)
        assert sla_status["samples"] == 0

        # Archive purged
        assert not ep_archive.exists()
    finally:
        await tunnel_manager.unregister_client("ep_other_keep", cid_other)
        await tunnel_manager.unregister_client(ep_id, cid_deleted)


# ---------------------------------------------------------------------------
# 10. L-20: Offload mTLS PEM validation via asyncio.to_thread & rate-limit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l20_mtls_validation_uses_to_thread_and_rate_limits(
    auth_client, auth_user, monkeypatch
):
    await limiter.clear()
    cert_pem, key_pem = _make_self_signed_pem()

    to_thread_calls = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(func.__name__)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(api_router.asyncio, "to_thread", _spy_to_thread)

    res = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "mTLS Threaded EP",
            "slug": "mtls-threaded-ep",
            "target_url": "https://example.com/mtls",
            "mtls_enabled": True,
            "mtls_certificate_pem": cert_pem,
            "mtls_private_key": key_pem,
        },
    )
    assert res.status_code == 201
    assert "validate_mtls_credentials" in to_thread_calls
    ep_id = res.json()["id"]

    # Exhaust burst (10 total including the create above) -> 11th mTLS mutation hits 429
    statuses = []
    for _ in range(11):
        r = await auth_client.put(
            f"/api/endpoints/{ep_id}",
            json={"mtls_enabled": True},
        )
        statuses.append(r.status_code)
    assert 429 in statuses


# ---------------------------------------------------------------------------
# 11. L-21: Production BASE_URL requires https:// and non-loopback host
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_base_url",
    [
        "http://localhost:8000",
        "http://deadhook.dev",
        "https://localhost",
        "https://localhost:8443",
        "https://127.0.0.1",
        "https://[::1]",
        "https://0.0.0.0",
    ],
)
def test_l21_production_rejects_non_https_or_loopback_base_url(bad_base_url):
    with pytest.raises(ValueError, match="BASE_URL"):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DEBUG=False,
            DATABASE_URL="postgresql+asyncpg://u:p@db.example.com:5432/deadhook",
            SECRET_KEY="s" * 40,
            PAYLOAD_ENCRYPTION_KEY="k" * 40,
            METRICS_SECRET_TOKEN="metrics-token-123",
            ALLOWED_HOSTS=["deadhook.dev"],
            BASE_URL=bad_base_url,
            WEB_CONCURRENCY=1,
        )


def test_l21_production_accepts_https_public_base_url():
    cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        DEBUG=False,
        DATABASE_URL="postgresql+asyncpg://u:p@db.example.com:5432/deadhook",
        SECRET_KEY="s" * 40,
        PAYLOAD_ENCRYPTION_KEY="k" * 40,
        METRICS_SECRET_TOKEN="metrics-token-123",
        ALLOWED_HOSTS=["deadhook.dev"],
        BASE_URL="https://deadhook.dev",
        WEB_CONCURRENCY=1,
    )
    assert cfg.BASE_URL == "https://deadhook.dev"


# ---------------------------------------------------------------------------
# 12. L-22: Dockerfile passes --no-proxy-headers to uvicorn
# ---------------------------------------------------------------------------


def test_l22_dockerfile_sets_no_proxy_headers():
    dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
    content = dockerfile.read_text(encoding="utf-8")
    assert "--no-proxy-headers" in content


# ---------------------------------------------------------------------------
# 13. L-23: /metrics headers & backup_prod_db.py atomic modes + --keep >= 1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_l23_metrics_response_has_no_store_and_noindex(client, monkeypatch):
    monkeypatch.setattr(settings, "METRICS_ENABLED", True)
    monkeypatch.setattr(settings, "METRICS_SECRET_TOKEN", "r4_metrics_tok_12345")

    res_plain = await client.get(
        "/metrics",
        headers={
            "Authorization": "Bearer r4_metrics_tok_12345",
            "Accept-Encoding": "identity",
        },
    )
    assert res_plain.status_code == 200
    assert res_plain.headers.get("cache-control") == "no-store"
    assert res_plain.headers.get("x-robots-tag") == "noindex"

    res_gzip = await client.get(
        "/metrics",
        headers={
            "Authorization": "Bearer r4_metrics_tok_12345",
            "Accept-Encoding": "gzip",
        },
    )
    assert res_gzip.status_code == 200
    assert res_gzip.headers.get("cache-control") == "no-store"
    assert res_gzip.headers.get("x-robots-tag") == "noindex"


@pytest.mark.asyncio
async def test_l23_backup_script_rejects_keep_zero_and_uses_atomic_open(
    tmp_path, monkeypatch
):
    dsn_file = tmp_path / "dsn.txt"
    dsn_file.write_text("postgresql://u:p@db.example.com:5432/dh?sslmode=verify-full", encoding="utf-8")
    out_dir = tmp_path / "backups"

    # keep < 1 must be refused before connecting
    rc = await backup_prod_db.run_backup(dsn_file, out_dir, keep=0)
    assert rc == 2
    with pytest.raises(ValueError, match="keep"):
        backup_prod_db._prune_old_backups(out_dir, 0)

    # Full dry mock run verifying atomic os.open with O_WRONLY|O_CREAT|O_EXCL and 0o600
    open_calls = []
    real_os_open = os.open

    def _spy_os_open(path, flags, mode=0o777):
        open_calls.append((str(path), flags, mode))
        return real_os_open(path, flags, mode)

    class _FakeTxn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeConn:
        def transaction(self, **kwargs):
            return _FakeTxn()

        async def fetch(self, query, *args):
            if "pg_class" in query:
                return [{"name": "users", "is_partition": False}]
            if "pg_constraint" in query:
                return []
            if "information_schema.columns" in query:
                return [{"column_name": "id"}]
            return []

        async def fetchval(self, query, *args):
            if "alembic_version" in query:
                return "0020_test"
            return 1

        async def copy_from_query(self, query, *, output, format="text"):
            output.write(b"usr_1\n")

        async def close(self):
            return None

    async def _fake_connect(*args, **kwargs):
        return _FakeConn()

    monkeypatch.setattr(backup_prod_db.asyncpg, "connect", _fake_connect)
    monkeypatch.setattr(backup_prod_db.os, "open", _spy_os_open)

    rc_ok = await backup_prod_db.run_backup(dsn_file, out_dir, keep=2)
    assert rc_ok == 0

    copy_calls = [c for c in open_calls if c[0].endswith("users.copy")]
    manifest_calls = [c for c in open_calls if c[0].endswith("manifest.json")]
    assert len(copy_calls) == 1
    assert len(manifest_calls) == 1
    for _, flags, mode in copy_calls + manifest_calls:
        assert flags & os.O_WRONLY
        assert flags & os.O_CREAT
        assert flags & os.O_EXCL
        assert mode == 0o600
