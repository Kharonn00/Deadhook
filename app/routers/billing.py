"""HTTP routes for Stripe billing checkout, customer portal, and webhooks."""

import json
import logging
from types import SimpleNamespace
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import User
from app.routers.auth import _email_verification_required_for_user
from app.routers.ingest import invalidate_user_endpoint_cache
from app.services.auth import get_current_user, require_cookie_session
from app.services.billing import (
    BillingNotConfiguredError,
    BillingUpstreamError,
    create_checkout_session,
    create_customer_portal_session,
    process_billing_event,
    verify_stripe_signature,
)
from app.services.i18n import (
    LocalizedHTTPException,
    format_currency,
    resolve_request_locale,
    t,
    tn,
)
from app.services.limiter import TokenBucketLimiter

logger = logging.getLogger("billing")

router = APIRouter(prefix="/api/billing", tags=["Stripe Billing"])
billing_limiter = TokenBucketLimiter(idle_ttl_seconds=300.0, prefix="limiter:billing")


async def _enforce_billing_rate_limit(user_id: str, locale: str) -> None:
    allowed, retry_after = await billing_limiter.acquire(
        f"billing:{user_id}",
        rate_per_minute=10,
        burst=5,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        prefix = t(locale, "errors.api.rate_limit_requests")
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="errors.auth.rate_limit_try_again",
            error_params={"prefix": prefix, "count": wait_sec},
            detail=tn(locale, "errors.auth.rate_limit_try_again", wait_sec, prefix=prefix),
            headers={"Retry-After": str(wait_sec)},
        )


def _request_locale(request: Request) -> str:
    """Return the active locale for a billing API request."""
    return getattr(request.state, "locale", None) or resolve_request_locale(request)


def _billing_user_snapshot(user: User) -> SimpleNamespace:
    """Snapshot the user scalars the billing service reads before HTTP I/O.

    The billing calls run after the request's read transaction ends, so the
    ORM user must not be touched again: expired attribute access would re-open
    a transaction and re-pin a pool connection during the Stripe call.

    Args:
        user: Authenticated user ORM instance.

    Returns:
        A detached namespace with `id`, `email`, `plan`, and
        `stripe_customer_id`.
    """
    return SimpleNamespace(
        id=user.id,
        email=user.email,
        plan=user.plan,
        subscription_status=user.subscription_status,
        stripe_customer_id=user.stripe_customer_id,
    )


@router.post("/checkout")
async def create_checkout(
    request: Request,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a Stripe Checkout session for the Pro plan.

    Args:
        request: Incoming FastAPI request object.
        user: Authenticated user requesting the upgrade.
        db: Shared request database session.

    Returns:
        dict: Dictionary containing the `checkout_url` redirect target.

    Raises:
        HTTPException: With 409 when an active Pro subscription already exists,
            503 when Stripe billing is unconfigured, or 500 on error.
    """
    locale = _request_locale(request)
    await _enforce_billing_rate_limit(user.id, locale)

    # Billing is a write path: an unverified account must not bind a Stripe
    # customer or subscription that a later squatter reclaim would inherit.
    if _email_verification_required_for_user(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.verify_email_required",
        )

    # Reject duplicate checkouts before hitting Stripe: a second completed
    # session would overwrite stripe_subscription_id and orphan the first
    # paid subscription.
    if user.plan == "pro" and user.subscription_status in ("active", "trialing", "past_due"):
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            error_code="errors.billing.already_subscribed",
        )

    # Snapshot the scalars, then end the read transaction so the Stripe HTTP
    # call runs without pinning a database pool connection.
    billing_user = _billing_user_snapshot(user)
    await db.rollback()

    base = settings.BASE_URL.rstrip("/")
    success_url = f"{base}/dashboard?billing=success"
    cancel_url = f"{base}/dashboard?billing=cancel"

    try:
        checkout_url = await create_checkout_session(
            user=billing_user,
            success_url=success_url,
            cancel_url=cancel_url,
            locale=locale,
        )
        return {"checkout_url": checkout_url}
    except BillingNotConfiguredError as exc:
        raise LocalizedHTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_code=exc.code or "errors.billing.not_configured",
            detail=None if exc.code else str(exc),
        )
    except BillingUpstreamError as exc:
        status_out = status.HTTP_400_BAD_REQUEST if 400 <= exc.status_code < 500 else status.HTTP_502_BAD_GATEWAY
        raise LocalizedHTTPException(
            status_code=status_out,
            error_code="errors.billing.checkout_init_failed",
        )
    except Exception as exc:
        logger.error(f"Error creating checkout session: {exc}")
        raise LocalizedHTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            error_code="errors.billing.checkout_init_failed",
        )


@router.post("/portal")
async def create_portal(
    request: Request,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create a Stripe Customer Portal session for the current user.

    Args:
        request: Incoming FastAPI request object.
        user: Authenticated user managing subscription settings.
        db: Shared request database session.

    Returns:
        dict: Dictionary containing the `portal_url` redirect target.

    Raises:
        HTTPException: With 503 when Stripe billing is unconfigured, or 500 on error.
    """
    locale = _request_locale(request)
    await _enforce_billing_rate_limit(user.id, locale)

    # Billing is a write path: an unverified account must not bind a Stripe
    # customer or subscription that a later squatter reclaim would inherit.
    if _email_verification_required_for_user(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.verify_email_required",
        )

    # Snapshot the scalars, then end the read transaction so the Stripe HTTP
    # call runs without pinning a database pool connection.
    billing_user = _billing_user_snapshot(user)
    await db.rollback()

    base = settings.BASE_URL.rstrip("/")
    return_url = f"{base}/dashboard"

    try:
        portal_url = await create_customer_portal_session(
            user=billing_user,
            return_url=return_url,
            locale=locale,
        )
        return {"portal_url": portal_url}
    except BillingNotConfiguredError as exc:
        raise LocalizedHTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_code=exc.code or "errors.billing.portal_not_configured",
            detail=None if exc.code else str(exc),
        )
    except BillingUpstreamError as exc:
        status_out = status.HTTP_400_BAD_REQUEST if 400 <= exc.status_code < 500 else status.HTTP_502_BAD_GATEWAY
        raise LocalizedHTTPException(
            status_code=status_out,
            error_code="errors.billing.portal_init_failed",
        )
    except Exception as exc:
        logger.error(f"Error creating customer portal session: {exc}")
        raise LocalizedHTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            error_code="errors.billing.portal_init_failed",
        )


@router.post("/simulate-upgrade")
async def simulate_plan_toggle(
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Toggle between Free and Pro plans in debug mode.

    Args:
        request: Incoming FastAPI request object.
        user: Authenticated user whose plan is toggled.
        db: Async database session.

    Returns:
        dict: Updated plan status message and subscription fields.

    Raises:
        HTTPException: With 403 when `DEBUG` is false.
    """
    locale = _request_locale(request)
    if not settings.DEBUG:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.billing.simulation_disabled",
        )

    if user.plan == "pro":
        user.plan = "free"
        user.subscription_status = "canceled"
        msg = t(locale, "errors.billing.switched_to_free")
    else:
        user.plan = "pro"
        user.subscription_status = "active"
        msg = t(
            locale,
            "errors.billing.upgraded_to_pro",
            price=format_currency(19, locale, "USD"),
        )

    await db.commit()
    await db.refresh(user)
    invalidate_user_endpoint_cache(user.id)
    return {
        "message": msg,
        "plan": user.plan,
        "subscription_status": user.subscription_status,
    }


@router.post("/webhook")
async def stripe_billing_webhook(
    request: Request,
    stripe_signature: Optional[str] = Header(None, alias="stripe-signature"),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Receive and process a Stripe billing webhook.

    Args:
        request: Incoming FastAPI request containing the raw Stripe event payload.
        stripe_signature: Value of the `stripe-signature` header.
        db: Async database session.

    Returns:
        dict: Confirmation object `{"received": True}`.

    Raises:
        HTTPException: With 413 when payload exceeds 64 KB, 503 when secret is unset
            outside `DEBUG`, 400 on invalid signature or malformed payloads, and 500
            on transient processing failures so Stripe retries them.
    """
    # Limit billing webhook bodies to 64 KB before reading or parsing JSON.
    MAX_BILLING_PAYLOAD_BYTES = 65536

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_BILLING_PAYLOAD_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail=(
                        f"Billing webhook payload exceeds maximum size ({MAX_BILLING_PAYLOAD_BYTES} bytes)"
                    ),
                )
        except ValueError:
            pass

    body_buffer = bytearray()
    async for chunk in request.stream():
        body_buffer.extend(chunk)
        if len(body_buffer) > MAX_BILLING_PAYLOAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=(
                    f"Billing webhook payload exceeds maximum size ({MAX_BILLING_PAYLOAD_BYTES} bytes)"
                ),
            )
    raw_payload = bytes(body_buffer)

    # Reject unconfigured webhook secrets outside DEBUG mode; verify signature if set.
    if not settings.STRIPE_WEBHOOK_SECRET:
        if not settings.DEBUG:
            logger.critical(
                "Stripe billing webhook received but STRIPE_WEBHOOK_SECRET is unconfigured."
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Billing webhook processor is unconfigured. Cryptographic verification is required in production."
                ),
            )
        logger.warning(
            "STRIPE_WEBHOOK_SECRET is unset. Allowing unverified billing event strictly in DEBUG mode."
        )
    else:
        if not stripe_signature or not verify_stripe_signature(
            raw_payload,
            stripe_signature,
            settings.STRIPE_WEBHOOK_SECRET,
        ):
            logger.warning("Rejected Stripe billing webhook with invalid signature.")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Stripe signature.",
            )

    try:
        event_data = json.loads(raw_payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Rejected Stripe billing webhook with malformed JSON body: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed JSON payload.",
        )

    if (
        not isinstance(event_data, dict)
        or not isinstance(event_data.get("type"), str)
        or not event_data["type"].strip()
    ):
        logger.warning("Rejected Stripe billing event with missing or invalid event type.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload missing event type.",
        )
    raw_data = event_data.get("data")
    if raw_data is not None and not isinstance(raw_data, dict):
        logger.warning("Rejected Stripe billing event with non-object 'data' field.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed Stripe event data.",
        )
    if (
        isinstance(raw_data, dict)
        and raw_data.get("object") is not None
        and not isinstance(raw_data.get("object"), dict)
    ):
        logger.warning("Rejected Stripe billing event with non-object 'data.object' field.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed Stripe event data.",
        )

    try:
        await process_billing_event(db, event_data)
        return {"received": True}
    except HTTPException:
        raise
    except Exception as exc:
        # A malformed event dict is a permanent 400; any other failure is a
        # transient server fault that Stripe must retry.
        if not isinstance(event_data, dict) or not event_data.get("type"):
            logger.warning("Rejected Stripe billing event with missing or non-dict data.")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook payload missing event type.",
            )
        logger.exception("Error handling billing webhook")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Webhook processing error.",
        )
