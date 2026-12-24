"""One person's data can be erased completely, and old data after a time (off by default)."""

from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisDown
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.core.time import utcnow
from app.models import Base
from app.models.advisory import AdvisoryRequest, AdvisoryStatus
from app.models.contact import Contact
from app.models.detection import Detection
from app.models.escalation import Escalation
from app.models.farmer import Farmer
from app.models.field import Field
from app.models.user import UserRole
from app.models.whatsapp_message import MessageStatus, WhatsAppMessage
from app.services import erasure
from app.services.agent import memory
from app.tasks import advisory_tasks, retention_tasks
from fakes import farmer_headers, login_headers

ROOT = Path(__file__).resolve().parent.parent
PHONE = "+923001234567"
OTHER = "+923331112222"
TABLES = (AdvisoryRequest, Contact, Detection, Escalation, Farmer, Field, WhatsAppMessage)


def add_person(engine, phone, days_ago=0, registered=True, active=True, case="done",
               message=MessageStatus.answered, advisory=AdvisoryStatus.completed, channel="web"):
    """One row in every table."""
    then = utcnow() - timedelta(days=days_ago)
    with Session(engine) as db:
        question = None
        if registered:
            db.add(Farmer(phone_number=phone, name="Ali", is_active=active,
                          created_at=then, updated_at=then))
            db.flush()
            question = AdvisoryRequest(farmer_phone=phone, status=advisory, channel=channel,
                                       created_at=then, updated_at=then)
            db.add_all([Field(farmer_phone=phone, name="N", crop_type="rice"), question])
            db.flush()
        db.add_all([
            Detection(request_key=phone, farmer_phone=phone, created_at=then,
                      advisory_request_id=question.id if question else None),
            Escalation(request_key=phone, farmer_phone=phone, reason="severe", status=case,
                       handled_at=then if case == "done" else None, created_at=then),
            WhatsAppMessage(message_id=phone, phone=phone, kind="text", sent_at=then,
                            created_at=then, status=message),
            Contact(phone=phone, created_at=then),
        ])
        db.commit()


@pytest.fixture
def count(engine):
    """The number of rows of one phone number in each table that has any."""

    def _count(phone):
        with Session(engine) as db:
            numbers = {}
            for model in TABLES:
                column = next(getattr(model, name) for name in ("farmer_phone", "phone_number", "phone")
                              if hasattr(model, name))
                numbers[model.__tablename__] = db.scalar(
                    select(func.count()).select_from(model).where(column == phone)
                )
        return {name: number for name, number in numbers.items() if number}

    return _count


@pytest.fixture
def admin(engine):
    return login_headers(engine, UserRole.admin)


def erase(client, headers, phone=PHONE):
    return client.delete(f"/api/v1/farmers/{phone}/data", headers=headers)


def test_every_table_with_a_phone_number_is_known():
    """A new table must be added to app/services/erasure.py, and here."""
    with_phone = {
        table.name for table in Base.metadata.tables.values()
        if any("phone" in column.name for column in table.columns)
    }
    # Staff accounts are not farmers' data.
    assert with_phone - {"users"} == {model.__tablename__ for model in TABLES}


# ── One person ────────────────────────────────────────────────

def test_everything_about_one_person_is_erased(client, engine, admin, count, worker_redis):
    add_person(engine, PHONE)
    add_person(engine, OTHER)
    keys = [memory._history_key(PHONE), f"limit:messages:web:{PHONE}", f"login:code:{PHONE}",
            f"gemini:calls:web:{PHONE}:2026-12-24"]
    for key in [*keys, memory._history_key(OTHER)]:
        worker_redis.set(key, "x")

    answer = erase(client, admin, "03001234567")
    assert answer.status_code == 200
    assert answer.json() == {"deleted": {model.__tablename__: 1 for model in TABLES}}
    assert count(PHONE) == {}
    assert len(count(OTHER)) == len(TABLES)
    assert list(worker_redis.values) == [memory._history_key(OTHER)]
    # Again is fine, and finds nothing.
    assert set(erase(client, admin).json()["deleted"].values()) == {0}


def test_someone_who_never_registered_can_be_erased(client, engine, admin, count):
    add_person(engine, PHONE, registered=False)
    assert erase(client, admin).status_code == 200
    assert count(PHONE) == {}


def test_an_erased_farmer_is_logged_out(client, engine, admin, portal_on):
    session = farmer_headers(engine, PHONE)
    erase(client, admin)
    assert client.get("/api/v1/portal/me", headers=session).status_code == 401


def test_only_admins_erase(client, engine, count):
    add_person(engine, PHONE)
    worker = login_headers(engine, UserRole.extension_worker)
    assert erase(client, worker).status_code == 403
    assert len(count(PHONE)) == len(TABLES)


def test_not_while_a_whatsapp_message_is_answered(client, engine, admin, count, worker_redis):
    add_person(engine, PHONE)
    worker_redis.set(advisory_tasks.lock_key(PHONE), "the worker")
    assert erase(client, admin).status_code == 409
    assert len(count(PHONE)) == len(TABLES)
    assert worker_redis.get(advisory_tasks.lock_key(PHONE)) == "the worker"


def test_not_while_a_web_question_is_answered(client, engine, admin, count, worker_redis):
    add_person(engine, PHONE, advisory=AdvisoryStatus.processing)
    worker_redis.set(memory._history_key(PHONE), "x")
    assert erase(client, admin).status_code == 409
    assert len(count(PHONE)) == len(TABLES)
    # Nothing is half done, and the lock is free again.
    assert list(worker_redis.values) == [memory._history_key(PHONE)]


def test_a_dead_whatsapp_job_does_not_stop_it(client, engine, admin, count):
    add_person(engine, PHONE, advisory=AdvisoryStatus.processing, channel="whatsapp",
               message=MessageStatus.processing)
    assert erase(client, admin).status_code == 200
    assert count(PHONE) == {}


def test_a_redis_failure_is_not_called_a_success(client, engine, admin, worker_redis, monkeypatch):
    add_person(engine, PHONE)

    def down(match):
        raise RedisDown("down")

    monkeypatch.setattr(worker_redis, "scan_iter", down)
    assert erase(client, admin).status_code == 503


def test_the_log_has_no_phone(client, engine, admin, caplog):
    add_person(engine, PHONE)
    erase(client, admin)
    assert "erased the data of one person" in caplog.text
    assert "1234567" not in caplog.text


# ── Old rows ──────────────────────────────────────────────────

def test_retention_is_off_by_default(engine, count):
    assert Settings.model_fields["RETENTION_DAYS"].default == 0
    add_person(engine, PHONE, days_ago=5000, active=False)
    assert retention_tasks.delete_old_data() == {"status": "off"}
    assert len(count(PHONE)) == len(TABLES)


@pytest.mark.parametrize("days", [1, 29, -5])
def test_a_dangerously_short_time_is_refused(days):
    with pytest.raises(ValidationError):
        Settings(RETENTION_DAYS=days)


@pytest.fixture
def one_year(monkeypatch):
    monkeypatch.setattr(settings, "RETENTION_DAYS", 365)


def test_old_rows_go_and_the_active_farmer_stays(engine, count, one_year):
    add_person(engine, PHONE, days_ago=366)
    add_person(engine, OTHER, days_ago=364)
    result = retention_tasks.delete_old_data()
    assert result["status"] == "done"
    assert count(PHONE) == {"farmers": 1, "fields": 1, "contacts": 1}
    assert len(count(OTHER)) == len(TABLES)


def test_a_farmer_deactivated_long_ago_goes_completely(engine, count, one_year):
    @event.listens_for(engine, "connect")
    def like_postgres(connection, _record):
        # SQLite deletes the fields of a deleted farmer only if it is told to.
        connection.execute("PRAGMA foreign_keys=ON")

    add_person(engine, PHONE, days_ago=366, active=False)
    retention_tasks.delete_old_data()
    assert count(PHONE) == {}


def test_an_unregistered_person_who_stopped_writing_goes(engine, count, one_year):
    add_person(engine, PHONE, days_ago=366, registered=False)
    retention_tasks.delete_old_data()
    assert count(PHONE) == {}


def test_unfinished_work_stays(engine, count, one_year):
    add_person(engine, PHONE, days_ago=366, case="open", message=MessageStatus.queued,
               advisory=AdvisoryStatus.pending)
    retention_tasks.delete_old_data()
    assert set(count(PHONE)) == {
        "farmers", "fields", "contacts", "escalations", "whatsapp_messages", "advisory_requests",
    }


def test_many_rows_go_in_batches(engine, one_year, monkeypatch):
    monkeypatch.setattr(erasure, "BATCH", 2)
    for i in range(5):
        add_person(engine, f"+9230000000{i:02}", days_ago=400, registered=False)
    assert retention_tasks.delete_old_data()["whatsapp_messages"] == 5


def test_it_stops_in_time(engine, one_year, monkeypatch):
    monkeypatch.setattr(retention_tasks, "WORK_SECONDS", -1)
    add_person(engine, PHONE, days_ago=400)
    assert retention_tasks.delete_old_data()["status"] == "more"


# ── Backups ───────────────────────────────────────────────────

def test_the_backup_scripts_use_the_image_of_the_stack_and_keep_the_real_data_safe():
    check = (ROOT / "scripts/check_backup.sh").read_text(encoding="utf-8")
    backup = (ROOT / "scripts/backup.sh").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "postgres:17-alpine" in check and "image: postgres:17-alpine" in compose
    assert "--network none" in check
    # The real database is only read.
    assert "docker compose exec -T postgres pg_dump" in backup
    for dangerous in ("dropdb", "DROP ", "down --volumes", "volume rm", "docker compose"):
        assert dangerous not in check
        assert dangerous == "docker compose" or dangerous not in backup
