"""Fakes shared by the test modules."""

import hashlib
import hmac
import json

WEBHOOK = "/api/v1/webhooks/webhook"


def sign(body: bytes, secret: str = "test-app-secret") -> str:
    """The X-Hub-Signature-256 value Meta would send for this body."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def whatsapp_payload(phone="+923001234567", message_id="wamid.1", **content):
    """A WhatsApp Cloud API payload with one message. Defaults to a text message."""
    content = content or {"type": "text", "text": {"body": "hello"}}
    message = {"from": phone.lstrip("+"), "id": message_id, **content}
    change = {"field": "messages", "value": {"messages": [message]}}
    return {
        "object": "whatsapp_business_account",
        "entry": [{"id": "1", "changes": [change]}],
    }


def post_signed(client, payload):
    body = json.dumps(payload).encode()
    return client.post(
        WEBHOOK, content=body, headers={"X-Hub-Signature-256": sign(body)}
    )


class FakeAsyncRedis:
    """Stands in for the API's Redis connection."""

    def __init__(self):
        self.values = {}
        self.ttls = {}
        self.counts = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.ttls:
            return None
        self.values[key] = value
        self.ttls[key] = ex
        return True

    async def setex(self, key, seconds, value):
        await self.set(key, value, ex=seconds)

    async def expire(self, key, seconds):
        self.ttls[key] = seconds

    async def ttl(self, key):
        return self.ttls.get(key, -1)

    async def delete(self, key):
        self.values.pop(key, None)
        self.ttls.pop(key, None)

    async def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


class FakeQueue:
    """Stands in for the Celery broker."""

    def __init__(self):
        self.broken = False
        self.jobs = []

    def replace(self, monkeypatch, *tasks):
        for task in tasks:
            monkeypatch.setattr(task, "delay", self.delay_for(task))
        return self

    def delay_for(self, task):
        def delay(*args, **kwargs):
            if self.broken:
                raise ConnectionError("broker down")
            self.jobs.append((task, args, kwargs))

        return delay

    def work(self):
        """Run everything queued so far, as a worker would."""
        jobs, self.jobs = self.jobs, []
        for task, args, kwargs in jobs:
            task.apply(args=args, kwargs=kwargs)
