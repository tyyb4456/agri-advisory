# app/tasks/satellite_tasks.py

import logging
import uuid
from datetime import datetime, timedelta
from sqlalchemy import create_engine, or_, select, update
from sqlalchemy.orm import Session
from app.tasks.celery_app import celery_app
from app.core.config import settings

logger = logging.getLogger(__name__)

sync_engine = create_engine(
    settings.DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg2")
)


# A field updated more recently than this is skipped, so queueing it twice in one
# night cannot change its score twice.
UPDATE_INTERVAL = timedelta(hours=12)


@celery_app.task(bind=True, max_retries=3)
def update_field_health_snapshots(self):
    """
    Runs nightly via Celery Beat.
    Queues one update_field_health task per active field that has coordinates.
    """
    try:
        from app.models.field import Field

        with Session(sync_engine) as db:
            field_ids = db.execute(
                select(Field.id).where(
                    Field.is_active == True,
                    Field.latitude.isnot(None),
                    Field.longitude.isnot(None),
                )
            ).scalars().all()

        for field_id in field_ids:
            update_field_health.delay(str(field_id))

        logger.info(f"Queued health updates for {len(field_ids)} fields")
        return {"queued": len(field_ids)}

    except Exception as exc:
        # Fields queued before the failure are queued again; see UPDATE_INTERVAL.
        logger.error(f"Could not queue field health updates: {exc}")
        raise self.retry(exc=exc, countdown=60 * 10)


@celery_app.task(bind=True, max_retries=3)
def update_field_health(self, field_id: str):
    """Fetch weather and store a new NDVI estimate for one field."""
    from app.models.field import Field
    from app.services.satellite import get_weather_for_field, estimate_ndvi

    try:
        stale_before = datetime.utcnow() - UPDATE_INTERVAL

        with Session(sync_engine, expire_on_commit=False) as db:
            field = db.get(Field, uuid.UUID(field_id))

        if (
            field is None
            or not field.is_active
            or field.latitude is None
            or field.longitude is None
        ):
            return {"status": "skipped"}
        if field.ndvi_updated_at and field.ndvi_updated_at >= stale_before:
            return {"status": "already_updated"}

        weather = get_weather_for_field(field.latitude, field.longitude)
        if not weather:
            raise RuntimeError("No weather data")

        old_ndvi = field.ndvi_score
        new_ndvi = estimate_ndvi(
            crop_type=field.crop_type,
            weather=weather,
            current_ndvi=old_ndvi,
        )

        with Session(sync_engine) as db:
            # Checked again here in case a duplicate task finished first.
            saved = db.execute(
                update(Field)
                .where(
                    Field.id == field.id,
                    or_(
                        Field.ndvi_updated_at.is_(None),
                        Field.ndvi_updated_at < stale_before,
                    ),
                )
                .values(ndvi_score=new_ndvi, ndvi_updated_at=datetime.utcnow())
            ).rowcount
            db.commit()
        if not saved:
            return {"status": "already_updated"}

        # Trigger alert if NDVI dropped >15% vs last known value
        if old_ndvi and (old_ndvi - new_ndvi) >= 0.15:
            logger.warning(
                f"NDVI DROP — Field {field.name} ({field.farmer_phone}): "
                f"{old_ndvi:.2f} → {new_ndvi:.2f}"
            )
            check_ndvi_alert.delay(
                field_id,
                new_ndvi,
                old_ndvi,
                field.farmer_phone,
                field.name,
                field.crop_type,
            )

        logger.info(
            f"Field '{field.name}' updated — "
            f"NDVI: {new_ndvi}, Temp: {weather.get('temperature_c')}°C"
        )
        return {"status": "updated"}

    except Exception as exc:
        logger.error(f"Health update failed for field {field_id}: {exc}")
        raise self.retry(exc=exc, countdown=300 * (2 ** self.request.retries))


@celery_app.task
def check_ndvi_alert(
    field_id: str,
    new_ndvi: float,
    old_ndvi: float,
    farmer_phone: str,
    field_name: str,
    crop_type: str,
):
    """
    Triggered when a field's NDVI drops >15%.
    Sends a WhatsApp alert to the farmer in their preferred language.
    """
    logger.warning(
        f"[ALERT] Field {field_id} health dropped: "
        f"{old_ndvi:.2f} → {new_ndvi:.2f}"
    )

    # Determine health label for the message
    if new_ndvi >= 0.6:
        health_label_ur = "اچھی"
        health_label_en = "Good"
    elif new_ndvi >= 0.4:
        health_label_ur = "درمیانی"
        health_label_en = "Moderate"
    else:
        health_label_ur = "خراب"
        health_label_en = "Poor"

    drop_pct = round((old_ndvi - new_ndvi) / old_ndvi * 100)

    message = (
        f"⚠️ *فصل کی صحت میں کمی — {field_name}*\n\n"
        f"آپ کی *{crop_type}* فصل کی صحت میں {drop_pct}% کمی آئی ہے۔\n"
        f"موجودہ صحت: *{health_label_ur}* (NDVI: {new_ndvi:.2f})\n\n"
        f"براہ کرم اپنی فصل کا معائنہ کریں اور تصویر بھیجیں۔\n"
        f"---\n"
        f"⚠️ *Field Health Alert — {field_name}*\n\n"
        f"Your *{crop_type}* crop health has dropped by {drop_pct}%.\n"
        f"Current health: *{health_label_en}* (NDVI: {new_ndvi:.2f})\n\n"
        f"Please inspect your crop and send a photo for an AI diagnosis."
    )

    _send_whatsapp(farmer_phone, message)


def _send_whatsapp(phone: str, text: str):
    """Sync wrapper around the async WhatsApp sender for Celery tasks."""
    import asyncio
    from app.services.whatsapp import send_whatsapp_message
    try:
        asyncio.run(send_whatsapp_message(phone, text))
        logger.info(f"NDVI alert sent to {phone}")
    except Exception as e:
        logger.error(f"Failed to send NDVI alert to {phone}: {e}")