"""M14: /ready says whether the app can work, and nothing else."""

import asyncio
import logging

import pytest


@pytest.fixture
def parts(monkeypatch):
    """The three checks, replaced. Set one to an exception to break it."""
    from app.core import health

    state = {"postgres": None, "redis": None, "queue": None}
    calls = []

    def check(name):
        async def run():
            calls.append(name)
            if state[name] == "slow":
                await asyncio.sleep(30)
            elif state[name]:
                raise state[name]
        return run

    monkeypatch.setattr(health, "CHECKS", {name: check(name) for name in state})
    monkeypatch.setattr(health, "TIMEOUT", 0.1)
    monkeypatch.setattr(health, "_last", None)
    state["calls"] = calls
    return state


def test_ready_when_everything_answers(client, parts):
    response = client.get("/ready")
    assert (response.status_code, response.json()) == (200, {"status": "ready"})
    assert sorted(parts["calls"]) == ["postgres", "queue", "redis"]


@pytest.mark.parametrize("name", ["postgres", "redis", "queue"])
@pytest.mark.parametrize("problem", [
    ConnectionError("redis://:secret-password@10.0.0.5:6379 refused"), "slow",
])
def test_not_ready_when_one_part_is_down(client, parts, name, problem, caplog):
    parts[name] = problem
    response = client.get("/ready")
    # Exactly this: no names, errors, addresses or secrets.
    assert (response.status_code, response.json()) == (503, {"status": "not ready"})
    assert f"{name} is not available" in caplog.text
    assert "secret-password" not in caplog.text
    # The process itself is fine, so it is not restarted.
    assert client.get("/health").status_code == 200


def test_many_calls_are_one_check(client, parts, monkeypatch):
    from app.core import health

    # Long enough for 20 calls on a slow computer.
    monkeypatch.setattr(health, "KEEP_SECONDS", 60)
    for _ in range(20):
        client.get("/ready")
    assert parts["calls"].count("postgres") == 1

    monkeypatch.setattr(health, "KEEP_SECONDS", 0)
    parts["postgres"] = ConnectionError()
    assert client.get("/ready").status_code == 503


def test_a_long_outage_is_logged_once(client, parts, monkeypatch, caplog):
    from app.core import health

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(health, "KEEP_SECONDS", 0)
    parts["redis"] = ConnectionError()
    for _ in range(5):
        client.get("/ready")
    assert caplog.text.count("redis is not available") == 1
    parts["redis"] = None
    assert client.get("/ready").status_code == 200
    assert "ready again" in caplog.text


def test_the_real_checks_fail_without_a_server():
    """conftest points them at a port nobody listens on, so none may pass."""
    from app.core import health

    async def problems():
        found = {}
        for name, check in health.CHECKS.items():
            try:
                await check()
            except Exception as exc:
                found[name] = type(exc).__name__
        return found

    assert set(asyncio.run(problems())) == {"postgres", "redis", "queue"}
