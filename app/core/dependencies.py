# app/core/dependencies.py

import uuid
import redis.asyncio as aioredis

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordBearer
from sqlalchemy import select

from app.core.config import settings
from app.core.security import (
    FARMER_AUDIENCE,
    REGISTRATION_AUDIENCE,
    decode_access_token,
    decode_portal_token,
)

# ── PostgreSQL ────────────────────────────────────────────────
engine = create_async_engine(
    settings.DATABASE_URL,
    **settings.engine_options,
    # Pool tuning — defaults are too conservative for production
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,       # detect stale connections before using them
    pool_recycle=3600,        # recycle connections every hour
)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)

async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session


# ── Redis ─────────────────────────────────────────────────────
_redis_pool: aioredis.Redis | None = None

def get_redis_pool() -> aioredis.Redis:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = aioredis.from_url(
            settings.REDIS_URL,
            encoding="utf-8",
            decode_responses=True,
            max_connections=20,
        )
    return _redis_pool

async def get_redis() -> aioredis.Redis:
    yield get_redis_pool()


# ── Farmer portal switch ──────────────────────────────────────

async def require_farmer_portal():
    """Hide the portal unless it is switched on and farmers can log in."""
    if not settings.farmer_portal_is_open:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


# ── Logged-in user ────────────────────────────────────────────
#
# The user is read from the database on every request, by primary key. Do not
# cache it: logout, disabling a user and role changes must count at once (M17).

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
):
    from app.models.user import User

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )

    payload = decode_access_token(token)
    if not payload:
        raise credentials_exception
    try:
        user_id = uuid.UUID(payload["sub"])
    except ValueError:
        raise credentials_exception from None

    user = await db.scalar(select(User).where(User.id == user_id))
    version = payload["ver"]
    if (
        user is None
        or not user.is_active
        or type(version) is not int      # False would equal 0
        or version != user.token_version
    ):
        raise credentials_exception
    return user


async def require_extension_worker(current_user=Depends(get_current_user)):
    from app.models.user import UserRole
    if current_user.role not in (UserRole.extension_worker, UserRole.admin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Extension worker or admin role required",
        )
    return current_user


async def require_admin(current_user=Depends(get_current_user)):
    from app.models.user import UserRole
    if current_user.role != UserRole.admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )
    return current_user


# ── Logged-in farmer ──────────────────────────────────────────
#
# As above: read from the database every time, so that logout and deactivating a
# farmer count at once.

farmer_scheme = HTTPBearer(auto_error=False, scheme_name="Farmer")


def _not_logged_in() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_farmer(
    credentials: HTTPAuthorizationCredentials | None = Depends(farmer_scheme),
    db: AsyncSession = Depends(get_db),
):
    from app.models.farmer import Farmer

    payload = credentials and decode_portal_token(credentials.credentials, FARMER_AUDIENCE)
    if not payload:
        raise _not_logged_in()
    try:
        farmer_id = uuid.UUID(payload["sub"])
    except ValueError:
        raise _not_logged_in() from None

    farmer = await db.scalar(select(Farmer).where(Farmer.id == farmer_id))
    version = payload.get("ver")
    if (
        farmer is None
        or not farmer.is_active
        or type(version) is not int
        or version != farmer.token_version
    ):
        raise _not_logged_in()
    return farmer


async def get_registration_phone(
    credentials: HTTPAuthorizationCredentials | None = Depends(farmer_scheme),
) -> str:
    """The phone number that a login code has proven, for registering."""
    payload = credentials and decode_portal_token(
        credentials.credentials, REGISTRATION_AUDIENCE
    )
    if not payload:
        raise _not_logged_in()
    return payload["sub"]
