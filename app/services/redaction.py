"""Redaction helpers for stored request metadata.

DeadHook forwards stored query parameters to the destination. Redaction is a
read-time operation, so delivery keeps the original values.

Redaction is deny-by-key-pattern, not a two-entry denylist. A new credential
parameter name must not leak because someone forgot to add it to a list.
"""

from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "[redacted]"

# A key is sensitive when it equals one of these names.
_SENSITIVE_KEYS = {
    "auth",
    "authorization",
    "bearer",
    "cookie",
    "key",
    "proxy_authorization",
    "set_cookie",
    "sig",
}

# A key is sensitive when it contains one of these parts.
_SENSITIVE_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "credential",
    "signature",
    "private_key",
    "access_key",
)


def is_sensitive_key(key: str) -> bool:
    """Return True when a query parameter name can carry a credential."""
    # Header and query names vary in case and separator. The match
    # normalizes hyphens and ignores case, so one list covers both.
    # The substring test also matches benign keys. A false positive hides
    # one value; a false negative leaks a credential.
    normalized = key.strip().lower().replace("-", "_")
    if not normalized:
        return False
    if normalized in _SENSITIVE_KEYS:
        return True
    return any(part in normalized for part in _SENSITIVE_PARTS)


def redact_query_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of query parameters with sensitive values masked."""
    if not params:
        return {}
    return {
        str(key): (REDACTED if is_sensitive_key(str(key)) else value)
        for key, value in params.items()
    }


def redact_headers(headers: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a copy of HTTP headers with sensitive values masked."""
    if not headers:
        return {}
    return {
        str(key): (REDACTED if is_sensitive_key(str(key)) else value)
        for key, value in headers.items()
    }


def redact_url_query(url: str | None) -> str:
    """Return a URL with sensitive query parameter values masked."""
    if not url:
        return ""
    try:
        parsed = urlsplit(url)
        if not parsed.query:
            return url
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        redacted_pairs = [
            (k, REDACTED if is_sensitive_key(k) else v) for k, v in pairs
        ]
        return urlunsplit(parsed._replace(query=urlencode(redacted_pairs)))
    except Exception:
        return url
