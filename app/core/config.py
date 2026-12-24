# app/core/config.py
"""
Settings, from environment variables and the .env file.

The defaults are the safe production values. A wrong value stops the app at
start; the error never shows the value, because it may be a secret.
"""

import ipaddress
import re
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MIN_SECRET_KEY_LENGTH = 32

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _split(value):
    """A comma-separated setting as a list."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def _redis_database(url: str, number: int) -> str:
    """The same Redis server with another database number."""
    parts = urlsplit(url)
    if parts.scheme not in ("redis", "rediss"):
        raise ValueError(
            "set CELERY_BROKER_URL and CELERY_RESULT_BACKEND, "
            "because they cannot be worked out from this kind of REDIS_URL"
        )
    # ?db= would win over the number in the path.
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != "db"])
    return urlunsplit(parts._replace(path=f"/{number}", query=query))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,   # the input may be SECRET_KEY
    )

    # "development" turns on the API docs and allows SQL logging.
    ENVIRONMENT: Literal["production", "development"] = "production"
    # Logs every SQL statement with its values. Only works in development.
    DEBUG: bool = False

    DATABASE_URL: str
    SECRET_KEY: str
    # How long a login lasts. Logout, disabling a user and role changes do not
    # wait for this: every request checks the user.
    ACCESS_TOKEN_MINUTES: int = Field(default=480, ge=1)

    GOOGLE_API_KEY: str
    # The model for photos and for answers. It must accept images and tools.
    GEMINI_MODEL: str = "gemini-4-hydrogen"
    # How long the model thinks. Blank is Google's default; "low" is the fastest.
    GEMINI_THINKING_LEVEL: Literal["", "low", "medium", "high", "xhigh"] = ""
    WHATSAPP_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = ""
    # Meta app secret. Without it the webhook rejects every message.
    WHATSAPP_APP_SECRET: str = ""
    # The approved Meta template for weekly reports. Blank: no template is sent, and
    # only farmers who wrote in the last 24 hours get a report, as a normal text.
    WHATSAPP_REPORT_TEMPLATE: str = ""
    WHATSAPP_REPORT_TEMPLATE_LANGUAGE: str = "ur"
    # The farmer portal. It opens only if this is on and there is a template for
    # the login codes (a Meta template of the type "authentication").
    FARMER_PORTAL_ENABLED: bool = False
    WHATSAPP_LOGIN_TEMPLATE: str = ""
    WHATSAPP_LOGIN_TEMPLATE_LANGUAGE: str = "ur"
    # How long a farmer stays logged in.
    FARMER_TOKEN_MINUTES: int = Field(default=720, ge=1)

    # The agent may show doses from the treatments table, but only approved rows.
    # Off: the farmer is always sent to the label or an extension worker.
    APPROVED_DOSES_ENABLED: bool = False

    # Conversation history, counters and locks.
    # Default matches docker-compose; override in .env for production
    REDIS_URL: str = "redis://localhost:6379/0"
    # Blank means databases 1 and 2 of REDIS_URL.
    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""

    # Websites that may call the API from a browser, separated by commas.
    CORS_ORIGINS: Annotated[list[str], NoDecode] = []
    # Proxies in front of the API (addresses or networks, separated by commas).
    # X-Forwarded-For is believed only when the connection comes from one.
    TRUSTED_PROXIES: Annotated[list[Network], NoDecode] = []

    # Delete messages, answers and diagnoses after this many days. 0 is off.
    RETENTION_DAYS: int = 0

    # Error tracking. Blank turns it off. Phones, messages and error texts are
    # never sent, see app/core/errors.py.
    SENTRY_DSN: str = ""

    # ── Limits ────────────────────────────────────────────────
    # Login codes for everybody together. Each one costs money. 0 stops them.
    LOGIN_CODES_PER_DAY: int = Field(default=200, ge=0)
    PHONE_MESSAGES_PER_HOUR: int = Field(default=20, ge=0)
    # Days are calendar days in Pakistan. 0 stops Gemini completely.
    GEMINI_DAILY_CALLS_PER_FARMER: int = Field(default=100, ge=0)
    GEMINI_DAILY_CALLS_TOTAL: int = Field(default=1000, ge=0)

    @field_validator("SECRET_KEY")
    @classmethod
    def _long_secret_key(cls, value: str) -> str:
        value = value.strip()
        if len(value) < MIN_SECRET_KEY_LENGTH:
            raise ValueError(
                f"must have at least {MIN_SECRET_KEY_LENGTH} characters. Make one with: "
                f'python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return value

    @field_validator("GEMINI_MODEL")
    @classmethod
    def _check_model(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"gemini-[a-z0-9.-]+", value):
            raise ValueError("must be the name of a Gemini model, for example gemini-4-hydrogen")
        return value

    @field_validator("WHATSAPP_REPORT_TEMPLATE", "WHATSAPP_LOGIN_TEMPLATE")
    @classmethod
    def _check_template(cls, value: str) -> str:
        value = value.strip()
        if value and not re.fullmatch(r"[a-z0-9_]{1,512}", value):
            raise ValueError("must be the name of a Meta template: a-z, 0-9 and _")
        return value

    @field_validator("WHATSAPP_REPORT_TEMPLATE_LANGUAGE", "WHATSAPP_LOGIN_TEMPLATE_LANGUAGE")
    @classmethod
    def _check_template_language(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", value):
            raise ValueError("must be a Meta language code, for example ur or en_US")
        return value

    @field_validator("RETENTION_DAYS")
    @classmethod
    def _not_too_short(cls, value: int) -> int:
        # WhatsApp may deliver a message again for days; we must still know it.
        if value != 0 and value < 30:
            raise ValueError("must be 0 (off) or at least 30")
        return value

    @field_validator("SENTRY_DSN")
    @classmethod
    def _check_dsn(cls, value: str) -> str:
        value = value.strip()
        if not value:
            return value
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.username or not parts.path.strip("/").isdigit():
            raise ValueError("must look like https://publickey@o0.ingest.de.sentry.io/0")
        return value

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _read_origins(cls, value):
        return _split(value)

    @field_validator("CORS_ORIGINS")
    @classmethod
    def _check_origins(cls, origins: list[str]) -> list[str]:
        checked = []
        for origin in origins:
            origin = origin.rstrip("/")
            parts = urlsplit(origin)
            if (
                parts.scheme not in ("http", "https")
                or not parts.netloc
                or "*" in origin
                or origin != f"{parts.scheme}://{parts.netloc}"
            ):
                raise ValueError("each origin must look like https://dashboard.example.com")
            checked.append(origin)
        return checked

    @field_validator("TRUSTED_PROXIES", mode="before")
    @classmethod
    def _read_proxies(cls, value):
        return _split(value)

    @field_validator("TRUSTED_PROXIES")
    @classmethod
    def _check_proxies(cls, networks: list[Network]) -> list[Network]:
        if any(network.prefixlen == 0 for network in networks):
            raise ValueError("a network that covers every address is not a proxy")
        return networks

    @model_validator(mode="after")
    def _fill_celery_urls(self):
        if not self.CELERY_BROKER_URL:
            self.CELERY_BROKER_URL = _redis_database(self.REDIS_URL, 1)
        if not self.CELERY_RESULT_BACKEND:
            self.CELERY_RESULT_BACKEND = _redis_database(self.REDIS_URL, 2)
        return self

    @property
    def farmer_portal_is_open(self) -> bool:
        """Never without a way to log in."""
        return self.FARMER_PORTAL_ENABLED and bool(self.WHATSAPP_LOGIN_TEMPLATE)

    @property
    def is_development(self) -> bool:
        return self.ENVIRONMENT == "development"

    @property
    def engine_options(self) -> dict:
        """SQL logging, and whether database errors may show the values."""
        return {
            "echo": self.is_development and self.DEBUG,
            "hide_parameters": not self.is_development,
        }


settings = Settings()
