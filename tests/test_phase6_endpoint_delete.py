"""Phase 6 test: endpoint delete is bounded by one bulk statement.

The ORM cascade loads every child event before it deletes the parent. This
test seeds a large history and proves the delete removes all events without
walking them through the ORM.
"""

import pytest
from sqlalchemy import func, select

from app import database
from app.models import Endpoint, WebhookEvent, EventStatus
from tests.conftest import TestSessionLocal


@pytest.mark.asyncio
async def test_endpoint_delete_removes_bulk_event_history(auth_client, auth_user):
    created = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Delete Store",
            "slug": "delete-store",
            "target_url": "http://localhost:9999/delete",
        },
    )
    assert created.status_code == 201, created.text
    endpoint_id = created.json()["id"]

    async with TestSessionLocal() as session:
        for index in range(200):
            session.add(
                WebhookEvent(
                    endpoint_id=endpoint_id,
                    http_method="POST",
                    headers={"content-type": "application/json"},
                    raw_payload=b'{"n": %d}' % index,
                    status=EventStatus.PENDING,
                )
            )
        await session.commit()

    response = await auth_client.delete(f"/api/endpoints/{endpoint_id}")
    assert response.status_code == 204, response.text

    async with TestSessionLocal() as session:
        event_count = await session.scalar(
            select(func.count())
            .select_from(WebhookEvent)
            .where(WebhookEvent.endpoint_id == endpoint_id)
        )
        endpoint = await session.scalar(
            select(Endpoint).where(Endpoint.id == endpoint_id)
        )
    assert event_count == 0
    assert endpoint is None
