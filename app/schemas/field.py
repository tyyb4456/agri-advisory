# app/schemas/field.py

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel


class FieldResponse(BaseModel):
    id: uuid.UUID
    farmer_phone: str
    name: str
    crop_type: str
    area_ha: Optional[float]
    latitude: Optional[float]
    longitude: Optional[float]
    soil_type: Optional[str]
    irrigation_method: Optional[str]
    # Field health is not measured. The names stay for the frontends.
    ndvi_score: None = None
    ndvi_updated_at: None = None
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}
