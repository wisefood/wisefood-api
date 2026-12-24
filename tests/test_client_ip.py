"""A client cannot choose its own IP address any more (GW-9).

Per-IP limits (guest creation, unsubscribe) and the consent ledger took the
FIRST X-Forwarded-For entry, which is the client's own writing whenever a
proxy appends. One client could mint unlimited guests by rotating the header.
"""
import sys
import types

import pytest

sys.path.insert(0, "src")

from clientip import client_ip, resolve  # noqa: E402

INGRESS = "10.244.3.17"


@pytest.mark.parametrize("peer,xff,expected", [
    # Direct connection from the internet: the header is not ours to believe.
    ("203.0.113.9", "1.2.3.4", "203.0.113.9"),
    # ingress-nginx default: overwrites XFF with the client address.
    (INGRESS, "198.51.100.7", "198.51.100.7"),
    # Appending proxy: the client's forged entry is on the left, ignored.
    (INGRESS, "6.6.6.6, 198.51.100.7", "198.51.100.7"),
    # Two of our own hops in front of the client.
    (INGRESS, "6.6.6.6, 198.51.100.7, 10.0.0.5", "198.51.100.7"),
    # No header behind the ingress: the peer is all we know.
    (INGRESS, None, INGRESS),
    # An in-cluster caller: every hop is internal.
    (INGRESS, "10.1.2.3", "10.1.2.3"),
    # Garbage entries are skipped, not trusted.
    (INGRESS, "not-an-ip, 198.51.100.7", "198.51.100.7"),
    # Ports and brackets.
    (INGRESS, "[2001:db8::1]:443", "2001:db8::1"),
    (INGRESS, "198.51.100.7:51234", "198.51.100.7"),
])
def test_the_right_most_untrusted_hop_is_the_client(peer, xff, expected):
    assert resolve(peer, xff) == expected


def test_rotating_the_header_does_not_rotate_the_address():
    seen = {resolve(INGRESS, f"{i}.{i}.{i}.{i}, 198.51.100.7") for i in range(1, 50)}
    assert seen == {"198.51.100.7"}


def test_trusted_proxies_are_configurable(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "192.0.2.10/32")
    assert resolve("192.0.2.10", "198.51.100.7") == "198.51.100.7"
    # The ingress range is no longer trusted, so its XFF is ignored.
    assert resolve(INGRESS, "198.51.100.7") == INGRESS


def test_a_fixed_hop_count(monkeypatch):
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", "2")
    assert resolve(INGRESS, "6.6.6.6, 198.51.100.7, 10.0.0.5") == "198.51.100.7"


def test_rate_limits_and_the_consent_ledger_use_it():
    import main  # noqa: F401
    import budget
    from routers import users

    request = types.SimpleNamespace(
        client=types.SimpleNamespace(host=INGRESS),
        headers={"x-forwarded-for": "6.6.6.6, 198.51.100.7"},
    )
    assert budget._client_ip(request) == "198.51.100.7"
    assert users.client_ip(request) == "198.51.100.7"
    assert client_ip(request) == "198.51.100.7"


def test_guest_creation_has_a_global_cap(monkeypatch):
    import asyncio

    import budget
    from exceptions import RateLimitError
    from backend.redis import REDIS

    counts = {}

    def incr(key, ttl):
        counts[key] = counts.get(key, 0) + 1
        return counts[key]

    monkeypatch.setattr(REDIS, "incr_with_ttl", incr)
    cap = budget.global_rate_limit("guest_create_all", limit=3, window_seconds=60)

    async def run(n):
        for _ in range(n):
            await cap()

    asyncio.run(run(3))
    with pytest.raises(RateLimitError):
        asyncio.run(run(1))


def test_the_guest_route_carries_both_limits():
    import main

    route = next(r for r in main.api.routes if getattr(r, "path", "") == "/api/v1/system/guest"
                 and "POST" in r.methods)
    names = [d.call.__qualname__ for d in route.dependant.dependencies]
    assert any("ip_rate_limit" in n for n in names)
    assert any("global_rate_limit" in n for n in names)
