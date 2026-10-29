"""Webhook event filtering service.

Evaluates user-configured include and exclude rules for an endpoint.
Operates as a non-mutating drop gate to preserve cryptographic HMAC signatures.
"""

import fnmatch
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from app.models import Endpoint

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


def extract_event_type(
    provider: Optional[str],
    headers: Dict[str, Any],
    payload: bytes,
) -> Optional[str]:
    """Extract the event type name from HTTP headers or JSON payload.

    Uses header fast-paths where available to avoid JSON parsing overhead.
    """
    clean_headers = {k.lower(): str(v) for k, v in headers.items()}
    norm_provider = (provider or "generic").lower()

    # Provider specific header fast-paths
    if norm_provider == "github":
        gh_event = clean_headers.get("x-github-event")
        if gh_event:
            return gh_event

    elif norm_provider == "shopify":
        shopify_topic = clean_headers.get("x-shopify-topic")
        if shopify_topic:
            return shopify_topic

    # Generic event headers
    for hdr in ("x-event-type", "x-webhook-event", "x-event"):
        if hdr in clean_headers:
            return clean_headers[hdr]

    # JSON body inspection (e.g. Stripe {"type": "payment_intent.succeeded"})
    if payload:
        try:
            data = json.loads(payload)
            if isinstance(data, dict):
                event_name = data.get("type") or data.get("event") or data.get("action")
                if event_name and isinstance(event_name, str):
                    return event_name
        except Exception:
            logger.debug("Failed to parse JSON body for event type extraction")

    return None


def evaluate_event_filter(
    endpoint: Endpoint,
    headers: Dict[str, Any],
    payload: bytes,
) -> Tuple[bool, Optional[str]]:
    """Determine if a webhook event must be dropped based on endpoint rules.

    Returns:
        (should_drop: bool, reason: Optional[str])
    """
    include_patterns = parse_patterns(endpoint.filter_events_include)
    exclude_patterns = parse_patterns(endpoint.filter_events_exclude)

    # Fast path: No rules configured
    if not include_patterns and not exclude_patterns:
        return False, None

    event_type = extract_event_type(endpoint.provider, headers, payload)

    # Handle payloads where event type cannot be identified
    if not event_type:
        if include_patterns:
            return True, "Event dropped: Event type is missing or not identifiable"
        return False, None

    # Exclude rules have priority: drop if matches any exclude pattern
    if exclude_patterns and pattern_matches(event_type, exclude_patterns):
        return True, f"Event dropped: '{event_type}' matched exclude rule"

    # Include rules: drop if does not match any include pattern
    if include_patterns and not pattern_matches(event_type, include_patterns):
        return True, f"Event dropped: '{event_type}' did not match include rule"

    return False, None
