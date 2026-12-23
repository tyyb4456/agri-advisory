# app/api/queueing.py

import logging

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limit import count_or_refuse, unavailable
from app.core.time import utcnow
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.services import usage
from app.tasks.advisory_tasks import process_advisory_request

logger = logging.getLogger(__name__)


async def check_web_usage(phone: str, redis):
    """
    Refuse a web question before it is saved if this phone or the whole service
    has reached a limit. See app/services/usage.py.
    """
    now = utcnow()
    try:
        limit = await usage.daily_limit_async(redis, phone, "web", now)
    except (RedisError, OSError) as exc:
        raise unavailable(exc) from exc

    if limit is not None:
        everyone = limit is usage.Limit.total_day
        raise HTTPException(
            status_code=503 if everyone else 429,
            detail=(
                "The service has reached its limit for today. Please try again tomorrow."
                if everyone
                else "This phone number has reached its limit for today. "
                     "Please try again tomorrow."
            ),
            headers={"Retry-After": str(usage.seconds_left_today(now))},
        )

    await count_or_refuse(
        redis, usage.messages_key("web", phone), settings.PHONE_MESSAGES_PER_HOUR, usage.HOUR
    )


async def queue_web_advisory(advisory: AdvisoryRequest, db: AsyncSession):
    """
    Queue a saved advisory for a web user, or fail it and return 503.

    The user is waiting on the page, so a quick error they can act on is better
    than a row that stays pending until the cleanup job finds it.
    """
    try:
        process_advisory_request.delay(str(advisory.id))
    except Exception as exc:
        logger.error(f"Could not queue advisory {advisory.id}: {exc}")
        advisory.status = AdvisoryStatus.failed
        advisory.image_b64 = None
        await db.commit()
        raise HTTPException(
            status_code=503,
            detail="The advisory service is busy. Please try again in a moment.",
        ) from exc
