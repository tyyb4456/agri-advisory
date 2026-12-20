# app/schemas/field.py

import uuid
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, model_validator

from app.schemas.types import AreaHa, Crop, Latitude, Longitude, Name, Phone, ShortText


class FieldCreate(BaseModel):
    farmer_phone: Phone
    name: Name
    crop_type: Crop
    area_ha: Optional[AreaHa] = None
    latitude: Optional[Latitude] = None
    longitude: Optional[Longitude] = None
    soil_type: Optional[ShortText] = None
    irrigation_method: Optional[ShortText] = None

    @model_validator(mode="after")
    def location_needs_both_values(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Give both latitude and longitude, or neither")
        return self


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
