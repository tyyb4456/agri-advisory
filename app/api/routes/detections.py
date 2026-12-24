# app/api/routes/detections.py

import base64
import logging
import uuid
from datetime import timedelta
from typing import Annotated, Literal

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.queueing import check_web_usage, queue_web_advisory
from app.api.uploads import read_limited
from app.core.dependencies import get_db, get_redis, require_extension_worker, require_farmer_portal
from app.core.rate_limit import disease_scan_limit
from app.core.time import utcnow
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.detection import Detection
from app.models.farmer import Farmer
from app.schemas.detection import DetectionResponse
from app.schemas.types import MAX_PAGE, MAX_QUERY_LENGTH, Phone
from app.services.images import MAX_IMAGE_BYTES, NotAPhoto, check_photo

router = APIRouter()
logger = logging.getLogger(__name__)

@router.post(
    "/scan",
    dependencies=[Depends(require_farmer_portal), Depends(disease_scan_limit)],
)
async def scan_crop_image(
    request: Request,
    farmer_phone: Annotated[Phone, Form()],
    image: Annotated[UploadFile, File()],
    query_text: Annotated[str, Form(max_length=MAX_QUERY_LENGTH)] = "",
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
):
    """
    Accepts a crop photo and a farmer phone number for AI disease analysis.

    The photo must really be a JPEG, PNG or WebP image; the type the browser
    claims is ignored. The farmer must be registered and active, or the answer
    is 404. Rate-limited to cap the cost of the analysis. Poll the result at
    /advisory/farmer/{phone}/{id}.
    """
    img_bytes = await read_limited(image, MAX_IMAGE_BYTES, "Image too large (max 10 MB)")
    try:
        media_type = check_photo(img_bytes)
    except NotAPhoto as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    farmer = await db.scalar(
        select(Farmer.id).where(
            Farmer.phone_number == farmer_phone,
            Farmer.is_active == True,
        )
    )
    if not farmer:
        raise HTTPException(status_code=404, detail="Farmer not found.")

    await check_web_usage(farmer_phone, redis)

    advisory = AdvisoryRequest(
        farmer_phone=farmer_phone,
        message_id=None,
        query_text=query_text.strip() or "Please analyze this crop photo for disease",
        image_url=None,
        image_b64=base64.b64encode(img_bytes).decode("utf-8"),
        image_media_type=media_type,
        has_image=True,
        channel="web",
        status=AdvisoryStatus.pending,
    )
    db.add(advisory)
    await db.commit()

    await queue_web_advisory(advisory, db)

    logger.info(f"Disease scan enqueued: {advisory.id}")

    return {
        "id":      str(advisory.id),
        "status":  "pending",
        "message": "Image received. Analysis in progress (~15–20 seconds).",
    }


# ── For extension workers ─────────────────────────────────────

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
