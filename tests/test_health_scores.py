"""C4: the old health scores were invented, so nothing may show or use them.

Phase 4 dropped the score columns. The API keeps the response fields, as null
or "unknown", because the frontends read them.
"""

import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from app.core.security import create_access_token
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.user import User, UserRole
from app.services import advisory_agent

PHONE = "+923001234567"
OLD_SCORE = 0.2345
WEATHER = {
    "temperature_c": 39.0,
    "humidity_pct": 25.0,
    "precipitation_mm": 0.0,
    "wind_speed_kmh": 8.0,
    "forecast_rain_mm": [0.0, 1.5, 0.0],
    "forecast_temp_max": [40.0, 41.0, 39.0],
}


@pytest.fixture
def field_id(engine):
    """A farmer with one located field."""
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Test Farmer"))
        db.flush()
        field = Field(
            farmer_phone=PHONE,
            name="Main Field",
            crop_type="wheat",
            latitude=31.5,
            longitude=74.3,
        )
        db.add(field)
        db.commit()
        return str(field.id)


@pytest.fixture
def get(client, engine, field_id):
    """GET a path as an extension worker."""
    with Session(engine) as db:
        user = User(
            email="worker@example.com",
            hashed_password="unused",
            role=UserRole.extension_worker,
        )
        db.add(user)
        db.commit()
        token = create_access_token({"sub": str(user.id), "role": user.role})

    def _get(path):
        response = client.get(
            f"/api/v1{path}", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200
        assert str(OLD_SCORE) not in response.text
        assert "2021-03-04" not in response.text
        return response.json()

    return _get


def pick(data, *names):
    return {name: data[name] for name in names}


# ── API ───────────────────────────────────────────────────────

def test_stats_have_no_scores(get):
    stats = get("/dashboard/stats")
    assert stats == {
        "total_farmers": 1,
        "total_fields": 1,
        "advisories_this_week": 0,
        "fields_poor_health": None,
        "avg_ndvi": None,
    }


def test_stats_cached_before_the_update_are_not_returned(get, redis):
    redis.values["dashboard:stats"] = json.dumps(
        {"fields_poor_health": 1, "avg_ndvi": OLD_SCORE}
    )
    assert get("/dashboard/stats")["avg_ndvi"] is None


def test_stats_are_still_cached(get, redis):
    first = get("/dashboard/stats")
    assert json.dumps(first) in redis.values.values()
    assert get("/dashboard/stats") == first


def test_farmer_list_has_no_scores(get):
    [farmer] = get("/dashboard/farmers")
    assert farmer["total_fields"] == 1
    assert pick(farmer, "avg_ndvi", "health_status") == {
        "avg_ndvi": None,
        "health_status": "unknown",
    }


def test_farmer_detail_and_map_have_no_scores(get):
    [detail] = get(f"/dashboard/farmers/{PHONE}")["fields"]
    [on_map] = get("/dashboard/field-health")
    for field in (detail, on_map):
        assert pick(field, "ndvi_score", "health_status", "ndvi_updated_at") == {
            "ndvi_score": None,
            "health_status": "unknown",
            "ndvi_updated_at": None,
        }


def test_map_is_sorted_by_newest_field_not_by_score(get, engine):
    with Session(engine) as db:
        for name, year in (("Old", 2020), ("New", 2099)):
            db.add(
                Field(
                    farmer_phone=PHONE,
                    name=name,
                    crop_type="wheat",
                    latitude=31.5,
                    longitude=74.3,
                    created_at=datetime(year, 1, 1, tzinfo=UTC),
                )
            )
        db.commit()
    names = [field["field_name"] for field in get("/dashboard/field-health")]
    assert names == ["New", "Main Field", "Old"]


def test_fields_endpoints_have_no_scores(get, field_id):
    [listed] = get(f"/fields/farmer/{PHONE}")
    for field in (listed, get(f"/fields/{field_id}")):
        assert field["id"] == field_id
        assert pick(field, "ndvi_score", "ndvi_updated_at") == {
            "ndvi_score": None,
            "ndvi_updated_at": None,
        }


def test_new_field_keeps_the_same_response_fields(client, field_id, portal_on):
    response = client.post(
        "/api/v1/fields/",
        json={"farmer_phone": PHONE, "name": "Second", "crop_type": "rice"},
    )
    assert response.status_code == 201
    assert pick(response.json(), "ndvi_score", "ndvi_updated_at") == {
        "ndvi_score": None,
        "ndvi_updated_at": None,
    }


# ── Agent ─────────────────────────────────────────────────────

@pytest.fixture
def tools(field_id, monkeypatch):
    monkeypatch.setattr(
        advisory_agent, "get_weather_for_field", lambda lat, lng: dict(WEATHER)
    )
    built = advisory_agent._build_tools(PHONE, None, None, None, None, None)
    return {tool.name: tool for tool in built}


def weather_tool(tools):
    [name] = [name for name in tools if "weather" in name]
    return tools[name]


def test_weather_tool_returns_only_weather_and_crop(tools):
    result = json.loads(weather_tool(tools).invoke({}))
    assert result == {"weather": WEATHER, "crop_type": "wheat"}


def test_weather_tool_does_not_change_the_field(tools, engine, field_id):
    def snapshot():
        with Session(engine) as db:
            field = db.get(Field, uuid.UUID(field_id))
            return {c.name: getattr(field, c.name) for c in Field.__table__.columns}

    before = snapshot()
    weather_tool(tools).invoke({})
    assert snapshot() == before


def test_the_score_columns_are_gone():
    assert not {"ndvi_score", "ndvi_updated_at"} & set(Field.__table__.columns.keys())


def test_profile_tool_does_not_return_the_score(tools):
    profile = tools["get_farmer_profile"].invoke({})
    assert json.loads(profile)["crop_type"] == "wheat"
    assert "ndvi" not in profile.lower()


def test_no_tool_offers_a_health_score(tools):
    for tool in tools.values():
        text = f"{tool.name} {tool.description}".lower()
        assert "ndvi" not in text
        assert "health" not in text


def test_prompt_says_there_is_no_health_measurement():
    prompt = advisory_agent._build_system_prompt(PHONE, None)
    assert "no satellite or field health measurement" in prompt
    assert "get_weather_and_field_health" not in prompt
