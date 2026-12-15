"""M2: a message must survive a queue failure, and must be answered only once."""

import time
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.api.routes import advisory as advisory_routes
from app.api.routes import detections, webhooks
from app.core.dependencies import get_db, get_redis
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.services import advisory_agent
from app.tasks import advisory_tasks

PHONE = "+923001234567"
PHOTO = "cGhvdG8="
DEDUPE_KEY = "whatsapp:processed:wamid.1"
DAY = 24 * 60 * 60


class FakeRedis:
    def __init__(self):
        self.ttls = {}
        self.counts = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.ttls:
            return None
        self.ttls[key] = ex
        return True

    async def expire(self, key, seconds):
        self.ttls[key] = seconds

    async def delete(self, key):
        self.ttls.pop(key, None)

    async def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


class FakeQueue:
    """Stands in for the Celery broker."""

    def __init__(self):
        self.broken = False
        self.jobs = []

    def delay_for(self, task):
        def delay(*args, **kwargs):
            if self.broken:
                raise ConnectionError("broker down")
            self.jobs.append((task, args, kwargs))

        return delay

    def work(self):
        """Run everything queued so far, as a worker would."""
        jobs, self.jobs = self.jobs, []
        for task, args, kwargs in jobs:
            task.apply(args=args, kwargs=kwargs)


@pytest.fixture
def queue(monkeypatch):
    fake = FakeQueue()
    for task in (
        advisory_tasks.process_advisory_request,
        advisory_tasks.process_whatsapp_message,
    ):
        monkeypatch.setattr(task, "delay", fake.delay_for(task))
    return fake


@pytest.fixture
def turns(monkeypatch):
    """Replaces the agent. Records each turn and always answers."""
    seen = []

    def fake_turn(**kwargs):
        seen.append(kwargs)
        return "answer"

    monkeypatch.setattr(advisory_agent, "run_agent_turn", fake_turn)
    return seen


@pytest.fixture
def redis():
    return FakeRedis()


@pytest.fixture
def client(engine, redis):
    async_engine = create_async_engine(
        str(engine.url).replace("sqlite:", "sqlite+aiosqlite:"), poolclass=NullPool
    )
    make_session = async_sessionmaker(async_engine, expire_on_commit=False)

    async def test_db():
        async with make_session() as session:
            yield session

    app = FastAPI()
    app.include_router(webhooks.router)
    app.include_router(advisory_routes.router, prefix="/advisory")
    app.include_router(detections.router, prefix="/detections")
    app.dependency_overrides[get_db] = test_db
    app.dependency_overrides[get_redis] = lambda: redis
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def farmer(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.commit()


@pytest.fixture
def rows(engine):
    def _rows():
        with Session(engine) as db:
            return db.execute(select(AdvisoryRequest)).scalars().all()

    return _rows


@pytest.fixture
def add_row(engine, farmer):
    def _add(status=AdvisoryStatus.pending, age=timedelta(0), **overrides):
        when = datetime.utcnow() - age
        with Session(engine) as db:
            row = AdvisoryRequest(
                farmer_phone=PHONE,
                query_text="question",
                image_b64=PHOTO,
                channel="whatsapp",
                status=status,
                **{"created_at": when, "updated_at": when, **overrides},
            )
            db.add(row)
            db.commit()
            return str(row.id)

    return _add


def send(client, **overrides):
    message = {"message_id": "wamid.1", "from": PHONE, "text": "hello", **overrides}
    return client.post("/webhook", json=message)


# ── Webhook ───────────────────────────────────────────────────

def test_registered_message_survives_queue_failure(
    client, queue, redis, farmer, rows, turns, sent
):
    queue.broken = True
    assert send(client, latitude=31.5, longitude=74.3).status_code == 503
    assert DEDUPE_KEY not in redis.ttls

    queue.broken = False
    assert send(client, latitude=31.5, longitude=74.3).status_code == 200
    queue.work()

    assert [row.status for row in rows()] == [AdvisoryStatus.completed]
    assert (turns[0]["latitude"], turns[0]["longitude"]) == (31.5, 74.3)
    assert sent == [(PHONE, "answer")]


def test_unregistered_message_survives_queue_failure(
    client, queue, redis, turns, sent
):
    queue.broken = True
    assert send(client).status_code == 503
    assert DEDUPE_KEY not in redis.ttls

    queue.broken = False
    assert send(client).status_code == 200
    queue.work()
    assert sent == [(PHONE, "answer")]


def test_duplicate_delivery_is_ignored(client, queue, redis, farmer, rows):
    send(client)
    response = send(client)

    assert response.json()["note"] == "already processed"
    assert len(queue.jobs) == 1
    assert len(rows()) == 1
    assert redis.ttls[DEDUPE_KEY] == DAY


def test_finished_message_is_ignored_even_without_redis_key(
    client, queue, redis, add_row
):
    add_row(status=AdvisoryStatus.completed, message_id="wamid.1")
    assert send(client).json()["note"] == "already processed"
    assert queue.jobs == []


def test_key_is_short_lived_until_the_message_is_queued(
    client, queue, redis, farmer, monkeypatch
):
    seen = []
    task = advisory_tasks.process_advisory_request
    monkeypatch.setattr(
        task, "delay", lambda *a, **k: seen.append(redis.ttls[DEDUPE_KEY])
    )
    send(client)
    assert seen == [60]
    assert redis.ttls[DEDUPE_KEY] == DAY


def test_redis_error_after_queueing_does_not_cause_a_resend(
    client, queue, redis, farmer, monkeypatch
):
    async def fail(*args):
        raise ConnectionError("redis down")

    monkeypatch.setattr(redis, "expire", fail)
    assert send(client).status_code == 200
    assert len(queue.jobs) == 1


# ── Cleanup job ───────────────────────────────────────────────

def cleanup():
    return advisory_tasks.cleanup_stuck_advisories.apply().get()


def test_old_pending_row_is_requeued_once_and_answered(
    queue, add_row, rows, turns, sent
):
    add_row(age=timedelta(minutes=11))
    cleanup()
    cleanup()  # the first run refreshed the row, so this one leaves it alone
    assert len(queue.jobs) == 1

    queue.work()
    assert rows()[0].status == AdvisoryStatus.completed
    assert sent == [(PHONE, "answer")]


def test_recent_pending_row_is_left_alone(queue, add_row, rows):
    add_row(age=timedelta(minutes=3))
    cleanup()
    assert queue.jobs == []
    assert rows()[0].status == AdvisoryStatus.pending


def test_day_old_pending_row_is_failed_silently(queue, add_row, rows, sent):
    add_row(age=timedelta(hours=25))
    cleanup()

    row = rows()[0]
    assert row.status == AdvisoryStatus.failed
    assert row.image_b64 is None
    assert queue.jobs == []
    assert sent == []


def test_pending_row_is_kept_when_requeue_fails(queue, add_row, rows):
    add_row(age=timedelta(minutes=11))
    queue.broken = True
    cleanup()
    assert rows()[0].status == AdvisoryStatus.pending

    queue.broken = False
    cleanup()
    assert len(queue.jobs) == 1


def test_stuck_processing_row_is_still_failed(queue, add_row, rows):
    add_row(status=AdvisoryStatus.processing, age=timedelta(minutes=6))
    cleanup()
    assert rows()[0].status == AdvisoryStatus.failed
    assert rows()[0].image_b64 is None


# ── One answer per request ────────────────────────────────────

def test_job_queued_twice_is_answered_once(queue, add_row, turns, sent):
    advisory_id = add_row()
    for _ in range(2):
        advisory_tasks.process_advisory_request.delay(advisory_id)
    queue.work()
    assert len(turns) == 1
    assert sent == [(PHONE, "answer")]


def test_second_worker_skips_a_row_being_processed(add_row, turns, rows):
    advisory_id = add_row(status=AdvisoryStatus.processing)
    advisory_tasks.process_advisory_request.apply(args=[advisory_id])
    assert turns == []
    assert rows()[0].status == AdvisoryStatus.processing


def test_row_can_be_claimed_only_once(add_row):
    advisory_id = uuid.UUID(add_row())
    assert advisory_tasks._claim_advisory(advisory_id) is True
    assert advisory_tasks._claim_advisory(advisory_id) is False


def test_redelivered_job_resumes_after_a_worker_crash(add_row, turns, rows):
    advisory_id = add_row(status=AdvisoryStatus.processing)
    task = advisory_tasks.process_advisory_request
    task.push_request(
        args=[advisory_id], retries=0, delivery_info={"redelivered": True}
    )
    try:
        task.run(advisory_id)
    finally:
        task.pop_request()
    assert len(turns) == 1
    assert rows()[0].status == AdvisoryStatus.completed


def test_retry_still_runs_when_row_could_not_be_reset(
    add_row, rows, sent, monkeypatch
):
    attempts = []

    def flaky_turn(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise TimeoutError("slow")
        return "answer"

    monkeypatch.setattr(advisory_agent, "run_agent_turn", flaky_turn)
    monkeypatch.setattr(advisory_tasks, "_set_pending_for_retry", lambda _id: False)
    advisory_tasks.process_advisory_request.apply(args=[add_row()])

    assert len(attempts) == 2
    assert rows()[0].status == AdvisoryStatus.completed
    assert sent == [(PHONE, "answer")]


# ── Web routes ────────────────────────────────────────────────

def ask(client):
    return client.post(
        "/advisory/", json={"farmer_phone": PHONE, "query_text": "question"}
    )


def scan(client):
    return client.post(
        "/detections/scan",
        data={"farmer_phone": PHONE},
        files={"image": ("leaf.jpg", b"x" * 2000, "image/jpeg")},
    )


@pytest.mark.parametrize("submit", [ask, scan])
def test_web_queue_failure_returns_503_and_fails_the_row(
    client, queue, farmer, rows, submit
):
    queue.broken = True
    response = submit(client)

    assert response.status_code == 503
    assert "try again" in response.json()["detail"]
    assert [row.status for row in rows()] == [AdvisoryStatus.failed]
    assert rows()[0].image_b64 is None


@pytest.mark.parametrize("submit", [ask, scan])
def test_web_request_is_queued(client, queue, farmer, rows, submit):
    response = submit(client)
    assert response.status_code in (200, 202)
    assert len(queue.jobs) == 1
    assert rows()[0].status == AdvisoryStatus.pending


# ── Real Celery client ────────────────────────────────────────

def test_queueing_fails_fast_when_the_broker_is_down():
    # conftest points Redis at a closed port, so this uses the real client.
    started = time.monotonic()
    with pytest.raises(Exception):
        advisory_tasks.process_advisory_request.delay(str(uuid.uuid4()))
    assert time.monotonic() - started < 15
