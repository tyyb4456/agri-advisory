"""C3: farmers log in with a WhatsApp code, and reach only their own data."""

import asyncio
import json
import logging
import re
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import show_login_code
from app.core import security
from app.core.config import settings
from app.models.advisory import AdvisoryRequest
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.user import UserRole
from app.services import login, whatsapp
from app.services.whatsapp import SendResult, Template
from app.tasks import login_tasks
from fakes import FakeQueue, FakeRedis, SqlLog, farmer_headers, login_headers

PHONE = "+923001234567"
OTHER = "+923331112222"
API = "/api/v1/portal"
WRONG = "Wrong or expired code"

pytestmark = pytest.mark.usefixtures("portal_on")


class Outbox(list):
    """The codes that were sent, as (phone, template). Set .results to fail."""

    results = ()

    def send(self, phone, message):
        self.append((phone, message))
        self.results = list(self.results)
        return self.results.pop(0) if self.results else SendResult(ok=True, message_id="wamid.c")


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()
    monkeypatch.setattr(login_tasks, "send_whatsapp_sync", box.send)
    return box


@pytest.fixture
def queue(monkeypatch, redis):
    # The API and the worker use the same Redis.
    client = FakeRedis()
    client.values = redis.values
    monkeypatch.setattr(login_tasks, "redis_client", client)
    return FakeQueue().replace(monkeypatch, login_tasks.send_login_code)


@pytest.fixture
def ask(client, queue, outbox):
    """Asks for a code and returns it."""

    def _ask(phone=PHONE):
        answer = client.post(f"{API}/login/code", json={"phone_number": phone})
        assert answer.status_code == 202, answer.text
        queue.work()
        return outbox[-1][1].values[0]

    return _ask


def verify(client, code, phone=PHONE):
    return client.post(f"{API}/login/verify", json={"phone_number": phone, "code": code})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def other_than(code):
    return f"{(int(code) + 1) % 10**6:06d}"


# ── The code ──────────────────────────────────────────────────

def test_a_registered_farmer_logs_in(client, engine, ask, outbox):
    farmer_headers(engine)
    code = ask("0300 1234567")
    assert re.fullmatch(r"\d{6}", code)
    assert outbox == [(PHONE, Template("login_code", "ur", (code,), button=code))]

    answer = verify(client, code).json()
    assert answer["registered"] is True and answer["registration_token"] is None
    me = client.get(f"{API}/me", headers=bearer(answer["access_token"]))
    assert (me.status_code, me.json()["phone_number"]) == (200, PHONE)


def test_a_new_farmer_registers_with_the_proven_phone(client, engine, ask):
    answer = verify(client, ask()).json()
    assert answer["registered"] is False and answer["access_token"] is None
    token = answer["registration_token"]
    assert client.get(f"{API}/me", headers=bearer(token)).status_code == 401

    # A phone number in the body is ignored.
    body = {"name": "Ali", "phone_number": OTHER}
    done = client.post(f"{API}/me", json=body, headers=bearer(token))
    assert done.status_code == 201
    assert done.json()["farmer"]["phone_number"] == PHONE
    assert client.get(f"{API}/me", headers=bearer(done.json()["access_token"])).status_code == 200
    assert client.post(f"{API}/me", json=body, headers=bearer(token)).status_code == 409
    # And the farmer's own token does not register anybody.
    again = bearer(done.json()["access_token"])
    assert client.post(f"{API}/me", json=body, headers=again).status_code == 401


def test_a_code_works_once(client, ask):
    code = ask()
    assert verify(client, code).status_code == 200
    assert verify(client, code).status_code == 401


def test_a_code_is_gone_after_five_wrong_tries(client, ask):
    code = ask()
    for _ in range(4):
        assert verify(client, other_than(code)).json() == {"detail": WRONG}
    assert verify(client, code).status_code == 200

    code = ask()
    for _ in range(5):
        verify(client, other_than(code))
    assert verify(client, code).json() == {"detail": WRONG}


def test_a_new_code_replaces_the_old_one(client, ask, monkeypatch):
    numbers = iter([111111, 222222])
    monkeypatch.setattr(login.secrets, "randbelow", lambda most: next(numbers))
    assert (ask(), ask()) == ("111111", "222222")
    assert verify(client, "111111").status_code == 401
    assert verify(client, "222222").status_code == 200


def test_a_code_is_only_for_its_own_phone(client, ask):
    code = ask()
    ask(OTHER)
    assert verify(client, code, OTHER).status_code == 401


def test_a_code_expires_and_is_stored_hashed(ask, redis):
    code = ask()
    key = login.code_key(PHONE)
    assert login_tasks.redis_client.expiry_ms[key] == 300_000
    assert code not in redis.values[key]
    # Nobody who reads Redis can work it out without the SECRET_KEY.
    import hashlib

    for text in (code, PHONE + code, f"login-code:{PHONE}:{code}"):
        assert hashlib.sha256(text.encode()).hexdigest() not in redis.values[key]


def test_leading_zeros_are_kept(client, ask, monkeypatch):
    monkeypatch.setattr(login.secrets, "randbelow", lambda most: 42)
    assert ask() == "000042"
    assert verify(client, "000042").status_code == 200


@pytest.mark.parametrize("code", ["", "12345", "1234567", "abcdef", "۱۲۳۴۵۶", None, 123456])
def test_something_that_is_not_a_code_is_refused(client, code):
    assert verify(client, code).status_code == 422


# ── Who is registered stays secret ────────────────────────────

def test_the_answer_does_not_show_who_is_registered(client, engine, queue, outbox):
    farmer_headers(engine)
    with SqlLog() as log:
        answers = [
            client.post(f"{API}/login/code", json={"phone_number": phone})
            for phone in (PHONE, OTHER)
        ]
    assert log.statements == []
    assert answers[0].status_code == answers[1].status_code == 202
    assert answers[0].json() == answers[1].json()
    queue.work()
    assert [phone for phone, _ in outbox] == [PHONE, OTHER]
    known, unknown = (verify(client, "000000", phone) for phone in (PHONE, OTHER))
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())


@pytest.mark.parametrize("phone", ["+14155550123", "+9230012345", "+9230012345678", "x", ""])
def test_only_pakistani_numbers_get_codes(client, queue, phone):
    answer = client.post(f"{API}/login/code", json={"phone_number": phone})
    assert answer.status_code == 422
    assert queue.jobs == []


# ── Limits ────────────────────────────────────────────────────

def codes_for(client, phones):
    return [
        client.post(f"{API}/login/code", json={"phone_number": phone}).status_code
        for phone in phones
    ]


def test_codes_per_phone_are_limited(client, queue, redis):
    assert codes_for(client, [PHONE] * 4) == [202] * 3 + [429]
    assert len(queue.jobs) == 3
    del redis.values[f"ratelimit:login-phone:hour:{PHONE}"]
    assert codes_for(client, [PHONE] * 4) == [202] * 3 + [429]
    del redis.values[f"ratelimit:login-phone:hour:{PHONE}"]
    assert codes_for(client, [PHONE, OTHER]) == [429, 202]


def test_codes_per_address_are_limited(client, queue):
    phones = [f"+9230012345{i:02}" for i in range(21)]
    assert codes_for(client, phones) == [202] * 20 + [429]


def test_all_codes_together_are_limited(client, queue, monkeypatch):
    monkeypatch.setattr(settings, "LOGIN_CODES_PER_DAY", 2)
    phones = [f"+9230012345{i:02}" for i in range(3)]
    assert codes_for(client, phones) == [202, 202, 503]
    assert len(queue.jobs) == 2


def test_tries_from_one_address_are_limited(client, redis):
    answers = [verify(client, "000000", f"+92300123{i:04}").status_code for i in range(61)]
    assert answers == [401] * 60 + [429]


def test_a_broken_queue_is_503(client, queue):
    queue.broken = True
    assert codes_for(client, [PHONE]) == [503]


# ── Sending ───────────────────────────────────────────────────

def test_a_temporary_failure_sends_a_new_code(client, ask, outbox):
    outbox.results = [SendResult(ok=False, temporary=True, error="busy")]
    code = ask()
    assert len(outbox) == 2
    assert verify(client, code).status_code == 200


def test_a_permanent_failure_is_not_repeated(ask, outbox, caplog):
    outbox.results = [SendResult(ok=False, error="132001: no such template")]
    ask()
    assert len(outbox) == 1 and "132001" in caplog.text


def test_codes_are_never_logged_or_queued(client, queue, outbox, caplog):
    caplog.set_level(logging.DEBUG)
    outbox.results = [SendResult(ok=False, temporary=True, error="busy")]
    client.post(f"{API}/login/code", json={"phone_number": PHONE})
    assert queue.jobs[0][1:3] == ((PHONE,), {})
    queue.work()
    verify(client, outbox[-1][1].values[0])
    for _, template in outbox:
        assert template.values[0] not in caplog.text
        assert template.values[0] not in repr(template)


def test_the_message_has_the_form_meta_wants(monkeypatch):
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"messages": [{"id": "wamid.c"}]})

    monkeypatch.setattr(settings, "WHATSAPP_TOKEN", "token")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "123")
    monkeypatch.setattr(whatsapp, "_transport", httpx.MockTransport(handle))
    whatsapp.send_whatsapp_sync(PHONE, Template("code", "ur", ("012345",), button="012345"))
    code = [{"type": "text", "text": "012345"}]
    assert requests[0]["template"]["components"] == [
        {"type": "body", "parameters": code},
        {"type": "button", "sub_type": "url", "index": "0", "parameters": code},
    ]


# ── The session ───────────────────────────────────────────────

def test_logout_ends_every_session(client, engine):
    first, second = farmer_headers(engine), farmer_headers(engine)
    assert client.post(f"{API}/logout", headers=first).status_code == 204
    for headers in (first, second):
        assert client.get(f"{API}/me", headers=headers).status_code == 401


def test_a_deactivated_farmer_is_out_at_once(client, engine):
    headers = farmer_headers(engine)
    admin = login_headers(engine, UserRole.admin)
    assert client.delete(f"/api/v1/farmers/{PHONE}", headers=admin).status_code == 204
    assert client.get(f"{API}/me", headers=headers).status_code == 401


def test_old_forged_and_foreign_tokens_are_refused(client, engine, monkeypatch):
    farmer_headers(engine)
    with Session(engine) as db:
        farmer = db.scalar(select(Farmer))
        user_like = security.create_access_token(farmer)
        no_version = security._portal_token(security.FARMER_AUDIENCE, str(farmer.id), 5)
        false_version = security._portal_token(
            security.FARMER_AUDIENCE, str(farmer.id), 5, ver=False
        )
        monkeypatch.setattr(settings, "FARMER_TOKEN_MINUTES", -1)
        old = security.create_farmer_token(farmer)
    not_an_id = security._portal_token(security.FARMER_AUDIENCE, "x", 5, ver=0)
    registration = security.create_registration_token(PHONE)
    for token in (user_like, no_version, false_version, old, not_an_id, registration):
        assert client.get(f"{API}/me", headers=bearer(token)).status_code == 401


def test_a_registration_token_does_not_last(client):
    real, security.REGISTRATION_MINUTES = security.REGISTRATION_MINUTES, -1
    try:
        token = security.create_registration_token(PHONE)
    finally:
        security.REGISTRATION_MINUTES = real
    answer = client.post(f"{API}/me", json={"name": "Ali"}, headers=bearer(token))
    assert answer.status_code == 401
    assert timedelta(minutes=real) <= timedelta(hours=1)


# ── Only their own data ───────────────────────────────────────

@pytest.fixture
def two_farmers(engine):
    """Ali and Sara, each with a field and an answer. Returns Ali's headers and Sara's ids."""
    headers = farmer_headers(engine, PHONE, "Ali")
    farmer_headers(engine, OTHER, "Sara")
    with Session(engine) as db:
        rows = {}
        for phone in (PHONE, OTHER):
            field = Field(farmer_phone=phone, name=f"Field {phone}", crop_type="wheat")
            answer = AdvisoryRequest(farmer_phone=phone, query_text=f"q {phone}",
                                     response_text="private", channel="whatsapp")
            db.add_all([field, answer])
            db.flush()
            rows[phone] = (field.id, answer.id)
        db.commit()
    return headers, rows


def test_a_farmer_reads_only_their_own_data(client, two_farmers):
    headers, rows = two_farmers
    fields = client.get(f"{API}/fields", headers=headers).json()
    history = client.get(f"{API}/advisories", headers=headers).json()
    assert [field["id"] for field in fields] == [str(rows[PHONE][0])]
    assert [item["id"] for item in history] == [str(rows[PHONE][1])]
    assert "response_text" not in history[0]

    mine = client.get(f"{API}/advisories/{rows[PHONE][1]}", headers=headers)
    assert mine.json()["response_text"] == "private"
    theirs = client.get(f"{API}/advisories/{rows[OTHER][1]}", headers=headers)
    unknown = client.get(f"{API}/advisories/{rows[OTHER][0]}", headers=headers)
    assert theirs.status_code == unknown.status_code == 404
    assert theirs.json() == unknown.json()


def test_a_farmer_changes_only_their_own_data(client, engine, two_farmers):
    headers, rows = two_farmers
    for method in ("PATCH", "DELETE"):
        url = f"{API}/fields/{rows[OTHER][0]}"
        assert client.request(method, url, json={"name": "x"}, headers=headers).status_code == 404
    client.patch(f"{API}/me", json={"name": "Ali R", "phone_number": OTHER}, headers=headers)
    with Session(engine) as db:
        assert db.get(Field, rows[OTHER][0]).name == f"Field {OTHER}"
        assert db.get(Field, rows[OTHER][0]).is_active
        names = dict(db.execute(select(Farmer.phone_number, Farmer.name)).all())
    assert names == {PHONE: "Ali R", OTHER: "Sara"}


def test_a_farmer_manages_their_fields(client, engine):
    headers = farmer_headers(engine)
    body = {"name": "North", "crop_type": "Wheat", "latitude": 31.5, "longitude": 74.3,
            "farmer_phone": OTHER}
    field = client.post(f"{API}/fields", json=body, headers=headers).json()
    assert (field["farmer_phone"], field["crop_type"]) == (PHONE, "wheat")
    url = f"{API}/fields/{field['id']}"

    changed = client.patch(url, json={"crop_type": "rice", "area_ha": 2}, headers=headers).json()
    assert (changed["name"], changed["crop_type"], changed["area_ha"]) == ("North", "rice", 2)
    assert (changed["latitude"], changed["longitude"]) == (31.5, 74.3)
    gone = client.patch(url, json={"latitude": None, "longitude": None}, headers=headers).json()
    assert gone["latitude"] is None

    assert client.delete(url, headers=headers).status_code == 204
    assert client.get(f"{API}/fields", headers=headers).json() == []
    assert client.delete(url, headers=headers).status_code == 404


def test_the_number_of_fields_is_limited(client, engine, monkeypatch):
    from app.api.routes import portal

    monkeypatch.setattr(portal, "MAX_FIELDS", 1)
    headers, body = farmer_headers(engine), {"name": "N", "crop_type": "rice"}
    assert client.post(f"{API}/fields", json=body, headers=headers).status_code == 201
    assert client.post(f"{API}/fields", json=body, headers=headers).status_code == 409


# ── The command for development ───────────────────────────────

def test_the_command_shows_a_code_that_works(client, redis, monkeypatch, capsys):
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    worker = FakeRedis()
    worker.values = redis.values
    assert show_login_code.main(["0300 1234567"], worker) == 0
    assert verify(client, capsys.readouterr().out[:6]).status_code == 200


def test_the_command_is_closed_in_production(capsys):
    client = FakeRedis()
    assert show_login_code.main([PHONE], client) == 1
    assert client.values == {} and not re.search(r"\d{6}", capsys.readouterr().out)


@pytest.mark.parametrize("arguments", [[], ["x"], [PHONE, PHONE]])
def test_the_command_needs_one_phone(monkeypatch, arguments):
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    assert show_login_code.main(arguments, FakeRedis()) == 1


def test_two_right_codes_at_once_open_one_session(redis):
    worker = FakeRedis()
    worker.values = redis.values
    code = login.new_code(worker, PHONE)

    async def both():
        return await asyncio.gather(*(login.use_code(redis, PHONE, code) for _ in range(2)))

    assert sorted(asyncio.run(both())) == [False, True]
