import hashlib
import hmac
import logging
import secrets
import time
from typing import Any, Dict, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import User

logger = logging.getLogger("billing")


class BillingNotConfiguredError(RuntimeError):
    """Raise when Stripe billing keys or price IDs are unset in non-debug mode."""


def verify_stripe_signature(
    payload_bytes: bytes,
    sig_header: str,
    secret: str,
    tolerance_seconds: int = 300,
) -> bool:
    """Verify that a Stripe webhook request has a valid HMAC-SHA256 signature."""
    if not sig_header or not secret:
        return False

    try:
        elements = sig_header.split(",")
        timestamp: Optional[str] = None
        signatures = []

        for element in elements:
            parts = element.strip().split("=", 1)
            if len(parts) == 2:
                key, val = parts
                if key == "t":
                    timestamp = val
                elif key == "v1":
                    signatures.append(val)

        if not timestamp or not signatures:
            return False

        # Verify timestamp tolerance
        now = int(time.time())
        if abs(now - int(timestamp)) > tolerance_seconds:
            logger.warning("Stripe webhook timestamp is outside tolerance window.")
            return False

        # Compute HMAC signature
        signed_payload = f"{timestamp}.".encode("utf-8") + payload_bytes
        computed = hmac.new(
            key=secret.encode("utf-8"),
            msg=signed_payload,
            digestmod=hashlib.sha256,
        ).hexdigest()

        # Check if computed signature matches any provided v1 signature
        return any(secrets.compare_digest(computed, sig) for sig in signatures)
    except Exception as exc:
        logger.error(f"Error verifying Stripe signature: {exc}")
        return False


async def create_checkout_session(
    user: User,
    success_url: str,
    cancel_url: str,
) -> str:
    """Create a Stripe Checkout Session for the $19/mo Pro subscription.
    
    Returns the URL where the user completes payment.
    """
    if not settings.STRIPE_SECRET_KEY or not settings.STRIPE_PRO_PRICE_ID:
        if not settings.DEBUG:
            raise BillingNotConfiguredError(
                "Stripe billing is not configured on this server."
            )
        # Development / Simulation mode: return simulated checkout URL
        logger.info(
            "Stripe keys unset in DEBUG mode. Returning simulated checkout for user %s",
            user.id,
        )
        sep = "&" if "?" in success_url else "?"
        return f"{success_url}{sep}simulated=true&session_id=cs_sim_{user.id}"

    endpoint = "https://api.stripe.com/v1/checkout/sessions"
    data = {
        "mode": "subscription",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": user.id,
        "customer_email": user.email,
        "line_items[0][price]": settings.STRIPE_PRO_PRICE_ID,
        "line_items[0][quantity]": "1",
        "metadata[user_id]": user.id,
    }

    if user.stripe_customer_id:
        data["customer"] = user.stripe_customer_id
        data.pop("customer_email", None)

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            endpoint,
            data=data,
            auth=(settings.STRIPE_SECRET_KEY, ""),
        )

        if response.status_code != 200:
            logger.error(f"Failed to create Stripe Checkout Session: {response.text}")
            raise RuntimeError(f"Stripe Checkout error: {response.text}")

        session_data = response.json()
        return session_data["url"]


async def create_customer_portal_session(
    user: User,
    return_url: str,
) -> str:
    """Create a Stripe Customer Portal Session for subscription management."""
    if not settings.STRIPE_SECRET_KEY:
        if not settings.DEBUG:
            raise BillingNotConfiguredError(
                "Stripe billing portal is not configured on this server."
            )
        logger.info("Stripe keys unset in DEBUG mode. Returning simulated portal for user %s", user.id)
        sep = "&" if "?" in return_url else "?"
        return f"{return_url}{sep}portal=simulated"

    if not user.stripe_customer_id:
        if not settings.DEBUG:
            raise BillingNotConfiguredError(
                "No Stripe customer record is linked to this account yet."
            )
        logger.info("No stripe_customer_id in DEBUG mode. Returning simulated portal for user %s", user.id)
        sep = "&" if "?" in return_url else "?"
        return f"{return_url}{sep}portal=simulated"

    endpoint = "https://api.stripe.com/v1/billing_portal/sessions"
    data = {
        "customer": user.stripe_customer_id,
        "return_url": return_url,
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            endpoint,
            data=data,
            auth=(settings.STRIPE_SECRET_KEY, ""),
        )

        if response.status_code != 200:
            logger.error(f"Failed to create Stripe Portal Session: {response.text}")
            raise RuntimeError(f"Stripe Portal error: {response.text}")

        portal_data = response.json()
        return portal_data["url"]


async def _commit_plan_change(db: AsyncSession, user_id: str) -> None:
    """Commit a plan change and drop stale cached endpoints for that user."""
    await db.commit()
    from app.routers.ingest import invalidate_user_endpoint_cache

    invalidate_user_endpoint_cache(user_id)


async def process_billing_event(db: AsyncSession, event_data: Dict[str, Any]) -> None:
    """Process verified Stripe webhook events and update user subscription status."""
    event_type = event_data.get("type")
    data_obj = event_data.get("data", {}).get("object", {})

    logger.info(f"Processing billing event: {event_type}")

    if event_type == "checkout.session.completed":
        user_id = data_obj.get("client_reference_id") or data_obj.get("metadata", {}).get("user_id")
        customer_id = data_obj.get("customer")
        subscription_id = data_obj.get("subscription")

        if user_id:
            result = await db.execute(select(User).where(User.id == user_id))
            user = result.scalar_one_or_none()
            if user:
                user.plan = "pro"
                user.subscription_status = "active"
                if customer_id:
                    user.stripe_customer_id = customer_id
                if subscription_id:
                    user.stripe_subscription_id = subscription_id
                await _commit_plan_change(db, user.id)
                logger.info(f"User {user.id} upgraded to Pro plan successfully.")

    elif event_type in ("customer.subscription.updated", "customer.subscription.created"):
        customer_id = data_obj.get("customer")
        sub_status = data_obj.get("status", "active")
        sub_id = data_obj.get("id")

        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user:
                user.subscription_status = sub_status
                user.stripe_subscription_id = sub_id
                if sub_status in ("active", "trialing"):
                    user.plan = "pro"
                elif sub_status in ("canceled", "unpaid", "incomplete_expired"):
                    user.plan = "free"
                await _commit_plan_change(db, user.id)
                logger.info(f"User {user.id} subscription updated to status: {sub_status}")

    elif event_type == "customer.subscription.deleted":
        customer_id = data_obj.get("customer")
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user:
                user.plan = "free"
                user.subscription_status = "canceled"
                await _commit_plan_change(db, user.id)
                logger.info(f"User {user.id} downgraded to Free plan.")
