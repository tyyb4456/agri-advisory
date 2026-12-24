# app/tasks/retention_tasks.py

import logging
from datetime import timedelta

from app.core.config import settings
from app.core.time import utcnow
from app.services import erasure
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

# Well inside the time limit of 60 seconds. What is left is done the next night.
WORK_SECONDS = 40


@celery_app.task(name="app.tasks.retention_tasks.delete_old_data")
def delete_old_data():
    """Every night. Does nothing unless RETENTION_DAYS is set."""
    if not settings.RETENTION_DAYS:
        return {"status": "off"}
    cutoff = utcnow() - timedelta(days=settings.RETENTION_DAYS)
    deleted, finished = erasure.erase_old(cutoff, WORK_SECONDS)
    logger.info(f"Deleted rows older than {settings.RETENTION_DAYS} days: {deleted}")
    if not finished:
        logger.warning("Not all old rows are deleted yet, the rest follows tomorrow")
    return {"status": "done" if finished else "more", **deleted}
