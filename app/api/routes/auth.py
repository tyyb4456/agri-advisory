# app/api/routes/auth.py

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
import redis.asyncio as aioredis

from app.core.dependencies import (
    get_current_user,
    get_db,
    get_redis,
    require_admin,
)
from app.core.rate_limit import clear_account_login, count_account_login, login_limit
from app.core.security import hash_password, verify_password, create_access_token
from app.models.user import User, UserRole
from app.schemas.types import MAX_PAGE
from app.schemas.user import UserCreate, UserResponse, TokenResponse

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=201,
    dependencies=[Depends(require_admin)],
)
async def register(payload: UserCreate, db: AsyncSession = Depends(get_db)):
    """
    Admins only. Creates extension worker and admin accounts.
    The first admin is created with `python -m app.add_admin`.
    """
    existing = await db.execute(select(User).where(User.email == payload.email))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Email already registered")

    user = User(
        email=payload.email,
        phone_number=payload.phone_number,
        hashed_password=hash_password(payload.password),
        role=payload.role,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@router.post(
    "/login",
    response_model=TokenResponse,
    dependencies=[Depends(login_limit)],
)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
):
    """
    Limited per address (10 attempts per 15 minutes) and per account (20 failed
    attempts per 15 minutes, from any address).
    """
    await count_account_login(redis, form_data.username)

    result = await db.execute(select(User).where(User.email == form_data.username))
    user = result.scalar_one_or_none()

    # Deliberate: same error for wrong email AND wrong password
    # Don't leak which one failed — attacker shouldn't know if the email exists
    if not user or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
        )
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account disabled")

    token = create_access_token(user)
    await clear_account_login(redis, form_data.username)
    return TokenResponse(access_token=token, user=UserResponse.model_validate(user))


@router.get("/me", response_model=UserResponse)
async def get_me(current_user=Depends(get_current_user)):
    return current_user


@router.post("/logout")
async def logout(
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Ends every session of this user, on all devices, at once."""
    await db.execute(
        update(User)
        .where(User.id == current_user.id)
        .values(token_version=User.token_version + 1)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return {"status": "logged out"}


# ── Managing users ────────────────────────────────────────────

@router.get(
    "/users", response_model=list[UserResponse], dependencies=[Depends(require_admin)]
)
async def list_users(
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
):
    """Admins only. Every account, also disabled ones, by email."""
    result = await db.scalars(
        select(User).order_by(User.email).limit(limit).offset(offset)
    )
    return result.all()


async def _set_active(user_id: uuid.UUID, active: bool, admin: User, db: AsyncSession) -> User:
    # The admins are locked first, always in the same order, so two admins who
    # disable each other at the same moment cannot both succeed.
    admins = (await db.scalars(
        select(User)
        .where(User.role == UserRole.admin, User.is_active == True)
        .order_by(User.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).all()
    if admin.id not in [row.id for row in admins]:
        raise HTTPException(status_code=403, detail="Admin role required")

    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    user.is_active = active
    user.token_version = User.token_version + 1     # ends every old session
    await db.commit()
    await db.refresh(user)
    logger.warning(f"Admin {admin.id} {'enabled' if active else 'disabled'} user {user.id}")
    return user


@router.post("/users/{user_id}/disable", response_model=UserResponse)
async def disable_user(
    user_id: uuid.UUID,
    admin=Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Admins only. The user is logged out at once and cannot log in again. You
    cannot disable yourself, so there is always an admin left.
    """
    if user_id == admin.id:
        raise HTTPException(status_code=409, detail="You cannot disable your own account")
    return await _set_active(user_id, False, admin, db)


@router.post("/users/{user_id}/enable", response_model=UserResponse)
async def enable_user(
    user_id: uuid.UUID,
    admin=Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admins only. The user may log in again; their old sessions stay ended."""
    return await _set_active(user_id, True, admin, db)
