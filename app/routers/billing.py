import json
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import User
from app.services.auth import get_current_user
from app.services.billing import (
    create_checkout_session,
    create_customer_portal_session,
    process_billing_event,
    verify_stripe_signature,
)

logger = logging.getLogger("billing")

router = APIRouter(prefix="/api/billing", tags=["Stripe Billing"])


@router.post("/checkout")
async def create_checkout(
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """Create a Stripe Checkout Session to upgrade to the $19/mo Pro plan."""
    base = str(request.base_url).rstrip("/")
    success_url = f"{base}/dashboard?billing=success"
    cancel_url = f"{base}/dashboard?billing=cancel"

    try:
        checkout_url = await create_checkout_session(
            user=user,
            success_url=success_url,
            cancel_url=cancel_url,
        )
        return {"checkout_url": checkout_url}
    except Exception as exc:
        logger.error(f"Error creating checkout session: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post("/portal")
async def create_portal(
    request: Request,
    user: User = Depends(get_current_user),
) -> dict:
    """Create a Stripe Customer Portal link to manage subscription and payment methods."""
    base = str(request.base_url).rstrip("/")
    return_url = f"{base}/dashboard"

    try:
        portal_url = await create_customer_portal_session(
            user=user,
            return_url=return_url,
        )
        return {"portal_url": portal_url}
    except Exception as exc:
        logger.error(f"Error creating customer portal session: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )


@router.post("/simulate-upgrade")
async def simulate_plan_toggle(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Toggle between Free and Pro plan for instant local development and testing."""
    if user.plan == "pro":
        user.plan = "free"
        user.subscription_status = "canceled"
        msg = "Account switched to Free plan."
    else:
        user.plan = "pro"
        user.subscription_status = "active"
        msg = "Account upgraded to Pro ($19/mo) plan."

    await db.commit()
    await db.refresh(user)
    return {"message": msg, "plan": user.plan, "subscription_status": user.subscription_status}


@router.post("/webhook")
async def stripe_billing_webhook(
    request: Request,
    stripe_signature: Optional[str] = Header(None, alias="stripe-signature"),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Receive and process Stripe billing webhooks."""
    raw_payload = await request.body()

    # Fail closed on missing or invalid signature
    if not settings.STRIPE_WEBHOOK_SECRET:
        if not settings.DEBUG:
            logger.critical("Stripe billing webhook received but STRIPE_WEBHOOK_SECRET is unconfigured.")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Billing webhook processor is unconfigured. Cryptographic verification is required in production.",
            )
        logger.warning("STRIPE_WEBHOOK_SECRET is unset. Allowing unverified billing event strictly in DEBUG mode.")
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
        await process_billing_event(db, event_data)
        return {"received": True}
    except Exception as exc:
        logger.error(f"Error handling billing webhook: {exc}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Webhook processing error: {exc}",
        )
