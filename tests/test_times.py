"""m5: every time is stored and returned with its time zone (UTC)."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import DateTime, select
from sqlalchemy.orm import Session

from app.models import Base
from app.models.advisory import AdvisoryRequest
from app.models.farmer import Farmer
from app.services.whatsapp import extract_messages
from app.tasks import report_tasks
from fakes import farmer_headers, whatsapp_payload

ROOT = Path(__file__).resolve().parent.parent
PHONE = "+923001234567"
# Built from parts, so this file does not match its own search.
# The deprecated naive calls on datetime. The helper app.core.time.utcnow is fine.
OLD_CALLS = re.compile(r"\.utc" + r"now\(|\.utc" + r"fromtimestamp\(")


def test_no_code_uses_the_deprecated_naive_utc_calls():
    offenders = [
        str(path.relative_to(ROOT))
        for folder in ("app", "tests", "alembic")
        for path in (ROOT / folder).rglob("*.py")
        if OLD_CALLS.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_every_time_column_has_a_time_zone():
    from app.models.types import UTCDateTime

    times, naive = [], []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            kind = getattr(column.type, "impl", column.type)
            if isinstance(kind, DateTime):
                times.append(column)
                if not (kind.timezone and isinstance(column.type, UTCDateTime)):
                    naive.append(f"{table.name}.{column.name}")
    assert len(times) >= 14
    assert naive == []


def test_times_come_back_from_the_database_in_utc(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali"))
        db.commit()
    with Session(engine) as db:
        created = db.execute(select(Farmer.created_at)).scalar_one()
    assert created.utcoffset() == timedelta(0)
    assert abs(datetime.now(UTC) - created) < timedelta(minutes=1)


def test_times_in_other_zones_are_stored_as_utc(engine):
    karachi = datetime(2026, 12, 20, 10, 0, tzinfo=UTC) + timedelta(hours=5)
    karachi = karachi.replace(tzinfo=report_tasks.PAKISTAN_TIME)
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali", created_at=karachi))
        db.commit()
    with Session(engine) as db:
        created = db.execute(select(Farmer.created_at)).scalar_one()
    assert created == datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    assert created.tzinfo is not None


def test_the_api_returns_times_with_their_zone(client, engine, portal_on):
    response = client.get("/api/v1/portal/me", headers=farmer_headers(engine, PHONE))
    created = response.json()["created_at"]
    assert created.endswith("Z") or created.endswith("+00:00")


def test_whatsapp_timestamps_are_utc():
    [message] = extract_messages(whatsapp_payload(type="text", text={"body": "hi"}, timestamp="1700000000"))
    assert message["sent_at"] == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)


def test_a_missing_whatsapp_timestamp_is_now_in_utc():
    [message] = extract_messages(whatsapp_payload())
    assert message["sent_at"].utcoffset() == timedelta(0)


@pytest.fixture
def farmer_with_question(engine):
    with Session(engine) as db:
        db.add(Farmer(phone_number=PHONE, name="Ali"))
        db.flush()
        db.add(
            AdvisoryRequest(
                farmer_phone=PHONE,
                query_text="When to water?",
                channel="web",
                status="completed",
                # 20:00 in UTC is already the next day in Pakistan.
                created_at=datetime(2026, 12, 19, 20, 0, tzinfo=UTC),
            )
        )
        db.commit()


def test_the_weekly_report_shows_dates_in_pakistan_time(engine, farmer_with_question, monkeypatch):
    monkeypatch.setattr(
        report_tasks, "utcnow", lambda: datetime(2026, 12, 20, 21, 0, tzinfo=UTC)
    )
    with Session(engine) as db:
        report = report_tasks.build_farmer_report(db, db.execute(select(Farmer)).scalar_one())
    assert "21 December 2026" in report
    assert "20 Dec: When to water?" in report
