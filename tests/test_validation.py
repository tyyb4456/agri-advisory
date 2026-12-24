"""M9: bad input is refused with a 4xx and never stored, and never causes a 500."""


import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import create_registration_token
from app.models.advisory import AdvisoryRequest
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.user import UserRole
from app.services.whatsapp import extract_messages
from fakes import WEBHOOK, farmer_headers, login_headers, sign, whatsapp_payload

PHONE = "+923001234567"


@pytest.fixture
def admin(engine):
    return login_headers(engine, UserRole.admin)


@pytest.fixture
def farmer(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.commit()


def farmers(engine):
    with Session(engine) as db:
        return db.execute(select(Farmer.phone_number)).scalars().all()


def fields(engine):
    with Session(engine) as db:
        return db.execute(select(Field)).scalars().all()


# ── Phone numbers ─────────────────────────────────────────────

@pytest.mark.parametrize(
    "raw",
    [
        "+923001234567",
        "+92 300-123 4567",
        "+92 (300) 123.4567",
        "0092 300 1234567",
        "03001234567",
        "923001234567",     # WhatsApp's format, without the +
        " 923001234567",    # a + in a query string arrives as a space
    ],
)
def test_phone_numbers_are_normalised_to_one_form(raw):
    from app.schemas.types import normalize_phone

    assert normalize_phone(raw) == PHONE


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "abc", "+0123456789", "12345", "+92300123456789012345", "+92 300 abc 4567"],
)
def test_impossible_phone_numbers_are_refused(raw):
    from app.schemas.types import normalize_phone

    with pytest.raises(ValueError):
        normalize_phone(raw)


def test_whatsapp_numbers_keep_their_current_form():
    # The phone links farmers, fields, advisories and messages: no farmer may split.
    [message] = extract_messages(whatsapp_payload(phone=PHONE))
    assert message["from_number"] == PHONE


def test_a_whatsapp_sender_that_is_not_a_phone_number_is_skipped():
    payload = whatsapp_payload(phone="+923001234567")
    payload["entry"][0]["changes"][0]["value"]["messages"][0]["from"] = "not-a-number"
    assert extract_messages(payload) == []


# ── Farmers ───────────────────────────────────────────────────

@pytest.mark.parametrize(
    "change",
    [
        {"name": ""},
        {"name": "x" * 101},
        {"village": "x" * 101},
        {"district": "x" * 101},
        {"preferred_language": "xx"},
        {"crop_profile": {"crops": ["gandum/unicorn"]}},
        {"crop_profile": {"crops": ["wheat"], "area_ha": -5}},
        {"crop_profile": "wheat"},
    ],
)
def test_bad_farmer_details_are_refused(client, engine, portal_on, change):
    body = {"name": "Ali", **change}
    headers = {"Authorization": f"Bearer {create_registration_token(PHONE)}"}
    response = client.post("/api/v1/portal/me", json=body, headers=headers)
    assert response.status_code == 422
    assert farmers(engine) == []


def test_good_farmer_details_are_stored_cleaned(client, engine, portal_on):
    body = {
        "name": "  Ali  ",
        "preferred_language": "en",
        "crop_profile": {"crops": ["Wheat"], "area_ha": 2.5},
    }
    headers = {"Authorization": f"Bearer {create_registration_token(PHONE)}"}
    response = client.post("/api/v1/portal/me", json=body, headers=headers)
    assert response.status_code == 201
    saved = response.json()["farmer"]
    assert (saved["name"], saved["phone_number"]) == ("Ali", PHONE)
    assert saved["crop_profile"] == {"crops": ["wheat"], "area_ha": 2.5}


@pytest.mark.parametrize("change", [
    {"name": None}, {"name": " "}, {"preferred_language": None}, {"district": "x" * 101},
])
def test_bad_profile_changes_are_refused(client, engine, farmer, portal_on, change):
    headers = farmer_headers(engine, PHONE)
    assert client.patch("/api/v1/portal/me", json=change, headers=headers).status_code == 422


# ── Fields ────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "change",
    [
        {"latitude": 999, "longitude": 74.3},
        {"latitude": 31.5, "longitude": -500},
        {"latitude": 31.5},                      # one without the other
        {"area_ha": -5},
        {"area_ha": 0},
        {"area_ha": 1_000_000},
        {"crop_type": "gandum/unicorn"},
        {"name": "x" * 101},
        {"soil_type": "x" * 51},
    ],
)
def test_bad_field_details_are_refused(client, engine, farmer, portal_on, change):
    body = {"name": "North", "crop_type": "wheat", **change}
    headers = farmer_headers(engine, PHONE)
    response = client.post("/api/v1/portal/fields", json=body, headers=headers)
    assert response.status_code == 422
    assert fields(engine) == []


@pytest.mark.parametrize("change", [
    {"latitude": 31.5}, {"latitude": 31.5, "longitude": None}, {"name": None},
    {"crop_type": None}, {"crop_type": "gold"}, {"area_ha": -1},
])
def test_bad_field_changes_are_refused(client, engine, farmer, portal_on, change):
    with Session(engine) as db:
        db.add(Field(farmer_phone=PHONE, name="North", crop_type="wheat", latitude=1, longitude=2))
        db.commit()
    [field] = fields(engine)
    url = f"/api/v1/portal/fields/{field.id}"
    assert client.patch(url, json=change, headers=farmer_headers(engine)).status_code == 422
    [same] = fields(engine)
    assert (same.name, same.latitude, same.longitude) == ("North", 1, 2)


# ── Questions ─────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["", "   ", "x" * 2001])
def test_bad_questions_are_refused(client, engine, farmer, portal_on, text):
    response = client.post(
        "/api/v1/portal/advisories", json={"query_text": text}, headers=farmer_headers(engine)
    )
    assert response.status_code == 422
    with Session(engine) as db:
        assert db.execute(select(AdvisoryRequest)).first() is None


# ── IDs and limits ────────────────────────────────────────────

@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/fields/not-a-uuid",
        "/api/v1/advisory/?limit=-1",
        "/api/v1/advisory/?limit=0",
        "/api/v1/advisory/?limit=100000",
        "/api/v1/advisory/?offset=-1",
        "/api/v1/advisory/?days=-1",
        "/api/v1/advisory/?status=bogus",
        "/api/v1/advisory/?channel=fax",
        "/api/v1/dashboard/advisories/recent?limit=-1",
        "/api/v1/dashboard/advisories/recent?limit=100000",
        "/api/v1/farmers/?limit=-1",
        "/api/v1/farmers/not-a-phone",
        "/api/v1/fields/farmer/not-a-phone",
        "/api/v1/dashboard/farmers/not-a-phone",
        "/api/v1/dashboard/farmers?limit=-1",
    ],
)
def test_bad_ids_and_limits_from_staff_are_refused(client, admin, path):
    assert client.get(path, headers=admin).status_code == 422


def test_deleting_a_field_with_a_bad_id_is_refused(client, admin):
    assert client.delete("/api/v1/fields/not-a-uuid", headers=admin).status_code == 422


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/portal/advisories/not-a-uuid",
        "/api/v1/portal/advisories?limit=-1",
        "/api/v1/portal/advisories?limit=51",
    ],
)
def test_bad_ids_and_limits_on_the_portal_are_refused(client, engine, farmer, portal_on, path):
    assert client.get(path, headers=farmer_headers(engine)).status_code == 422


# ── Webhook ───────────────────────────────────────────────────

def verify(client, **params):
    query = {"hub.mode": "subscribe", "hub.verify_token": "test-verify"}
    return client.get(WEBHOOK, params={**query, **params})


def test_a_non_numeric_challenge_is_echoed(client):
    response = verify(client, **{"hub.challenge": "abc-123"})
    assert (response.status_code, response.text) == (200, "abc-123")


def test_a_missing_or_huge_challenge_is_refused(client):
    assert verify(client).status_code == 400
    assert verify(client, **{"hub.challenge": "x" * 1000}).status_code == 400


@pytest.mark.parametrize("body", [b"[]", b'"text"', b"42", b"null", b'{"entry": "x"}'])
def test_signed_json_of_the_wrong_shape_is_not_a_500(client, body):
    response = client.post(WEBHOOK, content=body, headers={"X-Hub-Signature-256": sign(body)})
    assert response.status_code == 200


def test_a_bad_location_from_whatsapp_is_not_stored_as_a_location():
    payload = whatsapp_payload(type="location", location={"latitude": 999, "longitude": 74})
    [message] = extract_messages(payload)
    assert message["kind"] == "unsupported"
    assert message["latitude"] is None


# ── Every route ───────────────────────────────────────────────

GARBAGE = "x" * 300


def routes():
    from app.main import app

    return sorted(
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    )


@pytest.mark.parametrize("method, path", routes())
def test_no_route_answers_bad_input_with_a_500(
    client, engine, admin, farmer, portal_on, monkeypatch, method, path
):
    import re

    from app.core import health

    async def ready():
        return True

    # Its 503 is about the servers and not the input; see test_ready.py.
    monkeypatch.setattr(health, "is_ready", ready)

    url = re.sub(r"\{[^}]+\}", GARBAGE, path)
    tries = [
        dict(params={"limit": "-1", "offset": "abc", "days": "x", "phone": GARBAGE}),
        dict(json=[1, 2]),
        dict(json={"farmer_phone": GARBAGE, "phone_number": GARBAGE, "name": GARBAGE, "code": GARBAGE}),
        dict(content=b"\xff\xfe not json", headers={"Content-Type": "application/json"}),
        dict(data={"farmer_phone": GARBAGE}, files={"image": ("a.jpg", b"x" * 100, "image/jpeg")}),
    ]
    who = farmer_headers(engine) if "/portal/" in path else admin
    if (method, path) == ("POST", "/api/v1/portal/me"):
        who = {"Authorization": f"Bearer {create_registration_token(PHONE)}"}
    for extra in tries:
        headers = {**who, **extra.pop("headers", {})}
        response = client.request(method, url, headers=headers, **extra)
        assert response.status_code < 500, (method, url, extra, response.text)
