"""The privacy notice, the commands, and weekly reports only for those who asked (M5)."""

import json
import logging
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.core.time import utcnow
from app.models.advisory import AdvisoryRequest
from app.models.contact import Contact
from app.models.escalation import Escalation
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services import contacts, usage, whatsapp
from app.services.whatsapp import SendResult, Template
from app.tasks import advisory_tasks, report_tasks
from fakes import FakeQueue, FakeRedis, post_signed, wants_reports, whatsapp_payload

PHONE = "+923001234567"


@pytest.fixture
def notice_on(monkeypatch):
    monkeypatch.setattr(contacts, "NOTICE_VERSION", 1)


@pytest.fixture
def queue(monkeypatch):
    return FakeQueue().replace(monkeypatch, advisory_tasks.process_farmer_messages)


class Clock:
    def __init__(self):
        self.now = utcnow()

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(advisory_tasks, "_now", lambda: c.now)
    return c


@pytest.fixture
def write(engine, client, queue, sent, gemini, clock):
    """One WhatsApp message through the webhook and the worker. Returns the new replies."""
    count = [0]

    def _write(text="hello", **content):
        count[0] += 1
        before = len(sent)
        content = content or {"type": "text", "text": {"body": text}}
        post_signed(client, whatsapp_payload(message_id=f"wamid.{count[0]}", **content))
        queue.work_all(clock)
        return [reply for _, reply in sent[before:]]

    return _write


@pytest.fixture
def rows(engine):
    def _rows(model):
        with Session(engine) as db:
            return db.scalars(select(model)).all()

    return _rows


# ── The notice ────────────────────────────────────────────────

def test_the_first_reply_has_the_notice_and_the_next_has_not(write, rows, notice_on):
    [first] = write()
    assert first == f"answer\n\n{contacts.NOTICE}"
    [contact] = rows(Contact)
    assert contact.notice_version == 1 and contact.notice_at
    assert write() == ["answer"]


def test_a_new_version_is_shown_once_again(write, notice_on, monkeypatch):
    write()
    monkeypatch.setattr(contacts, "NOTICE_VERSION", 2)
    assert contacts.NOTICE in write()[0]
    assert write() == ["answer"]


def test_a_voice_note_gets_the_notice_too(write, notice_on):
    [reply] = write(type="audio", audio={})
    assert reply.startswith(advisory_tasks.UNSUPPORTED_REPLY) and reply.endswith(contacts.NOTICE)


def test_the_notice_waits_until_a_reply_was_accepted(write, rows, notice_on, monkeypatch):
    results = [SendResult(ok=False, error="131026"), SendResult(ok=True, message_id="wamid.out")]
    tries = []

    def send(phone, text):
        tries.append(text)
        return results.pop(0)

    monkeypatch.setattr(advisory_tasks, "send_whatsapp_sync", send)
    write()
    assert rows(Contact) == []
    write()
    assert [contacts.NOTICE in text for text in tries] == [True, True]
    assert rows(Contact)[0].notice_version == 1


def test_a_very_long_reply_is_not_cut_for_the_notice(write, rows, gemini, notice_on):
    gemini.replies = ["word " * 780]
    [reply] = write()
    assert contacts.NOTICE not in reply and rows(Contact) == []
    assert contacts.NOTICE in write()[0]


def test_the_answer_comes_even_if_contacts_cannot_be_read(write, engine, notice_on, caplog):
    Contact.__table__.drop(engine)
    assert write() == ["answer"]
    assert PHONE not in caplog.text


def test_the_notice_fits_in_one_message():
    longest = max([advisory_tasks.UNSUPPORTED_REPLY, *contacts.REPLIES.values()], key=len)
    assert len(f"{longest}\n\n{contacts.NOTICE}") < contacts.MAX_MESSAGE


def test_the_notice_names_commands_that_work():
    import re

    named = re.findall(r'"([^"]+)"', contacts.NOTICE)
    named += re.findall(r"\b[A-Z]{4,}(?: [A-Z]+)+\b", contacts.NOTICE)
    assert len(named) == 6
    assert {contacts.command_in(name) for name in named} == set(contacts.COMMANDS)


# ── Commands ──────────────────────────────────────────────────

@pytest.mark.parametrize("text, command", [
    ("REPORT ON", "report_on"), (" report  on! ", "report_on"), ("رپورٹ شروع", "report_on"),
    ("*Stop*", "report_off"), ("رپورٹ بند۔", "report_off"), ("Report Off.", "report_off"),
    ('"DELETE DATA"', "delete_data"), ("ڈیٹا حذف", "delete_data"), ("ڈيٹا حذف", "delete_data"),
    ("how do I stop rust?", None), ("stop the water?", None), ("delete data about my field?", None),
    ("start", None), ("report", None), ("", None), (None, None), ("؟", None),
])
def test_only_the_whole_message_is_a_command(text, command):
    assert contacts.command_in(text) == command


def test_reports_are_switched_on_and_off_without_gemini(write, rows, gemini):
    assert write("REPORT ON") == [contacts.REPLIES["report_on"]]
    [contact] = rows(Contact)
    assert contact.weekly_report is True and contact.weekly_report_at
    assert write("رپورٹ بند") == [contacts.REPLIES["report_off"]]
    assert rows(Contact)[0].weekly_report is False
    assert gemini.agent_calls == [] and rows(AdvisoryRequest) == []
    assert [m.reply_kind for m in rows(WhatsAppMessage)] == ["notice", "notice"]


def test_stopping_works_over_every_limit(write, rows, engine, monkeypatch):
    with Session(engine) as db:
        wants_reports(db, PHONE)
        db.commit()
    monkeypatch.setattr(settings, "GEMINI_DAILY_CALLS_TOTAL", 0)
    # No Gemini is needed, so the daily limit does not matter.
    assert write("STOP") == [contacts.REPLIES["report_off"]]
    write("REPORT ON")
    monkeypatch.setattr(settings, "PHONE_MESSAGES_PER_HOUR", 0)
    assert write("STOP") == [usage.NOTICES[usage.Limit.hourly]]
    assert rows(Contact)[0].weekly_report is False


def test_delete_data_opens_a_case_and_deletes_nothing(write, rows, engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali"))
        db.commit()
    assert write("DELETE DATA") == [contacts.REPLIES["delete_data"]]
    [case] = rows(Escalation)
    assert (case.reason, case.farmer_phone, case.status) == ("delete_data", PHONE, "open")
    assert len(rows(Farmer)) == 1


def test_a_request_that_cannot_be_saved_is_not_confirmed(write, engine, rows):
    Escalation.__table__.drop(engine)
    assert write("DELETE DATA") == [advisory_tasks.FAILURE_REPLY]
    assert rows(WhatsAppMessage)[0].status == MessageStatus.failed


# ── Weekly reports ────────────────────────────────────────────

@pytest.fixture
def reports(engine, monkeypatch):
    """Runs the weekly job for one farmer with a field. Returns what was sent."""
    monkeypatch.setattr(report_tasks, "redis_client", FakeRedis())
    jobs = FakeQueue().replace(monkeypatch, report_tasks.send_farmer_report)
    outbox, results = [], []

    def send(phone, message):
        outbox.append(message)
        return results.pop(0) if results else SendResult(ok=True, message_id="wamid.r")

    monkeypatch.setattr(report_tasks, "send_whatsapp_sync", send)
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali\n  Raza"))
        db.flush()
        db.add(Field(farmer_phone=PHONE, name="North", crop_type="wheat"))
        db.commit()

    def _run(before_sending=lambda: None):
        report_tasks.generate_weekly_farmer_reports.apply()
        before_sending()
        jobs.work()
        return outbox

    _run.results = results
    return _run


def add(engine, **kwargs):
    with Session(engine) as db:
        wants_reports(db, PHONE, **kwargs)
        db.commit()


def test_nobody_gets_a_report_without_asking(reports):
    assert reports() == []


def test_a_farmer_who_stopped_a_moment_ago_gets_nothing(reports, engine):
    add(engine)
    assert reports(before_sending=lambda: contacts.set_weekly_report(PHONE, False)) == []


@pytest.mark.parametrize("hours, count", [(1, 1), (24, 0), (None, 0)])
def test_without_a_template_only_recent_writers_get_a_text(reports, engine, hours, count):
    add(engine, wrote_hours_ago=hours)
    sent = reports()
    assert len(sent) == count
    assert all(isinstance(text, str) and "REPORT OFF" in text for text in sent)


def test_no_template_is_set_by_default():
    assert Settings.model_fields["WHATSAPP_REPORT_TEMPLATE"].default == ""


def test_with_a_template_everybody_who_asked_gets_it(reports, engine, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_REPORT_TEMPLATE", "weekly_report")
    add(engine, wrote_hours_ago=None)
    assert reports() == [Template("weekly_report", "ur", ("Ali\n  Raza", "1", "0"))]


def test_someone_who_stopped_marketing_is_not_asked_again(reports, engine, rows, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_REPORT_TEMPLATE", "weekly_report")
    add(engine)
    reports.results.append(SendResult(ok=False, error="stopped", code=131050))
    reports()
    assert rows(Contact)[0].weekly_report is False


def test_the_same_when_meta_says_it_later(client, engine, rows):
    add(engine)
    body = whatsapp_payload()
    body["entry"][0]["changes"][0]["value"] = {"statuses": [{
        "id": "wamid.r", "status": "failed", "recipient_id": PHONE[1:],
        "errors": [{"code": 131050, "title": "stopped"}],
    }]}
    assert post_signed(client, body).status_code == 200
    assert rows(Contact)[0].weekly_report is False


def test_the_template_message_has_the_form_meta_wants(monkeypatch):
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"code": 132001, "message": "no such template"}})

    monkeypatch.setattr(settings, "WHATSAPP_TOKEN", "token")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "123")
    monkeypatch.setattr(whatsapp, "_transport", httpx.MockTransport(handle))
    result = whatsapp.send_whatsapp_sync(PHONE, Template("weekly", "ur", ("Ali\n\t  Raza", " ")))
    assert (result.ok, result.temporary, result.code) == (False, False, 132001)
    assert requests == [{
        "messaging_product": "whatsapp", "to": PHONE[1:], "type": "template",
        "template": {
            "name": "weekly", "language": {"code": "ur"},
            "components": [{"type": "body", "parameters": [
                {"type": "text", "text": "Ali Raza"}, {"type": "text", "text": "-"},
            ]}],
        },
    }]


def test_the_logs_hold_no_message_or_phone(write, reports, engine, caplog):
    caplog.set_level(logging.INFO)
    write("DELETE DATA")
    write("REPORT ON")
    with Session(engine) as db:
        db.query(WhatsAppMessage).update({"sent_at": utcnow() - timedelta(days=3)})
        db.commit()
    reports()
    assert "no template is set" in caplog.text
    assert PHONE[1:] not in caplog.text and "DELETE DATA" not in caplog.text
