"""M16: has_image is stored, lists never load photos, and no session is open while the agent runs."""

import uuid

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.models.user import UserRole
from app.services import advisory_agent
from app.tasks import advisory_tasks, report_tasks
from fakes import FakeQueue, SqlLog, image_bytes, login_headers

PHONE = "+923001234567"


@pytest.fixture
def farmer(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali"))
        db.commit()


@pytest.fixture
def queue(monkeypatch):
    return FakeQueue().replace(monkeypatch, advisory_tasks.process_advisory_request)


@pytest.fixture
def agent(monkeypatch):
    """A fake agent turn. Set `.during` to run something while it 'thinks'."""

    class Agent:
        during = None
        calls = []

        def __call__(self, **kwargs):
            self.calls.append(kwargs)
            if self.during:
                self.during()
            return "Use clean seed."

    fake = Agent()
    fake.calls = []
    monkeypatch.setattr(advisory_agent, "run_agent_turn", fake)
    return fake


def scan(client):
    response = client.post(
        "/api/v1/detections/scan",
        data={"farmer_phone": PHONE},
        files={"image": ("leaf.jpg", image_bytes("JPEG"), "image/jpeg")},
    )
    assert response.status_code == 200
    return response.json()["id"]


def row(engine, advisory_id):
    with Session(engine) as db:
        return db.get(AdvisoryRequest, uuid.UUID(advisory_id))


# ── has_image ─────────────────────────────────────────────────

def test_a_web_scan_still_has_an_image_after_the_photo_is_erased(
    client, engine, farmer, queue, agent, portal_on
):
    advisory_id = scan(client)
    queue.work()

    stored = row(engine, advisory_id)
    assert stored.status == AdvisoryStatus.completed
    assert stored.image_b64 is None
    assert stored.has_image is True

    assert client.get(f"/api/v1/detections/scan/{advisory_id}").json()["has_image"] is True
    history = client.get(f"/api/v1/advisory/farmer/{PHONE}").json()
    assert [item["has_image"] for item in history] == [True]
    detail = client.get(f"/api/v1/advisory/farmer/{PHONE}/{advisory_id}").json()
    assert detail["has_image"] is True


def test_a_text_question_has_no_image(client, engine, farmer, queue, portal_on):
    response = client.post(
        "/api/v1/advisory/", json={"farmer_phone": PHONE, "query_text": "When to sow?"}
    )
    assert row(engine, response.json()["id"]).has_image is False


def test_a_whatsapp_photo_advisory_has_an_image(engine, farmer):
    from app.core.time import utcnow

    job = advisory_tasks._Job(
        id=1, message_id="wamid.photo", phone=PHONE, kind="image", text=None,
        image_url="https://graph.facebook.com/v25.0/1", latitude=None, longitude=None,
        agent_attempts=0, send_attempts=0, reply_kind=None, reply_text=None,
        started=utcnow(),
    )
    advisory_tasks._open_advisory(job)
    with Session(engine) as db:
        assert db.execute(select(AdvisoryRequest.has_image)).scalar_one() is True


# ── No photo in list queries ──────────────────────────────────

def test_lists_and_status_checks_never_load_the_photo(client, engine, farmer, queue, portal_on):
    advisory_id = scan(client)
    staff = login_headers(engine, UserRole.admin)

    with SqlLog() as log:
        for path, headers in [
            (f"/api/v1/advisory/farmer/{PHONE}", None),
            (f"/api/v1/advisory/farmer/{PHONE}/{advisory_id}", None),
            (f"/api/v1/advisory/status/{advisory_id}", None),
            (f"/api/v1/detections/scan/{advisory_id}", None),
            ("/api/v1/advisory/", staff),
            ("/api/v1/dashboard/advisories/recent", staff),
            (f"/api/v1/dashboard/farmers/{PHONE}", staff),
        ]:
            assert client.get(path, headers=headers).status_code == 200, path
        with Session(engine) as db:
            report_tasks.build_farmer_report(db, db.execute(select(Farmer)).scalar_one())

    assert [s for s in log.statements if "image_b64" in s] == []


# ── No session open during the agent ──────────────────────────

def test_no_database_connection_is_held_while_the_agent_runs(
    client, engine, farmer, queue, agent, portal_on
):
    held = {"now": 0, "during_agent": None}
    event.listen(engine, "checkout", lambda *a: held.__setitem__("now", held["now"] + 1))
    event.listen(engine, "checkin", lambda *a: held.__setitem__("now", held["now"] - 1))

    advisory_id = scan(client)
    agent.during = lambda: held.__setitem__("during_agent", held["now"])
    queue.work()

    assert agent.calls and agent.calls[0]["image_b64"]
    assert held["during_agent"] == 0
    assert row(engine, advisory_id).status == AdvisoryStatus.completed


def test_an_answer_does_not_overwrite_a_row_the_cleanup_job_failed(
    client, engine, farmer, queue, agent, portal_on
):
    advisory_id = scan(client)

    def cleanup_fails_it():
        with Session(engine) as db:
            db.get(AdvisoryRequest, uuid.UUID(advisory_id)).status = AdvisoryStatus.failed
            db.commit()

    agent.during = cleanup_fails_it
    queue.work()

    stored = row(engine, advisory_id)
    assert stored.status == AdvisoryStatus.failed
    assert stored.response_text is None
    assert stored.image_b64 is None
