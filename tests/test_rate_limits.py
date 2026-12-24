"""M8: limits follow the real caller, and a counter always expires."""

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisDown
from sqlalchemy.orm import Session

from app.models.user import User, UserRole
from fakes import cheap_hash, farmer_headers

LOGIN = "/api/v1/auth/login"
PASSWORD = "a-long-password"
PROXY = "10.0.0.5"


@pytest.fixture
def caller(client):
    """A client whose connection comes from the given address."""

    def _caller(ip):
        return TestClient(client.app, client=(ip, 50000), raise_server_exceptions=False)

    return _caller


@pytest.fixture
def trust(monkeypatch):
    def _trust(*proxies):
        from app.core.config import Settings, settings

        checked = Settings(TRUSTED_PROXIES=",".join(proxies)).TRUSTED_PROXIES
        monkeypatch.setattr(settings, "TRUSTED_PROXIES", checked)

    return _trust


@pytest.fixture
def account(engine):
    with Session(engine) as db:
        db.add(User(email="worker@example.com", hashed_password=cheap_hash(PASSWORD),
                    role=UserRole.extension_worker))
        db.commit()
    return "worker@example.com"


def login(client, email="nobody@example.com", password="wrong", **headers):
    names = {name.replace("_", "-"): value for name, value in headers.items()}
    return client.post(LOGIN, data={"username": email, "password": password}, headers=names)


def codes(responses):
    return [response.status_code for response in responses]


# ── The caller's address ──────────────────────────────────────

def test_changing_the_header_does_not_avoid_the_limit(caller):
    c = caller("203.0.113.9")
    answers = [login(c, X_Forwarded_For=f"1.2.3.{i}") for i in range(12)]
    assert codes(answers) == [401] * 10 + [429] * 2
    assert int(answers[-1].headers["Retry-After"]) > 0


def test_two_callers_have_their_own_counters(caller):
    first = caller("203.0.113.9")
    assert codes(login(first) for _ in range(11))[-1] == 429
    assert login(caller("203.0.113.10")).status_code == 401


def test_a_trusted_proxy_reports_the_real_caller(caller, trust):
    trust("10.0.0.0/24")
    c = caller(PROXY)
    assert codes(login(c, X_Forwarded_For="198.51.100.1") for _ in range(11))[-1] == 429
    assert login(c, X_Forwarded_For="198.51.100.2").status_code == 401


def test_entries_the_caller_adds_before_the_proxy_are_ignored(caller, trust):
    trust(PROXY)
    c = caller(PROXY)
    answers = [login(c, X_Forwarded_For=f"9.9.9.{i}, 198.51.100.1") for i in range(11)]
    assert answers[-1].status_code == 429


@pytest.mark.parametrize(
    "peer, forwarded, expected",
    [
        ("203.0.113.9", "1.1.1.1", "203.0.113.9"),
        (PROXY, "1.1.1.1, 198.51.100.1, 10.0.0.6", "198.51.100.1"),   # two proxies
        (PROXY, "198.51.100.1:4711", "198.51.100.1"),
        (PROXY, "1.1.1.1, rubbish", PROXY),
        (PROXY, "", PROXY),
        ("::ffff:203.0.113.9", "", "203.0.113.9"),
        ("2001:db8:1:2:aaaa::1", "", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:bbbb::9", "", "2001:db8:1:2::/64"),
    ],
)
def test_client_ip(trust, peer, forwarded, expected):
    from starlette.requests import Request

    from app.core.rate_limit import client_ip

    trust(PROXY, "10.0.0.6")
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    request = Request({"type": "http", "client": (peer, 1), "headers": headers})
    assert client_ip(request) == expected


# ── The counter ───────────────────────────────────────────────

def test_a_crash_cannot_leave_a_counter_that_never_expires(caller, redis, monkeypatch):
    async def crash(*args):
        raise RedisDown("the process died here")

    monkeypatch.setattr(redis, "expire", crash, raising=False)
    login(caller("203.0.113.9"))
    counters = [key for key in redis.values if "limit" in key]
    assert counters and all(redis.ttls.get(key) for key in counters)


def test_a_counter_without_an_expiry_is_repaired(redis):
    import asyncio

    from app.core.counters import hit_async

    redis.values["k"] = "7"
    assert asyncio.run(hit_async(redis, "k", 60)) == (8, 60)
    assert redis.ttls["k"] == 60


@pytest.mark.parametrize("path", ["login", "code"])
def test_no_redis_means_503_not_unlimited(caller, redis, monkeypatch, portal_on, path):
    async def down(*args, **kwargs):
        raise RedisDown("down")

    for name in ("eval", "incr"):
        monkeypatch.setattr(redis, name, down, raising=False)
    c = caller("203.0.113.9")
    body = {"phone_number": "+923001234567"}
    answer = login(c) if path == "login" else c.post("/api/v1/portal/login/code", json=body)
    assert answer.status_code == 503


# ── Each limit counts all its uses together ───────────────────

def test_the_portal_counts_per_farmer_and_not_per_address(caller, engine, portal_on):
    """Many phones share one address on a mobile network."""
    c = caller("203.0.113.9")
    ali, sara = farmer_headers(engine), farmer_headers(engine, "+923331112222")
    url = "/api/v1/portal/advisories"
    answers = codes(c.get(url, headers=ali) for _ in range(31))
    assert answers == [200] * 30 + [429]
    assert c.get(url, headers=sara).status_code == 200
    assert caller("198.51.100.1").get(url, headers=ali).status_code == 429


def test_waiting_for_an_answer_is_limited(caller, engine, portal_on):
    c, headers = caller("203.0.113.9"), farmer_headers(engine)
    url = "/api/v1/portal/advisories/00000000-0000-0000-0000-0000000000{:02}"
    answers = codes(c.get(url.format(i), headers=headers) for i in range(61))
    assert answers == [404] * 60 + [429]


# ── Per login account ─────────────────────────────────────────

def test_an_account_is_limited_across_many_addresses(caller, account):
    answers = codes(login(caller(f"203.0.113.{i}"), account) for i in range(21))
    assert answers == [401] * 20 + [429]
    # Even the right password waits, or guessing would go on.
    assert login(caller("198.51.100.1"), account, PASSWORD).status_code == 429
    assert login(caller("198.51.100.1"), account.upper()).status_code == 429
    assert login(caller("198.51.100.1"), "other@example.com").status_code == 401


def test_unknown_accounts_are_limited_the_same_way(caller):
    answers = codes(login(caller(f"203.0.113.{i}")) for i in range(21))
    assert answers == [401] * 20 + [429]


def test_one_address_cannot_lock_an_account(caller, account):
    attacker = caller("203.0.113.9")
    assert codes(login(attacker, account) for _ in range(30))[-1] == 429
    assert login(caller("198.51.100.1"), account, PASSWORD).status_code == 200


def test_a_good_login_clears_the_failures(caller, account, redis):
    for i in range(15):
        login(caller(f"203.0.113.{i}"), account)
    assert login(caller("198.51.100.1"), account, PASSWORD).status_code == 200
    answers = codes(login(caller(f"203.0.113.{i}"), account) for i in range(100, 120))
    assert answers == [401] * 20


def test_emails_are_not_stored_in_redis_keys(caller, account, redis):
    login(caller("203.0.113.9"), account)
    assert not [key for key in redis.values if "worker" in key]
