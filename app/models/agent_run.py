# app/models/agent_run.py

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime


class AgentRun(Base):
    """
    The cost and speed of one attempt to answer a message, also a failed one.

    It holds no farmer data on purpose: no phone, message id or text.
    """

    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    has_photo: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # A retry that used the diagnosis of an earlier attempt.
    photo_reused: Mapped[bool] = mapped_column(Boolean, nullable=False)
    calls: Mapped[int] = mapped_column(Integer, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    # Download and analysis together. Null without a photo.
    photo_ms: Mapped[int | None] = mapped_column(Integer)
    total_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    # "answered", "rewritten" or "blocked" (the reply check), or the type of the error.
    outcome: Mapped[str] = mapped_column(String(60), nullable=False)

    __table_args__ = (
        Index("ix_agent_runs_created_at", "created_at"),
        CheckConstraint("channel IN ('web', 'whatsapp')", name="channel"),
    )
