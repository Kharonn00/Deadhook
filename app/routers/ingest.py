import asyncio
import logging
from fastapi import APIRouter, Request, HTTPException, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, AsyncSessionLocal
from app.models import Endpoint, WebhookEvent, EventStatus
from app.services.dispatcher import dispatch_event
from app.services.crypto import encrypt_payload
import app.database as db_module

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Ingest Gateway"])


async def _run_initial_dispatch(event_id: str):
    """Executes initial forward attempt in background immediately after ingestion."""
    try:
        session_factory = db_module.AsyncSessionLocal
        async with session_factory() as session:
            await dispatch_event(session, event_id, is_manual_replay=False)
    except Exception as exc:
        logger.error(f"Error in background initial dispatch for event {event_id}: {exc}", exc_info=True)


@router.api_route("/wh/{token_or_slug}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def ingest_webhook(token_or_slug: str, request: Request, db: AsyncSession = Depends(get_db)):
    """High-throughput Ingestion Gateway.
    
    1. Captures raw byte payload, headers, and query parameters.
    2. Persists to durable storage immediately.
    3. Triggers immediate background dispatch to downstream destination.
    4. Responds HTTP 202 Accepted in < 15ms.
    """
    raw_payload = await request.body()
    headers_dict = dict(request.headers)
    query_params_dict = dict(request.query_params)
    source_ip = request.client.host if request.client else None
    content_type = request.headers.get("content-type")

    # Find endpoint by secret_token or slug
    stmt = (
        select(Endpoint)
        .where(
            or_(
                Endpoint.secret_token == token_or_slug,
                Endpoint.slug == token_or_slug,
            )
        )
    )
    res = await db.execute(stmt)
    endpoint = res.scalar_one_or_none()

    if not endpoint:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Webhook endpoint '{token_or_slug}' not found",
        )

    if not endpoint.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Webhook endpoint '{token_or_slug}' is inactive",
        )

    event = WebhookEvent(
        endpoint_id=endpoint.id,
        http_method=request.method,
        headers=headers_dict,
        raw_payload=encrypt_payload(raw_payload),
        content_type=content_type,
        query_params=query_params_dict,
        source_ip=source_ip,
        status=EventStatus.PENDING,
    )
    db.add(event)
    await db.commit()
    await db.refresh(event)

    event_id = event.id
    endpoint_slug = endpoint.slug

    # Trigger async dispatch immediately without holding the inbound connection
    asyncio.create_task(_run_initial_dispatch(event_id))

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "status": "accepted",
            "event_id": event_id,
            "endpoint": endpoint_slug,
            "message": "Webhook received, buffered, and queued for delivery",
        },
    )
