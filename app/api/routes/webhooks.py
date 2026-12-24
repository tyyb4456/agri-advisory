# app/api/routes/webhooks.py
"""
WhatsApp webhook: the single entry point for all farmer messages.

Every message in a webhook is saved as its own row in whatsapp_messages, for
registered and unregistered farmers alike, and a worker is woken for each
farmer. The worker answers one farmer's messages one at a time, in the order
they were written, through the conversational agent. The agent handles
onboarding and advice, reads or writes the profile, inspects crop photos and
fetches the weather.

Unsupported types such as voice notes get a short notice. Reactions and system
messages are recorded without a reply. Delivery receipts never get a reply;
a failed delivery of one of our replies is logged and recorded.
"""

import hashlib
import hmac
import json
import logging
from fastapi import APIRouter, Request, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db
from app.core.config import settings
from app.core.logs import mask_phone, message_ref
from app.core.time import utcnow
from app.models.contact import Contact
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.schemas.types import normalize_phone
from app.services.whatsapp import (
    STOPPED_MARKETING,
    extract_failed_deliveries,
    extract_messages,
)
from app.tasks.advisory_tasks import process_farmer_messages

logger = logging.getLogger(__name__)
router = APIRouter()

# Meta's challenge is a short number; anything long is not from Meta.
MAX_CHALLENGE_LENGTH = 100


# ── WhatsApp webhook verification (GET) ───────────────────────
@router.get("/webhook")
async def verify_whatsapp_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
):
    """
    Meta calls this GET when you register the webhook URL.
    Must echo hub.challenge, as plain text, to prove server ownership.
    """
    expected = settings.WHATSAPP_VERIFY_TOKEN
    if not (
        hub_mode == "subscribe"
        and expected   # a blank setting must never match a blank token
        and hmac.compare_digest((hub_verify_token or "").encode(), expected.encode())
    ):
        raise HTTPException(status_code=403, detail="Verification failed")
    if not hub_challenge or len(hub_challenge) > MAX_CHALLENGE_LENGTH:
        raise HTTPException(status_code=400, detail="Missing or invalid hub.challenge")
    return PlainTextResponse(hub_challenge)


def _has_valid_signature(body: bytes, header: str | None) -> bool:
    """Meta signs the raw request body with the app secret."""
    secret = settings.WHATSAPP_APP_SECRET
    if not secret:
        logger.error("WHATSAPP_APP_SECRET is not set, so every message is rejected")
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest((header or "").encode(), expected.encode())


# ── Main WhatsApp webhook (POST) ──────────────────────────────
@router.post("/webhook")
async def receive_whatsapp(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    # ── 1. Check it came from Meta, then parse ────────────────
    body = await request.body()
    if not _has_valid_signature(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403, detail="Invalid signature")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc

    # ── 2. Delivery failures of our own replies ───────────────
    await _record_failed_deliveries(payload, db)

    # ── 3. Save every message, each on its own ────────────────
    # A failure loses nothing: saved messages are skipped as duplicates when
    # Meta resends the payload after our 503, and the failed one is saved then.
    problems = 0
    to_wake: list[str] = []
    for message in extract_messages(payload):
        try:
            if await _store_message(message, db) and message["from_number"] not in to_wake:
                to_wake.append(message["from_number"])
        except Exception:
            problems += 1
            logger.exception(f"Could not save WhatsApp message {message_ref(message['message_id'])}")
            try:
                await db.rollback()
            except Exception:
                logger.exception("Rollback failed")

    # ── 4. Wake one worker per farmer ─────────────────────────
    for phone in to_wake:
        try:
            process_farmer_messages.delay(phone)
        except Exception as exc:
            problems += 1
            logger.error(f"Could not queue messages from {mask_phone(phone)}: {exc}")

    if problems:
        # Meta sends the whole payload again; nothing is answered twice.
        raise HTTPException(status_code=503, detail="Could not queue every message")
    return {"status": "ok"}


async def _store_message(message: dict, db: AsyncSession) -> bool:
    """
    Save one message. Returns True if it still needs a worker.

    A message seen before is not saved again; if it is still waiting, the
    caller wakes the worker again, because the last attempt may have failed
    to queue.
    """
    ignored = message["kind"] == "ignored"
    row = WhatsAppMessage(
        message_id=message["message_id"],
        phone=message["from_number"],
        kind=message["kind"],
        text=message.get("text"),
        image_url=message.get("image_url"),
        latitude=message.get("latitude"),
        longitude=message.get("longitude"),
        sent_at=message["sent_at"],
        status=MessageStatus.ignored if ignored else MessageStatus.queued,
    )
    db.add(row)
    try:
        await db.commit()
        return not ignored
    except IntegrityError:
        await db.rollback()

    status = await db.scalar(
        select(WhatsAppMessage.status).where(
            WhatsAppMessage.message_id == message["message_id"]
        )
    )
    if status is None:
        raise RuntimeError(f"Message {message_ref(message['message_id'])} could not be saved")
    return status in (MessageStatus.queued, MessageStatus.processing)


async def _record_failed_deliveries(payload, db: AsyncSession):
    """Log failed deliveries and mark the message we were answering as failed."""
    for failure in extract_failed_deliveries(payload):
        logger.warning(
            f"WhatsApp could not deliver message {message_ref(failure['message_id'])} "
            f"to {mask_phone(failure['recipient'])}: {failure['error']}"
        )
        if not failure["message_id"]:
            continue
        try:
            await db.execute(
                update(WhatsAppMessage)
                .where(WhatsAppMessage.reply_wamid == failure["message_id"])
                .values(
                    status=MessageStatus.failed,
                    error=f"delivery failed: {failure['error']}",
                )
            )
            if STOPPED_MARKETING in failure["codes"]:
                # The same as REPORT OFF.
                await db.execute(
                    update(Contact)
                    .where(Contact.phone == normalize_phone(str(failure["recipient"])))
                    .values(weekly_report=False, weekly_report_at=utcnow())
                )
            await db.commit()
        except Exception:
            # Only bookkeeping: never make Meta resend the payload for it.
            logger.exception("Could not record a failed delivery")
            await db.rollback()
