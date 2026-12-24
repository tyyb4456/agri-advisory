"""M2: a message must survive a queue failure, and must be answered only once.

Since Phase 3 the WhatsApp dedupe is the unique message_id in whatsapp_messages,
not a Redis key. More WhatsApp cases are in test_message_flow.py.
"""

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from kombu.exceptions import OperationalError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services.agent import runner
from app.tasks import advisory_tasks
from fakes import FakeQueue, farmer_headers, image_bytes, post_signed, whatsapp_payload

PHONE = "+923001234567"
PHOTO = "cGhvdG8="
LOCATION = {
    "type": "location",
    "location": {"latitude": 31.5, "longitude": 74.3},
}


@pytest.fixture
def queue(monkeypatch):
    return FakeQueue().replace(
        monkeypatch,
        advisory_tasks.process_advisory_request,
        advisory_tasks.process_farmer_messages,
    )


@pytest.fixture
def turns(monkeypatch):
    """Replaces the agent. Records each turn and always answers."""
    seen = []

    def fake_turn(**kwargs):
        seen.append(kwargs)
        return "answer"

    monkeypatch.setattr(runner, "run_agent_turn", fake_turn)
    return seen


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
        when = datetime.now(UTC) - age
        with Session(engine) as db:
            row = AdvisoryRequest(
                farmer_phone=PHONE,
                query_text="question",
                image_b64=PHOTO,
                channel="web",
                status=status,
                **{"created_at": when, "updated_at": when, **overrides},
            )
            db.add(row)
            db.commit()
            return str(row.id)

    return _add


def send(client, **content):
    return post_signed(client, whatsapp_payload(PHONE, **content))


# ── Webhook ───────────────────────────────────────────────────

@pytest.fixture
def messages(engine):
    def _messages():
        with Session(engine) as db:
            return db.execute(select(WhatsAppMessage)).scalars().all()

    return _messages


def test_registered_message_survives_queue_failure(
    client, queue, farmer, rows, messages, turns, sent
):
    queue.broken = True
    assert send(client, **LOCATION).status_code == 503
    assert [m.status for m in messages()] == [MessageStatus.queued]

    queue.broken = False
    assert send(client, **LOCATION).status_code == 200
    queue.work_all()

    assert [row.status for row in rows()] == [AdvisoryStatus.completed]
    assert (turns[0]["latitude"], turns[0]["longitude"]) == (31.5, 74.3)
    assert sent == [(PHONE, "answer")]


def test_unregistered_message_survives_queue_failure(
    client, queue, messages, turns, sent
):
    queue.broken = True
    assert send(client).status_code == 503

    queue.broken = False
    assert send(client).status_code == 200
    queue.work_all()
    assert sent == [(PHONE, "answer")]
    assert [m.status for m in messages()] == [MessageStatus.answered]


def test_duplicate_delivery_is_answered_once(client, queue, farmer, rows, messages, turns, sent):
    send(client)
    send(client)
    queue.work_all()

    assert len(messages()) == 1
    assert len(rows()) == 1
    assert len(turns) == 1
    assert sent == [(PHONE, "answer")]


def test_finished_message_is_ignored(client, queue, engine):
    with Session(engine) as db:
        db.add(WhatsAppMessage(
            message_id="wamid.1", phone=PHONE, kind="text", text="hi",
            sent_at=datetime.now(UTC), status=MessageStatus.answered,
        ))
        db.commit()
    assert send(client).status_code == 200
    assert queue.jobs == []


def test_webhook_does_not_need_redis(client, queue, redis, monkeypatch):
    async def fail(*args, **kwargs):
        raise ConnectionError("redis down")

    for name in ("get", "set", "expire", "delete"):
        monkeypatch.setattr(redis, name, fail)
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
    assert sent == []  # a web row: the page polls for the answer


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
    assert sent == []


def test_second_worker_skips_a_row_being_processed(add_row, turns, rows):
    advisory_id = add_row(status=AdvisoryStatus.processing)
    advisory_tasks.process_advisory_request.apply(args=[advisory_id])
    assert turns == []
    assert rows()[0].status == AdvisoryStatus.processing


def test_row_can_be_claimed_only_once(add_row):
    advisory_id = uuid.UUID(add_row())
    assert advisory_tasks._claim_advisory(advisory_id) is not None
    assert advisory_tasks._claim_advisory(advisory_id) is None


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

    monkeypatch.setattr(runner, "run_agent_turn", flaky_turn)
    monkeypatch.setattr(advisory_tasks, "_set_pending_for_retry", lambda _id: False)
    advisory_tasks.process_advisory_request.apply(args=[add_row()])

    assert len(attempts) == 2
    assert rows()[0].status == AdvisoryStatus.completed


# ── Web routes ────────────────────────────────────────────────

def ask(client, headers):
    return client.post(
        "/api/v1/portal/advisories", json={"query_text": "question"}, headers=headers
    )


def scan(client, headers):
    return client.post(
        "/api/v1/portal/scan",
        headers=headers,
        files={"image": ("leaf.jpg", image_bytes("JPEG"), "image/jpeg")},
    )


@pytest.mark.parametrize("submit", [ask, scan])
def test_web_queue_failure_returns_503_and_fails_the_row(
    client, engine, queue, farmer, rows, submit, portal_on
):
    queue.broken = True
    response = submit(client, farmer_headers(engine))

    assert response.status_code == 503
    assert "try again" in response.json()["detail"]
    assert [row.status for row in rows()] == [AdvisoryStatus.failed]
    assert rows()[0].image_b64 is None


@pytest.mark.parametrize("submit", [ask, scan])
def test_web_request_is_queued(client, engine, queue, farmer, rows, submit, portal_on):
    response = submit(client, farmer_headers(engine))
    assert response.status_code == 202
    assert len(queue.jobs) == 1
    assert rows()[0].status == AdvisoryStatus.pending


# ── Real Celery client ────────────────────────────────────────

def test_queueing_fails_fast_when_the_broker_is_down():
    # conftest points Redis at a closed port, so this uses the real client.
    started = time.monotonic()
    with pytest.raises(OperationalError):
        advisory_tasks.process_advisory_request.delay(str(uuid.uuid4()))
    assert time.monotonic() - started < 15
