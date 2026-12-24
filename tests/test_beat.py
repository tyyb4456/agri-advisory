"""Beat shows that it is alive: a file next to its schedule, touched every round."""

import os
from pathlib import Path

import pytest

from app.tasks.beat import ROUND_SECONDS, HeartbeatScheduler
from app.tasks.celery_app import celery_app


@pytest.fixture
def scheduler(tmp_path):
    made = HeartbeatScheduler(
        celery_app, schedule_filename=str(tmp_path / "schedule"), lazy=True
    )
    made.setup_schedule()
    yield made
    made.close()


def test_every_round_touches_the_file(scheduler, tmp_path):
    file = tmp_path / "schedule.alive"
    assert not file.exists()
    scheduler.tick()
    os.utime(file, (1, 1))
    scheduler.tick()
    assert file.stat().st_mtime > 1


def test_the_rounds_are_short_enough_for_the_health_check(scheduler):
    assert scheduler.tick() <= ROUND_SECONDS


def test_beat_uses_this_scheduler():
    from celery.apps.beat import Beat

    assert Beat(app=celery_app).scheduler_cls == "app.tasks.beat:HeartbeatScheduler"


def test_a_file_that_cannot_be_written_does_not_stop_the_jobs(scheduler, monkeypatch, caplog):
    def broken(self, *args, **kwargs):
        raise PermissionError("no")

    monkeypatch.setattr(Path, "touch", broken)
    assert scheduler.tick() is not None
    assert "heartbeat" in caplog.text
