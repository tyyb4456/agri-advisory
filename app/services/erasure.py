# app/services/erasure.py
"""
Erases farmers' data: one person's on request, and old rows of everybody.

detections, whatsapp_messages, escalations and contacts are tied to a person only
by the phone number, so every table is named here. A new table with a phone
number must be added to both functions; test_erasure.py checks that.
"""

import logging
import time
from datetime import datetime

from sqlalchemy import and_, delete, exists, select
from sqlalchemy.orm import Session

from app.core import sync_db
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.contact import Contact
from app.models.detection import Detection
from app.models.escalation import Escalation
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services import locks

logger = logging.getLogger(__name__)

LOCK_MS = 120_000
BATCH = 500


class Busy(Exception):
    """A question of this person is being answered right now."""


# ── One person ────────────────────────────────────────────────

def erase_person(client, lock_key: str, phone: str) -> dict[str, int]:
    """
    Delete everything about this phone number, registered or not. Returns the
    number of deleted rows per table. Doing it again is safe, for example when
    Redis failed after the database was done.

    The farmer's lock keeps the WhatsApp worker away meanwhile. A web question has
    no lock, so one that is being answered raises Busy.
    """
    token = locks.acquire(client, lock_key, LOCK_MS)
    if token is None:
        raise Busy()
    try:
        deleted = _erase_rows(phone)
        # Chat history, counters, notices and login codes: every key with the phone.
        keys = [key for key in client.scan_iter(match=f"*{phone}*") if key != lock_key]
        if keys:
            client.delete(*keys)
    finally:
        locks.release(client, lock_key, token)
    return deleted


def _erase_rows(phone: str) -> dict[str, int]:
    deleted = {}
    with Session(sync_db.engine) as db:
        def remove(model, *conditions):
            deleted[model.__tablename__] = db.execute(
                delete(model).where(*conditions).execution_options(synchronize_session=False)
            ).rowcount

        # Questions first: a worker that claims one at this moment either waits and
        # then finds nothing, or was faster and is seen below.
        remove(
            AdvisoryRequest,
            AdvisoryRequest.farmer_phone == phone,
            ~and_(
                AdvisoryRequest.channel == "web",
                AdvisoryRequest.status == AdvisoryStatus.processing,
            ),
        )
        if db.scalar(select(exists().where(AdvisoryRequest.farmer_phone == phone))):
            raise Busy()       # leaving the session rolls everything back
        remove(Detection, Detection.farmer_phone == phone)
        remove(Escalation, Escalation.farmer_phone == phone)
        remove(WhatsAppMessage, WhatsAppMessage.phone == phone)
        remove(Field, Field.farmer_phone == phone)
        remove(Farmer, Farmer.phone_number == phone)
        remove(Contact, Contact.phone == phone)
        db.commit()
    return deleted


# ── Old rows ──────────────────────────────────────────────────

def _old(cutoff: datetime):
    """What may go, in order: (table, its key, conditions)."""
    message = exists().where(WhatsAppMessage.phone == Contact.phone)
    farmer = exists().where(Farmer.phone_number == Contact.phone)
    return [
        (WhatsAppMessage, WhatsAppMessage.id, (
            WhatsAppMessage.created_at < cutoff,
            WhatsAppMessage.status.in_([MessageStatus.answered, MessageStatus.failed]),
        )),
        (Detection, Detection.id, (Detection.created_at < cutoff,)),
        # An open case is never deleted: somebody still has to look at it.
        (Escalation, Escalation.id, (
            Escalation.status == "done", Escalation.handled_at < cutoff,
        )),
        (AdvisoryRequest, AdvisoryRequest.id, (
            AdvisoryRequest.created_at < cutoff,
            AdvisoryRequest.status.in_([AdvisoryStatus.completed, AdvisoryStatus.failed]),
        )),
        # Their fields and questions go with them.
        (Farmer, Farmer.id, (Farmer.is_active == False, Farmer.updated_at < cutoff)),
        # People who are not registered and have not written for so long.
        (Contact, Contact.phone, (Contact.created_at < cutoff, ~message, ~farmer)),
    ]


def erase_old(cutoff: datetime, seconds: float) -> tuple[dict[str, int], bool]:
    """
    Delete rows older than the cutoff in small batches, so no table is locked for
    long. Returns the numbers, and False if the time ran out before the end.
    """
    stop = time.monotonic() + seconds
    deleted = {}
    for model, key, conditions in _old(cutoff):
        deleted[model.__tablename__] = 0
        while True:
            if time.monotonic() > stop:
                return deleted, False
            with Session(sync_db.engine) as db:
                keys = db.scalars(select(key).where(*conditions).limit(BATCH)).all()
                if keys:
                    # Checked again: a farmer may have come back a moment ago.
                    deleted[model.__tablename__] += db.execute(
                        delete(model)
                        .where(key.in_(keys), *conditions)
                        .execution_options(synchronize_session=False)
                    ).rowcount
                    db.commit()
            if len(keys) < BATCH:
                break
    return deleted, True
