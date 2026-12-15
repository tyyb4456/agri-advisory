"""docker-compose.yml must use the image tags already downloaded on the dev machine."""

import re
from pathlib import Path

COMPOSE_FILE = Path(__file__).resolve().parent.parent / "docker-compose.yml"


def test_compose_uses_the_expected_database_and_redis_images():
    compose = COMPOSE_FILE.read_text(encoding="utf-8")
    images = re.findall(r"^\s+image:\s*(\S+)", compose, flags=re.MULTILINE)

    assert sorted(images) == ["postgres:17-alpine", "redis:7.4-alpine"]
