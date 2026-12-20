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


class FakeRedis:
    """Stands in for the workers' Redis connection, including the farmer lock."""

    def __init__(self):
        self.values = {}
        self.expiry_ms = {}

    def set(self, key, value, nx=False, ex=None, px=None):
        if nx and key in self.values:
            return None
        self.values[key] = value
        self.expiry_ms[key] = px if px is not None else (ex * 1000 if ex else None)
        return True

    def get(self, key):
        return self.values.get(key)

    def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.expiry_ms.pop(key, None)

    def eval(self, script, numkeys, key, token):
        """Only the lock release script is supported: delete if the token matches."""
        from app.services import locks

        assert script == locks.RELEASE_SCRIPT and numkeys == 1
        if self.values.get(key) == token:
            self.delete(key)
            return 1
        return 0


class FakeQueue:
    """Stands in for the Celery broker."""

    def __init__(self):
        self.broken = False
        self.jobs = []

    def replace(self, monkeypatch, *tasks):
        for task in tasks:
            monkeypatch.setattr(task, "delay", self.delay_for(task))
            monkeypatch.setattr(task, "apply_async", self.apply_async_for(task))
        return self

    def _add(self, task, args, kwargs, countdown=None):
        if self.broken:
            raise ConnectionError("broker down")
        self.jobs.append((task, tuple(args or ()), dict(kwargs or {}), countdown))

    def delay_for(self, task):
        def delay(*args, **kwargs):
            self._add(task, args, kwargs)

        return delay

    def apply_async_for(self, task):
        def apply_async(args=None, kwargs=None, countdown=None, **options):
            self._add(task, args, kwargs, countdown)

        return apply_async

    def work(self):
        """Run everything queued so far, as a worker would."""
        jobs, self.jobs = self.jobs, []
        for task, args, kwargs, _countdown in jobs:
            task.apply(args=args, kwargs=kwargs)

    def work_all(self, clock=None, limit=100):
        """Run jobs until none are left, moving the clock forward for delayed ones."""
        for _ in range(limit):
            if not self.jobs:
                return
            task, args, kwargs, countdown = self.jobs.pop(0)
            if countdown and clock is not None:
                clock.advance(countdown)
            task.apply(args=args, kwargs=kwargs)
        raise AssertionError("jobs kept coming: a loop?")


# ── Phase 4 helpers ───────────────────────────────────────────

def image_bytes(fmt="JPEG", size=(200, 200)) -> bytes:
    """A real image in the given Pillow format."""
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, (40, 160, 60)).save(buffer, format=fmt)
    return buffer.getvalue()


def login_headers(engine, role, email=None) -> dict:
    """Add a user with this role and return the headers of a logged-in request."""
    from sqlalchemy.orm import Session

    from app.core.security import create_access_token
    from app.models.user import User

    with Session(engine) as db:
        user = User(
            email=email or f"{role.value}@example.com",
            hashed_password="unused",
            role=role,
        )
        db.add(user)
        db.commit()
        token = create_access_token({"sub": str(user.id), "role": role})
    return {"Authorization": f"Bearer {token}"}


class SqlLog:
    """Records every SQL statement any engine runs while it is open."""

    def __init__(self):
        self.statements = []

    def _record(self, conn, cursor, statement, parameters, context, executemany):
        self.statements.append(statement)

    def __enter__(self):
        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        event.listen(Engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc):
        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        event.remove(Engine, "before_cursor_execute", self._record)
