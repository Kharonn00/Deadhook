"""Send DLQ, latency SLA, and schema drift alerts to a configured webhook."""

from collections import OrderedDict
import logging
import re
import time
import httpx
from typing import Optional
from urllib.parse import urlsplit
from app.config import settings
from app.services.mtls import get_default_ssl_context
from app.services.redaction import redact_url_query
from app.services.response_body import read_raw_limited
from app.services.ssrf import resolve_and_validate

logger = logging.getLogger(__name__)

# Per-endpoint cooldown for dead-letter queue alerts (M-10)
DLQ_ALERT_COOLDOWN_SEC: float = 60.0
_DLQ_COOLDOWN_MAX_ENTRIES: int = 5000
_dlq_alert_last_sent: "OrderedDict[str, float]" = OrderedDict()


def clear_dlq_alert_cooldowns() -> None:
    """Clear in-memory DLQ alert cooldown timestamps (used by tests)."""
    _dlq_alert_last_sent.clear()


def _sanitize_alert_text(value: Optional[str], max_len: int = 200) -> str:
    """Neutralize Slack/Discord mentions, control chars, and Markdown links."""
    if not value:
        return ""
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(value)).strip()
    cleaned = cleaned.replace("@everyone", "@\u200beveryone")
    cleaned = cleaned.replace("@here", "@\u200bhere")
    cleaned = cleaned.replace("<@", "<\u200b@").replace("<!", "<\u200b!")
    cleaned = cleaned.replace("`", "'").replace("[", "\\[").replace("]", "\\]")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned


def _with_discord_safe_mentions(webhook_url: str, payload: dict) -> dict:
    host = (urlsplit(webhook_url).hostname or "").lower()
    if host == "discord.com" or host.endswith(".discord.com") or host == "discordapp.com":
        payload["allowed_mentions"] = {"parse": []}
    return payload


async def _post_alert_webhook(
    payload: dict,
    alert_label: str,
    *,
    return_validation_status: bool = False,
) -> Optional[bool]:
    """Send an alert payload to ALERT_WEBHOOK_URL after an SSRF check.

    The function pins the resolved IP address. It sends the original Host header
    and TLS SNI name so that DNS rebinding cannot change the target. Keep-alive
    pooling and environment proxy resolution are disabled so pinned-IP TLS
    connections cannot be reused across hostnames or redirected via env proxies.

    Args:
        payload: JSON body to send.
        alert_label: Short alert name for log messages.
        return_validation_status: When True, return None if URL is missing or
            failed SSRF validation (no HTTP attempt made).

    Returns:
        True if the webhook accepts the alert. False on HTTP/transport failure.
        None only when return_validation_status=True and URL validation failed.
    """
    webhook_url = (settings.ALERT_WEBHOOK_URL or "").strip()
    if not webhook_url:
        return None if return_validation_status else False

    try:
        resolved = await resolve_and_validate(webhook_url)
    except ValueError as exc:
        logger.warning(
            f"Skipping {alert_label} alert: invalid ALERT_WEBHOOK_URL ({exc})"
        )
        return None if return_validation_status else False

    headers = {"host": resolved.host_header} if resolved.pinned else {}
    # The alert body is read raw, so ask for an uncompressed response.
    headers["accept-encoding"] = "identity"
    extensions = (
        {"sni_hostname": resolved.sni_hostname}
        if resolved.pinned and resolved.sni_hostname
        else None
    )

    _with_discord_safe_mentions(webhook_url, payload)

    try:
        # Do not follow redirects; disable keep-alive and env proxies (H-2, L-19).
        async with httpx.AsyncClient(
            timeout=5.0,
            follow_redirects=False,
            verify=get_default_ssl_context(),
            limits=httpx.Limits(max_keepalive_connections=0),
            trust_env=False,
        ) as client:
            req = client.build_request(
                "POST",
                resolved.connect_url,
                json=payload,
                headers=headers,
                extensions=extensions,
            )
            resp = await client.send(req, stream=True)
            try:
                # Drain at most 4 KB of raw bytes. aiter_bytes() would decode
                # an untrusted Content-Encoding without a size limit.
                await read_raw_limited(resp, 4096)
                if resp.status_code >= 400:
                    logger.warning(
                        f"Failed to send {alert_label} alert: HTTP {resp.status_code}"
                    )
                    return False
                return True
            finally:
                await resp.aclose()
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
    cooldown_key: Optional[str] = None,
) -> bool:
    """Send an alert when an event enters the dead-letter queue.

    Applies a per-endpoint cooldown (default 60s) so bursts of instant-DLQ
    deliveries cannot flood the operator alert channel.

    Args:
        event_id: ID of the event in the DLQ.
        endpoint_name: Name of the endpoint that owns the event.
        target_url: URL of the target.
        attempts: Number of delivery attempts.
        status_code: Last HTTP status code from the target, if any.
        error_message: Last error text, if any.
        cooldown_key: Optional explicit per-endpoint cooldown bucket key.

    Returns:
        True if the alert webhook accepted the alert, False if skipped/suppressed/failed.
    """
    if not settings.ALERT_WEBHOOK_URL:
        return False

    cooldown_sec = float(
        getattr(settings, "DLQ_ALERT_COOLDOWN_SEC", DLQ_ALERT_COOLDOWN_SEC)
    )
    bucket_key = (cooldown_key or f"{endpoint_name}:{redact_url_query(target_url)}").strip()
    now = time.monotonic()
    prev_sent = _dlq_alert_last_sent.get(bucket_key)
    if cooldown_sec > 0 and prev_sent is not None and (now - prev_sent) < cooldown_sec:
        logger.debug(
            "Suppressing DLQ alert for %s (cooldown active, %.1fs remaining)",
            bucket_key,
            cooldown_sec - (now - prev_sent),
        )
        return False

    if cooldown_sec > 0:
        _dlq_alert_last_sent[bucket_key] = now
        _dlq_alert_last_sent.move_to_end(bucket_key)
        while len(_dlq_alert_last_sent) > _DLQ_COOLDOWN_MAX_ENTRIES:
            _dlq_alert_last_sent.popitem(last=False)

    safe_ep_name = _sanitize_alert_text(endpoint_name, 120)
    safe_target = _sanitize_alert_text(redact_url_query(target_url), 240)
    safe_err = _sanitize_alert_text(error_message or "Exhausted retry budget", 300)

    payload = {
        "text": f"🚨 [DeadHook Alert] Webhook moved to Dead-Letter Queue!\n"
                f"• Event: `{event_id}`\n"
                f"• Endpoint: {safe_ep_name}\n"
                f"• Target URL: {safe_target}\n"
                f"• Attempts: {attempts}\n"
                f"• Status Code: {status_code or 'N/A'}\n"
                f"• Error: {safe_err}\n"
                f"• Replay: {settings.BASE_URL}/api/events/{event_id}/replay",
        "attachments": [
            {
                "color": "#ef4444",
                "title": f"DeadHook DLQ: {safe_ep_name}",
                "fields": [
                    {"title": "Event ID", "value": event_id, "short": True},
                    {"title": "Attempts", "value": str(attempts), "short": True},
                    {"title": "Target", "value": safe_target, "short": False},
                    {"title": "Last Error", "value": safe_err, "short": False},
                ],
            }
        ],
    }

    res = await _post_alert_webhook(payload, "DLQ", return_validation_status=True)
    if res is None and cooldown_sec > 0:
        # URL was missing or failed SSRF validation; do not poison the cooldown bucket.
        if prev_sent is None:
            _dlq_alert_last_sent.pop(bucket_key, None)
        else:
            _dlq_alert_last_sent[bucket_key] = prev_sent
        return False
    return bool(res)


async def send_latency_sla_alert(
    target_key: str,
    endpoint_name: str,
    target_url: str,
    p50_ms: float,
    p95_ms: float,
    samples: int,
    threshold_ms: float,
) -> None:
    """Send an alert when a target exceeds its latency SLA.

    The alert reports delivery latency only. The circuit breaker is a separate
    control and can stay CLOSED while latency is high.

    Args:
        target_key: Key that identifies the target.
        endpoint_name: Name of the endpoint that owns the target.
        target_url: URL of the target.
        p50_ms: Median latency in milliseconds.
        p95_ms: 95th percentile latency in milliseconds.
        samples: Number of latency samples.
        threshold_ms: SLA threshold in milliseconds.
    """
    if not settings.ALERT_WEBHOOK_URL:
        return

    safe_ep_name = _sanitize_alert_text(endpoint_name, 120)
    safe_target = _sanitize_alert_text(redact_url_query(target_url), 240)

    payload = {
        "text": f"⚠️ [DeadHook Alert] Latency SLA breach on {safe_ep_name}\n"
                f"• Target: `{target_key}`\n"
                f"• Target URL: {safe_target}\n"
                f"• p95: {p95_ms} ms (threshold {threshold_ms} ms)\n"
                f"• p50: {p50_ms} ms over {samples} samples\n"
                f"• Note: the circuit breaker is a separate control.",
        "attachments": [
            {
                "color": "#f59e0b",
                "title": f"DeadHook Latency SLA: {safe_ep_name}",
                "fields": [
                    {"title": "Target", "value": target_key, "short": True},
                    {"title": "p95 (ms)", "value": str(p95_ms), "short": True},
                    {"title": "p50 (ms)", "value": str(p50_ms), "short": True},
                    {"title": "Samples", "value": str(samples), "short": True},
                    {"title": "Threshold (ms)", "value": str(threshold_ms), "short": True},
                    {"title": "Target URL", "value": safe_target, "short": False},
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
    """Send an alert when the payload schema of an endpoint changes.

    The function lists at most 10 changes and counts the rest.
    The caller must not mark the drifts as notified when this returns False.

    Args:
        endpoint_name: Name of the endpoint.
        endpoint_id: ID of the endpoint.
        drifts: Drift records with change type, field path, and types.

    Returns:
        True if the webhook accepts the message. False if the webhook is
        missing, returns an HTTP error, or fails in transport.
    """
    if not settings.ALERT_WEBHOOK_URL or not drifts:
        return False

    safe_ep_name = _sanitize_alert_text(endpoint_name, 120)
    total_changes = len(drifts)
    lines = []
    for d in drifts[:10]:
        change_type = _sanitize_alert_text(d.get("change_type", "unknown"), 40)
        field_path = _sanitize_alert_text(d.get("field_path", ""), 160)
        prev = _sanitize_alert_text(d.get("previous_types") or "none", 64)
        curr = _sanitize_alert_text(d.get("current_types") or "none", 64)
        lines.append(f"• {change_type}: {field_path} ({prev} -> {curr})")

    if total_changes > 10:
        lines.append(f"• +{total_changes - 10} more")

    changes_summary = "\n".join(lines)
    endpoint_link = f"{settings.BASE_URL}/endpoints-ui"

    payload = {
        "text": f"⚠️ [DeadHook Alert] Schema drift detected on {safe_ep_name} "
                f"({total_changes} change{'s' if total_changes != 1 else ''})\n"
                f"• Endpoint ID: `{endpoint_id}`\n"
                f"{changes_summary}\n"
                f"• View Endpoints: {endpoint_link}",
        "attachments": [
            {
                "color": "#f59e0b",
                "title": f"DeadHook Schema Drift: {safe_ep_name}",
                "fields": [
                    {"title": "Endpoint", "value": safe_ep_name, "short": True},
                    {"title": "Endpoint ID", "value": endpoint_id, "short": True},
                    {
                        "title": "Changes Detected",
                        "value": str(total_changes),
                        "short": True,
                    },
                    {"title": "Summary", "value": changes_summary, "short": False},
                ],
            }
        ],
    }

    return await _post_alert_webhook(payload, "schema drift")
