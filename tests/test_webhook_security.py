"""C2 and m1: only Meta can deliver messages or verify the webhook."""

import json

import pytest

from app.core.config import settings
from app.tasks import advisory_tasks
from fakes import WEBHOOK, FakeQueue, post_signed, sign, whatsapp_payload

BODY = json.dumps(whatsapp_payload()).encode()


@pytest.fixture(autouse=True)
def queue(monkeypatch):
    return FakeQueue().replace(
        monkeypatch,
        advisory_tasks.process_advisory_request,
        advisory_tasks.process_whatsapp_message,
    )


def post(client, body=BODY, signature=None):
    headers = {} if signature is None else {"X-Hub-Signature-256": signature}
    return client.post(WEBHOOK, content=body, headers=headers)


# ── Signature ─────────────────────────────────────────────────

def test_signed_message_is_accepted(client, queue):
    assert post(client, signature=sign(BODY)).status_code == 200
    assert len(queue.jobs) == 1


@pytest.mark.parametrize(
    "signature",
    [
        None,
        "",
        "sha256=",
        "sha256=" + "0" * 64,
        sign(BODY, secret="another-secret"),
        sign(BODY).removeprefix("sha256="),
        sign(BODY + b" "),
        b"sha256=\xff",
    ],
)
def test_missing_or_wrong_signature_is_rejected(client, queue, redis, signature):
    assert post(client, signature=signature).status_code == 403
    assert queue.jobs == []
    assert redis.ttls == {}


def test_signature_covers_the_exact_bytes_received(client, queue):
    """Same JSON, different bytes: the raw body is what counts."""
    spaced = json.dumps(whatsapp_payload(), indent=2).encode()
    assert post(client, spaced, sign(spaced)).status_code == 200
    assert post(client, spaced, sign(BODY)).status_code == 403
    assert len(queue.jobs) == 1


def test_everything_is_rejected_without_an_app_secret(client, queue, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "")
    assert post(client, signature=sign(BODY, secret="")).status_code == 403
    assert queue.jobs == []


def test_signed_body_that_is_not_json_is_a_bad_request(client):
    assert post(client, b"not json", sign(b"not json")).status_code == 400


def test_old_test_format_is_ignored_even_when_signed(client, queue):
    message = {
        "message_id": "wamid.1",
        "from": "+923001234567",
        "image_url": "http://127.0.0.1/x?graph.facebook.com",
    }
    assert post_signed(client, message).json() == {"status": "ok"}
    assert queue.jobs == []


# ── Verification ──────────────────────────────────────────────

def verify(client, **params):
    query = {"hub.mode": "subscribe", "hub.challenge": "42"}
    return client.get(WEBHOOK, params={**query, **params})


def test_correct_verify_token_returns_the_challenge(client):
    response = verify(client, **{"hub.verify_token": "test-verify"})
    assert (response.status_code, response.text) == (200, "42")


@pytest.mark.parametrize("token", ["", "wrong", "غلط"])
def test_wrong_verify_token_is_rejected(client, token):
    assert verify(client, **{"hub.verify_token": token}).status_code == 403
    assert verify(client).status_code == 403


def test_blank_verify_token_setting_never_passes(client, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_VERIFY_TOKEN", "")
    assert verify(client, **{"hub.verify_token": ""}).status_code == 403
    assert verify(client).status_code == 403
