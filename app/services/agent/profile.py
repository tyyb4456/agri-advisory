"""The farmer's profile and field location: reading and saving."""

from datetime import datetime

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import sync_db
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.whatsapp_message import WhatsAppMessage
from app.schemas.types import AreaHa, Crop, Language, Name, ShortText


class ProfileChange(BaseModel):
    """What save_farmer_profile may write. The same limits as the API."""

    name: Name | None = None
    district: Name | None = None
    crop_type: Crop | None = None
    village: Name | None = None
    area_ha: AreaHa | None = None
    soil_type: ShortText | None = None
    irrigation_method: ShortText | None = None
    preferred_language: Language | None = None


class MissingDetails(ValueError):
    """A new farmer needs a name, a district and a crop."""


def explain(error: ValidationError) -> str:
    """A short reason for the model, so it can ask the farmer again."""
    reasons = []
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"]) or "input"
        reasons.append(f"{where}: {item['msg']}")
    return "; ".join(reasons)


# ── Reading ───────────────────────────────────────────────────

def _find_farmer(db: Session, phone: str) -> Farmer | None:
    return db.execute(
        select(Farmer).where(Farmer.phone_number == phone)
    ).scalar_one_or_none()


def _active_field(db: Session, phone: str) -> Field | None:
    """The newest one, if there are several."""
    return db.execute(
        select(Field)
        .where(Field.farmer_phone == phone, Field.is_active == True)
        .order_by(Field.created_at.desc())
    ).scalars().first()


def load_profile(phone: str) -> dict | None:
    """The active farmer and their field as a plain dict, or None."""
    with Session(sync_db.engine) as db:
        farmer = _find_farmer(db, phone)
        if farmer is None or not farmer.is_active:
            return None
        field = _active_field(db, phone)
        return {
            "name": farmer.name,
            "district": farmer.district,
            "village": farmer.village,
            "preferred_language": farmer.preferred_language,
            "crop_type": field.crop_type if field else None,
            "area_ha": field.area_ha if field else None,
            "soil_type": field.soil_type if field else None,
            "irrigation_method": field.irrigation_method if field else None,
            "latitude": field.latitude if field else None,
            "longitude": field.longitude if field else None,
        }


# ── The location ──────────────────────────────────────────────

def save_location(phone: str, latitude: float, longitude: float) -> str:
    """
    Save a shared location on the farmer's field. Someone who is not registered
    has no field yet; their location stays in whatsapp_messages, where
    save_profile() finds it.
    """
    with Session(sync_db.engine) as db:
        farmer = _find_farmer(db, phone)
        if farmer is None or not farmer.is_active:
            return "kept until registration"
        field = _active_field(db, phone)
        if field is None:
            crops = (farmer.crop_profile or {}).get("crops") or ["other"]
            field = Field(
                farmer_phone=phone, name="Main Field", crop_type=crops[0], is_active=True
            )
            db.add(field)
        field.latitude, field.longitude = latitude, longitude
        db.commit()
    return "saved"


def _shared_location(db: Session, phone: str, after: datetime | None):
    """The last location this phone shared on WhatsApp, as (latitude, longitude)."""
    query = select(WhatsAppMessage.latitude, WhatsAppMessage.longitude).where(
        WhatsAppMessage.phone == phone, WhatsAppMessage.kind == "location"
    )
    if after is not None:
        query = query.where(WhatsAppMessage.sent_at > after)
    return db.execute(
        query.order_by(WhatsAppMessage.sent_at.desc(), WhatsAppMessage.id.desc()).limit(1)
    ).one_or_none()


# ── The profile ───────────────────────────────────────────────

def save_profile(phone: str, change: ProfileChange) -> bool:
    """
    Register a farmer or change only the given details. Returns True if a
    location they shared before registering was put on their field.
    """
    with Session(sync_db.engine) as db:
        farmer = _find_farmer(db, phone)
        registered = farmer is not None and farmer.is_active

        if not registered and not (change.name and change.district and change.crop_type):
            raise MissingDetails()

        field = location = None
        if registered:
            field = _active_field(db, phone)
        else:
            # For a farmer who comes back: only a location shared since they were
            # deactivated, which was the last change of their row.
            location = _shared_location(db, phone, after=farmer.updated_at if farmer else None)
        if farmer is None:
            farmer = Farmer(phone_number=phone, preferred_language="ur", is_active=True)
            db.add(farmer)
        # A deactivated farmer onboards again: the old fields stay closed.
        farmer.is_active = True

        for attr in ("name", "district", "village", "preferred_language"):
            value = getattr(change, attr)
            if value is not None:
                setattr(farmer, attr, value)

        # Merge, so changing the crop keeps the area and the other way round.
        old = farmer.crop_profile or {}
        crops = [change.crop_type] if change.crop_type else list(old.get("crops") or [])
        area = change.area_ha if change.area_ha is not None else old.get("area_ha")
        farmer.crop_profile = {"crops": crops, "area_ha": area}

        if field is None:
            field = Field(
                farmer_phone=phone,
                name="Main Field",
                crop_type=crops[0] if crops else "other",
                is_active=True,
            )
            db.add(field)
        if change.crop_type:
            field.crop_type = change.crop_type
        for attr in ("area_ha", "soil_type", "irrigation_method"):
            value = getattr(change, attr)
            if value is not None:
                setattr(field, attr, value)
        if location is not None:
            field.latitude, field.longitude = location

        db.commit()
    return location is not None
