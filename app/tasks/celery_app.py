# app/tasks/celery_app.py

from celery import Celery, signals
from celery.schedules import crontab
from app.core import errors, logs
from app.core.config import settings
from app.tasks.beat import ROUND_SECONDS

celery_app = Celery(
    "agri_advisory",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "app.tasks.advisory_tasks",
        "app.tasks.report_tasks",
        "app.tasks.login_tasks",
        "app.tasks.retention_tasks",
    ]
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Karachi",
    enable_utc=True,

    # Tasks without a route go here. Workers must read it (-Q in docker-compose.yml).
    task_default_queue="default",
    task_routes={
        "app.tasks.advisory_tasks.process_advisory_request":    {"queue": "advisory"},
        "app.tasks.advisory_tasks.process_farmer_messages":     {"queue": "advisory"},
        "app.tasks.login_tasks.send_login_code":               {"queue": "advisory"},
        "app.tasks.advisory_tasks.cleanup_stuck_advisories":    {"queue": "default"},
        "app.tasks.advisory_tasks.purge_stale_image_blobs":     {"queue": "default"},
        "app.tasks.retention_tasks.delete_old_data":           {"queue": "default"},
        "app.tasks.report_tasks.generate_weekly_farmer_reports":   {"queue": "default"},
        "app.tasks.report_tasks.send_farmer_report":               {"queue": "default"},
    },

    beat_schedule={
        "weekly-farmer-reports": {
            "task": "app.tasks.report_tasks.generate_weekly_farmer_reports",
            "schedule": crontab(hour=8, minute=0, day_of_week=0),
        },
        "cleanup-stuck-advisories": {
            "task": "app.tasks.advisory_tasks.cleanup_stuck_advisories",
            "schedule": crontab(minute="*/10"),
        },
        # Daily safety net — clears any image_b64 blobs older than 24h
        "purge-stale-image-blobs": {
            "task": "app.tasks.advisory_tasks.purge_stale_image_blobs",
            "schedule": crontab(hour=3, minute=0),  # 3:00 AM Karachi, low traffic
        },
        # Does nothing unless RETENTION_DAYS is set.
        "delete-old-data": {
            "task": "app.tasks.retention_tasks.delete_old_data",
            "schedule": crontab(hour=3, minute=30),
        },
    },

    # Also writes the file for beat's health check, see app/tasks/beat.py.
    beat_scheduler="app.tasks.beat:HeartbeatScheduler",
    beat_max_loop_interval=ROUND_SECONDS,

    task_soft_time_limit=60,
    task_time_limit=90,
    worker_prefetch_multiplier=1,
    task_acks_late=True,

    # Fail fast when Redis is down. Callers handle the error, and waiting would
    # block the API. Nothing reads task results, and storing them made .delay()
    # hang for about a minute during an outage.
    task_ignore_result=True,
    task_publish_retry_policy={
        "max_retries": 1,
        "interval_start": 0,
        "interval_step": 0.2,
        "interval_max": 0.2,
    },
    broker_transport_options={"socket_connect_timeout": 3},
)


# ── Logs and error tracking, in the worker and in beat ────────

# Kept by the module: signals hold only weak references.
signals.after_setup_logger.connect(logs.protect)
signals.after_setup_task_logger.connect(logs.protect)


@signals.celeryd_init.connect
@signals.beat_init.connect
def _start(**_kwargs):
    logs.quiet_libraries()
    errors.start(settings.SENTRY_DSN, settings.ENVIRONMENT)
