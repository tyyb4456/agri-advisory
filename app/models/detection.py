# app/models/detection.py

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime


class Detection(Base):
    """
    The checked diagnosis of one crop photo. The photo itself is never stored.

    farmer_phone is not a foreign key, as in whatsapp_messages: people send
    photos before they register.
    """

    __tablename__ = "detections"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # The message or web request the photo came with. Unique, so a retry finds
    # the diagnosis here and cannot save a second one.
    request_key: Mapped[str] = mapped_column(String(150), unique=True, nullable=False)
    # Null for people who were not registered yet.
    advisory_request_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("advisory_requests.id", ondelete="SET NULL"),
    )
    farmer_phone: Mapped[str] = mapped_column(String(20), nullable=False)
    channel: Mapped[str] = mapped_column(String(20), default="web", nullable=False)
    model: Mapped[str | None] = mapped_column(String(100))

    # The whole checked result, see app/services/agent/vision.py. The columns
    # below repeat the parts worth searching.
    diagnosis: Mapped[dict | None] = mapped_column(JSONB)
    has_disease: Mapped[bool | None] = mapped_column(Boolean)
    disease_name: Mapped[str | None] = mapped_column(String(100))
    confidence: Mapped[str | None] = mapped_column(String(20))
    severity: Mapped[str | None] = mapped_column(String(20))

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    __table_args__ = (
        Index("ix_detections_farmer_phone", "farmer_phone"),
        Index("ix_detections_created_at", "created_at"),
        Index("ix_detections_disease_name", "disease_name"),
        CheckConstraint("confidence IN ('low', 'medium', 'high')", name="confidence"),
        CheckConstraint(
            "severity IN ('none', 'mild', 'moderate', 'severe')", name="severity"
        ),
    )
