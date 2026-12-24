# app/services/escalation.py
"""Opens cases for extension workers. Reading and closing them is in the staff API."""

import logging

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import sync_db
from app.core.logs import mask_phone
from app.models.escalation import Escalation

logger = logging.getLogger(__name__)


def reason_for(photo: dict | None) -> str | None:
    """Why a person should see this photo result, the most urgent reason first."""
    diagnosis = (photo or {}).get("diagnosis")
    if not diagnosis or not diagnosis["has_disease"]:
        return None
    if diagnosis["severity"] == "severe":
        return "severe"
    if "unidentified" in (diagnosis["disease_name"] or "").lower():
        return "unidentified"
    if diagnosis["confidence"] == "low":
        return "low_confidence"
    return None


def open_case(phone: str, request_key: str, reason: str) -> bool:
    """
    Open a case, once per message. The farmer's answer matters more, so a failure
    is only logged. Returns True if there is a case now.
    """
    try:
        with Session(sync_db.engine) as db:
            db.add(Escalation(farmer_phone=phone, request_key=request_key, reason=reason))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()      # a retry, or a second reason for the same message
                return True
        logger.info(f"Opened a case for {mask_phone(phone)}")
        return True
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.error(f"Could not open a case for {mask_phone(phone)}: {type(exc).__name__}")
        return False
