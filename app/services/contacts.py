# app/services/contacts.py
"""
The privacy notice, and messages that are commands and not questions.

Commands are recognised in code by the whole message, so they need no Gemini and
a normal question is never taken for one.
"""

import logging
import re
import unicodedata

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import sync_db
from app.core.logs import mask_phone
from app.core.time import utcnow
from app.models.contact import Contact
from app.services import escalation

logger = logging.getLogger(__name__)

# Raise this number when the text changes: everybody then gets the new one once.
NOTICE_VERSION = 1
NOTICE = (
    "ℹ️ یہ ایک خودکار (AI) زرعی مشورہ سروس ہے اور غلطی کر سکتی ہے۔ جواب دینے کے لیے ہم آپ کا نمبر، "
    "پیغامات، تصویر کی تشخیص اور کھیت کی لوکیشن محفوظ کرتے ہیں، اور آپ کے پیغامات اور تصاویر گوگل "
    "کی AI سروس کو بھیجتے ہیں۔ سروس استعمال کرنے کا مطلب ہے کہ آپ اس سے متفق ہیں۔ "
    "اپنا ڈیٹا حذف کروانے کے لیے \"ڈیٹا حذف\" لکھیں۔ "
    "ہفتہ وار رپورٹ کے لیے \"رپورٹ شروع\" اور بند کرنے کے لیے \"رپورٹ بند\" لکھیں۔\n\n"
    "This is an automatic (AI) farm advice service and it can make mistakes. To answer you, we save "
    "your number, messages, photo diagnoses and field location, and send your messages and photos "
    "to Google's AI service. By using the service you agree to this. "
    "To have your data deleted, send DELETE DATA. "
    "For a weekly report send REPORT ON, and to stop it REPORT OFF."
)
# WhatsApp takes 4096 characters. A longer reply goes out alone, and the notice
# comes with the next one.
MAX_MESSAGE = 4096


# ── The row of one phone number ───────────────────────────────

def set_values(phone: str, **values):
    """Change the row, or add it. Safe if two workers do it at once."""
    for _ in range(2):
        with Session(sync_db.engine) as db:
            changed = db.execute(
                update(Contact).where(Contact.phone == phone).values(**values)
            ).rowcount
            if not changed:
                db.add(Contact(phone=phone, **values))
            try:
                db.commit()
                return
            except IntegrityError:
                db.rollback()      # somebody else added it a moment ago
    raise RuntimeError("could not save a contact")


def set_weekly_report(phone: str, on: bool):
    set_values(phone, weekly_report=on, weekly_report_at=utcnow())


# ── The notice ────────────────────────────────────────────────

def with_notice(phone: str, reply: str) -> str:
    """The reply, with the notice below it if this person has not had it yet."""
    try:
        with Session(sync_db.engine) as db:
            contact = db.get(Contact, phone)
        if (contact.notice_version if contact else 0) >= NOTICE_VERSION:
            return reply
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        # The answer matters more; the notice comes with the next one.
        logger.error(f"Could not look up the notice of {mask_phone(phone)}: {type(exc).__name__}")
        return reply
    both = f"{reply}\n\n{NOTICE}"
    return both if len(both) <= MAX_MESSAGE else reply


def note_sent(phone: str, message: str):
    """Remember that WhatsApp accepted a message with the notice."""
    if not message.endswith(NOTICE):
        return
    try:
        set_values(phone, notice_version=NOTICE_VERSION, notice_at=utcnow())
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.error(f"Could not save the notice of {mask_phone(phone)}: {type(exc).__name__}")


# ── Commands ──────────────────────────────────────────────────

COMMANDS = {
    "report_on": ("report on", "reports on", "رپورٹ شروع", "رپورٹ شروع کریں"),
    "report_off": (
        "report off", "reports off", "stop report", "stop reports", "stop", "unsubscribe",
        "رپورٹ بند", "رپورٹ بند کریں",
    ),
    "delete_data": (
        "delete data", "delete my data", "ڈیٹا حذف", "ڈیٹا حذف کریں", "میرا ڈیٹا حذف کریں",
    ),
}
_BY_TEXT = {text: name for name, texts in COMMANDS.items() for text in texts}

REPLIES = {
    "report_on": (
        "ہفتہ وار رپورٹ شروع کر دی گئی ہے۔ بند کرنے کے لیے \"رپورٹ بند\" لکھیں۔\n\n"
        "Your weekly report is switched on. To stop it, send REPORT OFF."
    ),
    "report_off": (
        "ہفتہ وار رپورٹ بند کر دی گئی ہے۔ دوبارہ شروع کرنے کے لیے \"رپورٹ شروع\" لکھیں۔ "
        "آپ اب بھی سوال پوچھ سکتے ہیں۔\n\n"
        "Your weekly report is switched off. To get it again, send REPORT ON. "
        "You can still ask questions."
    ),
    "delete_data": (
        "ہمیں آپ کا ڈیٹا حذف کرنے کی درخواست مل گئی ہے۔ ہمارا عملہ اسے دیکھے گا۔ "
        "ابھی کچھ حذف نہیں ہوا۔\n\n"
        "We have your request to delete your data. Our staff will handle it. "
        "Nothing is deleted yet."
    ),
}


def command_in(text: str | None) -> str | None:
    """The command this message is, or None for a normal message."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = text.replace("ي", "ی").replace("ك", "ک")
    text = re.sub(r"[^\w\s]", " ", "".join(c for c in text if unicodedata.category(c) != "Cf"))
    return _BY_TEXT.get(" ".join(text.split()))


def carry_out(command: str, phone: str, message_id: str):
    """Doing it twice changes nothing. Raises if it could not be done."""
    if command == "delete_data":
        # A person decides: a wrong message must not erase a farmer.
        if not escalation.open_case(phone, f"whatsapp:{message_id}", "delete_data"):
            raise RuntimeError("the request could not be saved")
    else:
        set_weekly_report(phone, command == "report_on")
