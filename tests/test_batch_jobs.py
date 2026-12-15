"""M3: batch jobs run one small task per item, so one failure affects one item."""

import uuid
from datetime import datetime, timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.orm import Session

from app.models.farmer import Farmer
from app.models.field import Field
from app.services import satellite
from app.tasks import report_tasks, satellite_tasks
from app.tasks.celery_app import celery_app
from fakes import FakeQueue

# Hot and dry: estimate_ndvi lowers a score of 0.65 to 0.58.
HOT = {"temperature_c": 39, "humidity_pct": 25, "precipitation_mm": 0}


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
    return FakeQueue().replace(
        monkeypatch,
        satellite_tasks.update_field_health,
        satellite_tasks.check_ndvi_alert,
        report_tasks.send_farmer_report,
    )


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(report_tasks, "redis_client", fake)
    return fake


@pytest.fixture
def reports(monkeypatch):
    """Captures outgoing reports as (phone, text)."""
    sent = []
    monkeypatch.setattr(
        report_tasks, "_send_whatsapp", lambda phone, text: sent.append((phone, text))
    )
    return sent


@pytest.fixture
def add_farmer(engine):
    """Add a farmer with one field. Returns the field ID."""

    def _add(phone, is_active=True, **field):
        values = {
            "name": "Main Field",
            "crop_type": "wheat",
            "latitude": 31.5,
            "longitude": 74.3,
            "ndvi_score": 0.65,
            **field,
        }
        with Session(engine) as db:
            db.add(Farmer(phone_number=phone, name="Test Farmer", is_active=is_active))
            db.flush()
            row = Field(farmer_phone=phone, **values)
            db.add(row)
            db.commit()
            return str(row.id)

    return _add


@pytest.fixture
def score(engine):
    def _score(field_id):
        with Session(engine) as db:
            return db.get(Field, uuid.UUID(field_id)).ndvi_score

    return _score


def use_weather(monkeypatch, fetch):
    calls = []

    def fake(latitude, longitude):
        calls.append(latitude)
        return fetch(latitude)

    monkeypatch.setattr(satellite, "get_weather_for_field", fake)
    return calls


def update_all_fields():
    satellite_tasks.update_field_health_snapshots.apply()


def report_to_all():
    report_tasks.generate_weekly_farmer_reports.apply()


# ── Field update ──────────────────────────────────────────────

def test_nightly_job_only_queues_active_fields_with_coordinates(
    queue, add_farmer, monkeypatch
):
    calls = use_weather(monkeypatch, lambda latitude: HOT)
    good = add_farmer("+921")
    add_farmer("+922", latitude=None)
    with_inactive_field = add_farmer("+923", **{"name": "Old"})
    with Session(satellite_tasks.sync_engine) as db:
        db.get(Field, uuid.UUID(with_inactive_field)).is_active = False
        db.commit()

    update_all_fields()

    assert [args for _, args, _ in queue.jobs] == [(good,)]
    assert calls == []  # no network calls in the scheduled job itself


def test_one_failing_field_does_not_affect_the_others(
    queue, add_farmer, score, monkeypatch
):
    calls = use_weather(monkeypatch, lambda latitude: {} if latitude == 2 else HOT)
    fields = [add_farmer(f"+92{n}", latitude=n) for n in (1, 2, 3)]

    update_all_fields()
    queue.work()

    assert [score(field) for field in fields] == [0.58, 0.65, 0.58]
    assert (calls.count(1), calls.count(2), calls.count(3)) == (1, 4, 1)


def test_field_recovers_when_weather_comes_back(queue, add_farmer, score, monkeypatch):
    answers = [{}, HOT]
    use_weather(monkeypatch, lambda latitude: answers.pop(0))
    field = add_farmer("+921")

    update_all_fields()
    queue.work()
    assert score(field) == 0.58


def test_running_the_update_twice_changes_the_score_once(
    queue, add_farmer, score, monkeypatch
):
    use_weather(monkeypatch, lambda latitude: HOT)
    field = add_farmer("+921")

    update_all_fields()
    update_all_fields()
    queue.work()
    assert score(field) == 0.58


def test_field_is_updated_again_the_next_night(queue, add_farmer, score, monkeypatch):
    use_weather(monkeypatch, lambda latitude: HOT)
    field = add_farmer(
        "+921", ndvi_updated_at=datetime.utcnow() - timedelta(hours=24)
    )
    update_all_fields()
    queue.work()
    assert score(field) == 0.58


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


def test_report_does_not_show_the_estimated_health_score(queue, add_farmer, reports):
    add_farmer("+921", name="North Field", ndvi_score=0.2)
    report_to_all()
    queue.work()

    text = reports[0][1]
    assert "North Field (wheat)" in text
    for claim in ("NDVI", "0.2", "Poor", "immediate attention", "خراب"):
        assert claim not in text


# ── Routing ───────────────────────────────────────────────────

@pytest.mark.parametrize(
    "name",
    [
        "app.tasks.satellite_tasks.update_field_health",
        "app.tasks.report_tasks.send_farmer_report",
    ],
)
def test_new_tasks_go_to_a_queue_the_worker_listens_to(name):
    queue = celery_app.amqp.router.route({}, name)["queue"].name
    assert queue in ("advisory", "default")  # the -Q list in docker-compose.yml
