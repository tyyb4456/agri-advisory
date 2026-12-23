"""M14: Sentry is off by default, and never gets farmers' data."""

import json
import logging

import pytest

PHONE = "+923001234567"
MESSAGE = "my wheat has yellow leaves"
DSN = "https://publickey@o0.ingest.de.sentry.io/1"
SECRETS = ("3001234567", MESSAGE, "wamid", "test-app-secret", "secret-token")


@pytest.fixture
def sentry():
    """Start tracking with a transport that keeps everything it is given."""
    import sentry_sdk
    from sentry_sdk.transport import Transport

    from app.core import errors

    class Kept(Transport):
        items = []

        def capture_envelope(self, envelope):
            self.items.append(envelope.serialize().decode("utf-8", "replace"))

    Kept.items = []
    old = sentry_sdk.get_global_scope().client
    errors.start(DSN, "production", transport=Kept)
    yield Kept.items
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(old)


def events(items):
    found = []
    for item in items:
        for line in item.splitlines():
            data = json.loads(line)
            if "event_id" in data and "platform" in data:
                found.append(data)
    return found


def test_off_without_a_dsn(monkeypatch):
    import sentry_sdk

    from app.core import errors

    def refuse(*args, **kwargs):
        raise AssertionError("Sentry was started")

    monkeypatch.setattr(sentry_sdk, "init", refuse)
    errors.start("", "production")


def test_an_exception_keeps_the_place_and_loses_the_data(sentry):
    def handle(phone, text):
        token = "secret-token"
        raise ValueError(f"{phone} wrote {text} {token} wamid.HBgM")

    try:
        handle(PHONE, MESSAGE)
    except ValueError:
        logging.getLogger("app.test").exception(f"Failed for {PHONE}: {MESSAGE}")

    [event] = events(sentry)
    [error] = event["exception"]["values"]
    assert error["type"] == "ValueError"
    assert error["stacktrace"]["frames"][-1]["function"] == "handle"
    assert error["stacktrace"]["frames"][-1]["lineno"] > 0
    assert event["environment"] == "production"
    for secret in SECRETS:
        assert secret not in "".join(sentry)


def test_a_logged_error_says_only_where(sentry):
    logging.getLogger("app.test").error(f"Agent failed for {PHONE}: {MESSAGE} wamid.HBgM")
    [event] = events(sentry)
    assert "test_error_tracking.py" in json.dumps(event)
    assert "test_a_logged_error_says_only_where" in json.dumps(event)
    for secret in SECRETS:
        assert secret not in "".join(sentry)


def test_warnings_and_info_are_not_sent(sentry):
    logging.getLogger("app.test").warning("a warning")
    logging.getLogger("app.test").info("a note")
    assert sentry == []


def test_a_failing_task_and_request_send_no_data(sentry, client, engine, monkeypatch):
    """Through the real code: a request body, headers, SQL and task arguments."""
    import sentry_sdk

    from app.api.routes import webhooks
    from app.tasks.celery_app import celery_app
    from fakes import post_signed, whatsapp_payload

    @celery_app.task(name="tests.fails")
    def fails(phone, text):
        raise RuntimeError(f"{phone} {text}")

    async def broken(message, db):
        raise RuntimeError(f"cannot save {message}")

    sentry_sdk.set_user({"id": PHONE})
    sentry_sdk.set_tag("phone", PHONE)
    sentry_sdk.set_context("farmer", {"text": MESSAGE})
    monkeypatch.setattr(webhooks, "_store_message", broken)
    post_signed(client, whatsapp_payload(type="text", text={"body": MESSAGE}))
    fails.apply(args=[PHONE, MESSAGE])

    found = events(sentry)
    assert len(found) == 2
    assert "tests.fails" in json.dumps(found)
    for secret in SECRETS:
        assert secret not in "".join(sentry)


def test_requests_to_other_services_are_not_changed(sentry):
    """Sentry can add its own headers to every request. That must stay off."""
    import httpx

    seen = {}

    def answer(request):
        seen.update(request.headers)
        return httpx.Response(200)

    httpx.Client(transport=httpx.MockTransport(answer)).get("https://graph.facebook.com/x")
    assert not {"sentry-trace", "baggage"} & set(seen)


@pytest.mark.parametrize("value", ["not-a-dsn", "https://sentry.io", "http://"])
def test_a_wrong_dsn_stops_the_app_without_showing_it(value):
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, SENTRY_DSN=value)
    assert "SENTRY_DSN" in str(caught.value)
    assert "not-a-dsn" not in str(caught.value)
