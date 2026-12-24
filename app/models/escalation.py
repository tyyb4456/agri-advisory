# app/models/escalation.py

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime

REASONS = (
    "severe",          # the diagnosis says severe
    "unidentified",    # a problem without a name
    "low_confidence",  # the diagnosis is a guess
    "blocked_reply",   # the answer had a dose or product, so the farmer got the safe reply
    "delete_data",     # the farmer asks to have their data deleted
)


class Escalation(Base):
    """
    A case for a person to look at. Opened by code, never by the model, and shown
    in the staff API. Nobody is notified, and the farmer is not promised a call.

    farmer_phone is not a foreign key, as in detections: people who are not
    registered have cases too.
    """

    __tablename__ = "escalations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # The message or web request, as in detections.request_key. Unique, so a retry
    # does not open a second case. It leads to the photo diagnosis and the question.
    request_key: Mapped[str] = mapped_column(String(150), unique=True, nullable=False)
    farmer_phone: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    status: Mapped[str] = mapped_column(String(20), default="open", nullable=False)
    # Null if the account was deleted later.
    handled_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    handled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        Index("ix_escalations_status_created_at", "status", "created_at"),
        Index("ix_escalations_farmer_phone", "farmer_phone"),
        CheckConstraint(f"reason IN {REASONS}", name="reason"),
        CheckConstraint("status IN ('open', 'done')", name="status"),
        CheckConstraint("(status = 'done') = (handled_at IS NOT NULL)", name="handled"),
    )
