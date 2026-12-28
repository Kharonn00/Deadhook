"""Inbound webhook deduplication and idempotency engine.

Extracts idempotency keys from provider headers, JSON payload paths, or
SHA-256 payload digests. Maintains an atomic sliding-window store to detect
and reject duplicate webhook deliveries before downstream dispatch.
"""

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs

from fastapi import HTTPException, status

from app.config import settings
from app.services.provider import (
    MAX_TWILIO_FORM_FIELDS,
    PROVIDER_GITHUB,
    PROVIDER_SHOPIFY,
    PROVIDER_STRIPE,
    PROVIDER_TWILIO,
    _get_header,
)

logger = logging.getLogger(__name__)

# Bound the idempotency key length. An unbounded key would let an emitter
# grow Redis keys and process memory without limit.
MAX_KEY_LENGTH = 255
DEFAULT_MAX_CACHE_ENTRIES = 50000
DEFAULT_MAX_ENTRIES_PER_ENDPOINT = 2000


class DeduplicationUnavailableError(HTTPException, RuntimeError):
    """Raised when distributed Redis deduplication fails closed outside DEBUG."""

    def __init__(self, detail: str = "Deduplication backend temporarily unavailable.") -> None:
        HTTPException.__init__(
            self,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=detail,
        )
        RuntimeError.__init__(self, detail)

# Removes a reservation only when it still belongs to the calling event.
# This prevents a failed request from deleting another request's reservation.
LUA_RELEASE_RESERVATION = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def _dedup_redis_key(endpoint_id: str, idempotency_key: str) -> str:
    """Builds the distributed reservation key for one endpoint and key."""
    return f"deadhook:dedup:{endpoint_id}:{idempotency_key}"


async def _get_dedup_redis_client():
    """Returns the active Redis client, or None when Redis is not enabled."""
    if (
        getattr(settings, "STATE_BACKEND", "memory").lower() != "redis"
        and getattr(settings, "QUEUE_BACKEND", "builtin").lower() != "redis"
    ):
        return None

    try:
        from app.services.redis_client import get_redis_client
        client = get_redis_client()
        if client is not None:
            return client
    except Exception:
        pass

    from app.services.queue import get_queue_broker

    broker = get_queue_broker()
    return getattr(broker, "_client", None) or getattr(broker, "_redis", None)


def _extract_json_path(data: Any, path: str) -> Optional[str]:
    """Traverses a parsed JSON structure using dot-separated notation.

    Returns the target scalar value as a string, or None if the path does not exist.
    """
    if not path or data is None:
        return None

    parts = [p for p in path.strip().split(".") if p]
    if not parts:
        return None

    curr = data
    for part in parts:
        if isinstance(curr, dict) and part in curr:
            curr = curr[part]
        elif isinstance(curr, list) and part.isascii() and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(curr):
                curr = curr[idx]
            else:
                return None
        else:
            return None

    if curr is not None and not isinstance(curr, (dict, list)) and str(curr).strip():
        return str(curr).strip()[:MAX_KEY_LENGTH]
    return None


def extract_idempotency_key(
    provider: str,
    headers: Dict[str, Any],
    payload: bytes,
    custom_header: Optional[str] = None,
    json_path: Optional[str] = None,
    use_payload_hash: bool = False,
) -> Optional[str]:
    """Resolves a unique idempotency key for an incoming webhook.

    Resolution order:
    1. Custom HTTP header configured on the endpoint.
    2. Custom JSON path configured on the endpoint.
    3. Provider-specific default header or payload identifier.
    4. SHA-256 payload digest if use_payload_hash is True.
    """
    headers = headers or {}

    # 1. Check user-configured custom header
    if custom_header and custom_header.strip():
        val = _get_header(headers, custom_header.strip())
        if val and val.strip():
            return val.strip()[:MAX_KEY_LENGTH]

    # Helper to parse JSON once on demand
    parsed_json: Any = None
    json_parsed_attempted = False

    def get_json() -> Any:
        nonlocal parsed_json, json_parsed_attempted
        if not json_parsed_attempted:
            json_parsed_attempted = True
            if payload:
                try:
                    parsed_json = json.loads(payload.decode("utf-8"))
                except Exception:
                    parsed_json = None
        return parsed_json

    # 2. Check user-configured JSON path
    if json_path and json_path.strip():
        extracted = _extract_json_path(get_json(), json_path.strip())
        if extracted:
            return extracted

    # 3. Check provider-native identifiers
    norm_provider = (provider or "generic").lower()

    if norm_provider == PROVIDER_STRIPE:
        data = get_json()
        if isinstance(data, dict):
            stripe_id = data.get("id")
            if stripe_id and isinstance(stripe_id, (str, int)):
                return str(stripe_id).strip()[:MAX_KEY_LENGTH]

    elif norm_provider == PROVIDER_GITHUB:
        gh_delivery = _get_header(headers, "x-github-delivery")
        if gh_delivery and gh_delivery.strip():
            return gh_delivery.strip()[:MAX_KEY_LENGTH]

    elif norm_provider == PROVIDER_SHOPIFY:
        shopify_id = _get_header(headers, "x-shopify-webhook-id")
        if shopify_id and shopify_id.strip():
            return shopify_id.strip()[:MAX_KEY_LENGTH]
        data = get_json()
        if isinstance(data, dict) and data.get("id"):
            return str(data["id"]).strip()[:MAX_KEY_LENGTH]

    elif norm_provider == PROVIDER_TWILIO:
        for hdr in ("i-twilio-idempotency-token", "twilio-request-id"):
            tw_hdr = _get_header(headers, hdr)
            if tw_hdr and tw_hdr.strip():
                return tw_hdr.strip()[:MAX_KEY_LENGTH]
        if payload:
            # Twilio sends application/x-www-form-urlencoded, not JSON. The
            # SID fields are the provider's idempotency identifiers. Bound the
            # field count so a large '&'-packed body cannot stall the loop.
            try:
                if payload.count(b"&") > MAX_TWILIO_FORM_FIELDS:
                    return None
                form_data = parse_qs(
                    payload.decode("utf-8", errors="replace"),
                    max_num_fields=MAX_TWILIO_FORM_FIELDS,
                )
                for sid_key in ("MessageSid", "CallSid", "SmsSid"):
                    if sid_key in form_data and form_data[sid_key]:
                        val = form_data[sid_key][0].strip()
                        if val:
                            return val[:MAX_KEY_LENGTH]
            except Exception:
                pass

    # Standard generic headers fallback
    for std_header in (
        "idempotency-key",
        "x-idempotency-key",
        "x-webhook-id",
        "x-delivery-id",
        "x-request-id",
        "stripe-event-id",
        "x-github-delivery",
        "x-shopify-webhook-id",
    ):
        hdr_val = _get_header(headers, std_header)
        if hdr_val and hdr_val.strip():
            return hdr_val.strip()[:MAX_KEY_LENGTH]

    # Generic JSON top-level id fallback
    data = get_json()
    if isinstance(data, dict):
        for field in ("id", "event_id", "webhook_id", "delivery_id"):
            val = data.get(field)
            if val is not None and not isinstance(val, (dict, list)) and str(val).strip():
                return str(val).strip()[:MAX_KEY_LENGTH]

    # 4. Optional SHA-256 payload digest
    if use_payload_hash and payload is not None:
        digest = hashlib.sha256(payload).hexdigest()
        return f"sha256:{digest}"

    return None


class DeduplicationStore:
    """Atomic sliding-window store for webhook idempotency keys.

    Uses bounded in-memory OrderedDict storage with asyncio.Lock synchronization.
    Supports distributed Redis SET NX EX when the Redis queue broker is active.
    """

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        max_entries_per_endpoint: int = DEFAULT_MAX_ENTRIES_PER_ENDPOINT,
    ):
        self._max_entries = max(100, max_entries)
        self._max_entries_per_endpoint = max(
            1, min(int(max_entries_per_endpoint), self._max_entries)
        )
        self._entries: OrderedDict[str, Tuple[float, str]] = OrderedDict()
        self._endpoint_keys: Dict[str, OrderedDict[str, None]] = {}
        self._lock = asyncio.Lock()
        self._ops_count = 0

    def _remove_entry_locked(
        self,
        composite_key: str,
        endpoint_id: Optional[str] = None,
    ) -> None:
        """Remove a key from both global and per-endpoint maps under self._lock."""
        self._entries.pop(composite_key, None)
        ep_id = (
            endpoint_id
            if endpoint_id is not None
            else composite_key.split(":", 1)[0]
        )
        ep_bucket = self._endpoint_keys.get(ep_id)
        if ep_bucket is not None:
            ep_bucket.pop(composite_key, None)
            if not ep_bucket:
                self._endpoint_keys.pop(ep_id, None)

    def _evict_expired_for_endpoint_locked(self, endpoint_id: str, now: float) -> None:
        """Remove expired entries belonging to one endpoint under self._lock."""
        ep_bucket = self._endpoint_keys.get(endpoint_id)
        if not ep_bucket:
            return
        expired = []
        for k in list(ep_bucket.keys()):
            entry = self._entries.get(k)
            if entry is None or now >= entry[0]:
                expired.append(k)
        for k in expired:
            self._remove_entry_locked(k, endpoint_id=endpoint_id)

    async def check_and_record(
        self,
        endpoint_id: str,
        idempotency_key: str,
        window_sec: int,
        event_id: str,
    ) -> Tuple[bool, Optional[str]]:
        """Atomically checks if an idempotency key exists within the time window.

        If the key does not exist or has expired, records the new event_id and returns (False, None).
        If the key is active within the window, returns (True, original_event_id).
        """
        safe_window = max(1, int(window_sec or 300))

        # Check Redis if distributed state or queue broker is enabled
        state_is_redis = getattr(settings, "STATE_BACKEND", "memory").lower() == "redis"
        queue_is_redis = getattr(settings, "QUEUE_BACKEND", "builtin").lower() == "redis"
        if state_is_redis or queue_is_redis:
            try:
                redis_client = await _get_dedup_redis_client()
                if redis_client is not None:
                    redis_key = _dedup_redis_key(endpoint_id, idempotency_key)
                    # SET NX EX is one atomic operation. Two workers that
                    # check the same key at the same instant cannot both win.
                    was_set = await redis_client.set(redis_key, event_id, nx=True, ex=safe_window)
                    if was_set:
                        return False, None
                    existing_id = await redis_client.get(redis_key)
                    if isinstance(existing_id, bytes):
                        existing_id = existing_id.decode("utf-8", errors="replace")
                    return True, str(existing_id) if existing_id else None
                if state_is_redis and not getattr(settings, "DEBUG", False):
                    raise DeduplicationUnavailableError(
                        "Distributed deduplication backend is unavailable."
                    )
            except DeduplicationUnavailableError:
                raise
            except Exception as exc:
                if state_is_redis and not getattr(settings, "DEBUG", False):
                    logger.error(
                        "Redis deduplication check failed outside DEBUG (failing closed): %s",
                        exc,
                    )
                    raise DeduplicationUnavailableError(
                        "Distributed deduplication backend is unavailable."
                    ) from exc
                logger.warning(f"Redis deduplication check failed, falling back to local memory: {exc}")

        composite_key = f"{endpoint_id}:{idempotency_key}"

        async with self._lock:
            now = time.monotonic()
            self._ops_count += 1

            if self._ops_count >= 200:
                self._evict_expired(now)
                self._ops_count = 0

            existing = self._entries.get(composite_key)
            if existing is not None:
                expiry, original_event_id = existing
                if now < expiry:
                    return True, original_event_id
                # Expired entry: remove it
                self._remove_entry_locked(composite_key, endpoint_id=endpoint_id)

            # Enforce per-endpoint capacity first so one noisy tenant cannot
            # FIFO-evict another tenant's live deduplication reservations.
            ep_bucket = self._endpoint_keys.get(endpoint_id)
            if ep_bucket is not None and len(ep_bucket) >= self._max_entries_per_endpoint:
                self._evict_expired_for_endpoint_locked(endpoint_id, now)
                ep_bucket = self._endpoint_keys.get(endpoint_id)
                while (
                    ep_bucket is not None
                    and len(ep_bucket) >= self._max_entries_per_endpoint
                ):
                    oldest_key, _ = ep_bucket.popitem(last=False)
                    self._entries.pop(oldest_key, None)
                    if not ep_bucket:
                        self._endpoint_keys.pop(endpoint_id, None)
                        ep_bucket = None

            # Enforce hard global capacity limit. Sweep expired entries first;
            # if still full, fairly evict the oldest entry from the endpoint
            # holding the largest share of keys.
            if len(self._entries) >= self._max_entries:
                self._evict_expired(now)
            while len(self._entries) >= self._max_entries:
                if self._endpoint_keys:
                    heaviest_ep, heaviest_bucket = max(
                        self._endpoint_keys.items(),
                        key=lambda item: len(item[1]),
                    )
                    oldest_key, _ = heaviest_bucket.popitem(last=False)
                    self._entries.pop(oldest_key, None)
                    if not heaviest_bucket:
                        self._endpoint_keys.pop(heaviest_ep, None)
                else:
                    self._entries.popitem(last=False)

            self._entries[composite_key] = (now + float(safe_window), event_id)
            self._endpoint_keys.setdefault(endpoint_id, OrderedDict())[composite_key] = None
            return False, None

    async def release(self, endpoint_id: str, idempotency_key: str, event_id: str) -> None:
        """Revokes a reservation that the calling request created.

        The reservation is removed only when it still maps to event_id. Call
        this method when the request did not store its event. Without the
        release, a later legitimate retry is rejected as a duplicate of an
        event that does not exist.
        """
        if (
            getattr(settings, "STATE_BACKEND", "memory").lower() == "redis"
            or getattr(settings, "QUEUE_BACKEND", "builtin").lower() == "redis"
        ):
            try:
                redis_client = await _get_dedup_redis_client()
                if redis_client is not None:
                    await redis_client.eval(
                        LUA_RELEASE_RESERVATION,
                        1,
                        _dedup_redis_key(endpoint_id, idempotency_key),
                        event_id,
                    )
            except Exception as exc:
                logger.warning(f"Redis deduplication release failed: {exc}")

        composite_key = f"{endpoint_id}:{idempotency_key}"
        async with self._lock:
            existing = self._entries.get(composite_key)
            if existing is not None and existing[1] == event_id:
                self._remove_entry_locked(composite_key, endpoint_id=endpoint_id)

    def _evict_expired(self, now: float) -> None:
        """Removes expired entries from the in-memory sliding window."""
        expired_keys = [
            k for k, (expiry, _) in self._entries.items()
            if now >= expiry
        ]
        for k in expired_keys:
            self._remove_entry_locked(k)

    async def clear(self, endpoint_id: Optional[str] = None) -> None:
        """Clears cached idempotency keys globally or for a specific endpoint."""
        if (
            getattr(settings, "STATE_BACKEND", "memory").lower() == "redis"
            or getattr(settings, "QUEUE_BACKEND", "builtin").lower() == "redis"
        ):
            try:
                redis_client = await _get_dedup_redis_client()
                if redis_client is not None:
                    match_pattern = (
                        f"deadhook:dedup:{endpoint_id}:*"
                        if endpoint_id
                        else "deadhook:dedup:*"
                    )
                    keys = []
                    async for k in redis_client.scan_iter(match=match_pattern):
                        keys.append(k)
                    if keys:
                        await redis_client.delete(*keys)
            except Exception as exc:
                logger.error("Redis deduplication clear failed: %s", exc)

        async with self._lock:
            if endpoint_id is None:
                self._entries.clear()
                self._endpoint_keys.clear()
            else:
                ep_bucket = self._endpoint_keys.pop(endpoint_id, None)
                if ep_bucket:
                    for k in ep_bucket:
                        self._entries.pop(k, None)
                prefix = f"{endpoint_id}:"
                to_remove = [k for k in self._entries if k.startswith(prefix)]
                for k in to_remove:
                    self._entries.pop(k, None)


# Global singleton deduplication store
deduplication_store = DeduplicationStore()
