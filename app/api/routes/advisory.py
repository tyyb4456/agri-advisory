# app/api/routes/advisory.py
"""
All advisories, for extension workers. A farmer's own are in portal.py.
"""

from datetime import timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, func

from app.core.dependencies import get_db, require_extension_worker
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.core.time import utcnow
from app.schemas.types import MAX_PAGE

router = APIRouter()


@router.get("/", dependencies=[Depends(require_extension_worker)])
async def list_all_advisories(
    db: AsyncSession = Depends(get_db),
    status: Optional[AdvisoryStatus] = Query(default=None),
    channel: Optional[Literal["web", "whatsapp"]] = Query(default=None),
    days: int = Query(default=7, ge=1, le=90),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
):
    """
    Extension worker view — filterable list of all advisories across all farmers.
    Supports filtering by status, channel, and time window.
    """
    since = utcnow() - timedelta(days=days)

    query = (
        select(
            AdvisoryRequest.id,
            AdvisoryRequest.farmer_phone,
            AdvisoryRequest.query_text,
            AdvisoryRequest.status,
            AdvisoryRequest.channel,
            AdvisoryRequest.created_at,
            AdvisoryRequest.has_image,
        )
        .join(Farmer, AdvisoryRequest.farmer_phone == Farmer.phone_number)
        .where(
            AdvisoryRequest.created_at >= since,
            Farmer.is_active == True,
        )
        .order_by(desc(AdvisoryRequest.created_at), desc(AdvisoryRequest.id))
        .limit(limit)
        .offset(offset)
    )

    if status:
        query = query.where(AdvisoryRequest.status == status)

    if channel:
        query = query.where(AdvisoryRequest.channel == channel)

    result = await db.execute(query)
    rows = result.all()

    # Total count for pagination
    count_query = (
        select(func.count(AdvisoryRequest.id))
        .join(Farmer, AdvisoryRequest.farmer_phone == Farmer.phone_number)
        .where(
            AdvisoryRequest.created_at >= since,
            Farmer.is_active == True,
        )
    )
    if status:
        count_query = count_query.where(AdvisoryRequest.status == status)
    if channel:
        count_query = count_query.where(AdvisoryRequest.channel == channel)

    total = await db.scalar(count_query)

    return {
        "total":  total,
        "offset": offset,
        "limit":  limit,
        "items": [
            {
                "id":           str(r.id),
                "farmer_phone": r.farmer_phone,
                "query":        r.query_text,
                "status":       r.status,
                "channel":      r.channel,
                "has_image":    r.has_image,
                "created_at":   r.created_at.isoformat(),
            }
            for r in rows
        ],
    }
