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
from sqlalchemy.orm import selectinload
from pathlib import Path

from app.database import get_db
from app.models import Endpoint, WebhookEvent, EventStatus, User, OAuthAccount, PayloadSchemaDrift, utcnow
from app.services.auth import get_optional_user
from app.services.email import is_email_configured
from app.services.oauth import is_oauth_configured
from app.services.tunnel import tunnel_manager
from app.services.circuit_breaker import circuit_breaker
from app.services.redaction import redact_query_params
from app.routers.api import _format_endpoint
from app.config import settings

router = APIRouter(include_in_schema=False)

def _csp_context(request: Request) -> dict:
    return {"csp_nonce": getattr(request.state, "csp_nonce", "")}


def _mark_no_store(response: Response) -> Response:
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
    """Return a short content hash for one static asset without loading media into RAM."""
    try:
        with (BASE_DIR / "static" / relative_path).open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()[:10]
    except OSError:
        return "0"


templates.env.globals["static_url"] = lambda name: f"/static/{name}?v={_static_version(name)}"


def _common_context() -> dict:
    """Return shared brand, retention, quota, and email flags for templates."""
    return {
        "app_name": settings.APP_NAME,
        "base_url": settings.BASE_URL.rstrip("/"),
        "docs_enabled": bool(settings.DEBUG),
        "support_email": (settings.SUPPORT_EMAIL or "").strip() or None,
        "email_configured": is_email_configured(),
        "free_delivered_days": settings.RETENTION_FREE_DELIVERED_DAYS,
        "free_dlq_days": settings.RETENTION_FREE_DEAD_LETTER_DAYS,
        "pro_delivered_days": settings.RETENTION_DEFAULT_DELIVERED_DAYS,
        "pro_dlq_days": settings.RETENTION_DEFAULT_DEAD_LETTER_DAYS,
        "free_daily_quota": settings.INGEST_DAILY_QUOTA_FREE,
        "pro_daily_quota": settings.INGEST_DAILY_QUOTA_PRO,
    }


@router.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    """Return robots.txt instructions for search engine crawlers."""
    base = settings.BASE_URL.rstrip("/")
    return (
        "User-agent: *\n"
        "Disallow: /api/\n"
        "Disallow: /wh/\n"
        "Disallow: /metrics\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )


@router.get("/sitemap.xml")
async def sitemap_xml():
    """Return XML sitemap for indexing public routes."""
    base = settings.BASE_URL.rstrip("/")
    # No <lastmod>: on Render every checkout file has the deploy time, so the
    # value would claim that every page changed on every deploy. Omit it.
    routes = ["/", "/privacy", "/terms", "/register"]
    urls = "".join(f"<url><loc>{xml_escape(f'{base}{r}')}</loc></url>" for r in routes)
    return Response(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
        media_type="application/xml",
    )


@router.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    """Return a real icon file for the legacy /favicon.ico path."""
    icon = BASE_DIR / "static" / "favicon.ico"
    if icon.exists():
        return FileResponse(icon, media_type="image/x-icon")
    return RedirectResponse(url="/static/favicon.svg", status_code=307)


@router.get("/", response_class=HTMLResponse)
async def landing_or_dashboard(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Show the public marketing landing page to visitors, or dashboard to logged-in users."""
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
async def landing_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Always render the public landing page (even when signed in)."""
    return templates.TemplateResponse(
        request=request,
        name="landing.html",
        context={
            **_common_context(),
            "user": user,
        },
    )


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_view(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Direct route for the live dashboard console."""
    if user is None:
        next_param = quote(request.url.path, safe="")
        return RedirectResponse(url=f"/login?next={next_param}")
    return await render_dashboard(request, user, db)


async def render_dashboard(request: Request, user: Optional[User], db: AsyncSession):
    """Helper to query metrics and render the dashboard index view."""
    # 1. Fetch Stats scoped to user
    user_ep_subquery = None
    if user:
        user_ep_subquery = select(Endpoint.id).where(Endpoint.user_id == user.id)

    status_counts_stmt = select(WebhookEvent.status, func.count(WebhookEvent.id)).group_by(WebhookEvent.status)
    if user_ep_subquery is not None:
        status_counts_stmt = status_counts_stmt.where(WebhookEvent.endpoint_id.in_(user_ep_subquery))

    counts_res = await db.execute(status_counts_stmt)
    counts_map = dict(counts_res.all())

    delivered = counts_map.get(EventStatus.DELIVERED, 0)
    retrying = counts_map.get(EventStatus.RETRYING, 0)
    dead_letter = counts_map.get(EventStatus.DEAD_LETTER, 0)
    pending = counts_map.get(EventStatus.PENDING, 0)
    filtered = counts_map.get(EventStatus.FILTERED, 0)
    total_events = sum(counts_map.values())

    resolved_total = delivered + dead_letter
    success_rate = (delivered / resolved_total * 100.0) if resolved_total > 0 else 100.0

    # 2. Fetch Recent Events scoped to user (with optional query filters)
    filter_status = (request.query_params.get("status") or "").strip()
    filter_endpoint_id = (request.query_params.get("endpoint_id") or "").strip()
    filter_q = (request.query_params.get("q") or "").strip()

    events_stmt = (
        select(WebhookEvent)
        .options(selectinload(WebhookEvent.endpoint))
        .order_by(desc(WebhookEvent.created_at))
        .limit(30)
    )
    if user_ep_subquery is not None:
        events_stmt = events_stmt.where(WebhookEvent.endpoint_id.in_(user_ep_subquery))
    if filter_status:
        try:
            events_stmt = events_stmt.where(WebhookEvent.status == EventStatus(filter_status))
        except ValueError:
            filter_status = ""
    if filter_endpoint_id:
        events_stmt = events_stmt.where(WebhookEvent.endpoint_id == filter_endpoint_id)
    if filter_q:
        escaped_q = filter_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        events_stmt = events_stmt.where(WebhookEvent.id.ilike(f"%{escaped_q}%", escape="\\"))

    events_res = await db.execute(events_stmt)
    events = events_res.scalars().all()

    # 3. Fetch Endpoints scoped to user
    endpoints_stmt = select(Endpoint).order_by(desc(Endpoint.created_at))
    if user:
        endpoints_stmt = endpoints_stmt.where(Endpoint.user_id == user.id)

    ep_res = await db.execute(endpoints_stmt)
    endpoints = ep_res.scalars().all()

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
    """Render the login form, or redirect to dashboard if authenticated."""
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
    """Render the registration form, or redirect to dashboard if authenticated."""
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
    """Render the 2FA challenge screen."""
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
    """Render the passwordless email OTP login screen."""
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
    """Render the password reset request screen."""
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
    """Render the password reset confirmation form without consuming the token on GET."""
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
    """Render the email verification confirmation page without consuming the token on GET."""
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

    return _mark_no_store(
        templates.TemplateResponse(
            request=request,
            name="event_detail.html",
            context={
                **_common_context(),
                "user": user,
                "event": event,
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
            select(PayloadSchemaDrift.endpoint_id, func.count(PayloadSchemaDrift.id))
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

    endpoint_masked_ingest_urls = {
        ep.id: _format_endpoint(ep, mask_secret=True).ingest_url
        for ep in endpoints
    }

    oauth_res = await db.execute(
        select(OAuthAccount).where(OAuthAccount.user_id == user.id)
    )
    linked_oauth_providers = {
        oa.provider: oa.provider_email
        for oa in oauth_res.scalars().all()
    }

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
                "endpoint_masked_ingest_urls": endpoint_masked_ingest_urls,
                "schema_drift_counts": schema_drift_counts,
                "linked_oauth_providers": linked_oauth_providers,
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
    """Public privacy policy describing data buffering, processing, and retention."""
    return templates.TemplateResponse(
        request=request,
        name="privacy.html",
        context={
            **_common_context(),
            "user": user,
        },
    )


@router.get("/terms", response_class=HTMLResponse)
async def terms_of_service(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Public terms of service describing acceptable use, quotas, and billing."""
    return templates.TemplateResponse(
        request=request,
        name="terms.html",
        context={
            **_common_context(),
            "user": user,
        },
    )


@router.get("/guide", response_class=HTMLResponse)
async def guide_page(
    request: Request,
    user: Optional[User] = Depends(get_optional_user),
):
    """Interactive documentation and step-by-step developer guide."""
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
