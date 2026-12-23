# app/core/health.py
"""
Can the app work right now? For GET /ready, which is open to everybody.

/health only says the process is up. The caller never learns what is wrong;
that is in the log.
"""

import asyncio
import logging
import time

import redis.asyncio as aioredis
from sqlalchemy import text

from app.core import dependencies
from app.core.config import settings

logger = logging.getLogger(__name__)

TIMEOUT = 2          # seconds for each check
KEEP_SECONDS = 2     # an answer is reused this long, so calling /ready often is cheap

_lock = asyncio.Lock()
_last: tuple[float, bool] | None = None      # when, and the answer
_down: set[str] = set()                      # already in the log


async def _postgres():
    async with dependencies.engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def _redis():
    await dependencies.get_redis_pool().ping()


async def _queue():
    """The Celery broker. It may be another server than REDIS_URL."""
    if not settings.CELERY_BROKER_URL.startswith(("redis://", "rediss://")):
        return
    client = aioredis.from_url(settings.CELERY_BROKER_URL)
    try:
        await client.ping()
    finally:
        await client.aclose()


CHECKS = {"postgres": _postgres, "redis": _redis, "queue": _queue}


async def _works(name: str, check) -> bool:
    try:
        async with asyncio.timeout(TIMEOUT):
            await check()
    except Exception as exc:
        if name not in _down:
            _down.add(name)
            # Only the type: the text may contain an address or a password.
            logger.warning(f"Not ready: {name} is not available ({type(exc).__name__})")
        return False
    if name in _down:
        _down.discard(name)
        logger.info(f"{name} is ready again")
    return True


async def is_ready() -> bool:
    global _last
    async with _lock:
        if _last is None or time.monotonic() - _last[0] >= KEEP_SECONDS:
            results = await asyncio.gather(*(_works(*item) for item in CHECKS.items()))
            _last = (time.monotonic(), all(results))
        return _last[1]
