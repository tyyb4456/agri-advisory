"""Counts Gemini calls, tokens and time for one turn. Holds no farmer data."""

import logging
import time

from celery.exceptions import SoftTimeLimitExceeded
from langchain.agents.middleware import AgentMiddleware
from sqlalchemy.orm import Session

from app.core import sync_db
from app.core.config import settings
from app.core.time import utcnow
from app.models.agent_run import AgentRun
from app.services import usage
from app.services.agent import memory

logger = logging.getLogger(__name__)


class Meter:
    """One attempt to answer one message."""

    def __init__(self, phone: str, channel: str, has_photo: bool):
        self._phone = phone
        self._started = time.monotonic()
        self.channel = channel
        self.has_photo = has_photo
        self.photo_reused = False
        # Of a turn that ends well: answered, rewritten or blocked (see runner._checked).
        self.outcome = "answered"
        self.photo_ms: int | None = None
        self.calls = self.input_tokens = self.output_tokens = 0

    def seconds(self) -> float:
        """Since the turn started."""
        return time.monotonic() - self._started

    def count_call(self):
        """
        Call this just before each Gemini call. It raises if Redis cannot count,
        and then the call must not be made.
        """
        usage.record_call(memory.redis_client, self._phone, self.channel, utcnow())
        self.calls += 1

    def add_tokens(self, message):
        tokens = getattr(message, "usage_metadata", None) or {}
        self.input_tokens += tokens.get("input_tokens") or 0
        self.output_tokens += tokens.get("output_tokens") or 0   # thinking included

    def save(self, outcome: str):
        """Write the record. The answer matters more, so a failure is only logged."""
        total_ms = int(self.seconds() * 1000)
        logger.info(
            f"Agent turn: {outcome}, {self.channel}, {settings.GEMINI_MODEL}, {self.calls} calls, "
            f"{self.input_tokens} + {self.output_tokens} tokens, {total_ms} ms"
        )
        try:
            with Session(sync_db.engine) as db:
                db.add(AgentRun(
                    channel=self.channel,
                    model=settings.GEMINI_MODEL,
                    has_photo=self.has_photo,
                    photo_reused=self.photo_reused,
                    calls=self.calls,
                    input_tokens=self.input_tokens,
                    output_tokens=self.output_tokens,
                    photo_ms=self.photo_ms,
                    total_ms=total_ms,
                    outcome=outcome[:60],
                ))
                db.commit()
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            logger.error(f"Could not save the record of an agent turn: {type(exc).__name__}")


class MeterCalls(AgentMiddleware):
    """Counts each call the agent loop makes, before it is made, and its tokens."""

    def __init__(self, meter: Meter):
        super().__init__()
        self._meter = meter

    def wrap_model_call(self, request, handler):
        self._meter.count_call()
        response = handler(request)
        for message in response.result:
            self._meter.add_tokens(message)
        return response
