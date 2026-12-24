# app/api/routes/escalations.py
"""
Cases that a person should look at: severe or unclear diagnoses, answers that
were blocked, and farmers who want their data deleted. For extension workers and
admins. Nobody is notified, so somebody must read the list every day.
"""

import logging
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db, require_extension_worker
from app.core.time import utcnow
from app.models.advisory import AdvisoryRequest
from app.models.detection import Detection
from app.models.escalation import Escalation
from app.models.farmer import Farmer
from app.models.user import User
from app.models.whatsapp_message import WhatsAppMessage
from app.schemas.escalation import (
    EscalationDetail,
    EscalationDone,
    EscalationList,
    EscalationResponse,
    Reason,
)
from app.schemas.types import MAX_PAGE, Phone

router = APIRouter()
logger = logging.getLogger(__name__)

_CASES = (
    select(
        Escalation.id, Escalation.farmer_phone, Escalation.reason, Escalation.status,
        Escalation.created_at, Escalation.handled_by, Escalation.handled_at, Escalation.note,
        Escalation.request_key,
        Farmer.name.label("farmer_name"), Farmer.district.label("farmer_district"),
        User.email.label("handled_by_email"),
    )
    .outerjoin(Farmer, Farmer.phone_number == Escalation.farmer_phone)
    .outerjoin(User, User.id == Escalation.handled_by)
)


async def _load(db: AsyncSession, case_id: uuid.UUID):
    row = (await db.execute(_CASES.where(Escalation.id == case_id))).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Case not found")
    return row


@router.get("/", response_model=EscalationList, dependencies=[Depends(require_extension_worker)])
async def list_cases(
    db: AsyncSession = Depends(get_db),
    status: Literal["open", "done"] = Query(default="open"),
    reason: Reason | None = Query(default=None),
    phone: Phone | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
):
    """Open cases, the oldest first. With status=done, the newest first."""
    filters = [Escalation.status == status]
    if reason:
        filters.append(Escalation.reason == reason)
    if phone:
        filters.append(Escalation.farmer_phone == phone)
    order = Escalation.created_at if status == "open" else Escalation.handled_at.desc()
    rows = (await db.execute(
        _CASES.where(*filters).order_by(order, Escalation.id).limit(limit).offset(offset)
    )).all()
    total = await db.scalar(select(func.count(Escalation.id)).where(*filters))
    return {
        "total": total, "offset": offset, "limit": limit,
        "items": [EscalationResponse.model_validate(row, from_attributes=True) for row in rows],
    }


@router.get(
    "/{case_id}", response_model=EscalationDetail, dependencies=[Depends(require_extension_worker)]
)
async def get_case(case_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    """One case, with the question, the reply and the diagnosis of the photo."""
    case = await _load(db, case_id)
    channel, _, number = case.request_key.partition(":")
    if channel == "web":
        query = select(AdvisoryRequest.query_text, AdvisoryRequest.response_text).where(
            AdvisoryRequest.id == uuid.UUID(number)
        )
    else:
        query = select(WhatsAppMessage.text, WhatsAppMessage.reply_text).where(
            WhatsAppMessage.message_id == number
        )
    question, reply = (await db.execute(query)).one_or_none() or (None, None)
    detection = await db.scalar(
        select(Detection).where(Detection.request_key == case.request_key)
    )
    values = EscalationResponse.model_validate(case, from_attributes=True).model_dump()
    return {**values, "question": question, "reply": reply, "detection": detection}


async def _set_status(db: AsyncSession, case_id: uuid.UUID, old: str, **values):
    changed = (await db.execute(
        update(Escalation)
        .where(Escalation.id == case_id, Escalation.status == old)
        .values(**values)
    )).rowcount
    await db.commit()
    case = await _load(db, case_id)
    if not changed:
        raise HTTPException(status_code=409, detail=f"This case is already {case.status}")
    return EscalationResponse.model_validate(case, from_attributes=True)


@router.post("/{case_id}/done", response_model=EscalationResponse)
async def close_case(
    case_id: uuid.UUID,
    payload: EscalationDone | None = None,
    user=Depends(require_extension_worker),
    db: AsyncSession = Depends(get_db),
):
    """Records you as the person who handled it. The note is optional."""
    case = await _set_status(
        db, case_id, "open", status="done", handled_by=user.id, handled_at=utcnow(),
        note=(payload.note if payload else None) or None,
    )
    logger.info(f"User {user.id} closed case {case_id}")
    return case


@router.post("/{case_id}/reopen", response_model=EscalationResponse)
async def reopen_case(
    case_id: uuid.UUID,
    user=Depends(require_extension_worker),
    db: AsyncSession = Depends(get_db),
):
    """The note is kept; who handled it is cleared."""
    case = await _set_status(
        db, case_id, "done", status="open", handled_by=None, handled_at=None
    )
    logger.info(f"User {user.id} reopened case {case_id}")
    return case
