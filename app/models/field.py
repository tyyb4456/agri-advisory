# app/models/field.py

import uuid
from datetime import datetime
from sqlalchemy import Boolean, CheckConstraint, Float, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime
from app.schemas.types import CROPS, MAX_AREA_HA


class Field(Base):
    __tablename__ = "fields"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    farmer_phone: Mapped[str] = mapped_column(
        String(20), ForeignKey("farmers.phone_number", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    crop_type: Mapped[str] = mapped_column(String(50), nullable=False)
    area_ha: Mapped[float | None] = mapped_column(Float)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    soil_type: Mapped[str | None] = mapped_column(String(50))
    irrigation_method: Mapped[str | None] = mapped_column(String(50))
    extra_data: Mapped[dict | None] = mapped_column(JSONB)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    # Never read, but keep it: it tells SQLAlchemy to insert a new farmer before
    # their field. Without it the order depends on the names of the classes.
    farmer: Mapped["Farmer"] = relationship("Farmer")  # noqa: F821

    __table_args__ = (
        Index("ix_fields_farmer_phone_active", "farmer_phone", "is_active"),
        Index("ix_fields_lat_lng", "latitude", "longitude"),
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude"),
        CheckConstraint(
            "(latitude IS NULL) = (longitude IS NULL)", name="location_complete"
        ),
        CheckConstraint(f"area_ha > 0 AND area_ha <= {MAX_AREA_HA}", name="area"),
        CheckConstraint(
            "crop_type IN (" + ", ".join(f"'{c}'" for c in CROPS) + ")", name="crop"
        ),
    )