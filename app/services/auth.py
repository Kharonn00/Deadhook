import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import ApiKey, User


def hash_password(password: str) -> str:
    """Hash a plaintext password using scrypt with a random 16-byte salt."""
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
    """Verify a plaintext password against an scrypt hash string."""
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
        return secrets.compare_digest(computed_key, expected_key)
    except Exception:
        return False


def create_session_token(user_id: str, expiry_seconds: Optional[int] = None) -> str:
    """Create a signed HMAC-SHA256 session token."""
    if expiry_seconds is None:
        expiry_seconds = settings.SESSION_EXPIRY_SECONDS

    payload = {
        "sub": user_id,
        "exp": int(time.time()) + expiry_seconds,
    }
    payload_raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_raw).decode("utf-8").rstrip("=")

    signature = hmac.new(
        key=settings.SECRET_KEY.encode("utf-8"),
        msg=payload_b64.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()

    return f"{payload_b64}.{signature}"


def verify_session_token(token: str) -> Optional[str]:
    """Verify an HMAC session token and return the user ID."""
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, signature = parts

        expected_sig = hmac.new(
            key=settings.SECRET_KEY.encode("utf-8"),
            msg=payload_b64.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()

        if not secrets.compare_digest(signature, expected_sig):
            return None

        # Add base64 padding if missing
        padding = "=" * (-len(payload_b64) % 4)
        payload_json = base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8")
        payload = json.loads(payload_json)

        if payload.get("exp", 0) < int(time.time()):
            return None

        return payload.get("sub")
    except Exception:
        return None


def generate_api_key() -> Tuple[str, str, str]:
    """Generate a secret API key, its SHA-256 hash, and a preview prefix."""
    raw_token = secrets.token_urlsafe(32)
    secret_key = f"dh_live_{raw_token}"
    key_hash = hash_api_key(secret_key)
    key_prefix = f"{secret_key[:12]}..."
    return secret_key, key_hash, key_prefix


def hash_api_key(secret_key: str) -> str:
    """Compute the SHA-256 hash of a raw API key."""
    return hashlib.sha256(secret_key.strip().encode("utf-8")).hexdigest()


async def get_optional_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Optional[User]:
    """Retrieve the authenticated user from a session cookie or API key.
    
    Returns None when unauthenticated.
    """
    # 1. Check session cookie
    session_cookie = request.cookies.get(settings.SESSION_COOKIE_NAME)
    if session_cookie:
        user_id = verify_session_token(session_cookie)
        if user_id:
            result = await db.execute(select(User).where(User.id == user_id, User.is_active.is_(True)))
            user = result.scalar_one_or_none()
            if user:
                return user

    # 2. Check Authorization header or X-API-Key header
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
            select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.is_active.is_(True))
        )
        api_key = result.scalar_one_or_none()
        if api_key:
            # Update last used timestamp asynchronously
            api_key.last_used_at = datetime.now(timezone.utc)
            await db.commit()

            user_res = await db.execute(
                select(User).where(User.id == api_key.user_id, User.is_active.is_(True))
            )
            return user_res.scalar_one_or_none()

    return None


async def get_current_user(
    user: Optional[User] = Depends(get_optional_user),
) -> User:
    """FastAPI dependency requiring an authenticated user."""
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Provide a valid session cookie or API key.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
