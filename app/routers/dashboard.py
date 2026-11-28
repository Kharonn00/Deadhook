"""HTML, sitemap, and static metadata routes for the DeadHook web UI."""

import asyncio
import hashlib
from datetime import timedelta
from functools import lru_cache
from typing import Optional
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape
from fastapi import APIRouter, Request, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse, Response, FileResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc
from sqlalchemy.orm import selectinload, defer
from pathlib import Path

from app.database import get_db
from app.models import Endpoint, WebhookEvent, EventStatus, User, OAuthAccount, PayloadSchemaDrift, ApiKey, utcnow
from app.services.auth import get_optional_user
from app.services.email import is_email_configured
from app.services.oauth import is_oauth_configured
from app.services.tunnel import tunnel_manager
from app.services.circuit_breaker import circuit_breaker
from app.services.latency_sla import latency_sla
from app.services.redaction import redact_query_params
from app.routers.api import _format_endpoint, mask_ingest_url
from app.config import settings

router = APIRouter(include_in_schema=False)


def _csp_context(request: Request) -> dict:
    """Return the per-request CSP nonce for Jinja2 templates.

    Args:
        request: Incoming FastAPI request object.

    Returns:
        dict: Template context dictionary with `csp_nonce`.
    """
    return {"csp_nonce": getattr(request.state, "csp_nonce", "")}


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


BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(
    directory=str(BASE_DIR / "templates"),
    context_processors=[_csp_context],
)
templates.env.globals["base_url"] = settings.BASE_URL.rstrip("/")
templates.env.globals["app_version"] = getattr(settings, "APP_VERSION", "1.0.0")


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


LEGAL_EFFECTIVE_DATE = "November 28, 2026"


def _common_context() -> dict:
    """Return shared brand, retention, quota, and email flags for templates.

    Returns:
        dict: Common template context variables.
    """
    return {
        "app_name": settings.APP_NAME,
        "base_url": settings.BASE_URL.rstrip("/"),
        "docs_enabled": bool(settings.DEBUG),
        "support_email": (settings.SUPPORT_EMAIL or "").strip() or None,
        "email_configured": is_email_configured(),
        "legal_effective_date": LEGAL_EFFECTIVE_DATE,
        "free_delivered_days": settings.RETENTION_FREE_DELIVERED_DAYS,
        "free_dlq_days": settings.RETENTION_FREE_DEAD_LETTER_DAYS,
        "pro_delivered_days": settings.RETENTION_DEFAULT_DELIVERED_DAYS,
        "pro_dlq_days": settings.RETENTION_DEFAULT_DEAD_LETTER_DAYS,
        "partition_retention_months": settings.PARTITION_RETENTION_MONTHS,
        "schema_drift_retention_days": settings.SCHEMA_DRIFT_RETENTION_DAYS,
        "session_expiry_days": max(1, settings.SESSION_EXPIRY_SECONDS // 86400),
        "free_daily_quota": settings.INGEST_DAILY_QUOTA_FREE,
        "pro_daily_quota": settings.INGEST_DAILY_QUOTA_PRO,
    }


_FAVICON_ICO_PATH = BASE_DIR / "static" / "favicon.ico"
_FAVICON_ICO_EXISTS = _FAVICON_ICO_PATH.exists()


@router.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt(request: Request):
    """Return `robots.txt` directives for search engine crawlers."""
    base = settings.BASE_URL.rstrip("/")
    body = (
        "User-agent: *\n"
        "Disallow: /api/\n"
        "Disallow: /wh/\n"
        "Disallow: /metrics\n"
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


@router.get("/sitemap.xml")
async def sitemap_xml(request: Request):
    """Return an XML sitemap for public routes."""
    base = settings.BASE_URL.rstrip("/")
    # Omit <lastmod> because Render checkout timestamps reset on every deploy.
    routes = ["/", "/privacy", "/terms", "/register"]
    urls = "".join(
        f"<url><loc>{xml_escape(f'{base}{r}')}</loc></url>" for r in routes
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{urls}</urlset>"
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


@router.get("/", response_class=HTMLResponse)
async def landing_or_dashboard(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the landing page for visitors or the dashboard for signed-in users.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.
        db: Async database session.

    Returns:
        HTMLResponse: Rendered landing or dashboard template response.
    """
    if user is None:
        return templates.TemplateResponse(
            request=request,
            name="landing.html",
            context={
                **_common_context(),
                "user": None,
            },
        )
    return await render_dashboard(request, user, db)


@router.get("/landing", response_class=HTMLResponse)
async def landing_page(request: Request):
    """Return the public landing page for all visitors.

    CA-09: the route has no `user` dependency (CA-12) and no inline nonce
    scripts remain (FE-02), so the response is identical for every visitor
    and safe to cache publicly for a short window.
    """
    resp = templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={
            **_common_context(),
            "user": None,
        },
    )
    etag = f'"{hashlib.sha256(resp.body).hexdigest()[:16]}"'
    cache_headers = {"ETag": etag, "Cache-Control": "public, max-age=300"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=cache_headers)
    resp.headers.update(cache_headers)
    return resp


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
        if suffix and not any(c in suffix for c in ("%", "_", "\\")):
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

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                **_common_context(),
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
    """Return the login page or redirect authenticated users to the dashboard.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        Response: Rendered `login.html` template or redirect to `/dashboard`.
    """
    if user:
        return RedirectResponse(url="/dashboard")
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            **_common_context(),
            "user": None,
            "github_oauth_enabled": bool(settings.GITHUB_CLIENT_ID),
            "google_oauth_enabled": bool(settings.GOOGLE_CLIENT_ID),
            "error_msg": request.query_params.get("error"),
        },
    )


@router.get("/register", response_class=HTMLResponse)
@router.get("/signup", response_class=HTMLResponse)
async def register_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the registration page or redirect authenticated users to the dashboard.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        Response: Rendered `register.html` template or redirect to `/dashboard`.
    """
    if user:
        return RedirectResponse(url="/dashboard")
    return templates.TemplateResponse(
        request=request,
        name="register.html",
        context={
            **_common_context(),
            "user": None,
            "github_oauth_enabled": bool(settings.GITHUB_CLIENT_ID),
            "google_oauth_enabled": bool(settings.GOOGLE_CLIENT_ID),
            "error_msg": request.query_params.get("error"),
        },
    )


@router.get("/auth/2fa", response_class=HTMLResponse)
async def two_factor_challenge_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the 2FA challenge page or redirect authenticated users.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        Response: Rendered `two_factor.html` template or redirect to `/dashboard`.
    """
    if user:
        return RedirectResponse(url="/dashboard")
    return templates.TemplateResponse(
        request=request,
        name="two_factor.html",
        context={**_common_context(), "user": None},
    )


@router.get("/auth/otp", response_class=HTMLResponse)
async def otp_login_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the passwordless email OTP login page or redirect authenticated users.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        Response: Rendered `otp_login.html` template or redirect to `/dashboard`.
    """
    if user:
        return RedirectResponse(url="/dashboard")
    return templates.TemplateResponse(
        request=request,
        name="otp_login.html",
        context={**_common_context(), "user": None},
    )


@router.get("/auth/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the password reset request page or redirect authenticated users.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        Response: Rendered `forgot_password.html` template or redirect to `/dashboard`.
    """
    if user:
        return RedirectResponse(url="/dashboard")
    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={**_common_context(), "user": None},
    )


@router.get("/auth/reset-password", response_class=HTMLResponse)
async def reset_password_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the password reset confirmation form without claiming the token.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        HTMLResponse: Rendered `reset_password.html` template.
    """
    return templates.TemplateResponse(
        request=request,
        name="reset_password.html",
        context={
            **_common_context(),
            "user": user,
            "token": (request.query_params.get("token") or "").strip(),
        },
    )


@router.get("/auth/verify-email", response_class=HTMLResponse)
async def verify_email_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the email verification confirmation page without claiming the token.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        HTMLResponse: Rendered `verify_email.html` template.
    """
    return templates.TemplateResponse(
        request=request,
        name="verify_email.html",
        context={
            **_common_context(),
            "user": user,
            "token": (request.query_params.get("token") or "").strip(),
        },
    )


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
            selectinload(WebhookEvent.child_events),
        )
    )
    res = await db.execute(stmt)
    event = res.scalar_one_or_none()
    if not event or not event.endpoint or event.endpoint.user_id != user.id:
        raise HTTPException(status_code=404, detail="Webhook event not found")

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
            raw_bytes = decrypt_payload(event.raw_payload)
            mod_bytes, was_mod, _ = apply_transformations(raw_bytes, active_rules)
            if was_mod:
                transformed_payload_text = mod_bytes.decode("utf-8")
        except Exception:
            pass

    # One decrypt per page render: precompute every value the template uses
    # from the payload so Jinja never evaluates the decrypting property more
    # than once (CA-04/FE-05).
    payload_text = event.payload_text
    payload_char_len = len(payload_text)

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="event_detail.html",
            context={
                **_common_context(),
                "user": user,
                "event": event,
                "payload_text": payload_text,
                "payload_char_len": payload_char_len,
                "event_type": event.event_type,
                "transformed_payload_text": transformed_payload_text,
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
        .where(ApiKey.user_id == user.id)
        .order_by(ApiKey.created_at.desc())
    )
    api_keys = keys_res.scalars().all()

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="endpoints.html",
            context={
                **_common_context(),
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
                "nav_active": "endpoints",
            },
        )
    )


@router.get("/privacy", response_class=HTMLResponse)
async def privacy_policy(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the public privacy policy page."""
    resp = templates.TemplateResponse(
        request=request,
        name="privacy.html",
        context={
            **_common_context(),
            "user": user,
        },
    )
    resp.headers["Vary"] = "Cookie"
    if user is not None:
        return _mark_no_store(resp)
    # Anonymous renders are cookie-independent: revalidate always (no-cache)
    # but skip the body transfer when unchanged.
    etag = f'"{hashlib.sha256(resp.body).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Cookie"},
        )
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, no-cache"
    return resp


@router.get("/terms", response_class=HTMLResponse)
async def terms_of_service(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the public terms of service page."""
    resp = templates.TemplateResponse(
        request=request,
        name="terms.html",
        context={
            **_common_context(),
            "user": user,
        },
    )
    resp.headers["Vary"] = "Cookie"
    if user is not None:
        return _mark_no_store(resp)
    # Anonymous renders are cookie-independent: revalidate always (no-cache)
    # but skip the body transfer when unchanged.
    etag = f'"{hashlib.sha256(resp.body).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "private, no-cache", "Vary": "Cookie"},
        )
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "private, no-cache"
    return resp


@router.get("/guide", response_class=HTMLResponse)
async def guide_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Return the interactive developer guide page.

    Args:
        request: Incoming FastAPI request object.
        user: Optional authenticated user.

    Returns:
        Response: Rendered `guide.html` response or redirect to `/login`.
    """
    if user is None:
        return RedirectResponse(url="/login?next=/guide")

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="guide.html",
            context={
                **_common_context(),
                "user": user,
                "nav_active": "guide",
            },
        )
    )
