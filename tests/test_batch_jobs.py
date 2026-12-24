"""M3: weekly reports run one small task per farmer, so one failure affects one farmer."""

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.orm import Session

from app.models.farmer import Farmer
from app.models.field import Field
from app.services import satellite
from app.tasks import report_tasks
from fakes import FakeQueue, wants_reports


class FakeRedis:
    def __init__(self):
        self.keys = set()

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True

    def delete(self, key):
        self.keys.discard(key)


@pytest.fixture
def queue(monkeypatch):
    return FakeQueue().replace(monkeypatch, report_tasks.send_farmer_report)


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(report_tasks, "redis_client", fake)
    return fake


@pytest.fixture
def reports(monkeypatch):
    """Captures outgoing reports as (phone, text)."""
    from app.services.whatsapp import SendResult

    sent = []

    def fake_send(phone, text):
        sent.append((phone, text))
        return SendResult(ok=True, message_id=f"wamid.r{len(sent)}")

    monkeypatch.setattr(report_tasks, "send_whatsapp_sync", fake_send)
    return sent


@pytest.fixture
def add_farmer(engine):
    """Add a farmer with one field."""

    def _add(phone, is_active=True, **field):
        values = {
            "name": "Main Field",
            "crop_type": "wheat",
            "latitude": 31.5,
            "longitude": 74.3,
            **field,
        }
        with Session(engine) as db:
            db.add(Farmer(phone_number=phone, name="Test Farmer", is_active=is_active))
            db.flush()
            db.add(Field(farmer_phone=phone, **values))
            wants_reports(db, phone)
            db.commit()

    return _add


def report_to_all():
    report_tasks.generate_weekly_farmer_reports.apply()


# ── Weather ───────────────────────────────────────────────────

def test_time_limit_is_not_mistaken_for_missing_weather(monkeypatch):
    def out_of_time(*args, **kwargs):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(satellite.openmeteo, "weather_api", out_of_time)
    with pytest.raises(SoftTimeLimitExceeded):
        satellite.get_weather_for_field(31.5, 74.3)


def test_other_weather_errors_still_return_no_data(monkeypatch):
    def fail(*args, **kwargs):
        raise ConnectionError("down")

    monkeypatch.setattr(satellite.openmeteo, "weather_api", fail)
    assert satellite.get_weather_for_field(31.5, 74.3) == {}


# ── Weekly reports ────────────────────────────────────────────

def test_each_active_farmer_gets_one_report(queue, add_farmer, reports):
    add_farmer("+921")
    add_farmer("+922", is_active=False)
    add_farmer("+923")

    report_to_all()
    report_to_all()
    queue.work()
    assert sorted(phone for phone, _ in reports) == ["+921", "+923"]


def test_one_failing_report_does_not_affect_the_others(
    queue, add_farmer, reports, monkeypatch
):
    real_build = report_tasks.build_farmer_report
    attempts = []

    def build(db, farmer):
        attempts.append(farmer.phone_number)
        if farmer.phone_number == "+922":
            raise RuntimeError("bad data")
        return real_build(db, farmer)

    monkeypatch.setattr(report_tasks, "build_farmer_report", build)
    for phone in ("+921", "+922", "+923"):
        add_farmer(phone)

    report_to_all()
    queue.work()

    assert sorted(phone for phone, _ in reports) == ["+921", "+923"]
    assert attempts.count("+922") == 4


def test_report_is_sent_when_a_retry_succeeds(queue, add_farmer, reports, monkeypatch):
    answers = [RuntimeError("database blip"), "report"]

    def build(db, farmer):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(report_tasks, "build_farmer_report", build)
    add_farmer("+921")
    report_to_all()
    queue.work()
    assert reports == [("+921", "report")]


def test_next_week_sends_a_new_report(add_farmer, reports, engine):
    add_farmer("+921")
    with Session(engine) as db:
        farmer_id = str(db.query(Farmer).one().id)
    for week in ("2026-W50", "2026-W50", "2026-W51"):
        report_tasks.send_farmer_report.apply(args=[farmer_id, week])
    assert len(reports) == 2


def test_greeting_does_not_assume_the_farmer_is_a_man(queue, add_farmer, reports):
    add_farmer("+921")
    report_to_all()
    queue.work()
    assert reports[0][1].splitlines()[0] == "السلام علیکم *Test Farmer*!"


def test_report_does_not_show_the_estimated_health_score(queue, add_farmer, reports):
    add_farmer("+921", name="North Field")
    report_to_all()
    queue.work()

    text = reports[0][1]
    assert "North Field (wheat)" in text
    for claim in ("NDVI", "0.2", "Poor", "immediate attention", "خراب"):
        assert claim not in text
