import asyncio
import logging
import secrets
from contextlib import nullcontext
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.database import get_db
from app.models import ApiKey, User, OAuthAccount
from app.services.client_ip import get_client_ip
from app.schemas import (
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
    create_session_token,
    create_2fa_pending_token,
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
    hash_password,
    verify_password,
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

router = APIRouter(tags=["Authentication & API Keys"])
logger = logging.getLogger(__name__)

# In-memory limiter for brute-force and credential-stuffing defense
auth_limiter = TokenBucketLimiter(idle_ttl_seconds=300.0)
_sqlite_oauth_unlink_lock = asyncio.Lock()

# Timing side-channel mitigation for account enumeration
DUMMY_PASSWORD_HASH = hash_password("dummy_password_timing_mitigation_pad")


def _enforce_csrf(request: Request) -> None:
    """Reject state-changing requests missing CSRF verification."""
    if not validate_csrf_request(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF protection: X-Requested-With header required for state-changing requests.",
        )


def _reissue_session_cookie_if_cookie_auth(
    request: Optional[Request],
    response: Optional[Response],
    user: User,
) -> None:
    """Re-issue the session cookie after session_version bumps for cookie-auth callers."""
    if request is None or response is None:
        return
    has_api_key = bool(
        request.headers.get("x-api-key")
        or (request.headers.get("authorization") or "").lower().startswith("bearer ")
    )
    if request.cookies.get(settings.SESSION_COOKIE_NAME) and not has_api_key:
        token = create_session_token(user.id, session_version=user.session_version)
        response.set_cookie(
            key=settings.SESSION_COOKIE_NAME,
            value=token,
            max_age=settings.SESSION_EXPIRY_SECONDS,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )


async def _disconnect_user_sockets(user_id: str, code: int = 1008) -> None:
    """Best-effort close of active dashboard/tunnel WebSockets on revocation."""
    try:
        from app.services.broadcaster import broadcaster

        if hasattr(broadcaster, "disconnect_user"):
            await broadcaster.disconnect_user(user_id, code=code)
    except Exception as exc:
        logger.warning("Failed to disconnect dashboard sockets for user %s: %s", user_id, exc)

    try:
        from app.services.tunnel import tunnel_manager

        if hasattr(tunnel_manager, "disconnect_user"):
            await tunnel_manager.disconnect_user(user_id, code=code)
    except Exception as exc:
        logger.warning("Failed to disconnect tunnel sockets for user %s: %s", user_id, exc)


async def _enforce_rate_limit(
    bucket_key: str,
    *,
    rate_per_minute: int,
    burst: int,
    detail_prefix: str,
) -> None:
    """Reject requests exceeding the token bucket with HTTP 429 and Retry-After."""
    allowed, retry_after = await auth_limiter.acquire(
        bucket_key,
        rate_per_minute=rate_per_minute,
        burst=burst,
    )
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"{detail_prefix} Please wait {wait_sec} seconds.",
            headers={"Retry-After": str(wait_sec)},
        )


async def _dispatch_verification_email(
    db: AsyncSession,
    user: User,
    *,
    fail_hard: bool,
) -> None:
    """Create a 24h verification token and email the verification link."""
    verify_token = await create_email_action_token(
        db,
        user_id=user.id,
        email=user.email,
        purpose="verify_email",
        ttl_minutes=24 * 60,
    )
    verify_url = (
        f"{settings.BASE_URL.rstrip('/')}/auth/verify-email"
        f"?token={quote(verify_token, safe='')}"
    )
    try:
        await send_verification_email(user.email, verify_url, ttl_hours=24)
    except EmailDeliveryError:
        await invalidate_email_otps(db, email=user.email, purpose="verify_email")
        if fail_hard:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Unable to send verification email right now. Please try again later.",
            )
        logger.warning(
            "Verification email delivery failed for new user %s.", user.id
        )


@router.post("/auth/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(
    payload: UserRegister,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Register a new user account and set a session cookie."""
    _enforce_csrf(request)
    client_ip = get_client_ip(request)
    allowed, retry_after = await auth_limiter.acquire(f"reg:{client_ip}", rate_per_minute=10, burst=5)
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many registration attempts. Please try again in {wait_sec} seconds.",
            headers={"Retry-After": str(wait_sec)},
        )

    # Check if email is already taken
    existing = await db.execute(select(User).where(User.email == payload.email.lower().strip()))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email address already exists.",
        )

    user = User(
        email=payload.email.lower().strip(),
        hashed_password=hash_password(payload.password),
        full_name=payload.full_name,
        plan="free",
        subscription_status="active",
        session_version=1,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    # Issue session cookie with embedded session version
    token = create_session_token(user.id, session_version=user.session_version)
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_EXPIRY_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )

    if is_email_configured():
        await _dispatch_verification_email(db, user, fail_hard=False)

    return user


@router.post("/auth/login", response_model=UserResponse)
async def login(
    payload: UserLogin,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Authenticate with email and password and set a session cookie."""
    _enforce_csrf(request)
    client_ip = get_client_ip(request)
    allowed, retry_after = await auth_limiter.acquire(f"login:{client_ip}", rate_per_minute=15, burst=5)
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many login attempts. Please try again in {wait_sec} seconds.",
            headers={"Retry-After": str(wait_sec)},
        )

    # Audit AUTH-1: per-account budget. The per-IP bucket alone permits
    # distributed password spraying; this bucket makes every spray attempt
    # pay one shared budget per victim account, regardless of source IP.
    account_key = f"login_acct:{payload.email.lower().strip()}"
    allowed, retry_after = await auth_limiter.acquire(account_key, rate_per_minute=5, burst=3)
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many login attempts. Please try again in {wait_sec} seconds.",
            headers={"Retry-After": str(wait_sec)},
        )

    result = await db.execute(
        select(User).where(User.email == payload.email.lower().strip(), User.is_active.is_(True))
    )
    user = result.scalar_one_or_none()

    if user:
        is_valid = verify_password(payload.password, user.hashed_password)
    else:
        verify_password(payload.password, DUMMY_PASSWORD_HASH)
        is_valid = False

    # user is None implies is_valid is False, so this branch also narrows
    # user to a loaded row for the code below it.
    if user is None or not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    # Check if Two-Factor Authentication is enabled
    if user.is_totp_enabled:
        pending_token = create_2fa_pending_token(user.id, session_version=user.session_version or 1)
        response.set_cookie(
            key="deadhook_2fa_pending",
            value=pending_token,
            max_age=300,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )
        return UserResponse(
            id=user.id,
            email=user.email,
            is_totp_enabled=True,
            requires_2fa=True,
        )

    # Issue session cookie with embedded session version
    token = create_session_token(user.id, session_version=user.session_version)
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_EXPIRY_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )

    return user


@router.post("/auth/2fa", response_model=UserResponse)
async def verify_2fa_challenge(
    payload: TwoFactorVerifyRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Verify a 2FA TOTP code or backup code during login."""
    _enforce_csrf(request)
    pending_token = request.cookies.get("deadhook_2fa_pending")
    if not pending_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No pending two-factor authentication challenge found. Please log in again.",
        )

    pending = verify_2fa_pending_token(pending_token)
    if not pending:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Two-factor authentication challenge has expired. Please log in again.",
        )
    user_id, pending_session_version = pending

    client_ip = get_client_ip(request)
    for limiter_key in (f"2fa_chal:{user_id}", f"2fa_ip:{client_ip}"):
        allowed, retry_after = await auth_limiter.acquire(limiter_key, rate_per_minute=10, burst=5)
        if not allowed:
            wait_sec = int(retry_after) + 1
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many two-factor verification attempts. Please try again later.",
                headers={"Retry-After": str(wait_sec)},
            )

    user = await db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is inactive or not found.",
        )

    # Audit AUTH-5: refuse a pending challenge minted before the account's
    # sessions were revoked (logout, 2FA enable/disable). A stolen pending
    # cookie cannot mint a session after revocation.
    if (user.session_version or 1) != pending_session_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Two-factor authentication challenge has expired. Please log in again.",
        )

    # 1. Try TOTP code verification (atomic step advance prevents concurrent replay)
    is_valid = False
    if user.totp_secret:
        totp_ok, matched_step = verify_totp_code(
            user.totp_secret,
            payload.code,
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
                is_valid = True

    # 2. Try backup recovery code if TOTP failed (optimistic compare on blob)
    if not is_valid:
        prev_backup_blob = user.backup_codes_encrypted
        if prev_backup_blob is not None and verify_and_consume_backup_code(user, payload.code):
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
                is_valid = True

    if not is_valid:
        record_audit_event(
            event_type=AuditEventType.TWO_FACTOR_FAILED,
            actor_user_id=user_id,
            actor_ip=client_ip,
            resource_type="user",
            resource_id=user_id,
            status="failure",
            details={"reason": "invalid_code_or_pin"},
        )
        failures_ok, _ = await auth_limiter.acquire(f"2fa_fail:{user_id}", rate_per_minute=1, burst=5)
        if not failures_ok:
            response.delete_cookie(key="deadhook_2fa_pending")
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Two-factor challenge locked due to repeated failures. Please sign in again.",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication code or recovery PIN.",
        )

    # Clear intermediate challenge cookie
    response.delete_cookie(key="deadhook_2fa_pending")

    record_audit_event(
        event_type=AuditEventType.TWO_FACTOR_VERIFIED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user.id,
        status="success",
    )

    # Issue authenticated session cookie
    token = create_session_token(user.id, session_version=user.session_version)
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_EXPIRY_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )

    return user


# --- Email Verification & Password Reset ---

@router.post("/auth/verify-email")
async def verify_email_address(
    payload: EmailVerifyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Confirm email ownership from a single-use verification link token."""
    _enforce_csrf(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"verify_email:{client_ip}",
        rate_per_minute=15,
        burst=10,
        detail_prefix="Too many verification attempts.",
    )

    user = await consume_email_action_token(
        db,
        token=payload.token,
        purpose="verify_email",
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification link.",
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
        "message": "Email address verified successfully.",
        "email_verified": True,
    }


@router.post("/auth/verify-email/resend")
async def resend_verification_email(
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Send a fresh verification email to the signed-in user."""
    if user.email_verified:
        return {
            "message": "Email address is already verified.",
            "email_verified": True,
        }

    if not is_email_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email delivery is not configured.",
        )

    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"verify_resend_user:{user.id}",
        rate_per_minute=2,
        burst=2,
        detail_prefix="Too many verification requests.",
    )
    await _enforce_rate_limit(
        f"verify_resend_ip:{client_ip}",
        rate_per_minute=5,
        burst=3,
        detail_prefix="Too many verification requests.",
    )

    await _dispatch_verification_email(db, user, fail_hard=True)

    return {"message": "Verification email sent. Check your inbox."}


@router.post("/auth/password-reset/request")
async def request_password_reset(
    payload: PasswordResetRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Issue and email a single-use password reset link when configured."""
    _enforce_csrf(request)
    if not is_email_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Password reset email delivery is not configured.",
        )

    client_ip = get_client_ip(request)
    clean_email = payload.email.lower().strip()
    await _enforce_rate_limit(
        f"pw_reset_ip:{client_ip}",
        rate_per_minute=5,
        burst=3,
        detail_prefix="Too many password reset requests.",
    )
    await _enforce_rate_limit(
        f"pw_reset_email:{clean_email}",
        rate_per_minute=2,
        burst=2,
        detail_prefix="Too many password reset requests for this address.",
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
        try:
            await send_password_reset_email(user.email, reset_url, ttl_minutes=30)
        except EmailDeliveryError as exc:
            await invalidate_email_otps(db, email=user.email, purpose="password_reset")
            logger.warning("Password reset email delivery failed for user %s: %s", user.id, exc)
            return {
                "message": "If an account exists for that email, a password reset link has been sent."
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
        "message": "If an account exists for that email, a password reset link has been sent."
    }


@router.post("/auth/password-reset/confirm")
async def confirm_password_reset(
    payload: PasswordResetConfirmRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Set a new password from a valid single-use reset token and revoke active sessions."""
    _enforce_csrf(request)
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"pw_reset_confirm:{client_ip}",
        rate_per_minute=10,
        burst=5,
        detail_prefix="Too many password reset attempts.",
    )

    user = await consume_email_action_token(
        db,
        token=payload.token,
        purpose="password_reset",
    )
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired password reset link.",
        )

    user.hashed_password = hash_password(payload.new_password)
    user.email_verified = True
    user.session_version = (user.session_version or 1) + 1
    await db.commit()
    await invalidate_email_otps(db, email=user.email, purpose="login")
    await invalidate_email_otps(db, email=user.email, purpose="verify_email")
    await _disconnect_user_sockets(user.id)

    response.delete_cookie(
        key=settings.SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    response.delete_cookie(
        key="deadhook_2fa_pending",
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )

    record_audit_event(
        event_type=AuditEventType.PASSWORD_RESET_COMPLETED,
        actor_user_id=user.id,
        actor_email=user.email,
        actor_ip=client_ip,
        resource_type="user",
        resource_id=user.id,
    )
    return {
        "message": "Password updated successfully. You can now sign in with your new password."
    }


@router.post("/api/auth/2fa/setup", response_model=TwoFactorSetupResponse)
async def setup_two_factor(
    request: Request,
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TwoFactorSetupResponse:
    """Generate and persist a pending TOTP secret and recovery codes for 2FA setup."""
    client_ip = get_client_ip(request)
    await _enforce_rate_limit(
        f"2fa_setup_user:{user.id}",
        rate_per_minute=10,
        burst=5,
        detail_prefix="Too many two-factor setup attempts.",
    )
    await _enforce_rate_limit(
        f"2fa_setup_ip:{client_ip}",
        rate_per_minute=10,
        burst=5,
        detail_prefix="Too many two-factor setup attempts.",
    )
    if (settings.REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS or is_email_configured()) and not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verify your email address before configuring two-factor authentication.",
        )

    secret = generate_totp_secret()
    uri = get_totp_uri(secret, user.email)
    plaintext_codes, hashed_codes = generate_backup_codes(8)

    user.totp_secret_pending = secret
    user.set_pending_backup_codes(hashed_codes)
    await db.commit()

    if response is not None:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"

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
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Verify code against the server-stored pending secret and activate 2FA on the user account."""
    client_ip = get_client_ip(request) if request else "unknown"
    await _enforce_rate_limit(
        f"2fa_enable_user:{user.id}",
        rate_per_minute=10,
        burst=5,
        detail_prefix="Too many two-factor verification attempts.",
    )
    await _enforce_rate_limit(
        f"2fa_enable_ip:{client_ip}",
        rate_per_minute=10,
        burst=5,
        detail_prefix="Too many two-factor verification attempts.",
    )
    if (settings.REQUIRE_VERIFIED_EMAIL_FOR_ENDPOINTS or is_email_configured()) and not user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verify your email address before configuring two-factor authentication.",
        )

    pending_secret = user.totp_secret_pending
    if not pending_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No pending two-factor setup found. Call /api/auth/2fa/setup first.",
        )

    if user.hashed_password:
        if not payload.password or not verify_password(payload.password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Password confirmation is required to enable two-factor authentication.",
            )

    if payload.secret and not secrets.compare_digest(payload.secret.strip(), pending_secret):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provided secret does not match the pending server-issued setup secret.",
        )

    is_valid, matched_step = verify_totp_code(pending_secret, payload.code)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification code does not match the secret key. Please try again.",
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
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"

    return {"message": "Two-factor authentication enabled successfully."}


@router.post("/api/auth/2fa/disable")
async def disable_two_factor(
    payload: TwoFactorDisableRequest,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Disable 2FA after verifying the account password and 2FA code."""
    client_ip = get_client_ip(request)
    for limiter_key in (f"2fa_dis:{user.id}", f"2fa_ip:{client_ip}"):
        allowed, retry_after = await auth_limiter.acquire(limiter_key, rate_per_minute=10, burst=5)
        if not allowed:
            wait_sec = int(retry_after) + 1
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many verification attempts. Please try again later.",
                headers={"Retry-After": str(wait_sec)},
            )

    # Password verification applies to password-based accounts. OAuth accounts verify via 2FA code.
    if user.hashed_password:
        if not verify_password(payload.password, user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect password.",
            )

    is_valid = False
    if user.totp_secret:
        is_valid, _ = verify_totp_code(
            user.totp_secret,
            payload.code,
            last_used_step=user.totp_last_used_step,
        )
    if not is_valid:
        is_valid = verify_and_consume_backup_code(user, payload.code)

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication code or recovery PIN.",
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

    return {"message": "Two-factor authentication disabled successfully."}


# --- Passwordless Email One-Time PIN (OTP) ---

@router.post("/auth/otp/request")
async def request_email_otp(
    payload: OtpRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Issue and email a 6-digit login PIN when outbound email is configured."""
    _enforce_csrf(request)
    if not is_email_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email OTP delivery is not configured.",
        )

    client_ip = get_client_ip(request)
    clean_email = payload.email.lower().strip()
    await _enforce_rate_limit(
        f"otp_req:{client_ip}",
        rate_per_minute=5,
        burst=3,
        detail_prefix="Too many PIN requests.",
    )
    await _enforce_rate_limit(
        f"otp_req_email:{clean_email}",
        rate_per_minute=2,
        burst=2,
        detail_prefix="Too many PIN requests for this address.",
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
        try:
            await send_otp_email(clean_email, code, ttl_minutes=5)
        except EmailDeliveryError as exc:
            await invalidate_email_otps(db, email=clean_email, purpose="login")
            logger.warning("OTP email delivery failed for user %s: %s", user.id, exc)

    return {
        "message": "If an account exists for that email, a 6-digit PIN has been sent."
    }


@router.post("/auth/otp/verify", response_model=UserResponse)
async def verify_email_otp_login(
    payload: OtpVerifyRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Verify a 6-digit login PIN and issue an authenticated session cookie or 2FA challenge."""
    _enforce_csrf(request)
    client_ip = get_client_ip(request)
    allowed, retry_after = await auth_limiter.acquire(f"otp_ver:{client_ip}", rate_per_minute=10, burst=5)
    if not allowed:
        wait_sec = int(retry_after) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many verification attempts. Please wait {wait_sec} seconds.",
            headers={"Retry-After": str(wait_sec)},
        )

    clean_email = payload.email.lower().strip()
    success, user, msg = await verify_email_otp(db, email=clean_email, code=payload.code, purpose="login")

    if not success or not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=msg if not success else "Invalid or expired verification code.",
        )

    # Check if Two-Factor Authentication is enabled
    if user.is_totp_enabled:
        pending_token = create_2fa_pending_token(user.id, session_version=user.session_version or 1)
        response.set_cookie(
            key="deadhook_2fa_pending",
            value=pending_token,
            max_age=300,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )
        return UserResponse(
            id=user.id,
            email=user.email,
            is_totp_enabled=True,
            requires_2fa=True,
        )

    # Issue session cookie with embedded session version
    token = create_session_token(user.id, session_version=user.session_version)
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_EXPIRY_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )

    return user


@router.post("/auth/logout")
async def logout(
    request: Request,
    response: Response,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    """Clear the session cookie and revoke the server-side session."""
    _enforce_csrf(request)
    if user:
        user.session_version = (user.session_version or 1) + 1
        await db.commit()
        await _disconnect_user_sockets(user.id)

    response.delete_cookie(
        key=settings.SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    # Audit AUTH-5: a pending 2FA challenge must not survive logout. It is
    # otherwise usable for its 5-minute TTL to mint a fresh session after
    # the session that requested it was revoked.
    response.delete_cookie(
        key="deadhook_2fa_pending",
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return {"message": "Logged out successfully."}


@router.get("/auth/me", response_model=UserResponse)
async def get_me(user: User = Depends(get_current_user)) -> User:
    """Return the profile of the authenticated user."""
    return user


# --- API Key Management ---

@router.get("/api/keys", response_model=List[ApiKeyResponse])
async def list_api_keys(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[ApiKey]:
    """List all API keys belonging to the authenticated user."""
    result = await db.execute(
        select(ApiKey)
        .where(ApiKey.user_id == user.id, ApiKey.is_active.is_(True))
        .order_by(ApiKey.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


@router.post("/api/keys", response_model=ApiKeyCreatedResponse, status_code=status.HTTP_201_CREATED)
async def create_new_api_key(
    payload: ApiKeyCreate,
    request: Request = None,
    response: Response = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ApiKeyCreatedResponse:
    """Create a new API key.
    
    The raw secret key is returned only once in this response.
    """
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
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"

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
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Revoke an active API key."""
    result = await db.execute(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user.id)
    )
    api_key = result.scalar_one_or_none()
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found.",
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

    return {"message": "API key revoked successfully."}


# --- OAuth 2.0 Social Login (GitHub & Google) ---

@router.get("/auth/oauth/{provider}")
async def oauth_redirect(
    provider: str,
    request: Request,
    redirect: Optional[str] = "/dashboard",
) -> RedirectResponse:
    """Redirect user to the selected OAuth provider consent page."""
    p = provider.lower().strip()
    if p not in ("github", "google"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported OAuth provider: {provider}",
        )

    if not is_oauth_configured(p):
        return RedirectResponse(
            url=f"/login?error={quote(f'{p.capitalize()} OAuth is not configured on this server.')}",
            status_code=status.HTTP_302_FOUND,
        )

    nonce = secrets.token_hex(16)
    safe_redirect = sanitize_redirect_path(redirect)
    state = create_oauth_state(p, redirect_to=safe_redirect, nonce=nonce)
    redirect_uri = f"{settings.BASE_URL.rstrip('/')}/auth/oauth/{p}/callback"
    auth_url = get_oauth_authorization_url(p, state, redirect_uri)
    res = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    res.set_cookie(
        key="deadhook_oauth_nonce",
        value=nonce,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return res


@router.get("/auth/oauth/{provider}/link")
async def oauth_link_redirect(
    provider: str,
    user: User = Depends(get_current_user),
) -> RedirectResponse:
    """Redirect an authenticated user to link an OAuth provider to their account."""
    p = provider.lower().strip()
    if p not in ("github", "google"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported OAuth provider: {provider}",
        )

    if not is_oauth_configured(p):
        return RedirectResponse(
            url=f"/endpoints-ui?error={quote(f'{p.capitalize()} OAuth is not configured on this server.')}#sec-security",
            status_code=status.HTTP_302_FOUND,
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
    res = RedirectResponse(url=auth_url, status_code=status.HTTP_302_FOUND)
    res.set_cookie(
        key="deadhook_oauth_nonce",
        value=nonce,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return res


@router.post("/api/auth/oauth/{provider}/unlink")
async def oauth_unlink_provider(
    provider: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Unlink an OAuth provider from the authenticated user's account."""
    _enforce_csrf(request)
    p = provider.lower().strip()
    if p not in ("github", "google"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported OAuth provider: {provider}",
        )

    user_id = user.id
    bind = db.bind or getattr(db, "_bind", None)
    dialect_name = bind.dialect.name if bind and hasattr(bind, "dialect") else ""
    if dialect_name == "sqlite":
        # Release the read snapshot opened by get_current_user before serializing writes.
        await db.rollback()

    async with (_sqlite_oauth_unlink_lock if dialect_name == "sqlite" else nullcontext()):
        locked_user = (
            await db.execute(
                select(User)
                .where(User.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not locked_user or not locked_user.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )

        oa_res = await db.execute(
            select(OAuthAccount).where(OAuthAccount.user_id == locked_user.id)
        )
        user_links = oa_res.scalars().all()
        target_link = next((link for link in user_links if link.provider == p), None)
        if not target_link:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{p.capitalize()} account is not linked.",
            )

        if not locked_user.hashed_password and len(user_links) <= 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot unlink your only sign-in method. Set a password or link another provider first.",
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
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot unlink your only sign-in method. Set a password or link another provider first.",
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
        return {"message": f"{p.capitalize()} account unlinked."}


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
    """Bind an OAuth identity to the verified signed-in user."""
    def _redirect(query: str) -> RedirectResponse:
        res = RedirectResponse(
            url=f"/endpoints-ui?{query}#sec-security",
            status_code=status.HTTP_302_FOUND,
        )
        res.delete_cookie(key="deadhook_oauth_nonce")
        return res

    if not current_user or current_user.id != link_user_id or not current_user.is_active:
        return _redirect("error=" + quote("Sign in as the target account before linking an OAuth provider."))

    existing_res = await db.execute(
        select(OAuthAccount).where(
            OAuthAccount.provider == provider,
            OAuthAccount.provider_user_id == provider_user_id,
        )
    )
    existing_link = existing_res.scalar_one_or_none()
    if existing_link:
        if existing_link.user_id != current_user.id:
            return _redirect("error=" + quote(f"This {provider.capitalize()} account is already linked to another DeadHook user."))
        return _redirect(f"oauth_linked={provider}")

    same_provider_res = await db.execute(
        select(OAuthAccount).where(
            OAuthAccount.user_id == current_user.id,
            OAuthAccount.provider == provider,
        )
    )
    if same_provider_res.scalar_one_or_none():
        return _redirect("error=" + quote(f"A {provider.capitalize()} account is already linked. Unlink it first."))

    new_link = OAuthAccount(
        user_id=current_user.id,
        provider=provider,
        provider_user_id=provider_user_id,
        provider_email=email,
    )
    db.add(new_link)
    await db.commit()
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
    """Handle callback from the OAuth identity provider."""
    p = provider.lower().strip()
    if p not in ("github", "google"):
        return RedirectResponse(url="/login?error=Unsupported+provider", status_code=status.HTTP_302_FOUND)

    if error:
        logger.warning(f"OAuth provider {p} reported error: {error}")
        return RedirectResponse(
            url="/login?error=Authentication+was+cancelled+or+failed+at+the+provider.",
            status_code=status.HTTP_302_FOUND,
        )

    if not code or not state:
        return RedirectResponse(url="/login?error=Missing+authorization+code+or+state", status_code=status.HTTP_302_FOUND)

    # 1. Verify CSRF state parameter and browser-bound nonce cookie
    state_data = verify_oauth_state(state, p)
    if not state_data:
        return RedirectResponse(url="/login?error=Invalid+or+expired+OAuth+session.+Please+try+again.", status_code=status.HTTP_302_FOUND)

    cookie_nonce = request.cookies.get("deadhook_oauth_nonce")
    expected_nonce = str(state_data.get("nonce") or "")
    if not cookie_nonce or not expected_nonce or not secrets.compare_digest(cookie_nonce, expected_nonce):
        return RedirectResponse(
            url="/login?error=OAuth+session+does+not+match+this+browser.+Please+try+again.",
            status_code=status.HTTP_302_FOUND,
        )

    redirect_target = sanitize_redirect_path(state_data.get("redirect"))
    redirect_uri = f"{settings.BASE_URL.rstrip('/')}/auth/oauth/{p}/callback"

    # 2. Exchange authorization code for user profile
    try:
        if p == "github":
            profile = await exchange_github_code(code, redirect_uri)
        else:
            profile = await exchange_google_code(code, redirect_uri)
    except Exception as exc:
        logger.warning(f"OAuth exchange failed for {p}: {exc}")
        return RedirectResponse(
            url="/login?error=Failed+to+complete+OAuth+authentication.+Please+try+again.",
            status_code=status.HTTP_302_FOUND,
        )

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

    # 3. Locate existing OAuth link
    oa_stmt = (
        select(OAuthAccount)
        .where(OAuthAccount.provider == p, OAuthAccount.provider_user_id == provider_user_id)
        .options(selectinload(OAuthAccount.user))
    )
    oa_res = await db.execute(oa_stmt)
    oa = oa_res.scalar_one_or_none()

    user = None
    reclaimed_unverified_user_id: Optional[str] = None
    if oa:
        user = oa.user
    else:
        # Check if a user with this verified email already exists
        u_stmt = select(User).where(User.email == email)
        u_res = await db.execute(u_stmt)
        existing_user = u_res.scalar_one_or_none()

        if existing_user:
            if existing_user.hashed_password and not existing_user.email_verified:
                # Reclaim an unverified local squatter account when a verified
                # OAuth provider proves ownership of the email address.
                # Leave endpoints intact; clear password, 2FA state, and API keys.
                existing_user.hashed_password = None
                existing_user.is_totp_enabled = False
                existing_user.totp_secret_encrypted = None
                existing_user.backup_codes_encrypted = None
                existing_user.totp_secret_pending_encrypted = None
                existing_user.backup_codes_pending_encrypted = None
                existing_user.totp_last_used_step = None
                existing_user.session_version = (existing_user.session_version or 1) + 1
                existing_user.email_verified = True
                await db.execute(
                    update(ApiKey)
                    .where(ApiKey.user_id == existing_user.id, ApiKey.is_active.is_(True))
                    .values(is_active=False)
                )
                reclaimed_unverified_user_id = existing_user.id
                user = existing_user
            elif existing_user.hashed_password and existing_user.email_verified:
                # Pre-hijack protection: refuse to auto-link an OAuth provider to
                # a verified password-registered account without explicit sign-in.
                return RedirectResponse(
                    url="/login?error=An+account+with+this+email+already+exists.+Sign+in+with+your+password+to+link+this+provider.",
                    status_code=status.HTTP_302_FOUND,
                )
            else:
                existing_user.email_verified = True
                user = existing_user
        else:
            # Create a new user without password (provider asserted verified email)
            user = User(
                email=email,
                email_verified=True,
                hashed_password=None,
                full_name=full_name,
                plan="free",
                subscription_status="active",
                session_version=1,
            )
            db.add(user)
            await db.flush()

        # Link the OAuth account
        new_oa = OAuthAccount(
            user_id=user.id,
            provider=p,
            provider_user_id=provider_user_id,
            provider_email=email,
        )
        db.add(new_oa)
        await db.commit()
        if reclaimed_unverified_user_id:
            await invalidate_email_otps(db, email=user.email, purpose="login")
            await invalidate_email_otps(db, email=user.email, purpose="verify_email")
            await invalidate_email_otps(db, email=user.email, purpose="password_reset")
            await _disconnect_user_sockets(reclaimed_unverified_user_id)

    if not user or not user.is_active:
        return RedirectResponse(url="/login?error=Account+is+inactive", status_code=status.HTTP_302_FOUND)

    # 4. Enforce 2FA if active on the account
    if user.is_totp_enabled:
        pending_token = create_2fa_pending_token(user.id, session_version=user.session_version or 1)
        redir_res = RedirectResponse(url="/auth/2fa", status_code=status.HTTP_302_FOUND)
        redir_res.delete_cookie(key="deadhook_oauth_nonce")
        redir_res.set_cookie(
            key="deadhook_2fa_pending",
            value=pending_token,
            max_age=300,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )
        return redir_res

    # 5. Issue authenticated session cookie and redirect
    token = create_session_token(user.id, session_version=user.session_version)
    redir_res = RedirectResponse(url=redirect_target, status_code=status.HTTP_302_FOUND)
    redir_res.delete_cookie(key="deadhook_oauth_nonce")
    redir_res.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_EXPIRY_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return redir_res
