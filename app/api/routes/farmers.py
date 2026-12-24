# app/api/routes/farmers.py
"""
Farmers.

DELETE /{phone} only deactivates a farmer (admins only), which hides
them from lists and from the WhatsApp agent and closes their fields; their
advisory history is kept. A deactivated farmer may register again, on the
portal or by onboarding on WhatsApp: the same row comes back to life with the
new details, and the old fields stay closed.

DELETE /{phone}/data erases everything about them for good.

Farmers register on WhatsApp or in the portal (portal.py).
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db, require_admin, require_extension_worker
from app.models.farmer import Farmer
from app.models.field import Field
from app.schemas.farmer import FarmerResponse
from app.schemas.types import MAX_PAGE, Phone
from app.services import erasure
from app.tasks import advisory_tasks

router = APIRouter()
logger = logging.getLogger(__name__)


async def _find_farmer(db: AsyncSession, phone: str) -> Farmer | None:
    return await db.scalar(select(Farmer).where(Farmer.phone_number == phone))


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
    farmer.token_version = Farmer.token_version + 1     # ends their portal sessions
    await db.execute(
        update(Field).where(Field.farmer_phone == farmer_id).values(is_active=False)
    )
    await db.commit()
    logger.warning(
        f"Admin {admin.id} deactivated farmer {farmer.id} (phone ending {farmer_id[-4:]})"
    )


@router.delete("/{farmer_id}/data")
def erase_farmer_data(farmer_id: Phone, admin=Depends(require_admin)) -> dict[str, dict[str, int]]:
    """
    Admins only. Erases everything about this phone number for good: the farmer,
    fields, questions, messages, diagnoses, cases and the chat history. It also
    works for people who are not registered. Backups are not changed.

    409 if a question of this person is being answered; try again in a minute.
    """
    try:
        deleted = erasure.erase_person(
            advisory_tasks.redis_client, advisory_tasks.lock_key(farmer_id), farmer_id
        )
    except erasure.Busy:
        raise HTTPException(
            status_code=409,
            detail="A question of this person is being answered. Try again in a minute.",
        ) from None
    except (RedisError, OSError) as exc:
        logger.error(f"Redis failed while data was erased, it must be repeated: {exc!r}")
        raise HTTPException(
            status_code=503, detail="Not everything is erased. Please try again."
        ) from exc
    logger.warning(f"Admin {admin.id} erased the data of one person: {deleted}")
    return {"deleted": deleted}
