# app/schemas/escalation.py

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints

from app.schemas.detection import DetectionResponse

Reason = Literal["severe", "unidentified", "low_confidence", "blocked_reply", "delete_data"]


class EscalationResponse(BaseModel):
    id: uuid.UUID
    farmer_phone: str
    # Null for people who are not registered.
    farmer_name: str | None
    farmer_district: str | None
    reason: Reason
    status: Literal["open", "done"]
    created_at: datetime
    handled_by: uuid.UUID | None
    handled_by_email: str | None
    handled_at: datetime | None
    note: str | None


class EscalationList(BaseModel):
    total: int
    offset: int
    limit: int
    items: list[EscalationResponse]


class EscalationDetail(EscalationResponse):
    question: str | None
    reply: str | None
    detection: DetectionResponse | None


class EscalationDone(BaseModel):
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None
