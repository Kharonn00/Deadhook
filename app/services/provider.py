import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

PROVIDER_GENERIC = "generic"
PROVIDER_STRIPE = "stripe"
PROVIDER_SHOPIFY = "shopify"
PROVIDER_GITHUB = "github"

SUPPORTED_PROVIDERS = {
    PROVIDER_GENERIC,
    PROVIDER_STRIPE,
    PROVIDER_SHOPIFY,
    PROVIDER_GITHUB,
}


def _get_header(headers: Dict[str, Any], key: str) -> Optional[str]:
    """Looks up a header key case-insensitively."""
    key_lower = key.lower()
    for k, v in headers.items():
        if k.lower() == key_lower:
            return str(v)
    return None


def detect_provider(headers: Dict[str, Any]) -> str:
    """Detects webhook provider from incoming HTTP headers."""
    if not headers:
        return PROVIDER_GENERIC

    # Stripe signature header
    if _get_header(headers, "stripe-signature"):
        return PROVIDER_STRIPE

    # Shopify headers
    if _get_header(headers, "x-shopify-hmac-sha256") or _get_header(headers, "x-shopify-topic"):
        return PROVIDER_SHOPIFY

    # GitHub headers
    if _get_header(headers, "x-hub-signature-256") or _get_header(headers, "x-github-event"):
        return PROVIDER_GITHUB

    return PROVIDER_GENERIC


def verify_provider_signature(
    provider: str,
    payload: bytes,
    headers: Dict[str, Any],
    secret: str,
) -> bool:
    """Verifies cryptographic signature for supported webhook providers.

    Uses hmac.compare_digest to prevent timing attacks.
    """
    if not secret:
        return False

    secret_bytes = secret.encode("utf-8")

    if provider == PROVIDER_STRIPE:
        sig_header = _get_header(headers, "stripe-signature")
        if not sig_header:
            return False

        timestamp = None
        signatures = []
        for item in sig_header.split(","):
            item = item.strip()
            if item.startswith("t="):
                timestamp = item[2:]
            elif item.startswith("v1="):
                signatures.append(item[3:])

        if not timestamp or not signatures:
            return False

        # Verify timestamp is within 300-second tolerance window
        try:
            ts_int = int(timestamp)
            current_ts = int(time.time())
            if abs(current_ts - ts_int) > 300:
                logger.warning(f"Stripe signature timestamp rejected (skew > 300s): {timestamp}")
                return False
        except (ValueError, TypeError):
            return False

        signed_payload = f"{timestamp}.".encode("utf-8") + payload
        expected_sig = hmac.new(secret_bytes, signed_payload, hashlib.sha256).hexdigest()

        return any(hmac.compare_digest(expected_sig, sig) for sig in signatures)

    elif provider == PROVIDER_SHOPIFY:
        sig_header = _get_header(headers, "x-shopify-hmac-sha256")
        if not sig_header:
            return False

        calculated_mac = hmac.new(secret_bytes, payload, hashlib.sha256).digest()
        expected_sig = base64.b64encode(calculated_mac).decode("utf-8")

        return hmac.compare_digest(expected_sig, sig_header.strip())

    elif provider == PROVIDER_GITHUB:
        sig_header = _get_header(headers, "x-hub-signature-256")
        if not sig_header:
            return False

        expected_sig = "sha256=" + hmac.new(secret_bytes, payload, hashlib.sha256).hexdigest()

        return hmac.compare_digest(expected_sig, sig_header.strip())

    # Fail closed for unsupported or generic provider when a secret was supplied
    return False


def extract_event_type(
    provider: str,
    headers: Dict[str, Any],
    payload: bytes,
) -> Optional[str]:
    """Extracts human-readable event type based on provider standards."""
    if provider == PROVIDER_STRIPE:
        try:
            data = json.loads(payload.decode("utf-8"))
            return data.get("type")
        except Exception:
            return "stripe.event"

    elif provider == PROVIDER_SHOPIFY:
        topic = _get_header(headers, "x-shopify-topic")
        if topic:
            return topic
        try:
            data = json.loads(payload.decode("utf-8"))
            return data.get("topic")
        except Exception:
            return "shopify.event"

    elif provider == PROVIDER_GITHUB:
        event = _get_header(headers, "x-github-event")
        if event:
            action = None
            try:
                data = json.loads(payload.decode("utf-8"))
                action = data.get("action")
            except Exception:
                pass
            return f"{event}.{action}" if action else event
        return "github.event"

    # Generic fallback: inspect JSON payload
    try:
        data = json.loads(payload.decode("utf-8"))
        if isinstance(data, dict):
            return data.get("event") or data.get("type") or data.get("action")
    except Exception:
        pass

    return None
