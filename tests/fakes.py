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

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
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
        self.values[key] = str(int(self.values.get(key, 0)) + 1)
        return int(self.values[key])

    async def eval(self, script, numkeys, key, *arguments):
        """The counter script, and the one that checks login codes."""
        from app.core import counters
        from app.services import login

        assert numkeys == 1
        if script == login.CHECK_SCRIPT:
            digest, most = arguments
            tries, _, saved = self.values.get(key, "").partition(":")
            if not saved:
                return 0
            if saved == digest or int(tries) + 1 >= most:
                await self.delete(key)
            else:
                self.values[key] = f"{int(tries) + 1}:{saved}"
            return int(saved == digest)

        assert script == counters.COUNT_SCRIPT
        [seconds] = arguments
        count = await self.incr(key)
        if self.ttls.get(key) is None:
            self.ttls[key] = int(seconds)
        return [count, self.ttls[key]]


class FakeRedis:
    """Stands in for the workers' Redis connection: the farmer lock and the counters."""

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

    def ttl(self, key):
        if key not in self.values:
            return -2
        expiry = self.expiry_ms.get(key)
        return -1 if expiry is None else expiry // 1000

    def delete(self, *keys):
        for key in keys:
            self.values.pop(key, None)
            self.expiry_ms.pop(key, None)

    def scan_iter(self, match):
        from fnmatch import fnmatchcase

        return iter([key for key in self.values if fnmatchcase(key, match)])

    def eval(self, script, numkeys, key, argument):
        """The lock release script and the counter script."""
        from app.core import counters
        from app.services import locks

        assert numkeys == 1
        if script == counters.COUNT_SCRIPT:
            self.values[key] = str(int(self.values.get(key, 0)) + 1)
            if self.expiry_ms.get(key) is None:
                self.expiry_ms[key] = int(argument) * 1000
            return [int(self.values[key]), self.expiry_ms[key] // 1000]

        assert script == locks.RELEASE_SCRIPT
        if self.values.get(key) == argument:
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


def cheap_hash(password) -> str:
    """A real bcrypt hash with the lowest cost, for tests that log in many times."""
    from app.core.security import pwd_context

    return pwd_context.using(bcrypt__rounds=4).hash(password)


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
        token = create_access_token(user)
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


# ── Phase 7 helpers ───────────────────────────────────────────

GRAPH_PHOTO = "https://graph.facebook.com/v25.0/123"
MEDIA_PHOTO = "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=1"

RUST = {
    "shows_plant": True,
    "has_disease": True,
    "disease_name": "Yellow rust",
    "confidence": "high",
    "severity": "moderate",
    "symptoms_observed": ["yellow stripes of 2-5 mm on the leaf"],
    "description": "Yellow stripes along the leaf veins.",
}


class FakeGemini:
    """
    Stands in for both Gemini models. `diagnoses` answers calls that contain a
    photo and `replies` answers the agent. An exception in a list is raised, a
    dict is sent as JSON. An empty list gives a good answer.
    """

    def __init__(self):
        from langchain_core.language_models import BaseChatModel
        from langchain_core.messages import AIMessage
        from langchain_core.outputs import ChatGeneration, ChatResult

        self.diagnoses, self.replies = [], []
        self.photo_calls, self.agent_calls, self.tools = [], [], []
        self.before_call = lambda: None
        owner = self

        class Model(BaseChatModel):
            @property
            def _llm_type(self):
                return "fake"

            def bind_tools(self, tools, **kwargs):
                owner.tools = [tool.name for tool in tools]
                return self

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                owner.before_call()
                photo = any(
                    isinstance(part, dict) and part.get("type") == "image_url"
                    for message in messages if isinstance(message.content, list)
                    for part in message.content
                )
                (owner.photo_calls if photo else owner.agent_calls).append(messages)
                script = owner.diagnoses if photo else owner.replies
                step = script.pop(0) if script else (RUST if photo else "answer")
                if isinstance(step, BaseException):
                    raise step
                if isinstance(step, dict):
                    step = json.dumps(step)
                if isinstance(step, str):
                    step = AIMessage(content=step, usage_metadata={
                        "input_tokens": 100, "output_tokens": 10, "total_tokens": 110,
                    })
                return ChatResult(generations=[ChatGeneration(message=step)])

        self.model = Model()

    def system_prompt(self) -> str:
        """The system prompt of the last agent call."""
        return self.agent_calls[-1][0].content

    def turn(self) -> dict:
        """The JSON the agent got as the last message from the farmer."""
        human = [m for m in self.agent_calls[-1] if m.type == "human"]
        return json.loads(human[-1].content)


# ── Phase 8 helpers ───────────────────────────────────────────

def wants_reports(db, phone, wrote_hours_ago=1):
    """This farmer asked for weekly reports and wrote to us lately."""
    from datetime import timedelta

    from app.core.time import utcnow
    from app.models.contact import Contact
    from app.models.whatsapp_message import MessageStatus, WhatsAppMessage

    db.add(Contact(phone=phone, weekly_report=True, weekly_report_at=utcnow()))
    if wrote_hours_ago is not None:
        db.add(WhatsAppMessage(
            message_id=f"wamid.old{phone}", phone=phone, kind="text", text="hi",
            sent_at=utcnow() - timedelta(hours=wrote_hours_ago), status=MessageStatus.answered,
        ))


def farmer_headers(engine, phone="+923001234567", name="Ali") -> dict:
    """The headers of this farmer in the portal. Adds the farmer if needed."""
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from app.core.security import create_farmer_token
    from app.models.farmer import Farmer

    with Session(engine) as db:
        farmer = db.scalar(select(Farmer).where(Farmer.phone_number == phone))
        if farmer is None:
            farmer = Farmer(phone_number=phone, name=name)
            db.add(farmer)
            db.commit()
        return {"Authorization": f"Bearer {create_farmer_token(farmer)}"}
