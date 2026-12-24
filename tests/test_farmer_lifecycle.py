"""m2, m7, m6: deleting deactivates, registering again reactivates, and lists are paginated."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import create_registration_token
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.user import UserRole
from fakes import SqlLog, farmer_headers, login_headers

PHONE = "+923001234567"


@pytest.fixture
def admin(engine):
    return login_headers(engine, UserRole.admin)


@pytest.fixture
def worker(engine):
    return login_headers(engine, UserRole.extension_worker)


@pytest.fixture
def farmer(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali", district="Lahore"))
        db.flush()
        db.add(Field(farmer_phone=PHONE, name="North", crop_type="wheat"))
        db.add(
            AdvisoryRequest(
                farmer_phone=PHONE,
                query_text="old question",
                channel="web",
                status=AdvisoryStatus.completed,
            )
        )
        db.commit()


def load(engine):
    with Session(engine) as db:
        farmer = db.execute(select(Farmer)).scalar_one()
        fields = db.execute(select(Field.is_active)).scalars().all()
        advisories = db.execute(select(AdvisoryRequest.id)).scalars().all()
        return farmer, fields, advisories


def delete(client, headers, phone=PHONE):
    return client.delete(f"/api/v1/farmers/{phone}", headers=headers)


# ── Deleting ──────────────────────────────────────────────────

def test_extension_workers_cannot_delete_a_farmer(client, engine, farmer, worker):
    assert delete(client, worker).status_code == 403
    farmer_row, fields, _ = load(engine)
    assert farmer_row.is_active and fields == [True]


def test_deleting_deactivates_and_keeps_the_history(client, engine, farmer, admin):
    assert delete(client, admin).status_code == 204
    farmer_row, fields, advisories = load(engine)
    assert farmer_row.is_active is False
    assert fields == [False]
    assert len(advisories) == 1


def test_deleting_twice_is_fine_and_an_unknown_phone_is_404(client, farmer, admin):
    assert delete(client, admin).status_code == 204
    assert delete(client, admin).status_code == 204
    assert delete(client, admin, "+923009999999").status_code == 404


def test_deleting_accepts_any_form_of_the_phone(client, engine, farmer, admin):
    assert delete(client, admin, "03001234567").status_code == 204
    assert load(engine)[0].is_active is False


def test_a_deleted_farmer_disappears_from_the_lists(client, farmer, admin):
    delete(client, admin)
    assert client.get("/api/v1/farmers/", headers=admin).json() == []
    assert client.get("/api/v1/dashboard/farmers", headers=admin).json() == []


# ── Registering again ─────────────────────────────────────────

def register(client, name="Ali Raza"):
    return client.post(
        "/api/v1/portal/me",
        json={"name": name, "district": "Kasur"},
        headers={"Authorization": f"Bearer {create_registration_token(PHONE)}"},
    )


def test_a_deleted_farmer_can_register_again_as_the_same_farmer(
    client, engine, farmer, admin, portal_on
):
    old_id = load(engine)[0].id
    old_session = farmer_headers(engine, PHONE)
    assert register(client).status_code == 409
    delete(client, admin)

    response = register(client)
    assert response.status_code == 201
    assert response.json()["farmer"]["is_active"] is True

    farmer_row, fields, advisories = load(engine)
    assert farmer_row.id == old_id
    assert (farmer_row.name, farmer_row.district) == ("Ali Raza", "Kasur")
    assert fields == [False]          # old fields stay closed
    assert len(advisories) == 1

    # Deactivating ended the old session for good.
    assert client.get("/api/v1/portal/me", headers=old_session).status_code == 401
    new = {"Authorization": f"Bearer {response.json()['access_token']}"}
    assert client.get("/api/v1/portal/me", headers=new).json()["name"] == "Ali Raza"


def test_registering_twice_at_once_is_409_not_500(client, engine, portal_on, monkeypatch):
    """The second insert loses the race on the unique phone."""
    from app.api.routes import portal as route

    async def find_nothing(db, phone):
        # Another request registers the same phone between our check and insert.
        with Session(engine) as other:
            other.add(Farmer(phone_number=phone, name="Other"))
            other.commit()
        return None

    monkeypatch.setattr(route, "_find_farmer", find_nothing)
    assert register(client).status_code == 409


# ── Pagination ────────────────────────────────────────────────

@pytest.fixture
def many(engine):
    """Five farmers; farmer i has i fields and i advisories this week, plus one old one."""
    now = datetime.now(UTC)
    with Session(engine) as db:
        for i in range(5):
            phone = f"+92300000000{i}"
            db.add(Farmer(phone_number=phone, name=f"F{i}", created_at=now + timedelta(minutes=i)))
            db.flush()
            for j in range(i):
                db.add(Field(farmer_phone=phone, name=f"Field {j}", crop_type="rice"))
                db.add(AdvisoryRequest(farmer_phone=phone, channel="web", created_at=now))
            db.add(Field(farmer_phone=phone, name="Closed", crop_type="rice", is_active=False))
            db.add(
                AdvisoryRequest(
                    farmer_phone=phone, channel="web", created_at=now - timedelta(days=30)
                )
            )
        db.commit()


def names(response):
    assert response.status_code == 200
    return [row["name"] for row in response.json()]


def test_farmer_list_is_paginated_newest_first(client, many, admin):
    def get(query):
        return client.get(f"/api/v1/farmers/{query}", headers=admin)

    assert names(get("")) == ["F4", "F3", "F2", "F1", "F0"]
    assert names(get("?limit=2")) == ["F4", "F3"]
    assert names(get("?limit=2&offset=2")) == ["F2", "F1"]
    assert names(get("?offset=5")) == []
    assert get("?limit=0").status_code == 422
    assert get("?limit=201").status_code == 422


def test_dashboard_farmers_are_paginated_with_correct_counts(client, many, admin):
    response = client.get("/api/v1/dashboard/farmers?limit=3&offset=1", headers=admin)
    rows = {row["name"]: row for row in response.json()}
    assert list(rows) == ["F3", "F2", "F1"]
    for i in (3, 2, 1):
        assert rows[f"F{i}"]["total_fields"] == i
        assert rows[f"F{i}"]["advisories_this_week"] == i


def test_dashboard_counts_do_not_send_every_phone_in_one_list(client, many, admin):
    with SqlLog() as log:
        client.get("/api/v1/dashboard/farmers", headers=admin)
    assert not [s for s in log.statements if " IN (" in s.upper()]
