# app/core/rate_limit.py
"""
Request limits, counted in Redis in fixed windows.

    @router.post("/login", dependencies=[Depends(login_limit)])

Each limit has a name and one counter per caller (an address, or the logged-in
farmer in the portal), however many routes use it and
whatever is in the URL. Limits per phone number and for Gemini are in
app/services/usage.py.
"""

import hashlib
import ipaddress
import logging

import redis.asyncio as aioredis
from fastapi import Depends, HTTPException, Request
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.counters import hit_async
from app.core.dependencies import get_current_farmer, get_redis
from app.core.time import utcnow
from app.services import usage

logger = logging.getLogger(__name__)

# Failed logins for one account, from any address. Higher than login_limit, so
# one address alone cannot lock somebody out.
ACCOUNT_LOGIN_FAILURES = 20
ACCOUNT_LOGIN_SECONDS = 900

# Login codes to one phone number, from any address. With 5 tries per code this
# also limits guessing: at most 30 of a million codes a day.
CODES_PER_HOUR = 3
CODES_PER_DAY = 6


# ── Who is calling ────────────────────────────────────────────

def _parse_ip(text: str):
    """An address, with or without a port, or None."""
    text = text.strip()
    if text.startswith("["):                    # [2001:db8::1]:443
        text = text[1:].split("]")[0]
    elif text.count(":") == 1:                  # 1.2.3.4:443
        text = text.split(":")[0]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _is_trusted(address) -> bool:
    return any(address in network for network in settings.TRUSTED_PROXIES)


def client_ip(request: Request) -> str:
    """
    The address to count for this request.

    That is the address of the connection. Only if it belongs to a trusted proxy
    is X-Forwarded-For read, from the right: each proxy adds the address it saw
    at the end, and anything further left was written by the caller.

    An IPv6 caller usually owns a whole /64, so the /64 is counted.
    """
    peer = request.client.host if request.client else "unknown"
    address = _parse_ip(peer)
    if address is None:
        return peer

    if _is_trusted(address):
        entries = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
        for entry in reversed(entries):
            earlier = _parse_ip(entry)
            if earlier is None:
                break
            address = earlier
            if not _is_trusted(address):
                break

    if address.version == 6:
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


# ── Counting ──────────────────────────────────────────────────

def unavailable(exc: Exception) -> HTTPException:
    """Without Redis nothing can be counted, so limited routes are closed."""
    logger.error(f"Redis is unavailable, a limited request was refused: {exc!r}")
    return HTTPException(
        status_code=503, detail="The service is busy. Please try again in a moment."
    )


async def count_or_refuse(redis: aioredis.Redis, key: str, times: int, seconds: int):
    """Count one use, and answer 429 if there were more than `times`."""
    try:
        count, ttl = await hit_async(redis, key, seconds)
    except (RedisError, OSError) as exc:
        raise unavailable(exc) from exc
    if count > times:
        raise HTTPException(
            status_code=429,
            detail=f"Too many requests. Try again in {ttl} seconds.",
            headers={"Retry-After": str(ttl)},
        )


class RateLimit:
    """At most `times` requests per caller address in `seconds`."""

    def __init__(self, name: str, times: int, seconds: int):
        self.name = name
        self.times = times
        self.seconds = seconds

    async def __call__(
        self,
        request: Request,
        redis: aioredis.Redis = Depends(get_redis),
    ):
        key = f"ratelimit:{self.name}:{client_ip(request)}"
        await count_or_refuse(redis, key, self.times, self.seconds)


class FarmerLimit(RateLimit):
    """The same per logged-in farmer: many of them share the address of their network."""

    async def __call__(
        self,
        farmer=Depends(get_current_farmer),
        redis: aioredis.Redis = Depends(get_redis),
    ):
        key = f"ratelimit:{self.name}:{farmer.id}"
        await count_or_refuse(redis, key, self.times, self.seconds)


# ── The limits ────────────────────────────────────────────────

login_limit = RateLimit("login", times=10, seconds=900)

# Many phones can share one address on a mobile network, so these are not very low.
login_code_limit = RateLimit("login-code", times=20, seconds=3600)
login_verify_limit = RateLimit("login-verify", times=60, seconds=3600)

add_field_limit = FarmerLimit("add-field", times=10, seconds=3600)
farmer_read_limit = FarmerLimit("farmer-read", times=30, seconds=60)
# Waiting for an answer: one request a second.
poll_limit = FarmerLimit("poll", times=60, seconds=60)

web_question_limit = FarmerLimit("web-question", times=5, seconds=60)
disease_scan_limit = FarmerLimit("disease-scan", times=20, seconds=3600)


# ── Login codes for farmers ───────────────────────────────────

async def count_login_code(redis: aioredis.Redis, phone: str):
    """
    Count a code before it is sent: per phone, and for everybody together. The
    same for every number, so a refusal does not show who is registered.
    """
    await count_or_refuse(redis, f"ratelimit:login-phone:hour:{phone}", CODES_PER_HOUR, 3600)
    await count_or_refuse(redis, f"ratelimit:login-phone:day:{phone}", CODES_PER_DAY, 86400)

    now = utcnow()
    key = f"ratelimit:login-codes:all:{usage.pakistan_day(now)}"
    try:
        total, _ = await hit_async(redis, key, usage.DAILY_COUNTER_TTL)
    except (RedisError, OSError) as exc:
        raise unavailable(exc) from exc
    if total > settings.LOGIN_CODES_PER_DAY:
        if total == settings.LOGIN_CODES_PER_DAY + 1:
            logger.error("The daily number of login codes is used up (LOGIN_CODES_PER_DAY)")
        raise HTTPException(
            status_code=503,
            detail="No more logins are possible today. Please try again tomorrow.",
            headers={"Retry-After": str(usage.seconds_left_today(now))},
        )


# ── Logins per account ────────────────────────────────────────

def _account_key(email: str) -> str:
    # Hashed: people also type passwords and phone numbers into this field.
    digest = hashlib.sha256(email.strip().lower().encode()).hexdigest()
    return f"ratelimit:login-account:{digest}"


async def count_account_login(redis: aioredis.Redis, email: str):
    """
    Count a login attempt before the password is checked, so attempts sent at
    the same moment are all counted. Unknown accounts get the same answer.
    """
    await count_or_refuse(
        redis, _account_key(email), ACCOUNT_LOGIN_FAILURES, ACCOUNT_LOGIN_SECONDS
    )


async def clear_account_login(redis: aioredis.Redis, email: str):
    """After a good login only failures should count, so start again."""
    try:
        await redis.delete(_account_key(email))
    except (RedisError, OSError) as exc:
        logger.warning(f"Could not clear a login counter, it expires on its own: {exc!r}")
