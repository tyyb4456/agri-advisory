# app/tasks/beat.py
"""
Beat's scheduler, which also shows that beat is alive.

After every round it touches a file next to its schedule. The health check in
docker-compose.yml looks at the age of that file: a process that runs but no
longer schedules anything is then "unhealthy".
"""

import logging
from pathlib import Path

from celery.beat import PersistentScheduler

logger = logging.getLogger(__name__)

# Seconds between two rounds at most (Celery's default is 300). The health check
# allows four times this.
ROUND_SECONDS = 30


class HeartbeatScheduler(PersistentScheduler):
    def tick(self, *args, **kwargs):
        wait = super().tick(*args, **kwargs)
        try:
            Path(f"{self.schedule_filename}.alive").touch()
        except OSError as exc:
            # The jobs matter more than the health check.
            logger.warning(f"Could not write beat's heartbeat: {type(exc).__name__}")
        return wait
