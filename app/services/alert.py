import logging
import httpx
from typing import Optional
from app.config import settings
from app.services.ssrf import resolve_and_validate

logger = logging.getLogger(__name__)


async def _post_alert_webhook(payload: dict, alert_label: str) -> bool:
    """Validate ALERT_WEBHOOK_URL against SSRF with IP pinning and POST the alert payload."""
    webhook_url = (settings.ALERT_WEBHOOK_URL or "").strip()
    if not webhook_url:
        return False

    try:
        resolved = await resolve_and_validate(webhook_url)
    except ValueError as exc:
        logger.warning(f"Skipping {alert_label} alert: invalid ALERT_WEBHOOK_URL ({exc})")
        return False

    headers = {"host": resolved.host_header} if resolved.pinned else None
    extensions = (
        {"sni_hostname": resolved.sni_hostname}
        if resolved.pinned and resolved.sni_hostname
        else None
    )

    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            resp = await client.post(
                resolved.connect_url,
                json=payload,
                headers=headers,
                extensions=extensions,
            )
            if resp.status_code >= 400:
                logger.warning(f"Failed to send {alert_label} alert: HTTP {resp.status_code}")
                return False
            return True
    except Exception as exc:
        logger.error(f"Error sending {alert_label} alert: {exc}", exc_info=True)
        return False


async def send_dead_letter_alert(
    event_id: str,
    endpoint_name: str,
    target_url: str,
    attempts: int,
    status_code: Optional[int],
    error_message: Optional[str],
) -> None:
    """Dispatches a notification to Discord, Slack, or a webhook when a webhook hits the DLQ."""
    if not settings.ALERT_WEBHOOK_URL:
        return

    payload = {
        "text": f"🚨 [DeadHook Alert] Webhook moved to Dead-Letter Queue!\n"
                f"• Event: `{event_id}`\n"
                f"• Endpoint: {endpoint_name}\n"
                f"• Target URL: {target_url}\n"
                f"• Attempts: {attempts}\n"
                f"• Status Code: {status_code or 'N/A'}\n"
                f"• Error: {error_message or 'Exhausted retry budget'}\n"
                f"• Replay: {settings.BASE_URL}/api/events/{event_id}/replay",
        "attachments": [
            {
                "color": "#ef4444",
                "title": f"DeadHook DLQ: {endpoint_name}",
                "fields": [
                    {"title": "Event ID", "value": event_id, "short": True},
                    {"title": "Attempts", "value": str(attempts), "short": True},
                    {"title": "Target", "value": target_url, "short": False},
                    {"title": "Last Error", "value": str(error_message), "short": False},
                ],
            }
        ],
    }

    await _post_alert_webhook(payload, "DLQ")


async def send_latency_sla_alert(
    target_key: str,
    endpoint_name: str,
    target_url: str,
    p50_ms: float,
    p95_ms: float,
    samples: int,
    threshold_ms: float,
) -> None:
    """Dispatches a notification when a target exceeds its latency SLA.

    This alert reports delivery latency only. The circuit breaker is a separate
    control and may still be CLOSED while latency is high.
    """
    if not settings.ALERT_WEBHOOK_URL:
        return

    payload = {
        "text": f"⚠️ [DeadHook Alert] Latency SLA breach on {endpoint_name}\n"
                f"• Target: `{target_key}`\n"
                f"• Target URL: {target_url}\n"
                f"• p95: {p95_ms} ms (threshold {threshold_ms} ms)\n"
                f"• p50: {p50_ms} ms over {samples} samples\n"
                f"• Note: the circuit breaker is a separate control.",
        "attachments": [
            {
                "color": "#f59e0b",
                "title": f"DeadHook Latency SLA: {endpoint_name}",
                "fields": [
                    {"title": "Target", "value": target_key, "short": True},
                    {"title": "p95 (ms)", "value": str(p95_ms), "short": True},
                    {"title": "p50 (ms)", "value": str(p50_ms), "short": True},
                    {"title": "Samples", "value": str(samples), "short": True},
                    {"title": "Threshold (ms)", "value": str(threshold_ms), "short": True},
                    {"title": "Target URL", "value": target_url, "short": False},
                ],
            }
        ],
    }

    await _post_alert_webhook(payload, "latency SLA")


async def send_schema_drift_alert(
    endpoint_name: str,
    endpoint_id: str,
    drifts: list[dict],
) -> bool:
    """Dispatches a notification when payload schema drift changes are detected.

    Returns True only when the webhook accepts the message. A missing webhook,
    an HTTP error, or a transport error returns False. The caller must not mark
    the drift as notified when this returns False.
    """
    if not settings.ALERT_WEBHOOK_URL or not drifts:
        return False

    total_changes = len(drifts)
    lines = []
    for d in drifts[:10]:
        change_type = d.get("change_type", "unknown")
        field_path = d.get("field_path", "")
        prev = d.get("previous_types") or "none"
        curr = d.get("current_types") or "none"
        lines.append(f"• {change_type}: {field_path} ({prev} -> {curr})")

    if total_changes > 10:
        lines.append(f"• +{total_changes - 10} more")

    changes_summary = "\n".join(lines)
    endpoint_link = f"{settings.BASE_URL}/endpoints-ui"

    payload = {
        "text": f"⚠️ [DeadHook Alert] Schema drift detected on {endpoint_name} ({total_changes} change{'s' if total_changes != 1 else ''})\n"
                f"• Endpoint ID: `{endpoint_id}`\n"
                f"{changes_summary}\n"
                f"• View Endpoints: {endpoint_link}",
        "attachments": [
            {
                "color": "#f59e0b",
                "title": f"DeadHook Schema Drift: {endpoint_name}",
                "fields": [
                    {"title": "Endpoint", "value": endpoint_name, "short": True},
                    {"title": "Endpoint ID", "value": endpoint_id, "short": True},
                    {"title": "Changes Detected", "value": str(total_changes), "short": True},
                    {"title": "Summary", "value": changes_summary, "short": False},
                ],
            }
        ],
    }

    return await _post_alert_webhook(payload, "schema drift")
