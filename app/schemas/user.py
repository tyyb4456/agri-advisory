import uuid
from datetime import datetime
from typing import Annotated
from pydantic import AfterValidator, BaseModel, EmailStr
from app.models.user import UserRole
from app.schemas.types import Phone

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_BYTES = 72  # bcrypt ignores everything after this


def _check_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must have at least {MIN_PASSWORD_LENGTH} characters")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_BYTES} bytes long")
    return password


class UserCreate(BaseModel):
    email: EmailStr
    password: Annotated[str, AfterValidator(_check_password)]
    phone_number: Phone | None = None
    role: UserRole = UserRole.farmer

class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    phone_number: str | None
    role: UserRole
    is_active: bool
    created_at: datetime
    model_config = {"from_attributes": True}

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse