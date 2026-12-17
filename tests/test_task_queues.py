"""M4: every task must go to a queue that a worker reads."""

import re
from pathlib import Path

import pytest

from app.tasks.celery_app import celery_app

ROOT = Path(__file__).resolve().parent.parent

celery_app.loader.import_default_modules()
OUR_TASKS = sorted(name for name in celery_app.tasks if name.startswith("app."))
SCHEDULE = celery_app.conf.beat_schedule


def worker_queues():
    """The -Q list of the worker in docker-compose.yml."""
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    [queues] = re.findall(r"celery .*worker .*-Q (\S+)", compose)
    return set(queues.split(","))


def queue_of(name, options=None):
    """Where a task is sent: call options first, then its decorator, then routes."""
    options = dict(options or {})
    task = celery_app.tasks.get(name)
    if getattr(task, "queue", None):
        options.setdefault("queue", task.queue)
    return celery_app.amqp.router.route(options, name)["queue"].name


def test_the_tasks_were_found():
    assert "app.tasks.advisory_tasks.process_advisory_request" in OUR_TASKS
    assert "app.tasks.report_tasks.send_farmer_report" in OUR_TASKS


@pytest.mark.parametrize("name", OUR_TASKS)
def test_every_task_goes_to_a_queue_the_worker_reads(name):
    assert queue_of(name) in worker_queues()


def test_a_task_without_a_route_goes_to_a_queue_the_worker_reads():
    assert queue_of("app.tasks.future_tasks.not_routed") in worker_queues()


@pytest.mark.parametrize("job", sorted(SCHEDULE))
def test_every_scheduled_job_exists_and_is_picked_up(job):
    entry = SCHEDULE[job]
    assert entry["task"] in OUR_TASKS
    assert queue_of(entry["task"], entry.get("options")) in worker_queues()


def test_health_score_tasks_are_gone():
    names = OUR_TASKS + [entry["task"] for entry in SCHEDULE.values()]
    assert [name for name in names if re.search("ndvi|health|satellite", name)] == []
