"""Webhook event filtering service.

Evaluates user-configured include and exclude rules for an endpoint.
Operates as a non-mutating drop gate to preserve cryptographic HMAC signatures.

The ingest gateway calls this gate before it stores an event.
A dropped webhook payload produces no event row and no delivery attempt.
"""

import fnmatch
import logging
from typing import Any, Dict, List, Optional, Tuple

from app.models import Endpoint
from app.services.provider import extract_event_type

logger = logging.getLogger(__name__)


def parse_patterns(raw_patterns: Optional[str]) -> List[str]:
    """Parse a comma-separated list of event patterns into normalized strings."""
    if not raw_patterns:
        return []
    return [p.strip().lower() for p in raw_patterns.split(",") if p.strip()]


def pattern_matches(event_type: str, patterns: List[str]) -> bool:
    """Check if an event type matches any pattern in the list using glob syntax."""
    normalized_type = event_type.lower()
    for pattern in patterns:
        if fnmatch.fnmatchcase(normalized_type, pattern):
            return True
    return False


def evaluate_event_filter(
    endpoint: Endpoint,
    headers: Dict[str, Any],
    payload: bytes,
    persisted_event_type: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Determine if a webhook event must be dropped based on endpoint rules.

    Args:
        endpoint: Endpoint that owns the event and its filter rules.
        headers: Stored request headers.
        payload: Decrypted payload bytes.
        persisted_event_type: Event type written at ingest, when available.
            `None` falls back to on-demand extraction for legacy rows.

    Returns:
        (should_drop: bool, reason: Optional[str])
    """
    include_patterns = parse_patterns(endpoint.filter_events_include)
    exclude_patterns = parse_patterns(endpoint.filter_events_exclude)

    # Fast path: No rules configured
    if not include_patterns and not exclude_patterns:
        return False, None

    event_type = (
        persisted_event_type
        if persisted_event_type is not None
        else extract_event_type(endpoint.provider, headers, payload)
    )

    # Handle payloads where event type cannot be identified
    # An include list is a whitelist. Drop an event with no type, because the
    # user asked for a known event type only.
    if not event_type:
        if include_patterns:
            return True, "Event dropped: Event type is missing or not identifiable"
        return False, None

    # Exclude rules have priority: drop if matches any exclude pattern
    if exclude_patterns and pattern_matches(event_type, exclude_patterns):
        return True, f"Event dropped: '{event_type}' matched exclude rule"

    # Include rules: for GitHub, match against both '{event}' and '{event}.{action}'
    # GitHub sends '{event}.{action}' event types, but users often write short
    # patterns like 'push'. The base event keeps those patterns working.
    if include_patterns:
        include_candidates = [event_type]
        if (endpoint.provider or "").lower() == "github" and "." in event_type and event_type != "github.event":
            base_event = event_type.split(".", 1)[0]
            if base_event:
                include_candidates.append(base_event)
        if not any(pattern_matches(cand, include_patterns) for cand in include_candidates):
            return True, f"Event dropped: '{event_type}' did not match include rule"

    return False, None
