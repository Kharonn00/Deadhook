from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import ApiKey, User
from app.schemas import (
    ApiKeyCreate,
    ApiKeyCreatedResponse,
    ApiKeyResponse,
    UserLogin,
    UserRegister,
    UserResponse,
)
from app.services.auth import (
    create_session_token,
    generate_api_key,
    get_current_user,
    get_optional_user,
    hash_password,
    verify_password,
)
from app.services.limiter import TokenBucketLimiter

router = APIRouter(tags=["Authentication & API Keys"])

# In-memory limiter for brute-force and credential-stuffing defense
auth_limiter = TokenBucketLimiter(idle_ttl_seconds=300.0)

# Timing side-channel mitigation for account enumeration
DUMMY_PASSWORD_HASH = hash_password("dummy_password_timing_mitigation_pad")


@router.post("/auth/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(
    payload: UserRegister,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Register a new user account and set a session cookie."""
    client_ip = request.client.host if request.client else "unknown"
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
        secure=not settings.DEBUG,
    )

    return user


@router.post("/auth/login", response_model=UserResponse)
async def login(
    payload: UserLogin,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> User:
    """Authenticate with email and password and set a session cookie."""
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = await auth_limiter.acquire(f"login:{client_ip}", rate_per_minute=15, burst=5)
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

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    # Issue session cookie with embedded session version
    token = create_session_token(user.id, session_version=user.session_version)
    response.set_cookie(
        key=settings.SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_EXPIRY_SECONDS,
        httponly=True,
        samesite="lax",
        secure=not settings.DEBUG,
    )

    return user


@router.post("/auth/logout")
async def logout(
    response: Response,
    user: Optional[User] = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Clear the session cookie and revoke the server-side session."""
    if user:
        user.session_version = (user.session_version or 1) + 1
        await db.commit()

    response.delete_cookie(key=settings.SESSION_COOKIE_NAME)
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
    return {"message": "API key revoked successfully."}
