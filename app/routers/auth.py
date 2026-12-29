"""Handle user authentication, 2FA, API keys, and OAuth account flows.

Provide cookie session routes, email OTP and password reset routes,
API key management, and GitHub or Google OAuth sign-in and linking.
"""

import asyncio
import logging
import secrets
import time
from contextlib import nullcontext
from typing import List, Optional
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import LEGAL_EFFECTIVE_DATE, settings
from app.database import get_db
from app.models import (
    ApiKey,
    DeliveryAttempt,
    EmailOtp,
    Endpoint,
    EndpointDestination,
    OAuthAccount,
    PayloadSchemaDrift,
    PayloadSchemaField,
    User,
    WebhookEvent,
    utcnow,
)
from app.services.client_ip import get_client_ip
from app.schemas import (
    AccountDeleteRequest,
    ApiKeyCreate,
    ApiKeyCreatedResponse,
    ApiKeyResponse,
    UserLogin,
    UserRegister,
    UserResponse,
    TwoFactorSetupResponse,
    TwoFactorEnableRequest,
    TwoFactorVerifyRequest,
    TwoFactorDisableRequest,
    OtpRequest,
    OtpVerifyRequest,
    EmailVerifyRequest,
    PasswordResetRequest,
    PasswordResetConfirmRequest,
)
from app.services.auth import (
    cleanup_deleted_endpoint_runtime_state,
    clear_auth_cookies,
    create_session_token,
    create_2fa_pending_token,
    delete_2fa_pending_cookie,
    delete_oauth_nonce_cookie,
    get_2fa_pending_cookie_name,
    get_oauth_nonce_cookie_name,
    purge_user_endpoints,
    set_2fa_pending_cookie,
    set_oauth_nonce_cookie,
    set_session_cookie,
    verify_2fa_pending_payload,
    verify_2fa_pending_token,
    generate_totp_secret,
    get_totp_uri,
    verify_totp_code,
    generate_backup_codes,
    verify_and_consume_backup_code,
    create_email_otp,
    verify_email_otp,
    create_email_action_token,
    consume_email_action_token,
    invalidate_email_otps,
    generate_api_key,
    get_current_user,
    get_optional_user,
    require_cookie_session,
    hash_password,
    hash_password_async,
    verify_password,
    verify_password_async,
    validate_csrf_request,
)
from app.services.email import (
    EmailDeliveryError,
    is_email_configured,
    send_otp_email,
    send_password_reset_email,
    send_verification_email,
)
from app.services.oauth import (
    is_oauth_configured,
    create_oauth_state,
    verify_oauth_state,
    sanitize_redirect_path,
    get_oauth_authorization_url,
    exchange_github_code,
    exchange_google_code,
)
from app.services.limiter import TokenBucketLimiter
from app.services.audit import record_audit_event, AuditEventType
from app.services.billing import BillingNotConfiguredError, cancel_stripe_subscription
from app.services.i18n import (
    DEFAULT_LOCALE,
    LOCALE_COOKIE_NAME,
    LocalizedHTTPException,
    is_supported_locale,
    resolve_request_locale,
    t,
    tn,
    validate_locale,
)
from app.services.mtls import mtls_manager
from app.routers.ingest import invalidate_endpoint_cache, invalidate_user_endpoint_cache

router = APIRouter(tags=["Authentication & API Keys"])
logger = logging.getLogger(__name__)

# Rate limiter for authentication and credential-stuffing defense.
auth_limiter = TokenBucketLimiter(idle_ttl_seconds=300.0, prefix="limiter:auth")
_SQLITE_OAUTH_UNLINK_LOCKS: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _get_sqlite_oauth_unlink_lock() -> asyncio.Lock:
    """Return the SQLite OAuth unlink lock bound to the active event loop."""
    current_loop = asyncio.get_running_loop()
    for loop_id in [
        k for k, (loop, _) in _SQLITE_OAUTH_UNLINK_LOCKS.items() if loop.is_closed()
    ]:
        _SQLITE_OAUTH_UNLINK_LOCKS.pop(loop_id, None)
    entry = _SQLITE_OAUTH_UNLINK_LOCKS.get(id(current_loop))
    if entry is None or entry[0] is not current_loop:
        entry = (current_loop, asyncio.Lock())
        _SQLITE_OAUTH_UNLINK_LOCKS[id(current_loop)] = entry
    return entry[1]

# Dummy hash used to equalize password verification timing for unknown emails.
DUMMY_PASSWORD_HASH = hash_password("dummy_password_timing_mitigation_pad")

# Per-user cap on active API keys to prevent unbounded key accumulation.
MAX_ACTIVE_API_KEYS_PER_USER = 25


def _request_locale(
    request: Optional[Request],
    *,
    allow_query_lang: bool = False,
) -> str:
    """Return the active locale for an authentication request."""
    if request is None:
        return DEFAULT_LOCALE
    if allow_query_lang:
        return resolve_request_locale(request, allow_query_lang=True)
    return getattr(request.state, "locale", None) or resolve_request_locale(request)


def _email_verification_required_for_user(user: User) -> bool:
    """Return True when email verification is active and the user is unverified."""
    return bool(
        (settings.REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS or is_email_configured())
        and not user.email_verified
    )


async def _reclaim_unverified_account(
    db: AsyncSession,
    user: User,
    *,
    clear_password: bool,
    preserve_2fa: bool = False,
) -> tuple[list[tuple[str, Optional[str], Optional[str]]], list[str]]:
    """Purge squatter credentials and endpoints before transferring an unverified account."""
    if clear_password:
        user.hashed_password = None
    if not preserve_2fa:
        user.is_totp_enabled = False
        user.totp_secret_encrypted = None
        user.backup_codes_encrypted = None
        user.totp_last_used_step = None
    user.totp_secret_pending_encrypted = None
    user.backup_codes_pending_encrypted = None
    user.session_version = (user.session_version or 1) + 1
    user.email_verified = True
    # Sever any Stripe binding the squatter created so the real owner does
    # not inherit the squatter's customer or subscription.
    user.stripe_customer_id = None
    user.stripe_subscription_id = None
    user.plan = "free"
    user.subscription_status = "active"
    user.full_name = None
    await db.execute(
        update(ApiKey)
        .where(ApiKey.user_id == user.id, ApiKey.is_active.is_(True))
        .values(is_active=False)
    )
    await db.execute(
        delete(OAuthAccount).where(OAuthAccount.user_id == user.id)
    )
    ep_rows, dst_ids = await purge_user_endpoints(db, user.id)
    return ep_rows, dst_ids


def _enforce_csrf(request: Request) -> None:
    """Reject state-changing requests that fail CSRF verification.

    Args:
        request: Incoming HTTP request.

    Raises:
        LocalizedHTTPException: With status 403 when CSRF verification fails.
    """
    if not validate_csrf_request(request):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.auth.csrf_required",
        )


def _reissue_session_cookie_if_cookie_auth(
    request: Optional[Request],
    response: Optional[Response],
    user: User,
) -> None:
    """Update the session cookie after session_version changes for cookie callers.

    Preserves the original `issued_at`, `absolute_exp`, and remaining
    `max_age_seconds` from the active session payload and refuses to reissue
    if the session has already reached its absolute expiry.

    Args:
        request: Incoming HTTP request, if available.
        response: Outgoing HTTP response, if available.
        user: Authenticated user record with updated session_version.
    """
    if request is None or response is None:
        return
    # Update the cookie only for browser cookie sessions, not API key callers.
    has_api_key = bool(
        request.headers.get("x-api-key")
        or (request.headers.get("authorization") or "").lower().startswith("bearer ")
    )
    if request.cookies.get(settings.session_cookie_name) and not has_api_key:
        existing_payload = getattr(request.state, "session_payload", None)
        if not isinstance(existing_payload, dict):
            scope = getattr(request, "scope", None)
            scope_state = scope.get("state") if isinstance(scope, dict) else None
            if isinstance(scope_state, dict):
                existing_payload = scope_state.get("session_payload")
        if not isinstance(existing_payload, dict):
            return

        abs_exp = existing_payload.get("exp")
        issued_at = existing_payload.get("iat")
        now = int(time.time())
        if not isinstance(abs_exp, int) or abs_exp <= now:
            # Never extend an expired session past SESSION_EXPIRY_SECONDS.
            return

        remaining_seconds = max(1, abs_exp - now)
        remember_me = bool(existing_payload.get("rem", False))
        token = create_session_token(
            user.id,
            session_version=user.session_version,
            remember_me=remember_me,
            issued_at=issued_at if isinstance(issued_at, int) else None,
            absolute_exp=abs_exp,
        )
        set_session_cookie(
            response,
            token,
            remember_me=remember_me,
            max_age_seconds=remaining_seconds,
        )


async def _verify_and_consume_2fa_code_atomic(
    db: AsyncSession,
    user: User,
    code: str,
) -> bool:
    """Atomically verify and consume a TOTP code or backup recovery code."""
    cleaned = (code or "").strip()
    if not cleaned:
        return False

    if user.totp_secret:
        totp_ok, matched_step = verify_totp_code(
            user.totp_secret,
            cleaned,
            last_used_step=user.totp_last_used_step,
        )
        if totp_ok and matched_step is not None:
            step_res = await db.execute(
                update(User)
                .where(
                    User.id == user.id,
                    or_(
                        User.totp_last_used_step.is_(None),
                        User.totp_last_used_step < matched_step,
                    ),
                )
                .values(totp_last_used_step=matched_step)
            )
            if step_res.rowcount == 1:
                await db.commit()
                await db.refresh(user)
                return True

    prev_backup_blob = user.backup_codes_encrypted
    if prev_backup_blob is not None and verify_and_consume_backup_code(user, cleaned):
        new_backup_blob = user.backup_codes_encrypted
        user.backup_codes_encrypted = prev_backup_blob
        backup_res = await db.execute(
            update(User)
            .where(
                User.id == user.id,
                User.backup_codes_encrypted == prev_backup_blob,
            )
            .values(backup_codes_encrypted=new_backup_blob)
        )
        if backup_res.rowcount == 1:
            await db.commit()
            await db.refresh(user)
            return True

    return False


async def _record_2fa_failure_and_maybe_lockout(
    *,
    db: AsyncSession,
    user: User,
    client_ip: str,
    locale: str,
    clear_session_cookies: bool = False,
) -> Optional[JSONResponse]:
    """Record a failed 2FA attempt and lock out after 4 failures across 2FA routes."""
    record_audit_event(
        event_type=AuditEventType.TWO_FACTOR_FAILED,
        actor_user_id=user.id,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user.id,
        status="failure",
        details={"reason": "invalid_code_or_pin"},
    )
    failures_ok, failures_retry_after = await auth_limiter.acquire(
        f"2fa_fail:{user.id}",
        rate_per_minute=1,
        burst=4,
    )
    if failures_ok:
        return None

    user.session_version = (user.session_version or 1) + 1
    await db.commit()
    await _disconnect_user_sockets(user.id)
    lock_resp = JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={
            "detail": t(locale, "errors.auth.rate_limit_2fa_locked"),
            "error_code": "errors.auth.rate_limit_2fa_locked",
            "error_params": {},
        },
        headers={
            "Retry-After": str(max(1, int(failures_retry_after) + 1)),
            "Cache-Control": "no-store",
        },
    )
    if clear_session_cookies:
        clear_auth_cookies(lock_resp)
    else:
        delete_2fa_pending_cookie(lock_resp)
    return lock_resp


async def _disconnect_user_sockets(user_id: str, code: int = 1008) -> None:
    """Close active dashboard and tunnel WebSockets for a user.

    Args:
        user_id: Target user ID.
        code: WebSocket close status code.
    """
    try:
        from app.services.broadcaster import broadcaster

        if hasattr(broadcaster, "disconnect_user"):
            await broadcaster.disconnect_user(user_id, code=code)
    except Exception as exc:
        logger.warning(
            "Failed to disconnect dashboard sockets for user %s: %s",
            user_id,
            exc,
        )

    try:
        from app.services.tunnel import tunnel_manager

        if hasattr(tunnel_manager, "disconnect_user"):
            await tunnel_manager.disconnect_user(user_id, code=code)
    except Exception as exc:
        logger.warning(
            "Failed to disconnect tunnel sockets for user %s: %s",
            user_id,
            exc,
        )


async def _enforce_rate_limit(
    bucket_key: str,
    *,
    rate_per_minute: int,
    burst: int,
    prefix_key: str,
    locale: str = DEFAULT_LOCALE,
    wait_key: str = "errors.auth.rate_limit_wait",
) -> None:
    """Reject requests that exceed the rate limit with HTTP 429.

    Args:
        bucket_key: Unique token-bucket key.
        rate_per_minute: Allowed requests per minute.
        burst: Maximum burst size.
        prefix_key: Translation key for the rate-limit prefix sentence.
        locale: Active request locale.
        wait_key: Pluralized translation key for the full 429 message.

    Raises:
        LocalizedHTTPException: With status 429 and Retry-After header when limited.
    """
    allowed, retry_after = await auth_limiter.acquire(
        bucket_key,
        rate_per_minute=rate_per_minute,
        burst=burst,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        prefix = t(locale, prefix_key)
        raise LocalizedHTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_code=wait_key,
            error_params={"prefix": prefix, "count": wait_sec},
            detail=tn(locale, wait_key, wait_sec, prefix=prefix),
            headers={"Retry-After": str(wait_sec)},
        )


async def _dispatch_verification_email(
    db: AsyncSession,
    user: User,
    *,
    fail_hard: bool,
    locale: str = DEFAULT_LOCALE,
) -> None:
    """Create a 24-hour verification token and send the verification email.

    Args:
        db: Database session.
        user: Target user record.
        fail_hard: Raise HTTP 503 on email delivery failure when True.
        locale: Active locale for the email copy and link query parameter.

    Raises:
        LocalizedHTTPException: With status 503 if delivery fails and fail_hard is True.
    """
    loc = validate_locale(locale)
    verify_token = await create_email_action_token(
        db,
        user_id=user.id,
        email=user.email,
        purpose="verify_email",
        ttl_minutes=24 * 60,
    )
    # Persist the token and end the transaction before the HTTP delivery so
    # the Resend call runs without pinning a database pool connection. A
    # later caller commit with no pending changes is a no-op.
    await db.commit()
    verify_url = (
        f"{settings.BASE_URL.rstrip('/')}/auth/verify-email"
        f"?token={quote(verify_token, safe='')}"
    )
    if loc != DEFAULT_LOCALE:
        verify_url = f"{verify_url}&lang={loc}"
    try:
        await send_verification_email(
            user.email,
            verify_url,
            ttl_hours=24,
            locale=loc,
        )
    except EmailDeliveryError:
        await invalidate_email_otps(db, email=user.email, purpose="verify_email")
        # Release the invalidation transaction immediately.
        await db.commit()
        if fail_hard:
            raise LocalizedHTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                error_code="errors.auth.verification_email_failed",
            )
        logger.warning(
            "Verification email delivery failed for new user %s.",
            user.id,
        )


@router.post(
    "/auth/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    payload: UserRegister,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Create a new user account and set a session cookie.

    Args:
        payload: Registration credentials and optional profile name.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        db: Database session.

    Returns:
        Created user record.

    Raises:
        HTTPException: On CSRF failure, rate limit exceeded, or duplicate email.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"reg:{client_ip}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_registration",
        locale=locale,
        wait_key="errors.auth.rate_limit_try_again",
    )

    if not payload.terms_accepted:
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.terms_required",
        )

    hashed_pw = await hash_password_async(payload.password)

    existing = await db.execute(
        select(User).where(User.email == payload.email.lower().strip())
    )
    if existing.scalar_one_or_none():
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            error_code="errors.auth.email_already_exists",
        )

    user = User(
        email=payload.email.lower().strip(),
        hashed_password=hashed_pw,
        full_name=payload.full_name,
        plan="free",
        subscription_status="active",
        session_version=1,
        terms_accepted_at=utcnow(),
        terms_version=LEGAL_EFFECTIVE_DATE.isoformat(),
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            error_code="errors.auth.email_already_exists",
        )
    await db.refresh(user)

    # Bind the session cookie to the user's initial session_version.
    token = create_session_token(
        user.id,
        session_version=user.session_version,
        remember_me=False,
    )
    set_session_cookie(response, token, remember_me=False)

    if is_email_configured():
        await _dispatch_verification_email(
            db,
            user,
            fail_hard=False,
            locale=locale,
        )

    return user


@router.post("/auth/login", response_model=UserResponse)
async def login(
    payload: UserLogin,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Verify email and password credentials and set a session cookie.

    Args:
        payload: Login email and password.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        db: Database session.

    Returns:
        Authenticated user record or a 2FA challenge response.

    Raises:
        HTTPException: On CSRF failure, rate limit exceeded, or invalid credentials.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"login:{client_ip}",
        rate_per_minute=15,
        burst=5,
        prefix_key="errors.auth.rate_limit_login",
        locale=locale,
        wait_key="errors.auth.rate_limit_try_again",
    )

    # Enforce a per-account rate limit so distributed password spraying
    # cannot bypass the per-IP limit across multiple source IPs.
    account_key = f"login_acct:{payload.email.lower().strip()}"
    await _enforce_rate_limit(
        account_key,
        rate_per_minute=5,
        burst=3,
        prefix_key="errors.auth.rate_limit_login",
        locale=locale,
        wait_key="errors.auth.rate_limit_try_again",
    )

    result = await db.execute(
        select(User).where(
            User.email == payload.email.lower().strip(),
            User.is_active.is_(True),
        )
    )
    user = result.scalar_one_or_none()
    if user is not None:
        db.expunge(user)
    await db.rollback()

    # Verify against a dummy hash when the user is absent or passwordless to equalize timing.
    if user and user.hashed_password:
        is_valid = await verify_password_async(
            payload.password, user.hashed_password, verify_fn=verify_password
        )
    else:
        await verify_password_async(
            payload.password, DUMMY_PASSWORD_HASH, verify_fn=verify_password
        )
        is_valid = False

    if user is None or not is_valid:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.invalid_credentials",
        )

    if user.is_totp_enabled:
        pending_token = create_2fa_pending_token(
            user.id,
            session_version=user.session_version or 1,
            remember_me=bool(payload.remember_me),
        )
        set_2fa_pending_cookie(response, pending_token)
        return UserResponse(
            id=user.id,
            email=user.email,
            is_totp_enabled=True,
            requires_2fa=True,
        )

    token = create_session_token(
        user.id,
        session_version=user.session_version,
        remember_me=bool(payload.remember_me),
    )
    set_session_cookie(response, token, remember_me=bool(payload.remember_me))

    return user


@router.post("/auth/2fa", response_model=UserResponse)
async def verify_2fa_challenge(
    payload: TwoFactorVerifyRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Verify a TOTP code or backup code during 2FA login.

    Args:
        payload: Submitted TOTP code or recovery PIN.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        db: Database session.

    Returns:
        Authenticated user record.

    Raises:
        HTTPException: On missing, expired, rate-limited, or invalid 2FA data.
    """
    _enforce_csrf(request)
    pending_token = request.cookies.get(get_2fa_pending_cookie_name())
    if not pending_token:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.twofa_no_pending_challenge",
        )

    pending_payload = verify_2fa_pending_payload(pending_token)
    if not pending_payload:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.twofa_challenge_expired",
        )
    user_id = pending_payload.get("sub")
    pending_session_version = int(pending_payload["sv"])
    pending_remember_me = bool(pending_payload.get("rem", False))

    client_ip = get_client_ip(request)
    locale = _request_locale(request)
    for limiter_key in (f"2fa_chal:{user_id}", f"2fa_ip:{client_ip}"):
        allowed, retry_after = await auth_limiter.acquire(
            limiter_key,
            rate_per_minute=10,
            burst=5,
        )
        if not allowed:
            wait_sec = int(retry_after) + 1
            # The JSON detail carries the wait seconds so the client can show
            # an exact countdown instead of a vague "try again later".
            prefix = t(locale, "errors.auth.rate_limit_2fa_verify")
            raise LocalizedHTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                error_code="errors.auth.rate_limit_try_again",
                error_params={"prefix": prefix, "count": wait_sec},
                detail=tn(locale, "errors.auth.rate_limit_try_again", wait_sec, prefix=prefix),
                headers={"Retry-After": str(wait_sec)},
            )

    user = await db.get(User, user_id)
    if not user or not user.is_active:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.user_inactive_or_not_found",
        )

    # Reject pending 2FA cookies created before session_version changed via
    # logout or 2FA updates, so stolen pending tokens cannot create sessions.
    if (user.session_version or 1) != pending_session_version:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.twofa_challenge_expired",
        )

    # Update totp_last_used_step or consume a backup code atomically to prevent concurrent replay.
    is_valid = await _verify_and_consume_2fa_code_atomic(db, user, payload.code)

    if not is_valid:
        lock_resp = await _record_2fa_failure_and_maybe_lockout(
            db=db,
            user=user,
            client_ip=client_ip,
            locale=locale,
            clear_session_cookies=False,
        )
        if lock_resp is not None:
            return lock_resp
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.invalid_2fa_code",
        )

    delete_2fa_pending_cookie(response)

    record_audit_event(
        event_type=AuditEventType.TWO_FACTOR_VERIFIED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user.id,
        status="success",
    )

    token = create_session_token(
        user.id,
        session_version=user.session_version,
        remember_me=pending_remember_me,
    )
    set_session_cookie(response, token, remember_me=pending_remember_me)

    return user


# --- Email Verification & Password Reset ---


@router.post("/auth/verify-email")
async def verify_email_address(
    payload: EmailVerifyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Verify email ownership with a single-use verification link token.

    Args:
        payload: Verification token payload.
        request: Incoming HTTP request.
        db: Database session.

    Returns:
        Confirmation message and verification status.

    Raises:
        HTTPException: On CSRF failure, rate limit exceeded, or invalid token.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"verify_email:{client_ip}",
        rate_per_minute=15,
        burst=10,
        prefix_key="errors.auth.rate_limit_verification",
        locale=locale,
    )

    user = await consume_email_action_token(
        db,
        token=payload.token,
        purpose="verify_email",
    )
    if not user:
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.invalid_verification_link",
        )

    user.email_verified = True
    await db.commit()

    record_audit_event(
        event_type=AuditEventType.EMAIL_VERIFIED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user.id,
    )
    return {
        "message": t(locale, "errors.auth.email_verified_success"),
        "email_verified": True,
    }


@router.post("/auth/verify-email/resend")
async def resend_verification_email(
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Send a new verification email to the authenticated user.

    Args:
        request: Incoming HTTP request.
        user: Authenticated user.
        db: Database session.

    Returns:
        Status message indicating email verification or delivery state.

    Raises:
        LocalizedHTTPException: On unconfigured email delivery or rate limit exceeded.
    """
    locale = _request_locale(request)
    if user.email_verified:
        return {
            "message": t(locale, "errors.auth.email_already_verified"),
            "email_verified": True,
        }

    if not is_email_configured():
        raise LocalizedHTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_code="errors.auth.email_not_configured",
        )

    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"verify_resend_user:{user.id}",
        rate_per_minute=2,
        burst=2,
        prefix_key="errors.auth.rate_limit_verification_requests",
        locale=locale,
    )
    await _enforce_rate_limit(
        f"verify_resend_ip:{client_ip}",
        rate_per_minute=5,
        burst=3,
        prefix_key="errors.auth.rate_limit_verification_requests",
        locale=locale,
    )

    await _dispatch_verification_email(
        db,
        user,
        fail_hard=True,
        locale=locale,
    )

    return {"message": t(locale, "errors.auth.verification_email_sent")}


@router.post("/auth/password-reset/request")
async def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create and send a single-use password reset link when email is enabled.

    Args:
        payload: Password reset request containing the target email.
        request: Incoming HTTP request.
        db: Database session.

    Returns:
        Generic confirmation message that avoids account enumeration.

    Raises:
        LocalizedHTTPException: On CSRF failure, unconfigured email, or rate limit exceeded.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    if not is_email_configured():
        raise LocalizedHTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_code="errors.auth.password_reset_not_configured",
        )

    client_ip = get_client_ip(request)
    clean_email = payload.email.lower().strip()
    await _enforce_rate_limit(
        f"pw_reset_ip:{client_ip}",
        rate_per_minute=5,
        burst=3,
        prefix_key="errors.auth.rate_limit_password_reset_requests",
        locale=locale,
    )
    await _enforce_rate_limit(
        f"pw_reset_email:{clean_email}",
        rate_per_minute=2,
        burst=2,
        prefix_key="errors.auth.rate_limit_password_reset_address",
        locale=locale,
    )

    res = await db.execute(
        select(User).where(User.email == clean_email, User.is_active.is_(True))
    )
    user = res.scalar_one_or_none()
    if user:
        reset_token = await create_email_action_token(
            db,
            user_id=user.id,
            email=user.email,
            purpose="password_reset",
            ttl_minutes=30,
        )
        reset_url = (
            f"{settings.BASE_URL.rstrip('/')}/auth/reset-password"
            f"?token={quote(reset_token, safe='')}"
        )
        if locale != DEFAULT_LOCALE:
            reset_url = f"{reset_url}&lang={locale}"
        # Persist the reset token and end the transaction before the HTTP
        # delivery so the Resend call runs without pinning a pool connection.
        await db.commit()
        try:
            await send_password_reset_email(
                user.email,
                reset_url,
                ttl_minutes=30,
                locale=locale,
            )
        except EmailDeliveryError as exc:
            await invalidate_email_otps(db, email=user.email, purpose="password_reset")
            # Release the invalidation transaction immediately.
            await db.commit()
            logger.warning(
                "Password reset email delivery failed for user %s: %s",
                user.id,
                exc,
            )
            return {
                "message": t(locale, "errors.auth.password_reset_sent_uniform"),
            }

        record_audit_event(
            event_type=AuditEventType.PASSWORD_RESET_REQUESTED,
            actor_user_id=user.id,
            actor_email=user.email,
            actor_ip=client_ip,
            resource_type="user",
            resource_id=user.id,
        )

    return {
        "message": t(locale, "errors.auth.password_reset_sent_uniform"),
    }


@router.post("/auth/password-reset/confirm")
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Update the user password from a valid reset token and revoke sessions.

    Args:
        payload: Reset token and new password.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        db: Database session.

    Returns:
        Password update confirmation message.

    Raises:
        LocalizedHTTPException: On CSRF failure, rate limit exceeded, or invalid token.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"pw_reset_confirm:{client_ip}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_password_reset_attempts",
        locale=locale,
    )

    new_hashed_pw = await hash_password_async(payload.new_password)

    user = await consume_email_action_token(
        db,
        token=payload.token,
        purpose="password_reset",
    )
    if not user:
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.invalid_password_reset_link",
        )

    reclaimed_ep_rows: list[tuple[str, Optional[str], Optional[str]]] = []
    reclaimed_dst_ids: list[str] = []
    if not user.email_verified:
        reclaimed_ep_rows, reclaimed_dst_ids = await _reclaim_unverified_account(
            db, user, clear_password=False, preserve_2fa=False
        )
    else:
        user.session_version = (user.session_version or 1) + 1
    user.hashed_password = new_hashed_pw
    await db.commit()
    if reclaimed_ep_rows or reclaimed_dst_ids:
        await cleanup_deleted_endpoint_runtime_state(
            user.id, reclaimed_ep_rows, reclaimed_dst_ids
        )
    await invalidate_email_otps(db, email=user.email, purpose="login")
    await invalidate_email_otps(db, email=user.email, purpose="verify_email")
    await _disconnect_user_sockets(user.id)

    clear_auth_cookies(response)

    record_audit_event(
        event_type=AuditEventType.PASSWORD_RESET_COMPLETED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user.id,
    )
    return {
        "message": t(locale, "errors.auth.password_reset_completed"),
    }


@router.post("/api/auth/2fa/setup", response_model=TwoFactorSetupResponse)
async def setup_two_factor(
    request: Request,
    response: Response = None,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> TwoFactorSetupResponse:
    """Create and store a pending TOTP secret and recovery codes for 2FA setup.

    Args:
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        user: Authenticated user.
        db: Database session.

    Returns:
        Pending TOTP secret, otpauth URI, and plaintext backup codes.

    Raises:
        HTTPException: On rate limit exceeded or unverified email.
    """
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"2fa_setup_user:{user.id}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_2fa_setup",
        locale=locale,
    )
    await _enforce_rate_limit(
        f"2fa_setup_ip:{client_ip}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_2fa_setup",
        locale=locale,
    )
    if user.is_totp_enabled:
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            error_code="errors.auth.2fa_already_enabled",
        )
    if (
        settings.REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS or is_email_configured()
    ) and not user.email_verified:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.auth.verify_email_before_2fa",
        )

    secret = generate_totp_secret()
    uri = get_totp_uri(secret, user.email)
    plaintext_codes, hashed_codes = generate_backup_codes(8)

    user.totp_secret_pending = secret
    user.set_pending_backup_codes(hashed_codes)
    await db.commit()

    if response is not None:
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, private"
        )

    return TwoFactorSetupResponse(
        secret=secret,
        otpauth_uri=uri,
        backup_codes=plaintext_codes,
    )


@router.post("/api/auth/2fa/enable")
async def enable_two_factor(
    payload: TwoFactorEnableRequest,
    request: Request = None,
    response: Response = None,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Verify the TOTP code and enable 2FA on the user account.

    Args:
        payload: TOTP verification code and optional password or secret check.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        user: Authenticated user.
        db: Database session.

    Returns:
        Confirmation message.

    Raises:
        HTTPException: On rate limit, unverified email, or invalid secret/code.
    """
    locale = _request_locale(request)
    client_ip = get_client_ip(request) if request else "unknown"
    await _enforce_rate_limit(
        f"2fa_enable_user:{user.id}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_2fa_verify",
        locale=locale,
    )
    await _enforce_rate_limit(
        f"2fa_enable_ip:{client_ip}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_2fa_verify",
        locale=locale,
    )
    if user.is_totp_enabled:
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            error_code="errors.auth.2fa_already_enabled",
        )
    if (
        settings.REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS or is_email_configured()
    ) and not user.email_verified:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.auth.verify_email_before_2fa",
        )

    pending_secret = user.totp_secret_pending
    if not pending_secret:
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.twofa_no_pending_setup",
        )

    if user.hashed_password:
        if not payload.password or not await verify_password_async(
            payload.password, user.hashed_password
        ):
            raise LocalizedHTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                error_code="errors.auth.twofa_password_required",
            )

    if payload.secret and not secrets.compare_digest(
        payload.secret.strip(), pending_secret
    ):
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.twofa_secret_mismatch",
        )

    is_valid, matched_step = verify_totp_code(pending_secret, payload.code)
    if not is_valid:
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.twofa_code_mismatch",
        )

    user.totp_secret = pending_secret
    user.totp_last_used_step = matched_step
    user.set_backup_codes(user.pending_backup_codes)
    user.totp_secret_pending = None
    user.set_pending_backup_codes(None)
    user.is_totp_enabled = True
    user.session_version = (user.session_version or 1) + 1
    await db.commit()
    await _disconnect_user_sockets(user.id)
    _reissue_session_cookie_if_cookie_auth(request, response, user)

    record_audit_event(
        event_type=AuditEventType.TWO_FACTOR_ENABLED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request) if request else None,
        resource_type="user",
        resource_id=user.id,
        details={"method": "totp"},
    )

    if response is not None:
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, private"
        )

    return {"message": t(locale, "errors.auth.twofa_enabled")}


@router.post("/api/auth/2fa/disable")
async def disable_two_factor(
    payload: TwoFactorDisableRequest,
    request: Request,
    response: Response,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Disable 2FA after verifying the password and a TOTP or backup code.

    Args:
        payload: Account password and TOTP or recovery code.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        user: Authenticated user.
        db: Database session.

    Returns:
        Confirmation message.

    Raises:
        LocalizedHTTPException: On rate limit exceeded or invalid credentials.
    """
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    for limiter_key in (f"2fa_dis:{user.id}", f"2fa_ip:{client_ip}"):
        allowed, retry_after = await auth_limiter.acquire(
            limiter_key,
            rate_per_minute=10,
            burst=5,
        )
        if not allowed:
            wait_sec = int(retry_after) + 1
            prefix = t(locale, "errors.auth.rate_limit_2fa_verify")
            raise LocalizedHTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                error_code="errors.auth.rate_limit_try_again",
                error_params={"prefix": prefix, "count": wait_sec},
                detail=tn(locale, "errors.auth.rate_limit_try_again", wait_sec, prefix=prefix),
                headers={"Retry-After": str(wait_sec)},
            )

    # Verify password only when the account has a local password hash.
    if user.hashed_password:
        if not await verify_password_async(payload.password, user.hashed_password):
            raise LocalizedHTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                error_code="errors.auth.incorrect_password",
            )

    is_valid = await _verify_and_consume_2fa_code_atomic(db, user, payload.code)

    if not is_valid:
        lock_resp = await _record_2fa_failure_and_maybe_lockout(
            db=db,
            user=user,
            client_ip=client_ip,
            locale=locale,
            clear_session_cookies=True,
        )
        if lock_resp is not None:
            return lock_resp
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.invalid_2fa_code",
        )

    user.is_totp_enabled = False
    user.totp_secret = None
    user.totp_last_used_step = None
    user.set_backup_codes(None)
    user.totp_secret_pending = None
    user.set_pending_backup_codes(None)
    user.session_version = (user.session_version or 1) + 1
    await db.commit()
    await _disconnect_user_sockets(user.id)
    _reissue_session_cookie_if_cookie_auth(request, response, user)

    record_audit_event(
        event_type=AuditEventType.TWO_FACTOR_DISABLED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user.id,
    )

    return {"message": t(locale, "errors.auth.twofa_disabled")}


# --- Passwordless Email One-Time PIN (OTP) ---


@router.post("/auth/otp/request")
async def request_email_otp(
    payload: OtpRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Create and send a 6-digit login PIN when email is enabled.

    Args:
        payload: Login OTP request containing the target email.
        request: Incoming HTTP request.
        db: Database session.

    Returns:
        Generic confirmation message that avoids account enumeration.

    Raises:
        LocalizedHTTPException: On CSRF failure, unconfigured email, or rate limit exceeded.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    if not is_email_configured():
        raise LocalizedHTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_code="errors.auth.otp_not_configured",
        )

    client_ip = get_client_ip(request)
    clean_email = payload.email.lower().strip()
    await _enforce_rate_limit(
        f"otp_req:{client_ip}",
        rate_per_minute=5,
        burst=3,
        prefix_key="errors.auth.rate_limit_otp_requests",
        locale=locale,
    )
    await _enforce_rate_limit(
        f"otp_req_email:{clean_email}",
        rate_per_minute=2,
        burst=2,
        prefix_key="errors.auth.rate_limit_otp_address",
        locale=locale,
    )

    res = await db.execute(
        select(User).where(User.email == clean_email, User.is_active.is_(True))
    )
    user = res.scalar_one_or_none()
    if user:
        code = await create_email_otp(
            db,
            email=clean_email,
            user_id=user.id,
            purpose="login",
            ttl_minutes=5,
        )
        # Persist the OTP and end the transaction before the HTTP delivery so
        # the Resend call runs without pinning a database pool connection.
        await db.commit()
        try:
            await send_otp_email(clean_email, code, ttl_minutes=5, locale=locale)
        except EmailDeliveryError as exc:
            await invalidate_email_otps(db, email=clean_email, purpose="login")
            # Release the invalidation transaction immediately.
            await db.commit()
            logger.warning(
                "OTP email delivery failed for user %s: %s",
                user.id,
                exc,
            )

    return {
        "message": t(locale, "errors.auth.otp_sent_uniform"),
    }


@router.post("/auth/otp/verify", response_model=UserResponse)
async def verify_email_otp_login(
    payload: OtpVerifyRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Verify a 6-digit login PIN and issue a session cookie or 2FA challenge.

    Args:
        payload: Email and 6-digit OTP code.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        db: Database session.

    Returns:
        Authenticated user record or a 2FA challenge response.

    Raises:
        LocalizedHTTPException: On CSRF failure, rate limit exceeded, or invalid PIN.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"otp_ver:{client_ip}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_verification",
        locale=locale,
    )

    clean_email = payload.email.lower().strip()
    success, user, _msg = await verify_email_otp(
        db,
        email=clean_email,
        code=payload.code,
        purpose="login",
    )

    if not success or not user or not user.is_active:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.invalid_otp_code",
        )

    if getattr(user, "_reclaimed_from_unverified", False):
        await invalidate_email_otps(db, email=user.email, purpose="verify_email")
        await invalidate_email_otps(db, email=user.email, purpose="password_reset")
        await _disconnect_user_sockets(user.id)

    if user.is_totp_enabled:
        pending_token = create_2fa_pending_token(
            user.id,
            session_version=user.session_version or 1,
            remember_me=bool(payload.remember_me),
        )
        set_2fa_pending_cookie(response, pending_token)
        return UserResponse(
            id=user.id,
            email=user.email,
            is_totp_enabled=True,
            requires_2fa=True,
        )

    token = create_session_token(
        user.id,
        session_version=user.session_version,
        remember_me=bool(payload.remember_me),
    )
    set_session_cookie(response, token, remember_me=bool(payload.remember_me))

    return user


@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete auth cookies and update session_version to revoke active sessions.

    Args:
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        user: Authenticated user, if present.
        db: Database session.

    Returns:
        Logout confirmation message.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    if user:
        user.session_version = (user.session_version or 1) + 1
        await db.commit()
        await _disconnect_user_sockets(user.id)

    # Clear auth cookies only; keep deadhook_locale intact for the browser UI.
    # Delete the pending 2FA cookie so a pre-logout challenge cannot create
    # a new session after logout.
    clear_auth_cookies(response)
    return {"message": t(locale, "errors.auth.logged_out")}


@router.post("/api/auth/sessions/revoke-all")
async def revoke_other_sessions(
    request: Request,
    response: Response,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Revoke all active sessions and WebSockets and rotate the current cookie."""
    _enforce_csrf(request)
    locale = _request_locale(request)
    await _enforce_rate_limit(
        f"sess_revoke:{user.id}",
        rate_per_minute=10,
        burst=5,
        prefix_key="errors.auth.rate_limit_sessions_revoke",
        locale=locale,
    )

    user.session_version = (user.session_version or 1) + 1
    await db.commit()
    await _disconnect_user_sockets(user.id)
    _reissue_session_cookie_if_cookie_auth(request, response, user)
    response.headers["Cache-Control"] = (
        "no-store, no-cache, must-revalidate, private"
    )

    record_audit_event(
        event_type=AuditEventType.SESSIONS_REVOKED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request),
        resource_type="user",
        resource_id=user.id,
        status="success",
    )
    return {"message": t(locale, "errors.auth.sessions_revoked")}


@router.get("/auth/me", response_model=UserResponse)
async def get_me(user: User = Depends(get_current_user)) -> User:
    """Return the profile of the authenticated user.

    Args:
        user: Authenticated user.

    Returns:
        Authenticated user record.
    """
    return user


@router.delete("/api/auth/account")
async def delete_account(
    payload: AccountDeleteRequest,
    request: Request,
    response: Response,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Permanently delete the authenticated user account and all owned data.

    Requires CSRF protection, typed email confirmation, current password (when
    a local password exists), and a TOTP or backup code (when 2FA is enabled).
    Cancels any active Stripe subscription before deleting database records.

    Args:
        payload: Confirmation email and step-up credentials.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        user: Authenticated user.
        db: Database session.

    Returns:
        Confirmation message dictionary.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    client_ip = get_client_ip(request)
    for limiter_key, rate, burst in (
        (f"acct_del:{user.id}", 5, 3),
        (f"acct_del_ip:{client_ip}", 10, 5),
    ):
        await _enforce_rate_limit(
            limiter_key,
            rate_per_minute=rate,
            burst=burst,
            prefix_key="errors.auth.rate_limit_account_delete",
            locale=locale,
        )

    if not secrets.compare_digest(
        payload.confirm_email.strip().lower(),
        user.email.strip().lower(),
    ):
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.delete_email_mismatch",
        )

    if user.hashed_password:
        if not payload.password or not await verify_password_async(
            payload.password,
            user.hashed_password,
        ):
            raise LocalizedHTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                error_code="errors.auth.incorrect_password",
            )

    if user.is_totp_enabled:
        is_valid = await _verify_and_consume_2fa_code_atomic(
            db, user, payload.totp_code or ""
        )
        if not is_valid:
            lock_resp = await _record_2fa_failure_and_maybe_lockout(
                db=db,
                user=user,
                client_ip=client_ip,
                locale=locale,
                clear_session_cookies=True,
            )
            if lock_resp is not None:
                return lock_resp
            raise LocalizedHTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                error_code="errors.auth.invalid_2fa_code",
            )

    # End the read/step-up transaction before the Stripe HTTP call so no
    # database pool connection is pinned during outbound I/O.
    await db.commit()

    stripe_canceled = False
    sub_status = (user.subscription_status or "").lower()
    if user.stripe_subscription_id and sub_status in (
        "active",
        "trialing",
        "past_due",
        "unpaid",
        "incomplete",
        "paused",
    ):
        try:
            stripe_canceled = await cancel_stripe_subscription(
                user.stripe_subscription_id
            )
        except (BillingNotConfiguredError, RuntimeError, httpx.HTTPError) as exc:
            logger.error(
                "Aborting account deletion for user %s due to Stripe error: %s",
                user.id,
                exc,
            )
            raise LocalizedHTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                error_code="errors.auth.delete_stripe_cancel_failed",
            )

    user_id = user.id
    user_email = user.email

    ep_rows, dst_ids = await purge_user_endpoints(db, user_id)
    ep_ids = [row[0] for row in ep_rows]

    await db.execute(
        delete(EmailOtp).where(
            or_(EmailOtp.user_id == user_id, EmailOtp.email == user_email)
        )
    )
    await db.execute(delete(ApiKey).where(ApiKey.user_id == user_id))
    await db.execute(delete(OAuthAccount).where(OAuthAccount.user_id == user_id))
    await db.execute(delete(User).where(User.id == user_id))
    await db.commit()

    await _disconnect_user_sockets(user_id)
    await cleanup_deleted_endpoint_runtime_state(user_id, ep_rows, dst_ids)

    # Clear auth cookies only; keep deadhook_locale intact for the browser UI.
    clear_auth_cookies(response, include_oauth_nonce=True)

    response.headers["Cache-Control"] = (
        "no-store, no-cache, must-revalidate, private"
    )

    record_audit_event(
        event_type=AuditEventType.ACCOUNT_DELETED,
        actor_user_id=user_id,
        actor_email=user_email,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user_id,
        details={
            "endpoints_deleted": len(ep_ids),
            "stripe_subscription_canceled": stripe_canceled,
        },
    )

    return {"message": t(locale, "errors.auth.account_deleted")}


# --- API Key Management ---


@router.get("/api/keys", response_model=List[ApiKeyResponse])
async def list_api_keys(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=1_000_000),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[ApiKey]:
    """Return active API keys owned by the authenticated user.

    Args:
        limit: Maximum number of keys to return.
        offset: Number of keys to skip.
        user: Authenticated user.
        db: Database session.

    Returns:
        List of active API key records.
    """
    result = await db.execute(
        select(ApiKey)
        .where(ApiKey.user_id == user.id, ApiKey.is_active.is_(True))
        .order_by(ApiKey.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


@router.post(
    "/api/keys",
    response_model=ApiKeyCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_new_api_key(
    payload: ApiKeyCreate,
    request: Request = None,
    response: Response = None,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> ApiKeyCreatedResponse:
    """Create a new API key and return the raw secret once.

    Args:
        payload: API key name payload.
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        user: Authenticated user.
        db: Database session.

    Returns:
        Created API key metadata including the one-time raw secret.
    """
    locale = _request_locale(request)
    client_ip = get_client_ip(request) if request else "unknown"
    await _enforce_rate_limit(
        f"api_key_create_user:{user.id}",
        rate_per_minute=20,
        burst=10,
        prefix_key="errors.api.rate_limit_requests",
        locale=locale,
        wait_key="errors.auth.rate_limit_try_again",
    )
    await _enforce_rate_limit(
        f"api_key_create_ip:{client_ip}",
        rate_per_minute=30,
        burst=15,
        prefix_key="errors.api.rate_limit_requests",
        locale=locale,
        wait_key="errors.auth.rate_limit_try_again",
    )

    if _email_verification_required_for_user(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.verify_email_required",
        )

    active_key_count = (
        await db.execute(
            select(func.count(ApiKey.id)).where(
                ApiKey.user_id == user.id,
                ApiKey.is_active.is_(True),
            )
        )
    ).scalar_one()
    if active_key_count >= MAX_ACTIVE_API_KEYS_PER_USER:
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.api.api_key_limit_reached",
            error_params={"limit": MAX_ACTIVE_API_KEYS_PER_USER},
        )

    secret_key, key_hash, key_prefix = generate_api_key()

    api_key = ApiKey(
        user_id=user.id,
        name=payload.name.strip(),
        key_hash=key_hash,
        key_prefix=key_prefix,
    )
    db.add(api_key)
    await db.commit()
    await db.refresh(api_key)

    record_audit_event(
        event_type=AuditEventType.API_KEY_CREATED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request) if request else None,
        resource_type="api_key",
        resource_id=api_key.id,
        resource_name=api_key.name,
        details={"key_prefix": api_key.key_prefix},
    )

    if response is not None:
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, private"
        )

    return ApiKeyCreatedResponse(
        id=api_key.id,
        name=api_key.name,
        key_prefix=api_key.key_prefix,
        secret_key=secret_key,
        created_at=api_key.created_at,
    )


@router.delete("/api/keys/{key_id}")
async def revoke_api_key(
    key_id: str,
    request: Request = None,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Deactivate an API key and close active user WebSockets.

    Args:
        key_id: Target API key ID.
        request: Incoming HTTP request.
        user: Authenticated user.
        db: Database session.

    Returns:
        Revocation confirmation message.

    Raises:
        HTTPException: With status 404 when the key does not exist.
    """
    locale = _request_locale(request)
    result = await db.execute(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id)
    )
    api_key = result.scalar_one_or_none()
    if not api_key:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            error_code="errors.auth.api_key_not_found",
        )

    api_key.is_active = False
    await db.commit()
    await _disconnect_user_sockets(user.id)

    record_audit_event(
        event_type=AuditEventType.API_KEY_REVOKED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=get_client_ip(request) if request else None,
        resource_type="api_key",
        resource_id=api_key.id,
        resource_name=api_key.name,
    )

    return {"message": t(locale, "errors.auth.api_key_revoked")}


# --- OAuth 2.0 Social Login (GitHub & Google) ---


@router.get("/auth/oauth/{provider}")
async def oauth_redirect(
    provider: str,
    request: Request,
    redirect: Optional[str] = "/dashboard",
    lang: Optional[str] = None,
    plan: Optional[str] = None,
) -> RedirectResponse:
    """Redirect the user to the selected OAuth provider consent page.

    Args:
        provider: OAuth provider name (`github` or `google`).
        request: Incoming HTTP request.
        redirect: Post-login relative redirect path.
        lang: Optional allowlisted locale code to persist in a cookie.

    Returns:
        Redirect response to the OAuth provider or login page.

    Raises:
        LocalizedHTTPException: With status 400 for an unsupported OAuth provider.
    """
    p = provider.lower().strip()
    valid_lang = validate_locale(lang) if is_supported_locale(lang) else None
    locale = valid_lang or _request_locale(request)
    if p not in ("github", "google"):
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.oauth_unsupported_provider",
            error_params={"provider": provider},
        )

    if not is_oauth_configured(p):
        res = RedirectResponse(
            url=f"/login?error=oauth_not_configured_{p}",
            status_code=status.HTTP_302_FOUND,
        )
        if valid_lang:
            res.set_cookie(
                key=LOCALE_COOKIE_NAME,
                value=valid_lang,
                max_age=31536000,
                path="/",
                httponly=False,
                samesite="lax",
                secure=settings.cookie_secure,
            )
        return res

    nonce = secrets.token_hex(16)
    safe_redirect = sanitize_redirect_path(redirect)
    safe_plan = "pro" if (plan or "").strip().lower() == "pro" else None
    state = create_oauth_state(
        p,
        redirect_to=safe_redirect,
        nonce=nonce,
        plan=safe_plan,
    )
    redirect_uri = f"{settings.BASE_URL.rstrip('/')}/auth/oauth/{p}/callback"
    auth_url = get_oauth_authorization_url(p, state, redirect_uri)
    res = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    set_oauth_nonce_cookie(res, nonce)
    if valid_lang:
        # Persist the selected locale across the external OAuth redirect hop.
        res.set_cookie(
            key=LOCALE_COOKIE_NAME,
            value=valid_lang,
            max_age=31536000,
            path="/",
            httponly=False,
            samesite="lax",
            secure=settings.cookie_secure,
        )
    return res


@router.post("/auth/oauth/{provider}/link")
async def oauth_link_redirect(
    provider: str,
    request: Request,
    user: User = Depends(require_cookie_session),
) -> JSONResponse:
    """Initiate CSRF-protected OAuth account linking and return the authorization URL.

    Args:
        provider: OAuth provider name (`github` or `google`).
        request: Incoming HTTP request.
        user: Authenticated cookie-session user.

    Returns:
        JSONResponse with `{"authorization_url": ...}` and the OAuth nonce cookie.

    Raises:
        LocalizedHTTPException: On unverified email (403) or unsupported/unconfigured provider (400).
    """
    _enforce_csrf(request)
    if _email_verification_required_for_user(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.verify_email_required",
        )

    p = provider.lower().strip()
    if p not in ("github", "google"):
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.oauth_unsupported_provider",
            error_params={"provider": provider},
        )

    if not is_oauth_configured(p):
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.oauth_not_configured",
            error_params={"provider": p.capitalize()},
        )

    nonce = secrets.token_hex(16)
    state = create_oauth_state(
        p,
        redirect_to="/endpoints-ui",
        nonce=nonce,
        link_user_id=user.id,
    )
    redirect_uri = f"{settings.BASE_URL.rstrip('/')}/auth/oauth/{p}/callback"
    auth_url = get_oauth_authorization_url(p, state, redirect_uri)
    res = JSONResponse(
        content={"authorization_url": auth_url},
        status_code=status.HTTP_200_OK,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, private"},
    )
    set_oauth_nonce_cookie(res, nonce)
    return res


@router.post("/api/auth/oauth/{provider}/unlink")
async def oauth_unlink_provider(
    provider: str,
    request: Request,
    user: User = Depends(require_cookie_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Unlink an OAuth provider from the authenticated user account.

    Args:
        provider: OAuth provider name (`github` or `google`).
        request: Incoming HTTP request.
        user: Authenticated user.
        db: Database session.

    Returns:
        Confirmation message.

    Raises:
        LocalizedHTTPException: On unsupported provider, missing link, or lockout risk.
    """
    _enforce_csrf(request)
    locale = _request_locale(request)
    if _email_verification_required_for_user(user):
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.api.verify_email_required",
        )

    p = provider.lower().strip()
    if p not in ("github", "google"):
        raise LocalizedHTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="errors.auth.oauth_unsupported_provider",
            error_params={"provider": provider},
        )

    user_id = user.id
    bind = db.bind or getattr(db, "_bind", None)
    dialect_name = bind.dialect.name if bind and hasattr(bind, "dialect") else ""
    if dialect_name == "sqlite":
        # Roll back the read snapshot from get_current_user before acquiring
        # the process-local lock for serialized SQLite writes.
        await db.rollback()

    # Serialize unlink checks with asyncio.Lock on SQLite or FOR UPDATE on PostgreSQL.
    async with (
        _get_sqlite_oauth_unlink_lock() if dialect_name == "sqlite" else nullcontext()
    ):
        locked_user = (
            await db.execute(
                select(User)
                .where(User.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not locked_user or not locked_user.is_active:
            raise LocalizedHTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                error_code="errors.auth.auth_required",
            )

        oa_res = await db.execute(
            select(OAuthAccount).where(OAuthAccount.user_id == locked_user.id)
        )
        user_links = oa_res.scalars().all()
        target_link = next((link for link in user_links if link.provider == p), None)
        if not target_link:
            raise LocalizedHTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                error_code="errors.auth.oauth_not_linked",
                error_params={"provider": p.capitalize()},
            )

        if not locked_user.hashed_password and len(user_links) <= 1:
            raise LocalizedHTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="errors.auth.oauth_cannot_unlink_only_method",
            )

        target_link_id = target_link.id
        if locked_user.hashed_password:
            del_stmt = delete(OAuthAccount).where(
                OAuthAccount.id == target_link_id,
                OAuthAccount.user_id == locked_user.id,
            )
        else:
            other_link_exists = (
                select(OAuthAccount.id)
                .where(
                    OAuthAccount.user_id == locked_user.id,
                    OAuthAccount.id != target_link_id,
                )
                .exists()
            )
            del_stmt = delete(OAuthAccount).where(
                OAuthAccount.id == target_link_id,
                OAuthAccount.user_id == locked_user.id,
                other_link_exists,
            )
        del_res = await db.execute(del_stmt)
        if del_res.rowcount == 0:
            await db.rollback()
            raise LocalizedHTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="errors.auth.oauth_cannot_unlink_only_method",
            )
        await db.commit()
        record_audit_event(
            AuditEventType.OAUTH_UNLINKED,
            actor_user_id=locked_user.id,
            actor_ip=get_client_ip(request),
            resource_type="oauth_account",
            resource_id=target_link_id,
            details={"provider": p},
        )
        return {
            "message": t(
                locale,
                "errors.auth.oauth_unlinked",
                provider=p.capitalize(),
            )
        }


async def _handle_oauth_link_callback(
    *,
    db: AsyncSession,
    request: Request,
    provider: str,
    provider_user_id: str,
    email: str,
    link_user_id: str,
    current_user: Optional[User],
) -> RedirectResponse:
    """Link an OAuth identity to the verified authenticated user.

    Args:
        db: Database session.
        request: Incoming HTTP request.
        provider: OAuth provider name.
        provider_user_id: Provider-assigned user ID.
        email: Verified email returned by the provider.
        link_user_id: Target user ID encoded in the OAuth state.
        current_user: Currently authenticated user, if any.

    Returns:
        Redirect response to the endpoints security settings page.
    """
    locale = _request_locale(request)

    def _redirect(query: str) -> RedirectResponse:
        res = RedirectResponse(
            url=f"/endpoints-ui?{query}#sec-security",
            status_code=status.HTTP_302_FOUND,
        )
        delete_oauth_nonce_cookie(res)
        return res

    if (
        not current_user
        or current_user.id != link_user_id
        or not current_user.is_active
    ):
        return _redirect("error=oauth_link_sign_in_required")

    if _email_verification_required_for_user(current_user):
        return _redirect("error=verify_email_required")

    existing_res = await db.execute(
        select(OAuthAccount).where(
            OAuthAccount.provider == provider,
            OAuthAccount.provider_user_id == provider_user_id,
        )
    )
    existing_link = existing_res.scalar_one_or_none()
    if existing_link:
        if existing_link.user_id != current_user.id:
            return _redirect(f"error=oauth_already_linked_other_{provider}")
        return _redirect(f"oauth_linked={provider}")

    same_provider_res = await db.execute(
        select(OAuthAccount).where(
            OAuthAccount.user_id == current_user.id,
            OAuthAccount.provider == provider,
        )
    )
    if same_provider_res.scalar_one_or_none():
        return _redirect(f"error=oauth_already_linked_self_{provider}")

    new_link = OAuthAccount(
        user_id=current_user.id,
        provider=provider,
        provider_user_id=provider_user_id,
        provider_email=email,
    )
    db.add(new_link)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        err_msg = str(exc).lower()
        if "idx_provider_user_id" in err_msg or "provider_user_id" in err_msg:
            return _redirect(f"error=oauth_already_linked_other_{provider}")
        return _redirect(f"error=oauth_already_linked_self_{provider}")
    record_audit_event(
        AuditEventType.OAUTH_LINKED,
        actor_user_id=current_user.id,
        actor_ip=get_client_ip(request),
        resource_type="oauth_account",
        resource_id=new_link.id,
        details={"provider": provider},
    )
    return _redirect(f"oauth_linked={provider}")


@router.get("/auth/oauth/{provider}/callback")
async def oauth_callback(
    provider: str,
    request: Request,
    response: Response,
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    current_user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Verify the OAuth callback, link or create the user, and set cookies.

    Args:
        provider: OAuth provider name (`github` or `google`).
        request: Incoming HTTP request.
        response: Outgoing HTTP response.
        code: Authorization code from the provider.
        state: Signed OAuth state token.
        error: Optional error code from the provider.
        current_user: Authenticated user, if any.
        db: Database session.

    Returns:
        Redirect response to the target path, 2FA page, or login error page.
    """
    locale = _request_locale(request)

    def _login_error_redirect(error_code: str) -> RedirectResponse:
        # Pass only allowlisted short error codes; dashboard renders the localized text.
        return RedirectResponse(
            url=f"/login?error={quote(error_code, safe='')}",
            status_code=status.HTTP_302_FOUND,
        )

    p = provider.lower().strip()
    if p not in ("github", "google"):
        return _login_error_redirect("oauth_unsupported_short")

    if error:
        logger.warning(f"OAuth provider {p} reported error: {error}")
        return _login_error_redirect("oauth_provider_cancelled")

    if not code or not state:
        return _login_error_redirect("oauth_missing_code_or_state")

    # Verify the signed OAuth state and match it against the browser nonce cookie.
    state_data = verify_oauth_state(state, p)
    if not state_data:
        return _login_error_redirect("oauth_session_expired")

    cookie_nonce = request.cookies.get(get_oauth_nonce_cookie_name())
    expected_nonce = str(state_data.get("nonce") or "")
    if (
        not cookie_nonce
        or not expected_nonce
        or not secrets.compare_digest(cookie_nonce, expected_nonce)
    ):
        return _login_error_redirect("oauth_nonce_mismatch")

    redirect_target = sanitize_redirect_path(state_data.get("redirect"))
    redirect_uri = f"{settings.BASE_URL.rstrip('/')}/auth/oauth/{p}/callback"

    # Release the read transaction for the token exchange HTTP call. Expunge
    # first so `current_user` keeps its loaded scalars: rolling back an
    # attached instance would expire its attributes and crash the later
    # account-link writes (MissingGreenlet).
    if current_user is not None:
        db.expunge(current_user)
    await db.rollback()

    try:
        if p == "github":
            profile = await exchange_github_code(code, redirect_uri)
        else:
            profile = await exchange_google_code(code, redirect_uri)
    except Exception as exc:
        logger.warning(f"OAuth exchange failed for {p}: {exc}")
        return _login_error_redirect("oauth_exchange_failed")

    provider_user_id = profile["provider_user_id"]
    email = profile["email"].lower().strip()
    full_name = profile.get("name")

    link_user_id = state_data.get("link_user_id")
    if link_user_id:
        return await _handle_oauth_link_callback(
            db=db,
            request=request,
            provider=p,
            provider_user_id=provider_user_id,
            email=email,
            link_user_id=str(link_user_id),
            current_user=current_user,
        )

    oa_stmt = (
        select(OAuthAccount)
        .where(
            OAuthAccount.provider == p,
            OAuthAccount.provider_user_id == provider_user_id,
        )
        .options(selectinload(OAuthAccount.user))
    )
    oa_res = await db.execute(oa_stmt)
    oa = oa_res.scalar_one_or_none()

    user = None
    reclaimed_unverified_user_id: Optional[str] = None
    reclaimed_ep_rows: list[tuple[str, Optional[str], Optional[str]]] = []
    reclaimed_dst_ids: list[str] = []
    if oa:
        user = oa.user
    else:
        u_stmt = select(User).where(User.email == email)
        u_res = await db.execute(u_stmt)
        existing_user = u_res.scalar_one_or_none()

        if existing_user:
            # Check active state before mutating or linking the account.
            if not existing_user.is_active:
                return _login_error_redirect("account_inactive")
            if not existing_user.email_verified:
                # Reclaim an unverified local squatter account when a verified
                # OAuth provider proves email ownership, purging squatter
                # credentials, API keys, OAuth links, and endpoints.
                reclaimed_ep_rows, reclaimed_dst_ids = (
                    await _reclaim_unverified_account(
                        db, existing_user, clear_password=True
                    )
                )
                existing_user.terms_accepted_at = utcnow()
                existing_user.terms_version = LEGAL_EFFECTIVE_DATE.isoformat()
                reclaimed_unverified_user_id = existing_user.id
                user = existing_user
            elif existing_user.email_verified:
                # Never auto-link a provider to a verified account on public
                # login, including a passwordless account. The owner must sign
                # in and link from settings instead, so an unlinked provider
                # cannot re-link or merge into the account.
                return _login_error_redirect("oauth_email_exists_password")
            else:
                user = existing_user
        else:
            user = User(
                email=email,
                email_verified=True,
                hashed_password=None,
                full_name=full_name,
                plan="free",
                subscription_status="active",
                session_version=1,
                terms_accepted_at=utcnow(),
                terms_version=LEGAL_EFFECTIVE_DATE.isoformat(),
            )
            db.add(user)
            await db.flush()

        new_oa = OAuthAccount(
            user_id=user.id,
            provider=p,
            provider_user_id=provider_user_id,
            provider_email=email,
        )
        db.add(new_oa)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            err_msg = str(exc).lower()
            if "idx_provider_user_id" in err_msg or "provider_user_id" in err_msg:
                return _login_error_redirect(f"oauth_already_linked_other_{p}")
            return _login_error_redirect(f"oauth_already_linked_self_{p}")
        if reclaimed_unverified_user_id:
            await cleanup_deleted_endpoint_runtime_state(
                reclaimed_unverified_user_id,
                reclaimed_ep_rows,
                reclaimed_dst_ids,
            )
            await invalidate_email_otps(db, email=user.email, purpose="login")
            await invalidate_email_otps(db, email=user.email, purpose="verify_email")
            await invalidate_email_otps(
                db, email=user.email, purpose="password_reset"
            )
            await _disconnect_user_sockets(reclaimed_unverified_user_id)

    if not user or not user.is_active:
        return _login_error_redirect("account_inactive")

    if state_data.get("plan") == "pro" and (user.plan or "free") != "pro":
        sep = "&" if "?" in redirect_target else "?"
        if "plan=pro" not in redirect_target:
            redirect_target = f"{redirect_target}{sep}plan=pro"

    if user.is_totp_enabled:
        pending_token = create_2fa_pending_token(
            user.id,
            session_version=user.session_version or 1,
        )
        twofa_url = (
            f"/auth/2fa?next={quote(redirect_target, safe='')}"
            if redirect_target and redirect_target != "/dashboard"
            else "/auth/2fa"
        )
        twofa_candidate = twofa_url.replace("\\", "")
        if twofa_candidate.startswith("//"):
            twofa_candidate = "/auth/2fa"
        if not urlparse(twofa_candidate).netloc and not urlparse(twofa_candidate).scheme:
            redir_res = RedirectResponse(
                url=twofa_candidate,
                status_code=status.HTTP_302_FOUND,
            )
        else:
            redir_res = RedirectResponse(
                url="/auth/2fa",
                status_code=status.HTTP_302_FOUND,
            )
        delete_oauth_nonce_cookie(redir_res)
        set_2fa_pending_cookie(redir_res, pending_token)
        return redir_res

    token = create_session_token(
        user.id,
        session_version=user.session_version,
        remember_me=False,
    )
    redir_res = RedirectResponse(
        url=redirect_target,
        status_code=status.HTTP_302_FOUND,
    )
    delete_oauth_nonce_cookie(redir_res)
    set_session_cookie(redir_res, token, remember_me=False)
    return redir_res
