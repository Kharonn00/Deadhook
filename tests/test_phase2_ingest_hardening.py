"""Phase 2 ingest tests: identifier disjointness and query-param redaction.

The ingest path accepts a token or a slug in the same segment. These tests
prove that a new slug cannot equal an existing token, that legacy collisions
do not return 500, and that sensitive query parameters are masked at every
read surface while storage keeps the original value for delivery.
"""

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.models import Endpoint, WebhookEvent, EventStatus, utcnow
from app.services.archival import export_events_to_jsonl
from app.services.redaction import redact_query_params
from tests.conftest import TestSessionLocal


async def _create_endpoint(auth_client, name: str, slug: str) -> Endpoint:
    response = await auth_client.post(
        "/api/endpoints",
        json={
            "name": name,
            "slug": slug,
            "target_url": f"http://localhost:9999/{slug}",
        },
    )
    assert response.status_code == 201, response.text
    async with TestSessionLocal() as session:
        return await session.scalar(select(Endpoint).where(Endpoint.slug == slug))


def test_redaction_masks_credential_keys_and_keeps_ordinary_keys():
    result = redact_query_params(
        {
            "password": "pw",
            "access_token": "at",
            "client_secret": "cs",
            "author": "ariel",
            "page": "2",
            "key": "k",
        }
    )
    assert result["password"] == "[redacted]"
    assert result["access_token"] == "[redacted]"
    assert result["client_secret"] == "[redacted]"
    assert result["key"] == "[redacted]"
    assert result["author"] == "ariel"
    assert result["page"] == "2"


@pytest.mark.asyncio
async def test_create_endpoint_rejects_slug_equal_to_existing_token(auth_client, auth_user):
    first = await _create_endpoint(auth_client, "Phase2 A", "phase2-a")
    second = await auth_client.post(
        "/api/endpoints",
        json={
            "name": "Phase2 B",
            "slug": first.secret_token,
            "target_url": "http://localhost:9999/phase2-b",
        },
    )
    assert second.status_code == 400
    assert "ingest token" in second.json()["detail"]


@pytest.mark.asyncio
async def test_legacy_slug_token_collision_does_not_return_500(client, auth_user):
    token = "collisiontoken0123456789abcdef01"
    async with TestSessionLocal() as session:
        older = Endpoint(
            id="ep_collision_older",
            user_id=auth_user.id,
            name="Older",
            slug="older-endpoint",
            target_url="http://localhost:9999/old",
            secret_token=token,
            created_at=utcnow() - timedelta(minutes=5),
        )
        newer = Endpoint(
            id="ep_collision_newer",
            user_id=auth_user.id,
            name="Newer",
            slug=token,
            target_url="http://localhost:9999/new",
            secret_token="differenttoken0123456789abcdef02",
            created_at=utcnow(),
        )
        session.add_all([older, newer])
        await session.commit()

    response = await client.post(
        f"/wh/{token}",
        content=b'{"collision": true}',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 202, response.text

    async with TestSessionLocal() as session:
        event = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == response.json()["event_id"])
        )
        assert event.endpoint_id == older.id


@pytest.mark.asyncio
async def test_event_detail_redacts_sensitive_query_params(client, auth_client, auth_user):
    endpoint = await _create_endpoint(auth_client, "Phase2 Redact", "phase2-redact")
    ingest = await client.post(
        f"/wh/{endpoint.secret_token}?password=SUPER_SECRET_PW&client_secret=abc&page=2",
        content=b"{}",
        headers={"content-type": "application/json"},
    )
    assert ingest.status_code == 202, ingest.text

    detail = await auth_client.get(f"/api/events/{ingest.json()['event_id']}")
    assert detail.status_code == 200, detail.text
    params = detail.json()["query_params"]
    assert params["password"] == "[redacted]"
    assert params["client_secret"] == "[redacted]"
    assert params["page"] == "2"

    async with TestSessionLocal() as session:
        stored = await session.scalar(
            select(WebhookEvent).where(WebhookEvent.id == ingest.json()["event_id"])
        )
        # Storage keeps the original value: the dispatcher forwards it.
        assert stored.query_params["password"] == "SUPER_SECRET_PW"


@pytest.mark.asyncio
async def test_archive_export_redacts_sensitive_query_params(tmp_path):
    event = WebhookEvent(
        id="evt_archive_redact",
        endpoint_id="ep_archive_redact",
        http_method="POST",
        headers={},
        raw_payload=b"x",
        query_params={"password": "pw", "page": "3"},
        status=EventStatus.DELIVERED,
        attempts=[],
    )
    path = await export_events_to_jsonl([event], "archive-slug", str(tmp_path))
    record = json.loads(path.read_text(encoding="utf-8").strip())
    assert record["query_params"]["password"] == "[redacted]"
    assert record["query_params"]["page"] == "3"
