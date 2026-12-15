# app/api/queueing.py

import logging

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.tasks.advisory_tasks import process_advisory_request

logger = logging.getLogger(__name__)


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
