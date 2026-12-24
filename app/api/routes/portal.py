# app/api/routes/portal.py
"""
The farmer portal. Everything here is 404 until login is switched on, which needs
FARMER_PORTAL_ENABLED and WHATSAPP_LOGIN_TEMPLATE.

    POST /portal/login/code      a code comes by WhatsApp
    POST /portal/login/verify    the code opens a session

Every other route takes the farmer from the token and never from the request, so
a farmer reaches only their own data. What belongs to somebody else is 404.
"""

import base64
import logging
import uuid
from typing import Annotated

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from redis.exceptions import RedisError
from sqlalchemy import desc, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.queueing import check_web_usage, queue_web_advisory
from app.api.uploads import read_limited
from app.core.dependencies import (
    get_current_farmer,
    get_db,
    get_redis,
    get_registration_phone,
    require_farmer_portal,
)
from app.core.rate_limit import (
    add_field_limit,
    count_login_code,
    disease_scan_limit,
    farmer_read_limit,
    login_code_limit,
    login_verify_limit,
    poll_limit,
    unavailable,
    web_question_limit,
)
from app.core.security import create_farmer_token, create_registration_token
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.models.field import Field
from app.schemas.advisory import AdvisoryDetail, AdvisoryHistoryItem
from app.schemas.farmer import FarmerResponse
from app.schemas.field import FieldResponse
from app.schemas.portal import (
    CodeCheck,
    CodeRequest,
    FieldUpdate,
    LoginResult,
    NewField,
    ProfileUpdate,
    Question,
    Registration,
    RegistrationResult,
)
from app.schemas.types import MAX_QUERY_LENGTH
from app.services import login
from app.services.images import MAX_IMAGE_BYTES, NotAPhoto, check_photo
from app.tasks.login_tasks import WAIT_IN_QUEUE_SECONDS, send_login_code

router = APIRouter(dependencies=[Depends(require_farmer_portal)])
logger = logging.getLogger(__name__)

# Enough for any farmer, and it stops a script from filling the table.
MAX_FIELDS = 50
ALREADY_REGISTERED = "This phone number is already registered. Log in instead."


# ── Login ─────────────────────────────────────────────────────

@router.post("/login/code", status_code=202, dependencies=[Depends(login_code_limit)])
async def request_code(payload: CodeRequest, redis: aioredis.Redis = Depends(get_redis)):
    """
    Sends a code by WhatsApp. The answer is the same for every number, and the
    database is not asked, so it does not show who is registered.
    """
    await count_login_code(redis, payload.phone_number)
    try:
        send_login_code.apply_async(args=[payload.phone_number], expires=WAIT_IN_QUEUE_SECONDS)
    except Exception as exc:
        raise unavailable(exc) from exc
    return {
        "message": "If this number has WhatsApp, a code is on its way.",
        "expires_in": login.CODE_SECONDS,
    }


@router.post(
    "/login/verify", response_model=LoginResult, dependencies=[Depends(login_verify_limit)]
)
async def verify_code(
    payload: CodeCheck,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
):
    """
    A code works once. After 5 wrong tries it is gone and a new one is needed. A
    wrong, old or missing code always gets the same answer.
    """
    try:
        correct = await login.use_code(redis, payload.phone_number, payload.code)
    except (RedisError, OSError) as exc:
        raise unavailable(exc) from exc
    if not correct:
        raise HTTPException(status_code=401, detail="Wrong or expired code")

    farmer = await _find_farmer(db, payload.phone_number)
    if farmer is not None and farmer.is_active:
        return LoginResult(registered=True, access_token=create_farmer_token(farmer))
    return LoginResult(
        registered=False, registration_token=create_registration_token(payload.phone_number)
    )


@router.post("/logout", status_code=204)
async def logout(farmer=Depends(get_current_farmer), db: AsyncSession = Depends(get_db)):
    """Ends every session of this farmer, on all devices."""
    await db.execute(
        update(Farmer)
        .where(Farmer.id == farmer.id)
        .values(token_version=Farmer.token_version + 1)
    )
    await db.commit()


# ── The farmer ────────────────────────────────────────────────

async def _find_farmer(db: AsyncSession, phone: str) -> Farmer | None:
    return await db.scalar(select(Farmer).where(Farmer.phone_number == phone))


@router.post("/me", response_model=RegistrationResult, status_code=201)
async def register(
    payload: Registration,
    phone: str = Depends(get_registration_phone),
    db: AsyncSession = Depends(get_db),
):
    """
    Needs the registration_token from /login/verify: the phone number comes from
    it. A deactivated farmer comes back with the new details; the old fields stay
    closed.
    """
    farmer = await _find_farmer(db, phone)
    if farmer is not None and farmer.is_active:
        raise HTTPException(status_code=409, detail=ALREADY_REGISTERED)

    if farmer is None:
        farmer = Farmer(phone_number=phone)
        db.add(farmer)
    for name, value in payload.model_dump().items():
        setattr(farmer, name, value)
    farmer.is_active = True

    try:
        await db.commit()
    except IntegrityError:
        # Registered on WhatsApp between our check and this insert.
        await db.rollback()
        raise HTTPException(status_code=409, detail=ALREADY_REGISTERED) from None
    await db.refresh(farmer)
    return RegistrationResult(
        access_token=create_farmer_token(farmer), farmer=FarmerResponse.model_validate(farmer)
    )


@router.get("/me", response_model=FarmerResponse)
async def read_profile(farmer=Depends(get_current_farmer)):
    return farmer


@router.patch("/me", response_model=FarmerResponse)
async def change_profile(
    payload: ProfileUpdate,
    farmer=Depends(get_current_farmer),
    db: AsyncSession = Depends(get_db),
):
    for name, value in payload.model_dump(exclude_unset=True).items():
        setattr(farmer, name, value)
    await db.commit()
    await db.refresh(farmer)
    return farmer


# ── Fields ────────────────────────────────────────────────────

def _open_fields(farmer: Farmer):
    return (Field.farmer_phone == farmer.phone_number, Field.is_active == True)


async def _own_field(
    field_id: uuid.UUID,
    farmer=Depends(get_current_farmer),
    db: AsyncSession = Depends(get_db),
) -> Field:
    field = await db.scalar(select(Field).where(Field.id == field_id, *_open_fields(farmer)))
    if field is None:
        raise HTTPException(status_code=404, detail="Field not found")
    return field


@router.get("/fields", response_model=list[FieldResponse])
async def list_fields(farmer=Depends(get_current_farmer), db: AsyncSession = Depends(get_db)):
    result = await db.scalars(
        select(Field).where(*_open_fields(farmer)).order_by(Field.created_at.desc(), Field.id)
    )
    return result.all()


@router.post(
    "/fields",
    response_model=FieldResponse,
    status_code=201,
    dependencies=[Depends(add_field_limit)],
)
async def add_field(
    payload: NewField, farmer=Depends(get_current_farmer), db: AsyncSession = Depends(get_db)
):
    count = await db.scalar(select(func.count(Field.id)).where(*_open_fields(farmer)))
    if count >= MAX_FIELDS:
        raise HTTPException(status_code=409, detail=f"At most {MAX_FIELDS} fields are possible")
    field = Field(farmer_phone=farmer.phone_number, **payload.model_dump())
    db.add(field)
    await db.commit()
    await db.refresh(field)
    return field


@router.patch("/fields/{field_id}", response_model=FieldResponse)
async def change_field(
    payload: FieldUpdate, field=Depends(_own_field), db: AsyncSession = Depends(get_db)
):
    for name, value in payload.model_dump(exclude_unset=True).items():
        setattr(field, name, value)
    await db.commit()
    await db.refresh(field)
    return field


@router.delete("/fields/{field_id}", status_code=204)
async def close_field(field=Depends(_own_field), db: AsyncSession = Depends(get_db)):
    """Closes the field; nothing is erased."""
    field.is_active = False
    await db.commit()


# ── Questions and photos ──────────────────────────────────────

# Never the photo itself, and the answer only in the detail view.
_HISTORY = (
    AdvisoryRequest.id,
    AdvisoryRequest.query_text,
    AdvisoryRequest.status,
    AdvisoryRequest.channel,
    AdvisoryRequest.has_image,
    AdvisoryRequest.created_at,
)


@router.get(
    "/advisories",
    response_model=list[AdvisoryHistoryItem],
    dependencies=[Depends(farmer_read_limit)],
)
async def list_advisories(
    farmer=Depends(get_current_farmer),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
):
    """The farmer's questions from the web and from WhatsApp, newest first."""
    result = await db.execute(
        select(*_HISTORY)
        .where(AdvisoryRequest.farmer_phone == farmer.phone_number)
        .order_by(desc(AdvisoryRequest.created_at), desc(AdvisoryRequest.id))
        .limit(limit)
        .offset(offset)
    )
    return result.all()


@router.get(
    "/advisories/{advisory_id}",
    response_model=AdvisoryDetail,
    dependencies=[Depends(poll_limit)],
)
async def read_advisory(
    advisory_id: uuid.UUID,
    farmer=Depends(get_current_farmer),
    db: AsyncSession = Depends(get_db),
):
    """One question with its answer. Ask again until status is completed or failed."""
    result = await db.execute(
        select(*_HISTORY, AdvisoryRequest.response_text, AdvisoryRequest.updated_at).where(
            AdvisoryRequest.id == advisory_id,
            AdvisoryRequest.farmer_phone == farmer.phone_number,
        )
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Advisory not found")
    return row


async def _submit(advisory: AdvisoryRequest, db: AsyncSession) -> dict:
    db.add(advisory)
    await db.commit()
    await queue_web_advisory(advisory, db)
    logger.info(f"Web question queued: {advisory.id}")
    return {"id": str(advisory.id), "status": "pending"}


@router.post("/advisories", status_code=202, dependencies=[Depends(web_question_limit)])
async def ask(
    payload: Question,
    farmer=Depends(get_current_farmer),
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
):
    """A question without a photo. Read the answer at /portal/advisories/{id}."""
    await check_web_usage(farmer.phone_number, redis)
    return await _submit(
        AdvisoryRequest(
            farmer_phone=farmer.phone_number,
            query_text=payload.query_text,
            has_image=False,
            channel="web",
            status=AdvisoryStatus.pending,
        ),
        db,
    )


@router.post("/scan", status_code=202, dependencies=[Depends(disease_scan_limit)])
async def scan(
    image: Annotated[UploadFile, File()],
    query_text: Annotated[str, Form(max_length=MAX_QUERY_LENGTH)] = "",
    farmer=Depends(get_current_farmer),
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
):
    """
    A crop photo, with or without a question. It must really be a JPEG, PNG or
    WebP image of at most 10 MB; the type the browser claims is ignored. Read the
    answer at /portal/advisories/{id}.
    """
    photo = await read_limited(image, MAX_IMAGE_BYTES, "Image too large (max 10 MB)")
    try:
        media_type = check_photo(photo)
    except NotAPhoto as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await check_web_usage(farmer.phone_number, redis)
    return await _submit(
        AdvisoryRequest(
            farmer_phone=farmer.phone_number,
            query_text=query_text.strip() or "Please analyze this crop photo for disease",
            image_b64=base64.b64encode(photo).decode("utf-8"),
            image_media_type=media_type,
            has_image=True,
            channel="web",
            status=AdvisoryStatus.pending,
        ),
        db,
    )
