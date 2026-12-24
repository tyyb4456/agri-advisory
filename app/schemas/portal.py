# app/schemas/portal.py
"""Requests and answers of the farmer portal. No request names the farmer: the token does."""

import re
from typing import Annotated, Optional

from pydantic import AfterValidator, BaseModel, StringConstraints, model_validator

from app.schemas.farmer import FarmerResponse
from app.schemas.types import (
    AreaHa,
    Crop,
    CropProfile,
    Language,
    Latitude,
    Longitude,
    Name,
    Phone,
    QueryText,
    ShortText,
)


def _pakistani(phone: str) -> str:
    # Codes cost money, and other countries are a known way to abuse them.
    if not re.fullmatch(r"\+92[0-9]{10}", phone):
        raise ValueError("Only phone numbers from Pakistan can log in")
    return phone


LoginPhone = Annotated[Phone, AfterValidator(_pakistani)]


class CodeRequest(BaseModel):
    phone_number: LoginPhone


class CodeCheck(BaseModel):
    phone_number: LoginPhone
    code: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{6}$")]


class LoginResult(BaseModel):
    """
    A registered farmer gets access_token. Anybody else gets registration_token,
    which only opens POST /portal/me.
    """

    registered: bool
    access_token: str | None = None
    registration_token: str | None = None
    token_type: str = "bearer"


class Registration(BaseModel):
    name: Name
    village: Optional[Name] = None
    district: Optional[Name] = None
    preferred_language: Language = "ur"
    crop_profile: Optional[CropProfile] = None


class RegistrationResult(BaseModel):
    access_token: str
    token_type: str = "bearer"
    farmer: FarmerResponse


class ProfileUpdate(BaseModel):
    """Only the given values change. The phone number cannot be changed."""

    # Not Optional: they may be left out, but not set to null.
    name: Name = None
    preferred_language: Language = None
    village: Optional[Name] = None
    district: Optional[Name] = None
    crop_profile: Optional[CropProfile] = None


class _Location(BaseModel):
    latitude: Optional[Latitude] = None
    longitude: Optional[Longitude] = None

    @model_validator(mode="after")
    def location_needs_both_values(self):
        given = {"latitude", "longitude"} & self.model_fields_set
        if len(given) == 1 or (self.latitude is None) != (self.longitude is None):
            raise ValueError("Give both latitude and longitude, or neither")
        return self


class NewField(_Location):
    name: Name
    crop_type: Crop
    area_ha: Optional[AreaHa] = None
    soil_type: Optional[ShortText] = None
    irrigation_method: Optional[ShortText] = None


class FieldUpdate(_Location):
    name: Name = None
    crop_type: Crop = None
    area_ha: Optional[AreaHa] = None
    soil_type: Optional[ShortText] = None
    irrigation_method: Optional[ShortText] = None


class Question(BaseModel):
    query_text: QueryText
