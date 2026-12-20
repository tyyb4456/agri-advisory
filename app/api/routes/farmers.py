# app/api/routes/farmers.py
"""
Farmers.

A farmer is never deleted. DELETE deactivates them (admins only), which hides
them from lists and from the WhatsApp agent and closes their fields; their
advisory history is kept. A deactivated farmer may register again, on the
portal or by onboarding on WhatsApp: the same row comes back to life with the
new details, and the old fields stay closed.

So /check reports only active farmers, which is exactly when registering
would be refused with 409.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_db,
    require_admin,
    require_extension_worker,
    require_farmer_portal,
)
from app.core.rate_limit import farmer_registration_limit
from app.models.farmer import Farmer
from app.models.field import Field
from app.schemas.farmer import FarmerCreate, FarmerResponse
from app.schemas.types import MAX_PAGE, Phone

router = APIRouter()
logger = logging.getLogger(__name__)

ALREADY_REGISTERED = "Farmer with this phone number already exists"


async def _find_farmer(db: AsyncSession, phone: str) -> Farmer | None:
    return await db.scalar(select(Farmer).where(Farmer.phone_number == phone))


@router.post(
    "/",
    response_model=FarmerResponse,
    status_code=201,
    dependencies=[Depends(require_farmer_portal), Depends(farmer_registration_limit)],
)
async def create_farmer(
    payload: FarmerCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Farmer portal only: no login required, off unless FARMER_PORTAL_ENABLED is set.
    Rate-limited to 5 registrations per IP per hour to prevent spam.

    A deactivated farmer who registers again is reactivated with the new details.
    """
    values = payload.model_dump()
    farmer = await _find_farmer(db, payload.phone_number)
    if farmer is not None and farmer.is_active:
        raise HTTPException(status_code=409, detail=ALREADY_REGISTERED)

    if farmer is None:
        farmer = Farmer(**values)
        db.add(farmer)
    else:
        for name, value in values.items():
            setattr(farmer, name, value)
        farmer.is_active = True

    try:
        await db.commit()
    except IntegrityError:
        # Someone registered the same phone between our check and this insert.
        await db.rollback()
        raise HTTPException(status_code=409, detail=ALREADY_REGISTERED) from None
    await db.refresh(farmer)
    return farmer


@router.get(
    "/",
    response_model=list[FarmerResponse],
    dependencies=[Depends(require_extension_worker)],
)
async def list_farmers(
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
):
    """Active farmers, newest first. Extension workers and admins only."""
    result = await db.execute(
        select(Farmer)
        .where(Farmer.is_active == True)
        .order_by(Farmer.created_at.desc(), Farmer.id)
        .limit(limit)
        .offset(offset)
    )
    return result.scalars().all()


@router.get(
    "/check",
    summary="Check if a phone number is already registered",
    dependencies=[Depends(require_farmer_portal)],
)
async def check_farmer_exists(
    phone: Phone,
    request: Request,
    db: AsyncSession = Depends(get_db),
    _=Depends(farmer_registration_limit),
):
    """
    Used by the farmer portal registration flow to validate phone before submitting.

    Returns {"exists": true} exactly when registering would be refused: only an
    active farmer counts. No farmer data is returned.

    Rate-limited (shares the registration limit) so it can't be used to bulk-probe
    phone numbers.
    """
    result = await db.execute(
        select(Farmer.id).where(
            Farmer.phone_number == phone,
            Farmer.is_active == True,
        )
    )
    exists = result.scalar_one_or_none() is not None
    return {"exists": exists}


@router.get(
    "/{farmer_id}",
    response_model=FarmerResponse,
    dependencies=[Depends(require_extension_worker)],
)
async def get_farmer(farmer_id: Phone, db: AsyncSession = Depends(get_db)):
    """
    Extension workers and admins only. `farmer_id` is the phone number.
    Deactivated farmers are returned too, with is_active false.
    """
    farmer = await _find_farmer(db, farmer_id)
    if not farmer:
        raise HTTPException(status_code=404, detail="Farmer not found")
    return farmer


@router.delete("/{farmer_id}", status_code=204)
async def delete_farmer(
    farmer_id: Phone,
    db: AsyncSession = Depends(get_db),
    admin=Depends(require_admin),
):
    """
    Admins only. Deactivates the farmer and closes their fields; nothing is
    erased. Deactivating twice is fine. `farmer_id` is the phone number.
    """
    farmer = await _find_farmer(db, farmer_id)
    if not farmer:
        raise HTTPException(status_code=404, detail="Farmer not found")

    farmer.is_active = False
    await db.execute(
        update(Field).where(Field.farmer_phone == farmer_id).values(is_active=False)
    )
    await db.commit()
    logger.warning(
        f"Admin {admin.id} deactivated farmer {farmer.id} (phone ending {farmer_id[-4:]})"
    )
