"""Admins disable and enable accounts through the API, not only with the command."""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.user import User, UserRole
from fakes import login_headers

USERS = "/api/v1/auth/users"
ME = "/api/v1/auth/me"


@pytest.fixture
def admin(engine):
    return login_headers(engine, UserRole.admin)


@pytest.fixture
def worker(engine):
    return login_headers(engine, UserRole.extension_worker)


def id_of(engine, email):
    with Session(engine) as db:
        return db.scalar(select(User.id).where(User.email == email))


@pytest.fixture
def worker_id(engine, worker):
    return id_of(engine, "extension_worker@example.com")


def test_the_list_shows_every_account_without_the_password(client, admin, worker):
    rows = client.get(USERS, headers=admin).json()
    assert [row["email"] for row in rows] == ["admin@example.com", "extension_worker@example.com"]
    assert not any("password" in key for row in rows for key in row)
    assert len(client.get(f"{USERS}?limit=1", headers=admin).json()) == 1


def test_a_disabled_user_is_out_at_once(client, admin, worker, worker_id):
    assert client.get(ME, headers=worker).status_code == 200
    answer = client.post(f"{USERS}/{worker_id}/disable", headers=admin)
    assert (answer.status_code, answer.json()["is_active"]) == (200, False)
    assert client.get(ME, headers=worker).status_code == 401


def test_enabling_does_not_bring_back_an_old_session(client, admin, worker, worker_id):
    client.post(f"{USERS}/{worker_id}/disable", headers=admin)
    answer = client.post(f"{USERS}/{worker_id}/enable", headers=admin)
    assert (answer.status_code, answer.json()["is_active"]) == (200, True)
    assert client.get(ME, headers=worker).status_code == 401


def test_an_admin_cannot_disable_their_own_account(client, engine, admin):
    own = id_of(engine, "admin@example.com")
    assert client.post(f"{USERS}/{own}/disable", headers=admin).status_code == 409
    assert client.get(ME, headers=admin).status_code == 200


def test_extension_workers_cannot_manage_users(client, engine, admin, worker):
    admin_id = id_of(engine, "admin@example.com")
    assert client.get(USERS, headers=worker).status_code == 403
    for action in ("disable", "enable"):
        assert client.post(f"{USERS}/{admin_id}/{action}", headers=worker).status_code == 403


@pytest.mark.parametrize("who, status", [("not-a-uuid", 422), (uuid.uuid4(), 404)])
def test_unknown_users(client, admin, who, status):
    for action in ("disable", "enable"):
        assert client.post(f"{USERS}/{who}/{action}", headers=admin).status_code == status
