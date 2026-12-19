"""The Phase 3 migration matches the models and can be undone. Uses SQLite only."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.models import WhatsAppMessage

ROOT = Path(__file__).resolve().parent.parent
PHASE3 = ROOT / "alembic/versions/7c4e2a9b1f30_phase3_whatsapp_messages.py"


def load_phase3():
    spec = importlib.util.spec_from_file_location("phase3", PHASE3)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def columns(conn, table):
    return {column["name"] for column in sa.inspect(conn).get_columns(table)}


def test_phase3_is_the_only_head():
    scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    assert scripts.get_heads() == ["7c4e2a9b1f30"]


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
