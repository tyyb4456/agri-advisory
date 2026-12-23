"""Checks on docker-compose.yml, .dockerignore and the CI workflow."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def test_compose_uses_the_images_already_downloaded_on_the_dev_machine():
    images = re.findall(
        r"^\s+image:\s*(\S+)", read("docker-compose.yml"), flags=re.MULTILINE
    )
    assert sorted(images) == ["postgres:17-alpine", "redis:7.4-alpine"]


def test_compose_ports_are_only_open_to_this_machine():
    ports = re.findall(r'^\s+- "([\d.:]+:\d+)"', read("docker-compose.yml"), re.MULTILINE)
    assert sorted(ports) == [
        "127.0.0.1:5433:5432",
        "127.0.0.1:6380:6379",
        "127.0.0.1:8000:8000",
    ]


def test_compose_requires_both_passwords():
    compose = read("docker-compose.yml")
    uses = re.findall(r"\$\{(\w+)([^}]*)\}", compose)
    assert {name for name, _ in uses} == {"POSTGRES_PASSWORD", "REDIS_PASSWORD"}
    assert all(rule.startswith(":?") for _, rule in uses)
    assert "--requirepass" in compose


def test_private_files_stay_out_of_the_docker_image():
    ignored = read(".dockerignore").split()
    for name in (".env", ".env.*", "create_admin.py", ".weather_cache.sqlite"):
        assert name in ignored


def test_ci_runs_the_suite_on_every_push():
    workflow = read(".github/workflows/tests.yml")
    assert re.search(r"^on:\s*\n\s+push:\s*$", workflow, re.MULTILINE)
    assert "pytest" in workflow
    assert "secrets." not in workflow


def test_uvicorn_never_reads_proxy_headers_itself():
    """By default uvicorn believes X-Forwarded-For from 127.0.0.1 (M8)."""
    for name in ("docker-compose.yml", "Dockerfile"):
        [start] = [
            line for line in read(name).splitlines()
            if "uvicorn" in line and "app.main:app" in line
        ]
        assert "--no-proxy-headers" in start, name
    starts = [line for line in read("README.md").splitlines() if line.startswith("uvicorn ")]
    assert starts and all("--no-proxy-headers" in line for line in starts)


def test_compose_gives_every_app_service_its_own_celery_urls():
    compose = read("docker-compose.yml")
    assert len(re.findall(r"CELERY_BROKER_URL: redis://.*@redis:6379/1$", compose, re.M)) == 3
    assert len(re.findall(r"CELERY_RESULT_BACKEND: redis://.*@redis:6379/2$", compose, re.M)) == 3
