"""Shared test setup: no test may reach a real database, Redis, Gemini or WhatsApp."""

import os

# Must run before any app import. Environment variables win over the .env file.
os.environ.update(
    DATABASE_URL="postgresql+asyncpg://test:test@127.0.0.1:1/test",
    REDIS_URL="redis://127.0.0.1:1/0",
    # Blank: taken from REDIS_URL, and never from the .env file.
    CELERY_BROKER_URL="",
    CELERY_RESULT_BACKEND="",
    SECRET_KEY="test-secret-that-is-long-enough-to-use",
    ENVIRONMENT="production",
    DEBUG="false",
    CORS_ORIGINS="",
    TRUSTED_PROXIES="",
    ACCESS_TOKEN_MINUTES="480",
    PHONE_MESSAGES_PER_HOUR="20",
    GEMINI_DAILY_CALLS_PER_FARMER="100",
    GEMINI_DAILY_CALLS_TOTAL="1000",
    GOOGLE_API_KEY="test-key",
    GEMINI_MODEL="gemini-4-hydrogen",
    GEMINI_THINKING_LEVEL="",
    WHATSAPP_TOKEN="",
    WHATSAPP_PHONE_NUMBER_ID="",
    WHATSAPP_VERIFY_TOKEN="test-verify",
    WHATSAPP_APP_SECRET="test-app-secret",
    FARMER_PORTAL_ENABLED="false",
    WHATSAPP_LOGIN_TEMPLATE="",
    WHATSAPP_LOGIN_TEMPLATE_LANGUAGE="ur",
    FARMER_TOKEN_MINUTES="720",
    LOGIN_CODES_PER_DAY="200",
    WHATSAPP_REPORT_TEMPLATE="",
    WHATSAPP_REPORT_TEMPLATE_LANGUAGE="ur",
    APPROVED_DOSES_ENABLED="false",
    RETENTION_DAYS="0",
    SENTRY_DSN="",
    LANGSMITH_TRACING="false",
    LANGCHAIN_TRACING_V2="false",
)

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import NullPool

from fakes import FakeAsyncRedis, FakeGemini, FakeRedis


@compiles(JSONB, "sqlite")
def _jsonb_as_json(_type, _compiler, **_kw):
    return "JSON"


def _do_not_wait_for_the_disk(engine):
    """Test databases need not survive a power cut. This makes the tests much faster."""

    @event.listens_for(engine, "connect")
    def set_pragma(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA synchronous=OFF")
        cursor.close()


@pytest.fixture
def engine(monkeypatch, tmp_path):
    """A fresh SQLite database, used by the tasks, the agent and the API."""
    from app.core import sync_db
    from app.models import Base

    test_engine = create_engine(
        f"sqlite:///{(tmp_path / 'test.db').as_posix()}", poolclass=NullPool
    )
    _do_not_wait_for_the_disk(test_engine)
    Base.metadata.create_all(test_engine)
    monkeypatch.setattr(sync_db, "engine", test_engine)
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def redis():
    return FakeAsyncRedis()


@pytest.fixture(autouse=True)
def worker_redis(monkeypatch):
    """The workers' Redis, for the farmer lock and the counters. Never the real one."""
    from app.services.agent import memory
    from app.tasks import advisory_tasks

    fake = FakeRedis()
    monkeypatch.setattr(advisory_tasks, "redis_client", fake)
    monkeypatch.setattr(memory, "redis_client", fake)
    return fake


@pytest.fixture(autouse=True)
def no_privacy_notice(monkeypatch):
    """Most tests compare whole replies. test_contacts.py switches the notice on."""
    from app.services import contacts

    monkeypatch.setattr(contacts, "NOTICE_VERSION", 0)


@pytest.fixture
def client(engine, redis):
    """The real app, using the test database and a fake Redis."""
    from app.core.dependencies import get_db, get_redis
    from app.main import app

    async_engine = create_async_engine(
        str(engine.url).replace("sqlite:", "sqlite+aiosqlite:"), poolclass=NullPool
    )
    _do_not_wait_for_the_disk(async_engine.sync_engine)
    make_session = async_sessionmaker(async_engine, expire_on_commit=False)

    async def test_db():
        async with make_session() as session:
            yield session

    app.dependency_overrides.update({get_db: test_db, get_redis: lambda: redis})
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.fixture
def portal_on(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "FARMER_PORTAL_ENABLED", True)
    monkeypatch.setattr(settings, "WHATSAPP_LOGIN_TEMPLATE", "login_code")


@pytest.fixture
def sent(monkeypatch):
    """Captures outgoing WhatsApp messages as (phone, text). WhatsApp accepts all."""
    from app.services.whatsapp import SendResult
    from app.tasks import advisory_tasks

    messages = []

    def fake_send(phone, text):
        messages.append((phone, text))
        return SendResult(ok=True, message_id=f"wamid.out{len(messages)}")

    monkeypatch.setattr(advisory_tasks, "send_whatsapp_sync", fake_send)
    return messages


@pytest.fixture
def gemini(monkeypatch):
    """Both Gemini models, faked. See FakeGemini."""
    from app.services.agent import llm

    fake = FakeGemini()
    monkeypatch.setattr(llm, "agent_model", lambda: fake.model)
    monkeypatch.setattr(llm, "vision_model", lambda: fake.model)
    return fake
