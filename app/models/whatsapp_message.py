# app/models/whatsapp_message.py

import enum
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Enum as SAEnum,
    Float,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base


class MessageStatus(str, enum.Enum):
    queued     = "queued"       # waiting for a worker, or for its retry time
    processing = "processing"   # a worker is on it
    answered   = "answered"     # the answer or notice was accepted by WhatsApp
    failed     = "failed"       # gave up; the apology was sent or the reason is in error
    ignored    = "ignored"      # reactions and system messages: no reply on purpose


class WhatsAppMessage(Base):
    """
    One incoming WhatsApp message, from a registered farmer or not.

    The rows of one phone number are that farmer's queue: a worker always takes
    the oldest unfinished one, so replies go out in order.
    """

    __tablename__ = "whatsapp_messages"

    # An increasing id breaks ties between messages sent in the same second.
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    message_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    # text | image | location | unsupported | ignored
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    text: Mapped[str | None] = mapped_column(Text)
    image_url: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    # When the farmer sent it, from Meta's timestamp. Used for the order.
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    status: Mapped[MessageStatus] = mapped_column(
        SAEnum(MessageStatus, name="whatsapp_message_status"),
        default=MessageStatus.queued,
        nullable=False,
    )
    agent_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    send_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime)

    # answer | notice | apology. Saved before sending, so a send retry never
    # runs the agent again.
    reply_kind: Mapped[str | None] = mapped_column(String(20))
    reply_text: Mapped[str | None] = mapped_column(Text)
    reply_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Meta's id for our reply, to match later delivery failures.
    reply_wamid: Mapped[str | None] = mapped_column(String(100))
    error: Mapped[str | None] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    __table_args__ = (
        Index("ix_whatsapp_messages_phone_status", "phone", "status"),
        Index("ix_whatsapp_messages_status_updated_at", "status", "updated_at"),
        Index("ix_whatsapp_messages_reply_wamid", "reply_wamid"),
    )
