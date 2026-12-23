"""A new farmer is saved before their field, which points at them.

SQLAlchemy knows this from the Field.farmer relationship. Without one it sorts by
class name, which is right today only because "farmer" comes before "field".
SQLite does not check foreign keys unless asked, so the other tests would not notice.
"""

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.models import Base
from app.models.farmer import Farmer
from app.models.field import Field

PHONE = "+923001234567"


@pytest.fixture
def strict_engine(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'fk.db').as_posix()}")

    @event.listens_for(engine, "connect")
    def check_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_the_order_is_declared_and_not_luck():
    targets = {r.mapper.class_ for r in Field.__mapper__.relationships}
    assert Farmer in targets


def test_a_farmer_and_a_field_saved_together(strict_engine):
    with Session(strict_engine) as db:
        db.add(Field(farmer_phone=PHONE, name="Main Field", crop_type="wheat"))
        db.add(Farmer(phone_number=PHONE, name="Ali"))
        db.commit()


def test_the_agent_registers_a_new_farmer(strict_engine, monkeypatch):
    from app.core import sync_db
    from app.services import advisory_agent

    monkeypatch.setattr(sync_db, "engine", strict_engine)
    tools = {t.name: t for t in advisory_agent._build_tools(
        PHONE, None, None, None, None, None, lambda: None
    )}
    answer = tools["save_farmer_profile"].invoke(
        {"name": "Ali", "district": "Lahore", "crop_type": "wheat"}
    )
    assert "Cannot" not in answer and "failed" not in answer.lower()
    with Session(strict_engine) as db:
        assert db.query(Field).count() == db.query(Farmer).count() == 1
