import asyncio
import logging
import time
from fastapi import APIRouter, Request, HTTPException, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, AsyncSessionLocal
from app.models import Endpoint, WebhookEvent, EventStatus
from app.services.dispatcher import dispatch_event
from app.services.crypto import encrypt_payload
from app.services.provider import verify_provider_signature
from app.services.metrics import record_ingest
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


MAX_BODY_BYTES = 1048576  # 1 MB maximum ingestion payload


@router.api_route("/wh/{token_or_slug}", methods=["POST", "PUT", "PATCH", "DELETE"])
async def ingest_webhook(token_or_slug: str, request: Request, db: AsyncSession = Depends(get_db)):
    """High-throughput Ingestion Gateway.
    
    1. Enforces strict 1 MB body-size cap to protect memory.
    2. Captures raw byte payload, headers, and query parameters.
    3. Verifies cryptographic signature if endpoint has provider_secret configured.
    4. Persists to durable storage immediately.
    5. Triggers immediate background dispatch to downstream destination.
    6. Responds HTTP 202 Accepted in < 15ms.
    """
    start_time = time.perf_counter()
    provider_name = "generic"
    payload_size = 0

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_BODY_BYTES:
                record_ingest(provider_name, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, time.perf_counter() - start_time, 0)
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"Payload exceeds maximum allowed size ({MAX_BODY_BYTES} bytes)",
                )
        except ValueError:
            pass

    # Read bytes incrementally up to MAX_BODY_BYTES to prevent memory exhaustion
    payload_buffer = bytearray()
    async for chunk in request.stream():
        payload_buffer.extend(chunk)
        if len(payload_buffer) > MAX_BODY_BYTES:
            record_ingest(provider_name, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, time.perf_counter() - start_time, len(payload_buffer))
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"Payload exceeds maximum allowed size ({MAX_BODY_BYTES} bytes)",
            )

    raw_payload = bytes(payload_buffer)
    payload_size = len(raw_payload)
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
        record_ingest(provider_name, status.HTTP_404_NOT_FOUND, time.perf_counter() - start_time, payload_size)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Webhook endpoint '{token_or_slug}' not found",
        )

    provider_name = endpoint.provider or "generic"

    if not endpoint.is_active:
        record_ingest(provider_name, status.HTTP_403_FORBIDDEN, time.perf_counter() - start_time, payload_size)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Webhook endpoint '{token_or_slug}' is inactive",
        )

    # Cryptographic signature gate: verify provider HMAC if provider_secret is configured
    if endpoint.provider_secret:
        is_valid = verify_provider_signature(
            provider=endpoint.provider,
            payload=raw_payload,
            headers=headers_dict,
            secret=endpoint.provider_secret,
        )
        if not is_valid:
            record_ingest(provider_name, status.HTTP_401_UNAUTHORIZED, time.perf_counter() - start_time, payload_size)
            logger.warning(
                f"Rejected forged or unverified webhook for endpoint '{endpoint.slug}' (provider: {endpoint.provider})"
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Cryptographic signature verification failed for provider '{endpoint.provider}'",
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

    record_ingest(provider_name, status.HTTP_202_ACCEPTED, time.perf_counter() - start_time, payload_size)

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "status": "accepted",
            "event_id": event_id,
            "endpoint": endpoint_slug,
            "message": "Webhook received, buffered, and queued for delivery",
        },
    )
