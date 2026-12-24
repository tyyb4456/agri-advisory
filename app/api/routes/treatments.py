# app/api/routes/treatments.py
"""
The table of reviewed treatments and doses.

An admin imports a CSV file; every row starts as a draft. After an expert has
checked a row, an admin approves it with the expert's name. The agent only uses
approved rows, and only if APPROVED_DOSES_ENABLED is set. A row is never edited:
retire it and import a new one.
"""

import csv
import io
import logging
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.uploads import read_limited
from app.core.dependencies import get_db, require_admin, require_extension_worker
from app.core.time import utcnow
from app.models.treatment import Treatment
from app.schemas.treatment import TreatmentApproval, TreatmentResponse, TreatmentRow
from app.schemas.types import MAX_PAGE, Crop

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 1024 * 1024
MAX_ROWS = 1000
MAX_ERRORS = 50       # shown in one answer
COLUMNS = list(TreatmentRow.model_fields)


def _read_csv(data: bytes) -> list[TreatmentRow]:
    """Every row, or a 422 that lists what is wrong in which line."""
    try:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
        header = [name.strip().lower() for name in reader.fieldnames or []]
        if sorted(header) != sorted(COLUMNS):
            raise HTTPException(422, f"The first line must be: {','.join(COLUMNS)}")
        reader.fieldnames = header
        lines = []
        for row in reader:
            if len(lines) == MAX_ROWS:
                raise HTTPException(422, f"At most {MAX_ROWS} rows in one file")
            lines.append((reader.line_num, row))
    except UnicodeDecodeError:
        raise HTTPException(422, "Save the file as CSV UTF-8") from None
    except csv.Error:
        raise HTTPException(422, "The file is not a valid CSV file") from None

    rows, errors = [], []
    for number, row in lines:
        if None in row or None in row.values():
            errors.append(f"line {number}: wrong number of columns")
            continue
        try:
            rows.append(TreatmentRow(**row))
        except ValidationError as exc:
            errors += [
                f"line {number}, {'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()
            ]
    if errors:
        raise HTTPException(422, errors[:MAX_ERRORS])
    if not rows:
        raise HTTPException(422, "The file has no rows")
    return rows


@router.post("/import", status_code=201)
async def import_treatments(
    file: Annotated[UploadFile, File()],
    admin=Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Admins only. All rows become drafts, or none if one is wrong. A row that is
    already there as a draft or approved is skipped, so a file can be sent twice.
    """
    rows = _read_csv(await read_limited(file, MAX_FILE_BYTES, "File too large (max 1 MB)"))

    def content(row):
        return tuple(
            tuple(value or ()) if name == "aliases" else value
            for name, value in ((name, getattr(row, name)) for name in COLUMNS)
        )

    known = {
        content(row)
        for row in await db.scalars(select(Treatment).where(Treatment.status != "retired"))
    }
    added = 0
    for row in rows:
        if content(row) in known:
            continue
        known.add(content(row))
        db.add(Treatment(**row.model_dump(), status="draft", imported_by=admin.id))
        added += 1
    await db.commit()
    logger.warning(f"Admin {admin.id} imported {added} treatment drafts")
    return {"imported": added, "skipped": len(rows) - added}


@router.get(
    "/",
    response_model=list[TreatmentResponse],
    dependencies=[Depends(require_extension_worker)],
)
async def list_treatments(
    db: AsyncSession = Depends(get_db),
    status: Literal["draft", "approved", "retired"] | None = Query(default=None),
    crop: Crop | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    offset: int = Query(default=0, ge=0),
):
    """Extension workers and admins only."""
    query = select(Treatment)
    if status:
        query = query.where(Treatment.status == status)
    if crop:
        query = query.where(Treatment.crop == crop)
    result = await db.scalars(
        query.order_by(Treatment.crop, Treatment.problem, Treatment.created_at, Treatment.id)
        .limit(limit).offset(offset)
    )
    return result.all()


async def _change(db: AsyncSession, treatment_id: uuid.UUID, allowed: tuple, **values) -> Treatment:
    """Change the status, but only from an allowed one."""
    try:
        changed = (await db.execute(
            update(Treatment)
            .where(Treatment.id == treatment_id, Treatment.status.in_(allowed))
            .values(**values)
        )).rowcount
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            409, "Another row for this crop, problem and product is approved. Retire it first."
        ) from None
    row = await db.get(Treatment, treatment_id, populate_existing=True)
    if row is None:
        raise HTTPException(404, "Treatment not found")
    if not changed:
        raise HTTPException(409, f"This row is {row.status}")
    return row


@router.post("/{treatment_id}/approve", response_model=TreatmentResponse)
async def approve_treatment(
    treatment_id: uuid.UUID,
    payload: TreatmentApproval,
    admin=Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """
    Admins only. Farmers may get this dose from now on. `reviewer` is the expert
    who checked the row against its source.
    """
    row = await _change(
        db, treatment_id, ("draft",), status="approved", reviewer=payload.reviewer,
        approved_by=admin.id, approved_at=utcnow(),
    )
    logger.warning(f"Admin {admin.id} approved treatment {row.id}")
    return row


@router.post("/{treatment_id}/retire", response_model=TreatmentResponse)
async def retire_treatment(
    treatment_id: uuid.UUID,
    admin=Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admins only. The row is kept, but no farmer gets it again."""
    row = await _change(
        db, treatment_id, ("draft", "approved"), status="retired", retired_at=utcnow()
    )
    logger.warning(f"Admin {admin.id} retired treatment {row.id}")
    return row
