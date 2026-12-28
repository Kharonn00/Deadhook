"""Authentication helpers for passwords, sessions, API keys, TOTP, and email OTPs.

All signed tokens use subkeys that `_derive_auth_key` computes from `SECRET_KEY`.
Each purpose has its own subkey, so a token for one purpose never verifies for
another purpose.
"""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import secrets
import struct
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, List
from urllib.parse import quote, urlparse

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import ApiKey, User, EmailOtp, utcnow
from app.services.i18n import LocalizedHTTPException

logger = logging.getLogger(__name__)


def extract_host_name(host: Optional[str]) -> Optional[str]:
    """Extract and normalize the hostname or IP address from a host value.

    Supports domains, IPv4, bracketed IPv6 literals ([::1], [::1]:8001), and bare
    IPv6 addresses (for example from `urlparse().hostname`).

    Args:
        host: A Host header value or an allowlist entry.

    Returns:
        The normalized host name, or None when the input is malformed.
    """
    if not host:
        return None
    h = host.strip().lower()
    if not h or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "/?@#" for ch in h
    ):
        return None

    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return None
        addr = h[1:end]
        rest = h[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port_str = rest[1:]
            if not (port_str.isascii() and port_str.isdigit()):
                return None
            try:
                port_num = int(port_str)
            except ValueError:
                return None
            if not (1 <= port_num <= 65535):
                return None
        try:
            return ipaddress.IPv6Address(addr).compressed
        except ValueError:
            return None

    if h.count(":") > 1:
        try:
            return ipaddress.IPv6Address(h).compressed
        except ValueError:
            return None

    if ":" in h:
        name, port_str = h.rsplit(":", 1)
        if not name or not (port_str.isascii() and port_str.isdigit()):
            return None
        try:
            port_num = int(port_str)
        except ValueError:
            return None
        if not (1 <= port_num <= 65535):
            return None
        h = name

    return h or None


@lru_cache(maxsize=16)
def _compile_allowed_hosts(
    base_url: str,
    allowed_hosts: Tuple[str, ...],
    debug: bool,
) -> Tuple[Optional[str], bool, frozenset[str], Tuple[str, ...]]:
    """Pre-parse host allowlist patterns for fast per-request Host validation."""
    base_host = extract_host_name(urlparse(base_url).hostname)
    is_wildcard = "*" in allowed_hosts
    exact: set[str] = set()
    wildcards: list[str] = []
    for pattern in allowed_hosts:
        pat_raw = pattern.strip().lower()
        if not pat_raw or pat_raw == "*":
            continue
        if pat_raw.startswith("*."):
            wildcards.append(pat_raw[1:])
            continue
        pat_clean = extract_host_name(pat_raw)
        if pat_clean:
            exact.add(pat_clean)
    if debug:
        exact.update(("localhost", "127.0.0.1", "::1", "testserver", "test"))
    return base_host, is_wildcard, frozenset(exact), tuple(wildcards)


def is_allowed_host(host: Optional[str]) -> bool:
    """Verify that a Host header value matches an allowed domain.

    Args:
        host: The Host header value from the request.

    Returns:
        True when the host matches `BASE_URL`, `ALLOWED_HOSTS`, or a debug host.
    """
    host_clean = extract_host_name(host)
    if not host_clean:
        return False

    allowed = getattr(settings, "ALLOWED_HOSTS", None)
    if allowed is None:
        allowed = ["*"]
    if isinstance(allowed, str):
        allowed_tuple = tuple(item.strip() for item in allowed.split(",") if item.strip())
    else:
        allowed_tuple = tuple(str(item).strip() for item in allowed if str(item).strip())

    base_host, is_wildcard, exact, wildcards = _compile_allowed_hosts(
        settings.BASE_URL,
        allowed_tuple,
        bool(settings.DEBUG),
    )
    if base_host and host_clean == base_host:
        return True
    if is_wildcard:
        return True
    if host_clean in exact:
        return True
    for suffix in wildcards:
        if host_clean.endswith(suffix) and len(host_clean) > len(suffix):
            return True
    return False


def hash_password(password: str) -> str:
    """Hash a plaintext password with scrypt and a random 16-byte salt.

    Args:
        password: The plaintext password.

    Returns:
        A string in the format `scrypt$<salt hex>$<key hex>`.
    """
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        maxmem=0,
        dklen=64,
    )
    return f"scrypt${salt.hex()}${key.hex()}"


def verify_password(password: str, hashed_value: str) -> bool:
    """Verify a plaintext password against an scrypt hash string.

    Args:
        password: The plaintext password.
        hashed_value: The stored hash from `hash_password`.

    Returns:
        True when the password matches. False when it differs or the hash is malformed.
    """
    try:
        algorithm, salt_hex, key_hex = hashed_value.split("$")
        if algorithm != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected_key = bytes.fromhex(key_hex)
        computed_key = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=16384,
            r=8,
            p=1,
            maxmem=0,
            dklen=64,
        )
        # Use a constant-time compare so timing does not reveal matching bytes.
        return secrets.compare_digest(computed_key, expected_key)
    except Exception:
        return False


_SCRYPT_EXECUTOR: Optional[ThreadPoolExecutor] = None
_SCRYPT_SEM_BY_LOOP: dict[int, asyncio.Semaphore] = {}


def _get_scrypt_executor() -> ThreadPoolExecutor:
    """Return a bounded 2-worker executor for CPU/memory-heavy scrypt calls."""
    global _SCRYPT_EXECUTOR
    if _SCRYPT_EXECUTOR is None:
        _SCRYPT_EXECUTOR = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="dh-scrypt",
        )
    return _SCRYPT_EXECUTOR


def _get_scrypt_semaphore() -> asyncio.Semaphore:
    """Bound queued scrypt operations per running event loop to cap RAM."""
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    sem = _SCRYPT_SEM_BY_LOOP.get(loop_id)
    if sem is None:
        if len(_SCRYPT_SEM_BY_LOOP) > 16:
            _SCRYPT_SEM_BY_LOOP.clear()
        sem = asyncio.Semaphore(4)
        _SCRYPT_SEM_BY_LOOP[loop_id] = sem
    return sem


def shutdown_scrypt_executor() -> None:
    """Shut down the dedicated scrypt threadpool during application teardown."""
    global _SCRYPT_EXECUTOR
    if _SCRYPT_EXECUTOR is not None:
        _SCRYPT_EXECUTOR.shutdown(wait=False, cancel_futures=True)
        _SCRYPT_EXECUTOR = None
    _SCRYPT_SEM_BY_LOOP.clear()


async def hash_password_async(password: str) -> str:
    """Offload scrypt password hashing to the bounded scrypt threadpool."""
    loop = asyncio.get_running_loop()
    sem = _get_scrypt_semaphore()
    async with sem:
        return await loop.run_in_executor(_get_scrypt_executor(), hash_password, password)


async def verify_password_async(
    password: str,
    hashed_value: str,
    verify_fn=None,
) -> bool:
    """Offload scrypt password verification to the bounded scrypt threadpool."""
    fn = verify_fn or verify_password
    loop = asyncio.get_running_loop()
    sem = _get_scrypt_semaphore()
    async with sem:
        return await loop.run_in_executor(
            _get_scrypt_executor(), fn, password, hashed_value
        )


def _derive_auth_key(purpose: str) -> bytes:
    """Compute a domain-separated subkey from `SECRET_KEY`.

    Each purpose gets a different key. A token for one purpose cannot verify
    for another purpose.

    Args:
        purpose: A short label such as `session` or `otp_pepper`.

    Returns:
        A 32-byte HMAC-SHA256 digest.
    """
    return hmac.new(
        key=settings.SECRET_KEY.encode("utf-8"),
        msg=f"deadhook:auth:{purpose}".encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()


def create_session_token(
    user_id: str,
    expiry_seconds: Optional[int] = None,
    session_version: int = 1,
    idle_seconds: Optional[int] = None,
    remember_me: bool = False,
    issued_at: Optional[int] = None,
    absolute_exp: Optional[int] = None,
    jti: Optional[str] = None,
) -> str:
    """Create a signed HMAC-SHA256 session token with absolute and idle bounds.

    Args:
        user_id: The user ID to store in the `sub` claim.
        expiry_seconds: Maximum token lifetime. Defaults to `SESSION_EXPIRY_SECONDS`.
        session_version: The user session version. A mismatch revokes the token.
        idle_seconds: Inactivity timeout. Defaults to `SESSION_IDLE_TIMEOUT_SECONDS`.
        remember_me: Whether the browser should persist the cookie across restarts.
        issued_at: Original login epoch timestamp preserved across sliding refreshes.
        absolute_exp: Hard expiry timestamp preserved across sliding refreshes.
        jti: Optional session identifier preserved across sliding refreshes.

    Returns:
        A string in the format `<base64url payload>.<hex signature>`.
    """
    now = int(time.time())
    if expiry_seconds is None:
        expiry_seconds = settings.SESSION_EXPIRY_SECONDS
    if idle_seconds is None:
        idle_seconds = settings.SESSION_IDLE_TIMEOUT_SECONDS

    iat = int(issued_at if issued_at is not None else now)
    exp = int(absolute_exp if absolute_exp is not None else (now + expiry_seconds))
    idle_exp = min(exp, now + max(1, int(idle_seconds)))

    payload = {
        "type": "session",
        "sub": user_id,
        "iat": iat,
        "exp": exp,
        "idle": idle_exp,
        "ver": session_version,
        "rem": bool(remember_me),
        "jti": jti or secrets.token_hex(16),
    }
    payload_raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_raw).decode("utf-8").rstrip("=")

    signature = hmac.new(
        key=_derive_auth_key("session"),
        msg=payload_b64.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()

    return f"{payload_b64}.{signature}"


def verify_session_token(token: str) -> Optional[dict]:
    """Verify an HMAC session token and check both absolute and idle deadlines.

    Args:
        token: The token string from the session cookie.

    Returns:
        The payload dictionary, or None when invalid, revoked, or expired.
    """
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, signature = parts

        expected_sig = hmac.new(
            key=_derive_auth_key("session"),
            msg=payload_b64.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()

        # Reject a signature that does not match the domain-separated key.
        # A fallback to the raw key would let a leaked SECRET_KEY forge sessions.
        # The compare is constant-time.
        if not secrets.compare_digest(signature, expected_sig):
            return None

        padding = "=" * (-len(payload_b64) % 4)
        payload_json = base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8")
        payload = json.loads(payload_json)

        # Reject tokens of other types, for example `2fa_pending`.
        token_type = payload.get("type", "session")
        if token_type != "session":
            return None

        if not isinstance(payload.get("ver"), int):
            return None

        now = int(time.time())
        if payload.get("exp", 0) < now:
            return None

        idle_exp = payload.get("idle")
        if not isinstance(idle_exp, int) or idle_exp < now:
            return None

        return payload
    except Exception:
        return None


def set_session_cookie(
    response: Response,
    token: str,
    *,
    remember_me: bool = False,
    max_age_seconds: Optional[int] = None,
) -> None:
    """Attach the session cookie to a response with hardened security flags.

    Browser-session cookies omit `max_age` when `remember_me` is False so the
    browser removes them when closed.
    """
    cookie_kwargs: dict = {
        "key": settings.session_cookie_name,
        "value": token,
        "path": "/",
        "httponly": True,
        "samesite": "lax",
        "secure": settings.cookie_secure,
    }
    if remember_me:
        cookie_kwargs["max_age"] = (
            max_age_seconds
            if max_age_seconds is not None
            else settings.SESSION_EXPIRY_SECONDS
        )
    response.set_cookie(**cookie_kwargs)

    # Clear any legacy unprefixed cookie when `__Host-` is enforced.
    if settings.session_cookie_name != settings.SESSION_COOKIE_NAME:
        response.delete_cookie(
            key=settings.SESSION_COOKIE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )


TWO_FA_PENDING_COOKIE_BASE_NAME = "deadhook_2fa_pending"
OAUTH_NONCE_COOKIE_BASE_NAME = "deadhook_oauth_nonce"


def get_2fa_pending_cookie_name() -> str:
    """Return the active 2FA pending cookie name (`__Host-` prefixed when Secure)."""
    if settings.cookie_secure:
        return f"__Host-{TWO_FA_PENDING_COOKIE_BASE_NAME}"
    return TWO_FA_PENDING_COOKIE_BASE_NAME


def get_oauth_nonce_cookie_name() -> str:
    """Return the active OAuth nonce cookie name (`__Host-` prefixed when Secure)."""
    if settings.cookie_secure:
        return f"__Host-{OAUTH_NONCE_COOKIE_BASE_NAME}"
    return OAUTH_NONCE_COOKIE_BASE_NAME


def set_2fa_pending_cookie(
    response: Response,
    token: str,
    *,
    max_age: int = 300,
) -> None:
    """Set the 2FA pending challenge cookie with `__Host-` prefix when Secure."""
    cookie_name = get_2fa_pending_cookie_name()
    response.set_cookie(
        key=cookie_name,
        value=token,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    if cookie_name != TWO_FA_PENDING_COOKIE_BASE_NAME:
        response.delete_cookie(
            key=TWO_FA_PENDING_COOKIE_BASE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )


def delete_2fa_pending_cookie(response: Response) -> None:
    """Delete the active (and any legacy unprefixed) 2FA pending challenge cookie."""
    names = [get_2fa_pending_cookie_name()]
    if TWO_FA_PENDING_COOKIE_BASE_NAME not in names:
        names.append(TWO_FA_PENDING_COOKIE_BASE_NAME)
    for cookie_name in names:
        response.delete_cookie(
            key=cookie_name,
            path="/",
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )


def set_oauth_nonce_cookie(
    response: Response,
    nonce: str,
    *,
    max_age: int = 600,
) -> None:
    """Set the OAuth state-binding nonce cookie with `__Host-` prefix when Secure."""
    cookie_name = get_oauth_nonce_cookie_name()
    response.set_cookie(
        key=cookie_name,
        value=nonce,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    if cookie_name != OAUTH_NONCE_COOKIE_BASE_NAME:
        response.delete_cookie(
            key=OAUTH_NONCE_COOKIE_BASE_NAME,
            path="/",
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )


def delete_oauth_nonce_cookie(response: Response) -> None:
    """Delete the active (and any legacy unprefixed) OAuth nonce cookie."""
    names = [get_oauth_nonce_cookie_name()]
    if OAUTH_NONCE_COOKIE_BASE_NAME not in names:
        names.append(OAUTH_NONCE_COOKIE_BASE_NAME)
    for cookie_name in names:
        response.delete_cookie(
            key=cookie_name,
            path="/",
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )


def clear_auth_cookies(
    response: Response,
    *,
    include_oauth_nonce: bool = False,
) -> None:
    """Delete active session and auth challenge cookies from a response."""
    names = [settings.session_cookie_name]
    if settings.SESSION_COOKIE_NAME not in names:
        names.append(settings.SESSION_COOKIE_NAME)
    pending_name = get_2fa_pending_cookie_name()
    if pending_name not in names:
        names.append(pending_name)
    if TWO_FA_PENDING_COOKIE_BASE_NAME not in names:
        names.append(TWO_FA_PENDING_COOKIE_BASE_NAME)
    if include_oauth_nonce:
        oauth_name = get_oauth_nonce_cookie_name()
        if oauth_name not in names:
            names.append(oauth_name)
        if OAUTH_NONCE_COOKIE_BASE_NAME not in names:
            names.append(OAUTH_NONCE_COOKIE_BASE_NAME)
    for cookie_name in names:
        response.delete_cookie(
            key=cookie_name,
            path="/",
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )


def generate_api_key() -> Tuple[str, str, str]:
    """Create an API key, its SHA-256 hash, and a display prefix.

    Returns:
        A tuple of (secret key, key hash, key prefix).
    """
    raw_token = secrets.token_urlsafe(32)
    secret_key = f"dh_live_{raw_token}"
    key_hash = hash_api_key(secret_key)
    key_prefix = f"{secret_key[:12]}..."
    return secret_key, key_hash, key_prefix


def hash_api_key(secret_key: str) -> str:
    """Compute the SHA-256 hash of a raw API key.

    Args:
        secret_key: The raw API key. Surrounding whitespace is removed.

    Returns:
        The hex digest.
    """
    return hashlib.sha256(secret_key.strip().encode("utf-8")).hexdigest()


def _origin_port_matches(parsed_origin, host_header: str) -> bool:
    """Return True when the Origin and the Host header agree on the port.

    Cookies are shared across ports of one hostname, so a page on another
    port of the same host is a different origin. A missing port on either
    side uses the origin scheme's default port, because TLS can end at a
    reverse proxy that forwards plain HTTP.
    """
    if parsed_origin.username or parsed_origin.password:
        return False
    if parsed_origin.path not in ("", "/"):
        return False
    try:
        host_port = urlparse(f"//{host_header}").port
    except ValueError:
        return False
    default_port = 443 if parsed_origin.scheme == "https" else 80
    origin_port = parsed_origin.port if parsed_origin.port is not None else default_port
    if host_port is None:
        host_port = default_port
    return origin_port == host_port


def validate_csrf_request(request: Request) -> bool:
    """Verify CSRF protection with the X-Requested-With header or the Origin.

    Args:
        request: The incoming request.

    Returns:
        True when the header is present or the Origin matches this server.
    """
    x_requested_with = request.headers.get("x-requested-with", "").lower()
    if x_requested_with == "xmlhttprequest":
        return True

    origin = request.headers.get("origin")
    if origin:
        origin_clean = origin.rstrip("/").lower()
        parsed = urlparse(origin_clean)
        if parsed.scheme not in ("http", "https"):
            return False
        if (settings.cookie_secure or not settings.DEBUG) and parsed.scheme != "https":
            return False

        base_clean = settings.BASE_URL.rstrip("/").lower()
        if origin_clean == base_clean:
            return True
        host_header = request.headers.get("host")
        if host_header:
            req_host = extract_host_name(host_header)
            if req_host and is_allowed_host(host_header):
                origin_host = extract_host_name(parsed.hostname)
                if (
                    origin_host
                    and origin_host == req_host
                    and _origin_port_matches(parsed, host_header)
                ):
                    return True
        if settings.DEBUG and parsed.hostname in (
            "localhost",
            "127.0.0.1",
            "::1",
            "testserver",
            "test",
        ):
            return True

    return False


async def get_optional_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Optional[User]:
    """Read the authenticated user from a session cookie or an API key.

    An API key header takes precedence over a session cookie. This way CLI
    callers do not fail the CSRF check.

    Args:
        request: The incoming request.
        db: The database session.

    Returns:
        The active user, or None when the request is not authenticated.

    Raises:
        HTTPException: 403 when a cookie-authenticated write fails the CSRF check.
    """
    session_cookie = request.cookies.get(settings.session_cookie_name)
    has_api_key = bool(
        request.headers.get("x-api-key")
        or (request.headers.get("authorization") or "").lower().startswith("bearer ")
    )

    if session_cookie and not has_api_key:
        payload = verify_session_token(session_cookie)
        if payload:
            user_id = payload.get("sub")
            token_ver = payload.get("ver")
            if token_ver is not None and user_id:
                result = await db.execute(
                    select(User).where(
                        User.id == user_id,
                        User.is_active.is_(True),
                        User.session_version == token_ver,
                    )
                )
                user = result.scalar_one_or_none()
                if user:
                    # Cookies travel with cross-site requests automatically.
                    # Verify CSRF protection on every state-changing method.
                    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                        if not validate_csrf_request(request):
                            raise LocalizedHTTPException(
                                status_code=status.HTTP_403_FORBIDDEN,
                                error_code="errors.auth.csrf_cookie_required",
                            )
                    request.state.session_payload = payload
                    request.state.session_user_id = user.id
                    return user

    api_key_header = request.headers.get("x-api-key")
    auth_header = request.headers.get("authorization")

    secret_key: Optional[str] = None
    if api_key_header:
        secret_key = api_key_header
    elif auth_header and auth_header.lower().startswith("bearer "):
        secret_key = auth_header[7:].strip()

    if secret_key:
        key_hash = hash_api_key(secret_key)
        result = await db.execute(
            select(ApiKey, User)
            .join(User, ApiKey.user_id == User.id)
            .where(
                ApiKey.key_hash == key_hash,
                ApiKey.is_active.is_(True),
                User.is_active.is_(True),
            )
        )
        row = result.first()
        if row:
            api_key, user = row
            # Update `last_used_at` at most once per 60 seconds.
            # This reduces database write-lock contention.
            now = datetime.now(timezone.utc)
            last_used = api_key.last_used_at
            if not last_used or (
                now
                - (last_used if last_used.tzinfo else last_used.replace(tzinfo=timezone.utc))
            ).total_seconds() >= 60.0:
                await db.execute(
                    update(ApiKey)
                    .where(ApiKey.id == api_key.id)
                    .values(last_used_at=now)
                )
                await db.commit()
            return user

    return None


async def get_current_user(
    user: Optional[User] = Depends(get_optional_user),
) -> User:
    """Require an authenticated user as a FastAPI dependency.

    Args:
        user: The user from `get_optional_user`.

    Returns:
        The authenticated user.

    Raises:
        HTTPException: 401 when the request is not authenticated.
    """
    if user is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_code="errors.auth.auth_required_credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def require_cookie_session(
    request: Request,
    user: User = Depends(get_current_user),
) -> User:
    """Require an interactive cookie session, rejecting API-key callers with 403."""
    if getattr(request.state, "session_user_id", None) != user.id:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            error_code="errors.auth.auth_required",
        )
    return user


# --- Two-Factor Authentication (RFC 6238 TOTP) and Recovery Codes ---


def create_2fa_pending_token(
    user_id: str,
    session_version: int,
    expiry_seconds: int = 300,
    remember_me: bool = False,
) -> str:
    """Create a short-lived HMAC token for the intermediate 2FA challenge.

    The token contains the session version. When the account sessions are
    revoked (logout, 2FA enable or disable), the pending challenge fails.

    Args:
        user_id: The user ID to store in the `sub` claim.
        session_version: The user session version.
        expiry_seconds: Token lifetime in seconds.
        remember_me: Whether the resulting session should persist after 2FA.

    Returns:
        A string in the format `<base64url payload>.<hex signature>`.
    """
    payload = {
        "sub": user_id,
        "type": "2fa_pending",
        "sv": int(session_version or 1),
        "rem": bool(remember_me),
        "exp": int(time.time()) + expiry_seconds,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")
    sig = hmac.new(
        key=_derive_auth_key("2fa_pending"),
        msg=b64.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()
    return f"{b64}.{sig}"


def verify_2fa_pending_payload(token: str) -> Optional[dict]:
    """Verify a 2FA challenge token and return its decoded payload dictionary."""
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        b64, sig = parts
        expected_sig = hmac.new(
            key=_derive_auth_key("2fa_pending"),
            msg=b64.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()
        # Reject a signature from any other key. Compare in constant time.
        if not secrets.compare_digest(sig, expected_sig):
            return None
        padding = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + padding).decode("utf-8"))
        if data.get("type") != "2fa_pending":
            return None
        if data.get("exp", 0) < int(time.time()):
            return None
        sv = data.get("sv")
        if sv is None:
            # A token without the version binding cannot be revoked. Reject it.
            return None
        return data
    except Exception:
        return None


def verify_2fa_pending_token(token: str) -> Optional[tuple[str, int]]:
    """Verify a 2FA challenge token.

    Tokens without a session version are rejected. Their 5-minute lifetime
    makes this safe.

    Args:
        token: The token from `create_2fa_pending_token`.

    Returns:
        A tuple of (user ID, session version), or None when the token is
        invalid, expired, or has no session version.
    """
    data = verify_2fa_pending_payload(token)
    if not data:
        return None
    return data.get("sub"), int(data["sv"])


def generate_totp_secret() -> str:
    """Create a random 160-bit (20-byte) base32 TOTP secret without padding."""
    raw_bytes = secrets.token_bytes(20)
    return base64.b32encode(raw_bytes).decode("utf-8").rstrip("=")


def get_totp_uri(secret: str, email: str, issuer: str = "DeadHook") -> str:
    """Create an otpauth:// URI for authenticator applications.

    Args:
        secret: The base32 TOTP secret.
        email: The account email shown in the authenticator.
        issuer: The service name shown in the authenticator.

    Returns:
        The otpauth URI string.
    """
    encoded_issuer = quote(issuer)
    encoded_email = quote(email)
    return (
        f"otpauth://totp/{encoded_issuer}:{encoded_email}"
        f"?secret={secret}&issuer={encoded_issuer}"
        "&algorithm=SHA1&digits=6&period=30"
    )


def generate_totp_code(secret: str, time_step: Optional[int] = None) -> str:
    """Compute the RFC 6238 6-digit TOTP code for a time step.

    Args:
        secret: The base32 TOTP secret. Missing padding is added.
        time_step: The 30-second step number. Defaults to the current step.

    Returns:
        The zero-padded 6-digit code.
    """
    if time_step is None:
        time_step = int(time.time() // 30)

    padded_secret = secret.upper()
    padding_needed = (-len(padded_secret)) % 8
    if padding_needed:
        padded_secret += "=" * padding_needed

    key = base64.b32decode(padded_secret, casefold=True)
    counter_bytes = struct.pack(">Q", time_step)
    mac = hmac.new(key, counter_bytes, hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    truncated = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    code = truncated % 1_000_000
    return f"{code:06d}"


def verify_totp_code(
    secret: str,
    code: str,
    drift: int = 1,
    last_used_step: Optional[int] = None,
) -> Tuple[bool, Optional[int]]:
    """Verify a 6-digit TOTP code with clock drift and replay rejection.

    Args:
        secret: The base32 TOTP secret.
        code: The code that the user entered.
        drift: The number of 30-second steps to accept before and after now.
        last_used_step: The last accepted step. The function rejects this step
            and all earlier steps.

    Returns:
        A tuple of (is valid, matched step). The step is None when invalid.
    """
    code_clean = code.strip()
    if len(code_clean) != 6 or not (code_clean.isascii() and code_clean.isdigit()):
        return False, None

    current_step = int(time.time() // 30)
    for offset in range(-drift, drift + 1):
        step = current_step + offset
        # Replay rejection: a step that is not newer than the last used step
        # means that the code was already accepted.
        if last_used_step is not None and step <= last_used_step:
            continue
        expected = generate_totp_code(secret, step)
        if secrets.compare_digest(expected, code_clean):
            return True, step
    return False, None


def _peppered_hash(secret_value: str) -> str:
    """Compute a keyed HMAC-SHA256 hash for OTPs and backup codes.

    The key prevents offline brute force of a database dump. The function
    uses a domain-separated subkey, not the raw `SECRET_KEY`, because the
    raw key also signs session tokens.

    Args:
        secret_value: The code or token to hash. Surrounding whitespace is removed.

    Returns:
        The hex digest.
    """
    return hmac.new(
        _derive_auth_key("otp_pepper"),
        secret_value.strip().encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def generate_backup_codes(count: int = 8) -> Tuple[List[str], List[str]]:
    """Create recovery codes (40-bit entropy) and their keyed hashes.

    Args:
        count: The number of codes to create.

    Returns:
        A tuple of (plaintext codes, hashed codes).
    """
    plaintext_codes = []
    hashed_codes = []
    for _ in range(count):
        raw = secrets.token_hex(5)
        formatted = f"{raw[:5]}-{raw[5:]}"
        plaintext_codes.append(formatted)
        h = _peppered_hash(raw.lower())
        hashed_codes.append(h)
    return plaintext_codes, hashed_codes


def verify_and_consume_backup_code(user: User, code: str) -> bool:
    """Verify a backup code in constant time and delete it when valid.

    Args:
        user: The user that owns the backup codes.
        code: The code that the user entered. Dashes are ignored.

    Returns:
        True when the code matched and was deleted from the user.
    """
    cleaned = code.replace("-", "").strip().lower()
    code_hash = _peppered_hash(cleaned)

    existing_hashes = list(user.backup_codes)
    matched_idx: Optional[int] = None
    # Compare against every hash without early exit to keep timing constant.
    for idx, stored_hash in enumerate(existing_hashes):
        if secrets.compare_digest(stored_hash, code_hash):
            matched_idx = idx
    if matched_idx is not None:
        existing_hashes.pop(matched_idx)
        user.set_backup_codes(existing_hashes)
        return True
    return False


# --- Passwordless Email One-Time PIN (OTP) ---


def generate_email_otp() -> str:
    """Create a random 6-digit numeric PIN."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp_code(code: str) -> str:
    """Compute the keyed HMAC-SHA256 hash of a numeric PIN."""
    return _peppered_hash(code)


async def create_email_otp(
    session: AsyncSession,
    email: str,
    user_id: Optional[str] = None,
    purpose: str = "login",
    ttl_minutes: int = 5,
) -> str:
    """Create and store a 6-digit email OTP.

    The function marks all earlier unused codes for the same email and purpose
    as used. The database stores only the hash.

    Args:
        session: The database session.
        email: The recipient email address.
        user_id: The owner user ID, if known.
        purpose: The OTP purpose, for example `login`.
        ttl_minutes: The code lifetime in minutes.

    Returns:
        The plaintext code. The caller must send it to the user.
    """
    await session.execute(
        update(EmailOtp)
        .where(
            EmailOtp.email == email,
            EmailOtp.purpose == purpose,
            EmailOtp.is_used.is_(False),
        )
        .values(is_used=True)
    )

    code = generate_email_otp()
    code_hash = hash_otp_code(code)
    expires_at = utcnow() + timedelta(minutes=ttl_minutes)

    otp_record = EmailOtp(
        user_id=user_id,
        email=email,
        code_hash=code_hash,
        attempts_count=0,
        max_attempts=3,
        purpose=purpose,
        expires_at=expires_at,
        is_used=False,
    )
    session.add(otp_record)
    await session.commit()

    # Never log the plaintext code. Log only the ID and a masked address.
    masked_email = (
        (email[:2] + "***@" + email.split("@", 1)[-1]) if "@" in email else "***"
    )
    logger.info(
        f"[EMAIL OTP] Issued otp_id={otp_record.id} for {masked_email} "
        f"(purpose={purpose}, ttl={ttl_minutes}m)"
    )
    return code


async def verify_email_otp(
    session: AsyncSession,
    email: str,
    code: str,
    purpose: str = "login",
) -> Tuple[bool, Optional[User], str]:
    """Verify an email OTP against the attempt limit and expiry.

    Every failure returns the same error text. This prevents account enumeration.

    Args:
        session: The database session.
        email: The email address that received the code.
        code: The code that the user entered.
        purpose: The OTP purpose, for example `login`.

    Returns:
        A tuple of (is valid, user, message). The user is None on failure.
    """
    uniform_error = "Invalid or expired verification code."
    input_hash = hash_otp_code(code)

    query = (
        select(EmailOtp)
        .where(
            EmailOtp.email == email,
            EmailOtp.purpose == purpose,
            EmailOtp.is_used.is_(False),
        )
        .order_by(EmailOtp.created_at.desc())
    )
    res = await session.execute(query)
    otp_record = res.scalars().first()

    if not otp_record:
        # Run a dummy compare so response timing does not reveal a missing record.
        secrets.compare_digest(input_hash, _peppered_hash("000000"))
        return False, None, uniform_error

    if otp_record.attempts_count >= otp_record.max_attempts:
        return False, None, uniform_error

    expires_at = otp_record.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if utcnow() > expires_at:
        otp_record.is_used = True
        await session.commit()
        return False, None, uniform_error

    # Increment the attempt counter in SQL. Concurrent guesses cannot exceed
    # the attempt limit, because the WHERE clause rechecks it.
    atomic_stmt = (
        update(EmailOtp)
        .where(
            EmailOtp.id == otp_record.id,
            EmailOtp.attempts_count < otp_record.max_attempts,
            EmailOtp.is_used.is_(False),
        )
        .values(attempts_count=EmailOtp.attempts_count + 1)
    )
    upd_res = await session.execute(atomic_stmt)
    if upd_res.rowcount == 0:
        return False, None, uniform_error

    await session.commit()
    await session.refresh(otp_record)

    if secrets.compare_digest(otp_record.code_hash, input_hash):
        # Atomic claim: only one concurrent request can set `is_used` to true.
        # The other request gets rowcount 0 and fails.
        claim_res = await session.execute(
            update(EmailOtp)
            .where(
                EmailOtp.id == otp_record.id,
                EmailOtp.is_used.is_(False),
            )
            .values(is_used=True)
        )
        if claim_res.rowcount != 1:
            await session.rollback()
            return False, None, uniform_error

        user = None
        if otp_record.user_id:
            user = await session.get(User, otp_record.user_id)
        else:
            u_query = select(User).where(User.email == email)
            u_res = await session.execute(u_query)
            user = u_res.scalar_one_or_none()

        if not user or not user.is_active:
            await session.commit()
            return False, None, uniform_error

        was_unverified = not user.email_verified
        purged_endpoints: list[tuple[str, Optional[str], Optional[str]]] = []
        purged_dst_ids: list[str] = []
        if was_unverified:
            from app.models import ApiKey, OAuthAccount
            from sqlalchemy import delete

            user.hashed_password = None
            user.is_totp_enabled = False
            user.totp_secret_encrypted = None
            user.backup_codes_encrypted = None
            user.totp_secret_pending_encrypted = None
            user.backup_codes_pending_encrypted = None
            user.totp_last_used_step = None
            user.session_version = (user.session_version or 1) + 1
            user.email_verified = True
            # Sever any Stripe binding the squatter created so the real
            # owner does not inherit the squatter's customer or subscription.
            user.stripe_customer_id = None
            user.stripe_subscription_id = None
            user.plan = "free"
            user.subscription_status = "active"
            user.full_name = None
            await session.execute(
                update(ApiKey)
                .where(ApiKey.user_id == user.id, ApiKey.is_active.is_(True))
                .values(is_active=False)
            )
            await session.execute(
                delete(OAuthAccount).where(OAuthAccount.user_id == user.id)
            )
            purged_endpoints, purged_dst_ids = await purge_user_endpoints(
                session, user.id
            )
            setattr(user, "_reclaimed_from_unverified", True)

        await session.commit()
        if was_unverified:
            await cleanup_deleted_endpoint_runtime_state(
                user.id, purged_endpoints, purged_dst_ids
            )
        return True, user, "Success"
    else:
        if otp_record.attempts_count >= otp_record.max_attempts:
            otp_record.is_used = True
        await session.commit()
        return False, None, uniform_error


async def invalidate_email_otps(
    session: AsyncSession,
    *,
    email: str,
    purpose: str,
) -> None:
    """Mark unused OTP or action-token rows for an email and purpose as used.

    Args:
        session: The database session.
        email: The email address of the rows.
        purpose: The OTP or action-token purpose.
    """
    await session.execute(
        update(EmailOtp)
        .where(
            EmailOtp.email == email,
            EmailOtp.purpose == purpose,
            EmailOtp.is_used.is_(False),
        )
        .values(is_used=True)
    )
    await session.commit()


async def create_email_action_token(
    session: AsyncSession,
    *,
    user_id: str,
    email: str,
    purpose: str,
    ttl_minutes: int,
) -> str:
    """Create a high-entropy single-use token and store its hash in email_otps.

    The function marks earlier unused tokens for the same email and purpose
    as used.

    Args:
        session: The database session.
        user_id: The owner user ID.
        email: The recipient email address.
        purpose: The action-token purpose.
        ttl_minutes: The token lifetime in minutes.

    Returns:
        The raw token. The caller must send it to the user.
    """
    await session.execute(
        update(EmailOtp)
        .where(
            EmailOtp.email == email,
            EmailOtp.purpose == purpose,
            EmailOtp.is_used.is_(False),
        )
        .values(is_used=True)
    )

    raw_token = secrets.token_urlsafe(32)
    token_hash = _peppered_hash(raw_token)
    expires_at = utcnow() + timedelta(minutes=ttl_minutes)

    record = EmailOtp(
        user_id=user_id,
        email=email,
        code_hash=token_hash,
        attempts_count=0,
        max_attempts=1,
        purpose=purpose,
        expires_at=expires_at,
        is_used=False,
    )
    session.add(record)
    await session.commit()

    masked_email = (
        (email[:2] + "***@" + email.split("@", 1)[-1]) if "@" in email else "***"
    )
    logger.info(
        "[EMAIL TOKEN] Issued otp_id=%s for %s (purpose=%s, ttl=%sm)",
        record.id,
        masked_email,
        purpose,
        ttl_minutes,
    )
    return raw_token


async def consume_email_action_token(
    session: AsyncSession,
    *,
    token: str,
    purpose: str,
) -> Optional[User]:
    """Claim a single-use action token atomically and return its active user.

    Args:
        session: The database session.
        token: The raw token from the email link.
        purpose: The action-token purpose.

    Returns:
        The active user, or None when the token is invalid, used, or expired.
    """
    cleaned = token.strip()
    if not cleaned or len(cleaned) > 256:
        return None

    token_hash = _peppered_hash(cleaned)
    query = (
        select(EmailOtp)
        .where(
            EmailOtp.code_hash == token_hash,
            EmailOtp.purpose == purpose,
            EmailOtp.is_used.is_(False),
        )
        .order_by(EmailOtp.created_at.desc())
    )
    res = await session.execute(query)
    record = res.scalars().first()
    if not record:
        return None

    expires_at = record.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if utcnow() > expires_at:
        record.is_used = True
        await session.commit()
        return None

    # Atomic claim: the WHERE clause lets only one concurrent request win.
    claim_stmt = (
        update(EmailOtp)
        .where(
            EmailOtp.id == record.id,
            EmailOtp.is_used.is_(False),
        )
        .values(
            is_used=True,
            attempts_count=EmailOtp.attempts_count + 1,
        )
    )
    claim_res = await session.execute(claim_stmt)
    if claim_res.rowcount == 0:
        return None

    if not record.user_id:
        await session.commit()
        return None

    user = await session.get(User, record.user_id)
    if not user or not user.is_active:
        await session.commit()
        return None

    return user


async def purge_user_endpoints(
    db: AsyncSession,
    user_id: str,
) -> Tuple[List[Tuple[str, Optional[str], Optional[str]]], List[str]]:
    """Delete all endpoints and associated child rows owned by `user_id`.

    Returns `(ep_rows, dst_ids)` where each entry in `ep_rows` is
    `(endpoint_id, slug, secret_token)` for post-commit cache/archive cleanup.
    """
    from sqlalchemy import delete
    from app.models import (
        DeliveryAttempt,
        Endpoint,
        EndpointDestination,
        PayloadSchemaDrift,
        PayloadSchemaField,
        WebhookEvent,
    )

    ep_rows_raw = (
        await db.execute(
            select(Endpoint.id, Endpoint.slug, Endpoint.secret_token).where(
                Endpoint.user_id == user_id
            )
        )
    ).all()
    ep_rows: List[Tuple[str, Optional[str], Optional[str]]] = [
        (row[0], row[1], row[2]) for row in ep_rows_raw
    ]
    ep_ids = [row[0] for row in ep_rows]
    dst_ids: List[str] = []

    if ep_ids:
        dst_ids = list(
            (
                await db.execute(
                    select(EndpointDestination.id).where(
                        EndpointDestination.endpoint_id.in_(ep_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        event_id_subq = select(WebhookEvent.id).where(
            WebhookEvent.endpoint_id.in_(ep_ids)
        )
        await db.execute(
            delete(DeliveryAttempt).where(
                DeliveryAttempt.event_id.in_(event_id_subq)
            )
        )
        await db.execute(
            delete(WebhookEvent).where(WebhookEvent.endpoint_id.in_(ep_ids))
        )
        await db.execute(
            delete(PayloadSchemaField).where(
                PayloadSchemaField.endpoint_id.in_(ep_ids)
            )
        )
        await db.execute(
            delete(PayloadSchemaDrift).where(
                PayloadSchemaDrift.endpoint_id.in_(ep_ids)
            )
        )
        await db.execute(
            delete(EndpointDestination).where(
                EndpointDestination.endpoint_id.in_(ep_ids)
            )
        )
        await db.execute(delete(Endpoint).where(Endpoint.id.in_(ep_ids)))

    return ep_rows, dst_ids


async def cleanup_deleted_endpoint_runtime_state(
    user_id: str,
    ep_rows: List[Tuple[str, Optional[str], Optional[str]]],
    dst_ids: List[str],
) -> None:
    """Evict runtime caches, mTLS/CB/SLA state, and cold-storage archives for deleted endpoints."""
    from app.routers.ingest import (
        invalidate_endpoint_cache,
        invalidate_user_endpoint_cache,
    )
    from app.services.circuit_breaker import circuit_breaker
    from app.services.latency_sla import latency_sla
    from app.services.mtls import mtls_manager
    from app.services import archival

    invalidate_user_endpoint_cache(user_id)
    for ep_id, slug, secret_token in ep_rows:
        invalidate_endpoint_cache(slug=slug, secret_token=secret_token)
        mtls_manager.invalidate(f"ep_{ep_id}")
        await circuit_breaker.remove(f"ep_{ep_id}")
        await latency_sla.reset_async(f"ep_{ep_id}")
        if hasattr(archival, "purge_endpoint_archives"):
            try:
                # The archive purge does blocking filesystem calls. Run it in
                # a worker thread so the event loop stays free.
                purge_fn = archival.purge_endpoint_archives
                if inspect.iscoroutinefunction(purge_fn):
                    purge_res = purge_fn(ep_id, slug)
                else:
                    purge_res = await asyncio.to_thread(purge_fn, ep_id, slug)
                if inspect.isawaitable(purge_res):
                    await purge_res
            except Exception as exc:
                logger.warning(
                    "Failed to purge cold-storage archives for endpoint %s: %s",
                    ep_id,
                    exc,
                )
    for dst_id in dst_ids:
        mtls_manager.invalidate(f"dst_{dst_id}")
        await circuit_breaker.remove(f"dst_{dst_id}")
        await latency_sla.reset_async(f"dst_{dst_id}")
