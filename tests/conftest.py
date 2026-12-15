"""Shared test setup: no test may reach a real database, Redis, Gemini or WhatsApp."""

import os

# Must run before any app import. Environment variables win over the .env file.
os.environ.update(
    DATABASE_URL="postgresql+asyncpg://test:test@127.0.0.1:1/test",
    REDIS_URL="redis://127.0.0.1:1/0",
    SECRET_KEY="test-secret",
    GOOGLE_API_KEY="test-key",
    WHATSAPP_TOKEN="",
    WHATSAPP_PHONE_NUMBER_ID="",
    WHATSAPP_VERIFY_TOKEN="test-verify",
    LANGSMITH_TRACING="false",
    LANGCHAIN_TRACING_V2="false",
)

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
def engine(monkeypatch):
    """A fresh in-memory database, used by both the tasks and the agent."""
    from app.models import Base
    from app.services import advisory_agent
    from app.tasks import advisory_tasks

    test_engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(test_engine)
    monkeypatch.setattr(advisory_tasks, "sync_engine", test_engine)
    monkeypatch.setattr(advisory_agent, "sync_engine", test_engine)
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def sent(monkeypatch):
    """Captures outgoing WhatsApp messages as (phone, text)."""
    from app.tasks import advisory_tasks

    messages = []
    monkeypatch.setattr(
        advisory_tasks,
        "_send_whatsapp_reply",
        lambda phone, text: messages.append((phone, text)),
    )
    return messages
