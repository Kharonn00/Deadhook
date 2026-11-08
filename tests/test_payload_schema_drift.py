"""Payload schema drift detection tests.

The worker captures AsyncSessionLocal at import. The autouse fixture rebinds
that module attribute to the test session factory; otherwise the worker writes
to the developer database.
"""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import (
    Endpoint,
    EventStatus,
    PayloadSchemaDrift,
    PayloadSchemaField,
    User,
    WebhookEvent,
    utcnow,
)
from app.services.archival import prune_payload_schema
from app.services.schema_drift import analyze_event_schema
from app.services.worker import RetryWorker
from tests.conftest import TestSessionLocal

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _schema_worker(monkeypatch):
    """Point the worker at the test database and enable the schema loop."""
    import app.services.worker as worker_module

    monkeypatch.setattr(worker_module, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(settings, "SCHEMA_DRIFT_ENABLED", True)


async def _create_endpoint(
    slug: str = "schema-ep", user_id: str | None = None
) -> str:
    async with TestSessionLocal() as session:
        endpoint = Endpoint(
            user_id=user_id,
            name="Schema EP",
            slug=slug,
            target_url="https://example.test/hook",
        )
        session.add(endpoint)
        await session.commit()
        await session.refresh(endpoint)
        return endpoint.id


async def _create_event(
    endpoint_id: str,
    payload,
    *,
    content_type: str = "application/json",
    created_at=None,
    parent_event_id: str | None = None,
    is_duplicate: bool = False,
) -> tuple[str, object]:
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    else:
        raw = json.dumps(payload).encode("utf-8")

    async with TestSessionLocal() as session:
        event = WebhookEvent(
            endpoint_id=endpoint_id,
            http_method="POST",
            raw_payload=raw,
            content_type=content_type,
            status=EventStatus.DELIVERED,
            parent_event_id=parent_event_id,
            is_duplicate=is_duplicate,
            created_at=created_at or utcnow(),
        )
        session.add(event)
        await session.commit()
        await session.refresh(event)
        return event.id, event.created_at


async def _analyze(event_id: str) -> list[tuple[str, str]]:
    async with TestSessionLocal() as session:
        event = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == event_id)
        )
        assert event is not None
        drifts = await analyze_event_schema(session, event)
        await session.commit()
        return [(d.change_type, d.field_path) for d in drifts]


async def _fields(endpoint_id: str) -> list[PayloadSchemaField]:
    async with TestSessionLocal() as session:
        result = await session.execute(
            select(PayloadSchemaField)
            .where(PayloadSchemaField.endpoint_id == endpoint_id)
            .order_by(PayloadSchemaField.field_path.asc())
        )
        return list(result.scalars().all())


async def _field(endpoint_id: str, path: str) -> PayloadSchemaField | None:
    async with TestSessionLocal() as session:
        return await session.scalar(
            select(PayloadSchemaField).where(
                PayloadSchemaField.endpoint_id == endpoint_id,
                PayloadSchemaField.field_path == path,
            )
        )


async def _drifts(endpoint_id: str) -> list[PayloadSchemaDrift]:
    async with TestSessionLocal() as session:
        result = await session.execute(
            select(PayloadSchemaDrift)
            .where(PayloadSchemaDrift.endpoint_id == endpoint_id)
            .order_by(PayloadSchemaDrift.detected_at.asc())
        )
        return list(result.scalars().all())


async def _event_row(event_id: str) -> WebhookEvent | None:
    async with TestSessionLocal() as session:
        return await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == event_id)
        )


async def test_baseline_writes_fields_and_no_drift():
    endpoint_id = await _create_endpoint()
    event_id, _ = await _create_event(endpoint_id, {"id": 1, "name": "A"})

    assert await _analyze(event_id) == []

    fields = await _fields(endpoint_id)
    assert {f.field_path for f in fields} == {"id", "name"}
    assert all(f.is_baseline for f in fields)
    assert all(f.seen_count == 1 for f in fields)


async def test_new_field_alerts_on_second_observation():
    endpoint_id = await _create_endpoint()
    base = utcnow()

    event1, _ = await _create_event(endpoint_id, {"id": 1}, created_at=base)
    assert await _analyze(event1) == []

    event2, _ = await _create_event(
        endpoint_id,
        {"id": 2, "new_field": "x"},
        created_at=base + timedelta(seconds=1),
    )
    assert await _analyze(event2) == []

    new_field = await _field(endpoint_id, "new_field")
    assert new_field is not None
    assert new_field.seen_count == 1
    assert new_field.is_baseline is False

    event3, _ = await _create_event(
        endpoint_id,
        {"id": 3, "new_field": "y"},
        created_at=base + timedelta(seconds=2),
    )
    assert await _analyze(event3) == [("field_added", "new_field")]


async def test_add_threshold_one_alerts_on_first_observation(monkeypatch):
    monkeypatch.setattr(settings, "SCHEMA_DRIFT_ADD_THRESHOLD", 1)

    endpoint_id = await _create_endpoint()
    base = utcnow()

    event1, _ = await _create_event(endpoint_id, {"id": 1}, created_at=base)
    assert await _analyze(event1) == []

    event2, _ = await _create_event(
        endpoint_id,
        {"id": 2, "new_field": "x"},
        created_at=base + timedelta(seconds=1),
    )
    assert await _analyze(event2) == [("field_added", "new_field")]


async def test_add_alert_does_not_repeat():
    endpoint_id = await _create_endpoint()
    base = utcnow()

    for index, payload in enumerate(
        [{"id": 1}, {"id": 2, "new_field": "x"}, {"id": 3, "new_field": "y"}]
    ):
        event_id, _ = await _create_event(
            endpoint_id, payload, created_at=base + timedelta(seconds=index)
        )
        await _analyze(event_id)

    event4, _ = await _create_event(
        endpoint_id,
        {"id": 4, "new_field": "z"},
        created_at=base + timedelta(seconds=3),
    )
    assert await _analyze(event4) == []


async def test_field_removed_after_threshold():
    endpoint_id = await _create_endpoint()
    base = utcnow()

    event1, _ = await _create_event(
        endpoint_id, {"id": 1, "legacy": "a"}, created_at=base
    )
    await _analyze(event1)

    for index in range(2):
        event_id, _ = await _create_event(
            endpoint_id,
            {"id": 2 + index, "legacy": "b"},
            created_at=base + timedelta(seconds=1 + index),
        )
        await _analyze(event_id)

    observed: list[tuple[str, str]] = []
    for index in range(5):
        event_id, _ = await _create_event(
            endpoint_id,
            {"id": 10 + index},
            created_at=base + timedelta(seconds=10 + index),
        )
        observed.extend(await _analyze(event_id))

    assert observed == [("field_removed", "legacy")]
    legacy = await _field(endpoint_id, "legacy")
    assert legacy is not None
    assert legacy.is_active is False


async def test_low_seen_field_deactivates_without_alert():
    endpoint_id = await _create_endpoint()
    base = utcnow()

    event1, _ = await _create_event(
        endpoint_id, {"id": 1, "optional": "x"}, created_at=base
    )
    await _analyze(event1)

    observed: list[tuple[str, str]] = []
    for index in range(5):
        event_id, _ = await _create_event(
            endpoint_id,
            {"id": 2 + index},
            created_at=base + timedelta(seconds=1 + index),
        )
        observed.extend(await _analyze(event_id))

    assert observed == []
    optional = await _field(endpoint_id, "optional")
    assert optional is not None
    assert optional.is_active is False


async def test_field_readded_after_removal():
    endpoint_id = await _create_endpoint()
    base = utcnow()

    event1, _ = await _create_event(
        endpoint_id, {"id": 1, "legacy": "a"}, created_at=base
    )
    await _analyze(event1)

    for index in range(2):
        event_id, _ = await _create_event(
            endpoint_id,
            {"id": 2 + index, "legacy": "b"},
            created_at=base + timedelta(seconds=1 + index),
        )
        await _analyze(event_id)

    for index in range(5):
        event_id, _ = await _create_event(
            endpoint_id,
            {"id": 10 + index},
            created_at=base + timedelta(seconds=10 + index),
        )
        await _analyze(event_id)

    event_id, _ = await _create_event(
        endpoint_id,
        {"id": 20, "legacy": "c"},
        created_at=base + timedelta(seconds=20),
    )
    assert await _analyze(event_id) == [("field_readded", "legacy")]

    legacy = await _field(endpoint_id, "legacy")
    assert legacy is not None
    assert legacy.is_active is True


async def test_type_change_alerts_once():
    endpoint_id = await _create_endpoint()
    base = utcnow()

    event1, _ = await _create_event(
        endpoint_id, {"amount": "10"}, created_at=base
    )
    await _analyze(event1)

    event2, _ = await _create_event(
        endpoint_id, {"amount": 10}, created_at=base + timedelta(seconds=1)
    )
    assert await _analyze(event2) == [("type_changed", "amount")]

    event3, _ = await _create_event(
        endpoint_id, {"amount": 20}, created_at=base + timedelta(seconds=2)
    )
    assert await _analyze(event3) == []

    event4, _ = await _create_event(
        endpoint_id, {"amount": "30"}, created_at=base + timedelta(seconds=3)
    )
    assert await _analyze(event4) == []

    amount = await _field(endpoint_id, "amount")
    assert amount is not None
    assert set(amount.types.split(",")) == {"integer", "string"}


async def test_cooldown_suppresses_type_change_alert_but_updates_types():
    endpoint_id = await _create_endpoint()
    base = utcnow()

    event1, _ = await _create_event(
        endpoint_id, {"amount": "10"}, created_at=base
    )
    await _analyze(event1)

    event2, _ = await _create_event(
        endpoint_id, {"amount": 10}, created_at=base + timedelta(seconds=1)
    )
    assert await _analyze(event2) == [("type_changed", "amount")]

    event3, _ = await _create_event(
        endpoint_id, {"amount": True}, created_at=base + timedelta(seconds=2)
    )
    assert await _analyze(event3) == []

    amount = await _field(endpoint_id, "amount")
    assert amount is not None
    assert set(amount.types.split(",")) == {"boolean", "integer", "string"}
    assert len(await _drifts(endpoint_id)) == 1


async def test_analyze_event_does_not_commit():
    endpoint_id = await _create_endpoint()
    event_id, _ = await _create_event(endpoint_id, {"a": 1})

    async with TestSessionLocal() as session:
        event = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == event_id)
        )
        assert event is not None
        assert await analyze_event_schema(session, event) == []
        await session.rollback()

    assert await _fields(endpoint_id) == []


async def test_claim_is_exclusive():
    endpoint_id = await _create_endpoint()
    event_id, created_at = await _create_event(endpoint_id, {"a": 1})

    worker = RetryWorker()
    await worker._process_schema_event(event_id, created_at)
    await worker._process_schema_event(event_id, created_at)

    field = await _field(endpoint_id, "a")
    assert field is not None
    assert field.seen_count == 1

    event = await _event_row(event_id)
    assert event is not None
    assert event.schema_analyzed_at is not None


async def test_unsupported_content_type_marks_analyzed_in_worker():
    endpoint_id = await _create_endpoint()
    event_id, _ = await _create_event(
        endpoint_id, b"plain text", content_type="text/plain"
    )

    await RetryWorker()._process_schema_batch()

    event = await _event_row(event_id)
    assert event is not None
    assert event.schema_analyzed_at is not None
    assert await _fields(endpoint_id) == []
    assert await _drifts(endpoint_id) == []


async def test_lookback_excludes_old_events():
    endpoint_id = await _create_endpoint()
    old = utcnow() - timedelta(days=settings.SCHEMA_DRIFT_LOOKBACK_DAYS + 1)
    event_id, _ = await _create_event(endpoint_id, {"old": 1}, created_at=old)

    await RetryWorker()._process_schema_batch()

    event = await _event_row(event_id)
    assert event is not None
    assert event.schema_analyzed_at is None
    assert await _fields(endpoint_id) == []


async def test_child_and_duplicate_events_are_skipped():
    endpoint_id = await _create_endpoint()
    base = utcnow() - timedelta(seconds=10)

    root_id, _ = await _create_event(
        endpoint_id, {"root": 1}, created_at=base
    )
    child_id, _ = await _create_event(
        endpoint_id,
        {"child": 2},
        created_at=base + timedelta(seconds=1),
        parent_event_id=root_id,
    )
    duplicate_id, _ = await _create_event(
        endpoint_id,
        {"duplicate": 3},
        created_at=base + timedelta(seconds=2),
        is_duplicate=True,
    )

    await RetryWorker()._process_schema_batch()

    root = await _event_row(root_id)
    child = await _event_row(child_id)
    duplicate = await _event_row(duplicate_id)
    assert root is not None and root.schema_analyzed_at is not None
    assert child is not None and child.schema_analyzed_at is None
    assert duplicate is not None and duplicate.schema_analyzed_at is None

    paths = {f.field_path for f in await _fields(endpoint_id)}
    assert paths == {"root"}


async def test_worker_alert_and_notified_at(monkeypatch):
    endpoint_id = await _create_endpoint()
    base = utcnow() - timedelta(seconds=20)

    for index, payload in enumerate(
        [{"id": 1}, {"id": 2, "new_field": "a"}, {"id": 3, "new_field": "b"}]
    ):
        await _create_event(
            endpoint_id, payload, created_at=base + timedelta(seconds=index)
        )

    calls: list[tuple[str, str, list[dict]]] = []

    async def fake_alert(endpoint_name: str, endpoint_id_arg: str, drifts: list[dict]) -> bool:
        calls.append((endpoint_name, endpoint_id_arg, drifts))
        return True

    import app.services.worker as worker_module

    monkeypatch.setattr(worker_module, "send_schema_drift_alert", fake_alert)

    await RetryWorker()._process_schema_batch()

    assert len(calls) == 1
    assert calls[0][1] == endpoint_id
    assert calls[0][2][0]["change_type"] == "field_added"
    assert calls[0][2][0]["field_path"] == "new_field"

    drifts = await _drifts(endpoint_id)
    assert len(drifts) == 1
    assert drifts[0].notified_at is not None


async def test_schema_api_returns_fields(auth_user, auth_client):
    endpoint_id = await _create_endpoint(slug="api-schema", user_id=auth_user.id)
    event_id, _ = await _create_event(endpoint_id, {"id": 1, "name": "A"})
    await _analyze(event_id)

    response = await auth_client.get(f"/api/endpoints/{endpoint_id}/schema")
    assert response.status_code == 200
    body = response.json()
    assert body["field_count"] == 2
    assert body["active_field_count"] == 2
    paths = {field["path"] for field in body["fields"]}
    assert paths == {"id", "name"}
    id_field = next(field for field in body["fields"] if field["path"] == "id")
    assert id_field["types"] == ["integer"]
    assert response.headers["cache-control"] == "no-store"


async def test_schema_api_drifts_filter(auth_user, auth_client):
    endpoint_id = await _create_endpoint(slug="api-drifts", user_id=auth_user.id)
    now = utcnow()

    async with TestSessionLocal() as session:
        session.add_all(
            [
                PayloadSchemaDrift(
                    id="drf_added",
                    endpoint_id=endpoint_id,
                    event_id="evt_one",
                    change_type="field_added",
                    field_path="new_field",
                    previous_types=None,
                    current_types="string",
                    detected_at=now,
                ),
                PayloadSchemaDrift(
                    id="drf_type",
                    endpoint_id=endpoint_id,
                    event_id="evt_two",
                    change_type="type_changed",
                    field_path="amount",
                    previous_types="string",
                    current_types="integer",
                    detected_at=now,
                ),
            ]
        )
        await session.commit()

    response = await auth_client.get(
        f"/api/endpoints/{endpoint_id}/schema/drifts"
    )
    assert response.status_code == 200
    assert len(response.json()) == 2

    filtered = await auth_client.get(
        f"/api/endpoints/{endpoint_id}/schema/drifts?change_type=field_added"
    )
    assert filtered.status_code == 200
    assert [row["change_type"] for row in filtered.json()] == ["field_added"]

    unknown = await auth_client.get(
        f"/api/endpoints/{endpoint_id}/schema/drifts?change_type=bogus"
    )
    assert unknown.status_code == 400


async def test_schema_reset_deletes_fields_keeps_drifts(auth_user, auth_client):
    endpoint_id = await _create_endpoint(slug="api-reset", user_id=auth_user.id)
    event_id, _ = await _create_event(endpoint_id, {"id": 1, "name": "A"})
    await _analyze(event_id)

    async with TestSessionLocal() as session:
        session.add(
            PayloadSchemaDrift(
                id="drf_keep",
                endpoint_id=endpoint_id,
                event_id=event_id,
                change_type="field_added",
                field_path="name",
                previous_types=None,
                current_types="string",
                detected_at=utcnow(),
            )
        )
        await session.commit()

    response = await auth_client.post(
        f"/api/endpoints/{endpoint_id}/schema/reset"
    )
    assert response.status_code == 200
    assert response.json()["deleted_fields"] == 2

    assert await _fields(endpoint_id) == []
    assert len(await _drifts(endpoint_id)) == 1


async def test_schema_api_tenant_isolation(auth_user, auth_client):
    async with TestSessionLocal() as session:
        other = User(
            id="usr_other",
            email="other@example.com",
            hashed_password=None,
            plan="free",
            is_active=True,
            session_version=1,
        )
        session.add(other)
        await session.commit()

    endpoint_id = await _create_endpoint(slug="other-schema", user_id="usr_other")

    response = await auth_client.get(f"/api/endpoints/{endpoint_id}/schema")
    assert response.status_code == 404

    response = await auth_client.get(
        f"/api/endpoints/{endpoint_id}/schema/drifts"
    )
    assert response.status_code == 404

    response = await auth_client.post(
        f"/api/endpoints/{endpoint_id}/schema/reset"
    )
    assert response.status_code == 404


async def test_endpoint_delete_removes_schema_rows(auth_user, auth_client):
    endpoint_id = await _create_endpoint(slug="api-delete", user_id=auth_user.id)
    event_id, _ = await _create_event(endpoint_id, {"id": 1})
    await _analyze(event_id)

    async with TestSessionLocal() as session:
        session.add(
            PayloadSchemaDrift(
                id="drf_delete",
                endpoint_id=endpoint_id,
                event_id=event_id,
                change_type="field_added",
                field_path="id",
                previous_types=None,
                current_types="integer",
                detected_at=utcnow(),
            )
        )
        await session.commit()

    response = await auth_client.delete(f"/api/endpoints/{endpoint_id}")
    assert response.status_code == 204

    assert await _fields(endpoint_id) == []
    assert await _drifts(endpoint_id) == []


async def test_prune_payload_schema():
    endpoint_id = await _create_endpoint(slug="api-prune")
    now = utcnow()
    old = now - timedelta(days=91)
    recent = now - timedelta(days=1)

    async with TestSessionLocal() as session:
        session.add_all(
            [
                PayloadSchemaDrift(
                    id="drf_old",
                    endpoint_id=endpoint_id,
                    event_id="evt_old",
                    change_type="field_removed",
                    field_path="old_field",
                    previous_types="string",
                    current_types=None,
                    detected_at=old,
                ),
                PayloadSchemaDrift(
                    id="drf_recent",
                    endpoint_id=endpoint_id,
                    event_id="evt_recent",
                    change_type="field_added",
                    field_path="new_field",
                    previous_types=None,
                    current_types="string",
                    detected_at=recent,
                ),
                PayloadSchemaField(
                    endpoint_id=endpoint_id,
                    field_path="old_inactive",
                    types="string",
                    is_baseline=False,
                    first_seen=old,
                    last_seen=old,
                    seen_count=1,
                    missing_streak=5,
                    is_active=False,
                ),
                PayloadSchemaField(
                    endpoint_id=endpoint_id,
                    field_path="old_active",
                    types="string",
                    is_baseline=True,
                    first_seen=old,
                    last_seen=old,
                    seen_count=3,
                    missing_streak=0,
                    is_active=True,
                ),
            ]
        )
        await session.commit()

    async with TestSessionLocal() as session:
        deleted = await prune_payload_schema(session, now=now)
    assert deleted == (1, 1)

    remaining_fields = {field.field_path for field in await _fields(endpoint_id)}
    assert remaining_fields == {"old_active"}
    remaining_drifts = {drift.id for drift in await _drifts(endpoint_id)}
    assert remaining_drifts == {"drf_recent"}
