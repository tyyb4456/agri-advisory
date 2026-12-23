# app/api/routes/detections.py

import base64
import logging
import uuid
from typing import Annotated

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.queueing import check_web_usage, queue_web_advisory
from app.core.dependencies import get_db, get_redis, require_farmer_portal
from app.core.rate_limit import disease_scan_limit, poll_limit
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.schemas.types import MAX_QUERY_LENGTH, Phone
from app.services.images import MAX_IMAGE_BYTES, NotAPhoto, check_photo

router = APIRouter()
logger = logging.getLogger(__name__)

CHUNK_BYTES = 64 * 1024


async def read_limited(upload: UploadFile, limit: int = MAX_IMAGE_BYTES) -> bytes:
    """
    Read an upload in chunks and stop as soon as it passes the limit.

    Starlette has already saved the upload to a temporary file by now, so this
    limits memory, not the upload itself. A proxy limit is needed for that.
    """
    data = bytearray()
    while chunk := await upload.read(CHUNK_BYTES):
        data += chunk
        if len(data) > limit:
            raise HTTPException(status_code=413, detail="Image too large (max 10 MB)")
    return bytes(data)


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
    is 404. Rate-limited to cap the cost of the analysis.
    """
    img_bytes = await read_limited(image)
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


@router.get(
    "/scan/{advisory_id}",
    dependencies=[Depends(require_farmer_portal), Depends(poll_limit)],
)
async def get_scan_result(
    advisory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """Poll for the result of a disease scan. Anyone with the ID may read it."""
    result = await db.execute(
        select(
            AdvisoryRequest.id,
            AdvisoryRequest.status,
            AdvisoryRequest.response_text,
            AdvisoryRequest.channel,
            AdvisoryRequest.created_at,
            AdvisoryRequest.has_image,
        )
        .where(AdvisoryRequest.id == advisory_id)
    )
    row = result.one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Scan not found")

    return {
        "id":            str(row.id),
        "status":        row.status,
        "response_text": row.response_text,
        "channel":       row.channel,
        "created_at":    row.created_at.isoformat(),
        "has_image":     row.has_image,
    }
