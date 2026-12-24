# app/models/treatment.py

import uuid
from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime
from app.schemas.types import CROPS

STATUSES = ("draft", "approved", "retired")
# "other" is not a crop anybody can approve a dose for.
TREATED_CROPS = tuple(crop for crop in CROPS if crop != "other")


class Treatment(Base):
    """
    One treatment with its dose. Only approved rows ever reach a farmer.

    A row is imported as a draft, and an admin approves it with the name of the
    expert who checked it. The content never changes after the import: to correct
    a row, retire it and import a new one. So the text a farmer got can always be
    traced to its source and its reviewer.
    """

    __tablename__ = "treatments"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    crop: Mapped[str] = mapped_column(String(50), nullable=False)
    problem: Mapped[str] = mapped_column(String(100), nullable=False)
    # Other names of the same problem, to match the diagnosis of a photo.
    aliases: Mapped[list | None] = mapped_column(JSONB)
    product: Mapped[str] = mapped_column(String(150), nullable=False)
    dose_ur: Mapped[str] = mapped_column(String(300), nullable=False)
    dose_en: Mapped[str] = mapped_column(String(300), nullable=False)
    # Between the last spray and the harvest.
    waiting_days: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(200), nullable=False)
    source_date: Mapped[date] = mapped_column(Date, nullable=False)

    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    imported_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    # The expert, in words. approved_by is the admin who pressed the button.
    reviewer: Mapped[str | None] = mapped_column(String(150))
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    retired_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (
        Index("ix_treatments_crop_status", "crop", "status"),
        # One approved dose for the same crop, problem and product.
        Index(
            "ix_treatments_one_approved", "crop", "problem", "product", unique=True,
            postgresql_where=text("status = 'approved'"),
            sqlite_where=text("status = 'approved'"),
        ),
        CheckConstraint(f"crop IN {TREATED_CROPS}", name="crop"),
        CheckConstraint(f"status IN {STATUSES}", name="status"),
        CheckConstraint("waiting_days >= 0", name="waiting_days"),
        CheckConstraint(
            "status <> 'approved' OR (approved_at IS NOT NULL AND reviewer IS NOT NULL)",
            name="reviewed",
        ),
    )
