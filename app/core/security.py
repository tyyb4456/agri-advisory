# app/core/security.py

from datetime import timedelta
from typing import Optional

import jwt
from passlib.context import CryptContext

from app.core.config import settings
from app.core.time import utcnow

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

ALGORITHM = "HS256"

def hash_password(password: str) -> str:
    return pwd_context.hash(password)

def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)

def create_access_token(user, expires_delta: Optional[timedelta] = None) -> str:
    """A token for this user, valid until it expires or token_version changes."""
    now = utcnow()
    lifetime = expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_MINUTES)
    claims = {
        "sub": str(user.id),
        "ver": user.token_version,
        "iat": now,
        "exp": now + lifetime,
    }
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=ALGORITHM)

def decode_access_token(token: str) -> Optional[dict]:
    """The claims, or None if the token is forged, expired or incomplete."""
    try:
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub", "ver"]},
        )
    except jwt.InvalidTokenError:
        return None


# ── Farmers ───────────────────────────────────────────────────
#
# Their tokens have an audience. PyJWT refuses a token with an audience where none
# is asked for, and one without where it is, so a farmer's token never opens a
# staff route, and the other way round.

FARMER_AUDIENCE = "farmer-portal"
REGISTRATION_AUDIENCE = "farmer-registration"
REGISTRATION_MINUTES = 30


def _portal_token(audience: str, subject: str, minutes: int, **claims) -> str:
    now = utcnow()
    claims |= {"aud": audience, "sub": subject, "iat": now, "exp": now + timedelta(minutes=minutes)}
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=ALGORITHM)


def create_farmer_token(farmer) -> str:
    return _portal_token(
        FARMER_AUDIENCE, str(farmer.id), settings.FARMER_TOKEN_MINUTES, ver=farmer.token_version
    )


def create_registration_token(phone: str) -> str:
    """Proves that its holder controls this phone number, and nothing else."""
    return _portal_token(REGISTRATION_AUDIENCE, phone, REGISTRATION_MINUTES)


def decode_portal_token(token: str, audience: str) -> Optional[dict]:
    try:
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[ALGORITHM],
            audience=audience,
            options={"require": ["exp", "sub", "aud"]},
        )
    except jwt.InvalidTokenError:
        return None
