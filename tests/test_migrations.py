"""Migrations match the models and can be undone.

The SQLite tests run on every test run. The Postgres test runs the whole chain on
an empty database, and only when MIGRATION_TEST_DATABASE_URL is set.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.models import Base, WhatsAppMessage

ROOT = Path(__file__).resolve().parent.parent
PHASE3 = ROOT / "alembic/versions/7c4e2a9b1f30_phase3_whatsapp_messages.py"
PHASE4_REVISION = "3b8f6d2a9c41"
PHASE4 = ROOT / f"alembic/versions/{PHASE4_REVISION}_phase4_clean_data.py"
PHASE5_REVISION = "9d2e7c4b1a60"
PHASE5 = ROOT / f"alembic/versions/{PHASE5_REVISION}_phase5_token_version.py"
PHASE7_REVISION = "4e8b1f6a2d73"
PHASE7 = ROOT / f"alembic/versions/{PHASE7_REVISION}_phase7_detections_and_agent_runs.py"
PHASE3_SCHEMA = ROOT / "tests/data/schema_7c4e2a9b1f30.sqlite.sql"


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_phase3():
    return load(PHASE3)


def columns(conn, table):
    return {column["name"] for column in sa.inspect(conn).get_columns(table)}


# In order. Each is tested up, down and up again below.
PHASE8 = ["5a1c7e3d9b20", "6b2d8f4e0c31", "7c3e9a5f1d42", "8d4fa06b2e53"]


def test_there_is_one_head():
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    assert scripts.get_heads() == [PHASE8[-1]]


def test_phase3_matches_the_models_and_can_be_undone(tmp_path):
    migration = load_phase3()
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE advisory_requests "
            "(id INTEGER PRIMARY KEY, channel TEXT, status TEXT, image_b64 TEXT)"
        )
        conn.exec_driver_sql(
            "INSERT INTO advisory_requests VALUES "
            "(1, 'whatsapp', 'pending', 'x'), (2, 'web', 'pending', 'y')"
        )

        def step(function):
            with Operations.context(MigrationContext.configure(conn)):
                function()

        step(migration.upgrade)
        assert columns(conn, "whatsapp_messages") == {
            c.name for c in WhatsAppMessage.__table__.columns
        }
        assert "processing_started_at" in columns(conn, "advisory_requests")
        # Old unfinished WhatsApp rows are closed; web rows are left alone.
        assert conn.exec_driver_sql(
            "SELECT id, status, image_b64 FROM advisory_requests ORDER BY id"
        ).all() == [(1, "failed", None), (2, "pending", "y")]

        step(migration.downgrade)
        assert "whatsapp_messages" not in sa.inspect(conn).get_table_names()
        assert "processing_started_at" not in columns(conn, "advisory_requests")

        step(migration.upgrade)  # and it can run again


# ── Phase 4 on SQLite ─────────────────────────────────────────

def indexes(conn, table):
    return {index["name"] for index in sa.inspect(conn).get_indexes(table)}


def checks(conn, table):
    return {check["name"] for check in sa.inspect(conn).get_check_constraints(table)}


def model_checks(table):
    """CHECK constraints the models create on SQLite (the phone regex is Postgres only)."""
    from sqlalchemy.schema import CheckConstraint

    return {
        c.name for c in Base.metadata.tables[table].constraints
        if isinstance(c, CheckConstraint) and c._ddl_if is None
    }


PHASE3_ROWS = [
    "INSERT INTO farmers VALUES ('f1', '+923001234567', 'Ali', NULL, 'Lahore', 'ur', "
    "'{\"crops\": [\"wheat\"], \"area_ha\": 2.0}', 1, "
    "'2026-12-01 10:00:00.000000', '2026-12-01 10:00:00.000000')",
    "INSERT INTO fields VALUES ('d1', '+923001234567', 'North', 'wheat', 2.0, 31.5, 74.3, "
    "NULL, NULL, 0.5, '2026-01-01 00:00:00.000000', NULL, 1, '2026-12-01 10:00:00.000000')",
    "INSERT INTO advisory_requests (id, farmer_phone, message_id, query_text, image_url, "
    "image_b64, status, channel, created_at, updated_at) VALUES "
    "('a1', '+923001234567', 'wamid.1', 'q', 'https://graph.facebook.com/v25.0/1', NULL, "
    "'completed', 'whatsapp', '2026-12-01 10:00:00.000000', '2026-12-01 10:00:00.000000'), "
    "('a2', '+923001234567', NULL, 'q', NULL, 'cGhvdG8=', 'pending', 'web', "
    "'2026-12-01 10:00:00.000000', '2026-12-01 10:00:00.000000'), "
    "('a3', '+923001234567', NULL, 'q', NULL, NULL, 'completed', 'web', "
    "'2026-12-01 10:00:00.000000', '2026-12-01 10:00:00.000000')",
]

PHASE4_TABLES = ["farmers", "fields", "advisory_requests", "whatsapp_messages", "users", "detections"]


def test_phase4_matches_the_models_and_can_be_undone(tmp_path):
    migration = load(PHASE4)
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")

    with engine.begin() as conn:
        for statement in PHASE3_SCHEMA.read_text(encoding="utf-8").split(";"):
            body = "\n".join(
                line for line in statement.splitlines() if not line.startswith("--")
            ).strip()
            if body:
                conn.exec_driver_sql(body)
        for statement in PHASE3_ROWS:
            conn.exec_driver_sql(statement)
        before = {table: columns(conn, table) for table in PHASE4_TABLES}
        indexes_before = {table: indexes(conn, table) for table in PHASE4_TABLES}

        def step(function):
            with Operations.context(MigrationContext.configure(conn)):
                function()

        step(migration.upgrade)
        for table in PHASE4_TABLES:
            if table == "detections":
                continue   # changed again in phase 7, and checked there
            model = Base.metadata.tables[table]
            # users.token_version came later, in phase 5.
            expected = {c.name for c in model.columns} - {"token_version"}
            assert columns(conn, table) == expected, table
            assert indexes(conn, table) == {i.name for i in model.indexes}, table
            assert checks(conn, table) == model_checks(table), table
        # has_image is filled in from the photo columns.
        assert conn.exec_driver_sql(
            "SELECT id, has_image FROM advisory_requests ORDER BY id"
        ).all() == [("a1", 1), ("a2", 1), ("a3", 0)]
        # The new CHECKs are enforced.
        with pytest.raises(sa.exc.IntegrityError):
            with conn.begin_nested():
                conn.exec_driver_sql("UPDATE fields SET latitude = 999")
        with pytest.raises(sa.exc.IntegrityError):
            with conn.begin_nested():
                conn.exec_driver_sql("UPDATE fields SET crop_type = 'unicorn'")
        # Existing rows survive.
        assert conn.exec_driver_sql("SELECT count(*) FROM fields").scalar() == 1

        step(migration.downgrade)
        assert {table: columns(conn, table) for table in PHASE4_TABLES} == before
        assert {table: indexes(conn, table) for table in PHASE4_TABLES} == indexes_before
        assert conn.exec_driver_sql("SELECT count(*) FROM advisory_requests").scalar() == 3

        step(migration.upgrade)  # and it can run again
        assert "has_image" in columns(conn, "advisory_requests")


def test_phase5_adds_token_version_and_can_be_undone(tmp_path):
    migration = load(PHASE5)
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")

    with engine.begin() as conn:
        for statement in PHASE3_SCHEMA.read_text(encoding="utf-8").split(";"):
            if "CREATE TABLE users" in statement:
                conn.exec_driver_sql(statement)
        conn.exec_driver_sql(
            "INSERT INTO users (id, email, hashed_password, role, is_active, created_at) "
            "VALUES ('u1', 'a@example.com', 'x', 'admin', 1, '2026-12-01 10:00:00.000000')"
        )
        before = columns(conn, "users")

        def step(function):
            with Operations.context(MigrationContext.configure(conn)):
                function()

        for _ in range(2):   # up, down, and up again
            step(migration.upgrade)
            assert columns(conn, "users") == {
                c.name for c in Base.metadata.tables["users"].columns
            }
            assert conn.exec_driver_sql(
                "SELECT email, token_version FROM users"
            ).all() == [("a@example.com", 0)]
            with pytest.raises(sa.exc.IntegrityError):
                with conn.begin_nested():
                    conn.exec_driver_sql("UPDATE users SET token_version = NULL")
            step(migration.downgrade)
            assert columns(conn, "users") == before
            assert conn.exec_driver_sql("SELECT count(*) FROM users").scalar() == 1


def test_phase7_matches_the_models_and_can_be_undone(tmp_path):
    from app.models import AgentRun, Detection

    phase4, migration = load(PHASE4), load(PHASE7)
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")

    with engine.begin() as conn:
        for statement in PHASE3_SCHEMA.read_text(encoding="utf-8").split(";"):
            body = "\n".join(
                line for line in statement.splitlines() if not line.startswith("--")
            ).strip()
            if body:
                conn.exec_driver_sql(body)
        conn.exec_driver_sql(PHASE3_ROWS[0])

        def step(function):
            with Operations.context(MigrationContext.configure(conn)):
                function()

        def farmer_link():
            return [(k["constrained_columns"], k["options"])
                    for k in sa.inspect(conn).get_foreign_keys("detections")
                    if k["referred_table"] == "farmers"]

        step(phase4.upgrade)
        # No code wrote such rows, but the migration must not lose them.
        conn.exec_driver_sql(
            "INSERT INTO detections (id, farmer_phone, image_url, image_media_type, "
            "predicted_class, confidence, severity, channel, created_at) VALUES "
            "('d1', '+923001234567', 'x', 'image/jpeg', 'Rust', 0.9, 'awful', 'web', "
            "'2026-12-01 10:00:00.000000')"
        )
        before = columns(conn, "detections"), indexes(conn, "detections"), farmer_link()

        for _ in range(2):   # up, down, and up again
            step(migration.upgrade)
            for model in (Detection, AgentRun):
                table = model.__table__
                assert columns(conn, table.name) == {c.name for c in table.columns}
                assert indexes(conn, table.name) == {i.name for i in table.indexes}
                assert checks(conn, table.name) == model_checks(table.name)
            assert farmer_link() == []
            assert conn.exec_driver_sql(
                "SELECT request_key, disease_name, confidence, severity FROM detections"
            ).all() == [("old:d1", "Rust", None, None)]

            # One diagnosis per message, and only known words.
            add = ("INSERT INTO detections (id, request_key, farmer_phone, channel, confidence, "
                   "created_at) VALUES ('{0}', '{1}', '+92333', 'web', '{2}', '2026-12-01')")
            for values in (("d2", "old:d1", "low"), ("d2", "k", "0.9")):
                with pytest.raises(sa.exc.IntegrityError):
                    with conn.begin_nested():
                        conn.exec_driver_sql(add.format(*values))
            conn.exec_driver_sql(add.format("d3", "new", "low"))   # not registered

            step(migration.downgrade)
            assert (columns(conn, "detections"), indexes(conn, "detections"), farmer_link()) == before
            assert "agent_runs" not in sa.inspect(conn).get_table_names()
            assert conn.exec_driver_sql("SELECT id, predicted_class FROM detections").all() == [
                ("d1", "Rust")
            ]


def test_phase8_matches_the_models_and_can_be_undone(tmp_path):
    from sqlalchemy import event

    phase4, phase5, phase7 = load(PHASE4), load(PHASE5), load(PHASE7)
    steps = [
        load(next((ROOT / "alembic/versions").glob(f"{revision}_*.py"))) for revision in PHASE8
    ]
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")

    @event.listens_for(engine, "connect")
    def fast(connection, _record):
        connection.execute("PRAGMA synchronous=OFF")

    def picture(conn):
        """Everything the tests compare, for every table."""
        return {
            table: (columns(conn, table), indexes(conn, table), checks(conn, table))
            for table in sa.inspect(conn).get_table_names()
        }

    with engine.begin() as conn:
        for statement in PHASE3_SCHEMA.read_text(encoding="utf-8").split(";"):
            body = "\n".join(
                line for line in statement.splitlines() if not line.startswith("--")
            ).strip()
            if body:
                conn.exec_driver_sql(body)

        def step(function):
            with Operations.context(MigrationContext.configure(conn)):
                function()

        for earlier in (phase4, phase5, phase7):
            step(earlier.upgrade)
        conn.exec_driver_sql(
            "INSERT INTO farmers (id, phone_number, name, preferred_language, is_active, "
            "created_at, updated_at) VALUES ('f1', '+923001234567', 'Ali', 'ur', 1, "
            "'2026-12-01', '2026-12-01')"
        )
        pictures = [picture(conn)]
        for migration in steps:
            step(migration.upgrade)
            pictures.append(picture(conn))
            step(migration.downgrade)
            assert picture(conn) == pictures[-2], migration.revision
            step(migration.upgrade)
            assert picture(conn) == pictures[-1], migration.revision
        # All the way down and up again, with the farmer still there.
        for migration in reversed(steps):
            step(migration.downgrade)
        assert picture(conn) == pictures[0]
        for migration in steps:
            step(migration.upgrade)
        assert conn.exec_driver_sql("SELECT name FROM farmers").all() == [("Ali",)]

        for name, table in Base.metadata.tables.items():
            assert columns(conn, name) == {c.name for c in table.columns}, name
            assert indexes(conn, name) == {i.name for i in table.indexes}, name
            assert checks(conn, name) == model_checks(name), name


def test_old_downgrades_name_what_they_drop():
    """m15: a downgrade cannot drop a constraint it does not name."""
    source = (ROOT / "alembic/versions/cec474569e17_add_indexes_and_detections_table.py").read_text()
    assert "drop_constraint(None" not in source


def test_a_database_password_may_contain_percent_signs():
    """A special character in a URL is written like %40. Nobody listens on port 1."""
    url = "postgresql+asyncpg://test:p%40ss@127.0.0.1:1/test"
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "current"],
        cwd=ROOT, env={**os.environ, "DATABASE_URL": url}, capture_output=True, text=True,
    )
    assert "interpolation" not in result.stderr
    assert "Connect" in result.stderr or "refused" in result.stderr


# ── Every migration on an empty Postgres database ─────────────

POSTGRES_URL = os.environ.get("MIGRATION_TEST_DATABASE_URL", "")


@pytest.mark.skipif(
    not POSTGRES_URL and not os.environ.get("MIGRATION_TEST_REQUIRED"),
    reason="set MIGRATION_TEST_DATABASE_URL to run",
)
def test_every_migration_runs_both_ways_on_an_empty_postgres_database():
    assert POSTGRES_URL, "MIGRATION_TEST_DATABASE_URL is not set"
    # Never point this at a real database: it drops everything.
    assert "migration_check" in POSTGRES_URL.rsplit("/", 1)[-1]
    env = {**os.environ, "DATABASE_URL": POSTGRES_URL}

    def alembic(*args):
        result = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    alembic("downgrade", "base")
    alembic("upgrade", "head")
    alembic("downgrade", "base")
    alembic("upgrade", "head")
    alembic("downgrade", PHASE7_REVISION)
    alembic("upgrade", "head")
    alembic("downgrade", PHASE5_REVISION)
    alembic("upgrade", "head")
    alembic("downgrade", "3b8f6d2a9c41")
    alembic("upgrade", "head")
    alembic("downgrade", "7c4e2a9b1f30")
    alembic("upgrade", "head")
    alembic("check")   # the models and the migrations agree
