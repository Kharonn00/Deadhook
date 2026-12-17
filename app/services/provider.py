"""Inbound webhook signature verification and event type extraction.

Verifies HMAC signatures for Stripe, Shopify, GitHub, and Twilio payloads, and
maps provider headers to a readable event type for routing.
"""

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
PROVIDER_TWILIO = "twilio"

# Bound Twilio form parameter parsing to prevent pre-auth event-loop CPU DoS (H-6).
MAX_TWILIO_FORM_FIELDS = 1000

SUPPORTED_PROVIDERS = {
    PROVIDER_GENERIC,
    PROVIDER_STRIPE,
    PROVIDER_SHOPIFY,
    PROVIDER_GITHUB,
    PROVIDER_TWILIO,
}


def _get_header(headers: Dict[str, Any], key: str) -> Optional[str]:
    """Looks up a header key case-insensitively."""
    key_lower = key.lower()
    for k, v in headers.items():
        if k.lower() == key_lower:
            return str(v)
    return None


def detect_provider(headers: Dict[str, Any]) -> str:
    """Detects webhook provider from incoming HTTP headers.

    Detection only picks the verifier; verification still decides trust. A
    provider header wins over the generic path.
    """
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

    # Twilio signature header
    if _get_header(headers, "x-twilio-signature"):
        return PROVIDER_TWILIO

    return PROVIDER_GENERIC


def verify_twilio_signature(
    secret: str,
    url: str,
    payload: bytes,
    headers: Dict[str, Any],
) -> bool:
    """Verifies Twilio webhook signature using HMAC-SHA1.

    Twilio signs the full destination URL concatenated with alphabetically sorted
    POST parameters (key + value).
    """
    if not secret or not url:
        return False

    sig_header = _get_header(headers, "x-twilio-signature")
    if not sig_header:
        return False

    from urllib.parse import parse_qs, parse_qsl, urlsplit

    raw_content_type = _get_header(headers, "content-type") or ""
    media_type = raw_content_type.split(";", 1)[0].strip().lower()
    is_form = media_type == "application/x-www-form-urlencoded" or (
        not media_type
        and bool(payload)
        and not payload.strip().startswith((b"{", b"["))
        and b"=" in payload
    )

    # Twilio signs alphabetically sorted form parameters. For non-form / JSON
    # payloads, Twilio signs the URL including `?bodySHA256=<hex_sha256>` and
    # the verifier MUST authenticate the raw payload against `bodySHA256`.
    params = []
    if payload:
        if is_form:
            # Reject excessive form fields before parse_qsl/sorted to prevent CPU DoS.
            if payload.count(b"&") > MAX_TWILIO_FORM_FIELDS:
                logger.warning("Twilio signature rejected: form parameter count exceeds limit")
                return False
            try:
                params = parse_qsl(
                    payload.decode("utf-8", errors="replace"),
                    keep_blank_values=True,
                    max_num_fields=MAX_TWILIO_FORM_FIELDS,
                )
            except Exception:
                return False
            if len(params) > MAX_TWILIO_FORM_FIELDS:
                return False
        else:
            query_vals = parse_qs(urlsplit(url).query, keep_blank_values=True).get(
                "bodySHA256"
            )
            if not query_vals or len(query_vals) != 1 or not query_vals[0].strip():
                return False
            expected_body_sha = hashlib.sha256(payload).hexdigest()
            if not hmac.compare_digest(
                expected_body_sha, query_vals[0].strip().lower()
            ):
                return False
    else:
        query_vals = parse_qs(urlsplit(url).query, keep_blank_values=True).get(
            "bodySHA256"
        )
        if query_vals:
            if len(query_vals) != 1 or not query_vals[0].strip():
                return False
            expected_body_sha = hashlib.sha256(b"").hexdigest()
            if not hmac.compare_digest(
                expected_body_sha, query_vals[0].strip().lower()
            ):
                return False

    # Sort parameters alphabetically by key name
    sorted_params = sorted(params, key=lambda kv: kv[0])
    param_string = "".join(k + v for k, v in sorted_params)

    # Test candidate URLs (handles SSL termination proxies converting https -> http)
    urls_to_test = [url]
    if url.startswith("http://"):
        urls_to_test.append(url.replace("http://", "https://", 1))
    elif url.startswith("https://"):
        urls_to_test.append(url.replace("https://", "http://", 1))

    secret_bytes = secret.encode("utf-8")
    for test_url in urls_to_test:
        data_to_sign = (test_url + param_string).encode("utf-8")
        expected_mac = hmac.new(secret_bytes, data_to_sign, hashlib.sha1).digest()
        expected_sig = base64.b64encode(expected_mac).decode("utf-8")
        if hmac.compare_digest(expected_sig, sig_header.strip()):
            return True

    return False


def verify_provider_signature(
    provider: str,
    payload: bytes,
    headers: Dict[str, Any],
    secret: str,
    url: Optional[str] = None,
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

        # The 300-second window bounds replay of a captured signature, because
        # the signed payload is only valid near its timestamp.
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

    elif provider == PROVIDER_TWILIO:
        return verify_twilio_signature(
            secret=secret,
            url=url or "",
            payload=payload,
            headers=headers,
        )

    # Fail closed for unsupported or generic provider when a secret was supplied.
    # An unknown provider has no known signing scheme, so no signature can pass.
    return False


def extract_event_type(
    provider: Optional[str],
    headers: Dict[str, Any],
    payload: bytes,
) -> Optional[str]:
    """Extracts human-readable event type based on provider standards.

    Every parse sits in a try block, so a malformed payload still routes to the
    endpoint with a stable fallback type.
    """
    norm_provider = (provider or PROVIDER_GENERIC).lower()

    if norm_provider == PROVIDER_STRIPE:
        try:
            data = json.loads(payload.decode("utf-8"))
            val = data.get("type") if isinstance(data, dict) else None
            return val if isinstance(val, str) and val else "stripe.event"
        except Exception:
            return "stripe.event"

    elif norm_provider == PROVIDER_SHOPIFY:
        topic = _get_header(headers, "x-shopify-topic")
        if topic:
            return topic
        try:
            data = json.loads(payload.decode("utf-8"))
            val = data.get("topic") if isinstance(data, dict) else None
            return val if isinstance(val, str) and val else "shopify.event"
        except Exception:
            return "shopify.event"

    elif norm_provider == PROVIDER_GITHUB:
        event = _get_header(headers, "x-github-event")
        if event:
            action = None
            try:
                data = json.loads(payload.decode("utf-8"))
                raw_action = data.get("action") if isinstance(data, dict) else None
                if isinstance(raw_action, str) and raw_action:
                    action = raw_action
            except Exception:
                pass
            return f"{event}.{action}" if action else event
        return "github.event"

    elif norm_provider == PROVIDER_TWILIO:
        try:
            if payload and payload.count(b"&") <= MAX_TWILIO_FORM_FIELDS:
                from urllib.parse import parse_qs
                form_data = parse_qs(
                    payload.decode("utf-8", errors="replace"),
                    max_num_fields=MAX_TWILIO_FORM_FIELDS,
                )
                for key in ["MessageStatus", "CallStatus", "SmsStatus", "EventType"]:
                    if key in form_data and form_data[key]:
                        return f"twilio.{key.lower()}.{form_data[key][0]}"
        except Exception:
            pass
        return "twilio.webhook"

    # Generic event headers
    for hdr in ("x-event-type", "x-webhook-event", "x-event"):
        hdr_val = _get_header(headers, hdr)
        if hdr_val:
            return hdr_val

    # Generic fallback: inspect JSON payload
    try:
        data = json.loads(payload.decode("utf-8"))
        if isinstance(data, dict):
            event_name = data.get("event") or data.get("type") or data.get("action")
            if event_name and isinstance(event_name, str):
                return event_name
    except Exception:
        pass

    return None
