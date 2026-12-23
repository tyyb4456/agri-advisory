"""Chat history in Redis, by phone number."""

import json
import logging

import redis as redis_lib
from celery.exceptions import SoftTimeLimitExceeded
from langchain_core.messages import AIMessage, HumanMessage

from app.core.config import settings
from app.core.logs import mask_phone

logger = logging.getLogger(__name__)

redis_client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)

HISTORY_TTL = 60 * 60 * 24 * 7   # 7 days
HISTORY_LIMIT = 40               # keep last 20 user/assistant pairs


def _history_key(phone: str) -> str:
    # v2: older chats contain doses and invented health scores. They are never
    # loaded, and Redis deletes them after HISTORY_TTL.
    return f"whatsapp:history:v2:{phone}"


def load_history(phone: str) -> list:
    """Load prior turns from Redis. Returns [] if Redis is unavailable."""
    try:
        raw = redis_client.lrange(_history_key(phone), 0, -1)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning(f"Could not load history for {mask_phone(phone)}: {exc}")
        return []

    messages = []
    for item in raw:
        try:
            entry = json.loads(item)
        except (TypeError, ValueError):
            continue
        content = entry.get("content") or ""
        if entry.get("role") == "human":
            messages.append(HumanMessage(content=content))
        elif entry.get("role") == "ai":
            messages.append(AIMessage(content=content))
    return messages


def save_history(phone: str, human_text: str, ai_text: str):
    """Append one exchange to Redis and trim to the recent window."""
    key = _history_key(phone)
    try:
        pipe = redis_client.pipeline()
        pipe.rpush(
            key,
            json.dumps({"role": "human", "content": human_text}, ensure_ascii=False),
            json.dumps({"role": "ai", "content": ai_text}, ensure_ascii=False),
        )
        pipe.ltrim(key, -HISTORY_LIMIT, -1)
        pipe.expire(key, HISTORY_TTL)
        pipe.execute()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning(f"Could not save history for {mask_phone(phone)}: {exc}")
