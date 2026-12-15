# app/tasks/advisory_tasks.py

import logging
import uuid
from datetime import datetime, timedelta
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session
from app.tasks.celery_app import celery_app
from app.core.config import settings

logger = logging.getLogger(__name__)

sync_engine = create_engine(
    settings.DATABASE_URL.replace("postgresql+asyncpg", "postgresql+psycopg2")
)

# Sent once, when a message has permanently failed. Never stored as an answer.
FAILURE_REPLY = (
    "معذرت، ابھی ہمارا سسٹم مصروف ہے۔ براہ کرم کچھ دیر بعد دوبارہ کوشش کریں۔\n\n"
    "Sorry, the advisory system is temporarily unavailable. "
    "Please try again in a few minutes."
)

# A pending row older than this was probably never queued. It must be longer than
# the longest retry delay of process_advisory_request (120s).
REQUEUE_AFTER = timedelta(minutes=10)
# Past this age an answer is no longer useful to the farmer.
PENDING_EXPIRES_AFTER = timedelta(hours=24)


@celery_app.task(bind=True, max_retries=3, queue="advisory")
def process_advisory_request(
    self,
    advisory_request_id: str,
    latitude: float | None = None,
    longitude: float | None = None,
    reclaim: bool = False,
):
    """
    Process one advisory request end-to-end through the conversational agent.

    The same request may be queued more than once, so a worker must claim the
    row (pending → processing) before answering. `reclaim` is set on a retry
    whose row could not be put back to pending.

    Status machine:
        pending → processing → completed  (image_b64 cleared here + by DB trigger)
                             → failed     (image_b64 cleared here + by DB trigger)
                             → pending    (temporary error, waiting to retry;
                                           image_b64 is kept)

    Permanent errors (bad API key, unknown model) skip the retries.

    image_b64 is cleared in the app layer AND the DB trigger fires as a
    belt-and-suspenders. Either one alone is sufficient; both together means
    the blob is guaranteed gone regardless of which code path ran.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus
    from app.services.advisory_agent import is_permanent_error, run_agent_turn

    try:
        logger.info(
            f"Processing advisory {advisory_request_id} "
            f"(attempt {self.request.retries + 1})"
        )

        # A redelivered job means its previous worker died while processing.
        redelivered = (self.request.delivery_info or {}).get("redelivered", False)
        if not _claim_advisory(
            uuid.UUID(advisory_request_id),
            allow_processing=reclaim or bool(redelivered),
        ):
            logger.info(
                f"Advisory {advisory_request_id} is missing, finished or "
                f"being handled by another worker"
            )
            return

        with Session(sync_engine) as db:
            advisory = db.execute(
                select(AdvisoryRequest).where(
                    AdvisoryRequest.id == uuid.UUID(advisory_request_id)
                )
            ).scalar_one_or_none()

            if not advisory:
                logger.error(f"Advisory {advisory_request_id} not found")
                return

            response = run_agent_turn(
                phone=advisory.farmer_phone,
                text=advisory.query_text,
                image_url=advisory.image_url,
                image_b64=advisory.image_b64,
                image_media_type=advisory.image_media_type,
                latitude=latitude,
                longitude=longitude,
            )

            advisory.status       = AdvisoryStatus.completed
            advisory.response_text = response
            advisory.image_b64    = None   # app-layer clear (DB trigger also fires)
            db.commit()

            if advisory.channel == "whatsapp":
                _send_whatsapp_reply(advisory.farmer_phone, response)

            logger.info(f"Completed advisory {advisory_request_id}")
            return {"status": "completed", "request_id": advisory_request_id}

    except Exception as exc:
        logger.error(
            f"Advisory task failed "
            f"(attempt {self.request.retries + 1}/{self.max_retries + 1}): {exc}"
        )

        if is_permanent_error(exc) or self.request.retries >= self.max_retries:
            whatsapp_phone = None
            try:
                with Session(sync_engine) as db:
                    adv = db.execute(
                        select(AdvisoryRequest).where(
                            AdvisoryRequest.id == uuid.UUID(advisory_request_id)
                        )
                    ).scalar_one_or_none()
                    if adv:
                        adv.status    = AdvisoryStatus.failed
                        adv.image_b64 = None  # clear blob on failure too
                        if adv.channel == "whatsapp":
                            whatsapp_phone = adv.farmer_phone
                        db.commit()
                        logger.error(
                            f"Advisory {advisory_request_id} permanently failed "
                            f"after {self.request.retries + 1} attempt(s)"
                        )
            except Exception as db_exc:
                logger.error(f"Failed to mark advisory as failed: {db_exc}")

            if whatsapp_phone:
                _send_whatsapp_reply(whatsapp_phone, FAILURE_REPLY)
            return {"status": "failed", "request_id": advisory_request_id}
        else:
            was_reset = _set_pending_for_retry(advisory_request_id)
            countdown = 30 * (2 ** self.request.retries)
            logger.info(
                f"Retrying advisory {advisory_request_id} in {countdown}s"
            )
            raise self.retry(
                exc=exc,
                countdown=countdown,
                kwargs={**(self.request.kwargs or {}), "reclaim": not was_reset},
            )


@celery_app.task(bind=True, max_retries=2, queue="advisory")
def process_whatsapp_message(
    self,
    phone: str,
    text: str | None = None,
    image_url: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
):
    """
    Run one agent turn for a farmer who is not registered yet.

    Onboarding happens inside the conversation, so there is no advisory row to
    update here. Once the agent saves the profile, later messages take the
    registered/advisory path.
    """
    from app.services.advisory_agent import is_permanent_error, run_agent_turn

    try:
        response = run_agent_turn(
            phone=phone,
            text=text,
            image_url=image_url,
            latitude=latitude,
            longitude=longitude,
        )
        _send_whatsapp_reply(phone, response)
        return {"status": "completed", "phone": phone}

    except Exception as exc:
        logger.error(
            f"WhatsApp agent turn failed for {phone} "
            f"(attempt {self.request.retries + 1}/{self.max_retries + 1}): {exc}"
        )
        if is_permanent_error(exc) or self.request.retries >= self.max_retries:
            _send_whatsapp_reply(phone, FAILURE_REPLY)
            return {"status": "failed", "phone": phone}
        raise self.retry(exc=exc, countdown=30 * (2 ** self.request.retries))


@celery_app.task(bind=True, max_retries=2)
def cleanup_stuck_advisories(self):
    """
    Runs every 10 minutes via Celery Beat.
    Finds advisory requests stuck in 'processing' for > 5 minutes
    and marks them failed. Clears their image_b64 at the same time.
    Also re-queues requests that were saved but never reached the queue.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    cutoff = datetime.utcnow() - timedelta(minutes=5)

    try:
        with Session(sync_engine) as db:
            stuck = db.execute(
                select(AdvisoryRequest).where(
                    AdvisoryRequest.status == AdvisoryStatus.processing,
                    AdvisoryRequest.updated_at < cutoff,
                )
            ).scalars().all()

            for adv in stuck:
                adv.status    = AdvisoryStatus.failed
                adv.image_b64 = None
                logger.warning(
                    f"Marked stuck advisory {adv.id} as failed, blob cleared"
                )

            db.commit()
            if stuck:
                logger.info(f"Cleaned up {len(stuck)} stuck advisory requests")

        return {"stuck_found": len(stuck), **_recover_pending_advisories()}

    except Exception as exc:
        raise self.retry(exc=exc, countdown=60)


@celery_app.task
def purge_stale_image_blobs():
    """
    Runs once daily via Celery Beat.

    Safety net — finds any advisory_requests row that:
      - Still has image_b64 set (blob not cleared)
      - Was last updated more than 24 hours ago

    This catches rows that slipped through the trigger and task-level
    clears — e.g. if the DB was modified directly, or a migration
    was applied to an already-running instance.

    Uses a bulk UPDATE for efficiency — no Python loop needed.
    The partial index ix_advisory_b64_cleanup makes this fast even
    on large tables because it only indexes rows with image_b64 IS NOT NULL.
    """
    from app.models.advisory import AdvisoryRequest

    cutoff = datetime.utcnow() - timedelta(hours=24)

    try:
        with Session(sync_engine) as db:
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
                logger.info(
                    f"purge_stale_image_blobs: cleared {cleared} stale blob(s)"
                )
            return {"cleared": cleared}

    except Exception as exc:
        logger.error(f"purge_stale_image_blobs failed: {exc}")
        raise


def _claim_advisory(advisory_id: uuid.UUID, allow_processing: bool = False) -> bool:
    """Atomically move a row to processing. Only one worker can succeed."""
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    claimable = [AdvisoryStatus.pending]
    if allow_processing:
        claimable.append(AdvisoryStatus.processing)

    with Session(sync_engine) as db:
        result = db.execute(
            update(AdvisoryRequest)
            .where(
                AdvisoryRequest.id == advisory_id,
                AdvisoryRequest.status.in_(claimable),
            )
            .values(status=AdvisoryStatus.processing)
        )
        db.commit()
        return result.rowcount == 1


def _recover_pending_advisories() -> dict:
    """Re-queue pending rows that were never picked up, and expire very old ones."""
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    now = datetime.utcnow()
    pending = AdvisoryRequest.status == AdvisoryStatus.pending

    with Session(sync_engine) as db:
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


def _set_pending_for_retry(advisory_request_id: str) -> bool:
    """
    Put a row back to pending while it waits for its next attempt.

    cleanup_stuck_advisories fails rows that stay in 'processing' too long and
    deletes their photo. The status change also refreshes updated_at, so each
    attempt gets its own 5 minutes. Returns False if the row could not be updated.
    """
    from app.models.advisory import AdvisoryRequest, AdvisoryStatus

    try:
        with Session(sync_engine) as db:
            advisory = db.get(AdvisoryRequest, uuid.UUID(advisory_request_id))
            if advisory and advisory.status == AdvisoryStatus.processing:
                advisory.status = AdvisoryStatus.pending
                db.commit()
        return True
    except Exception as exc:
        logger.error(f"Could not reset advisory {advisory_request_id}: {exc}")
        return False


def _send_whatsapp_reply(phone: str, text: str):
    import asyncio
    from app.services.whatsapp import send_whatsapp_message
    try:
        asyncio.run(send_whatsapp_message(phone, text))
    except Exception as e:
        logger.error(f"WhatsApp reply failed for {phone}: {e}")