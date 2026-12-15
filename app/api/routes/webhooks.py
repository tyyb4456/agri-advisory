# app/api/v1/webhooks.py
"""
WhatsApp webhook — single entry point for all farmer messages.

Every message is handled by the same conversational agent. The agent decides
whether the farmer needs onboarding or an advisory, and calls tools to read or
write the profile, inspect crop photos, and fetch weather/field health.

Routing here is only about storage:
  - unregistered farmer → run an agent turn without creating an AdvisoryRequest
  - registered farmer   → persist an AdvisoryRequest, then run an agent turn
"""

import logging
from fastapi import APIRouter, Request, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.dependencies import get_db, get_redis
from app.core.config import settings
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.services.whatsapp import extract_message_from_payload
from app.tasks.advisory_tasks import (
    process_advisory_request,
    process_whatsapp_message,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# How long a message ID is remembered. The key starts with the short TTL and is
# extended once the message is queued, so a crash in between cannot block
# WhatsApp's redelivery for a whole day.
DEDUPE_PENDING_TTL = 60
DEDUPE_TTL = 86400


# ── WhatsApp webhook verification (GET) ───────────────────────
@router.get("/webhook")
async def verify_whatsapp_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
):
    """
    Meta calls this GET when you register the webhook URL.
    Must echo hub.challenge to prove server ownership.
    """
    if hub_mode == "subscribe" and hub_verify_token == settings.WHATSAPP_VERIFY_TOKEN:
        return int(hub_challenge)
    raise HTTPException(status_code=403, detail="Verification failed")


# ── Main WhatsApp webhook (POST) ──────────────────────────────
@router.post("/webhook")
async def receive_whatsapp(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis=Depends(get_redis),
):
    payload = await request.json()

    # ── 1. Parse message ──────────────────────────────────────
    # Try real WhatsApp Cloud API format first.
    # extract_message_from_payload handles text / image / location.
    message = extract_message_from_payload(payload)

    # Fall back to our local test/dev format:
    # { "message_id": "...", "from": "+92...", "text": "...",
    #   "image_url": "...", "latitude": 31.5, "longitude": 74.3 }
    if not message:
        message_id   = payload.get("message_id")
        farmer_phone = payload.get("from")
        if message_id and farmer_phone:
            lat = payload.get("latitude")
            lng = payload.get("longitude")
            mtype = (
                "location" if (lat is not None and lng is not None)
                else "image"  if payload.get("image_url")
                else "text"
            )
            message = {
                "message_id":  message_id,
                "from_number": farmer_phone,
                "type":        mtype,
                "text":        payload.get("text"),
                "image_url":   payload.get("image_url"),
                "latitude":    float(lat) if lat is not None else None,
                "longitude":   float(lng) if lng is not None else None,
            }

    # Delivery receipts, read receipts, status callbacks — always 200
    if not message:
        return {"status": "ok"}

    # ── 2. Idempotency ────────────────────────────────────────
    # Redis guard covers messages that never create an AdvisoryRequest
    # (unregistered farmers). The DB check still protects advisories.
    dedupe_key = f"whatsapp:processed:{message['message_id']}"
    if not await redis.set(dedupe_key, "1", nx=True, ex=DEDUPE_PENDING_TTL):
        return {"status": "ok", "note": "already processed"}

    try:
        result = await _queue_message(message, db)
    except Exception as exc:
        # Forget the message and return an error so WhatsApp sends it again.
        logger.exception(f"Could not queue message {message['message_id']}")
        try:
            await redis.delete(dedupe_key)
        except Exception as redis_exc:
            logger.error(f"Could not release {dedupe_key}: {redis_exc}")
        raise HTTPException(status_code=503, detail="Could not queue message") from exc

    try:
        await redis.expire(dedupe_key, DEDUPE_TTL)
    except Exception as exc:
        # Already queued, so do not report an error and trigger a resend.
        logger.warning(f"Could not extend {dedupe_key}: {exc}")
    return result


async def _queue_message(message: dict, db: AsyncSession) -> dict:
    """Store the message if the farmer is registered, then queue an agent turn."""
    message_id   = message["message_id"]
    farmer_phone = message["from_number"]
    text         = message.get("text") or ""
    image_url    = message.get("image_url")
    latitude     = message.get("latitude")
    longitude    = message.get("longitude")
    msg_type     = message.get("type", "text")   # "text" | "image" | "location"

    existing = (
        await db.execute(
            select(AdvisoryRequest.id, AdvisoryRequest.status).where(
                AdvisoryRequest.message_id == message_id
            )
        )
    ).one_or_none()
    if existing:
        if existing.status != AdvisoryStatus.pending:
            return {"status": "ok", "note": "already processed"}
        # Saved earlier, but queueing failed. A duplicate job is harmless
        # because the task lets only one worker claim the row.
        process_advisory_request.delay(
            str(existing.id), latitude=latitude, longitude=longitude
        )
        return {"status": "ok", "flow": "advisory", "advisory_id": str(existing.id)}

    # ── 3. One agent handles onboarding and advice ────────────
    registered = await db.scalar(
        select(Farmer.id).where(
            Farmer.phone_number == farmer_phone,
            Farmer.is_active == True,
        )
    )

    if not registered:
        process_whatsapp_message.delay(
            phone=farmer_phone,
            text=text,
            image_url=image_url,
            latitude=latitude,
            longitude=longitude,
        )
        return {"status": "ok", "flow": "chat"}

    # Location messages from registered farmers are passed to the agent so it
    # can save the field location and acknowledge it.
    if msg_type == "location":
        query_text = f"[Farmer shared live location: {latitude}, {longitude}]"
    else:
        query_text = text or None

    advisory = AdvisoryRequest(
        farmer_phone=farmer_phone,
        message_id=message_id,
        query_text=query_text,
        image_url=image_url,
        channel="whatsapp",
        status=AdvisoryStatus.pending,
    )
    db.add(advisory)
    await db.commit()
    await db.refresh(advisory)

    process_advisory_request.delay(
        str(advisory.id),
        latitude=latitude,
        longitude=longitude,
    )

    return {
        "status":      "ok",
        "flow":        "advisory",
        "advisory_id": str(advisory.id),
    }


# ── Status polling (dashboard / tests) ───────────────────────
@router.get("/advisory/{advisory_id}")
async def get_advisory_status(
    advisory_id: str,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(AdvisoryRequest).where(AdvisoryRequest.id == advisory_id)
    )
    advisory = result.scalar_one_or_none()
    if not advisory:
        raise HTTPException(status_code=404, detail="Not found")

    return {
        "id":            str(advisory.id),
        "status":        advisory.status,
        "response_text": advisory.response_text,
        "created_at":    advisory.created_at,
    }