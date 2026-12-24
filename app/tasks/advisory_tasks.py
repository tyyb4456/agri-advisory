# app/tasks/advisory_tasks.py

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

import redis as redis_lib
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core import counters, sync_db
from app.core.config import settings
from app.core.logs import mask_phone, message_ref
from app.core.time import utcnow
from app.services import contacts, locks, usage
from app.services.whatsapp import send_whatsapp_sync
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

redis_client = redis_lib.Redis.from_url(settings.REDIS_URL, decode_responses=True)

# Sent once, when a message has permanently failed. Never stored as an answer.
FAILURE_REPLY = (
    "معذرت، ابھی ہمارا سسٹم مصروف ہے۔ براہ کرم کچھ دیر بعد دوبارہ کوشش کریں۔\n\n"
    "Sorry, the advisory system is temporarily unavailable. "
    "Please try again in a few minutes."
)

# Sent for voice notes, videos, documents, stickers and other types we cannot read.
UNSUPPORTED_REPLY = (
    "معذرت، ہم ابھی صرف لکھا ہوا پیغام، فصل کی تصویر اور لوکیشن سمجھ سکتے ہیں۔ "
    "وائس نوٹ ابھی نہیں سنے جا سکتے۔ براہ کرم اپنا سوال لکھ کر بھیجیں۔\n\n"
    "Sorry, for now we can only read text messages, crop photos and locations. "
    "We cannot listen to voice notes yet. Please type your question."
)

# A farmer's messages are handled one at a time under this lock. It is held for
# one message only, never during a retry wait, and must outlive Celery's hard
# time limit (90 s) so a running job never loses it. If a worker dies, it
# expires on its own.
LOCK_TTL = 120  # seconds

# Messages the agent answers. Every other kind gets UNSUPPORTED_REPLY.
AGENT_KINDS = ("text", "image", "location")

MAX_AGENT_ATTEMPTS = 4
MAX_SEND_ATTEMPTS = 4
RETRY_DELAYS = (30, 60, 120)  # seconds, after the 1st, 2nd and 3rd failure

# A message processing for longer than this has lost its worker.
STUCK_AFTER = timedelta(minutes=5)
# A waiting row untouched for this long has probably lost its queued job. It
# must be longer than the longest retry delay (120 s).
REQUEUE_AFTER = timedelta(minutes=10)
# Past this age an answer is no longer useful to the farmer.
PENDING_EXPIRES_AFTER = timedelta(hours=24)


def _now() -> datetime:
    """The current UTC time. Replaced in tests."""
    return utcnow()


def lock_key(phone: str) -> str:
    return f"whatsapp:lock:{phone}"


def _retry_delay(failures: int) -> int:
    return RETRY_DELAYS[min(failures, len(RETRY_DELAYS)) - 1]


# ══ WhatsApp: one farmer at a time, in order ══════════════════

@celery_app.task(queue="advisory")
def process_farmer_messages(phone: str):
    """
    Handle the oldest unfinished message of one farmer, then wake up again.

    Any number of these may be queued for the same farmer. Only the one holding
    the farmer's lock does anything; the others return at once, because the
    holder looks for more messages after it releases the lock.
    """
    key = lock_key(phone)
    token = locks.acquire(redis_client, key, LOCK_TTL * 1000)
    if token is None:
        return {"status": "busy"}

    try:
        outcome, delay = _handle_next_message(phone)
    finally:
        try:
            locks.release(redis_client, key, token)
        except Exception as exc:
            logger.warning(f"Could not release the lock of {mask_phone(phone)}, it expires on its own: {exc}")

    # Checked after releasing the lock, so a message saved while we worked is
    # never missed: its own wake-up either got the lock or saw ours.
    if outcome == "retry":
        _wake(phone, countdown=delay)
    elif outcome in ("done", "idle") and _has_ready_message(phone):
        _wake(phone)
    return {"status": outcome}


def _wake(phone: str, countdown: int | None = None):
    try:
        if countdown:
            process_farmer_messages.apply_async(args=[phone], countdown=countdown)
        else:
            process_farmer_messages.delay(phone)
    except Exception as exc:
        # The cleanup job wakes waiting farmers, so the message is not lost.
        logger.error(f"Could not queue messages from {mask_phone(phone)}: {exc}")


def _head(db: Session, phone: str):
    """The farmer's oldest unfinished message, in the order they wrote them."""
    from app.models.whatsapp_message import MessageStatus, WhatsAppMessage

    return db.execute(
        select(WhatsAppMessage)
        .where(
            WhatsAppMessage.phone == phone,
            WhatsAppMessage.status.in_([MessageStatus.queued, MessageStatus.processing]),
        )
        .order_by(WhatsAppMessage.sent_at, WhatsAppMessage.id)
        .limit(1)
    ).scalars().first()


def _is_ready(head, now: datetime) -> bool:
    from app.models.whatsapp_message import MessageStatus

    return head.status == MessageStatus.queued and (
        head.next_attempt_at is None or head.next_attempt_at <= now
    )


def _has_ready_message(phone: str) -> bool:
    try:
        with Session(sync_db.engine) as db:
            head = _head(db, phone)
            return head is not None and _is_ready(head, _now())
    except Exception as exc:
        logger.error(f"Could not check for more messages from {mask_phone(phone)}: {exc}")
        return False


@dataclass
class _Job:
    """A claimed message, copied out of the database session."""

    id: int
    message_id: str
    phone: str
    kind: str
    text: str | None
    image_url: str | None
    latitude: float | None
    longitude: float | None
    agent_attempts: int
    send_attempts: int
    reply_kind: str | None
    reply_text: str | None
    started: datetime


def _handle_next_message(phone: str) -> tuple[str, int | None]:
    """
    Returns (outcome, retry delay). Outcomes:
      idle    - nothing to do
      waiting - the oldest message waits for its retry time
      stuck   - the oldest message is marked processing by a dead worker;
                the cleanup job will send the apology
      retry   - this attempt failed and will be tried again after the delay
      done    - the message reached its final state
      lost    - the cleanup job took the message over meanwhile
    """
    from app.models.whatsapp_message import MessageStatus, WhatsAppMessage

    now = _now()
    with Session(sync_db.engine) as db:
        head = _head(db, phone)
        if head is None:
            return "idle", None
        if head.status == MessageStatus.processing:
            # We hold the lock, so nobody is really working on it.
            logger.warning(
                f"Message {message_ref(head.message_id)} from {mask_phone(phone)} is stuck in processing; "
                f"the cleanup job will close it"
            )
            return "stuck", None
        if not _is_ready(head, now):
            return "waiting", None

        claimed = db.execute(
            update(WhatsAppMessage)
            .where(
                WhatsAppMessage.id == head.id,
                WhatsAppMessage.status == MessageStatus.queued,
            )
            .values(status=MessageStatus.processing, processing_started_at=now)
        ).rowcount
        db.commit()
        if not claimed:
            return "idle", None

        job = _Job(
            id=head.id,
            message_id=head.message_id,
            phone=head.phone,
            kind=head.kind,
            text=head.text,
            image_url=head.image_url,
            latitude=head.latitude,
            longitude=head.longitude,
            agent_attempts=head.agent_attempts,
            send_attempts=head.send_attempts,
            reply_kind=head.reply_kind,
            reply_text=head.reply_text,
            started=now,
        )

    if job.reply_text is None:
        outcome = _prepare_reply(job)
        if outcome is not None:
            return outcome
    return _send_reply(job)


def _save(job: _Job, **values) -> bool:
    """
    Update the claimed row, but only if it is still ours: the cleanup job may
    have taken over a row that ran far too long.
    """
    from app.models.whatsapp_message import MessageStatus, WhatsAppMessage

    with Session(sync_db.engine) as db:
        changed = db.execute(
            update(WhatsAppMessage)
            .where(
                WhatsAppMessage.id == job.id,
                WhatsAppMessage.status == MessageStatus.processing,
                WhatsAppMessage.processing_started_at == job.started,
            )
            .values(**values)
        ).rowcount
        db.commit()
    if not changed:
        logger.warning(f"Message {message_ref(job.message_id)} was taken over by the cleanup job")
    return bool(changed)


def _reached_limit(job: _Job, needs_gemini: bool) -> tuple[usage.Limit, int] | None:
    """
    The limit that stops this message, and the seconds until it ends.

    A message is counted once, on its first attempt; retries only look at the
    counter. The daily Gemini caps are checked on every attempt, because each
    one calls Gemini again.
    """
    key = usage.messages_key("whatsapp", job.phone)
    if job.agent_attempts == 0:
        count, seconds = counters.hit(redis_client, key, usage.HOUR)
    else:
        count = int(redis_client.get(key) or 0)
        seconds = max(1, redis_client.ttl(key))
    if count > settings.PHONE_MESSAGES_PER_HOUR:
        return usage.Limit.hourly, seconds
    if needs_gemini:
        now = _now()
        limit = usage.daily_limit(redis_client, job.phone, "whatsapp", now)
        if limit is not None:
            return limit, usage.seconds_left_today(now)
    return None


def _prepare_reply(job: _Job) -> tuple[str, int | None] | None:
    """
    Decide the reply text and save it before anything is sent, so a send retry
    never runs the agent again. Returns an outcome if there is nothing to send yet.
    """
    from app.models.advisory import AdvisoryStatus
    from app.models.whatsapp_message import MessageStatus
    from app.services.agent.llm import is_permanent_error
    from app.services.agent.profile import save_location

    agent_attempts = job.agent_attempts
    error = None
    command = contacts.command_in(job.text) if job.kind == "text" else None

    try:
        if command:
            # Before the limits: stopping the reports must always work.
            contacts.carry_out(command, job.phone, job.message_id)
        reached = _reached_limit(
            job, needs_gemini=job.kind in AGENT_KINDS and command is None
        )
        if reached is not None:
            limit, seconds = reached
            if job.kind == "location":
                # Needs no Gemini, so a limit does not stop it.
                save_location(job.phone, job.latitude, job.longitude)
            _update_advisory(
                job.message_id, status=AdvisoryStatus.failed, image_b64=None
            )
            error = f"not answered: {limit.value}"
            if not usage.claim_notice(
                redis_client, job.phone, limit, job.message_id, seconds, _now()
            ):
                saved = _save(
                    job,
                    status=MessageStatus.failed,
                    next_attempt_at=None,
                    error=f"{error}, the notice was sent before",
                )
                return ("done" if saved else "lost"), None
            reply_kind, reply_text = "notice", usage.NOTICES[limit]
        elif job.kind not in AGENT_KINDS:
            reply_kind = "notice"
            reply_text = contacts.with_notice(job.phone, UNSUPPORTED_REPLY)
        elif command:
            reply_kind = "notice"
            reply_text = contacts.with_notice(job.phone, contacts.REPLIES[command])
        else:
            agent_attempts += 1
            reply_kind = "answer"
            reply_text = contacts.with_notice(job.phone, _run_agent(job))
    except Exception as exc:
        agent_attempts = job.agent_attempts + 1
        error = f"agent failed: {exc!r}"[:1000]
        logger.error(
            f"Agent failed for message {message_ref(job.message_id)} from {mask_phone(job.phone)} "
            f"(attempt {agent_attempts}/{MAX_AGENT_ATTEMPTS}): {exc!r}"
        )
        if not is_permanent_error(exc) and agent_attempts < MAX_AGENT_ATTEMPTS:
            delay = _retry_delay(agent_attempts)
            _update_advisory(job.message_id, status=AdvisoryStatus.pending)
            if not _save(
                job,
                status=MessageStatus.queued,
                agent_attempts=agent_attempts,
                next_attempt_at=_now() + timedelta(seconds=delay),
                error=error,
            ):
                return "lost", None
            return "retry", delay

        _update_advisory(
            job.message_id, status=AdvisoryStatus.failed, image_b64=None
        )
        reply_kind, reply_text = "apology", FAILURE_REPLY

    values = dict(
        agent_attempts=agent_attempts, reply_kind=reply_kind, reply_text=reply_text
    )
    if error:
        values["error"] = error
    if not _save(job, **values):
        return "lost", None
    job.reply_kind, job.reply_text = reply_kind, reply_text
    return None


def _send_reply(job: _Job) -> tuple[str, int | None]:
    from app.models.whatsapp_message import MessageStatus

    result = send_whatsapp_sync(job.phone, job.reply_text)
    sends = job.send_attempts + 1

    if result.ok:
        final = (
            MessageStatus.failed if job.reply_kind == "apology" else MessageStatus.answered
        )
        _save(
            job,
            status=final,
            send_attempts=sends,
            next_attempt_at=None,
            reply_sent_at=_now(),
            reply_wamid=result.message_id,
        )
        contacts.note_sent(job.phone, job.reply_text)
        return "done", None

    error = f"not sent: {result.error}"[:1000]
    if result.temporary and sends < MAX_SEND_ATTEMPTS:
        delay = _retry_delay(sends)
        if not _save(
            job,
            status=MessageStatus.queued,
            send_attempts=sends,
            next_attempt_at=_now() + timedelta(seconds=delay),
            error=error,
        ):
            return "lost", None
        return "retry", delay

    logger.error(f"Giving up on the reply to message {message_ref(job.message_id)}: {result.error}")
    _save(job, status=MessageStatus.failed, send_attempts=sends, error=error)
    return "done", None


def _run_agent(job: _Job) -> str:
    """Run one agent turn. Registered farmers also get an advisory row."""
    from app.models.advisory import AdvisoryStatus
    from app.services.agent.runner import run_agent_turn

    advisory_id = _open_advisory(job)
    reply = run_agent_turn(
        phone=job.phone,
        request_key=f"whatsapp:{job.message_id}",
        advisory_id=advisory_id,
        text=job.text,
        image_url=job.image_url,
        latitude=job.latitude,
        longitude=job.longitude,
    )
    _update_advisory(
        job.message_id,
        status=AdvisoryStatus.completed,
        response_text=reply,
        image_b64=None,
    )
    return reply


def _open_advisory(job: _Job) -> uuid.UUID | None:
    """
    Keep the dashboard's advisory history for registered farmers. Checked when
    the message is handled, so a farmer who registered a moment ago is seen.
    Returns the id of the row, or None for someone who is not registered.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus
    from app.models.farmer import Farmer

    with Session(sync_db.engine) as db:
        registered = db.scalar(
            select(Farmer.id).where(
                Farmer.phone_number == job.phone, Farmer.is_active == True
            )
        )
        if not registered:
            return None

        advisory = db.scalar(
            select(AdvisoryRequest).where(AdvisoryRequest.message_id == job.message_id)
        )
        if advisory is None:
            if job.kind == "location":
                query_text = (
                    f"[Farmer shared live location: {job.latitude}, {job.longitude}]"
                )
            else:
                query_text = job.text or None
            advisory = AdvisoryRequest(
                farmer_phone=job.phone,
                message_id=job.message_id,
                query_text=query_text,
                image_url=job.image_url,
                has_image=job.image_url is not None,
                channel="whatsapp",
            )
            db.add(advisory)
        advisory.status = AdvisoryStatus.processing
        advisory.processing_started_at = job.started
        db.commit()
        return advisory.id


def _update_advisory(message_id: str, **values):
    from app.models.advisory import AdvisoryRequest

    try:
        with Session(sync_db.engine) as db:
            db.execute(
                update(AdvisoryRequest)
                .where(AdvisoryRequest.message_id == message_id)
                .values(**values)
            )
            db.commit()
    except Exception as exc:
        logger.error(f"Could not update the advisory for message {message_ref(message_id)}: {exc}")


# ══ Web advisories ════════════════════════════════════════════

@celery_app.task(bind=True, max_retries=3, queue="advisory")
def process_advisory_request(
    self,
    advisory_request_id: str,
    reclaim: bool = False,
    **_old_arguments,
):
    """
    Process one web advisory request through the conversational agent.

    WhatsApp messages go through process_farmer_messages instead. Jobs queued
    by older code may still carry latitude/longitude; they are ignored.

    The same request may be queued more than once, so a worker must claim the
    row (pending → processing) before answering. `reclaim` is set on a retry
    whose row could not be put back to pending.

    Status machine:
        pending → processing → completed  (image_b64 cleared)
                             → failed     (image_b64 cleared)
                             → pending    (temporary error, waiting to retry;
                                           image_b64 is kept)

    Permanent errors (bad API key, unknown model) skip the retries.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus
    from app.services.agent.llm import is_permanent_error
    from app.services.agent.runner import run_agent_turn

    try:
        logger.info(
            f"Processing advisory {advisory_request_id} "
            f"(attempt {self.request.retries + 1})"
        )

        # A redelivered job means its previous worker died while processing.
        redelivered = (self.request.delivery_info or {}).get("redelivered", False)
        claim = _claim_advisory(
            uuid.UUID(advisory_request_id),
            allow_processing=reclaim or bool(redelivered),
        )
        if claim is None:
            logger.info(
                f"Advisory {advisory_request_id} is missing, finished or "
                f"being handled by another worker"
            )
            return

        # The cap may have been reached while the question waited in the queue.
        limit = usage.daily_limit(redis_client, claim.farmer_phone, "web", _now())
        if limit is not None:
            _close_web_advisory(claim)
            logger.warning(f"Advisory {advisory_request_id} not answered: {limit.value}")
            return {"status": "failed", "request_id": advisory_request_id}

        # No database session is open from here until the answer is saved: the
        # agent can take a minute, and the photo was copied out by the claim.
        response = run_agent_turn(
            phone=claim.farmer_phone,
            request_key=f"web:{claim.id}",
            advisory_id=claim.id,
            text=claim.query_text,
            image_url=claim.image_url,
            image_b64=claim.image_b64,
            channel="web",
        )

        if not _finish_advisory(claim, response):
            logger.warning(
                f"Advisory {advisory_request_id} was closed by the cleanup job "
                f"while the agent ran; the answer is not saved"
            )
            return {"status": "lost", "request_id": advisory_request_id}

        logger.info(f"Completed advisory {advisory_request_id}")
        return {"status": "completed", "request_id": advisory_request_id}

    except Exception as exc:
        logger.error(
            f"Advisory task failed "
            f"(attempt {self.request.retries + 1}/{self.max_retries + 1}): {exc}"
        )

        if is_permanent_error(exc) or self.request.retries >= self.max_retries:
            try:
                with Session(sync_db.engine) as db:
                    adv = db.get(AdvisoryRequest, uuid.UUID(advisory_request_id))
                    if adv:
                        adv.status    = AdvisoryStatus.failed
                        adv.image_b64 = None
                        db.commit()
                        logger.error(
                            f"Advisory {advisory_request_id} permanently failed "
                            f"after {self.request.retries + 1} attempt(s)"
                        )
            except Exception as db_exc:
                logger.error(f"Failed to mark advisory as failed: {db_exc}")
            return {"status": "failed", "request_id": advisory_request_id}

        was_reset = _set_pending_for_retry(advisory_request_id)
        countdown = 30 * (2 ** self.request.retries)
        logger.info(f"Retrying advisory {advisory_request_id} in {countdown}s")
        raise self.retry(
            exc=exc,
            countdown=countdown,
            kwargs={**(self.request.kwargs or {}), "reclaim": not was_reset},
        ) from exc


@dataclass
class _Claim:
    """A claimed web advisory, copied out of the database session."""

    id: uuid.UUID
    started: datetime
    farmer_phone: str
    query_text: str | None
    image_url: str | None
    image_b64: str | None


def _claim_advisory(advisory_id: uuid.UUID, allow_processing: bool = False) -> _Claim | None:
    """
    Atomically move a row to processing and copy out what the agent needs.
    Only one worker can succeed; the others get None.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    claimable = [AdvisoryStatus.pending]
    if allow_processing:
        claimable.append(AdvisoryStatus.processing)

    started = _now()
    with Session(sync_db.engine) as db:
        result = db.execute(
            update(AdvisoryRequest)
            .where(
                AdvisoryRequest.id == advisory_id,
                AdvisoryRequest.status.in_(claimable),
            )
            .values(status=AdvisoryStatus.processing, processing_started_at=started)
        )
        db.commit()
        if result.rowcount != 1:
            return None
        row = db.execute(
            select(
                AdvisoryRequest.farmer_phone,
                AdvisoryRequest.query_text,
                AdvisoryRequest.image_url,
                AdvisoryRequest.image_b64,
            ).where(AdvisoryRequest.id == advisory_id)
        ).one()
    return _Claim(advisory_id, started, *row)


def _close_web_advisory(claim: _Claim):
    """Fail a row that will not be answered, and erase its photo."""
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    with Session(sync_db.engine) as db:
        db.execute(
            update(AdvisoryRequest)
            .where(
                AdvisoryRequest.id == claim.id,
                AdvisoryRequest.status == AdvisoryStatus.processing,
                AdvisoryRequest.processing_started_at == claim.started,
            )
            .values(status=AdvisoryStatus.failed, image_b64=None)
        )
        db.commit()


def _finish_advisory(claim: _Claim, response: str) -> bool:
    """
    Save the answer and erase the photo, but only if the row is still ours: the
    cleanup job may have failed it while the agent ran. The photo is erased
    either way.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    with Session(sync_db.engine) as db:
        saved = db.execute(
            update(AdvisoryRequest)
            .where(
                AdvisoryRequest.id == claim.id,
                AdvisoryRequest.status == AdvisoryStatus.processing,
                AdvisoryRequest.processing_started_at == claim.started,
            )
            .values(
                status=AdvisoryStatus.completed,
                response_text=response,
                image_b64=None,
            )
        ).rowcount
        if not saved:
            db.execute(
                update(AdvisoryRequest)
                .where(AdvisoryRequest.id == claim.id)
                .values(image_b64=None)
            )
        db.commit()
    return bool(saved)


def _set_pending_for_retry(advisory_request_id: str) -> bool:
    """
    Put a row back to pending while it waits for its next attempt, so the
    stuck-job cleanup leaves it alone. The next claim records a new start time.
    Returns False if the row could not be updated.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    try:
        with Session(sync_db.engine) as db:
            advisory = db.get(AdvisoryRequest, uuid.UUID(advisory_request_id))
            if advisory and advisory.status == AdvisoryStatus.processing:
                advisory.status = AdvisoryStatus.pending
                db.commit()
        return True
    except Exception as exc:
        logger.error(f"Could not reset advisory {advisory_request_id}: {exc}")
        return False


# ══ Scheduled jobs ════════════════════════════════════════════

@celery_app.task(bind=True, max_retries=2)
def cleanup_stuck_advisories(self):
    """
    Runs every 10 minutes via Celery Beat.

    WhatsApp messages:
      - processing for over 5 minutes: the worker died. No new agent run; the
        farmer gets the apology, once.
      - waiting for over a day: the farmer gets the apology, once.
      - waiting and untouched for 10 minutes: the farmer's worker is woken.
    Web advisories:
      - processing for over 5 minutes, by processing_started_at: failed, photo
        cleared.
      - pending but never picked up: queued again; after a day, failed.
    """
    now = _now()
    try:
        stuck = _fail_stuck_web_advisories(now)
        return {
            "stuck_found": stuck,
            **_recover_pending_advisories(now),
            **_clean_up_messages(now),
        }
    except Exception as exc:
        raise self.retry(exc=exc, countdown=60) from exc


def _fail_stuck_web_advisories(now: datetime) -> int:
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    started = func.coalesce(
        AdvisoryRequest.processing_started_at, AdvisoryRequest.updated_at
    )
    with Session(sync_db.engine) as db:
        stuck = db.execute(
            select(AdvisoryRequest.id).where(
                AdvisoryRequest.status == AdvisoryStatus.processing,
                AdvisoryRequest.channel != "whatsapp",
                started < now - STUCK_AFTER,
            )
        ).scalars().all()
        for advisory_id in stuck:
            db.execute(
                update(AdvisoryRequest)
                .where(
                    AdvisoryRequest.id == advisory_id,
                    AdvisoryRequest.status == AdvisoryStatus.processing,
                )
                .values(status=AdvisoryStatus.failed, image_b64=None)
            )
            logger.warning(f"Marked stuck advisory {advisory_id} as failed, photo cleared")
        db.commit()
    return len(stuck)


def _recover_pending_advisories(now: datetime | None = None) -> dict:
    """Re-queue web rows that were never picked up, and expire very old ones."""
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    now = now or _now()
    # WhatsApp rows belong to the message queue, which handles them in order.
    pending = (
        (AdvisoryRequest.status == AdvisoryStatus.pending)
        & (AdvisoryRequest.channel != "whatsapp")
    )

    with Session(sync_db.engine) as db:
        expired = db.execute(
            update(AdvisoryRequest)
            .where(pending, AdvisoryRequest.created_at < now - PENDING_EXPIRES_AFTER)
            .values(status=AdvisoryStatus.failed, image_b64=None)
        ).rowcount
        db.commit()
        if expired:
            logger.warning(f"Expired {expired} advisories pending for over a day")

        waiting = db.execute(
            select(AdvisoryRequest.id)
            .where(pending, AdvisoryRequest.updated_at < now - REQUEUE_AFTER)
            .order_by(AdvisoryRequest.created_at)
        ).scalars().all()

        requeued = 0
        for advisory_id in waiting:
            try:
                process_advisory_request.delay(str(advisory_id))
            except Exception as exc:
                logger.error(f"Queue unavailable, will try again next run: {exc}")
                break
            # Refresh the row so the next run does not queue it again.
            db.execute(
                update(AdvisoryRequest)
                .where(AdvisoryRequest.id == advisory_id, pending)
                .values(updated_at=now)
            )
            db.commit()
            requeued += 1

        if requeued:
            logger.warning(f"Re-queued {requeued} advisories that were never picked up")

    return {"requeued": requeued, "expired": expired}


def _clean_up_messages(now: datetime) -> dict:
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus
    from app.models.whatsapp_message import MessageStatus, WhatsAppMessage

    Msg = WhatsAppMessage
    apology = dict(
        status=MessageStatus.queued,
        reply_kind="apology",
        reply_text=FAILURE_REPLY,
        next_attempt_at=None,
        updated_at=now,
    )
    started = func.coalesce(Msg.processing_started_at, Msg.updated_at)

    with Session(sync_db.engine) as db:
        stuck = db.execute(
            select(Msg.id, Msg.phone, Msg.message_id).where(
                Msg.status == MessageStatus.processing,
                started < now - STUCK_AFTER,
            )
        ).all()
        expired = db.execute(
            select(Msg.id, Msg.phone, Msg.message_id).where(
                Msg.status == MessageStatus.queued,
                Msg.created_at < now - PENDING_EXPIRES_AFTER,
                or_(Msg.reply_kind.is_(None), Msg.reply_kind != "apology"),
            )
        ).all()

        given_up = []
        for rows, status, reason in (
            (stuck, MessageStatus.processing, "stuck in processing, worker lost"),
            (expired, MessageStatus.queued, "not answered within a day"),
        ):
            for row in rows:
                changed = db.execute(
                    update(Msg)
                    .where(Msg.id == row.id, Msg.status == status)
                    .values(**apology, error=reason)
                ).rowcount
                if changed:
                    given_up.append(row)
                    logger.warning(
                        f"Message {message_ref(row.message_id)} from {mask_phone(row.phone)}: {reason}; "
                        f"sending the apology"
                    )
                    db.execute(
                        update(AdvisoryRequest)
                        .where(
                            AdvisoryRequest.message_id == row.message_id,
                            AdvisoryRequest.status.in_(
                                [AdvisoryStatus.pending, AdvisoryStatus.processing]
                            ),
                        )
                        .values(status=AdvisoryStatus.failed, image_b64=None)
                    )
        db.commit()

        forgotten = db.execute(
            select(Msg.phone).distinct().where(
                Msg.status == MessageStatus.queued,
                Msg.updated_at < now - REQUEUE_AFTER,
                or_(Msg.next_attempt_at.is_(None), Msg.next_attempt_at <= now),
            )
        ).scalars().all()

        phones = list(dict.fromkeys([row.phone for row in given_up] + list(forgotten)))
        woken = 0
        for phone in phones:
            try:
                process_farmer_messages.delay(phone)
            except Exception as exc:
                logger.error(f"Queue unavailable, will try again next run: {exc}")
                break
            # Touch the rows so the next run does not wake them again.
            db.execute(
                update(Msg)
                .where(
                    Msg.phone == phone,
                    Msg.status == MessageStatus.queued,
                    Msg.updated_at < now - REQUEUE_AFTER,
                )
                .values(updated_at=now)
            )
            db.commit()
            woken += 1

    return {"messages_given_up": len(given_up), "farmers_woken": woken}


@celery_app.task
def purge_stale_image_blobs():
    """
    Runs once daily via Celery Beat.

    Safety net: clears image_b64 on any advisory_requests row last updated more
    than 24 hours ago, in case a code path above missed it.
    """
    from app.models.advisory import AdvisoryRequest

    cutoff = _now() - timedelta(hours=24)

    try:
        with Session(sync_db.engine) as db:
            result = db.execute(
                update(AdvisoryRequest)
                .where(
                    AdvisoryRequest.image_b64.isnot(None),
                    AdvisoryRequest.updated_at < cutoff,
                )
                .values(image_b64=None)
            )
            db.commit()

            cleared = result.rowcount
            if cleared:
                logger.info(f"purge_stale_image_blobs: cleared {cleared} stale blob(s)")
            return {"cleared": cleared}

    except Exception as exc:
        logger.error(f"purge_stale_image_blobs failed: {exc}")
        raise
