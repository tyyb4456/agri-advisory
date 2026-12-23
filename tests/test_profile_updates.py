"""m9, m10, M9: the agent changes one profile detail at a time, and only to valid values."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.farmer import Farmer
from app.models.field import Field
from app.services.agent import tools as agent_tools

PHONE = "+923001234567"
NEW_PHONE = "+923007654321"


@pytest.fixture
def registered(engine):
    with Session(engine) as db:
        db.add(
            Farmer(
                phone_number=PHONE,
                name="Ali",
                district="Lahore",
                village="Kot",
                crop_profile={"crops": ["cotton"], "area_ha": 2.0},
            )
        )
        db.flush()
        db.add(
            Field(
                farmer_phone=PHONE,
                name="Main Field",
                crop_type="cotton",
                area_ha=2.0,
                latitude=31.5,
                longitude=74.3,
                soil_type="loam",
            )
        )
        db.commit()


def tools(phone=PHONE):
    return {tool.name: tool for tool in agent_tools.build_tools(phone)}


def save(phone=PHONE, **values):
    return tools(phone)["save_farmer_profile"].invoke(values)


def state(engine, phone=PHONE):
    with Session(engine) as db:
        farmer = db.execute(select(Farmer).where(Farmer.phone_number == phone)).scalar_one_or_none()
        field = db.execute(
            select(Field).where(Field.farmer_phone == phone, Field.is_active == True)
        ).scalars().first()
        if farmer is None:
            return None
        return {
            "name": farmer.name,
            "district": farmer.district,
            "village": farmer.village,
            "crop_profile": farmer.crop_profile,
            "field": None if field is None else {
                "crop_type": field.crop_type,
                "area_ha": field.area_ha,
                "latitude": field.latitude,
                "longitude": field.longitude,
                "soil_type": field.soil_type,
            },
        }


BEFORE = {
    "name": "Ali",
    "district": "Lahore",
    "village": "Kot",
    "crop_profile": {"crops": ["cotton"], "area_ha": 2.0},
    "field": {
        "crop_type": "cotton",
        "area_ha": 2.0,
        "latitude": 31.5,
        "longitude": 74.3,
        "soil_type": "loam",
    },
}


def after(**changes):
    expected = {**BEFORE, "field": dict(BEFORE["field"])}
    for key, value in changes.items():
        if key in ("crop_profile", "name", "district", "village"):
            expected[key] = value
        else:
            expected["field"][key] = value
    return expected


# ── One detail at a time ──────────────────────────────────────

def test_changing_only_the_crop_keeps_the_area(engine, registered):
    assert "saved" in save(crop_type="wheat").lower()
    assert state(engine) == after(
        crop_type="wheat", crop_profile={"crops": ["wheat"], "area_ha": 2.0}
    )


def test_changing_only_the_area_keeps_the_crop(engine, registered):
    assert "saved" in save(area_ha=3.5).lower()
    assert state(engine) == after(
        area_ha=3.5, crop_profile={"crops": ["cotton"], "area_ha": 3.5}
    )


def test_changing_only_the_district_keeps_everything_else(engine, registered):
    assert "saved" in save(district="Multan").lower()
    assert state(engine) == after(district="Multan")


def test_changing_only_the_name_keeps_everything_else(engine, registered):
    assert "saved" in save(name="Ali Raza").lower()
    assert state(engine) == after(name="Ali Raza")


def test_a_new_farmer_still_needs_name_district_and_crop(engine):
    reply = save(NEW_PHONE, name="Bilal")
    assert "cannot save" in reply.lower()
    assert state(engine, NEW_PHONE) is None

    assert "saved" in save(NEW_PHONE, name="Bilal", district="Kasur", crop_type="rice").lower()
    assert state(engine, NEW_PHONE)["crop_profile"] == {"crops": ["rice"], "area_ha": None}


def test_a_deactivated_farmer_who_onboards_again_is_active(engine, registered):
    with Session(engine) as db:
        db.execute(select(Farmer)).scalar_one().is_active = False
        db.commit()
    assert "saved" in save(name="Ali", district="Lahore", crop_type="wheat").lower()
    with Session(engine) as db:
        assert db.execute(select(Farmer)).scalar_one().is_active is True


# ── Invalid values ────────────────────────────────────────────

@pytest.mark.parametrize(
    "values",
    [
        {"crop_type": "gandum/unicorn"},
        {"area_ha": -5},
        {"area_ha": 0},
        {"name": "x" * 101},
        {"district": "x" * 101},
        {"soil_type": "x" * 51},
        {"preferred_language": "klingon"},
    ],
)
def test_invalid_values_are_refused_and_nothing_changes(engine, registered, values):
    reply = save(**values)
    assert "cannot save" in reply.lower()
    assert state(engine) == BEFORE


def test_the_refusal_tells_the_model_the_crop_choices(registered):
    reply = save(crop_type="gandum")
    for crop in ("wheat", "cotton", "rice", "sugarcane", "maize", "other"):
        assert crop in reply


def test_a_crop_name_in_capitals_is_accepted(engine, registered):
    save(crop_type="Wheat")
    assert state(engine)["field"]["crop_type"] == "wheat"


def test_the_model_cannot_set_the_location():
    """Code saves the location that was shared, see test_agent_turn.py."""
    assert not {"latitude", "longitude"} & set(tools()["save_farmer_profile"].args)


def test_the_tool_description_says_details_can_change_one_at_a_time():
    description = tools()["save_farmer_profile"].description.lower()
    assert "only the details" in description
