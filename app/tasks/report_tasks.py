# app/tasks/report_tasks.py

import logging
import uuid
from datetime import datetime, timedelta

import redis as redis_lib
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from app.tasks.celery_app import celery_app
from app.core.config import settings

logger = logging.getLogger(__name__)

sync_engine = create_engine(
    settings.DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg2")
)


redis_client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)

# Longer than a week, so a key always outlives the week it belongs to.
REPORT_KEY_TTL = 60 * 60 * 24 * 8


@celery_app.task(bind=True, max_retries=3)
def generate_weekly_farmer_reports(self):
    """
    Runs every Sunday at 8am Karachi time.
    Queues one send_farmer_report task per active farmer.
    """
    try:
        from app.models.farmer import Farmer

        with Session(sync_engine) as db:
            farmer_ids = db.execute(
                select(Farmer.id).where(Farmer.is_active == True)
            ).scalars().all()

        week = datetime.utcnow().strftime("%G-W%V")
        for farmer_id in farmer_ids:
            send_farmer_report.delay(str(farmer_id), week)

        logger.info(f"Queued weekly reports for {len(farmer_ids)} farmers")
        return {"queued": len(farmer_ids)}

    except Exception as exc:
        # Farmers queued before the failure are queued again, but each one gets
        # a single report per week.
        logger.error(f"Could not queue weekly reports: {exc}")
        raise self.retry(exc=exc, countdown=60 * 5)


@celery_app.task(bind=True, max_retries=3)
def send_farmer_report(self, farmer_id: str, week: str):
    """Build and send one farmer's report, at most once per week."""
    from app.models.farmer import Farmer

    key = f"report:weekly:{week}:{farmer_id}"
    claimed = False
    try:
        claimed = bool(redis_client.set(key, "1", nx=True, ex=REPORT_KEY_TTL))
        if not claimed:
            return {"status": "already_sent"}

        with Session(sync_engine) as db:
            farmer = db.get(Farmer, uuid.UUID(farmer_id))
            if farmer is None or not farmer.is_active:
                return {"status": "skipped"}
            phone  = farmer.phone_number
            report = build_farmer_report(db, farmer)

        # Nothing worth reporting: no fields and no advisories this week
        if report is None:
            return {"status": "skipped"}

        _send_whatsapp(phone, report)
        return {"status": "sent"}

    except Exception as exc:
        logger.error(f"Weekly report failed for farmer {farmer_id}: {exc}")
        if claimed:
            try:
                redis_client.delete(key)   # let the retry send it
            except Exception as redis_exc:
                logger.error(f"Could not release {key}: {redis_exc}")
        raise self.retry(exc=exc, countdown=60 * (2 ** self.request.retries))


def build_farmer_report(db: Session, farmer) -> str | None:
    """
    Build the weekly report message for one farmer.
    Returns None if the farmer has no fields and no recent advisories
    (no point sending an empty report).
    """
    from app.models.field import Field
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    week_ago = datetime.utcnow() - timedelta(days=7)

    fields = db.execute(
        select(Field).where(
            Field.farmer_phone == farmer.phone_number,
            Field.is_active == True,
        )
    ).scalars().all()

    advisories = db.execute(
        select(AdvisoryRequest).where(
            AdvisoryRequest.farmer_phone == farmer.phone_number,
            AdvisoryRequest.created_at >= week_ago,
            AdvisoryRequest.status == AdvisoryStatus.completed,
        )
    ).scalars().all()

    # Nothing to report — skip this farmer
    if not fields and not advisories:
        return None

    lines = []

    # ── Urdu greeting ─────────────────────────────────────────
    lines.append(f"السلام علیکم *{farmer.name}* صاحب!")
    lines.append(
        f"آپ کی ہفتہ وار رپورٹ — "
        f"{datetime.utcnow().strftime('%d %B %Y')}"
    )
    lines.append("")

    # ── Fields section ────────────────────────────────────────
    # The stored ndvi_score is a guess from weather, not a measurement, so it
    # must not be presented to farmers as the health of their crop.
    if fields:
        lines.append("🌾 *آپ کے کھیت (Your Fields):*")
        for field in fields:
            lines.append(f"  • {field.name} ({field.crop_type})")
    else:
        lines.append("کوئی کھیت رجسٹر نہیں ہے۔ / No fields registered.")

    lines.append("")

    # ── Advisory section ──────────────────────────────────────
    if advisories:
        lines.append(
            f"💬 *اس ہفتے {len(advisories)} مشورے:*"
            f" / *{len(advisories)} advisories this week:*"
        )
        # Show last 3 max — WhatsApp has a 4096 char limit
        for adv in advisories[-3:]:
            date_str = adv.created_at.strftime("%d %b")
            preview  = (adv.query_text or "Photo scan")[:50]
            lines.append(f"  • {date_str}: {preview}...")
    else:
        lines.append(
            "💬 اس ہفتے کوئی سوال نہیں پوچھا گیا۔"
            " / No advisories this week."
        )

    lines.append("")

    # ── Summary stats ─────────────────────────────────────────
    lines.append("---")
    lines.append(f"📍 Fields registered: {len(fields)}")
    lines.append(f"💬 Advisories received: {len(advisories)}")

    lines.append("")
    lines.append(
        "فصل کی تصویر بھیجیں — AI فوری تشخیص دے گا۔ 🌾\n"
        "Send a crop photo for instant AI diagnosis."
    )
    lines.append("")
    lines.append("_Agri Advisory System — Punjab_")

    report = "\n".join(lines)

    # Trim to WhatsApp's 4096 char hard limit
    if len(report) > 4000:
        report = report[:3997] + "..."

    return report


def _send_whatsapp(phone: str, text: str):
    """Sync wrapper around the async WhatsApp sender for Celery tasks."""
    import asyncio
    from app.services.whatsapp import send_whatsapp_message
    try:
        asyncio.run(send_whatsapp_message(phone, text))
        logger.info(f"Weekly report sent to {phone}")
    except Exception as e:
        logger.error(f"Failed to send weekly report to {phone}: {e}")