"""M17: logout, disabling, role changes and password resets end a session at once."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.user import User, UserRole
from fakes import cheap_hash

EMAIL = "worker@example.com"
PASSWORD = "a-long-password"
ME = "/api/v1/auth/me"


@pytest.fixture
def user(engine):
    with Session(engine) as db:
        row = User(email=EMAIL, hashed_password=cheap_hash(PASSWORD), role=UserRole.admin)
        db.add(row)
        db.commit()
        return row.id


@pytest.fixture
def login(client, user):
    def _login():
        answer = client.post(
            "/api/v1/auth/login", data={"username": EMAIL, "password": PASSWORD}
        )
        assert answer.status_code == 200, answer.text
        return {"Authorization": f"Bearer {answer.json()['access_token']}"}

    return _login


@pytest.fixture
def change(engine, user):
    """Change the user directly in the database, as SQL by hand would."""

    def _change(**values):
        with Session(engine) as db:
            db.execute(update(User).where(User.id == user).values(**values))
            db.commit()

    return _change


@pytest.fixture
def manage(engine):
    def _manage(*args):
        from app.manage_user import main

        return main(list(args))

    return _manage


def status(client, headers, url=ME):
    return client.get(url, headers=headers).status_code


# ── Ending a session ──────────────────────────────────────────

def test_a_token_stops_working_at_logout_on_every_device(client, login):
    here, there = login(), login()
    assert status(client, here) == status(client, there) == 200
    assert client.post("/api/v1/auth/logout", headers=here).status_code == 200
    assert status(client, here) == status(client, there) == 401
    assert status(client, login()) == 200


def test_a_disabled_user_is_out_at_once(client, login, change):
    headers = login()
    assert status(client, headers) == 200
    change(is_active=False)
    assert status(client, headers) == 401


def test_a_role_change_counts_at_once(client, login, change):
    headers = login()
    assert status(client, headers, "/api/v1/farmers/") == 200
    change(role=UserRole.farmer)
    assert status(client, headers, "/api/v1/farmers/") == 403


def test_a_deleted_user_is_out_at_once(client, login, engine, user):
    headers = login()
    assert status(client, headers) == 200
    with Session(engine) as db:
        db.delete(db.get(User, user))
        db.commit()
    assert status(client, headers) == 401


def test_resetting_the_password_ends_old_sessions(client, login, monkeypatch):
    from app import add_admin

    headers = login()
    answers = [EMAIL, "y"]
    monkeypatch.setattr("builtins.input", lambda prompt="": answers.pop(0))
    monkeypatch.setattr(add_admin, "getpass", lambda prompt="": "another-long-password")
    assert add_admin.main() == 0
    assert status(client, headers) == 401


# ── The command ───────────────────────────────────────────────

def test_command_disables_and_enabling_does_not_revive_a_token(client, login, manage):
    headers = login()
    assert manage("disable", EMAIL.upper()) == 0
    assert status(client, headers) == 401
    assert manage("enable", EMAIL) == 0
    assert status(client, headers) == 401
    assert status(client, login()) == 200


def test_command_changes_the_role_and_logs_out(client, login, manage, engine):
    headers = login()
    assert manage("role", EMAIL, "extension_worker") == 0
    assert status(client, headers) == 401
    with Session(engine) as db:
        assert db.scalar(select(User.role)) == UserRole.extension_worker


def test_command_logs_out(client, login, manage):
    headers = login()
    assert manage("logout", EMAIL) == 0
    assert status(client, headers) == 401


def test_command_reports_an_unknown_user(manage, user, capsys):
    assert manage("disable", "nobody@example.com") == 1
    assert "nobody@example.com" in capsys.readouterr().out


@pytest.mark.parametrize("args", [(), ("role", EMAIL), ("role", EMAIL, "king"), ("sing", EMAIL)])
def test_command_refuses_bad_arguments(manage, args):
    with pytest.raises(SystemExit) as exit_:
        manage(*args)
    assert exit_.value.code == 2


# ── The token itself ──────────────────────────────────────────

def forge(user, key=None, algorithm="HS256", **changes):
    import jwt

    from app.core.time import utcnow

    claims = {"sub": str(user), "ver": 0, "exp": utcnow() + timedelta(minutes=5), **changes}
    claims = {name: value for name, value in claims.items() if value is not None}
    token = jwt.encode(claims, settings.SECRET_KEY if key is None else key, algorithm=algorithm)
    return {"Authorization": f"Bearer {token}"}


def test_a_well_formed_token_is_accepted(client, user):
    assert status(client, forge(user)) == 200


@pytest.mark.parametrize(
    "changes",
    [
        {"ver": None},                 # a token from before this phase
        {"ver": 1},
        {"ver": "0"},
        {"ver": False},
        {"exp": None},
        {"exp": 1},
        {"sub": None},
        {"sub": "not-a-uuid"},
        {"sub": str(uuid.uuid4())},
        {"key": "another-key-that-is-long-enough-to-sign"},
        {"algorithm": "HS512"},
        {"algorithm": "none", "key": ""},
    ],
    ids=str,
)
def test_bad_tokens_get_401(client, user, changes):
    assert status(client, forge(user, **changes)) == 401


def test_tokens_last_as_long_as_the_setting_says(client, login):
    import jwt

    token = login()["Authorization"].removeprefix("Bearer ")
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] == settings.ACCESS_TOKEN_MINUTES * 60
    assert type(settings).model_fields["ACCESS_TOKEN_MINUTES"].default == 480


def test_python_jose_is_gone():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    for name in ("pyproject.toml", "uv.lock", "requirements.txt"):
        assert "python-jose" not in (root / name).read_text(encoding="utf-8")
