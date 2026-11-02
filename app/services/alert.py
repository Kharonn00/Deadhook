import logging
import httpx
from typing import Optional
from app.config import settings

logger = logging.getLogger(__name__)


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

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(settings.ALERT_WEBHOOK_URL, json=payload)
            if resp.status_code >= 400:
                logger.warning(f"Failed to send DLQ alert: HTTP {resp.status_code}")
    except Exception as e:
        logger.error(f"Error sending DLQ alert: {e}", exc_info=True)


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

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(settings.ALERT_WEBHOOK_URL, json=payload)
            if resp.status_code >= 400:
                logger.warning(f"Failed to send latency SLA alert: HTTP {resp.status_code}")
    except Exception as e:
        logger.error(f"Error sending latency SLA alert: {e}", exc_info=True)
