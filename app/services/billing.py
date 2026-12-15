"""Stripe billing webhook service.

Applies verified Stripe events to user plan and subscription state, and
deduplicates replayed Stripe events in a bounded in-memory cache.
"""

from collections import OrderedDict
import hashlib
import hmac
import logging
import secrets
import time
import uuid
from typing import Any, Dict, Optional, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import User
from app.services.audit import record_audit_event
from app.services.http_pool import get_saas_http_client
from app.services.i18n import DEFAULT_LOCALE, validate_locale
from app.services.provider import PROVIDER_STRIPE, verify_provider_signature

logger = logging.getLogger("billing")

# The dedup cache lives in one process. Multi-worker deploys rely on the plan
# writes being idempotent, because each worker keeps its own cache.
_EVENT_IDEMPOTENCY_MAX_SIZE = 2048
_EVENT_IDEMPOTENCY_TTL_SEC = 3600.0
_processed_stripe_events: OrderedDict[str, float] = OrderedDict()


def _prune_processed_events(now: float) -> None:
    """Evict expired or excess entries from the in-memory Stripe event idempotency cache.

    The size bound caps memory use when a flood of unknown event ids arrives.
    """
    while _processed_stripe_events:
        oldest_id, expires_at = next(iter(_processed_stripe_events.items()))
        if expires_at <= now or len(_processed_stripe_events) > _EVENT_IDEMPOTENCY_MAX_SIZE:
            _processed_stripe_events.pop(oldest_id)
        else:
            break


def _is_duplicate_stripe_event(event_id: Optional[str]) -> bool:
    """Return True if event_id has already been processed within the TTL window."""
    if not event_id or not isinstance(event_id, str):
        return False
    now = time.monotonic()
    _prune_processed_events(now)
    expires_at = _processed_stripe_events.get(event_id)
    return expires_at is not None and expires_at > now


def _mark_stripe_event_processed(event_id: Optional[str]) -> None:
    """Record a Stripe event id in the bounded TTL idempotency cache.

    time.monotonic ignores wall-clock changes, so a clock jump cannot extend or
    shorten the TTL. move_to_end keeps the oldest entry first for pruning.
    """
    if not event_id or not isinstance(event_id, str):
        return
    now = time.monotonic()
    _processed_stripe_events[event_id] = now + _EVENT_IDEMPOTENCY_TTL_SEC
    _processed_stripe_events.move_to_end(event_id)
    _prune_processed_events(now)


class BillingNotConfiguredError(RuntimeError):
    """Raise when Stripe keys or price IDs are unset outside DEBUG.

    Routers map this error to HTTP 503 and translate the optional code.
    """

    def __init__(self, message: str, *, code: Optional[str] = None) -> None:
        super().__init__(message)
        self.code = code


class BillingUpstreamError(RuntimeError):
    """Raise when Stripe returns a non-200 HTTP response."""

    def __init__(
        self,
        status_code: int,
        error_type: str = "",
        error_code: str = "",
        message: str = "",
    ) -> None:
        super().__init__(message or f"Stripe upstream error HTTP {status_code}")
        self.status_code = status_code
        self.error_type = error_type
        self.error_code = error_code


async def _is_duplicate_stripe_event_async(event_id: Optional[str]) -> bool:
    """Check process-local cache and optional Redis store for processed Stripe event IDs."""
    if not event_id or not isinstance(event_id, str):
        return False
    if _is_duplicate_stripe_event(event_id):
        return True
    if settings.STATE_BACKEND.lower() == "redis" and settings.REDIS_URL:
        try:
            from app.services.redis_client import get_redis_client

            client = get_redis_client()
            if client is not None:
                return bool(await client.exists(f"dh:stripe_evt:{event_id}"))
        except Exception as exc:
            logger.warning("Redis Stripe dedup check failed: %s", exc)
    return False


async def _mark_stripe_event_processed_async(event_id: Optional[str]) -> None:
    """Record a processed Stripe event ID in process-local cache and optional Redis."""
    if not event_id or not isinstance(event_id, str):
        return
    _mark_stripe_event_processed(event_id)
    if settings.STATE_BACKEND.lower() == "redis" and settings.REDIS_URL:
        try:
            from app.services.redis_client import get_redis_client

            client = get_redis_client()
            if client is not None:
                await client.set(f"dh:stripe_evt:{event_id}", "1", ex=86400)
        except Exception as exc:
            logger.warning("Redis Stripe dedup write failed: %s", exc)


def verify_stripe_signature(
    payload_bytes: bytes,
    sig_header: str,
    secret: str,
    tolerance_seconds: int = 300,
) -> bool:
    """Verify that a Stripe webhook request has a valid HMAC-SHA256 signature.

    The default tolerance delegates to verify_provider_signature. A custom
    tolerance needs a local parse, because that helper fixes a 300-second
    window.
    """
    if not sig_header or not secret:
        return False

    if tolerance_seconds == 300:
        return verify_provider_signature(
            PROVIDER_STRIPE,
            payload_bytes,
            {"stripe-signature": sig_header},
            secret,
        )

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


class BillingUserLike(Protocol):
    """Structural type for the user scalars the billing service reads.

    Callers may pass the ORM `User` or a detached snapshot namespace; only
    these four attributes are read, and none after the HTTP call starts.
    """

    id: str
    email: str
    plan: str
    stripe_customer_id: Optional[str]


def _extract_stripe_error_details(response: httpx.Response) -> tuple[str, str, str]:
    """Return (summary, error_type, error_code) without leaking raw response body."""
    err_type = ""
    err_code = ""
    try:
        err_obj = response.json().get("error")
        if isinstance(err_obj, dict):
            err_type = str(err_obj.get("type") or "")
            err_code = str(err_obj.get("code") or "")
    except Exception:
        pass
    parts = [f"HTTP {response.status_code}"]
    if err_type:
        parts.append(f"type={err_type}")
    if err_code:
        parts.append(f"code={err_code}")
    return " ".join(parts), err_type, err_code


def _extract_stripe_error_summary(response: httpx.Response) -> str:
    """Return HTTP status + structured Stripe error type/code without raw response body."""
    summary, _, _ = _extract_stripe_error_details(response)
    return summary


async def create_checkout_session(
    user: BillingUserLike,
    success_url: str,
    cancel_url: str,
    *,
    locale: str = DEFAULT_LOCALE,
) -> str:
    """Create a Stripe Checkout Session for the $19/mo Pro subscription.

    Returns the URL where the user completes payment. The function raises
    BillingNotConfiguredError in production when Stripe keys are unset. In
    DEBUG mode it returns a simulated URL, so local flows finish without
    Stripe.
    """
    if not settings.STRIPE_SECRET_KEY or not settings.STRIPE_PRO_PRICE_ID:
        if not settings.DEBUG:
            raise BillingNotConfiguredError(
                "Stripe billing is not configured on this server.",
                code="errors.billing.not_configured",
            )
        # Development / Simulation mode: return simulated checkout URL
        logger.info(
            "Stripe keys unset in DEBUG mode. Returning simulated checkout for user %s",
            user.id,
        )
        sep = "&" if "?" in success_url else "?"
        return f"{success_url}{sep}simulated=true&session_id=cs_sim_{user.id}"

    endpoint = "https://api.stripe.com/v1/checkout/sessions"
    # Stripe echoes client_reference_id and metadata back on the completed
    # session event, and process_billing_event uses them to find the user.
    data = {
        "mode": "subscription",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": user.id,
        "customer_email": user.email,
        "line_items[0][price]": settings.STRIPE_PRO_PRICE_ID,
        "line_items[0][quantity]": "1",
        "metadata[user_id]": user.id,
        "subscription_data[metadata][user_id]": user.id,
        "locale": validate_locale(locale),
    }

    # Stripe rejects a session request with both customer and customer_email,
    # so a returning customer drops the email field.
    if user.stripe_customer_id:
        data["customer"] = user.stripe_customer_id
        data.pop("customer_email", None)
    if settings.STRIPE_AUTOMATIC_TAX:
        data["automatic_tax[enabled]"] = "true"
        if user.stripe_customer_id:
            data["customer_update[address]"] = "auto"

    async with get_saas_http_client("billing", timeout=10.0) as client:
        response = await client.post(
            endpoint,
            data=data,
            auth=(settings.STRIPE_SECRET_KEY, ""),
            # Retry-safe: a network retry cannot create a duplicate session
            # that charges twice.
            headers={"Idempotency-Key": f"dh_checkout_{uuid.uuid4()}"},
        )

        if response.status_code != 200:
            summary, err_type, err_code = _extract_stripe_error_details(response)
            logger.error("Failed to create Stripe Checkout Session: %s", summary)
            raise BillingUpstreamError(
                response.status_code,
                err_type,
                err_code,
                f"Stripe Checkout error: {summary}",
            )

        session_data = response.json()
        return session_data["url"]


async def create_customer_portal_session(
    user: BillingUserLike,
    return_url: str,
    *,
    locale: str = DEFAULT_LOCALE,
) -> str:
    """Create a Stripe Customer Portal Session for subscription management.

    The portal needs stripe_customer_id, which checkout creates on the first
    payment. A user without that record gets BillingNotConfiguredError outside
    DEBUG.
    """
    if not settings.STRIPE_SECRET_KEY:
        if not settings.DEBUG:
            raise BillingNotConfiguredError(
                "Stripe billing portal is not configured on this server.",
                code="errors.billing.portal_not_configured",
            )
        logger.info("Stripe keys unset in DEBUG mode. Returning simulated portal for user %s", user.id)
        sep = "&" if "?" in return_url else "?"
        return f"{return_url}{sep}portal=simulated"

    if not user.stripe_customer_id:
        if not settings.DEBUG:
            raise BillingNotConfiguredError(
                "No Stripe customer record is linked to this account yet.",
                code="errors.billing.no_stripe_customer",
            )
        logger.info("No stripe_customer_id in DEBUG mode. Returning simulated portal for user %s", user.id)
        sep = "&" if "?" in return_url else "?"
        return f"{return_url}{sep}portal=simulated"

    endpoint = "https://api.stripe.com/v1/billing_portal/sessions"
    data = {
        "customer": user.stripe_customer_id,
        "return_url": return_url,
        "locale": validate_locale(locale),
    }

    async with get_saas_http_client("billing", timeout=10.0) as client:
        response = await client.post(
            endpoint,
            data=data,
            auth=(settings.STRIPE_SECRET_KEY, ""),
            headers={"Idempotency-Key": f"dh_portal_{uuid.uuid4()}"},
        )

        if response.status_code != 200:
            summary, err_type, err_code = _extract_stripe_error_details(response)
            logger.error("Failed to create Stripe Portal Session: %s", summary)
            raise BillingUpstreamError(
                response.status_code,
                err_type,
                err_code,
                f"Stripe Portal error: {summary}",
            )

        portal_data = response.json()
        return portal_data["url"]


async def cancel_stripe_subscription(subscription_id: str) -> bool:
    """Cancel an active Stripe subscription before deleting a user account.

    Args:
        subscription_id: Stripe subscription identifier (`sub_...`).

    Returns:
        `True` when Stripe confirms cancellation or reports 404 (already canceled).
        `False` when `subscription_id` is empty or Stripe keys are unset in DEBUG mode.

    Raises:
        BillingNotConfiguredError: Outside DEBUG mode when `STRIPE_SECRET_KEY` is unset.
        RuntimeError: When Stripe returns an unexpected HTTP error status.
    """
    if not subscription_id:
        return False

    if not settings.STRIPE_SECRET_KEY:
        if not settings.DEBUG:
            raise BillingNotConfiguredError(
                "Stripe billing is not configured on this server.",
                code="errors.billing.not_configured",
            )
        logger.info(
            "Stripe keys unset in DEBUG mode. Skipping subscription cancel for %s",
            subscription_id,
        )
        return False

    endpoint = f"https://api.stripe.com/v1/subscriptions/{subscription_id}"
    async with get_saas_http_client("billing", timeout=10.0) as client:
        response = await client.delete(
            endpoint,
            auth=(settings.STRIPE_SECRET_KEY, ""),
            headers={"Idempotency-Key": f"dh_cancel_{subscription_id}"},
        )
        if response.status_code in (200, 404):
            return True
        summary = _extract_stripe_error_summary(response)
        logger.error(
            "Failed to cancel Stripe subscription %s: %s",
            subscription_id,
            summary,
        )
        raise RuntimeError(
            f"Stripe subscription cancellation failed: HTTP {response.status_code}"
        )


async def _commit_plan_change(db: AsyncSession, user_id: str) -> None:
    """Commit a plan change and drop stale cached endpoints for that user.

    The commit must finish before the cache drop, or the relay could read old
    plan limits for one request.
    """
    await db.commit()
    from app.routers.ingest import invalidate_user_endpoint_cache

    invalidate_user_endpoint_cache(user_id)


async def process_billing_event(db: AsyncSession, event_data: Dict[str, Any]) -> None:
    """Process verified Stripe webhook events and update user subscription status."""
    event_id = event_data.get("id")
    if await _is_duplicate_stripe_event_async(event_id):
        logger.info("Ignoring duplicate Stripe billing event: %s", event_id)
        return

    event_type = event_data.get("type")
    data_obj = event_data.get("data", {}).get("object", {})

    logger.info(f"Processing billing event: {event_type}")

    if event_type in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        # A completed session with an unpaid status must never upgrade the plan.
        # Do NOT mark it processed: Stripe re-sends the session event once an
        # async payment settles, so a retry must still be able to run here.
        if "payment_status" in data_obj and data_obj["payment_status"] not in ("paid", "no_payment_required"):
            logger.info(
                "Ignoring %s with unpaid payment_status=%s",
                event_type,
                data_obj.get("payment_status"),
            )
            return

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
                record_audit_event(
                    event_type="billing.subscription_upgraded",
                    actor_user_id=user.id,
                    actor_email=user.email,
                    resource_type="subscription",
                    resource_id=subscription_id,
                    details={"plan": "pro", "stripe_customer_id": customer_id},
                )
                logger.info(f"User {user.id} upgraded to Pro plan successfully.")

    elif event_type == "checkout.session.async_payment_failed":
        logger.warning(
            "Checkout session async payment failed for customer %s",
            data_obj.get("customer"),
        )

    elif event_type in ("customer.subscription.updated", "customer.subscription.created"):
        customer_id = data_obj.get("customer")
        sub_status = data_obj.get("status", "active")
        sub_id = data_obj.get("id")
        meta_user_id = (data_obj.get("metadata") or {}).get("user_id")

        user = None
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
        if not user and meta_user_id:
            result = await db.execute(select(User).where(User.id == meta_user_id))
            user = result.scalar_one_or_none()
            if user and customer_id and not user.stripe_customer_id:
                user.stripe_customer_id = customer_id

        if user:
            # A subscription renewal gets a new id. The guard applies to
            # updated AND created events, so a stale or second subscription
            # cannot overwrite an active one; terminal statuses allow replacement.
            if (
                user.stripe_subscription_id
                and sub_id
                and sub_id != user.stripe_subscription_id
                and (user.subscription_status or "").lower() not in ("", "canceled", "incomplete_expired")
            ):
                logger.info(
                    "Ignoring stale subscription %s for user %s (active=%s)",
                    sub_id,
                    user.id,
                    user.stripe_subscription_id,
                )
                await _mark_stripe_event_processed_async(event_id)
                return

            old_plan = user.plan
            user.subscription_status = sub_status
            user.stripe_subscription_id = sub_id
            if sub_status in ("active", "trialing"):
                user.plan = "pro"
            elif sub_status in ("canceled", "unpaid", "incomplete_expired", "paused"):
                user.plan = "free"
            await _commit_plan_change(db, user.id)
            record_audit_event(
                event_type="billing.subscription_status_changed",
                actor_user_id=user.id,
                actor_email=user.email,
                resource_type="subscription",
                resource_id=sub_id,
                details={"status": sub_status, "previous_plan": old_plan, "plan": user.plan},
            )
            logger.info(f"User {user.id} subscription updated to status: {sub_status}")

    elif event_type == "customer.subscription.deleted":
        customer_id = data_obj.get("customer")
        sub_id = data_obj.get("id")
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user:
                if user.stripe_subscription_id and sub_id and sub_id != user.stripe_subscription_id:
                    logger.info(
                        "Ignoring stale subscription.deleted %s for user %s (active=%s)",
                        sub_id,
                        user.id,
                        user.stripe_subscription_id,
                    )
                    await _mark_stripe_event_processed_async(event_id)
                    return

                user.plan = "free"
                user.subscription_status = "canceled"
                user.stripe_subscription_id = None
                await _commit_plan_change(db, user.id)
                record_audit_event(
                    event_type="billing.subscription_downgraded",
                    actor_user_id=user.id,
                    actor_email=user.email,
                    resource_type="subscription",
                    resource_id=sub_id,
                    details={"plan": "free"},
                )
                logger.info(f"User {user.id} downgraded to Free plan.")

    elif event_type == "invoice.payment_failed":
        customer_id = data_obj.get("customer")
        invoice_sub = data_obj.get("subscription")
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user:
                if (
                    user.stripe_subscription_id
                    and invoice_sub
                    and invoice_sub != user.stripe_subscription_id
                ):
                    await _mark_stripe_event_processed_async(event_id)
                    return
                if user.plan != "pro" or (user.subscription_status or "").lower() in ("canceled", "incomplete_expired"):
                    await _mark_stripe_event_processed_async(event_id)
                    return
                user.subscription_status = "past_due"
                await _commit_plan_change(db, user.id)
                record_audit_event(
                    event_type="billing.payment_failed",
                    actor_user_id=user.id,
                    actor_email=user.email,
                    resource_type="subscription",
                    resource_id=invoice_sub,
                    details={"status": "past_due"},
                )
                logger.warning(f"User {user.id} marked past_due after invoice.payment_failed.")

    elif event_type in ("invoice.payment_succeeded", "invoice.paid"):
        customer_id = data_obj.get("customer")
        invoice_sub = data_obj.get("subscription")
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user and (not user.stripe_subscription_id or not invoice_sub or invoice_sub == user.stripe_subscription_id):
                if (user.subscription_status or "").lower() == "past_due":
                    old_plan = user.plan
                    user.subscription_status = "active"
                    user.plan = "pro"
                    await _commit_plan_change(db, user.id)
                    record_audit_event(
                        event_type="billing.subscription_status_changed",
                        actor_user_id=user.id,
                        actor_email=user.email,
                        resource_type="subscription",
                        resource_id=invoice_sub or user.stripe_subscription_id,
                        details={"status": "active", "previous_plan": old_plan, "plan": "pro"},
                    )
                    logger.info(f"User {user.id} subscription restored to active after invoice payment.")

    elif event_type == "charge.refunded":
        customer_id = data_obj.get("customer")
        is_full_refund = bool(data_obj.get("refunded"))
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user and is_full_refund:
                user.plan = "free"
                user.subscription_status = "canceled"
                user.stripe_subscription_id = None
                await _commit_plan_change(db, user.id)
            record_audit_event(
                event_type="billing.charge_refunded",
                actor_user_id=user.id if user else None,
                actor_email=user.email if user else None,
                resource_type="charge",
                resource_id=data_obj.get("id"),
                details={"amount_refunded": data_obj.get("amount_refunded"), "full_refund": is_full_refund},
            )
            logger.info("Charge %s refunded (full=%s).", data_obj.get("id"), is_full_refund)

    # Mark processed on every path, so a Stripe retry of a handled event stays
    # a no-op within the cache TTL.
    await _mark_stripe_event_processed_async(event_id)
