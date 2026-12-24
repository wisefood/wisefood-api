"""Sharing by email is not a mail relay (GW-13).

Guests could mail a share to any address with attacker-chosen plan text, and
the daily cap lived in a per-process dict that every restart and every replica
reset.
"""
import asyncio
import sys

import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402


def test_a_guest_cannot_send_email(monkeypatch):
    import mailer

    stub_auth(monkeypatch)
    monkeypatch.setitem(main.config.settings, "SMTP_HOST", "mail.example.org")

    async def never(**kwargs):
        raise AssertionError("a guest's share was mailed")

    monkeypatch.setattr(mailer, "send_email", never)
    response = call(main_app(), "POST", "/api/v1/shares/sometoken/email",
                    json={"to": "victim@example.org", "note": "click here"},
                    headers=bearer(token_for("g-1", roles=["guest"])))
    assert response.status_code == 403
    assert "account" in response.json()["error"]["detail"]


@pytest.fixture()
def counters(monkeypatch):
    from backend.redis import REDIS

    store = {}

    def incr(key, ttl):
        store[key] = store.get(key, 0) + 1
        return store[key]

    monkeypatch.setattr(REDIS, "incr_with_ttl", incr)
    return store


def test_the_daily_cap_is_per_account_and_lives_in_redis(monkeypatch, counters):
    import mailer

    monkeypatch.setitem(main.config.settings, "MAIL_DAILY_LIMIT", 2)
    results = [asyncio.run(mailer.take_send_quota("u-1", "198.51.100.7")) for _ in range(3)]
    assert results == [True, True, False]
    assert any(key.startswith("mail:account:u-1:") for key in counters)
    assert asyncio.run(mailer.take_send_quota("u-2", "198.51.100.8")) is True


def test_one_address_cannot_spread_sends_over_many_accounts(monkeypatch, counters):
    import mailer

    monkeypatch.setitem(main.config.settings, "MAIL_IP_DAILY_LIMIT", 3)
    results = [asyncio.run(mailer.take_send_quota(f"u-{i}", "198.51.100.7")) for i in range(4)]
    assert results == [True, True, True, False]


def test_the_platform_has_a_daily_ceiling(monkeypatch, counters):
    import mailer

    monkeypatch.setitem(main.config.settings, "MAIL_GLOBAL_DAILY_LIMIT", 2)
    results = [asyncio.run(mailer.take_send_quota(f"u-{i}", f"198.51.100.{i}")) for i in range(3)]
    assert results == [True, True, False]
