"""M14: phone numbers, message ids, places and tokens stay out of the logs.

A WhatsApp message id contains the sender's phone number in base64.
"""

import ast
import base64
import logging
import os
import re
import socket
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services import satellite
from app.services.agent import runner
from app.services.whatsapp import SendResult
from app.tasks import advisory_tasks, report_tasks
from fakes import FakeQueue, FakeRedis, post_signed, wants_reports, whatsapp_payload

ROOT = Path(__file__).resolve().parent.parent
PHONE = "+923001234567"
DIGITS = PHONE[1:]


def wamid(number):
    inside = b"\x1c\x18\x0c" + DIGITS.encode() + bytes([number])
    return "wamid." + base64.b64encode(inside).decode()


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.INFO)
    return caplog


def assert_private(text, *also):
    for secret in (DIGITS, "wamid.", *also):
        assert secret not in text, text


# ── What the app writes ───────────────────────────────────────

def test_a_message_that_goes_wrong_everywhere(client, engine, monkeypatch, logs):
    queue = FakeQueue().replace(monkeypatch, advisory_tasks.process_farmer_messages)

    def broken_agent(**kwargs):
        raise RuntimeError("agent down")

    monkeypatch.setattr(runner, "run_agent_turn", broken_agent)
    monkeypatch.setattr(
        advisory_tasks, "send_whatsapp_sync",
        lambda phone, text: SendResult(ok=False, error="HTTP 400"),
    )

    queue.broken = True
    assert post_signed(client, whatsapp_payload(message_id=wamid(1))).status_code == 503
    queue.broken = False
    post_signed(client, whatsapp_payload(message_id=wamid(1)))
    clock = [utcnow()]
    monkeypatch.setattr(advisory_tasks, "_now", lambda: clock[0])

    class Clock:
        def advance(self, seconds):
            clock[0] += timedelta(seconds=seconds)

    queue.work_all(Clock())
    post_signed(client, whatsapp_payload(message_id=wamid(2), type="audio", audio={}))
    failed = {
        "id": wamid(3), "status": "failed", "recipient_id": DIGITS,
        "errors": [{"code": 131047, "title": "Re-engagement message"}],
    }
    body = whatsapp_payload()
    body["entry"][0]["changes"][0]["value"] = {"statuses": [failed]}
    assert post_signed(client, body).status_code == 200

    for words in ("Could not queue", "Agent failed", "Giving up", "Unsupported", "could not deliver"):
        assert words in logs.text
    assert_private(logs.text)


def test_a_message_that_cannot_be_saved(client, monkeypatch, logs):
    from app.api.routes import webhooks

    async def broken(message, db):
        raise RuntimeError("database down")

    monkeypatch.setattr(webhooks, "_store_message", broken)
    assert post_signed(client, whatsapp_payload(message_id=wamid(1))).status_code == 503
    assert "Could not save" in logs.text
    assert_private(logs.text)


def test_the_cleanup_job(engine, monkeypatch, logs):
    FakeQueue().replace(monkeypatch, advisory_tasks.process_farmer_messages)
    old = utcnow() - timedelta(hours=1)
    with Session(engine) as db:
        db.add(WhatsAppMessage(
            message_id=wamid(1), phone=PHONE, kind="text", text="hi", sent_at=old,
            status=MessageStatus.processing, processing_started_at=old,
        ))
        db.commit()
    advisory_tasks.cleanup_stuck_advisories.apply().get()
    assert "sending the apology" in logs.text
    assert_private(logs.text)


@pytest.mark.parametrize("result", [
    SendResult(ok=True, message_id=wamid(1)), SendResult(ok=False, error="131047"),
])
def test_the_weekly_report(engine, monkeypatch, logs, result):
    monkeypatch.setattr(report_tasks, "redis_client", FakeRedis())
    monkeypatch.setattr(report_tasks, "send_whatsapp_sync", lambda phone, text: result)
    with Session(engine) as db:
        farmer = Farmer(phone_number=PHONE, name="Test")
        db.add_all([farmer, Field(farmer_phone=PHONE, name="North", crop_type="wheat")])
        wants_reports(db, PHONE)
        db.commit()
        farmer_id = str(farmer.id)
    report_tasks.send_farmer_report.apply(args=[farmer_id, "2026-W51"])
    assert "Weekly report" in logs.text
    assert_private(logs.text)


def test_the_weather(monkeypatch, logs):
    def broken(url, params):
        raise ConnectionError(f"{url}?latitude={params['latitude']}&longitude={params['longitude']}")

    monkeypatch.setattr(satellite.openmeteo, "weather_api", broken)
    assert satellite.get_weather_for_field(31.5204, 74.3587) == {}
    assert "Weather" in logs.text
    assert_private(logs.text, "31.52", "74.35")


PRIVATE = re.compile(
    r"phone|from_number|recipient|message_id|wamid|latitude|longitude|query_text|^to$|^key$"
)
SAFE = ("mask_phone(", "message_ref(", "len(")


def test_no_log_call_formats_a_private_value():
    """Covers the calls the flows above do not reach."""
    found = []
    for path in (ROOT / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and ast.unparse(node.func.value) == "logger"
            ):
                continue
            for part in ast.walk(node):
                if isinstance(part, ast.FormattedValue):
                    source = ast.unparse(part.value)
                    if PRIVATE.search(source) and not source.startswith(SAFE):
                        found.append(f"{path.name}:{node.lineno}: {source}")
    assert found == []


# ── The safety layer ──────────────────────────────────────────

@pytest.mark.parametrize("text", [
    f"no plus {DIGITS} here", f"GET /api/v1/farmers/{PHONE}", "/farmers/%2B923001234567",
    "local 03001234567", "spaced +92 300-123 4567", f"key whatsapp:lock:{PHONE}",
    wamid(1), "phone='923001234567'",
])
def test_the_formatter_masks_what_a_call_forgot(text):
    from app.core.logs import mask

    masked = mask(text)
    assert not re.search(r"3001234567|300-123|wamid", masked), masked


@pytest.mark.parametrize("text", [
    "2026-12-23 14:03:00,123 INFO", "Task x[123e4567-e89b-12d3-a456-426614174000] received",
    "succeeded in 0.031000000002s", "port 8000, 1000 calls", "id 00000000-0000-0000-0000-123456789012",
])
def test_the_formatter_leaves_other_numbers(text):
    from app.core.logs import mask

    assert mask(text) == text


def test_tracebacks_are_masked_in_the_workers():
    """Celery calls our function after it has made its log handlers."""
    import io

    from celery import signals

    from app.tasks import celery_app  # noqa: F401 (connects the signals)

    out = io.StringIO()
    logger = logging.Logger("worker")
    handler = logging.StreamHandler(out)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    for signal in (signals.after_setup_logger, signals.after_setup_task_logger):
        signal.send(sender=None, logger=logger)
        try:
            raise ValueError(f"no such farmer {PHONE}")
        except ValueError:
            logger.exception("Task failed")
    assert out.getvalue().count("ValueError") >= 2
    assert_private(out.getvalue())


# ── The real server ───────────────────────────────────────────

@pytest.fixture(scope="module")
def server_output():
    """Start uvicorn, make requests with private values, and return the answers and its log."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--no-proxy-headers"],
        cwd=ROOT, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    )
    answers = {}
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20, trust_env=False) as http:
            for _ in range(300):
                try:
                    answers["health"] = http.get("/health")
                    break
                except httpx.TransportError:
                    time.sleep(0.1)
            http.get(f"/api/v1/farmers/{PHONE}")
            http.get("/api/v1/webhooks/webhook", params={
                "hub.mode": "subscribe", "hub.verify_token": "test-verify", "hub.challenge": "42",
            })
            answers["ready"] = http.get("/ready")
    finally:
        process.terminate()
        output = process.communicate(timeout=20)[0]
    return answers, output


def test_the_access_log_hides_phones_and_the_verify_token(server_output):
    answers, output = server_output
    assert answers["health"].status_code == 200
    assert "/api/v1/farmers/" in output and "/api/v1/webhooks/webhook" in output
    assert_private(output, "test-verify", "hub.")


def test_the_real_server_is_not_ready_without_postgres_and_redis(server_output):
    """conftest points both at a port nobody listens on."""
    answers, output = server_output
    assert (answers["ready"].status_code, answers["ready"].json()) == (503, {"status": "not ready"})
    assert "postgres is not available" in output and "redis is not available" in output
