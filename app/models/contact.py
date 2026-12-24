# app/models/contact.py

from datetime import datetime

from sqlalchemy import Boolean, Integer, String, false
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime


class Contact(Base):
    """
    What one phone number was told and chose, registered or not.

    Weekly reports are off until the person asks for them: Meta requires an opt-in.
    """

    __tablename__ = "contacts"

    phone: Mapped[str] = mapped_column(String(20), primary_key=True)
    # The version of the privacy notice they got. 0 means none.
    notice_version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    notice_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    weekly_report: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # When they last switched reports on or off: the proof of the opt-in.
    weekly_report_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
