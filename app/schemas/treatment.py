# app/schemas/treatment.py

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field

from app.core.time import in_pakistan, utcnow
from app.models.treatment import TREATED_CROPS
from app.schemas.types import Crop, Name, line


def _treated_crop(crop: str) -> str:
    if crop not in TREATED_CROPS:
        raise ValueError(f"crop must be one of: {', '.join(TREATED_CROPS)}")
    return crop


def _past(value: date) -> date:
    if value > in_pakistan(utcnow()).date():
        raise ValueError("source_date is in the future")
    return value


def _names(value):
    """'stripe rust; yellow stripe rust' as a list."""
    if isinstance(value, str):
        return [name.strip() for name in value.split(";") if name.strip()]
    return value


class TreatmentRow(BaseModel):
    """One line of the CSV file. Every column must be there; only aliases may be blank."""

    model_config = {"extra": "forbid"}

    crop: Annotated[Crop, AfterValidator(_treated_crop)]
    problem: Annotated[Name, AfterValidator(str.lower)]
    aliases: Annotated[list[Name], BeforeValidator(_names), Field(max_length=20)]
    product: line(150)
    dose_ur: line(300)
    dose_en: line(300)
    waiting_days: Annotated[int, Field(ge=0, le=365)]
    source: line(200)
    source_date: Annotated[date, AfterValidator(_past)]


class TreatmentApproval(BaseModel):
    """Who checked the row, for example "Dr. A. Khan, agronomist, Faisalabad"."""

    reviewer: line(150)


class TreatmentResponse(BaseModel):
    id: uuid.UUID
    crop: str
    problem: str
    aliases: list[str] | None
    product: str
    dose_ur: str
    dose_en: str
    waiting_days: int
    source: str
    source_date: date
    status: Literal["draft", "approved", "retired"]
    imported_by: uuid.UUID | None
    created_at: datetime
    reviewer: str | None
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    retired_at: datetime | None

    model_config = {"from_attributes": True}
