"""Checks on the Docker files, both Compose files, the lockfile and the CI workflow."""

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
APP_SERVICES = {"migrate", "api", "celery-worker", "celery-beat"}


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def compose(name="docker-compose.yml"):
    return yaml.safe_load(read(name))


BASE = "docker-compose.yml"
DEV = "docker-compose.dev.yml"


# ── Compose: both files ───────────────────────────────────────

def test_every_compose_file_is_checked_here():
    found = {p.name for p in ROOT.glob("*compose*.y*ml")}
    # An override file would be loaded without asking, also on a server.
    assert found == {BASE, DEV}


def test_compose_uses_the_images_already_downloaded_on_the_dev_machine():
    services = compose()["services"]
    assert services["postgres"]["image"] == "postgres:17-alpine"
    assert services["redis"]["image"] == "redis:7.4-alpine"
    # Everything else is our own image, built here.
    assert set(services) == APP_SERVICES | {"postgres", "redis"}
    assert len({services[name]["image"] for name in APP_SERVICES}) == 1
    # One service builds it (four builds at once are slow), and none downloads it.
    assert [name for name in services if "build" in services[name]] == ["api"]
    assert services["api"]["pull_policy"] == "build"
    for name in APP_SERVICES - {"api"}:
        assert services[name]["pull_policy"] == "never"
    assert set(compose(DEV)["services"]) <= set(services)
    assert not any("image" in service for service in compose(DEV)["services"].values())


def test_compose_ports_are_only_open_to_this_machine():
    def ports(name):
        return {
            service: value["ports"]
            for service, value in compose(name)["services"].items() if "ports" in value
        }

    # In production only the API is reachable, and only from this machine.
    assert ports(BASE) == {"api": ["127.0.0.1:8000:8000"]}
    assert ports(DEV) == {
        "postgres": ["127.0.0.1:5433:5432"], "redis": ["127.0.0.1:6380:6379"],
    }


@pytest.mark.parametrize("name", [BASE, DEV])
def test_compose_requires_both_passwords(name):
    uses = re.findall(r"(?<!\$)\$\{(\w+)([^}]*)\}", read(name))
    if name == BASE:
        assert {variable for variable, _ in uses} == {"POSTGRES_PASSWORD", "REDIS_PASSWORD"}
        assert "--requirepass" in compose()["services"]["redis"]["command"]
    assert all(rule.startswith(":?") for _, rule in uses)


def test_the_database_volume_keeps_its_name():
    """Another project, service or volume name would start with an empty database."""
    base = compose()
    assert base["name"] == "agri-advisor-ai"
    assert "postgres_data" in base["volumes"] and not base["volumes"]["postgres_data"]
    assert base["services"]["postgres"]["volumes"] == ["postgres_data:/var/lib/postgresql/data"]
    assert base["services"]["postgres"]["environment"]["POSTGRES_DB"] == "agri_advisory"
    assert "volumes" not in compose(DEV)


def test_redis_keeps_its_data():
    base = compose()
    redis = base["services"]["redis"]
    assert redis["volumes"] == ["redis_data:/data"] and "redis_data" in base["volumes"]
    command = redis["command"]
    assert command[command.index("--appendonly") + 1] == "yes"


def test_beat_writes_its_schedule_on_the_volume():
    beat = compose()["services"]["celery-beat"]
    [volume] = beat["volumes"]
    folder = volume.split(":")[1]
    path = re.search(r"--schedule[= ](\S+)", beat["command"]).group(1)
    assert path.startswith(folder + "/")
    # Outside /app, which development replaces with the project folder.
    assert not folder.startswith("/app")
    assert folder in read("Dockerfile")      # made there, owned by the app's user


def test_beat_has_a_health_check_that_reads_its_heartbeat():
    from app.tasks.beat import ROUND_SECONDS

    beat = compose()["services"]["celery-beat"]
    path = re.search(r"--schedule[= ](\S+)", beat["command"]).group(1)
    check = beat["healthcheck"]["test"][1]
    assert f"{path}.alive" in check
    assert int(re.search(r"-lt (\d+)", check).group(1)) >= 3 * ROUND_SECONDS


def test_migrations_run_before_the_app_starts():
    services = compose()["services"]
    migrate = services["migrate"]
    assert migrate["command"] == "alembic upgrade head"
    assert migrate["restart"] == "no"
    assert migrate["environment"]["DATABASE_URL"].startswith("postgresql+asyncpg://")
    for name in APP_SERVICES - {"migrate"}:
        assert services[name]["depends_on"]["migrate"] == {
            "condition": "service_completed_successfully"
        }


def test_production_runs_the_code_in_the_image():
    for name in APP_SERVICES:
        service = compose()["services"][name]
        assert service["environment"]["ENVIRONMENT"] == "production"
        assert "--reload" not in str(service.get("command"))
        assert not any(v.startswith((".", "/")) for v in service.get("volumes", []))


def test_development_uses_the_project_folder():
    services = compose(DEV)["services"]
    for name in APP_SERVICES:
        assert ".:/app" in services[name]["volumes"]
        assert services[name]["environment"]["ENVIRONMENT"] == "development"
    assert "--reload" in services["api"]["command"]


def test_compose_gives_every_app_service_its_own_celery_urls():
    for name in APP_SERVICES:
        environment = compose()["services"][name]["environment"]
        assert re.search(r"@redis:6379/0$", environment["REDIS_URL"])
        assert re.search(r"@redis:6379/1$", environment["CELERY_BROKER_URL"])
        assert re.search(r"@redis:6379/2$", environment["CELERY_RESULT_BACKEND"])


def test_a_worker_may_finish_its_job_before_it_is_stopped():
    from app.tasks.celery_app import celery_app

    period = compose()["services"]["celery-worker"]["stop_grace_period"]
    assert int(period.removesuffix("s")) > celery_app.conf.task_time_limit


def test_uvicorn_never_reads_proxy_headers_itself():
    """By default uvicorn believes X-Forwarded-For from 127.0.0.1 (M8)."""
    def starts(name):
        return [
            line for line in read(name).splitlines()
            if "uvicorn" in line and "app.main:app" in line
        ]

    for name in (DEV, "Dockerfile", "README.md"):
        assert starts(name), name
    for name in (BASE, DEV, "Dockerfile", "README.md", ".github/workflows/tests.yml"):
        assert all("--no-proxy-headers" in line for line in starts(name)), name


# ── The image ─────────────────────────────────────────────────

def dockerfile():
    return [line for line in read("Dockerfile").splitlines() if not line.startswith("#")]


def test_private_files_stay_out_of_the_docker_image():
    ignored = read(".dockerignore").split()
    for name in (".env", ".env.*", "create_admin.py", ".weather_cache.sqlite", "*.dump"):
        assert name in ignored
    # Only named files are copied, so a file nobody thought of stays out too.
    copied = [
        line.split()[1:-1] for line in dockerfile()
        if line.startswith("COPY ") and "--from=" not in line
    ]
    assert sorted(sum(copied, [])) == ["alembic", "alembic.ini", "app", "pyproject.toml", "uv.lock"]


def test_the_image_is_built_from_the_lockfile():
    text = "\n".join(dockerfile())
    assert "uv sync --locked --no-dev" in text
    assert "pip install" not in text
    assert not (ROOT / "requirements.txt").exists()
    python = tomllib.loads(read("pyproject.toml"))["project"]["requires-python"]
    assert python == ">=3.12"
    assert set(re.findall(r"^FROM python:(\S+)", text, re.M)) == {"3.12-slim"}


def test_the_image_does_not_run_as_root():
    users = [line.split()[1] for line in dockerfile() if line.startswith("USER ")]
    assert users and users[-1] not in ("root", "0")
    assert any(line.startswith("HEALTHCHECK") for line in dockerfile())


# ── Dependencies ──────────────────────────────────────────────

def test_orjson_is_gone():
    """It has unpatched memory bugs. meteorjson is the patched fork."""
    names = {package["name"] for package in tomllib.loads(read("uv.lock"))["package"]}
    assert "orjson" not in names and "meteorjson" in names


# ── CI ────────────────────────────────────────────────────────

def workflow():
    return yaml.safe_load(read(".github/workflows/tests.yml"))


def steps(job):
    return "\n".join(step.get("run", "") for step in workflow()["jobs"][job]["steps"])


def test_ci_runs_every_job_on_every_push():
    text = read(".github/workflows/tests.yml")
    assert re.search(r"^on:\s*\n\s+push:\s*$", text, re.MULTILINE)
    assert set(workflow()["jobs"]) == {"lint", "tests", "migrations", "audit", "docker"}
    assert "secrets." not in text
    # Nothing may pass while it is broken.
    for escape in ("continue-on-error", "|| true", "if:"):
        assert escape not in text


def test_ci_jobs_do_what_their_names_say():
    assert "ruff check" in steps("lint")
    assert "pytest" in steps("tests")
    assert "pip-audit" in steps("audit") and "uv export --locked" in steps("audit")
    assert "scripts/check_stack.sh" in steps("docker")
    job = workflow()["jobs"]["migrations"]
    assert job["services"]["postgres"]["image"] == "postgres:17-alpine"
    assert "migration_check" in job["env"]["MIGRATION_TEST_DATABASE_URL"]
    assert "test_migrations.py" in steps("migrations")
    assert job["env"]["MIGRATION_TEST_REQUIRED"]     # a skipped test fails


def test_ci_actions_are_pinned_by_commit():
    uses = re.findall(r"uses: (\S+)", read(".github/workflows/tests.yml"))
    assert uses and all(re.search(r"@[0-9a-f]{40}$", action) for action in uses)


# ── Files that do not belong in git ───────────────────────────

def test_local_files_are_not_tracked():
    ignored = read(".gitignore").split()
    for name in (".env", ".weather_cache*", "celerybeat-schedule*", "celerybeat-data/", "*.dump"):
        assert name in ignored


def test_the_weather_cache_is_outside_the_project():
    """It holds farm coordinates, and the app's user cannot write in /app."""
    from app.services import satellite

    path = Path(satellite.cache_session.cache.responses.db_path).resolve()
    assert ROOT not in path.parents
