# app/schemas/farmer.py

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel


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
