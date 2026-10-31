import hashlib
import hmac
import time
from typing import Optional


def compute_deadhook_signature(payload: bytes, secret: str, timestamp: int) -> str:
    """Calculate the HMAC-SHA256 signature for payload bytes and timestamp."""
    message = f"t={timestamp}.".encode("utf-8") + payload
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def generate_deadhook_signature(
    payload: bytes,
    secret: str,
    timestamp: Optional[int] = None,
) -> str:
    """Generate the formatted X-DeadHook-Signature header value."""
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
    """Verify an incoming X-DeadHook-Signature header against payload bytes.
    
    Returns True if the signature matches and timestamp is within tolerance window.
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

    current_time = int(time.time())
    if abs(current_time - timestamp) > tolerance_sec:
        return False

    expected_sig = compute_deadhook_signature(payload, secret, timestamp)
    return hmac.compare_digest(expected_sig, elements["v1"])
