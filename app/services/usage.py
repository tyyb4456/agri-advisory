# app/services/usage.py
"""
How much one phone number may use, and how much Gemini everybody may use.

- Messages per phone per hour, so a flood does not keep the workers busy.
- Gemini calls per farmer and in total per day, so neither one farmer nor a bug
  can run up the bill. Every call is counted just before it is made. The caps
  are checked before a turn starts; a turn that has started may finish.

WhatsApp and web use are counted apart, so that using the portal does not use up
a farmer's WhatsApp limit.
"""

import enum
import logging
from datetime import datetime, timedelta

from app.core import counters
from app.core.config import settings
from app.core.time import in_pakistan

logger = logging.getLogger(__name__)

HOUR = 3600
DAY = 24 * HOUR
# The date is in the key, so the counter only has to outlive its day.
DAILY_COUNTER_TTL = 2 * DAY


class Limit(str, enum.Enum):
    hourly = "hourly limit"
    farmer_day = "daily limit of this farmer"
    total_day = "daily limit of the whole service"


# Sent once per hour or day. Later messages get no reply.
NOTICES = {
    Limit.hourly: (
        "آپ نے تھوڑی دیر میں بہت سے پیغامات بھیجے ہیں، اس لیے ہم ابھی مزید جواب نہیں دے سکتے۔ "
        "براہ کرم ایک گھنٹے بعد اپنا سوال دوبارہ بھیجیں۔ "
        "اس سے پہلے بھیجے گئے پیغامات کا جواب نہیں آئے گا۔ "
        "فوری مسئلے کے لیے زرعی توسیعی کارکن سے رابطہ کریں۔\n\n"
        "You have sent many messages in a short time, so we cannot answer more right now. "
        "Please send your question again in one hour. "
        "Messages sent before then will not be answered. "
        "For an urgent problem, contact an agricultural extension worker."
    ),
    Limit.farmer_day: (
        "آج کے لیے آپ کے سوالات کی حد پوری ہو گئی ہے۔ "
        "براہ کرم کل اپنا سوال دوبارہ بھیجیں۔ "
        "آج بھیجے گئے مزید سوالات کا جواب نہیں آئے گا۔ "
        "فوری مسئلے کے لیے زرعی توسیعی کارکن سے رابطہ کریں۔\n\n"
        "You have reached your question limit for today. "
        "Please send your question again tomorrow. "
        "More questions sent today will not be answered. "
        "For an urgent problem, contact an agricultural extension worker."
    ),
    Limit.total_day: (
        "معذرت، ہماری سروس آج مزید سوالات کے جواب نہیں دے سکتی۔ "
        "براہ کرم کل اپنا سوال دوبارہ بھیجیں۔ "
        "آج بھیجے گئے مزید سوالات کا جواب نہیں آئے گا۔ "
        "فوری مسئلے کے لیے زرعی توسیعی کارکن سے رابطہ کریں۔\n\n"
        "Sorry, our service cannot answer more questions today. "
        "Please send your question again tomorrow. "
        "More questions sent today will not be answered. "
        "For an urgent problem, contact an agricultural extension worker."
    ),
}


# ── Keys ──────────────────────────────────────────────────────

def pakistan_day(now: datetime) -> str:
    return in_pakistan(now).strftime("%Y-%m-%d")


def seconds_left_today(now: datetime) -> int:
    """Seconds until midnight in Pakistan."""
    local = in_pakistan(now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return max(1, int((midnight - local).total_seconds()))


def messages_key(channel: str, phone: str) -> str:
    return f"limit:messages:{channel}:{phone}"


def farmer_key(channel: str, phone: str, now: datetime) -> str:
    return f"gemini:calls:{channel}:{phone}:{pakistan_day(now)}"


def total_key(now: datetime) -> str:
    return f"gemini:calls:all:{pakistan_day(now)}"


# ── Gemini calls ──────────────────────────────────────────────

def record_call(client, phone: str, channel: str, now: datetime):
    """
    Count one Gemini call. Call this just before making it. If Redis cannot
    count, this raises and the call is not made.
    """
    total, _ = counters.hit(client, total_key(now), DAILY_COUNTER_TTL)
    counters.hit(client, farmer_key(channel, phone, now), DAILY_COUNTER_TTL)
    if total == settings.GEMINI_DAILY_CALLS_TOTAL:
        logger.error(
            f"The daily Gemini cap of {total} calls is reached. Farmers get a "
            f"notice until midnight in Pakistan (GEMINI_DAILY_CALLS_TOTAL)"
        )


def _over(total: str | None, farmer: str | None) -> Limit | None:
    if int(total or 0) >= settings.GEMINI_DAILY_CALLS_TOTAL:
        return Limit.total_day
    if int(farmer or 0) >= settings.GEMINI_DAILY_CALLS_PER_FARMER:
        return Limit.farmer_day
    return None


def daily_limit(client, phone: str, channel: str, now: datetime) -> Limit | None:
    """The daily cap that stops another turn for this farmer, if any."""
    return _over(client.get(total_key(now)), client.get(farmer_key(channel, phone, now)))


async def daily_limit_async(client, phone: str, channel: str, now: datetime) -> Limit | None:
    return _over(
        await client.get(total_key(now)),
        await client.get(farmer_key(channel, phone, now)),
    )


# ── The notice on WhatsApp ────────────────────────────────────

def claim_notice(
    client, phone: str, limit: Limit, message_id: str, seconds: int, now: datetime
) -> bool:
    """
    True if this message is the one that gets the notice for this hour or day.

    The key holds the message's id, so a retry of the same message still gets
    it when the first try failed after this point.
    """
    period = "" if limit is Limit.hourly else f":{pakistan_day(now)}"
    key = f"limit:notice:{limit.name}:{phone}{period}"
    if client.set(key, message_id, nx=True, ex=seconds):
        return True
    return client.get(key) == message_id
