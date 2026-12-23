"""m4, m12, m16 and SECRET_KEY: safe unless development is switched on."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings

SITE = "https://dashboard.example.com"


@pytest.fixture
def make(monkeypatch):
    """Settings from these values only: no .env file and no test environment."""

    def _make(**values):
        for name in Settings.model_fields:
            monkeypatch.delenv(name, raising=False)
        required = {"DATABASE_URL": "postgresql+asyncpg://u:p@h/d", "GOOGLE_API_KEY": "x",
                    "SECRET_KEY": "k" * 32}
        for name, value in {**required, **values}.items():
            monkeypatch.setenv(name, value)
        return Settings(_env_file=None)

    return _make


# ── SECRET_KEY ────────────────────────────────────────────────

@pytest.mark.parametrize("key", ["", "k" * 31, "k" * 31 + " "])
def test_a_short_secret_key_is_refused(make, key):
    with pytest.raises(ValidationError, match="32"):
        make(SECRET_KEY=key)


def test_a_secret_key_of_32_characters_is_accepted(make):
    assert make(SECRET_KEY="k" * 32).SECRET_KEY == "k" * 32


def test_the_error_never_shows_the_key(make):
    with pytest.raises(ValidationError) as error:
        make(SECRET_KEY="made-up-short-key")
    assert "made-up-short-key" not in str(error.value) + repr(error.value)


# ── Celery URLs ───────────────────────────────────────────────

@pytest.mark.parametrize(
    "url, broker, backend",
    [
        ("redis://localhost:6379/0", "redis://localhost:6379/1", "redis://localhost:6379/2"),
        ("redis://0.0.0.0:6379/0", "redis://0.0.0.0:6379/1", "redis://0.0.0.0:6379/2"),
        ("redis://h:6379", "redis://h:6379/1", "redis://h:6379/2"),
        ("redis://:a%2F0b@h:6379/0", "redis://:a%2F0b@h:6379/1", "redis://:a%2F0b@h:6379/2"),
        ("rediss://h/5?ssl_cert_reqs=required&db=5", "rediss://h/1?ssl_cert_reqs=required",
         "rediss://h/2?ssl_cert_reqs=required"),
    ],
)
def test_celery_uses_databases_1_and_2_by_default(make, url, broker, backend):
    config = make(REDIS_URL=url)
    assert (config.CELERY_BROKER_URL, config.CELERY_RESULT_BACKEND) == (broker, backend)


def test_celery_urls_can_be_set(make):
    config = make(CELERY_BROKER_URL="redis://b/7", CELERY_RESULT_BACKEND="redis://r/8")
    assert (config.CELERY_BROKER_URL, config.CELERY_RESULT_BACKEND) == ("redis://b/7", "redis://r/8")


def test_other_redis_urls_need_the_celery_settings(make):
    with pytest.raises(ValidationError, match="CELERY_BROKER_URL"):
        make(REDIS_URL="unix:///run/redis.sock")


def test_celery_gets_the_settings():
    from app.core.config import settings
    from app.tasks.celery_app import celery_app

    assert celery_app.conf.broker_url == settings.CELERY_BROKER_URL
    assert celery_app.conf.result_backend == settings.CELERY_RESULT_BACKEND


# ── CORS ──────────────────────────────────────────────────────

def test_cors_is_empty_by_default_and_reads_a_list(make):
    assert make().CORS_ORIGINS == []
    assert make(CORS_ORIGINS="").CORS_ORIGINS == []
    assert make(CORS_ORIGINS=f"{SITE}/, http://localhost:3000").CORS_ORIGINS == [
        SITE, "http://localhost:3000",
    ]


@pytest.mark.parametrize("value", ["*", "localhost:3000", f"{SITE}/page"])
def test_bad_cors_origins_are_refused(make, value):
    with pytest.raises(ValidationError):
        make(CORS_ORIGINS=value)


def test_only_the_listed_origins_are_allowed(make):
    from app.main import create_app

    client = TestClient(create_app(make(CORS_ORIGINS=SITE)))
    allowed = client.get("/health", headers={"Origin": SITE})
    other = client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert allowed.headers["access-control-allow-origin"] == SITE
    assert "access-control-allow-origin" not in other.headers


# ── Production profile ────────────────────────────────────────

DOCS = ["/docs", "/redoc", "/openapi.json"]


@pytest.mark.parametrize("path", DOCS)
def test_the_running_app_hides_the_docs(client, path):
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("path", DOCS)
def test_docs_are_there_in_development(make, path):
    from app.main import create_app

    client = TestClient(create_app(make(ENVIRONMENT="development")))
    assert client.get(path).status_code == 200


@pytest.mark.parametrize(
    "environment, debug, echo",
    [("production", "true", False), ("development", "false", False), ("development", "true", True)],
)
def test_sql_is_logged_only_in_development_with_debug(make, environment, debug, echo):
    config = make(ENVIRONMENT=environment, DEBUG=debug)
    assert config.engine_options["echo"] is echo
    assert config.engine_options["hide_parameters"] is (environment == "production")


def test_both_engines_hide_values_in_errors():
    from app.core import dependencies, sync_db

    assert dependencies.engine.sync_engine.hide_parameters
    assert sync_db.engine.hide_parameters
    assert not dependencies.engine.echo


def test_the_environment_is_production_unless_set(make):
    assert make().ENVIRONMENT == "production"
    with pytest.raises(ValidationError):
        make(ENVIRONMENT="prod")


# ── Other values ──────────────────────────────────────────────

@pytest.mark.parametrize("value", ["not-an-ip", "0.0.0.0/0", "::/0"])
def test_bad_proxies_are_refused(make, value):
    with pytest.raises(ValidationError):
        make(TRUSTED_PROXIES=value)


def test_no_proxy_is_trusted_by_default(make):
    assert make().TRUSTED_PROXIES == []


@pytest.mark.parametrize(
    "name", ["ACCESS_TOKEN_MINUTES", "PHONE_MESSAGES_PER_HOUR",
             "GEMINI_DAILY_CALLS_PER_FARMER", "GEMINI_DAILY_CALLS_TOTAL"],
)
def test_negative_limits_are_refused(make, name):
    with pytest.raises(ValidationError):
        make(**{name: "-1"})


def test_limit_defaults(make):
    config = make()
    assert (config.PHONE_MESSAGES_PER_HOUR, config.GEMINI_DAILY_CALLS_PER_FARMER,
            config.GEMINI_DAILY_CALLS_TOTAL) == (20, 100, 1000)


# ── Gemini ────────────────────────────────────────────────────

def test_the_model_name_is_a_setting(make):
    assert make().GEMINI_MODEL == "gemini-4-hydrogen"
    assert make().GEMINI_THINKING_LEVEL == ""
    assert make(GEMINI_MODEL=" gemini-4-neon ").GEMINI_MODEL == "gemini-4-neon"


@pytest.mark.parametrize("values", [
    {"GEMINI_MODEL": ""}, {"GEMINI_MODEL": "gpt-9"}, {"GEMINI_MODEL": "google_genai:gemini-4-neon"},
    {"GEMINI_THINKING_LEVEL": "minimal"},
])
def test_a_wrong_model_setting_stops_the_app(make, values):
    with pytest.raises(ValidationError):
        make(**values)


@pytest.mark.parametrize("level", ["", "low"])
def test_the_settings_reach_both_models(monkeypatch, level):
    from app.core.config import settings
    from app.services.agent import llm

    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-4-neon")
    monkeypatch.setattr(settings, "GEMINI_THINKING_LEVEL", level)
    for make_model in (llm.agent_model, llm.vision_model):
        make_model.cache_clear()
        model = make_model()
        make_model.cache_clear()
        assert model.model.removeprefix("models/") == "gemini-4-neon"
        assert (model.thinking_level or "") == level
        assert model.google_api_key.get_secret_value() == "test-key"
