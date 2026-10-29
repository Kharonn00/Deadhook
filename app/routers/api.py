import asyncio
import logging
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, desc
from sqlalchemy.orm import selectinload

from app.database import get_db, AsyncSessionLocal
from app.models import Endpoint, WebhookEvent, DeliveryAttempt, EventStatus, User, utcnow
from app.schemas import (
    EndpointCreate,
    EndpointUpdate,
    EndpointResponse,
    EventResponse,
    EventDetailResponse,
    DeliveryAttemptResponse,
    ReplayResponse,
    BatchReplayRequest,
    BatchReplayResponse,
    SystemStatsResponse,
)
from app.services.dispatcher import dispatch_event
from app.services.auth import get_optional_user
from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Management API"])


# Helper to format endpoint response with full ingest URL
def _format_endpoint(endpoint: Endpoint) -> EndpointResponse:
    ingest_url = f"{settings.BASE_URL}/wh/{endpoint.secret_token}"
    return EndpointResponse(
        id=endpoint.id,
        user_id=endpoint.user_id,
        name=endpoint.name,
        slug=endpoint.slug,
        target_url=endpoint.target_url,
        secret_token=endpoint.secret_token,
        ingest_url=ingest_url,
        description=endpoint.description,
        is_active=endpoint.is_active,
        max_retries=endpoint.max_retries,
        timeout_sec=endpoint.timeout_sec,
        rate_limit_per_minute=endpoint.rate_limit_per_minute,
        rate_limit_burst=endpoint.rate_limit_burst,
        provider=endpoint.provider,
        created_at=endpoint.created_at,
        updated_at=endpoint.updated_at,
    )


# --- System Stats ---

@router.get("/stats", response_model=SystemStatsResponse)
async def get_system_stats(
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Returns real-time system metrics, delivery rates, and DLQ counts scoped to user."""
    # Build endpoint filter
    user_ep_subquery = None
    if user:
        user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)

    # Counts by status
    status_counts_stmt = select(WebhookEvent.status, func.count(WebhookEvent.id)).group_by(WebhookEvent.status)
    if user_ep_subquery is not None:
        status_counts_stmt = status_counts_stmt.where(WebhookEvent.endpoint_id.in_(user_ep_subquery))

    counts_res = await db.execute(status_counts_stmt)
    counts_map = dict(counts_res.all())

    delivered = counts_map.get(EventStatus.DELIVERED, 0)
    retrying = counts_map.get(EventStatus.RETRYING, 0)
    dead_letter = counts_map.get(EventStatus.DEAD_LETTER, 0)
    pending = counts_map.get(EventStatus.PENDING, 0)
    total_events = sum(counts_map.values())

    resolved_total = delivered + dead_letter
    success_rate = (delivered / resolved_total * 100.0) if resolved_total > 0 else 100.0

    # Average latency of successful delivery attempts
    avg_latency_stmt = select(func.avg(DeliveryAttempt.latency_ms)).where(DeliveryAttempt.is_success == True)
    if user_ep_subquery is not None:
        user_evt_subquery = select(WebhookEvent.id).where(WebhookEvent.endpoint_id.in_(user_ep_subquery))
        avg_latency_stmt = avg_latency_stmt.where(DeliveryAttempt.event_id.in_(user_evt_subquery))

    avg_lat_res = await db.execute(avg_latency_stmt)
    avg_latency = avg_lat_res.scalar() or 0.0

    # Total endpoints
    endpoints_stmt = select(func.count(Endpoint.id))
    if user:
        endpoints_stmt = endpoints_stmt.where(Endpoint.user_id == user.id)
    ep_res = await db.execute(endpoints_stmt)
    total_endpoints = ep_res.scalar() or 0

    return SystemStatsResponse(
        total_events=total_events,
        delivered_events=delivered,
        retrying_events=retrying,
        dead_letter_events=dead_letter,
        pending_events=pending,
        success_rate_percent=round(success_rate, 1),
        avg_latency_ms=round(avg_latency, 1),
        total_endpoints=total_endpoints,
    )


# --- Endpoint CRUD ---

@router.post("/endpoints", response_model=EndpointResponse, status_code=status.HTTP_201_CREATED)
async def create_endpoint(
    payload: EndpointCreate,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Creates a new destination endpoint and generates a unique webhook ingress URL."""
    # Check slug uniqueness
    stmt = select(Endpoint).where(Endpoint.slug == payload.slug)
    res = await db.execute(stmt)
    if res.scalar_one_or_none():
        raise HTTPException(status_code=400, detail=f"Endpoint with slug '{payload.slug}' already exists")

    endpoint = Endpoint(
        user_id=user.id if user else None,
        name=payload.name,
        slug=payload.slug,
        target_url=payload.target_url,
        description=payload.description,
        is_active=payload.is_active,
        max_retries=payload.max_retries,
        timeout_sec=payload.timeout_sec,
        rate_limit_per_minute=payload.rate_limit_per_minute,
        rate_limit_burst=payload.rate_limit_burst,
        provider=payload.provider,
    )
    db.add(endpoint)
    await db.commit()
    await db.refresh(endpoint)
    return _format_endpoint(endpoint)


@router.get("/endpoints", response_model=List[EndpointResponse])
async def list_endpoints(
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Lists registered endpoints scoped to the requesting user."""
    stmt = select(Endpoint).order_by(Endpoint.created_at.desc())
    if user:
        stmt = stmt.where(Endpoint.user_id == user.id)
    res = await db.execute(stmt)
    endpoints = res.scalars().all()
    return [_format_endpoint(ep) for ep in endpoints]


@router.get("/endpoints/{id_or_slug}", response_model=EndpointResponse)
async def get_endpoint(
    id_or_slug: str,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Gets endpoint by ID or slug with user authorization check."""
    stmt = select(Endpoint).where(or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug))
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise HTTPException(status_code=404, detail="Endpoint not found")

    if user and endpoint.user_id and endpoint.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to access this endpoint")

    return _format_endpoint(endpoint)


@router.put("/endpoints/{id_or_slug}", response_model=EndpointResponse)
async def update_endpoint(
    id_or_slug: str,
    payload: EndpointUpdate,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Updates configuration for an existing endpoint with authorization check."""
    stmt = select(Endpoint).where(or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug))
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise HTTPException(status_code=404, detail="Endpoint not found")

    if user and endpoint.user_id and endpoint.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to modify this endpoint")

    update_data = payload.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(endpoint, field, value)

    await db.commit()
    await db.refresh(endpoint)
    return _format_endpoint(endpoint)


@router.delete("/endpoints/{id_or_slug}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_endpoint(
    id_or_slug: str,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Deletes an endpoint with authorization check."""
    stmt = select(Endpoint).where(or_(Endpoint.id == id_or_slug, Endpoint.slug == id_or_slug))
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()
    if not endpoint:
        raise HTTPException(status_code=404, detail="Endpoint not found")

    if user and endpoint.user_id and endpoint.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to delete this endpoint")

    await db.delete(endpoint)
    await db.commit()
    return None


# --- Webhook Events & Inspection ---

@router.get("/events", response_model=List[EventResponse])
async def list_events(
    endpoint_id: Optional[str] = None,
    status: Optional[EventStatus] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Lists webhooks with filtering by endpoint, status, and tenant isolation."""
    stmt = select(WebhookEvent).order_by(WebhookEvent.created_at.desc())

    if user:
        user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)
        stmt = stmt.where(WebhookEvent.endpoint_id.in_(user_ep_subquery))

    if endpoint_id:
        stmt = stmt.where(WebhookEvent.endpoint_id == endpoint_id)
    if status:
        stmt = stmt.where(WebhookEvent.status == status)

    stmt = stmt.offset(offset).limit(limit)
    res = await db.execute(stmt)
    events = res.scalars().all()
    return events


@router.get("/events/{event_id}", response_model=EventDetailResponse)
async def get_event_detail(
    event_id: str,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Fetches complete webhook detail with tenant authorization check."""
    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(selectinload(WebhookEvent.attempts), selectinload(WebhookEvent.endpoint))
    )
    res = await db.execute(stmt)
    event = res.scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Webhook event not found")

    if user and event.endpoint and event.endpoint.user_id and event.endpoint.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to view this event")

    return EventDetailResponse(
        id=event.id,
        endpoint_id=event.endpoint_id,
        http_method=event.http_method,
        content_type=event.content_type,
        status=event.status,
        attempts_count=event.attempts_count,
        next_retry_at=event.next_retry_at,
        last_error=event.last_error,
        last_status_code=event.last_status_code,
        manual_replay_count=event.manual_replay_count,
        provider=event.provider,
        event_type=event.event_type,
        created_at=event.created_at,
        updated_at=event.updated_at,
        headers=event.headers or {},
        query_params=event.query_params or {},
        payload_preview=event.payload_text,
        attempts=[DeliveryAttemptResponse.model_validate(a) for a in event.attempts],
    )


# --- Replay Engine ---

async def _run_replay_async(event_id: str):
    async with AsyncSessionLocal() as session:
        try:
            await dispatch_event(session, event_id, is_manual_replay=True)
        except Exception as e:
            logger.error(f"Error executing manual replay for event {event_id}: {e}", exc_info=True)


@router.post("/events/{event_id}/replay", response_model=ReplayResponse)
async def replay_single_event(
    event_id: str,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """1-Click Replay: Instantly re-queues and dispatches any webhook event."""
    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(selectinload(WebhookEvent.endpoint))
    )
    res = await db.execute(stmt)
    event = res.scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Webhook event not found")

    if user and event.endpoint and event.endpoint.user_id and event.endpoint.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to replay this event")

    event.status = EventStatus.PENDING
    event.next_retry_at = None
    event.manual_replay_count += 1
    await db.commit()

    # Trigger replay asynchronously
    asyncio.create_task(_run_replay_async(event.id))

    return ReplayResponse(
        event_id=event.id,
        status="replaying",
        message=f"Event {event.id} re-queued for immediate delivery",
    )


@router.post("/events/batch-replay", response_model=BatchReplayResponse)
async def batch_replay_events(
    payload: BatchReplayRequest,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Replays dead-lettered webhooks with tenant scoping."""
    target_status = payload.status or EventStatus.DEAD_LETTER
    stmt = select(WebhookEvent).where(WebhookEvent.status == target_status)

    if user:
        user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)
        stmt = stmt.where(WebhookEvent.endpoint_id.in_(user_ep_subquery))

    if payload.endpoint_id:
        stmt = stmt.where(WebhookEvent.endpoint_id == payload.endpoint_id)

    res = await db.execute(stmt)
    events = res.scalars().all()

    replayed_ids = []
    for event in events:
        event.status = EventStatus.PENDING
        event.next_retry_at = None
        event.manual_replay_count += 1
        replayed_ids.append(event.id)

    await db.commit()

    # Trigger async replay for each
    for eid in replayed_ids:
        asyncio.create_task(_run_replay_async(eid))

    return BatchReplayResponse(
        replayed_count=len(replayed_ids),
        message=f"Queued {len(replayed_ids)} events with status '{target_status.value}' for immediate replay",
    )
