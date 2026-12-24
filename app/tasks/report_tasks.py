# app/tasks/report_tasks.py

import logging
import uuid
from datetime import timedelta

import redis as redis_lib
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from app.core import sync_db
from app.core.config import settings
from app.core.logs import mask_phone, message_ref
from app.core.time import PAKISTAN_TIME, in_pakistan, utcnow  # noqa: F401 (PAKISTAN_TIME for tests)
from app.services import contacts
from app.services.whatsapp import STOPPED_MARKETING, Template, send_whatsapp_sync
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)


redis_client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)

# Meta takes a normal text only this long after the farmer's last message. A few
# minutes less than 24 hours, because the report may wait in the queue.
TEXT_WINDOW = timedelta(hours=23, minutes=45)

# Longer than a week, so a key always outlives the week it belongs to.
REPORT_KEY_TTL = 60 * 60 * 24 * 8


@celery_app.task(bind=True, max_retries=3)
def generate_weekly_farmer_reports(self):
    """
    Runs every Sunday at 8am Karachi time.
    Queues one send_farmer_report task per active farmer who asked for reports.
    """
    try:
        from app.models.contact import Contact
        from app.models.farmer import Farmer

        with Session(sync_db.engine) as db:
            farmer_ids = db.execute(
                select(Farmer.id)
                .join(Contact, Contact.phone == Farmer.phone_number)
                .where(Farmer.is_active == True, Contact.weekly_report == True)
            ).scalars().all()

        # The week as farmers count it; the job runs on Sunday in Pakistan.
        week = in_pakistan(utcnow()).strftime("%G-W%V")
        for farmer_id in farmer_ids:
            send_farmer_report.delay(str(farmer_id), week)

        logger.info(f"Queued weekly reports for {len(farmer_ids)} farmers")
        return {"queued": len(farmer_ids)}

    except Exception as exc:
        # Farmers queued before the failure are queued again, but each one gets
        # a single report per week.
        logger.error(f"Could not queue weekly reports: {exc}")
        raise self.retry(exc=exc, countdown=60 * 5) from exc


class TemporarySendError(RuntimeError):
    """WhatsApp did not take the report this time; worth trying again."""


@celery_app.task(bind=True, max_retries=3)
def send_farmer_report(self, farmer_id: str, week: str):
    """
    Build and send one farmer's report, at most once per week. It goes out as the
    Meta template, or without one as a text to farmers who wrote in the last day.
    """
    from app.models.contact import Contact
    from app.models.farmer import Farmer

    key = f"report:weekly:{week}:{farmer_id}"
    claimed = False
    try:
        claimed = bool(redis_client.set(key, "1", nx=True, ex=REPORT_KEY_TTL))
        if not claimed:
            return {"status": "already_sent"}

        with Session(sync_db.engine) as db:
            farmer = db.get(Farmer, uuid.UUID(farmer_id))
            if farmer is None or not farmer.is_active:
                return {"status": "skipped"}
            phone  = farmer.phone_number
            contact = db.get(Contact, phone)
            if contact is None or not contact.weekly_report:
                return {"status": "skipped"}     # stopped since the job was queued
            if settings.WHATSAPP_REPORT_TEMPLATE:
                report = build_report_template(db, farmer)
            elif _wrote_recently(db, phone):
                report = build_farmer_report(db, farmer)
            else:
                logger.info(
                    f"No weekly report for {mask_phone(phone)}: no template is set, and "
                    f"the last message is over a day old"
                )
                return {"status": "no_template"}

        # Nothing worth reporting: no fields and no advisories this week
        if report is None:
            return {"status": "skipped"}

        result = send_whatsapp_sync(phone, report)
        if result.ok:
            logger.info(f"Weekly report sent to {mask_phone(phone)}, WhatsApp id {message_ref(result.message_id)}")
            return {"status": "sent"}
        if result.temporary:
            raise TemporarySendError(result.error)
        if result.code == STOPPED_MARKETING:
            contacts.set_weekly_report(phone, False)
        # Retrying would fail the same way.
        logger.warning(f"Weekly report NOT sent to {mask_phone(phone)}: {result.error}")
        return {"status": "not_sent", "error": result.error}

    except Exception as exc:
        logger.error(f"Weekly report failed for farmer {farmer_id}: {exc}")
        if claimed:
            try:
                redis_client.delete(key)   # let the retry send it
            except Exception as redis_exc:
                logger.error(f"Could not release the report key of farmer {farmer_id}: {redis_exc}")
        raise self.retry(exc=exc, countdown=60 * (2 ** self.request.retries)) from exc


def _wrote_recently(db: Session, phone: str) -> bool:
    from app.models.whatsapp_message import WhatsAppMessage

    last = db.scalar(
        select(func.max(WhatsAppMessage.sent_at)).where(WhatsAppMessage.phone == phone)
    )
    return last is not None and last > utcnow() - TEXT_WINDOW


def build_report_template(db: Session, farmer) -> Template | None:
    """
    The weekly report as template values: {{1}} name, {{2}} number of fields,
    {{3}} questions answered this week. The text around them is approved by Meta;
    the README has a proposal. None if there is nothing to report.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus
    from app.models.field import Field

    fields = db.scalar(
        select(func.count(Field.id)).where(
            Field.farmer_phone == farmer.phone_number, Field.is_active == True
        )
    )
    answered = db.scalar(
        select(func.count(AdvisoryRequest.id)).where(
            AdvisoryRequest.farmer_phone == farmer.phone_number,
            AdvisoryRequest.created_at >= utcnow() - timedelta(days=7),
            AdvisoryRequest.status == AdvisoryStatus.completed,
        )
    )
    if not fields and not answered:
        return None
    return Template(
        settings.WHATSAPP_REPORT_TEMPLATE,
        settings.WHATSAPP_REPORT_TEMPLATE_LANGUAGE,
        (farmer.name, str(fields), str(answered)),
    )


def build_farmer_report(db: Session, farmer) -> str | None:
    """
    Build the weekly report message for one farmer.
    Returns None if the farmer has no fields and no recent advisories
    (no point sending an empty report).
    """
    from app.models.field import Field
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    now = utcnow()
    week_ago = now - timedelta(days=7)

    fields = db.execute(
        select(Field).where(
            Field.farmer_phone == farmer.phone_number,
            Field.is_active == True,
        )
    ).scalars().all()

    # Only the columns the report shows: never the photo.
    advisories = db.execute(
        select(AdvisoryRequest.created_at, AdvisoryRequest.query_text)
        .where(
            AdvisoryRequest.farmer_phone == farmer.phone_number,
            AdvisoryRequest.created_at >= week_ago,
            AdvisoryRequest.status == AdvisoryStatus.completed,
        )
        .order_by(AdvisoryRequest.created_at)
    ).all()

    # Nothing to report — skip this farmer
    if not fields and not advisories:
        return None

    lines = []

    # ── Urdu greeting ─────────────────────────────────────────
    lines.append(f"السلام علیکم *{farmer.name}*!")
    lines.append(
        f"آپ کی ہفتہ وار رپورٹ — "
        f"{in_pakistan(now).strftime('%d %B %Y')}"
    )
    lines.append("")

    # ── Fields section ────────────────────────────────────────
    # Any ndvi_score still in the database is an old guess from weather, not a
    # measurement, so it must not be shown to farmers.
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
            date_str = in_pakistan(adv.created_at).strftime("%d %b")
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
    lines.append("رپورٹ بند کرنے کے لیے \"رپورٹ بند\" لکھیں۔ / To stop this report, send REPORT OFF.")
    lines.append("")
    lines.append("_Agri Advisory System — Punjab_")

    report = "\n".join(lines)

    # Trim to WhatsApp's 4096 char hard limit
    if len(report) > 4000:
        report = report[:3997] + "..."

    return report
