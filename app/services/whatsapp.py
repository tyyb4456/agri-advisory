# app/services/whatsapp.py

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from app.core.config import settings
from app.core.logs import mask_phone, message_ref
from app.core.time import utcnow
from app.schemas.types import normalize_phone

logger = logging.getLogger(__name__)

GRAPH_URL = "https://graph.facebook.com/v25.0"

# Replaced in tests with httpx.MockTransport. None means the real network.
_transport: httpx.AsyncBaseTransport | None = None

# Meta error codes worth trying again later: unknown or temporary API errors
# and rate limits. Everything else, such as 131047 (outside the 24-hour window)
# or a bad token, will fail again.
TEMPORARY_ERROR_CODES = {1, 2, 4, 80007, 130429, 131000, 131016, 131056}

# The person told WhatsApp that they want no more marketing messages from us.
STOPPED_MARKETING = 131050

# Not questions, so they get no reply at all.
IGNORED_TYPES = {"reaction", "system"}


# ── Sending ───────────────────────────────────────────────────

@dataclass(frozen=True)
class SendResult:
    """What WhatsApp said about one outgoing message."""

    ok: bool
    message_id: str | None = None   # Meta's id for the message, when accepted
    temporary: bool = False         # worth trying again later
    error: str | None = None
    code: int | None = None         # Meta's error code


@dataclass(frozen=True)
class Template:
    """An approved message template, the only thing Meta accepts after 24 hours."""

    name: str
    language: str
    # {{1}}, {{2}}, ... in the body. Not in the repr: names and login codes.
    values: tuple[str, ...] = field(default=(), repr=False)
    # The code of an authentication template, for its copy button.
    button: str | None = field(default=None, repr=False)

    def payload(self) -> dict:
        # Meta refuses line breaks, tabs, long gaps and empty values.
        values = [re.sub(r"\s+", " ", value).strip() or "-" for value in self.values]
        components = []
        if values:
            components.append({
                "type": "body",
                "parameters": [{"type": "text", "text": value} for value in values],
            })
        if self.button is not None:
            components.append({
                "type": "button",
                "sub_type": "url",
                "index": "0",
                "parameters": [{"type": "text", "text": self.button}],
            })
        return {
            "name": self.name,
            "language": {"code": self.language},
            "components": components,
        }


async def send_whatsapp_message(to: str, message: str | Template) -> SendResult:
    """
    Send a text or a template. 'to' is in international format, e.g. +923001234567.

    "Accepted" only means Meta took the message. A later delivery failure, for
    example outside the 24-hour window, arrives as a status webhook.
    """
    if not settings.WHATSAPP_TOKEN or not settings.WHATSAPP_PHONE_NUMBER_ID:
        return SendResult(ok=False, error="WhatsApp sending is not configured")

    payload = {
        "messaging_product": "whatsapp",
        "to": to.replace("+", ""),   # Meta wants no + prefix
    }
    if isinstance(message, Template):
        payload |= {"type": "template", "template": message.payload()}
    else:
        payload |= {"type": "text", "text": {"body": message[:4096]}}
    url = f"{GRAPH_URL}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}

    try:
        async with httpx.AsyncClient(timeout=10.0, transport=_transport) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.TransportError as exc:
        return SendResult(ok=False, temporary=True, error=f"network error: {exc!r}")

    if response.is_success:
        try:
            message_id = response.json()["messages"][0]["id"]
        except (ValueError, KeyError, IndexError, TypeError):
            message_id = None
        return SendResult(ok=True, message_id=message_id)

    return _error_result(response)


def _error_result(response: httpx.Response) -> SendResult:
    code = None
    message = response.text[:200]
    try:
        error = response.json().get("error") or {}
        code = error.get("code")
        message = error.get("message") or message
    except (ValueError, AttributeError):
        pass

    temporary = (
        response.status_code >= 500
        or response.status_code == 429
        or code in TEMPORARY_ERROR_CODES
    )
    detail = f"HTTP {response.status_code}"
    if code is not None:
        detail += f", code {code}"
    return SendResult(ok=False, temporary=temporary, error=f"{detail}: {message}", code=code)


def send_whatsapp_sync(to: str, message: str | Template) -> SendResult:
    """
    The one way Celery tasks send WhatsApp messages. Never raises; logs the result.
    """
    try:
        result = asyncio.run(send_whatsapp_message(to, message))
    except Exception as exc:   # includes Celery's soft time limit
        result = SendResult(ok=False, temporary=True, error=f"send crashed: {exc!r}")

    if result.ok:
        logger.info(f"WhatsApp accepted a message to {mask_phone(to)}, id {message_ref(result.message_id)}")
    else:
        kind = "temporary" if result.temporary else "permanent"
        logger.warning(
            f"WhatsApp message to {mask_phone(to)} was NOT sent ({kind} error): {result.error}"
        )
    return result


# ── Reading webhooks ──────────────────────────────────────────

def _items(container, key) -> list:
    """container[key] if it is a list of dicts, else []. Meta payloads vary."""
    if not isinstance(container, dict):
        return []
    value = container.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _webhook_values(payload) -> list[dict]:
    values = []
    for entry in _items(payload, "entry"):
        for change in _items(entry, "changes"):
            value = change.get("value")
            if isinstance(value, dict):
                values.append(value)
    return values


def _sent_at(msg: dict) -> datetime:
    try:
        return datetime.fromtimestamp(int(msg.get("timestamp")), UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return utcnow()


def extract_messages(payload) -> list[dict]:
    """
    Every farmer message in a WhatsApp Cloud API webhook, in payload order.

    Each item:
    {
        "message_id":  str,
        "from_number": str,          # e.g. "+923001234567"
        "kind":        "text" | "image" | "location" | "unsupported" | "ignored",
        "meta_type":   str,          # Meta's own type, e.g. "audio"
        "text":        str | None,
        "image_url":   str | None,   # Graph API URL; needs the token to fetch
        "latitude":    float | None,
        "longitude":   float | None,
        "sent_at":     datetime,     # from Meta's timestamp, UTC
    }

    Delivery and read receipts are not messages and are never returned.
    """
    found = []
    for value in _webhook_values(payload):
        for msg in _items(value, "messages"):
            message_id = msg.get("id")
            sender = msg.get("from")
            if not message_id or not sender:
                logger.warning("WhatsApp message without an id or sender, skipped")
                continue
            try:
                # Meta sends digits only; this gives the same +digits as before.
                phone = normalize_phone(str(sender))
            except ValueError:
                logger.warning(f"WhatsApp message {message_ref(message_id)} from an invalid number, skipped")
                continue
            found.append(_normalise(msg, str(message_id)[:100], phone))
    return found


def _normalise(msg: dict, message_id: str, from_number: str) -> dict:
    meta_type = str(msg.get("type") or "unknown")
    item = {
        "message_id":  message_id,
        "from_number": from_number,
        "kind":        "unsupported",
        "meta_type":   meta_type,
        "text":        None,
        "image_url":   None,
        "latitude":    None,
        "longitude":   None,
        "sent_at":     _sent_at(msg),
    }

    if meta_type in IGNORED_TYPES:
        item["kind"] = "ignored"

    elif meta_type == "text":
        item["kind"] = "text"
        item["text"] = (msg.get("text") or {}).get("body")

    elif meta_type == "image":
        image = msg.get("image") or {}
        if image.get("id"):
            item["kind"] = "image"
            item["text"] = image.get("caption")   # optional
            item["image_url"] = f"{GRAPH_URL}/{image['id']}"

    elif meta_type == "location":
        location = msg.get("location") or {}
        try:
            latitude = float(location["latitude"])
            longitude = float(location["longitude"])
        except (KeyError, TypeError, ValueError):
            latitude = longitude = None
        # Out of range is as unusable as missing; the database refuses it too.
        if latitude is not None and -90 <= latitude <= 90 and -180 <= longitude <= 180:
            item["latitude"], item["longitude"] = latitude, longitude
            item["kind"] = "location"


    if item["kind"] == "unsupported":
        logger.info(f"Unsupported WhatsApp message '{meta_type}' from {mask_phone(from_number)}")
    return item


def extract_failed_deliveries(payload) -> list[dict]:
    """Status callbacks saying one of our messages could not be delivered."""
    failures = []
    for value in _webhook_values(payload):
        for status in _items(value, "statuses"):
            if status.get("status") != "failed":
                continue
            errors = "; ".join(
                f"code {error.get('code')}: {error.get('title') or error.get('message')}"
                for error in _items(status, "errors")
            ) or "no reason given"
            failures.append({
                "message_id": status.get("id"),
                "recipient":  status.get("recipient_id"),
                "error":      errors,
                "codes":      {error.get("code") for error in _items(status, "errors")},
            })
    return failures
