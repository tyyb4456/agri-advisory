"""C1 and C3: what an anonymous caller can reach, and who can create accounts."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import create_access_token, hash_password, verify_password
from app.models.advisory import AdvisoryRequest
from app.models.farmer import Farmer
from app.models.user import User, UserRole
from app.tasks import advisory_tasks
from fakes import FakeQueue

PHONE = "+923001234567"
UNKNOWN_ID = "00000000-0000-0000-0000-000000000000"
GOOD_PASSWORD = "a-long-password"

# Everything else must ask for a login. Add to this list only on purpose.
PUBLIC = {
    ("GET", "/health"),
    ("GET", "/ready"),   # only "ready" or "not ready", see test_ready.py
    ("POST", "/api/v1/auth/login"),
    ("GET", "/api/v1/webhooks/webhook"),
    ("POST", "/api/v1/webhooks/webhook"),
}
# No login, so they are closed unless FARMER_PORTAL_ENABLED is set.
PORTAL = {
    ("POST", "/api/v1/farmers/"),
    ("GET", "/api/v1/farmers/check"),
    ("POST", "/api/v1/fields/"),
    ("POST", "/api/v1/advisory/"),
    ("GET", "/api/v1/advisory/farmer/{farmer_phone}"),
    ("GET", "/api/v1/advisory/farmer/{farmer_phone}/{advisory_id}"),
    ("POST", "/api/v1/detections/scan"),
}


def all_routes():
    from app.main import app

    return {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }


def call(client, method, path):
    for name in ("advisory_id", "field_id", "user_id", "treatment_id", "case_id", "detection_id"):
        path = path.replace("{%s}" % name, UNKNOWN_ID)
    for name in ("farmer_phone", "phone_number", "farmer_id"):
        path = path.replace("{%s}" % name, PHONE)
    return client.request(method, path)


@pytest.fixture
def add_user(engine):
    """Add a user and return the headers of a logged-in request."""

    def _add(role, email="user@example.com"):
        with Session(engine) as db:
            user = User(email=email, hashed_password="unused", role=role)
            db.add(user)
            db.commit()
            token = create_access_token(user)
        return {"Authorization": f"Bearer {token}"}

    return _add


@pytest.fixture
def users(engine):
    def _users():
        with Session(engine) as db:
            return db.execute(select(User).order_by(User.email)).scalars().all()

    return _users


def register(client, headers=None, **overrides):
    body = {
        "email": "new@example.com",
        "password": GOOD_PASSWORD,
        "role": "admin",
        **overrides,
    }
    return client.post("/api/v1/auth/register", json=body, headers=headers)


# ── Every route ───────────────────────────────────────────────

def test_anonymous_callers_reach_only_the_public_routes(client):
    routes = all_routes()
    assert PUBLIC | PORTAL <= routes
    answers = {
        route: call(client, *route).status_code for route in routes - PUBLIC - PORTAL
    }
    assert {route: code for route, code in answers.items() if code != 401} == {}


@pytest.mark.parametrize("method, path", sorted(PORTAL))
def test_portal_routes_are_closed_by_default(client, engine, method, path):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.commit()

    response = call(client, method, path)
    # The same answer as a path that does not exist.
    assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})


def test_portal_setting_is_off_unless_someone_turns_it_on():
    from app.core.config import Settings

    assert Settings.model_fields["FARMER_PORTAL_ENABLED"].default is False


def test_an_id_alone_does_not_open_an_answer(client, engine, portal_on):
    """m3: the two status routes needed only the id. The one that is left needs the phone too."""
    with Session(engine) as db:
        db.add_all([Farmer(phone_number=PHONE, name="Ali"),
                    Farmer(phone_number="+923331112222", name="Sara")])
        db.flush()
        question = AdvisoryRequest(farmer_phone=PHONE, response_text="private", channel="web")
        db.add(question)
        db.commit()
        number = question.id
    for path in (f"advisory/status/{number}", f"detections/scan/{number}",
                 f"advisory/farmer/+923331112222/{number}"):
        assert client.get(f"/api/v1/{path}").status_code in (404, 405), path
    answer = client.get(f"/api/v1/advisory/farmer/{PHONE}/{number}").json()
    assert {"id", "status", "response_text", "updated_at", "channel", "created_at",
            "has_image"} <= set(answer)


# ── Web questions ─────────────────────────────────────────────

def test_web_question_cannot_choose_the_whatsapp_channel(
    client, engine, portal_on, monkeypatch
):
    FakeQueue().replace(monkeypatch, advisory_tasks.process_advisory_request)
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.commit()

    response = client.post(
        "/api/v1/advisory/",
        json={"farmer_phone": PHONE, "query_text": "hello", "channel": "whatsapp"},
    )

    assert response.status_code == 202
    with Session(engine) as db:
        assert db.execute(select(AdvisoryRequest.channel)).scalars().all() == ["web"]


# ── Registration ──────────────────────────────────────────────

def test_anonymous_registration_is_rejected(client, users):
    assert register(client).status_code == 401
    assert users() == []


@pytest.mark.parametrize("role", [UserRole.farmer, UserRole.extension_worker])
def test_only_an_admin_can_register_users(client, add_user, users, role):
    assert register(client, add_user(role)).status_code == 403
    assert len(users()) == 1


def test_admin_can_register_a_user(client, add_user):
    headers = add_user(UserRole.admin)
    assert register(client, headers, role="extension_worker").status_code == 201

    login = client.post(
        "/api/v1/auth/login",
        data={"username": "new@example.com", "password": GOOD_PASSWORD},
    )
    assert login.status_code == 200
    assert login.json()["user"]["role"] == "extension_worker"


@pytest.mark.parametrize(
    "password, status",
    [
        ("x" * 11, 422),
        ("x" * 12, 201),
        ("x" * 72, 201),
        ("x" * 73, 422),  # bcrypt ignores everything after 72 bytes
        ("پ" * 37, 422),  # 74 bytes
    ],
)
def test_password_length_limits(client, add_user, password, status):
    headers = add_user(UserRole.admin)
    assert register(client, headers, password=password).status_code == status


# ── First admin command ───────────────────────────────────────

@pytest.fixture
def add_admin(engine, monkeypatch):
    """Run the command with scripted answers. Returns its exit code."""
    from app import add_admin as command

    # The engine fixture has already pointed the shared sync engine at SQLite.

    def _run(*answers, passwords=(GOOD_PASSWORD, GOOD_PASSWORD)):
        typed, hidden = list(answers), list(passwords)
        monkeypatch.setattr("builtins.input", lambda prompt="": typed.pop(0))
        monkeypatch.setattr(command, "getpass", lambda prompt="": hidden.pop(0))
        return command.main()

    return _run


def test_command_creates_an_admin_who_can_log_in(add_admin, client, users, capsys):
    assert add_admin("boss@example.com") == 0

    login = client.post(
        "/api/v1/auth/login",
        data={"username": "boss@example.com", "password": GOOD_PASSWORD},
    )
    assert login.status_code == 200
    assert [user.role for user in users()] == [UserRole.admin]
    assert GOOD_PASSWORD not in capsys.readouterr().out


@pytest.mark.parametrize(
    "email, passwords",
    [
        ("boss@example.com", ("short", "short")),
        ("boss@example.com", (GOOD_PASSWORD, "something-different")),
        ("not-an-email", (GOOD_PASSWORD, GOOD_PASSWORD)),
    ],
)
def test_command_refuses_bad_input(add_admin, users, email, passwords, capsys):
    assert add_admin(email, passwords=passwords) == 1
    assert users() == []
    assert GOOD_PASSWORD not in capsys.readouterr().out


@pytest.mark.parametrize("answer, changed", [("y", True), ("n", False), ("", False)])
def test_command_resets_an_existing_account_only_when_confirmed(
    add_admin, engine, users, answer, changed
):
    with Session(engine) as db:
        db.add(
            User(
                email="boss@example.com",
                hashed_password=hash_password("old-password"),
                role=UserRole.farmer,
                is_active=False,
            )
        )
        db.commit()

    assert add_admin("boss@example.com", answer) == (0 if changed else 1)

    [user] = users()
    assert verify_password(GOOD_PASSWORD, user.hashed_password) is changed
    assert (user.role == UserRole.admin) is changed
    assert user.is_active is changed
