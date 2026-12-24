# app/schemas/detection.py

import uuid
from datetime import datetime

from pydantic import BaseModel


class DetectionResponse(BaseModel):
    """The checked diagnosis of one photo. The photo itself is never stored."""

    id: uuid.UUID
    farmer_phone: str
    channel: str
    has_disease: bool | None
    disease_name: str | None
    confidence: str | None
    severity: str | None
    # The whole diagnosis, with the symptoms and the description.
    diagnosis: dict | None
    model: str | None
    advisory_request_id: uuid.UUID | None
    created_at: datetime

    model_config = {"from_attributes": True}
