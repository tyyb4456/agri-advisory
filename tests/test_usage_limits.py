"""M8: messages per phone and Gemini calls per day, on WhatsApp and on the web.

The rule from phase 3 stays: every message ends in one reply or a recorded failure.
"""

import base64
import re
from datetime import UTC, datetime, timedelta

import pytest
from langchain_core.exceptions import ModelAPIError
from langchain_core.messages import AIMessage
from redis.exceptions import ConnectionError as RedisDown
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services.agent import llm as agent_llm, memory, runner
from app.tasks import advisory_tasks
from fakes import FakeQueue, farmer_headers, image_bytes
from test_advisory_failures import FakeLLM

PHONE = "+923001234567"
OTHER = "+923331112222"
NOON = datetime(2026, 12, 23, 7, 0, tzinfo=UTC)   # 12:00 in Pakistan


class Clock:
    now = NOON

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(advisory_tasks, "_now", lambda: c.now)
    return c


@pytest.fixture
def queue(monkeypatch):
    return FakeQueue().replace(
        monkeypatch,
        advisory_tasks.process_farmer_messages,
        advisory_tasks.process_advisory_request,
    )


@pytest.fixture
def agent(monkeypatch):
    class Agent:
        calls, failures = [], []

        def __call__(self, **kwargs):
            self.calls.append(kwargs)
            if self.failures:
                raise self.failures.pop(0)
            return "answer"

    fake = Agent()
    fake.calls, fake.failures = [], []
    monkeypatch.setattr(runner, "run_agent_turn", fake)
    return fake


@pytest.fixture
def limits(monkeypatch):
    def _limits(hourly=20, farmer=100, total=1000):
        monkeypatch.setattr(settings, "PHONE_MESSAGES_PER_HOUR", hourly)
        monkeypatch.setattr(settings, "GEMINI_DAILY_CALLS_PER_FARMER", farmer)
        monkeypatch.setattr(settings, "GEMINI_DAILY_CALLS_TOTAL", total)

    return _limits


@pytest.fixture
def write(engine, clock, queue):
    """The farmer sends messages, and the workers handle everything."""
    numbers = iter(range(1, 1000))

    def _write(*kinds, phone=PHONE):
        with Session(engine) as db:
            for kind in kinds:
                n = next(numbers)
                db.add(WhatsAppMessage(
                    message_id=f"wamid.{n}", phone=phone, kind=kind, text="hello",
                    sent_at=clock.now + timedelta(milliseconds=n),
                    created_at=clock.now, updated_at=clock.now,
                ))
            db.commit()
        advisory_tasks.process_farmer_messages.delay(phone)
        queue.work_all(clock)

    return _write


@pytest.fixture
def rows(engine):
    def _rows():
        with Session(engine) as db:
            return db.execute(select(WhatsAppMessage).order_by(WhatsAppMessage.id)).scalars().all()

    return _rows


@pytest.fixture
def farmer(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.commit()


def notice(name):
    from app.services.usage import NOTICES, Limit

    return NOTICES[Limit[name]]


def spend(redis, calls, phone=PHONE, channel="whatsapp", now=NOON):
    from app.services import usage

    for _ in range(calls):
        usage.record_call(redis, phone, channel, now)


# ── Messages per hour ─────────────────────────────────────────

def test_over_the_hourly_limit_one_notice_then_silence(limits, write, agent, sent, rows):
    limits(hourly=2)
    write(*["text"] * 5)

    assert len(agent.calls) == 2
    assert [text for _, text in sent] == ["answer", "answer", notice("hourly")]
    assert [row.status.value for row in rows()] == ["answered"] * 3 + ["failed"] * 2
    assert rows()[2].reply_kind == "notice"
    assert all("hourly limit" in row.error and row.reply_text is None for row in rows()[3:])


def test_voice_notes_count_too(limits, write, agent, sent):
    limits(hourly=2)
    write(*["unsupported"] * 4)
    assert [text for _, text in sent] == [advisory_tasks.UNSUPPORTED_REPLY] * 2 + [notice("hourly")]


def test_the_next_hour_starts_fresh(limits, write, agent, sent, worker_redis):
    limits(hourly=1)
    write("text", "text", "text")
    counter = f"limit:messages:whatsapp:{PHONE}"
    assert 0 < worker_redis.expiry_ms[counter] <= 3_600_000
    for key in [k for k in worker_redis.values if k.startswith("limit:")]:
        assert worker_redis.expiry_ms[key] <= 3_600_000
        worker_redis.delete(key)                # the hour is over
    write("text")
    assert [text for _, text in sent] == ["answer", notice("hourly"), "answer"]


def test_one_farmer_does_not_use_up_another_farmers_limit(limits, write, agent, sent):
    limits(hourly=1)
    write("text", "text")
    write("text", phone=OTHER)
    assert sent[-1] == (OTHER, "answer")


def test_a_retry_is_not_counted_as_another_message(limits, write, agent, sent, worker_redis):
    limits(hourly=2)
    agent.failures = [ModelAPIError("busy"), ModelAPIError("busy")]
    write("text", "text")
    assert [text for _, text in sent] == ["answer", "answer"]
    assert worker_redis.get(f"limit:messages:whatsapp:{PHONE}") == "2"


@pytest.mark.parametrize("caps, name", [({"hourly": 0}, "hourly"), ({"total": 0}, "total_day")])
def test_a_lost_redis_answer_does_not_lose_the_notice(
    limits, write, agent, sent, worker_redis, monkeypatch, caps, name
):
    """Redis stored who gets the notice, but the connection broke before it said so."""
    limits(**caps)
    real, failures = worker_redis.set, [1]

    def flaky(key, *args, **kwargs):
        result = real(key, *args, **kwargs)
        if key.startswith("limit:notice") and failures:
            failures.pop()
            raise RedisDown("connection lost")
        return result

    monkeypatch.setattr(worker_redis, "set", flaky)
    write("text", "text")
    assert agent.calls == []
    assert [text for _, text in sent] == [notice(name)]


# ── Gemini calls per day ──────────────────────────────────────

@pytest.mark.parametrize("name, caps", [("farmer_day", {"farmer": 3}), ("total_day", {"total": 3})])
def test_a_daily_cap_gives_one_notice_then_silence(
    limits, write, agent, sent, rows, worker_redis, name, caps, clock
):
    limits(**caps)
    spend(worker_redis, 2)
    write("text")
    spend(worker_redis, 1)
    write("text", "text")
    assert [text for _, text in sent] == ["answer", notice(name)]
    assert rows()[-1].status == MessageStatus.failed and "daily" in rows()[-1].error

    clock.advance(12 * 3600 + 1)    # midnight in Pakistan
    write("text")
    assert sent[-1][1] == "answer"


def test_the_day_is_the_day_in_pakistan():
    from app.services import usage

    before = datetime(2026, 12, 23, 18, 59, tzinfo=UTC)
    after = datetime(2026, 12, 23, 19, 0, tzinfo=UTC)
    assert usage.total_key(before).endswith("2026-12-23")
    assert usage.total_key(after).endswith("2026-12-24")
    assert usage.seconds_left_today(before) == 60


def test_the_overall_cap_covers_every_farmer(limits, write, agent, sent, worker_redis):
    limits(total=2)
    spend(worker_redis, 2, phone=OTHER)
    write("text")
    assert [text for _, text in sent] == [notice("total_day")]
    assert agent.calls == []


def test_zero_stops_gemini(limits, write, agent, sent):
    limits(total=0)
    write("text")
    assert agent.calls == [] and sent == [(PHONE, notice("total_day"))]


def test_a_cap_reached_during_retries_closes_the_advisory(
    limits, write, sent, farmer, engine, worker_redis, monkeypatch
):
    limits(farmer=1)

    def busy(**kwargs):
        spend(worker_redis, 1)
        raise ModelAPIError("busy")

    monkeypatch.setattr(runner, "run_agent_turn", busy)
    write("text")
    assert [text for _, text in sent] == [notice("farmer_day")]
    with Session(engine) as db:
        assert db.scalar(select(AdvisoryRequest.status)) == AdvisoryStatus.failed


def test_voice_notes_need_no_gemini(limits, write, agent, sent):
    limits(total=0)
    write("unsupported")
    assert [text for _, text in sent] == [advisory_tasks.UNSUPPORTED_REPLY]


# ── What is counted ───────────────────────────────────────────

@pytest.fixture
def quiet_history(monkeypatch):
    monkeypatch.setattr(memory, "load_history", lambda phone: [])
    monkeypatch.setattr(memory, "save_history", lambda *exchange: None)


@pytest.mark.parametrize("channel", ["whatsapp", "web"])
def test_every_gemini_call_is_counted_including_the_photo(
    engine, quiet_history, worker_redis, gemini, channel
):
    from app.core.time import utcnow
    from app.services import usage

    weather = AIMessage(content="", tool_calls=[{"name": "get_weather", "args": {}, "id": "1"}])
    gemini.replies = [weather, "ok"]
    photo = base64.b64encode(image_bytes()).decode()
    assert runner.run_agent_turn(
        phone=PHONE, request_key="k", image_b64=photo, channel=channel
    ) == "ok"

    assert (len(gemini.photo_calls), len(gemini.agent_calls)) == (1, 2)
    assert worker_redis.get(usage.total_key(utcnow())) == "3"
    assert worker_redis.get(usage.farmer_key(channel, PHONE, utcnow())) == "3"


def test_failed_calls_are_counted(engine, quiet_history, worker_redis, monkeypatch):
    from app.core.time import utcnow
    from app.services import usage

    llm = FakeLLM(script=[ModelAPIError("busy")], calls=[])
    monkeypatch.setattr(agent_llm, "agent_model", lambda: llm)
    with pytest.raises(ModelAPIError):
        runner.run_agent_turn(phone=PHONE, request_key="k", text="hi")
    assert worker_redis.get(usage.total_key(utcnow())) == "1"


def test_gemini_is_not_called_when_calls_cannot_be_counted(
    engine, quiet_history, worker_redis, monkeypatch
):
    def down(*args):
        raise RedisDown("down")

    monkeypatch.setattr(worker_redis, "eval", down)
    llm = FakeLLM(script=[AIMessage(content="ok")], calls=[])
    monkeypatch.setattr(agent_llm, "agent_model", lambda: llm)
    with pytest.raises(RedisDown):
        runner.run_agent_turn(phone=PHONE, request_key="k", text="hi")
    assert llm.calls == []


def test_a_photo_is_not_analysed_when_calls_cannot_be_counted(
    engine, worker_redis, monkeypatch, gemini
):
    def down(*args):
        raise RedisDown("down")

    monkeypatch.setattr(worker_redis, "eval", down)
    photo = base64.b64encode(image_bytes()).decode()
    with pytest.raises(RedisDown):
        runner.run_agent_turn(phone=PHONE, request_key="k", image_b64=photo)
    assert gemini.photo_calls == gemini.agent_calls == []


def test_a_message_waits_while_redis_is_down(limits, write, agent, sent, worker_redis, monkeypatch):
    from app.core import counters

    real, failures = worker_redis.eval, [1]

    def flaky(script, *args):
        if script == counters.COUNT_SCRIPT and failures:
            failures.pop()
            raise RedisDown("down")
        return real(script, *args)

    monkeypatch.setattr(worker_redis, "eval", flaky)
    write("text")
    assert [text for _, text in sent] == ["answer"]


# ── Web ───────────────────────────────────────────────────────

def ask(client, engine):
    return client.post("/api/v1/portal/advisories", json={"query_text": "hello"},
                       headers=farmer_headers(engine, PHONE))


def scan(client, engine):
    return client.post("/api/v1/portal/scan", headers=farmer_headers(engine, PHONE),
                       files={"image": ("leaf.jpg", image_bytes(), "image/jpeg")})


def saved(engine):
    with Session(engine) as db:
        return len(db.execute(select(AdvisoryRequest.id)).all())


def test_web_questions_and_scans_share_the_phone_limit(
    client, engine, farmer, portal_on, queue, limits
):
    limits(hourly=2)
    assert ask(client, engine).status_code == 202
    assert scan(client, engine).status_code == 202
    for answer in (ask(client, engine), scan(client, engine)):
        assert answer.status_code == 429
        assert int(answer.headers["Retry-After"]) > 0
    assert saved(engine) == 2


@pytest.mark.parametrize("caps, code", [({"farmer": 0}, 429), ({"total": 0}, 503)])
def test_web_daily_caps_save_nothing(client, engine, farmer, portal_on, queue, limits, caps, code):
    limits(**caps)
    answer = ask(client, engine)
    assert answer.status_code == code
    assert int(answer.headers["Retry-After"]) > 0
    assert saved(engine) == 0


def test_using_the_portal_does_not_use_up_a_whatsapp_limit(
    client, engine, farmer, portal_on, queue, limits, write, agent, sent, worker_redis
):
    limits(hourly=1, farmer=1)
    ask(client, engine)
    queue.jobs.clear()
    spend(worker_redis, 5, channel="web")
    write("text")
    assert sent == [(PHONE, "answer")]


def test_a_queued_web_question_is_failed_when_the_cap_is_reached(
    client, engine, farmer, portal_on, queue, limits, agent
):
    assert scan(client, engine).status_code == 202
    limits(total=0)
    queue.work_all()
    assert agent.calls == []
    with Session(engine) as db:
        [row] = db.execute(select(AdvisoryRequest)).scalars().all()
        assert (row.status, row.image_b64, row.response_text) == (AdvisoryStatus.failed, None, None)


# ── The texts ─────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["hourly", "farmer_day", "total_day"])
def test_notices_are_bilingual_and_name_a_person_to_ask(name):
    text = notice(name)
    urdu, english = text.split("\n\n")
    assert re.search("[\u0600-\u06ff]", urdu) and not re.search("[A-Za-z]", urdu)
    assert "extension worker" in english
    assert "will not be answered" in english
    assert not re.search(r"\d", text)
