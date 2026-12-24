"""Serious and unclear cases reach a person, and staff can read diagnoses without SQL."""

import base64
import uuid
from datetime import timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from langchain_core.exceptions import ModelAPIError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.advisory import AdvisoryRequest
from app.models.detection import Detection
from app.models.escalation import Escalation
from app.models.farmer import Farmer
from app.models.user import UserRole
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services import escalation
from app.services.agent import runner
from fakes import RUST, image_bytes, login_headers

PHONE = "+923001234567"
CASES = "/api/v1/escalations"
PHOTO = base64.b64encode(image_bytes()).decode()


@pytest.fixture
def worker(engine):
    return login_headers(engine, UserRole.extension_worker)


@pytest.fixture
def cases(engine):
    def _cases():
        with Session(engine) as db:
            return db.scalars(select(Escalation).order_by(Escalation.created_at)).all()

    return _cases


@pytest.fixture
def turn(engine, gemini):
    def _turn(diagnosis=None, *replies, key="whatsapp:wamid.1", photo=True):
        gemini.diagnoses = [diagnosis] if diagnosis else []
        gemini.replies = list(replies)
        return runner.run_agent_turn(
            phone=PHONE, request_key=key, text="What is it?", image_b64=PHOTO if photo else None
        )

    return _turn


# ── When a case is opened ─────────────────────────────────────

@pytest.mark.parametrize("change, reason", [
    ({"severity": "severe"}, "severe"),
    ({"severity": "severe", "confidence": "low"}, "severe"),
    ({"disease_name": "Unidentified problem"}, "unidentified"),
    ({"confidence": "low"}, "low_confidence"),
    ({}, None),
    ({"has_disease": False, "confidence": "low"}, None),
    ({"shows_plant": False, "severity": "severe"}, None),
])
def test_the_diagnosis_decides(turn, cases, change, reason):
    turn({**RUST, **change})
    assert [c.reason for c in cases()] == ([reason] if reason else [])


def test_a_blocked_reply_opens_a_case(turn, cases):
    turn(None, "Use 5 ml.", "Use 5 ml.", photo=False)
    [case] = cases()
    assert (case.reason, case.farmer_phone, case.status) == ("blocked_reply", PHONE, "open")


def test_a_rewritten_reply_does_not(turn, cases):
    turn(None, "Use 5 ml.", "Ask an expert.", photo=False)
    assert cases() == []


def test_a_retry_does_not_open_a_second_case(turn, cases):
    severe = {**RUST, "severity": "severe"}
    with pytest.raises(ModelAPIError):
        turn(severe, ModelAPIError("busy"))
    # The case is there although the answer failed.
    assert len(cases()) == 1
    turn(None, "Use 5 ml.", "Use 5 ml.")
    assert [c.reason for c in cases()] == ["severe"]


def test_the_farmer_gets_an_answer_even_if_no_case_can_be_opened(turn, engine, caplog):
    Escalation.__table__.drop(engine)
    assert turn({**RUST, "severity": "severe"}) == "answer"
    assert "Could not open a case" in caplog.text and PHONE not in caplog.text


def test_the_time_limit_is_not_swallowed(engine, monkeypatch):
    def out_of_time(*args, **kwargs):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(escalation, "Session", out_of_time)
    with pytest.raises(SoftTimeLimitExceeded):
        escalation.open_case(PHONE, "k", "severe")


# ── The staff API ─────────────────────────────────────────────

@pytest.fixture
def filled(engine):
    now = utcnow()
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali", district="Kasur"))
        db.flush()
        question = AdvisoryRequest(farmer_phone=PHONE, query_text="web q", response_text="web a",
                                   channel="web")
        db.add(question)
        db.flush()
        db.add_all([
            WhatsAppMessage(message_id="wamid.1", phone="+923331112222", kind="image", text="wa q",
                            reply_text="wa a", sent_at=now, status=MessageStatus.answered),
            Detection(request_key="whatsapp:wamid.1", farmer_phone="+923331112222", channel="whatsapp",
                      diagnosis=RUST, has_disease=True, disease_name="Yellow rust",
                      confidence="high", severity="severe"),
            Escalation(request_key="whatsapp:wamid.1", farmer_phone="+923331112222", reason="severe",
                       created_at=now - timedelta(days=1)),
            Escalation(request_key=f"web:{question.id}", farmer_phone=PHONE, reason="blocked_reply"),
        ])
        db.commit()


def get(client, headers, path=""):
    answer = client.get(f"{CASES}/{path}", headers=headers)
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_open_cases_are_listed_oldest_first(client, worker, filled):
    page = get(client, worker)
    assert page["total"] == 2
    assert [(c["reason"], c["farmer_name"]) for c in page["items"]] == [
        ("severe", None), ("blocked_reply", "Ali"),
    ]
    assert "wamid" not in str(page)
    assert get(client, worker, "?reason=severe")["total"] == 1
    assert get(client, worker, f"?phone={PHONE}")["total"] == 1
    assert len(get(client, worker, "?limit=1")["items"]) == 1
    assert get(client, worker, "?status=done")["items"] == []


def test_a_case_shows_the_question_the_reply_and_the_diagnosis(client, worker, filled):
    first, second = get(client, worker)["items"]
    case = get(client, worker, first["id"])
    assert (case["question"], case["reply"]) == ("wa q", "wa a")
    assert case["detection"]["diagnosis"] == RUST
    case = get(client, worker, second["id"])
    assert (case["question"], case["reply"], case["detection"]) == ("web q", "web a", None)


def test_a_closed_case_says_who_handled_it(client, worker, filled):
    case = get(client, worker)["items"][0]
    done = client.post(f"{CASES}/{case['id']}/done", headers=worker, json={"note": " Visited "}).json()
    assert (done["status"], done["note"]) == ("done", "Visited")
    assert done["handled_by_email"] == "extension_worker@example.com" and done["handled_at"]
    assert get(client, worker)["total"] == 1
    assert get(client, worker, "?status=done")["items"][0]["id"] == case["id"]
    # Two people at once: the second one learns that it is done.
    assert client.post(f"{CASES}/{case['id']}/done", headers=worker).status_code == 409

    again = client.post(f"{CASES}/{case['id']}/reopen", headers=worker).json()
    assert (again["status"], again["handled_by"], again["note"]) == ("open", None, "Visited")
    assert client.post(f"{CASES}/{case['id']}/reopen", headers=worker).status_code == 409


@pytest.mark.parametrize("which, status", [("nonsense", 422), (uuid.uuid4(), 404)])
def test_unknown_cases(client, worker, which, status):
    assert client.get(f"{CASES}/{which}", headers=worker).status_code == status
    for action in ("done", "reopen"):
        assert client.post(f"{CASES}/{which}/{action}", headers=worker).status_code == status


def test_farmers_accounts_cannot_read_cases_or_diagnoses(client, engine):
    headers = login_headers(engine, UserRole.farmer)
    assert client.get(f"{CASES}/", headers=headers).status_code == 403
    assert client.get("/api/v1/detections/", headers=headers).status_code == 403


# ── Diagnoses ─────────────────────────────────────────────────

def test_diagnoses_can_be_read_without_sql(client, worker, filled, engine):
    with Session(engine) as db:
        db.add(Detection(request_key="old", farmer_phone=PHONE, channel="web", severity="mild",
                         has_disease=True, created_at=utcnow() - timedelta(days=40)))
        db.commit()

    def found(query):
        answer = client.get(f"/api/v1/detections/{query}", headers=worker)
        assert answer.status_code == 200, answer.text
        return [d["severity"] for d in answer.json()]

    assert found("") == ["severe"]
    assert found("?days=60") == ["severe", "mild"]
    assert found("?days=60&severity=mild") == ["mild"]
    assert found("?confidence=low") == found("?has_disease=false") == []
    assert found(f"?days=60&phone={PHONE}") == ["mild"]

    [row] = client.get("/api/v1/detections/", headers=worker).json()
    one = client.get(f"/api/v1/detections/{row['id']}", headers=worker).json()
    assert one["diagnosis"]["symptoms_observed"] and "request_key" not in one
    assert client.get(f"/api/v1/detections/{uuid.uuid4()}", headers=worker).status_code == 404
    assert client.get("/api/v1/detections/x", headers=worker).status_code == 422
