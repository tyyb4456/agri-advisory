# app/schemas/farmer.py

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel

from app.schemas.types import CropProfile, Language, Name, Phone


class FarmerCreate(BaseModel):
    phone_number: Phone
    name: Name
    village: Optional[Name] = None
    district: Optional[Name] = None
    preferred_language: Language = "ur"
    crop_profile: Optional[CropProfile] = None


class FarmerResponse(BaseModel):
    id: uuid.UUID
    phone_number: str
    name: str
    village: Optional[str]
    district: Optional[str]
    preferred_language: str
    crop_profile: Optional[dict]
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}
