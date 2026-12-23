"""Phase 3: every WhatsApp message ends in one reply or a recorded failure, in order.

Covers M6 (all messages, unsupported types), M10 (one farmer at a time, in
order), M11 (processing_started_at), the cleanup apology and M5 (send results).
"""

import time
from datetime import UTC, datetime, timedelta

import pytest
from langchain_core.exceptions import ModelAPIError, ModelAuthenticationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services import locks
from app.services.agent import runner
from app.services.whatsapp import SendResult
from app.tasks import advisory_tasks
from fakes import FakeQueue, post_signed

PHONE = "+923001234567"
OTHER = "+923331112222"
T0 = int(time.time()) - 60
UNSUPPORTED = ["audio", "video", "document", "sticker", "contacts", "unsupported"]


# ── Payloads ──────────────────────────────────────────────────

def msg(text="hello", id="wamid.1", phone=PHONE, ts=T0, **content):
    content = content or {"type": "text", "text": {"body": text}}
    return {"from": phone.lstrip("+"), "id": id, "timestamp": str(ts), **content}


def payload(*entries):
    """Each entry is a list of changes; each change is a list of messages."""
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "1",
                "changes": [
                    {"field": "messages", "value": {"messages": change}}
                    for change in changes
                ],
            }
            for changes in entries
        ],
    }


def one(*messages):
    return payload([list(messages)])


def statuses(*items):
    change = {"field": "messages", "value": {"statuses": list(items)}}
    return {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [change]}]}


# ── Fixtures ──────────────────────────────────────────────────

class Clock:
    def __init__(self):
        self.now = datetime.now(UTC)

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(advisory_tasks, "_now", lambda: c.now)
    return c


@pytest.fixture
def queue(monkeypatch):
    return FakeQueue().replace(monkeypatch, advisory_tasks.process_farmer_messages)


class Agent:
    """Replaces the agent. Raises the queued failures first, then answers."""

    def __init__(self):
        self.calls = []
        self.failures = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.failures:
            raise self.failures.pop(0)
        return f"answer to {kwargs.get('text')}"


@pytest.fixture
def agent(monkeypatch):
    fake = Agent()
    monkeypatch.setattr(runner, "run_agent_turn", fake)
    return fake


class Outbox:
    """Replaces the WhatsApp send helper. Plays back scripted results."""

    def __init__(self):
        self.tries = []
        self.sent = []
        self.results = []

    def __call__(self, phone, text):
        self.tries.append((phone, text))
        if self.results:
            result = self.results.pop(0)
        else:
            result = SendResult(ok=True, message_id=f"wamid.out{len(self.tries)}")
        if result.ok:
            self.sent.append((phone, text))
        return result


@pytest.fixture
def outbox(monkeypatch):
    fake = Outbox()
    monkeypatch.setattr(advisory_tasks, "send_whatsapp_sync", fake)
    return fake


@pytest.fixture
def farmer(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.commit()


@pytest.fixture
def messages(engine):
    def _messages():
        with Session(engine) as db:
            return db.execute(
                select(WhatsAppMessage).order_by(WhatsAppMessage.id)
            ).scalars().all()

    return _messages


@pytest.fixture
def advisories(engine):
    def _advisories():
        with Session(engine) as db:
            return db.execute(select(AdvisoryRequest)).scalars().all()

    return _advisories


@pytest.fixture
def add_message(engine):
    """Insert a message row directly, as if it had arrived earlier."""

    def _add(status=MessageStatus.queued, age=timedelta(0), started=None, **values):
        when = datetime.now(UTC) - age
        with Session(engine) as db:
            row = WhatsAppMessage(
                message_id=values.pop("message_id", f"wamid.{time.time_ns()}"),
                phone=values.pop("phone", PHONE),
                kind=values.pop("kind", "text"),
                text=values.pop("text", "question"),
                sent_at=when,
                status=status,
                processing_started_at=(
                    datetime.now(UTC) - started if started is not None else None
                ),
                created_at=when,
                updated_at=when,
                **values,
            )
            db.add(row)
            db.commit()
            return row.id

    return _add


def answers(phone=PHONE):
    return lambda outbox: [text for to, text in outbox.sent if to == phone]


def run(phone=PHONE):
    return advisory_tasks.process_farmer_messages.apply(args=[phone]).get()


def cleanup():
    return advisory_tasks.cleanup_stuck_advisories.apply().get()


# ── M6: every message in a webhook ────────────────────────────

def test_every_message_in_a_payload_is_answered(
    client, queue, agent, outbox, clock, messages
):
    body = payload(
        [[msg("1", "wamid.1"), msg("2", "wamid.2", ts=T0 + 1)], [msg("3", "wamid.3", ts=T0 + 2)]],
        [[msg("other", "wamid.4", phone=OTHER)]],
    )
    assert post_signed(client, body).status_code == 200
    assert len(messages()) == 4

    queue.work_all(clock)
    assert answers()(outbox) == ["answer to 1", "answer to 2", "answer to 3"]
    assert answers(OTHER)(outbox) == ["answer to other"]
    assert {row.status for row in messages()} == {MessageStatus.answered}


def test_a_message_that_cannot_be_saved_is_retried_alone(
    client, queue, agent, outbox, clock, messages, monkeypatch
):
    from app.api.routes import webhooks

    real_store = webhooks._store_message
    failed = []

    async def flaky_store(message, db):
        if message["message_id"] == "wamid.2" and not failed:
            failed.append(1)
            raise RuntimeError("database blip")
        return await real_store(message, db)

    monkeypatch.setattr(webhooks, "_store_message", flaky_store)
    body = one(msg("1", "wamid.1"), msg("2", "wamid.2", ts=T0 + 1), msg("3", "wamid.3", ts=T0 + 2))

    assert post_signed(client, body).status_code == 503
    assert [row.message_id for row in messages()] == ["wamid.1", "wamid.3"]

    assert post_signed(client, body).status_code == 200  # Meta resends it all
    queue.work_all(clock)
    assert sorted(answers()(outbox)) == ["answer to 1", "answer to 2", "answer to 3"]
    assert len(agent.calls) == 3


def test_queue_failure_keeps_the_messages_and_the_resend_answers_once(
    client, queue, agent, outbox, clock, messages
):
    body = one(msg("1", "wamid.1"), msg("2", "wamid.2", ts=T0 + 1))
    queue.broken = True
    assert post_signed(client, body).status_code == 503
    assert [row.status for row in messages()] == [MessageStatus.queued] * 2

    queue.broken = False
    assert post_signed(client, body).status_code == 200
    queue.work_all(clock)
    assert post_signed(client, body).status_code == 200  # a late duplicate
    queue.work_all(clock)

    assert answers()(outbox) == ["answer to 1", "answer to 2"]
    assert len(agent.calls) == 2


def test_duplicate_delivery_is_saved_and_answered_once(
    client, queue, agent, outbox, clock, messages
):
    for _ in range(3):
        assert post_signed(client, one(msg())).status_code == 200
    queue.work_all(clock)
    assert len(messages()) == 1
    assert outbox.sent == [(PHONE, "answer to hello")]


@pytest.mark.parametrize("kind", UNSUPPORTED)
def test_unsupported_message_gets_the_notice_without_the_agent(
    client, queue, agent, outbox, clock, messages, kind
):
    post_signed(client, one(msg(type=kind, **{kind: {"id": "media-1"}})))
    queue.work_all(clock)

    assert agent.calls == []
    assert outbox.sent == [(PHONE, advisory_tasks.UNSUPPORTED_REPLY)]
    [row] = messages()
    assert (row.status, row.reply_kind) == (MessageStatus.answered, "notice")


def test_location_without_coordinates_gets_the_notice(
    client, queue, agent, outbox, clock
):
    post_signed(client, one(msg(type="location", location={"name": "farm"})))
    queue.work_all(clock)
    assert agent.calls == []
    assert outbox.sent == [(PHONE, advisory_tasks.UNSUPPORTED_REPLY)]


def test_notice_keeps_its_place_in_the_conversation(
    client, queue, agent, outbox, clock
):
    post_signed(
        client,
        one(
            msg("1", "wamid.1"),
            msg(id="wamid.2", ts=T0 + 1, type="audio", audio={"id": "a"}),
            msg("3", "wamid.3", ts=T0 + 2),
        ),
    )
    queue.work_all(clock)
    assert answers()(outbox) == [
        "answer to 1",
        advisory_tasks.UNSUPPORTED_REPLY,
        "answer to 3",
    ]


@pytest.mark.parametrize(
    "content",
    [
        {"type": "reaction", "reaction": {"message_id": "wamid.0", "emoji": "👍"}},
        {"type": "system", "system": {"body": "changed number"}},
    ],
)
def test_reactions_and_system_messages_are_recorded_without_a_reply(
    client, queue, outbox, messages, content
):
    assert post_signed(client, one(msg(**content))).status_code == 200
    assert queue.jobs == []
    assert outbox.tries == []
    assert [row.status for row in messages()] == [MessageStatus.ignored]


def test_receipts_get_no_reply_and_no_row(client, queue, outbox, messages):
    body = statuses(
        {"id": "wamid.out1", "status": "delivered", "recipient_id": PHONE[1:]},
        {"id": "wamid.out1", "status": "read", "recipient_id": PHONE[1:]},
    )
    assert post_signed(client, body).status_code == 200
    assert queue.jobs == []
    assert outbox.tries == []
    assert messages() == []


def test_a_later_delivery_failure_is_recorded_on_the_message(
    client, queue, agent, outbox, clock, messages, caplog
):
    post_signed(client, one(msg()))
    queue.work_all(clock)
    [row] = messages()
    assert row.status == MessageStatus.answered

    failure = {
        "id": row.reply_wamid,
        "status": "failed",
        "recipient_id": PHONE[1:],
        "errors": [{"code": 131047, "title": "Re-engagement message"}],
    }
    assert post_signed(client, statuses(failure)).status_code == 200

    [row] = messages()
    assert row.status == MessageStatus.failed
    assert "131047" in row.error
    assert "131047" in caplog.text
    assert outbox.tries == [(PHONE, "answer to hello")]


# ── M10: one farmer at a time, in order ───────────────────────

def test_messages_are_answered_in_the_order_they_were_written(
    client, queue, agent, outbox, clock
):
    # Meta delivers the second message first, before any worker runs.
    post_signed(client, one(msg("2", "wamid.2", ts=T0 + 5)))
    post_signed(client, one(msg("1", "wamid.1", ts=T0)))
    queue.work_all(clock)
    assert answers()(outbox) == ["answer to 1", "answer to 2"]


def test_a_busy_farmer_is_left_to_the_worker_holding_the_lock(
    client, queue, agent, outbox, clock
):
    post_signed(client, one(msg()))
    key = advisory_tasks.lock_key(PHONE)
    token = locks.acquire(advisory_tasks.redis_client, key, 1000)
    queue.jobs.clear()

    assert run()["status"] == "busy"
    assert agent.calls == []
    assert advisory_tasks.redis_client.get(key) == token

    locks.release(advisory_tasks.redis_client, key, token)
    run()
    assert outbox.sent == [(PHONE, "answer to hello")]


@pytest.mark.parametrize("registered", [True, False])
def test_a_later_message_waits_for_an_earlier_retry(
    request, client, queue, agent, outbox, clock, messages, advisories, registered
):
    if registered:
        request.getfixturevalue("farmer")
    agent.failures = [ModelAPIError("503")]
    post_signed(client, one(msg("1", "wamid.1"), msg("2", "wamid.2", ts=T0 + 1)))

    queue.work()  # first attempt fails and schedules a retry in 30 s
    assert [countdown for *_, countdown in queue.jobs] == [30]
    run()         # another wake-up before the retry time answers nothing
    assert outbox.tries == []

    queue.work_all(clock)
    assert answers()(outbox) == ["answer to 1", "answer to 2"]
    assert len(agent.calls) == 3
    assert {row.status for row in messages()} == {MessageStatus.answered}
    if registered:
        assert sorted(a.response_text for a in advisories()) == ["answer to 1", "answer to 2"]
        assert {a.status for a in advisories()} == {AdvisoryStatus.completed}
    else:
        assert advisories() == []


def test_one_farmer_waiting_does_not_block_another(
    client, queue, agent, outbox, clock
):
    agent.failures = [ModelAPIError("503")]
    post_signed(client, one(msg("mine", "wamid.1"), msg("theirs", "wamid.2", phone=OTHER)))
    queue.work()
    assert outbox.sent == [(OTHER, "answer to theirs")]


def test_the_lock_is_released_by_its_owner_only():
    from fakes import FakeRedis

    client = FakeRedis()
    token = locks.acquire(client, "k", 5000)
    assert token and locks.acquire(client, "k", 5000) is None
    assert locks.release(client, "k", "someone-else") is False
    assert client.get("k") == token
    assert locks.release(client, "k", token) is True
    assert client.get("k") is None


def test_the_lock_outlives_the_hard_time_limit_but_still_expires(
    client, queue, agent, outbox, clock, monkeypatch
):
    from app.tasks.celery_app import celery_app

    assert advisory_tasks.LOCK_TTL > celery_app.conf.task_time_limit
    assert advisory_tasks.LOCK_TTL <= 5 * 60

    seen = []
    real_acquire = locks.acquire

    def spy(client, key, ttl_ms):
        seen.append(ttl_ms)
        return real_acquire(client, key, ttl_ms)

    monkeypatch.setattr(locks, "acquire", spy)
    post_signed(client, one(msg()))
    queue.work_all(clock)
    assert seen and set(seen) == {advisory_tasks.LOCK_TTL * 1000}


def test_the_lock_is_released_when_the_agent_crashes(
    client, queue, agent, outbox, clock
):
    agent.failures = [ModelAPIError("503")]
    post_signed(client, one(msg()))
    queue.work()
    assert advisory_tasks.redis_client.get(advisory_tasks.lock_key(PHONE)) is None


# ── Failures and the apology ──────────────────────────────────

def test_exhausted_agent_retries_send_one_apology(
    client, queue, agent, outbox, clock, messages
):
    agent.failures = [ModelAPIError("503") for _ in range(4)]
    post_signed(client, one(msg()))
    queue.work_all(clock)

    assert len(agent.calls) == 4
    assert outbox.sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]
    [row] = messages()
    assert (row.status, row.reply_kind) == (MessageStatus.failed, "apology")
    assert "503" in row.error


def test_permanent_agent_error_sends_the_apology_at_once(
    client, queue, agent, outbox, clock, messages
):
    agent.failures = [ModelAuthenticationError("bad key")]
    post_signed(client, one(msg()))
    queue.work_all(clock)
    assert len(agent.calls) == 1
    assert outbox.sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]


# ── M5: send results ──────────────────────────────────────────

def test_temporary_send_error_resends_without_running_the_agent_again(
    client, queue, agent, outbox, clock, messages
):
    outbox.results = [SendResult(ok=False, temporary=True, error="HTTP 503")]
    post_signed(client, one(msg()))
    queue.work_all(clock)

    assert len(agent.calls) == 1
    assert outbox.tries == [(PHONE, "answer to hello")] * 2
    [row] = messages()
    assert row.status == MessageStatus.answered
    assert row.reply_wamid == "wamid.out2"


def test_permanent_send_error_is_recorded_and_not_retried(
    client, queue, agent, outbox, clock, messages
):
    outbox.results = [SendResult(ok=False, temporary=False, error="131047 outside window")]
    post_signed(client, one(msg("1", "wamid.1"), msg("2", "wamid.2", ts=T0 + 1)))
    queue.work_all(clock)

    first, second = messages()
    assert first.status == MessageStatus.failed
    assert "131047" in first.error
    assert second.status == MessageStatus.answered  # the queue moves on
    assert len(outbox.tries) == 2


def test_send_retries_run_out_and_are_recorded(
    client, queue, agent, outbox, clock, messages
):
    outbox.results = [SendResult(ok=False, temporary=True, error="timeout")] * 10
    post_signed(client, one(msg()))
    queue.work_all(clock)

    assert len(agent.calls) == 1
    assert len(outbox.tries) == advisory_tasks.MAX_SEND_ATTEMPTS
    [row] = messages()
    assert row.status == MessageStatus.failed
    assert "timeout" in row.error


# ── Cleanup: M11 and the apology ──────────────────────────────

@pytest.mark.parametrize("registered", [True, False])
def test_stuck_message_gets_one_apology(
    request, queue, outbox, clock, messages, add_message, engine, registered
):
    if registered:
        request.getfixturevalue("farmer")
    add_message(
        MessageStatus.processing, age=timedelta(minutes=7), started=timedelta(minutes=6)
    )
    cleanup()
    queue.work_all(clock)
    cleanup()
    queue.work_all(clock)

    assert outbox.sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]
    [row] = messages()
    assert (row.status, row.reply_kind) == (MessageStatus.failed, "apology")


def test_message_still_inside_its_time_is_not_touched(
    queue, outbox, clock, messages, add_message
):
    # Old updated_at, but this attempt only started two minutes ago.
    add_message(
        MessageStatus.processing, age=timedelta(hours=1), started=timedelta(minutes=2)
    )
    cleanup()
    assert messages()[0].status == MessageStatus.processing
    assert queue.jobs == []


def test_day_old_message_gets_one_apology(
    queue, agent, outbox, clock, messages, add_message
):
    add_message(age=timedelta(hours=25))
    cleanup()
    queue.work_all(clock)
    cleanup()
    queue.work_all(clock)

    assert agent.calls == []
    assert outbox.sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]
    assert messages()[0].status == MessageStatus.failed


def test_forgotten_message_is_woken_and_answered_once(
    queue, agent, outbox, clock, messages, add_message
):
    add_message(age=timedelta(minutes=11))
    cleanup()
    cleanup()  # the first run touched the row, so this one leaves it alone
    assert len(queue.jobs) == 1

    queue.work_all(clock)
    assert outbox.sent == [(PHONE, "answer to question")]


def test_message_waiting_for_its_retry_is_not_woken_early(
    queue, agent, outbox, clock, messages, add_message
):
    add_message(
        age=timedelta(minutes=11),
        next_attempt_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    cleanup()
    assert queue.jobs == []
    run()
    assert outbox.tries == []


def test_a_stuck_message_does_not_get_a_second_worker(
    queue, agent, outbox, clock, add_message
):
    add_message(MessageStatus.processing, started=timedelta(seconds=30))
    run()
    assert agent.calls == []
    assert outbox.tries == []


# ── M11: web advisories ───────────────────────────────────────

@pytest.fixture
def add_web_row(engine, farmer):
    def _add(status, age, started=None, channel="web"):
        when = datetime.now(UTC) - age
        with Session(engine) as db:
            row = AdvisoryRequest(
                farmer_phone=PHONE,
                query_text="question",
                image_b64="cGhvdG8=",
                channel=channel,
                status=status,
                created_at=when,
                updated_at=when,
                processing_started_at=(
                    datetime.now(UTC) - started if started is not None else None
                ),
            )
            db.add(row)
            db.commit()
            return row.id

    return _add


def test_web_cleanup_uses_the_processing_start_time(add_web_row, advisories):
    add_web_row(AdvisoryStatus.processing, timedelta(hours=1), started=timedelta(minutes=2))
    cleanup()
    assert advisories()[0].status == AdvisoryStatus.processing


def test_web_row_processing_too_long_is_failed(add_web_row, advisories, outbox):
    add_web_row(AdvisoryStatus.processing, timedelta(hours=1), started=timedelta(minutes=6))
    cleanup()
    [row] = advisories()
    assert row.status == AdvisoryStatus.failed
    assert row.image_b64 is None
    assert outbox.tries == []


def test_claiming_a_web_row_records_when_it_started(add_web_row, engine):
    advisory_id = add_web_row(AdvisoryStatus.pending, timedelta(hours=1))
    assert advisory_tasks._claim_advisory(advisory_id) is not None
    with Session(engine) as db:
        started = db.get(AdvisoryRequest, advisory_id).processing_started_at
    assert started is not None
    assert datetime.now(UTC) - started < timedelta(minutes=1)


def test_whatsapp_advisories_are_left_to_the_message_queue(
    add_web_row, advisories, queue, monkeypatch
):
    queue.replace(monkeypatch, advisory_tasks.process_advisory_request)
    add_web_row(AdvisoryStatus.pending, timedelta(minutes=30), channel="whatsapp")
    add_web_row(
        AdvisoryStatus.processing, timedelta(minutes=30),
        started=timedelta(minutes=20), channel="whatsapp",
    )
    cleanup()
    assert queue.jobs == []
    assert sorted(a.status for a in advisories()) == sorted(
        [AdvisoryStatus.pending, AdvisoryStatus.processing]
    )
