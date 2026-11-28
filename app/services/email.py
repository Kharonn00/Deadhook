"""Transactional email delivery service using a pluggable transport.

The transport raises on failure instead of hiding it. Routers log the failure
and answer with one neutral response. Error detail would reveal which email
addresses have accounts.
"""

from __future__ import annotations

from dataclasses import dataclass
import html
import logging
from typing import Optional, Protocol

import httpx

from app.config import settings
from app.services.http_pool import get_saas_http_client

logger = logging.getLogger("deadhook.email")

RESEND_EMAILS_ENDPOINT = "https://api.resend.com/emails"


class EmailDeliveryError(RuntimeError):
    """Raise when outbound email delivery fails or is unconfigured."""


@dataclass(frozen=True)
class EmailMessage:
    """Outbound transactional email message."""

    to: str
    subject: str
    text_body: str
    html_body: str
    reply_to: Optional[str] = None


class EmailTransport(Protocol):
    """Protocol for outbound transactional email adapters."""

    async def send(self, message: EmailMessage) -> None:
        """Deliver an outbound email message."""


class ResendEmailTransport:
    """Send transactional emails through the Resend HTTPS API."""

    def __init__(self, api_key: str, from_addr: str, timeout_sec: float = 10.0) -> None:
        self.api_key = api_key.strip()
        self.from_addr = from_addr.strip()
        self.timeout_sec = timeout_sec

    async def send(self, message: EmailMessage) -> None:
        """Post an email payload to Resend over HTTPS."""
        payload: dict[str, object] = {
            "from": self.from_addr,
            "to": [message.to],
            "subject": message.subject,
            "text": message.text_body,
            "html": message.html_body,
        }
        if message.reply_to:
            payload["reply_to"] = message.reply_to

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with get_saas_http_client("email", timeout=self.timeout_sec) as client:
                response = await client.post(
                    RESEND_EMAILS_ENDPOINT,
                    json=payload,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            logger.error("Resend HTTP request failed: %s", type(exc).__name__)
            raise EmailDeliveryError("Failed to contact Resend email API.") from exc

        # Resend returns 2xx when it accepts a message for its queue.
        # Acceptance is not final delivery, so retries live with the provider.
        if response.status_code < 200 or response.status_code >= 300:
            logger.error("Resend API rejected message with HTTP %s", response.status_code)
            raise EmailDeliveryError(
                f"Email provider returned HTTP {response.status_code}."
            )


def is_email_configured() -> bool:
    """Return True when outbound email transport settings are active."""
    return (
        settings.EMAIL_PROVIDER.strip().lower() == "resend"
        and bool((settings.RESEND_API_KEY or "").strip())
        and bool((settings.EMAIL_FROM or "").strip())
    )


def get_email_transport() -> Optional[EmailTransport]:
    """Build the configured outbound email transport, or None if disabled."""
    if not is_email_configured():
        return None
    return ResendEmailTransport(
        api_key=settings.RESEND_API_KEY or "",
        from_addr=settings.EMAIL_FROM,
        timeout_sec=settings.EMAIL_HTTP_TIMEOUT_SEC,
    )


async def send_email(message: EmailMessage) -> None:
    """Send an EmailMessage through the active email transport.

    Raises EmailDeliveryError when no transport is configured. Callers log the
    failure and answer with one neutral response, so the error cannot confirm
    that an email address has an account.
    """
    transport = get_email_transport()
    if transport is None:
        raise EmailDeliveryError("Email transport is not configured.")
    await transport.send(message)


def _support_reply_to() -> Optional[str]:
    """Return the configured support email address, or None if unset."""
    raw = (settings.SUPPORT_EMAIL or "").strip()
    return raw or None


def _render_email_shell(*, heading: str, body_html: str) -> str:
    """Render a minimal HTML shell with escaped brand and support copy.

    html.escape treats settings values as data, so a value cannot inject
    markup into the message body.
    """
    brand = html.escape(settings.APP_NAME, quote=True)
    safe_heading = html.escape(heading, quote=True)
    support = _support_reply_to()
    support_line = ""
    if support:
        safe_support = html.escape(support, quote=True)
        support_line = f"<p style=\"color:#64748b;font-size:12px;\">Need help? Contact {safe_support}.</p>"

    return (
        "<!DOCTYPE html><html><body style=\"background:#090A0F;color:#F1F5F9;"
        "font-family:Arial,sans-serif;padding:24px;\">"
        "<div style=\"max-width:520px;margin:0 auto;background:#131722;"
        "border:1px solid #1E293B;border-radius:8px;padding:24px;\">"
        f"<p style=\"font-family:monospace;color:#22D3EE;font-size:12px;margin:0 0 8px;\">{brand}</p>"
        f"<h1 style=\"font-size:20px;margin:0 0 16px;color:#FFFFFF;\">{safe_heading}</h1>"
        f"{body_html}"
        f"{support_line}"
        "</div></body></html>"
    )


async def send_otp_email(to_email: str, code: str, ttl_minutes: int = 5) -> None:
    """Send a single-use 6-digit login PIN email.

    The PIN travels as plain text inside the message. TLS on the Resend HTTPS
    call is the only protection, so the TTL must stay short.
    """
    brand = settings.APP_NAME
    safe_code = html.escape(code, quote=True)
    support = _support_reply_to()

    text_lines = [
        f"Your {brand} login PIN is: {code}",
        "",
        f"This code expires in {ttl_minutes} minutes and can be used one time.",
        "If you did not ask for this code, ignore this email.",
    ]
    if support:
        text_lines.extend(["", f"Support: {support}"])

    body_html = (
        f"<p>Use this single-use PIN to sign in to {html.escape(brand, quote=True)}:</p>"
        "<div style=\"font-family:monospace;font-size:28px;font-weight:700;"
        "letter-spacing:6px;padding:12px 16px;background:#090A0F;"
        f"border:1px solid #22D3EE;border-radius:6px;display:inline-block;\">{safe_code}</div>"
        f"<p style=\"margin-top:16px;\">This code expires in {ttl_minutes} minutes.</p>"
        "<p style=\"color:#94A3B8;font-size:13px;\">If you did not request this PIN, ignore this message.</p>"
    )

    await send_email(
        EmailMessage(
            to=to_email,
            subject=f"Your {brand} sign-in PIN",
            text_body="\n".join(text_lines),
            html_body=_render_email_shell(
                heading="Your single-use sign-in PIN",
                body_html=body_html,
            ),
            reply_to=support,
        )
    )


async def send_verification_email(to_email: str, verify_url: str, ttl_hours: int = 24) -> None:
    """Send an account email verification link."""
    brand = settings.APP_NAME
    safe_brand = html.escape(brand, quote=True)
    safe_url = html.escape(verify_url, quote=True)
    support = _support_reply_to()

    text_lines = [
        f"Verify your email address for {brand}:",
        verify_url,
        "",
        f"This link expires in {ttl_hours} hours.",
        "If you did not create this account, ignore this email.",
    ]
    if support:
        text_lines.extend(["", f"Support: {support}"])

    body_html = (
        f"<p>Confirm your email address for your {safe_brand} account.</p>"
        f"<p><a href=\"{safe_url}\" style=\"display:inline-block;padding:10px 18px;"
        "background:#22D3EE;color:#05080D;text-decoration:none;font-weight:700;"
        "border-radius:6px;\">Verify Email Address</a></p>"
        f"<p style=\"font-size:12px;color:#94A3B8;word-break:break-all;\">{safe_url}</p>"
        f"<p>This link expires in {ttl_hours} hours.</p>"
    )

    await send_email(
        EmailMessage(
            to=to_email,
            subject=f"Verify your {brand} email address",
            text_body="\n".join(text_lines),
            html_body=_render_email_shell(
                heading="Verify your email address",
                body_html=body_html,
            ),
            reply_to=support,
        )
    )


async def send_password_reset_email(to_email: str, reset_url: str, ttl_minutes: int = 30) -> None:
    """Send a password reset confirmation link."""
    brand = settings.APP_NAME
    safe_brand = html.escape(brand, quote=True)
    safe_url = html.escape(reset_url, quote=True)
    support = _support_reply_to()

    text_lines = [
        f"Reset your {brand} password using this link:",
        reset_url,
        "",
        f"This link expires in {ttl_minutes} minutes and works one time.",
        "If you did not request a password reset, ignore this email.",
    ]
    if support:
        text_lines.extend(["", f"Support: {support}"])

    body_html = (
        f"<p>We received a request to reset the password for your {safe_brand} account.</p>"
        f"<p><a href=\"{safe_url}\" style=\"display:inline-block;padding:10px 18px;"
        "background:#22D3EE;color:#05080D;text-decoration:none;font-weight:700;"
        "border-radius:6px;\">Reset Password</a></p>"
        f"<p style=\"font-size:12px;color:#94A3B8;word-break:break-all;\">{safe_url}</p>"
        f"<p>This link expires in {ttl_minutes} minutes and works one time.</p>"
        "<p style=\"color:#94A3B8;font-size:13px;\">If you did not ask for this reset, ignore this email.</p>"
    )

    await send_email(
        EmailMessage(
            to=to_email,
            subject=f"Reset your {brand} password",
            text_body="\n".join(text_lines),
            html_body=_render_email_shell(
                heading="Reset your password",
                body_html=body_html,
            ),
            reply_to=support,
        )
    )
