import uuid
from datetime import datetime
from sqlalchemy import Boolean, CheckConstraint, Enum as SAEnum, Integer, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.core.time import utcnow
from app.models import Base
from app.models.types import UTCDateTime
from app.schemas.types import E164_SQL
import enum

class UserRole(str, enum.Enum):
    farmer = "farmer"
    extension_worker = "extension_worker"
    admin = "admin"

class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    phone_number: Mapped[str | None] = mapped_column(String(20), unique=True)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(SAEnum(UserRole), default=UserRole.farmer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Tokens carry this number. Raising it ends every session of the user.
    token_version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint(
            f"phone_number ~ '{E164_SQL}'", name="phone_e164"
        ).ddl_if(dialect="postgresql"),
    )