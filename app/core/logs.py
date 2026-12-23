# app/core/logs.py
"""
Keep farmers' data out of the logs.

Log calls use mask_phone() and message_ref(). A second layer masks whatever a
call forgot, and tracebacks and other libraries, just before a line is written.
"""

import hashlib
import logging
import re

FORMAT = "[%(asctime)s: %(levelname)s] %(name)s: %(message)s"

_WAMID = re.compile(r"wamid\.[\w+/=-]+")
# UUIDs come first, so their digits are not taken for a phone number.
_PHONE = re.compile(
    r"(?P<uuid>\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b)"
    r"|(?:\+|%2B)\d(?:(?:%20|[ .()-])*\d){7,14}(?!\d)"
    r"|(?<![\d.])\d{10,15}(?!\d)"
)


def mask_phone(phone) -> str:
    """+923001234567 becomes +92…4567."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) < 8:
        return "(no phone)"
    return f"+{digits[:2]}…{digits[-4:]}"


def message_ref(message_id) -> str:
    """
    A short stand-in for a WhatsApp message id, which contains the phone number.
    The same id always gives the same reference.
    """
    if not message_id:
        return "wa:none"
    return "wa:" + hashlib.sha256(str(message_id).encode()).hexdigest()[:10]


def mask(text: str) -> str:
    """Mask every phone number and WhatsApp message id in a finished log line."""
    text = _WAMID.sub(lambda found: message_ref(found.group()), text)
    return _PHONE.sub(
        lambda found: found.group() if found.group("uuid")
        else mask_phone(found.group().replace("%2B", "+").replace("%20", " ")),
        text,
    )


class MaskingFormatter(logging.Formatter):
    """Lets another formatter do its work, then masks the result."""

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        return mask(self.inner.format(record))


def protect(logger: logging.Logger, **_kwargs):
    """Mask everything the handlers of this logger write."""
    for handler in logger.handlers:
        inner = handler.formatter or logging.Formatter()
        if not isinstance(inner, MaskingFormatter):
            handler.setFormatter(MaskingFormatter(inner))


def quiet_libraries():
    """These log whole URLs, with farm coordinates or signed photo links."""
    for name in ("httpx", "httpcore", "requests_cache"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # Its retry warnings show the URL too.
    logging.getLogger("urllib3").setLevel(logging.ERROR)


def _drop_query(record: logging.LogRecord) -> bool:
    """Uvicorn's access log: the query holds phones and the webhook verify token."""
    if isinstance(record.args, tuple) and len(record.args) == 5:
        client, method, path, version, status = record.args
        record.args = (client, method, str(path).split("?")[0], version, status)
    return True


def set_up_api():
    """
    Called when the API starts. Uvicorn sets up only its own loggers, so without
    this the app's INFO lines are lost.
    """
    app_logger = logging.getLogger("app")
    app_logger.setLevel(logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(FORMAT))
        root.addHandler(handler)

    access = logging.getLogger("uvicorn.access")
    if _drop_query not in access.filters:
        access.addFilter(_drop_query)
    for logger in (root, access, logging.getLogger("uvicorn"), logging.getLogger("uvicorn.error")):
        protect(logger)
    quiet_libraries()
