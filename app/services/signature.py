"""HMAC-SHA256 signing and verification for the X-DeadHook-Signature header."""

import hashlib
import hmac
import time
from typing import Optional


def compute_deadhook_signature(payload: bytes, secret: str, timestamp: int) -> str:
    """Compute the HMAC-SHA256 signature for payload bytes and a timestamp.

    Args:
        payload: Raw payload bytes.
        secret: Signing secret.
        timestamp: Unix time in seconds. The signed message includes it.

    Returns:
        The hex digest of the signature.
    """
    message = f"t={timestamp}.".encode("utf-8") + payload
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def generate_deadhook_signature(
    payload: bytes,
    secret: str,
    timestamp: Optional[int] = None,
) -> str:
    """Create the X-DeadHook-Signature header value.

    Args:
        payload: Raw payload bytes.
        secret: Signing secret.
        timestamp: Unix time in seconds. Use the current time when None.

    Returns:
        The header value in the format `t=<timestamp>,v1=<digest>`.
    """
    if timestamp is None:
        timestamp = int(time.time())
    sig_hash = compute_deadhook_signature(payload, secret, timestamp)
    return f"t={timestamp},v1={sig_hash}"


def verify_deadhook_signature(
    payload: bytes,
    signature_header: str,
    secret: str,
    tolerance_sec: int = 300,
) -> bool:
    """Verify an X-DeadHook-Signature header against payload bytes.

    Args:
        payload: Raw payload bytes.
        signature_header: Header value in the format `t=<timestamp>,v1=<digest>`.
        secret: Signing secret.
        tolerance_sec: Maximum allowed age difference in seconds.

    Returns:
        True when the signature matches and the timestamp is inside the
        tolerance window. False in all other cases.
    """
    if not signature_header or not secret:
        return False

    elements = {}
    for part in signature_header.split(","):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            elements[k] = v

    if "t" not in elements or "v1" not in elements:
        return False

    try:
        timestamp = int(elements["t"])
    except ValueError:
        return False

    # Reject old timestamps to stop replay of captured signatures.
    current_time = int(time.time())
    if abs(current_time - timestamp) > tolerance_sec:
        return False

    # Use a constant-time comparison to prevent timing attacks.
    expected_sig = compute_deadhook_signature(payload, secret, timestamp)
    return hmac.compare_digest(expected_sig, elements["v1"])
