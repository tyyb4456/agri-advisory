# app/api/routes/detections.py
"""The diagnoses of crop photos, for extension workers. The photos are not stored."""

import uuid
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db, require_extension_worker
from app.core.time import utcnow
from app.models.detection import Detection
from app.schemas.detection import DetectionResponse
from app.schemas.types import MAX_PAGE, Phone

router = APIRouter()

@router.get(
    "/",
    response_model=list[DetectionResponse],
    dependencies=[Depends(require_extension_worker)],
)
async def list_detections(
    db: AsyncSession = Depends(get_db),
    phone: Phone | None = Query(default=None),
    has_disease: bool | None = Query(default=None),
    severity: Literal["none", "mild", "moderate", "severe"] | None = Query(default=None),
    confidence: Literal["low", "medium", "high"] | None = Query(default=None),
    days: int = Query(default=30, ge=1, le=366),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
):
    """The diagnoses of crop photos, newest first, also of people who are not registered."""
    query = select(Detection).where(Detection.created_at >= utcnow() - timedelta(days=days))
    for column, value in (
        (Detection.farmer_phone, phone), (Detection.has_disease, has_disease),
        (Detection.severity, severity), (Detection.confidence, confidence),
    ):
        if value is not None:
            query = query.where(column == value)
    result = await db.scalars(
        query.order_by(Detection.created_at.desc(), Detection.id).limit(limit).offset(offset)
    )
    return result.all()


@router.get(
    "/{detection_id}",
    response_model=DetectionResponse,
    dependencies=[Depends(require_extension_worker)],
)
async def get_detection(detection_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    detection = await db.get(Detection, detection_id)
    if detection is None:
        raise HTTPException(status_code=404, detail="Detection not found")
    return detection
