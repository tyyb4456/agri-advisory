# app/tasks/login_tasks.py

import logging

import redis as redis_lib

from app.core.config import settings
from app.core.logs import mask_phone
from app.services import login
from app.services.whatsapp import Template, send_whatsapp_sync
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)
redis_client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)

# A code that comes later than this helps nobody: the farmer has asked again.
WAIT_IN_QUEUE_SECONDS = 180


@celery_app.task(bind=True, name="app.tasks.login_tasks.send_login_code", max_retries=2)
def send_login_code(self, phone: str):
    """
    Make a login code and send it. The code is made here, so it is never in the
    queue, and it must never be logged. A retry sends a new code, because the
    old one cannot be read back.
    """
    code = login.new_code(redis_client, phone)
    result = send_whatsapp_sync(
        phone,
        Template(
            settings.WHATSAPP_LOGIN_TEMPLATE,
            settings.WHATSAPP_LOGIN_TEMPLATE_LANGUAGE,
            (code,),
            button=code,
        ),
    )
    if result.ok:
        logger.info(f"Sent a login code to {mask_phone(phone)}")
    elif result.temporary and self.request.retries < self.max_retries:
        raise self.retry(countdown=5)
    else:
        logger.error(f"No login code for {mask_phone(phone)}: {result.error}")
