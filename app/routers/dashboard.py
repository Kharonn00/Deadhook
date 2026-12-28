"""HTML, sitemap, and static metadata routes for the DeadHook web UI."""

import asyncio
import hashlib
import json
from datetime import date, timedelta
from functools import lru_cache
from typing import Any, Literal, Optional
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape
from fastapi import APIRouter, Request, Depends, HTTPException, status
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse, Response, FileResponse
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc
from sqlalchemy.orm import selectinload, defer
from pathlib import Path

from app.database import get_db
from app.models import Endpoint, WebhookEvent, EventStatus, User, OAuthAccount, PayloadSchemaDrift, ApiKey, utcnow
from app.services.auth import (
    get_2fa_pending_cookie_name,
    get_oauth_nonce_cookie_name,
    get_optional_user,
    validate_csrf_request,
)
from app.services.client_ip import get_client_ip
from app.services.email import is_email_configured
from app.services.i18n import (
    BCP47_TAGS,
    CANONICAL_TIER1_PATHS,
    DEFAULT_LOCALE,
    LOCALE_COOKIE_NAME,
    LOCALE_ENDONYMS,
    LocalizedHTTPException,
    NON_DEFAULT_LOCALES,
    OG_LOCALES,
    SUPPORTED_LOCALES,
    SUPPORTED_LOCALE_SET,
    build_hreflang_alternates,
    build_i18n_client_config,
    canonical_path_for,
    canonical_url_for,
    client_bundle_url,
    format_bytes as i18n_format_bytes,
    format_currency as i18n_format_currency,
    format_date as i18n_format_date,
    format_ms as i18n_format_ms,
    format_number as i18n_format_number,
    format_percent as i18n_format_percent,
    get_client_bundle,
    is_supported_locale,
    locale_url as i18n_locale_url,
    resolve_request_locale,
    t as i18n_t,
    tn as i18n_tn,
    validate_locale,
)
from app.services.limiter import TokenBucketLimiter
from app.services.oauth import is_oauth_configured
from app.services.tunnel import tunnel_manager
from app.services.circuit_breaker import circuit_breaker
from app.services.latency_sla import latency_sla
from app.services.redaction import redact_headers, redact_query_params, redact_url_query
from app.routers.api import _format_endpoint, mask_ingest_url
from app.config import LEGAL_EFFECTIVE_DATE, settings

router = APIRouter(include_in_schema=False)

locale_pref_limiter = TokenBucketLimiter(
    idle_ttl_seconds=300.0,
    prefix="limiter:locale",
)

# Strict allowlist of short redirect `?error=` codes mapped to localized i18n keys.
# Arbitrary URL-supplied strings are rejected to prevent reflected content spoofing.
AUTH_REDIRECT_ERROR_CODES: dict[str, tuple[str, dict[str, str]]] = {
    "oauth_not_configured_github": ("errors.auth.oauth_not_configured", {"provider": "GitHub"}),
    "oauth_not_configured_google": ("errors.auth.oauth_not_configured", {"provider": "Google"}),
    "oauth_unsupported_short": ("errors.auth.oauth_unsupported_short", {}),
    "oauth_provider_cancelled": ("errors.auth.oauth_provider_cancelled", {}),
    "oauth_missing_code_or_state": ("errors.auth.oauth_missing_code_or_state", {}),
    "oauth_session_expired": ("errors.auth.oauth_session_expired", {}),
    "oauth_nonce_mismatch": ("errors.auth.oauth_nonce_mismatch", {}),
    "oauth_exchange_failed": ("errors.auth.oauth_exchange_failed", {}),
    "oauth_email_exists_password": ("errors.auth.oauth_email_exists_password", {}),
    "account_inactive": ("errors.auth.account_inactive", {}),
    "verify_email_required": ("errors.api.verify_email_required", {}),
    "oauth_link_sign_in_required": ("errors.auth.oauth_link_sign_in_required", {}),
    "oauth_already_linked_other_github": ("errors.auth.oauth_already_linked_other", {"provider": "GitHub"}),
    "oauth_already_linked_other_google": ("errors.auth.oauth_already_linked_other", {"provider": "Google"}),
    "oauth_already_linked_self_github": ("errors.auth.oauth_already_linked_self", {"provider": "GitHub"}),
    "oauth_already_linked_self_google": ("errors.auth.oauth_already_linked_self", {"provider": "Google"}),
}
OAUTH_LINKED_PROVIDERS: frozenset[str] = frozenset({"github", "google"})


def _resolve_auth_redirect_error(raw_code: Optional[str], locale: str) -> Optional[str]:
    """Resolve an allowlisted `?error=` code to a localized message, or None."""
    if not raw_code:
        return None
    spec = AUTH_REDIRECT_ERROR_CODES.get(raw_code.strip())
    if spec is None:
        return None
    key, params = spec
    return i18n_t(locale, key, **params)


def _resolve_oauth_linked_provider(raw_provider: Optional[str]) -> Optional[str]:
    """Return the canonical OAuth provider name if allowlisted, otherwise None."""
    if not raw_provider:
        return None
    normalized = raw_provider.strip().lower()
    if normalized in OAUTH_LINKED_PROVIDERS:
        return normalized
    return None


class LocalePreferenceRequest(BaseModel):
    """Validate the request body for `POST /api/preferences/locale`."""

    locale: Literal["en", "es", "fr", "nl"]


def _i18n_context(request: Request) -> dict[str, Any]:
    """Build per-request i18n helpers, SEO metadata, and client bundle context.

    Tier 1 public routes emit canonical URLs, five-way hreflang links, OG locale
    alternates, and path-based language switcher URLs. Tier 2 routes omit
    hreflang and switch locales through the preference cookie endpoint.
    """
    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    is_tier1 = bool(getattr(request.state, "is_tier1", False))
    omit_canonical = bool(getattr(request.state, "omit_canonical", False))
    bundle_name = str(getattr(request.state, "i18n_bundle", "public"))
    base = settings.BASE_URL.rstrip("/")
    req_path = request.url.path or "/"

    if omit_canonical:
        canonical_url = ""
        hreflang_alternates = []
        og_locale_alternates = []
        locale_switch_urls = {}
    elif is_tier1:
        canonical_url = canonical_url_for(base, req_path, locale)
        hreflang_alternates = build_hreflang_alternates(base, req_path)
        og_locale_alternates = [
            OG_LOCALES[loc] for loc in SUPPORTED_LOCALES if loc != locale
        ]
        canon_path = canonical_path_for(req_path)
        locale_switch_urls = {
            loc: i18n_locale_url(canon_path, loc) for loc in SUPPORTED_LOCALES
        }
    else:
        canonical_url = f"{base}{req_path}"
        hreflang_alternates = []
        og_locale_alternates = []
        locale_switch_urls = {}

    def _t(_key: str, **params: Any) -> str:
        return i18n_t(locale, _key, **params)

    def _tn(_key: str, n: Any, count: Optional[str] = None, **params: Any) -> str:
        """Select the plural with the raw count and render an optional display value."""
        return i18n_tn(locale, _key, n, count, **params)

    def _locale_url(path: str, target_locale: Optional[str] = None) -> str:
        return i18n_locale_url(path, target_locale or locale)

    def _format_date(
        d: Any,
        style_or_locale: str = "long",
        style: Optional[str] = None,
    ) -> str:
        if style is not None:
            return i18n_format_date(d, style_or_locale, style)
        if style_or_locale in SUPPORTED_LOCALE_SET:
            return i18n_format_date(d, style_or_locale, "long")
        return i18n_format_date(d, locale, style_or_locale)

    def _format_number(
        n: Any,
        max_dec_or_locale: Any = None,
        max_dec: Optional[int] = None,
    ) -> str:
        if isinstance(max_dec_or_locale, str) and max_dec_or_locale in SUPPORTED_LOCALE_SET:
            return i18n_format_number(n, max_dec_or_locale, max_dec)
        return i18n_format_number(n, locale, max_dec_or_locale)

    def _format_percent(
        pct: Any,
        max_dec_or_locale: Any = 1,
        max_dec: Optional[int] = None,
    ) -> str:
        if isinstance(max_dec_or_locale, str) and max_dec_or_locale in SUPPORTED_LOCALE_SET:
            return i18n_format_percent(
                pct, max_dec_or_locale, 1 if max_dec is None else max_dec
            )
        return i18n_format_percent(pct, locale, max_dec_or_locale)

    def _format_ms(
        ms: Any,
        max_dec_or_locale: Any = 1,
        max_dec: Optional[int] = None,
    ) -> str:
        if isinstance(max_dec_or_locale, str) and max_dec_or_locale in SUPPORTED_LOCALE_SET:
            return i18n_format_ms(
                ms, max_dec_or_locale, 1 if max_dec is None else max_dec
            )
        return i18n_format_ms(ms, locale, max_dec_or_locale)

    def _format_bytes(
        value: Any,
        unit: str,
        max_dec_or_locale: Any = 1,
        max_dec: Optional[int] = None,
    ) -> str:
        if isinstance(max_dec_or_locale, str) and max_dec_or_locale in SUPPORTED_LOCALE_SET:
            return i18n_format_bytes(
                value, unit, max_dec_or_locale, 1 if max_dec is None else max_dec
            )
        return i18n_format_bytes(value, unit, locale, max_dec_or_locale)

    def _format_currency(
        amount: Any,
        currency_or_locale: str = "USD",
        currency: Optional[str] = None,
    ) -> str:
        if currency is not None:
            return i18n_format_currency(amount, currency_or_locale, currency)
        if currency_or_locale in SUPPORTED_LOCALE_SET:
            return i18n_format_currency(amount, currency_or_locale, "USD")
        return i18n_format_currency(amount, locale, currency_or_locale)

    return {
        "locale": locale,
        "bcp47_locale": BCP47_TAGS[locale],
        "supported_locales": SUPPORTED_LOCALES,
        "locale_endonyms": LOCALE_ENDONYMS,
        "og_locale": OG_LOCALES[locale],
        "og_locale_alternates": og_locale_alternates,
        "canonical_url": canonical_url,
        "hreflang_alternates": hreflang_alternates,
        "locale_url_mode": is_tier1,
        "locale_switch_urls": locale_switch_urls,
        "i18n_bundle_url": client_bundle_url(bundle_name, locale),
        "i18n_client_config": build_i18n_client_config(locale),
        "t": _t,
        "tn": _tn,
        "locale_url": _locale_url,
        "format_date": _format_date,
        "format_number": _format_number,
        "format_percent": _format_percent,
        "format_ms": _format_ms,
        "format_bytes": _format_bytes,
        "format_currency": _format_currency,
    }


def _mark_no_store(response: Response) -> Response:
    """Set no-store cache headers on authenticated HTML responses.

    Args:
        response: Outgoing FastAPI response object.

    Returns:
        Response: The updated response with `Cache-Control` and `Pragma` headers.
    """
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


def _set_locale_cookie(response: Response, locale: str) -> None:
    """Persist the non-HttpOnly UI language preference cookie on a response."""
    response.set_cookie(
        key=LOCALE_COOKIE_NAME,
        value=validate_locale(locale),
        max_age=31536000,
        path="/",
        samesite="lax",
        secure=settings.cookie_secure,
        httponly=False,
    )


def _persist_query_lang_cookie(request: Request, response: Response) -> None:
    """Persist an allowlisted `?lang=` parameter into `deadhook_locale`."""
    query_lang = request.query_params.get("lang")
    if is_supported_locale(query_lang):
        _set_locale_cookie(response, validate_locale(query_lang))


BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(
    directory=str(BASE_DIR / "templates"),
    context_processors=[_i18n_context],
)
templates.env.globals["base_url"] = settings.BASE_URL.rstrip("/")
templates.env.globals["app_version"] = getattr(settings, "APP_VERSION", "1.0.0")
templates.env.globals["supported_locales"] = SUPPORTED_LOCALES
templates.env.globals["locale_endonyms"] = LOCALE_ENDONYMS


@pass_context
def _filter_format_date(ctx: Any, d: Any, style: str = "long") -> str:
    return i18n_format_date(d, ctx.get("locale", DEFAULT_LOCALE), style)


@pass_context
def _filter_format_number(
    ctx: Any, n: Any, max_dec: Optional[int] = None
) -> str:
    return i18n_format_number(n, ctx.get("locale", DEFAULT_LOCALE), max_dec)


@pass_context
def _filter_format_percent(ctx: Any, pct: Any, max_dec: int = 1) -> str:
    return i18n_format_percent(pct, ctx.get("locale", DEFAULT_LOCALE), max_dec)


@pass_context
def _filter_format_ms(ctx: Any, ms: Any, max_dec: int = 1) -> str:
    return i18n_format_ms(ms, ctx.get("locale", DEFAULT_LOCALE), max_dec)


@pass_context
def _filter_format_bytes(
    ctx: Any, value: Any, unit: str, max_dec: Optional[int] = 1
) -> str:
    return i18n_format_bytes(
        value, unit, ctx.get("locale", DEFAULT_LOCALE), max_dec
    )


@pass_context
def _filter_format_currency(
    ctx: Any, amount: Any, currency: str = "USD"
) -> str:
    return i18n_format_currency(
        amount, ctx.get("locale", DEFAULT_LOCALE), currency
    )


@pass_context
def _filter_locale_url(
    ctx: Any, path: str, target_locale: Optional[str] = None
) -> str:
    return i18n_locale_url(path, target_locale or ctx.get("locale", DEFAULT_LOCALE))


templates.env.filters["format_date"] = _filter_format_date
templates.env.filters["format_number"] = _filter_format_number
templates.env.filters["format_percent"] = _filter_format_percent
templates.env.filters["format_ms"] = _filter_format_ms
templates.env.filters["format_bytes"] = _filter_format_bytes
templates.env.filters["format_currency"] = _filter_format_currency
templates.env.filters["locale_url"] = _filter_locale_url


def _filter_redact_url(value: Any) -> str:
    """Mask secret query parameter values in a URL for display."""
    return redact_url_query(str(value)) if value else ""


templates.env.filters["redact_url"] = _filter_redact_url


@lru_cache(maxsize=64)
def _static_version(relative_path: str) -> str:
    """Return a short content hash for a static asset.

    Args:
        relative_path: Asset path relative to `app/static`.

    Returns:
        str: First 10 hex characters of the SHA-256 digest, or `"0"` on error.
    """
    try:
        with (BASE_DIR / "static" / relative_path).open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()[:10]
    except OSError:
        return "0"


templates.env.globals["static_url"] = (
    lambda name: f"/static/{name}?v={_static_version(name)}"
)


def render_404_page(request: Request) -> HTMLResponse:
    """Render the localized branded 404 page without canonical or indexation signals."""
    req_path = request.url.path or "/"
    loc = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    for candidate in NON_DEFAULT_LOCALES:
        if req_path == f"/{candidate}" or req_path.startswith(f"/{candidate}/"):
            loc = candidate
            break
    request.state.locale = loc
    request.state.is_tier1 = False
    request.state.omit_canonical = True
    return templates.TemplateResponse(
        request=request,
        name="404.html",
        context=_common_context(loc),
        status_code=404,
        headers={
            "X-Robots-Tag": "noindex, nofollow",
            "Cache-Control": "no-store",
        },
    )


def render_500_page(request: Request) -> HTMLResponse:
    """Render the localized branded 500 page without canonical or indexation signals.

    Callers outside the normal middleware stack must set their own
    `Cache-Control: no-store`; this function always includes it.
    """
    req_path = request.url.path or "/"
    loc = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    for candidate in NON_DEFAULT_LOCALES:
        if req_path == f"/{candidate}" or req_path.startswith(f"/{candidate}/"):
            loc = candidate
            break
    request.state.locale = loc
    request.state.is_tier1 = False
    request.state.omit_canonical = True
    return templates.TemplateResponse(
        request=request,
        name="500.html",
        context=_common_context(loc),
        status_code=500,
        headers={
            "X-Robots-Tag": "noindex, nofollow",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
            "Content-Security-Policy": (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self'; "
                "img-src 'self' data: https:; "
                "object-src 'none'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none';"
            ),
        },
    )


_LOCALIZED_US_JURISDICTION = {
    "en": "United States",
    "es": "Estados Unidos",
    "fr": "les États-Unis",
    "nl": "de Verenigde Staten",
}


def _localized_jurisdiction(locale: str) -> str:
    raw = (settings.OPERATOR_JURISDICTION or "United States").strip()
    if raw == "United States":
        return _LOCALIZED_US_JURISDICTION.get(locale, raw)
    return raw


def _common_context(locale: str = DEFAULT_LOCALE) -> dict:
    """Return shared brand, retention, quota, and email flags for templates.

    Args:
        locale: Active locale used to format the legal effective date.

    Returns:
        dict: Common template context variables.
    """
    return {
        "app_name": settings.APP_NAME,
        "base_url": settings.BASE_URL.rstrip("/"),
        "docs_enabled": bool(settings.DEBUG),
        "support_email": (settings.SUPPORT_EMAIL or "").strip() or None,
        "legal_email": (settings.LEGAL_EMAIL or "").strip() or None,
        "privacy_email": (settings.PRIVACY_EMAIL or "").strip() or None,
        "operator_jurisdiction": _localized_jurisdiction(locale),
        "email_configured": is_email_configured(),
        "legal_effective_date": i18n_format_date(
            LEGAL_EFFECTIVE_DATE, locale, "long"
        ),
        "legal_effective_date_iso": LEGAL_EFFECTIVE_DATE.isoformat(),
        "free_delivered_days": settings.RETENTION_FREE_DELIVERED_DAYS,
        "free_dlq_days": settings.RETENTION_FREE_DEAD_LETTER_DAYS,
        "pro_delivered_days": settings.RETENTION_DEFAULT_DELIVERED_DAYS,
        "pro_dlq_days": settings.RETENTION_DEFAULT_DEAD_LETTER_DAYS,
        "partition_retention_months": settings.PARTITION_RETENTION_MONTHS,
        "schema_drift_retention_days": settings.SCHEMA_DRIFT_RETENTION_DAYS,
        "session_expiry_days": max(1, settings.SESSION_EXPIRY_SECONDS // 86400),
        "session_idle_minutes": max(1, settings.SESSION_IDLE_TIMEOUT_SECONDS // 60),
        "session_cookie_name": settings.session_cookie_name,
        "two_fa_pending_cookie_name": get_2fa_pending_cookie_name(),
        "oauth_nonce_cookie_name": get_oauth_nonce_cookie_name(),
        "free_daily_quota": settings.INGEST_DAILY_QUOTA_FREE,
        "pro_daily_quota": settings.INGEST_DAILY_QUOTA_PRO,
    }


_FAVICON_ICO_PATH = BASE_DIR / "static" / "favicon.ico"
_FAVICON_ICO_EXISTS = _FAVICON_ICO_PATH.exists()


@router.api_route("/robots.txt", methods=["GET", "HEAD"], response_class=PlainTextResponse)
async def robots_txt(request: Request):
    """Return `robots.txt` directives for search engine and AI crawlers."""
    base = settings.BASE_URL.rstrip("/")
    body = (
        "User-agent: *\n"
        "Disallow: /api/\n"
        "Disallow: /wh/\n"
        "Disallow: /metrics\n"
        "Disallow: /auth/oauth/\n"
        "Disallow: /healthz\n"
        "Disallow: /readyz\n"
        "Disallow: /docs\n"
        "Disallow: /redoc\n"
        "Disallow: /openapi.json\n"
        "\n"
        "User-agent: OAI-SearchBot\n"
        "Allow: /\n"
        "\n"
        "User-agent: GPTBot\n"
        "Allow: /\n"
        "\n"
        "User-agent: PerplexityBot\n"
        "Allow: /\n"
        "\n"
        "User-agent: Claude-SearchBot\n"
        "Allow: /\n"
        "\n"
        "User-agent: ClaudeBot\n"
        "Allow: /\n"
        "\n"
        "User-agent: Google-Extended\n"
        "Allow: /\n"
        "\n"
        "User-agent: Applebot-Extended\n"
        "Allow: /\n"
        "\n"
        "User-agent: Bytespider\n"
        "Disallow: /\n"
        "\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    etag = f'"{hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "public, max-age=3600"},
        )
    return PlainTextResponse(
        content=body,
        headers={"ETag": etag, "Cache-Control": "public, max-age=3600"},
    )


def _cached_text_response(
    request: Request,
    body: str,
    *,
    media_type: str = "text/plain; charset=utf-8",
    max_age: int = 3600,
) -> Response:
    """Return a cacheable text/JSON discovery response with ETag revalidation."""
    etag = f'"{hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]}"'
    cache_headers = {"ETag": etag, "Cache-Control": f"public, max-age={max_age}"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=cache_headers)
    return Response(content=body, media_type=media_type, headers=cache_headers)


@router.get("/llms.txt", response_class=PlainTextResponse)
async def llms_txt(request: Request):
    """Return a curated Markdown discovery index for AI systems (llms.txt)."""
    base = settings.BASE_URL.rstrip("/")
    body = f"""# DeadHook

> Asynchronous webhook buffer, HMAC-verifying proxy, and dead-letter queue (DLQ) for Stripe, Shopify, GitHub, Twilio, and custom HTTP webhooks.

DeadHook sits between third-party webhook emitters and your application servers. It buffers raw payload bytes before acknowledging with `202 Accepted`, verifies provider HMAC signatures, encrypts payloads and secrets at rest with AES-256-GCM, retries transient `5xx`/`429`/timeout failures with exponential backoff and full jitter, isolates permanent `4xx` or exhausted events in a replayable DLQ, and provides a WebSocket CLI tunnel (`deadhook listen` / `deadhook tail`) for local development.

## Core Pages & Documentation
- [Home & Live Simulator]({base}/): Product overview, live ingress/503/DLQ simulator, pricing, and technical FAQ.
- [Developer Guide]({base}/guide): Complete reference for webhook ingestion, 19 endpoint settings, provider HMAC presets, CLI tunneling, JSON transformations, and error classification.
- [Full Technical Reference (llms-full.txt)]({base}/llms-full.txt): Single-file technical specification for LLM ingestion.

## Free Interactive Webhook Tools (Client-Side)
- [Webhook Tools Hub]({base}/tools): Browser-based utilities running 100% locally via Web Crypto API.
- [Multi-Provider HMAC Signature Verifier]({base}/tools/hmac-verifier): Verify and generate Stripe, Shopify, GitHub, Twilio, and DeadHook signatures locally.
- [Exponential Backoff & Jitter Calculator]({base}/tools/backoff-calculator): Model retry schedules, 24h ceiling, and circuit-breaker thresholds.
- [JSON Payload Transform Playground]({base}/tools/payload-transform): Test declarative `extract_root`, `rename`, `remove`, `set`, and `mask` rules.

## Provider Integration Guides
- [Provider Integrations Hub]({base}/integrations): Overview of built-in webhook presets and signature verification.
- [Stripe Webhooks]({base}/integrations/stripe): `Stripe-Signature` (`t=...,v1=`), 300s replay window, raw-byte preservation, and DLQ replay.
- [Shopify Webhooks]({base}/integrations/shopify): `X-Shopify-Hmac-Sha256`, 5-second timeout protection, and `X-Shopify-Topic` filtering.
- [GitHub Webhooks]({base}/integrations/github): `X-Hub-Signature-256`, `X-GitHub-Event` routing, and multi-target fan-out.
- [Twilio Webhooks]({base}/integrations/twilio): `X-Twilio-Signature` HMAC-SHA1 over URL + sorted form parameters.

## Source & Policies
- [GitHub Repository (AGPL-3.0-only)](https://github.com/Kharonn00/Deadhook): Open-source codebase and self-hosting instructions.
- [Privacy Policy]({base}/privacy): Encryption at rest, retention windows, and tenant isolation.
- [Terms of Service]({base}/terms): Quotas, acceptable use, and billing terms.
- [Security Policy]({base}/.well-known/security.txt): Vulnerability disclosure contact.
"""
    return _cached_text_response(request, body, media_type="text/plain; charset=utf-8")


@router.get("/llms-full.txt", response_class=PlainTextResponse)
async def llms_full_txt(request: Request):
    """Return a concise single-file technical reference for AI systems."""
    base = settings.BASE_URL.rstrip("/")
    body = f"""# DeadHook — Technical Reference

Canonical URL: {base}/
Source Code: https://github.com/Kharonn00/Deadhook (AGPL-3.0-only)
Locales: en ({base}/), es ({base}/es), fr ({base}/fr), nl ({base}/nl)

## 1. Architecture & Guarantees
- **Ingest Endpoint**: `POST/PUT/PATCH/DELETE /wh/{{token_or_slug}}` buffers the exact raw HTTP body as `LargeBinary` (no JSON re-serialization drift), validates optional provider HMAC signatures, persists the event, and responds `HTTP 202 Accepted`.
- **At-Rest Encryption**: Payloads, headers, signing secrets, provider secrets, custom headers, egress proxy URLs, and mTLS private keys are encrypted with AES-256-GCM (`DHG1` envelope).
- **Outbound Signing**: Deliveries include `X-DeadHook-Signature: t=<unix>,v1=<hmac_sha256_hex>` signed over `t=<timestamp>.<raw_payload>`.
- **Retry & Backoff Formula**: `delay = min(t_max, t_base * 2^(attempt - 1)) ± jitter`.
  - `2xx`: Delivered.
  - `5xx`, `429`, network/timeout: Retried up to `max_retries` (or 24h `MAX_EVENT_RETRY_AGE_SEC` ceiling for automatic retries).
  - Non-transient `4xx` & exhausted retries: Routed to Dead-Letter Queue (`dead_letter`) + Discord/Slack alerts.
- **Circuit Breaker**: `CLOSED` -> `OPEN` (5 consecutive failures) -> `HALF_OPEN` (30s cooldown, 1 probe) -> `CLOSED` (2 successes), with flap escalation up to 1,800s.
- **Security**: DNS IP pinning + SSRF CIDR blocking (private/metadata ranges), TLS 1.2+, optional mTLS client certificates, optional encrypted egress proxy, per-domain rate/concurrency caps, and query/header redaction on read.

## 2. Supported Provider Presets
| Provider | Signature Header | Algorithm | Event Type Extraction |
|---|---|---|---|
| Stripe | `Stripe-Signature` (`t=...,v1=...`) | HMAC-SHA256 (`"{{t}}.{{raw_body}}"`, 300s tolerance) | JSON `type` |
| Shopify | `X-Shopify-Hmac-Sha256` | Base64 HMAC-SHA256 (`raw_body`) | `X-Shopify-Topic` |
| GitHub | `X-Hub-Signature-256` (`sha256=...`) | Hex HMAC-SHA256 (`raw_body`) | `X-GitHub-Event` |
| Twilio | `X-Twilio-Signature` | Base64 HMAC-SHA1 (`url + sorted_form_params`) | `SmsStatus` / `CallStatus` |

## 3. CLI Local Tunneling
- `deadhook listen -e <slug> -f http://localhost:3000/webhook -k <api_key>` — Streams live webhooks over an authenticated WebSocket tunnel to localhost without exposing public ports.
- `deadhook tail -e <slug> -k <api_key>` — Streams live event metadata and statuses to stdout.

## 4. Declarative Payload Transformations (Pro)
- Operations: `extract_root`, `rename`, `remove`, `set`, `mask` (supports dot notation and `items[0]` array indexing, max depth 12, max index 100). Original `raw_payload` remains immutable for replay.

## 5. Plans & Quotas
- **Free ($0/month)**: {settings.INGEST_DAILY_QUOTA_FREE} webhooks/day, {settings.RETENTION_FREE_DELIVERED_DAYS * 24}h delivered / {settings.RETENTION_FREE_DEAD_LETTER_DAYS}d DLQ retention, 3 active endpoints (10 total), 1 active fan-out target (3 total), HMAC verification, CLI tunnel.
- **Pro ($19/month)**: {settings.INGEST_DAILY_QUOTA_PRO} webhooks/day, {settings.RETENTION_DEFAULT_DELIVERED_DAYS}d delivered / {settings.RETENTION_DEFAULT_DEAD_LETTER_DAYS}d DLQ retention, unlimited endpoints, up to 10 active fan-out targets, declarative JSON transforms, optional cold-storage archival.
"""
    return _cached_text_response(request, body, media_type="text/plain; charset=utf-8")


@router.get("/.well-known/security.txt", response_class=PlainTextResponse)
async def security_txt(request: Request):
    """Return RFC 9116 security contact metadata."""
    base = settings.BASE_URL.rstrip("/")
    contact_email = (settings.SUPPORT_EMAIL or "").strip() or "support@deadhook.dev"
    body = (
        f"Contact: mailto:{contact_email}\n"
        "Contact: https://github.com/Kharonn00/Deadhook/security/advisories/new\n"
        "Expires: 2027-12-08T00:00:00.000Z\n"
        "Preferred-Languages: en, es, fr, nl\n"
        f"Canonical: {base}/.well-known/security.txt\n"
    )
    return _cached_text_response(
        request, body, media_type="text/plain; charset=utf-8", max_age=86400
    )


@router.get("/site.webmanifest")
async def site_webmanifest(request: Request):
    """Return the Web App Manifest for DeadHook."""
    manifest = {
        "name": settings.APP_NAME or "DeadHook",
        "short_name": settings.APP_NAME or "DeadHook",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#090A0F",
        "theme_color": "#090A0F",
        "icons": [
            {
                "src": f"/static/icon-192.png?v={_static_version('icon-192.png')}",
                "sizes": "192x192",
                "type": "image/png",
            },
            {
                "src": f"/static/icon-512.png?v={_static_version('icon-512.png')}",
                "sizes": "512x512",
                "type": "image/png",
            },
        ],
    }
    body = json.dumps(manifest, separators=(",", ":"))
    return _cached_text_response(
        request,
        body,
        media_type="application/manifest+json",
        max_age=86400,
    )


@router.api_route("/sitemap.xml", methods=["GET", "HEAD"])
async def sitemap_xml(request: Request):
    """Return a multilingual XML sitemap with bidirectional hreflang links."""
    base = settings.BASE_URL.rstrip("/")
    # Omit <lastmod> because checkout timestamps reset on every deploy.
    url_blocks: list[str] = []
    for canon_path in CANONICAL_TIER1_PATHS:
        alternates = build_hreflang_alternates(base, canon_path)
        links_xml = "".join(
            f'<xhtml:link rel="alternate" hreflang="{xml_escape(code)}" '
            f'href="{xml_escape(href)}"/>'
            for code, href in alternates
        )
        for loc in SUPPORTED_LOCALES:
            loc_url = canonical_url_for(base, canon_path, loc)
            url_blocks.append(
                f"<url><loc>{xml_escape(loc_url)}</loc>{links_xml}</url>"
            )

    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:xhtml="http://www.w3.org/1999/xhtml">'
        f"{''.join(url_blocks)}</urlset>"
    )
    etag = f'"{hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "public, max-age=3600"},
        )
    return Response(
        body,
        media_type="application/xml",
        headers={"ETag": etag, "Cache-Control": "public, max-age=3600"},
    )


@router.get("/i18n/{bundle}-{locale}.js", include_in_schema=False)
async def client_i18n_bundle(bundle: str, locale: str, request: Request):
    """Serve a startup-compiled client translation bundle for one locale.

    Emit immutable caching only when the `?v=` query parameter matches the
    current content hash so unversioned URLs never poison shared caches.
    """
    compiled = get_client_bundle(bundle, locale)
    if compiled is None:
        raise HTTPException(status_code=404, detail="Not found")

    version_param = request.query_params.get("v")
    cache_control = (
        "public, max-age=31536000, immutable"
        if version_param == compiled.version
        else "public, max-age=3600"
    )
    headers = {
        "ETag": compiled.etag,
        "Cache-Control": cache_control,
        "X-Content-Type-Options": "nosniff",
    }
    if request.headers.get("if-none-match") == compiled.etag:
        return Response(status_code=304, headers=headers)
    return Response(
        content=compiled.body,
        media_type="application/javascript; charset=utf-8",
        headers=headers,
    )


@router.post("/api/preferences/locale")
async def set_locale_preference(
    payload: LocalePreferenceRequest,
    request: Request,
    response: Response,
) -> dict[str, str]:
    """Persist the user's UI language preference in the `deadhook_locale` cookie."""
    if not validate_csrf_request(request):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.auth.csrf_required",
        )

    client_ip = get_client_ip(request)
    allowed, retry_after = await locale_pref_limiter.acquire(
        f"locale_pref:{client_ip}",
        rate_per_minute=60,
        burst=20,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code="errors.auth.rate_limit_wait",
            error_params={
                "prefix_code": "errors.api.rate_limit_requests",
                "count": wait_sec,
            },
            headers={"Retry-After": str(wait_sec)},
        )

    _set_locale_cookie(response, payload.locale)
    return {"status": "ok", "locale": payload.locale}


@router.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    """Return the favicon file or redirect to the SVG icon."""
    if _FAVICON_ICO_EXISTS:
        return FileResponse(
            _FAVICON_ICO_PATH,
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    return RedirectResponse(
        url="/static/favicon.svg",
        status_code=307,
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _render_cached_landing(request: Request, locale: str) -> Response:
    """Render a cookie-independent public landing page with public caching.

    The route takes no user dependency and emits no Vary or Set-Cookie headers,
    so shared caches serve each locale path safely without cache poisoning.
    """
    loc = validate_locale(locale)
    request.state.locale = loc
    request.state.is_tier1 = True
    request.state.i18n_bundle = "landing"
    resp = templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={
            **_common_context(loc),
            "user": None,
        },
    )
    etag = f'"{loc}-{hashlib.sha256(resp.body).hexdigest()[:16]}"'
    cache_headers = {"ETag": etag, "Cache-Control": "public, max-age=300"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=cache_headers)
    resp.headers.update(cache_headers)
    return resp


@router.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def landing_or_dashboard(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the English landing page for visitors or the dashboard for users.

    Unauthenticated requests always render English and omit `no-store`.
    Authenticated requests resolve the Tier 2 locale and emit `no-store`.
    """
    if user is None:
        request.state.locale = DEFAULT_LOCALE
        request.state.is_tier1 = True
        request.state.i18n_bundle = "landing"
        resp = templates.TemplateResponse(
            request=request,
            name="landing.html",
            context={
                **_common_context(DEFAULT_LOCALE),
                "user": None,
            },
        )
        etag = f'"en-{hashlib.sha256(resp.body).hexdigest()[:16]}"'
        if request.headers.get("if-none-match") == etag:
            return Response(
                status_code=304,
                headers={
                    "ETag": etag,
                    "Cache-Control": "private, max-age=300",
                    "Vary": "Cookie",
                },
            )
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "private, max-age=300"
        resp.headers["Vary"] = "Cookie"
        return resp

    request.state.locale = resolve_request_locale(
        request, path_locale=None, allow_query_lang=False
    )
    resp = await render_dashboard(request, user, db)
    resp.headers["Vary"] = "Cookie"
    return resp


@router.get("/landing", response_class=HTMLResponse)
async def landing_page(request: Request):
    """Return the English public landing page for all visitors."""
    return _render_cached_landing(request, DEFAULT_LOCALE)


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_view(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the live dashboard console or redirect to login.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.
        db: Async database session.

    Returns:
        Response: Rendered dashboard page or redirect to `/login`.
    """
    if user is None:
        next_param = quote(request.url.path, safe="")
        return RedirectResponse(url=f"/login?next={next_param}")
    return await render_dashboard(request, user, db)


async def render_dashboard(request: Request, user: Optional[User], db: AsyncSession):
    """Read user metrics and render the dashboard console view.

    Args:
        request: Incoming FastAPI request object.
        user: Authenticated user, or `None`.
        db: Async database session.

    Returns:
        Response: Rendered `index.html` response with no-store cache headers.
    """
    # Read per-status event counts scoped to the current user.
    user_ep_subquery = None
    if user:
        user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)

    status_counts_stmt = select(
        WebhookEvent.status, func.count(WebhookEvent.id)
    ).group_by(WebhookEvent.status)
    if user_ep_subquery is not None:
        status_counts_stmt = status_counts_stmt.where(
            WebhookEvent.endpoint_id.in_(user_ep_subquery)
        )

    counts_res = await db.execute(status_counts_stmt)
    counts_map = dict(counts_res.all())

    delivered = counts_map.get(EventStatus.DELIVERED, 0)
    retrying = counts_map.get(EventStatus.RETRYING, 0)
    dead_letter = counts_map.get(EventStatus.DEAD_LETTER, 0)
    pending = counts_map.get(EventStatus.PENDING, 0)
    filtered = counts_map.get(EventStatus.FILTERED, 0)
    total_events = sum(counts_map.values())

    resolved_total = delivered + dead_letter
    success_rate = (
        (delivered / resolved_total * 100.0) if resolved_total > 0 else 100.0
    )

    # Read recent events scoped to the current user with optional filters.
    filter_status = (request.query_params.get("status") or "").strip()
    filter_endpoint_id = (request.query_params.get("endpoint_id") or "").strip()
    filter_q = (request.query_params.get("q") or "").strip()

    events_stmt = (
        select(WebhookEvent)
        .options(
            selectinload(WebhookEvent.endpoint),
            # Skip the payload BLOB and query params in the SSR list. Headers
            # stay loaded because `provider` may fall back to header
            # detection and the drawer renders them.
            defer(WebhookEvent.raw_payload),
            defer(WebhookEvent.query_params),
        )
        .order_by(desc(WebhookEvent.created_at))
        .limit(30)
    )
    if user_ep_subquery is not None:
        events_stmt = events_stmt.where(
            WebhookEvent.endpoint_id.in_(user_ep_subquery)
        )
    if filter_status:
        try:
            events_stmt = events_stmt.where(
                WebhookEvent.status == EventStatus(filter_status)
            )
        except ValueError:
            filter_status = ""
    if filter_endpoint_id:
        events_stmt = events_stmt.where(WebhookEvent.endpoint_id == filter_endpoint_id)
    if filter_q:
        # Fast path: a clean `evt_*` prefix becomes an ID range scan on the
        # primary key instead of a full `ILIKE '%...%'` scan. Uppercase input
        # is folded because stored IDs are lowercase. Wildcard guard applies
        # to the suffix only; the literal `evt_` prefix contains `_`.
        probe = filter_q.lower()
        suffix = probe[4:] if probe.startswith("evt_") else ""
        if suffix and suffix.isascii() and suffix.isalnum():
            # Lexicographic upper bound: increment the last character. Any
            # string starting with `probe` sorts before this bound.
            range_end = probe[:-1] + chr(ord(probe[-1]) + 1)
            events_stmt = events_stmt.where(
                WebhookEvent.id >= probe, WebhookEvent.id < range_end
            )
        else:
            escaped_q = (
                filter_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            events_stmt = events_stmt.where(
                WebhookEvent.id.ilike(f"%{escaped_q}%", escape="\\")
            )

    events_res = await db.execute(events_stmt)
    events = events_res.scalars().all()

    # Read endpoints scoped to the current user (project only dropdown columns).
    endpoints_stmt = select(Endpoint.id, Endpoint.name, Endpoint.slug).order_by(
        desc(Endpoint.created_at)
    )
    if user:
        endpoints_stmt = endpoints_stmt.where(Endpoint.user_id == user.id)

    ep_res = await db.execute(endpoints_stmt)
    endpoints = [
        {"id": row.id, "name": row.name, "slug": row.slug}
        for row in ep_res.all()
    ]

    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "app"

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                **_common_context(locale),
                "user": user,
                "stats": {
                    "total": total_events,
                    "delivered": delivered,
                    "retrying": retrying,
                    "dead_letter": dead_letter,
                    "pending": pending,
                    "filtered": filtered,
                    "success_rate": round(success_rate, 1),
                },
                "events": events,
                "endpoints": endpoints,
                "filter_status": filter_status,
                "filter_endpoint_id": filter_endpoint_id,
                "filter_q": filter_q,
                "nav_active": "dashboard",
            },
        )
    )


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the login page or redirect authenticated users to the dashboard."""
    if user:
        return RedirectResponse(url="/dashboard")
    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "public"
    resp = templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            **_common_context(locale),
            "user": None,
            "github_oauth_enabled": is_oauth_configured("github"),
            "google_oauth_enabled": is_oauth_configured("google"),
            "error_msg": _resolve_auth_redirect_error(
                request.query_params.get("error"), locale
            ),
        },
    )
    _persist_query_lang_cookie(request, resp)
    return _mark_no_store(resp)


def _render_register(
    request: Request,
    user: Optional[User],
    locale: str,
) -> Response:
    """Render the registration page locked to a Tier 1 locale."""
    if user:
        return _mark_no_store(
            RedirectResponse(url="/dashboard", headers={"Vary": "Cookie"})
        )
    loc = validate_locale(locale)
    request.state.locale = loc
    request.state.is_tier1 = True
    request.state.i18n_bundle = "public"
    resp = templates.TemplateResponse(
        request=request,
        name="register.html",
        context={
            **_common_context(loc),
            "user": None,
            "github_oauth_enabled": is_oauth_configured("github"),
            "google_oauth_enabled": is_oauth_configured("google"),
            "error_msg": _resolve_auth_redirect_error(
                request.query_params.get("error"), loc
            ),
        },
    )
    resp.headers["Vary"] = "Cookie"
    resp.headers["Cache-Control"] = "private, no-cache"
    return resp


@router.get("/register", response_class=HTMLResponse)
async def register_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the English registration page or redirect signed-in users."""
    return _render_register(request, user, DEFAULT_LOCALE)


@router.get("/signup")
async def signup_redirect(request: Request):
    """Permanently redirect legacy /signup alias to /register."""
    qs = request.url.query
    target = f"/register?{qs}" if qs else "/register"
    return RedirectResponse(url=target, status_code=301)


@router.get("/auth/2fa", response_class=HTMLResponse)
async def two_factor_challenge_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the 2FA challenge page or redirect authenticated users."""
    if user:
        return RedirectResponse(url="/dashboard")
    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "public"
    resp = templates.TemplateResponse(
        request=request,
        name="two_factor.html",
        context={**_common_context(locale), "user": None},
    )
    _persist_query_lang_cookie(request, resp)
    return resp


@router.get("/auth/otp", response_class=HTMLResponse)
async def otp_login_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the passwordless email OTP login page or redirect signed-in users."""
    if user:
        return RedirectResponse(url="/dashboard")
    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "public"
    resp = templates.TemplateResponse(
        request=request,
        name="otp_login.html",
        context={**_common_context(locale), "user": None},
    )
    _persist_query_lang_cookie(request, resp)
    return resp


@router.get("/auth/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the password reset request page or redirect signed-in users."""
    if user:
        return RedirectResponse(url="/dashboard")
    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "public"
    resp = templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={**_common_context(locale), "user": None},
    )
    _persist_query_lang_cookie(request, resp)
    return resp


@router.get("/auth/reset-password", response_class=HTMLResponse)
async def reset_password_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the password reset confirmation form without claiming the token."""
    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "app" if user is not None else "public"
    resp = templates.TemplateResponse(
        request=request,
        name="reset_password.html",
        context={
            **_common_context(locale),
            "user": user,
            "token": (request.query_params.get("token") or "").strip(),
        },
    )
    _persist_query_lang_cookie(request, resp)
    return resp


@router.get("/auth/verify-email", response_class=HTMLResponse)
async def verify_email_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the email verification confirmation page without claiming the token."""
    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "app" if user is not None else "public"
    resp = templates.TemplateResponse(
        request=request,
        name="verify_email.html",
        context={
            **_common_context(locale),
            "user": user,
            "token": (request.query_params.get("token") or "").strip(),
        },
    )
    _persist_query_lang_cookie(request, resp)
    return resp


@router.get("/events/{event_id}", response_class=HTMLResponse)
async def event_detail_page(
    event_id: str,
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the event detail page for one webhook event.

    Args:
        event_id: Target `WebhookEvent` ID.
        request: Incoming FastAPI request object.
        user: Optional authenticated user.
        db: Async database session.

    Returns:
        Response: Rendered `event_detail.html` response or redirect to `/login`.

    Raises:
        HTTPException: With 404 when the event does not exist or is unauthorized.
    """
    if user is None:
        next_param = quote(request.url.path, safe="")
        return RedirectResponse(url=f"/login?next={next_param}")

    stmt = (
        select(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .options(
            selectinload(WebhookEvent.endpoint),
            selectinload(WebhookEvent.attempts),
            selectinload(WebhookEvent.destination),
            selectinload(WebhookEvent.child_events).selectinload(WebhookEvent.destination),
        )
    )
    res = await db.execute(stmt)
    event = res.scalar_one_or_none()
    if not event or not event.endpoint or event.endpoint.user_id != user.id:
        raise LocalizedHTTPException(
            status_code=404,
            error_code="errors.api.event_not_found",
        )

    transformed_payload_text = None
    active_rules = None
    if event.destination and event.destination.parsed_transformation_rules:
        active_rules = event.destination.parsed_transformation_rules
    elif event.endpoint and event.endpoint.parsed_transformation_rules:
        active_rules = event.endpoint.parsed_transformation_rules

    if active_rules:
        from app.services.transform import apply_transformations
        from app.services.crypto import decrypt_payload

        try:
            raw_bytes = decrypt_payload(event.raw_payload, purpose="webhook_payload")
            mod_bytes, was_mod, _ = await asyncio.to_thread(
                apply_transformations, raw_bytes, active_rules
            )
            if was_mod:
                transformed_payload_text = mod_bytes.decode("utf-8")
        except Exception:
            pass

    # One decrypt per page render: precompute every value the template uses
    # from the payload so Jinja never evaluates the decrypting property more
    # than once (CA-04/FE-05).
    payload_text = event.payload_text
    payload_char_len = len(payload_text)

    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "app"

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="event_detail.html",
            context={
                **_common_context(locale),
                "user": user,
                "event": event,
                "payload_text": payload_text,
                "payload_char_len": payload_char_len,
                "event_type": event.event_type,
                "transformed_payload_text": transformed_payload_text,
                "redacted_headers": redact_headers(event.headers),
                "redacted_query_params": redact_query_params(event.query_params),
            },
        )
    )


@router.get("/endpoints-ui", response_class=HTMLResponse)
async def endpoints_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the endpoint and account settings management page.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.
        db: Async database session.

    Returns:
        Response: Rendered `endpoints.html` response or redirect to `/login`.
    """
    if user is None:
        next_param = quote(request.url.path, safe="")
        return RedirectResponse(url=f"/login?next={next_param}")

    endpoints_stmt = (
        select(Endpoint)
        .where(Endpoint.user_id == user.id)
        .options(selectinload(Endpoint.destinations))
        .order_by(desc(Endpoint.created_at))
    )
    ep_res = await db.execute(endpoints_stmt)
    endpoints = ep_res.scalars().all()

    endpoint_event_counts: dict[str, int] = {}
    if endpoints:
        counts_stmt = (
            select(WebhookEvent.endpoint_id, func.count(WebhookEvent.id))
            .where(WebhookEvent.endpoint_id.in_([ep.id for ep in endpoints]))
            .group_by(WebhookEvent.endpoint_id)
        )
        counts_res = await db.execute(counts_stmt)
        endpoint_event_counts = dict(counts_res.all())

    schema_drift_counts: dict[str, int] = {}
    if endpoints:
        drift_cutoff = utcnow() - timedelta(days=7)
        drift_stmt = (
            select(
                PayloadSchemaDrift.endpoint_id, func.count(PayloadSchemaDrift.id)
            )
            .where(
                PayloadSchemaDrift.endpoint_id.in_([ep.id for ep in endpoints]),
                PayloadSchemaDrift.detected_at >= drift_cutoff,
            )
            .group_by(PayloadSchemaDrift.endpoint_id)
        )
        drift_res = await db.execute(drift_stmt)
        schema_drift_counts = dict(drift_res.all())

    endpoint_circuit_status: dict[str, dict] = {}
    if endpoints:
        statuses = await asyncio.gather(
            *(circuit_breaker.get_status(f"ep_{ep.id}") for ep in endpoints)
        )
        endpoint_circuit_status = {ep.id: st for ep, st in zip(endpoints, statuses)}

    # SSR hydration for the latency SLA badges: the page renders the initial
    # state from this map instead of issuing one XHR per endpoint card.
    endpoint_latency_status: dict[str, dict] = {}
    if endpoints:
        lat_statuses = await asyncio.gather(
            *(latency_sla.get_status_async(f"ep_{ep.id}") for ep in endpoints)
        )
        endpoint_latency_status = {ep.id: st for ep, st in zip(endpoints, lat_statuses)}

    endpoint_masked_ingest_urls = {
        ep.id: mask_ingest_url(ep.secret_token)
        for ep in endpoints
    }
    ep_custom_header_keys = {
        ep.id: len(ep.custom_headers or {})
        for ep in endpoints
    }
    ep_transform_count = {
        ep.id: len(ep.parsed_transformation_rules or [])
        for ep in endpoints
    }

    oauth_res = await db.execute(
        select(OAuthAccount).where(OAuthAccount.user_id == user.id)
    )
    linked_oauth_providers = {
        oa.provider: oa.provider_email
        for oa in oauth_res.scalars().all()
    }

    # SSR hydration for the API keys list (CA-02/FE-04): the initial render
    # includes the rows so /endpoints-ui#sec-security has zero post-load
    # layout shift and zero startup XHRs.
    keys_res = await db.execute(
        select(ApiKey)
        .where(ApiKey.user_id == user.id, ApiKey.is_active.is_(True))
        .order_by(ApiKey.created_at.desc())
        .limit(100)
    )
    api_keys = keys_res.scalars().all()

    locale = validate_locale(getattr(request.state, "locale", DEFAULT_LOCALE))
    request.state.is_tier1 = False
    request.state.i18n_bundle = "app"

    endpoints_flash_config = {
        "flashError": _resolve_auth_redirect_error(
            request.query_params.get("error"), locale
        ),
        "flashOauthLinked": _resolve_oauth_linked_provider(
            request.query_params.get("oauth_linked")
        ),
    }

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="endpoints.html",
            context={
                **_common_context(locale),
                "user": user,
                "endpoints": endpoints,
                "endpoint_event_counts": endpoint_event_counts,
                "endpoint_circuit_status": endpoint_circuit_status,
                "endpoint_latency_status": endpoint_latency_status,
                "endpoint_masked_ingest_urls": endpoint_masked_ingest_urls,
                "ep_custom_header_keys": ep_custom_header_keys,
                "ep_transform_count": ep_transform_count,
                "schema_drift_counts": schema_drift_counts,
                "linked_oauth_providers": linked_oauth_providers,
                "api_keys": api_keys,
                "github_oauth_enabled": is_oauth_configured("github"),
                "google_oauth_enabled": is_oauth_configured("google"),
                "has_password": bool(user.hashed_password),
                "tunnel_manager": tunnel_manager,
                "endpoints_flash_config": endpoints_flash_config,
                "nav_active": "endpoints",
            },
        )
    )


def _render_legal_page(
    request: Request,
    user: Optional[User],
    template_name: str,
    locale: str,
) -> Response:
    """Render a Tier 1 legal document with locale-distinct ETag revalidation."""
    loc = validate_locale(locale)
    request.state.locale = loc
    request.state.is_tier1 = True
    request.state.i18n_bundle = "app" if user is not None else "public"
    resp = templates.TemplateResponse(
        request=request,
        name=template_name,
        context={
            **_common_context(loc),
            "user": user,
        },
    )
    resp.headers["Vary"] = "Cookie"
    if user is not None:
        return _mark_no_store(resp)
    etag = f'"{loc}-{hashlib.sha256(resp.body).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={
                "ETag": etag,
                "Cache-Control": "private, no-cache",
                "Vary": "Cookie",
            },
        )
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, no-cache"
    return resp


@router.api_route("/privacy", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def privacy_policy(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the English privacy policy page."""
    return _render_legal_page(request, user, "privacy.html", DEFAULT_LOCALE)


@router.api_route("/terms", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def terms_of_service(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the English terms of service page."""
    return _render_legal_page(request, user, "terms.html", DEFAULT_LOCALE)


def _render_guide_page(
    request: Request,
    user: Optional[User],
    locale: str,
    *,
    path_locked: bool = False,
) -> Response:
    """Render the developer guide publicly (Tier 1) or inside the auth shell."""
    if user is None:
        loc = validate_locale(locale)
        request.state.locale = loc
        request.state.is_tier1 = True
        request.state.i18n_bundle = "public"
        resp = templates.TemplateResponse(
            request=request,
            name="guide.html",
            context={
                **_common_context(loc),
                "user": None,
                "nav_active": "guide",
            },
        )
        resp.headers["Vary"] = "Cookie"
        etag = f'"{loc}-{hashlib.sha256(resp.body).hexdigest()[:16]}"'
        if request.headers.get("if-none-match") == etag:
            return Response(
                status_code=304,
                headers={
                    "ETag": etag,
                    "Cache-Control": "private, no-cache",
                    "Vary": "Cookie",
                },
            )
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "private, no-cache"
        return resp

    loc = (
        validate_locale(locale)
        if path_locked
        else resolve_request_locale(request, path_locale=None, allow_query_lang=False)
    )
    request.state.locale = loc
    request.state.is_tier1 = False
    request.state.i18n_bundle = "app"
    resp = _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="guide.html",
            context={
                **_common_context(loc),
                "user": user,
                "nav_active": "guide",
            },
        )
    )
    resp.headers["Vary"] = "Cookie"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@router.get("/guide", response_class=HTMLResponse)
async def guide_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the interactive developer guide page for visitors and users."""
    return _render_guide_page(request, user, DEFAULT_LOCALE, path_locked=False)


_INTEGRATION_PROVIDERS: tuple[str, ...] = ("stripe", "shopify", "github", "twilio")


def _render_cached_tier1_page(
    request: Request,
    template_name: str,
    locale: str,
    *,
    bundle: str = "public",
    extra_ctx: Optional[dict[str, Any]] = None,
) -> Response:
    """Render a cookie-independent Tier 1 public page with public caching."""
    loc = validate_locale(locale)
    request.state.locale = loc
    request.state.is_tier1 = True
    request.state.i18n_bundle = bundle
    ctx = {
        **_common_context(loc),
        "user": None,
    }
    if extra_ctx:
        ctx.update(extra_ctx)
    resp = templates.TemplateResponse(
        request=request,
        name=template_name,
        context=ctx,
    )
    etag = f'"{loc}-{hashlib.sha256(resp.body).hexdigest()[:16]}"'
    cache_headers = {"ETag": etag, "Cache-Control": "public, max-age=300"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=cache_headers)
    resp.headers.update(cache_headers)
    return resp


@router.get("/tools", response_class=HTMLResponse)
async def tools_hub_page(request: Request):
    """Return the English free webhook tools hub."""
    return _render_cached_tier1_page(request, "tools_hub.html", DEFAULT_LOCALE)


@router.get("/tools/hmac-verifier", response_class=HTMLResponse)
async def tool_hmac_page(request: Request):
    """Return the English multi-provider HMAC signature verifier tool."""
    return _render_cached_tier1_page(
        request, "tool_hmac.html", DEFAULT_LOCALE, bundle="tools"
    )


@router.get("/tools/backoff-calculator", response_class=HTMLResponse)
async def tool_backoff_page(request: Request):
    """Return the English exponential backoff and jitter calculator tool."""
    return _render_cached_tier1_page(
        request, "tool_backoff.html", DEFAULT_LOCALE, bundle="tools"
    )


@router.get("/tools/payload-transform", response_class=HTMLResponse)
async def tool_transform_page(request: Request):
    """Return the English JSON payload transform playground tool."""
    return _render_cached_tier1_page(
        request, "tool_transform.html", DEFAULT_LOCALE, bundle="tools"
    )


@router.get("/integrations", response_class=HTMLResponse)
async def integrations_hub_page(request: Request):
    """Return the English webhook provider integrations hub."""
    return _render_cached_tier1_page(request, "integrations_hub.html", DEFAULT_LOCALE)


@router.get("/integrations/{provider}", response_class=HTMLResponse)
async def integration_provider_page(request: Request, provider: str):
    """Return the English provider-specific webhook integration guide."""
    slug = provider.strip().lower()
    if slug not in _INTEGRATION_PROVIDERS:
        raise HTTPException(status_code=404, detail="Not found")
    return _render_cached_tier1_page(
        request,
        "integration_provider.html",
        DEFAULT_LOCALE,
        extra_ctx={"provider_slug": slug},
    )


def _make_localized_tier1_handlers(lang: str):
    """Create closure-bound Tier 1 route handlers for one non-default locale.

    Using a factory keeps the locale out of FastAPI handler signatures so
    query parameters cannot override the path-locked language.
    """

    async def _trailing_slash_redirect() -> RedirectResponse:
        return RedirectResponse(url=f"/{lang}", status_code=301)

    async def _localized_landing(request: Request) -> Response:
        return _render_cached_landing(request, lang)

    async def _localized_privacy(
        request: Request,
        user: Optional[User] = Depends(get_optional_user),
    ) -> Response:
        return _render_legal_page(request, user, "privacy.html", lang)

    async def _localized_terms(
        request: Request,
        user: Optional[User] = Depends(get_optional_user),
    ) -> Response:
        return _render_legal_page(request, user, "terms.html", lang)

    async def _localized_register(
        request: Request,
        user: Optional[User] = Depends(get_optional_user),
    ) -> Response:
        return _render_register(request, user, lang)

    async def _localized_signup_redirect(request: Request) -> RedirectResponse:
        qs = request.url.query
        target = f"/{lang}/register?{qs}" if qs else f"/{lang}/register"
        return RedirectResponse(url=target, status_code=301)

    async def _localized_guide(
        request: Request,
        user: Optional[User] = Depends(get_optional_user),
    ) -> Response:
        return _render_guide_page(request, user, lang, path_locked=True)

    async def _localized_tools_hub(request: Request) -> Response:
        return _render_cached_tier1_page(request, "tools_hub.html", lang)

    async def _localized_tool_hmac(request: Request) -> Response:
        return _render_cached_tier1_page(
            request, "tool_hmac.html", lang, bundle="tools"
        )

    async def _localized_tool_backoff(request: Request) -> Response:
        return _render_cached_tier1_page(
            request, "tool_backoff.html", lang, bundle="tools"
        )

    async def _localized_tool_transform(request: Request) -> Response:
        return _render_cached_tier1_page(
            request, "tool_transform.html", lang, bundle="tools"
        )

    async def _localized_integrations_hub(request: Request) -> Response:
        return _render_cached_tier1_page(request, "integrations_hub.html", lang)

    def _make_localized_provider(slug: str):
        async def _localized_provider(request: Request) -> Response:
            return _render_cached_tier1_page(
                request,
                "integration_provider.html",
                lang,
                extra_ctx={"provider_slug": slug},
            )

        return _localized_provider

    return {
        "trailing_slash_redirect": _trailing_slash_redirect,
        "localized_landing": _localized_landing,
        "localized_privacy": _localized_privacy,
        "localized_terms": _localized_terms,
        "localized_register": _localized_register,
        "localized_signup_redirect": _localized_signup_redirect,
        "localized_guide": _localized_guide,
        "localized_tools_hub": _localized_tools_hub,
        "localized_tool_hmac": _localized_tool_hmac,
        "localized_tool_backoff": _localized_tool_backoff,
        "localized_tool_transform": _localized_tool_transform,
        "localized_integrations_hub": _localized_integrations_hub,
        "provider_handlers": {
            slug: _make_localized_provider(slug) for slug in _INTEGRATION_PROVIDERS
        },
    }


def _register_localized_tier1_routes() -> None:
    """Register explicit subpath routes for non-default public locales.

    Explicit routes avoid catch-all path wildcards so invalid prefixes return
    404 and cannot shadow machine routes.
    """
    for lang in NON_DEFAULT_LOCALES:
        h = _make_localized_tier1_handlers(lang)

        router.add_api_route(
            f"/{lang}/",
            h["trailing_slash_redirect"],
            methods=["GET"],
            name=f"localized_root_slash_{lang}",
        )
        router.add_api_route(
            f"/{lang}",
            h["localized_landing"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_root_{lang}",
        )
        router.add_api_route(
            f"/{lang}/landing",
            h["localized_landing"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_landing_{lang}",
        )
        router.add_api_route(
            f"/{lang}/privacy",
            h["localized_privacy"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_privacy_{lang}",
        )
        router.add_api_route(
            f"/{lang}/terms",
            h["localized_terms"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_terms_{lang}",
        )
        router.add_api_route(
            f"/{lang}/register",
            h["localized_register"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_register_{lang}",
        )
        router.add_api_route(
            f"/{lang}/signup",
            h["localized_signup_redirect"],
            methods=["GET"],
            name=f"localized_signup_{lang}",
        )
        router.add_api_route(
            f"/{lang}/guide",
            h["localized_guide"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_guide_{lang}",
        )
        router.add_api_route(
            f"/{lang}/tools",
            h["localized_tools_hub"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_tools_hub_{lang}",
        )
        router.add_api_route(
            f"/{lang}/tools/hmac-verifier",
            h["localized_tool_hmac"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_tool_hmac_{lang}",
        )
        router.add_api_route(
            f"/{lang}/tools/backoff-calculator",
            h["localized_tool_backoff"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_tool_backoff_{lang}",
        )
        router.add_api_route(
            f"/{lang}/tools/payload-transform",
            h["localized_tool_transform"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_tool_transform_{lang}",
        )
        router.add_api_route(
            f"/{lang}/integrations",
            h["localized_integrations_hub"],
            methods=["GET"],
            response_class=HTMLResponse,
            name=f"localized_integrations_hub_{lang}",
        )
        for slug, handler in h["provider_handlers"].items():
            router.add_api_route(
                f"/{lang}/integrations/{slug}",
                handler,
                methods=["GET"],
                response_class=HTMLResponse,
                name=f"localized_integration_{slug}_{lang}",
            )


_register_localized_tier1_routes()
