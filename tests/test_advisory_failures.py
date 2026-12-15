"""M1: an LLM failure must be retried and reported, never saved as an answer."""

import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from langchain_core.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelInvalidRequestError,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy.orm import Session

from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.services import advisory_agent
from app.tasks import advisory_tasks

PHONE = "+923001234567"
PHOTO = "cGhvdG8="


class FakeLLM(BaseChatModel):
    """Plays back a script: exceptions are raised, messages are returned."""

    script: list
    calls: list = []

    @property
    def _llm_type(self):
        return "fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls.append(messages)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return ChatResult(generations=[ChatGeneration(message=step)])


def photo_tool_call():
    return AIMessage(
        content="",
        tool_calls=[{"name": "analyze_crop_photo", "args": {}, "id": "call-1"}],
    )


@pytest.fixture
def history(monkeypatch):
    saved = []
    monkeypatch.setattr(advisory_agent, "load_history", lambda phone: [])
    monkeypatch.setattr(
        advisory_agent, "save_history", lambda *exchange: saved.append(exchange)
    )
    monkeypatch.setattr(
        advisory_agent, "_load_pending_location", lambda phone: (None, None)
    )
    return saved


@pytest.fixture
def use_llm(monkeypatch, history):
    def _use(*script):
        llm = FakeLLM(script=list(script), calls=[])
        monkeypatch.setattr(advisory_agent, "llm", llm)
        return llm

    return _use


@pytest.fixture
def make_advisory(engine):
    def _make(**overrides):
        values = {
            "farmer_phone": PHONE,
            "query_text": "What is wrong with my wheat?",
            "image_b64": PHOTO,
            "image_media_type": "image/jpeg",
            "channel": "whatsapp",
            "status": AdvisoryStatus.pending,
            **overrides,
        }
        with Session(engine) as db:
            db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
            db.flush()
            row = AdvisoryRequest(**values)
            db.add(row)
            db.commit()
            return str(row.id)

    return _make


@pytest.fixture
def load(engine):
    def _load(advisory_id):
        with Session(engine) as db:
            return db.get(AdvisoryRequest, uuid.UUID(advisory_id))

    return _load


@pytest.fixture
def retries(monkeypatch, load):
    """Records the delay and row state each time the advisory task retries."""
    task = advisory_tasks.process_advisory_request
    real_retry = task.retry
    seen = []

    def spy(*args, **kwargs):
        row = load(task.request.args[0])
        seen.append((kwargs["countdown"], row.status, row.image_b64))
        return real_retry(*args, **kwargs)

    monkeypatch.setattr(task, "retry", spy)
    return seen


def run(advisory_id):
    # apply() runs the task and its retries inline, without waiting.
    return advisory_tasks.process_advisory_request.apply(args=[advisory_id])


# ── Advisory task ─────────────────────────────────────────────

def test_success_is_saved_and_sent(use_llm, make_advisory, load, sent, history, retries):
    use_llm(AIMessage(content="Looks healthy."))
    advisory_id = make_advisory()

    run(advisory_id)

    row = load(advisory_id)
    assert row.status == AdvisoryStatus.completed
    assert row.response_text == "Looks healthy."
    assert row.image_b64 is None
    assert sent == [(PHONE, "Looks healthy.")]
    assert len(history) == 1
    assert retries == []


def test_temporary_error_retries_with_photo_then_succeeds(
    use_llm, make_advisory, load, sent, history, retries
):
    use_llm(ModelAPIError("503"), AIMessage(content="It is rust."))
    advisory_id = make_advisory()

    run(advisory_id)

    # Back to pending, so the stuck-job cleanup leaves the waiting row alone.
    assert retries == [(30, AdvisoryStatus.pending, PHOTO)]
    row = load(advisory_id)
    assert row.status == AdvisoryStatus.completed
    assert row.response_text == "It is rust."
    assert sent == [(PHONE, "It is rust.")]
    assert len(history) == 1


def test_exhausted_retries_fail_with_one_apology(
    use_llm, make_advisory, load, sent, history, retries
):
    llm = use_llm(*[ModelAPIError("503") for _ in range(4)])
    advisory_id = make_advisory()

    run(advisory_id)

    assert len(llm.calls) == 4
    assert retries == [
        (delay, AdvisoryStatus.pending, PHOTO) for delay in (30, 60, 120)
    ]
    row = load(advisory_id)
    assert row.status == AdvisoryStatus.failed
    assert row.response_text is None
    assert row.image_b64 is None
    assert sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]
    assert history == []


def test_permanent_error_fails_without_retrying(
    use_llm, make_advisory, load, sent, history, retries
):
    llm = use_llm(ModelAuthenticationError("bad key"))
    advisory_id = make_advisory()

    run(advisory_id)

    assert len(llm.calls) == 1
    assert retries == []
    assert load(advisory_id).status == AdvisoryStatus.failed
    assert sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]
    assert history == []


def test_web_failure_sends_no_whatsapp_message(use_llm, make_advisory, load, sent):
    use_llm(ModelAuthenticationError("bad key"))
    advisory_id = make_advisory(channel="web")

    run(advisory_id)

    assert load(advisory_id).status == AdvisoryStatus.failed
    assert sent == []


@pytest.mark.parametrize("status", [AdvisoryStatus.completed, AdvisoryStatus.failed])
def test_finished_advisory_is_not_processed_again(use_llm, make_advisory, sent, status):
    llm = use_llm()
    run(make_advisory(status=status))

    assert llm.calls == []
    assert sent == []


def test_returning_to_pending_protects_row_from_cleanup(engine, make_advisory, load):
    old = datetime.utcnow() - timedelta(minutes=10)
    advisory_id = make_advisory(status=AdvisoryStatus.processing, updated_at=old)

    advisory_tasks._set_pending_for_retry(advisory_id)
    advisory_tasks.cleanup_stuck_advisories.apply()

    row = load(advisory_id)
    assert row.status == AdvisoryStatus.pending
    assert row.image_b64 == PHOTO
    assert row.updated_at > old


# ── Agent turn ────────────────────────────────────────────────

def test_empty_reply_is_an_error(engine, use_llm, history):
    use_llm(AIMessage(content=""))
    with pytest.raises(advisory_agent.EmptyAgentReply):
        advisory_agent.run_agent_turn(PHONE, text="hello")
    assert history == []


def test_vision_outage_propagates_out_of_the_agent(engine, use_llm, history):
    use_llm(photo_tool_call(), ModelAPIError("503"))
    with pytest.raises(ModelAPIError):
        advisory_agent.run_agent_turn(PHONE, image_b64=PHOTO)
    assert history == []


def test_unreadable_photo_asks_farmer_to_resend(engine, use_llm):
    llm = use_llm(
        photo_tool_call(),
        ModelInvalidRequestError("bad image"),
        AIMessage(content="Please resend the photo."),
    )
    reply = advisory_agent.run_agent_turn(PHONE, image_b64=PHOTO)

    assert reply == "Please resend the photo."
    assert "resend" in llm.calls[-1][-1].content


def _http_error(status):
    request = httpx.Request("GET", "https://graph.facebook.com/v25.0/123")
    return httpx.HTTPStatusError(
        str(status), request=request, response=httpx.Response(status, request=request)
    )


@pytest.mark.parametrize(
    "error", [_http_error(503), _http_error(429), httpx.ConnectTimeout("slow")]
)
def test_temporary_download_failure_propagates(engine, use_llm, monkeypatch, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(advisory_agent, "_fetch_image_bytes", fail)
    use_llm(photo_tool_call())
    with pytest.raises(type(error)):
        advisory_agent.run_agent_turn(PHONE, image_url="https://graph.facebook.com/v25.0/123")


def test_dead_photo_link_asks_farmer_to_resend(engine, use_llm, monkeypatch):
    def fail(*args):
        raise _http_error(404)

    monkeypatch.setattr(advisory_agent, "_fetch_image_bytes", fail)
    llm = use_llm(photo_tool_call(), AIMessage(content="Please resend the photo."))
    advisory_agent.run_agent_turn(PHONE, image_url="https://graph.facebook.com/v25.0/123")

    assert "resend" in llm.calls[-1][-1].content


def test_llm_limits_fit_inside_the_task_time_limit():
    from app.tasks.celery_app import celery_app

    llm = advisory_agent.llm
    assert llm.timeout * llm.max_retries <= celery_app.conf.task_soft_time_limit


# ── Unregistered farmers ──────────────────────────────────────

def test_unregistered_farmer_gets_one_apology_after_retries(engine, use_llm, sent):
    llm = use_llm(*[ModelAPIError("503") for _ in range(3)])
    result = advisory_tasks.process_whatsapp_message.apply(
        kwargs={"phone": PHONE, "text": "hello"}
    )

    assert len(llm.calls) == 3
    assert result.get()["status"] == "failed"
    assert sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]


def test_unregistered_farmer_permanent_error_does_not_retry(engine, use_llm, sent):
    llm = use_llm(ModelAuthenticationError("bad key"))
    advisory_tasks.process_whatsapp_message.apply(
        kwargs={"phone": PHONE, "text": "hello"}
    )

    assert len(llm.calls) == 1
    assert sent == [(PHONE, advisory_tasks.FAILURE_REPLY)]
