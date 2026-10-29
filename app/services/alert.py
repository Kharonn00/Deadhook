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
