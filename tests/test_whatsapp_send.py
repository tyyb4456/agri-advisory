"""M5 and m3: say honestly whether WhatsApp accepted a message, through one helper."""

import logging
import re
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logs import message_ref
from app.models.farmer import Farmer
from app.models.field import Field
from app.services import whatsapp
from app.services.whatsapp import SendResult
from app.tasks import report_tasks
from fakes import FakeRedis, wants_reports

ROOT = Path(__file__).resolve().parent.parent
PHONE = "+923001234567"


@pytest.fixture
def meta(monkeypatch):
    """A fake Graph API. Set .reply to a response or an exception."""
    monkeypatch.setattr(settings, "WHATSAPP_TOKEN", "token")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "123")

    class Meta:
        reply = httpx.Response(200, json={"messages": [{"id": "wamid.sent"}]})
        requests = []

    def handle(request):
        Meta.requests.append(request)
        if isinstance(Meta.reply, Exception):
            raise Meta.reply
        return Meta.reply

    Meta.requests = []
    monkeypatch.setattr(whatsapp, "_transport", httpx.MockTransport(handle))
    return Meta


def meta_error(status, code, message="error"):
    return httpx.Response(
        status, json={"error": {"code": code, "message": message, "type": "OAuthException"}}
    )


def test_accepted_message_returns_metas_id(meta):
    result = whatsapp.send_whatsapp_sync(PHONE, "hello")
    assert result == SendResult(ok=True, message_id="wamid.sent")
    [request] = meta.requests
    assert request.url.host == "graph.facebook.com"
    assert b'"to":"923001234567"' in request.content.replace(b" ", b"")


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500, text="oops"),
        httpx.Response(503, text="busy"),
        meta_error(429, 4, "too many calls"),
        meta_error(400, 130429, "rate limit hit"),
        meta_error(400, 131056, "pair rate limit"),
        meta_error(500, 2, "service unavailable"),
        httpx.ConnectTimeout("slow"),
        httpx.ConnectError("no route"),
    ],
)
def test_temporary_errors_are_marked_temporary(meta, reply):
    meta.reply = reply
    result = whatsapp.send_whatsapp_sync(PHONE, "hello")
    assert result.ok is False
    assert result.temporary is True
    assert result.error


@pytest.mark.parametrize(
    "reply, code",
    [
        (meta_error(400, 131047, "Re-engagement message"), "131047"),
        (meta_error(400, 100, "Invalid parameter"), "100"),
        (meta_error(401, 190, "Invalid OAuth access token"), "190"),
    ],
)
def test_permanent_errors_are_not_retried(meta, reply, code):
    meta.reply = reply
    result = whatsapp.send_whatsapp_sync(PHONE, "hello")
    assert (result.ok, result.temporary) == (False, False)
    assert code in result.error


def test_missing_credentials_are_a_permanent_error(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_TOKEN", "")
    result = whatsapp.send_whatsapp_sync(PHONE, "hello")
    assert (result.ok, result.temporary) == (False, False)
    assert "not configured" in result.error


def test_logs_say_what_really_happened(meta, caplog):
    caplog.set_level(logging.INFO)
    whatsapp.send_whatsapp_sync(PHONE, "hello")
    assert "accepted" in caplog.text and message_ref("wamid.sent") in caplog.text

    caplog.clear()
    meta.reply = meta_error(400, 131047, "Re-engagement message")
    whatsapp.send_whatsapp_sync(PHONE, "hello")
    assert "NOT sent" in caplog.text
    assert "accepted" not in caplog.text


# ── Weekly reports ────────────────────────────────────────────

@pytest.fixture
def farmer_id(engine, monkeypatch):
    monkeypatch.setattr(report_tasks, "redis_client", FakeRedis())
    with Session(engine) as db:
        farmer = Farmer(phone_number=PHONE, name="Test Farmer")
        db.add(farmer)
        db.flush()
        db.add(Field(farmer_phone=PHONE, name="North", crop_type="wheat",
                     latitude=31.5, longitude=74.3))
        wants_reports(db, PHONE)
        db.commit()
        return str(farmer.id)


def send_report(farmer_id, week="2026-W51"):
    return report_tasks.send_farmer_report.apply(args=[farmer_id, week])


@pytest.fixture
def report_results(monkeypatch):
    tries, results = [], []

    def fake_send(phone, text):
        tries.append(phone)
        return results.pop(0) if results else SendResult(ok=True, message_id="wamid.r")

    monkeypatch.setattr(report_tasks, "send_whatsapp_sync", fake_send)
    return tries, results


def test_rejected_report_is_logged_as_not_sent(farmer_id, report_results, caplog):
    tries, results = report_results
    results.append(SendResult(ok=False, temporary=False, error="131047 outside window"))
    caplog.set_level(logging.INFO)

    assert send_report(farmer_id).get()["status"] == "not_sent"
    assert len(tries) == 1
    assert "Weekly report sent" not in caplog.text
    assert "131047" in caplog.text


def test_report_is_retried_after_a_temporary_error(farmer_id, report_results, caplog):
    tries, results = report_results
    results.append(SendResult(ok=False, temporary=True, error="HTTP 503"))
    caplog.set_level(logging.INFO)

    send_report(farmer_id)
    assert len(tries) == 2
    assert "Weekly report sent" in caplog.text and message_ref("wamid.r") in caplog.text
    # Sent, so the same week is not sent again.
    send_report(farmer_id)
    assert len(tries) == 2


# ── m3: one engine, one send helper ───────────────────────────

def app_sources():
    return {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
        for path in (ROOT / "app").rglob("*.py")
    }


def test_there_is_one_sync_engine():
    users = [
        name for name, text in app_sources().items()
        if re.search(r"\bcreate_engine\(", text)
    ]
    assert users == ["app/core/sync_db.py"]


def test_there_is_one_send_helper():
    callers = [
        name for name, text in app_sources().items()
        if "send_whatsapp_message(" in text or "asyncio.run(" in text
    ]
    assert callers == ["app/services/whatsapp.py"]


def test_webhook_docstring_no_longer_mentions_field_health():
    text = (ROOT / "app/api/routes/webhooks.py").read_text(encoding="utf-8")
    assert "field health" not in text
