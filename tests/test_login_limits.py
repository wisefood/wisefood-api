"""Password logins through the API are throttled (GW-8).

`POST /system/login` is anonymous and was unthrottled: credential stuffing
against Keycloak from the public API. It is now limited per client address and
per username; `/system/mtm` per client address.
"""
import sys

import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import call, main_app  # noqa: E402


@pytest.fixture()
def keycloak(monkeypatch):
    import kutils
    from backend.redis import REDIS

    store = {}

    def incr(key, ttl):
        store[key] = store.get(key, 0) + 1
        return store[key]

    monkeypatch.setattr(REDIS, "incr_with_ttl", incr)
    attempts = []

    def fake_token(username, password):
        attempts.append(username)
        return {"access_token": "t"}

    monkeypatch.setattr(kutils, "get_token", fake_token)
    return attempts


def test_one_username_is_throttled_across_addresses(keycloak, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_LOGIN_USERNAME", "3")
    monkeypatch.setenv("RATE_LIMIT_LOGIN", "100")
    statuses = []
    for i in range(4):
        response = call(main_app(), "POST", "/api/v1/system/login",
                        json={"username": "Alice@Example.org", "password": f"guess-{i}"},
                        headers={"X-Forwarded-For": f"198.51.100.{i}"})
        statuses.append(response.status_code)
    assert statuses == [200, 200, 200, 429]
    assert len(keycloak) == 3


def test_one_address_is_throttled_across_usernames(keycloak, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_LOGIN", "2")
    statuses = [
        call(main_app(), "POST", "/api/v1/system/login",
             json={"username": f"user{i}@example.org", "password": "x"}).status_code
        for i in range(3)
    ]
    assert statuses == [200, 200, 429]


def test_service_logins_are_throttled_per_address():
    route = next(r for r in main_app().routes
                 if getattr(r, "path", "") == "/api/v1/system/mtm" and "POST" in r.methods)
    names = [d.call.__qualname__ for d in route.dependant.dependencies]
    assert any("ip_rate_limit" in n for n in names)
