# app/models/advisory.py

import uuid
from datetime import datetime
from sqlalchemy import Boolean, CheckConstraint, Enum as SAEnum, ForeignKey, Index, String, Text, false
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime
import enum


class AdvisoryStatus(str, enum.Enum):
    pending    = "pending"
    processing = "processing"
    completed  = "completed"
    failed     = "failed"


class AdvisoryRequest(Base):
    __tablename__ = "advisory_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    farmer_phone: Mapped[str] = mapped_column(
        String(20),
        ForeignKey("farmers.phone_number", ondelete="CASCADE"),
        nullable=False,
    )
    message_id: Mapped[str | None] = mapped_column(String(100), unique=True)
    query_text: Mapped[str | None] = mapped_column(Text)
    image_url: Mapped[str | None] = mapped_column(Text)
    # base64 image for direct web uploads — kept short-term, cleared after processing
    image_b64: Mapped[str | None] = mapped_column(Text)
    image_media_type: Mapped[str | None] = mapped_column(String(50))
    # Set when the request arrives with a photo and never cleared, unlike
    # image_b64, so lists can show it without loading the photo.
    has_image: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    response_text: Mapped[str | None] = mapped_column(Text)
    status: Mapped[AdvisoryStatus] = mapped_column(
        SAEnum(AdvisoryStatus), default=AdvisoryStatus.pending, nullable=False
    )
    channel: Mapped[str] = mapped_column(String(20), default="whatsapp", nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
    # Set each time a worker claims the row. The stuck-job cleanup uses this,
    # not updated_at, which does not move when a retry writes the same status.
    processing_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    # Relationship — lets us do advisory.farmer without a separate query
    farmer: Mapped["Farmer"] = relationship(  # noqa: F821
        "Farmer",
        back_populates="advisory_requests",
        foreign_keys=[farmer_phone],
    )

    __table_args__ = (
        # A farmer's history, newest first.
        Index("ix_advisory_farmer_phone_created_at", "farmer_phone", "created_at"),
        Index("ix_advisory_farmer_phone_status", "farmer_phone", "status"),
        Index("ix_advisory_created_at", "created_at"),
        # The cleanup jobs look rows up by status.
        Index("ix_advisory_status_updated_at", "status", "updated_at"),
        CheckConstraint("channel IN ('web', 'whatsapp')", name="channel"),
    )