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

# The dedup cache lives in one process and is backed by Redis when configured.
# TTL matches Stripe's 72-hour webhook retry window (259,200 seconds).
_EVENT_IDEMPOTENCY_MAX_SIZE = 4096
_EVENT_IDEMPOTENCY_TTL_SEC = 259200.0
_REDIS_EVENT_IDEMPOTENCY_TTL_SEC = 259200
_TERMINAL_SUB_MAX_SIZE = 4096
_TERMINAL_SUB_TTL_SEC = 604800.0  # 7 days
_REDIS_TERMINAL_SUB_TTL_SEC = 604800
_LAST_EVENT_TS_MAX_SIZE = 4096
_LAST_EVENT_TS_TTL_SEC = 604800.0  # 7 days
_REDIS_LAST_EVENT_TS_TTL_SEC = 604800

_processed_stripe_events: OrderedDict[str, float] = OrderedDict()
_terminated_stripe_subs: OrderedDict[str, float] = OrderedDict()
_stripe_last_event_ts: OrderedDict[str, tuple[int, float]] = OrderedDict()

# Subscription states that do not grant Pro. A paid checkout or a live
# subscription may replace a stored subscription in one of these states.
_NON_ENTITLED_SUBSCRIPTION_STATUSES = frozenset(
    {"", "canceled", "incomplete_expired", "incomplete", "unpaid", "paused"}
)


def reset_billing_state() -> None:
    """Clear in-memory Stripe dedup, terminal subscription, and timestamp caches."""
    _processed_stripe_events.clear()
    _terminated_stripe_subs.clear()
    _stripe_last_event_ts.clear()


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


def _fail_closed_redis_state(message: str, exc: Optional[BaseException] = None) -> None:
    """Raise in production when the shared Stripe state plane is unavailable.

    Stripe retries a non-2xx webhook response. Raising here keeps a failed
    Redis read or write from silently falling back to process-local state,
    which could re-apply an out-of-order event on a sibling worker.

    Args:
        message: Error text for the raised exception.
        exc: Optional underlying exception.

    Raises:
        RuntimeError: When STATE_BACKEND=redis outside DEBUG.
    """
    if (
        settings.STATE_BACKEND.lower() == "redis"
        and settings.REDIS_URL
        and not settings.DEBUG
    ):
        raise RuntimeError(message) from exc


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
        from app.services.redis_client import get_redis_client

        try:
            client = get_redis_client()
            if client is not None:
                return bool(await client.exists(f"dh:stripe_evt:{event_id}"))
            _fail_closed_redis_state("Redis Stripe dedup check: Redis client is unavailable")
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("Redis Stripe dedup check failed: %s", exc)
            _fail_closed_redis_state(f"Redis Stripe dedup check failed: {exc}", exc)
    return False


async def _mark_stripe_event_processed_async(event_id: Optional[str]) -> None:
    """Record a processed Stripe event ID in process-local cache and optional Redis."""
    if not event_id or not isinstance(event_id, str):
        return
    _mark_stripe_event_processed(event_id)
    if settings.STATE_BACKEND.lower() == "redis" and settings.REDIS_URL:
        from app.services.redis_client import get_redis_client

        try:
            client = get_redis_client()
            if client is not None:
                await client.set(
                    f"dh:stripe_evt:{event_id}",
                    "1",
                    ex=_REDIS_EVENT_IDEMPOTENCY_TTL_SEC,
                )
            else:
                _fail_closed_redis_state(
                    "Redis Stripe dedup write: Redis client is unavailable"
                )
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("Redis Stripe dedup write failed: %s", exc)
            _fail_closed_redis_state(f"Redis Stripe dedup write failed: {exc}", exc)


def _prune_terminated_subs(now: float) -> None:
    """Evict expired or excess entries from the terminal subscription cache."""
    while _terminated_stripe_subs:
        oldest_sub, expires_at = next(iter(_terminated_stripe_subs.items()))
        if expires_at <= now or len(_terminated_stripe_subs) > _TERMINAL_SUB_MAX_SIZE:
            _terminated_stripe_subs.pop(oldest_sub)
        else:
            break


async def _is_subscription_terminated_async(sub_id: Optional[str]) -> bool:
    """Return True when `sub_id` was previously canceled/terminated."""
    if not sub_id or not isinstance(sub_id, str):
        return False
    now = time.monotonic()
    _prune_terminated_subs(now)
    expires_at = _terminated_stripe_subs.get(sub_id)
    if expires_at is not None and expires_at > now:
        return True
    if settings.STATE_BACKEND.lower() == "redis" and settings.REDIS_URL:
        from app.services.redis_client import get_redis_client

        try:
            client = get_redis_client()
            if client is not None:
                return bool(await client.exists(f"dh:stripe_term_sub:{sub_id}"))
            _fail_closed_redis_state(
                "Redis Stripe terminal-sub check: Redis client is unavailable"
            )
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("Redis Stripe terminal-sub check failed: %s", exc)
            _fail_closed_redis_state(f"Redis Stripe terminal-sub check failed: {exc}", exc)
    return False


async def _mark_subscription_terminated_async(sub_id: Optional[str]) -> None:
    """Record a terminal canceled subscription ID in memory and optional Redis (7d TTL)."""
    if not sub_id or not isinstance(sub_id, str):
        return
    now = time.monotonic()
    _terminated_stripe_subs[sub_id] = now + _TERMINAL_SUB_TTL_SEC
    _terminated_stripe_subs.move_to_end(sub_id)
    _prune_terminated_subs(now)
    if settings.STATE_BACKEND.lower() == "redis" and settings.REDIS_URL:
        from app.services.redis_client import get_redis_client

        try:
            client = get_redis_client()
            if client is not None:
                await client.set(
                    f"dh:stripe_term_sub:{sub_id}",
                    "1",
                    ex=_REDIS_TERMINAL_SUB_TTL_SEC,
                )
            else:
                _fail_closed_redis_state(
                    "Redis Stripe terminal-sub write: Redis client is unavailable"
                )
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("Redis Stripe terminal-sub write failed: %s", exc)
            _fail_closed_redis_state(f"Redis Stripe terminal-sub write failed: {exc}", exc)


def _prune_last_event_ts(now: float) -> None:
    """Evict expired or excess entries from the per-user Stripe event timestamp cache."""
    while _stripe_last_event_ts:
        oldest_uid, (_, expires_at) = next(iter(_stripe_last_event_ts.items()))
        if expires_at <= now or len(_stripe_last_event_ts) > _LAST_EVENT_TS_MAX_SIZE:
            _stripe_last_event_ts.pop(oldest_uid)
        else:
            break


async def _get_last_event_ts_async(user_id: str) -> Optional[int]:
    """Return the latest processed Stripe `event.created` timestamp for `user_id`."""
    if not user_id:
        return None
    now = time.monotonic()
    _prune_last_event_ts(now)
    mem_ts: Optional[int] = None
    entry = _stripe_last_event_ts.get(user_id)
    if entry is not None and entry[1] > now:
        mem_ts = entry[0]

    redis_ts: Optional[int] = None
    if settings.STATE_BACKEND.lower() == "redis" and settings.REDIS_URL:
        from app.services.redis_client import get_redis_client

        try:
            client = get_redis_client()
            if client is not None:
                raw = await client.get(f"dh:stripe_last_ts:{user_id}")
                if raw is not None:
                    redis_ts = int(raw)
            else:
                _fail_closed_redis_state(
                    "Redis Stripe last-ts read: Redis client is unavailable"
                )
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("Redis Stripe last-ts read failed: %s", exc)
            _fail_closed_redis_state(f"Redis Stripe last-ts read failed: {exc}", exc)

    if mem_ts is not None and redis_ts is not None:
        return max(mem_ts, redis_ts)
    return redis_ts if redis_ts is not None else mem_ts


async def _record_last_event_ts_async(
    user_id: str,
    created_ts: Optional[int],
) -> None:
    """Persist the monotonic max Stripe `event.created` timestamp for `user_id`."""
    if not user_id or not isinstance(created_ts, int) or isinstance(created_ts, bool) or created_ts <= 0:
        return
    now = time.monotonic()
    prev = await _get_last_event_ts_async(user_id)
    effective_ts = max(created_ts, prev) if prev is not None else created_ts
    _stripe_last_event_ts[user_id] = (effective_ts, now + _LAST_EVENT_TS_TTL_SEC)
    _stripe_last_event_ts.move_to_end(user_id)
    _prune_last_event_ts(now)
    if settings.STATE_BACKEND.lower() == "redis" and settings.REDIS_URL:
        from app.services.redis_client import get_redis_client

        try:
            client = get_redis_client()
            if client is not None:
                await client.set(
                    f"dh:stripe_last_ts:{user_id}",
                    str(effective_ts),
                    ex=_REDIS_LAST_EVENT_TS_TTL_SEC,
                )
            else:
                _fail_closed_redis_state(
                    "Redis Stripe last-ts write: Redis client is unavailable"
                )
        except RuntimeError:
            raise
        except Exception as exc:
            logger.warning("Redis Stripe last-ts write failed: %s", exc)
            _fail_closed_redis_state(f"Redis Stripe last-ts write failed: {exc}", exc)


async def _is_stale_event_for_user_async(
    user_id: str,
    event_created: Optional[int],
) -> bool:
    """Return True when `event_created` is strictly older than the last processed event."""
    if event_created is None:
        return False
    last_ts = await _get_last_event_ts_async(user_id)
    return last_ts is not None and event_created < last_ts


def _extract_stripe_price_ids(data_obj: Dict[str, Any]) -> list[str]:
    """Extract Stripe price/plan IDs from checkout `line_items` or subscription `items`."""
    price_ids: list[str] = []
    for container_key in ("items", "line_items"):
        container = data_obj.get(container_key)
        rows = None
        if isinstance(container, dict):
            rows = container.get("data")
        elif isinstance(container, list):
            rows = container
        if isinstance(rows, list):
            for item in rows:
                if not isinstance(item, dict):
                    continue
                price_obj = item.get("price")
                if isinstance(price_obj, dict) and isinstance(price_obj.get("id"), str):
                    price_ids.append(price_obj["id"])
                elif isinstance(price_obj, str):
                    price_ids.append(price_obj)
                plan_obj = item.get("plan")
                if isinstance(plan_obj, dict) and isinstance(plan_obj.get("id"), str):
                    price_ids.append(plan_obj["id"])
    top_plan = data_obj.get("plan")
    if isinstance(top_plan, dict) and isinstance(top_plan.get("id"), str):
        price_ids.append(top_plan["id"])
    return price_ids


def _matches_expected_pro_price(data_obj: Dict[str, Any]) -> bool:
    """Return False when STRIPE_PRO_PRICE_ID is configured and present items do not match."""
    expected_price = (settings.STRIPE_PRO_PRICE_ID or "").strip()
    if not expected_price:
        return True
    price_ids = _extract_stripe_price_ids(data_obj)
    if not price_ids:
        return True
    return expected_price in price_ids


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

    minute_bucket = int(time.time() // 60)
    idempotency_key = f"dh_checkout_{user.id}_{minute_bucket}"
    async with get_saas_http_client("billing", timeout=10.0) as client:
        response = await client.post(
            endpoint,
            data=data,
            auth=(settings.STRIPE_SECRET_KEY, ""),
            # Deterministic per (user_id, minute_bucket) so concurrent clicks
            # or network retries reuse the same Stripe Checkout Session.
            headers={"Idempotency-Key": idempotency_key},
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


def _opt_str(value: Any) -> Optional[str]:
    """Return value when it is a non-empty string, else None."""
    return value if isinstance(value, str) and value else None


async def process_billing_event(db: AsyncSession, event_data: Dict[str, Any]) -> None:
    """Process verified Stripe webhook events and update user subscription status."""
    event_id = _opt_str(event_data.get("id"))
    if await _is_duplicate_stripe_event_async(event_id):
        logger.info("Ignoring duplicate Stripe billing event: %s", event_id)
        return

    event_type = event_data.get("type")
    raw_data = event_data.get("data")
    raw_obj = raw_data.get("object") if isinstance(raw_data, dict) else None
    data_obj: Dict[str, Any] = raw_obj if isinstance(raw_obj, dict) else {}
    raw_created = event_data.get("created")
    event_created: Optional[int] = (
        raw_created
        if isinstance(raw_created, int) and not isinstance(raw_created, bool)
        else None
    )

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

        # Validate checkout session mode and expected Pro price ID when present.
        session_mode = data_obj.get("mode")
        subscription_id = _opt_str(data_obj.get("subscription"))
        if session_mode is not None and session_mode != "subscription":
            logger.warning(
                "Ignoring %s with non-subscription mode=%s",
                event_type,
                session_mode,
            )
            await _mark_stripe_event_processed_async(event_id)
            return
        if session_mode is None and not subscription_id:
            logger.warning(
                "Ignoring %s missing both mode='subscription' and subscription id",
                event_type,
            )
            await _mark_stripe_event_processed_async(event_id)
            return
        if not _matches_expected_pro_price(data_obj):
            logger.warning(
                "Ignoring %s whose line items do not match STRIPE_PRO_PRICE_ID",
                event_type,
            )
            await _mark_stripe_event_processed_async(event_id)
            return

        raw_meta = data_obj.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        user_id = _opt_str(data_obj.get("client_reference_id")) or _opt_str(meta.get("user_id"))
        customer_id = _opt_str(data_obj.get("customer"))

        if user_id:
            result = await db.execute(select(User).where(User.id == user_id))
            user = result.scalar_one_or_none()
            if user:
                if subscription_id and await _is_subscription_terminated_async(subscription_id):
                    logger.info(
                        "Ignoring %s for already-terminated subscription %s (user=%s)",
                        event_type,
                        subscription_id,
                        user.id,
                    )
                    await _mark_stripe_event_processed_async(event_id)
                    return
                if await _is_stale_event_for_user_async(user.id, event_created):
                    logger.info(
                        "Ignoring out-of-order %s (created=%s) for user %s",
                        event_type,
                        event_created,
                        user.id,
                    )
                    await _mark_stripe_event_processed_async(event_id)
                    return
                if (
                    user.stripe_subscription_id
                    and subscription_id
                    and subscription_id != user.stripe_subscription_id
                    and (user.subscription_status or "").strip().lower()
                    not in _NON_ENTITLED_SUBSCRIPTION_STATUSES
                ):
                    logger.warning(
                        "Ignoring %s with subscription %s for user %s (active=%s)",
                        event_type,
                        subscription_id,
                        user.id,
                        user.stripe_subscription_id,
                    )
                    await _mark_stripe_event_processed_async(event_id)
                    return

                user.plan = "pro"
                user.subscription_status = "active"
                if customer_id:
                    user.stripe_customer_id = customer_id
                if subscription_id:
                    user.stripe_subscription_id = subscription_id
                await _commit_plan_change(db, user.id)
                await _record_last_event_ts_async(user.id, event_created)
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
        if not _matches_expected_pro_price(data_obj):
            logger.warning(
                "Ignoring %s whose items do not match STRIPE_PRO_PRICE_ID",
                event_type,
            )
            await _mark_stripe_event_processed_async(event_id)
            return

        customer_id = _opt_str(data_obj.get("customer"))
        raw_status = data_obj.get("status")
        sub_status = raw_status if isinstance(raw_status, str) and raw_status else "active"
        sub_id = _opt_str(data_obj.get("id"))
        raw_meta = data_obj.get("metadata")
        meta_user_id = _opt_str(raw_meta.get("user_id")) if isinstance(raw_meta, dict) else None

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
            # Reject stale/replayed events for already-terminated subscriptions.
            if (
                sub_id
                and sub_status in ("active", "trialing", "past_due")
                and await _is_subscription_terminated_async(sub_id)
            ):
                logger.info(
                    "Ignoring %s for already-terminated subscription %s (user=%s)",
                    event_type,
                    sub_id,
                    user.id,
                )
                await _mark_stripe_event_processed_async(event_id)
                return

            if await _is_stale_event_for_user_async(user.id, event_created):
                logger.info(
                    "Ignoring out-of-order %s (created=%s) for user %s",
                    event_type,
                    event_created,
                    user.id,
                )
                await _mark_stripe_event_processed_async(event_id)
                return

            # A subscription renewal gets a new id. The guard applies to
            # updated AND created events, so a stale or second subscription
            # cannot overwrite an active one; terminal statuses allow replacement.
            if (
                user.stripe_subscription_id
                and sub_id
                and sub_id != user.stripe_subscription_id
                and (user.subscription_status or "").strip().lower()
                not in _NON_ENTITLED_SUBSCRIPTION_STATUSES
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
            if sub_status in ("canceled", "incomplete_expired") and sub_id:
                await _mark_subscription_terminated_async(sub_id)
            await _record_last_event_ts_async(user.id, event_created)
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
        customer_id = _opt_str(data_obj.get("customer"))
        sub_id = _opt_str(data_obj.get("id"))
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
                    await _mark_subscription_terminated_async(sub_id)
                    await _mark_stripe_event_processed_async(event_id)
                    return

                prev_sub_id = user.stripe_subscription_id
                user.plan = "free"
                user.subscription_status = "canceled"
                user.stripe_subscription_id = None
                await _commit_plan_change(db, user.id)
                await _mark_subscription_terminated_async(sub_id)
                if prev_sub_id and prev_sub_id != sub_id:
                    await _mark_subscription_terminated_async(prev_sub_id)
                await _record_last_event_ts_async(user.id, event_created)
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
        customer_id = _opt_str(data_obj.get("customer"))
        invoice_sub = _opt_str(data_obj.get("subscription"))
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user:
                if invoice_sub and await _is_subscription_terminated_async(invoice_sub):
                    await _mark_stripe_event_processed_async(event_id)
                    return
                if await _is_stale_event_for_user_async(user.id, event_created):
                    await _mark_stripe_event_processed_async(event_id)
                    return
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
                await _record_last_event_ts_async(user.id, event_created)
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
        customer_id = _opt_str(data_obj.get("customer"))
        invoice_sub = _opt_str(data_obj.get("subscription"))
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user and (not user.stripe_subscription_id or not invoice_sub or invoice_sub == user.stripe_subscription_id):
                if invoice_sub and await _is_subscription_terminated_async(invoice_sub):
                    await _mark_stripe_event_processed_async(event_id)
                    return
                if await _is_stale_event_for_user_async(user.id, event_created):
                    await _mark_stripe_event_processed_async(event_id)
                    return
                if (user.subscription_status or "").lower() == "past_due":
                    old_plan = user.plan
                    user.subscription_status = "active"
                    user.plan = "pro"
                    await _commit_plan_change(db, user.id)
                    await _record_last_event_ts_async(user.id, event_created)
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
        customer_id = _opt_str(data_obj.get("customer"))
        charge_id = _opt_str(data_obj.get("id"))
        is_full_refund = bool(data_obj.get("refunded"))
        if customer_id:
            result = await db.execute(select(User).where(User.stripe_customer_id == customer_id))
            user = result.scalar_one_or_none()
            if user and is_full_refund:
                charge_invoice = data_obj.get("invoice")
                raw_charge_meta = data_obj.get("metadata")
                charge_meta = raw_charge_meta if isinstance(raw_charge_meta, dict) else {}
                charge_sub = (
                    _opt_str(data_obj.get("subscription"))
                    or (
                        _opt_str(charge_invoice.get("subscription"))
                        if isinstance(charge_invoice, dict)
                        else None
                    )
                    or _opt_str(charge_meta.get("subscription_id"))
                )
                invoice_customer = (
                    _opt_str(charge_invoice.get("customer"))
                    if isinstance(charge_invoice, dict)
                    else None
                )
                meta_user_id = _opt_str(charge_meta.get("user_id"))

                ownership_valid = True
                if meta_user_id and meta_user_id != user.id:
                    logger.warning(
                        "Ignoring charge.refunded %s: metadata user_id=%s != user %s",
                        data_obj.get("id"),
                        meta_user_id,
                        user.id,
                    )
                    ownership_valid = False
                elif invoice_customer and invoice_customer != user.stripe_customer_id:
                    logger.warning(
                        "Ignoring charge.refunded %s: invoice customer=%s != user customer=%s",
                        data_obj.get("id"),
                        invoice_customer,
                        user.stripe_customer_id,
                    )
                    ownership_valid = False
                elif "invoice" in data_obj and charge_invoice is None and not charge_sub:
                    logger.info(
                        "Ignoring charge.refunded %s without subscription or invoice binding",
                        data_obj.get("id"),
                    )
                    ownership_valid = False
                elif (
                    user.stripe_subscription_id
                    and charge_sub
                    and charge_sub != user.stripe_subscription_id
                ):
                    logger.info(
                        "Ignoring charge.refunded %s for non-active subscription %s (active=%s)",
                        data_obj.get("id"),
                        charge_sub,
                        user.stripe_subscription_id,
                    )
                    ownership_valid = False
                elif await _is_stale_event_for_user_async(user.id, event_created):
                    logger.info(
                        "Ignoring stale charge.refunded %s (created=%s) for user %s",
                        data_obj.get("id"),
                        event_created,
                        user.id,
                    )
                    ownership_valid = False

                if ownership_valid:
                    prev_sub_id = user.stripe_subscription_id
                    user.plan = "free"
                    user.subscription_status = "canceled"
                    user.stripe_subscription_id = None
                    await _commit_plan_change(db, user.id)
                    if prev_sub_id:
                        await _mark_subscription_terminated_async(prev_sub_id)
                    if charge_sub and charge_sub != prev_sub_id:
                        await _mark_subscription_terminated_async(charge_sub)
                    await _record_last_event_ts_async(user.id, event_created)
            record_audit_event(
                event_type="billing.charge_refunded",
                actor_user_id=user.id if user else None,
                actor_email=user.email if user else None,
                resource_type="charge",
                resource_id=charge_id,
                details={"amount_refunded": data_obj.get("amount_refunded"), "full_refund": is_full_refund},
            )
            logger.info("Charge %s refunded (full=%s).", charge_id, is_full_refund)

    # Mark processed on every path, so a Stripe retry of a handled event stays
    # a no-op within the cache TTL.
    await _mark_stripe_event_processed_async(event_id)
