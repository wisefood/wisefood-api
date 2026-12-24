"""A slow Keycloak or Redis must not freeze the whole API (GW-3).

The service runs one event loop. Before this, routes introspected tokens
synchronously inside `async` handlers (52 call sites), guest creation made six
blocking Keycloak admin calls on the loop, budgets called a synchronous Redis
with no timeouts, and every distinct bearer string, junk included, went to
Keycloak.
"""
import asyncio
import base64
import json
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
import tokencache  # noqa: E402
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402


# ----------------------------------------------------------- precheck --

def _seg(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


@pytest.mark.parametrize("token", [
    "random-string",
    "a.b",
    "x.y.z",
    f"{_seg({'alg': 'none'})}.{_seg({'sub': 'u'})}.",
    f"{_seg({'alg': 'HS256', 'kid': 'k'})}.{_seg({'sub': 'u'})}.c2ln",
    f"{_seg({'alg': 'RS256'})}.{_seg({'sub': 'u'})}.c2ln",  # no kid
    f"{_seg({'alg': 'RS256', 'kid': 'k'})}.{_seg({'sub': 'u', 'exp': int(time.time()) - 3600})}.c2ln",
])
def test_implausible_tokens_are_never_sent_to_keycloak(token):
    assert asyncio.run(tokencache.plausible(token)) is False


@pytest.fixture()
def realm_keys(monkeypatch):
    """A real RSA key pair standing in for the realm's, served as its JWKS."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jose import jwk

    import auth

    def keypair(kid):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        public = jwk.construct(pem, "RS256").public_key().to_dict()
        public.update(kid=kid, use="sig")
        return pem, public

    realm_pem, realm_jwk = keypair("realm-key")
    other_pem, _ = keypair("realm-key")
    fetches = {"plain": 0, "forced": 0}

    async def fake_jwks(force=False):
        fetches["forced" if force else "plain"] += 1
        return {"keys": [realm_jwk]}

    monkeypatch.setattr(auth, "_get_jwks", fake_jwks)
    monkeypatch.setattr(tokencache._KeyState, "last_forced", 0.0)
    monkeypatch.setattr(tokencache._KeyState, "failed_until", 0.0)

    from jose import jwt

    def sign(pem, kid="realm-key", **claims):
        body = {"sub": "u-1", "exp": int(time.time()) + 300, **claims}
        return jwt.encode(body, pem, algorithm="RS256", headers={"kid": kid})

    return types.SimpleNamespace(realm=realm_pem, other=other_pem, sign=sign, fetches=fetches)


def test_a_token_signed_by_the_realm_is_plausible(realm_keys):
    assert asyncio.run(tokencache.plausible(realm_keys.sign(realm_keys.realm))) is True


def test_a_forged_signature_is_refused_locally(realm_keys):
    assert asyncio.run(tokencache.plausible(realm_keys.sign(realm_keys.other))) is False


def test_made_up_key_ids_cannot_force_a_jwks_fetch_per_request(realm_keys):
    for i in range(5):
        token = realm_keys.sign(realm_keys.realm, kid=f"made-up-{i}")
        assert asyncio.run(tokencache.plausible(token)) is False
    # One forced refresh (a possible key rotation), then no more for a minute.
    assert realm_keys.fetches["forced"] == 1


# ------------------------------------------------------------- the cache --

def test_the_cache_evicts_one_entry_not_everything():
    cache = tokencache.TTLCache(max_entries=3)
    for key in "abcd":
        cache.put(key, key, ttl=30)
    assert cache.get("a") == (False, None)
    assert all(cache.get(k)[0] for k in "bcd")


def test_no_answer_outlives_a_minute_or_the_token():
    assert tokencache.ttl_for({"exp": time.time() + 3600}, 600) == tokencache.MAX_TTL_SECONDS
    assert tokencache.ttl_for({"exp": time.time() + 5}, 30) <= 5


# ------------------------------------------------- routes read, never ask --

def test_routes_read_the_resolved_caller_without_introspecting(monkeypatch):
    """One introspection per token, in the middleware, off the loop; the
    route's `kutils.current_user` / `is_admin` calls cost nothing."""
    import kutils

    stub_auth(monkeypatch)
    calls = {"n": 0}

    def counting(token):
        calls["n"] += 1
        from tests.gateway_stubs import payload_of

        return payload_of(token)

    monkeypatch.setattr(kutils, "get_user_by_token", counting)
    monkeypatch.setattr(kutils, "introspect_token", lambda t: pytest.fail("route introspected"))

    from api.v1.users import USER_CONSENT

    async def no_consent(user_id, consent_type):
        assert user_id == "u-1"
        return None

    monkeypatch.setattr(USER_CONSENT, "get_latest_consent", no_consent)
    token = token_for("u-1")
    for _ in range(3):
        response = call(main_app(), "GET", "/api/v1/users/me/consent", headers=bearer(token))
        assert response.status_code == 200, response.text
        assert response.json()["result"]["granted"] is False
    assert calls["n"] == 1


def test_a_dead_token_is_a_401_and_an_unreachable_keycloak_a_503():
    import kutils
    from exceptions import AuthenticationError, ServiceUnavailableError

    def request_with(status):
        return types.SimpleNamespace(
            headers={"Authorization": "Bearer x.y.z"},
            scope={"state": {"wf_token_status": status, "wf_token_payload": None}},
        )

    with pytest.raises(AuthenticationError):
        kutils.current_user(request_with("inactive"))
    with pytest.raises(ServiceUnavailableError):
        kutils.current_user(request_with("unavailable"))
    assert kutils.is_admin(request_with("unavailable")) is False


def test_roles_come_from_the_resolved_payload():
    import kutils

    request = types.SimpleNamespace(
        headers={"Authorization": "Bearer x.y.z"},
        scope={"state": {"wf_token_status": "ok",
                         "wf_token_payload": {"sub": "a", "realm_access": {"roles": ["admin", "guest"]}}}},
    )
    assert kutils.is_admin(request) and kutils.is_guest(request) and not kutils.is_agent(request)


# ------------------------------------------------------- Keycloak, Redis --

def test_keycloak_clients_carry_a_timeout(monkeypatch):
    from backend import keycloak as kc

    made = []

    class FakeConnection:
        def __init__(self, **kwargs):
            made.append(kwargs)
            self.keycloak_openid = object()

    monkeypatch.setattr(kc, "KeycloakOpenIDConnection", FakeConnection)
    monkeypatch.setattr(kc, "KeycloakAdmin", lambda connection: object())
    monkeypatch.setattr(kc.KeycloakClientSingleton, "_pool", [])
    kc.KeycloakClientSingleton.get_openid()
    assert made and all(0 < m["timeout"] <= 15 for m in made)


def test_redis_pools_have_socket_timeouts(monkeypatch):
    from backend import redis as r

    monkeypatch.setattr(r.RedisClient, "_pool", None)
    pool = r.RedisClient._initialize_redis()
    assert pool.connection_kwargs["socket_timeout"] <= 2
    assert pool.connection_kwargs["socket_connect_timeout"] <= 2


def test_a_budget_still_counts_when_redis_is_down(monkeypatch):
    """It used to fail open: every guest got unlimited model calls."""
    import budget
    from backend.redis import REDIS
    from exceptions import RateLimitError

    def down(key, ttl):
        raise ConnectionError("redis away")

    monkeypatch.setattr(REDIS, "incr_with_ttl", down)
    monkeypatch.setenv("GUEST_BUDGET_QA", "2")
    budget.LOCAL_COUNTERS.clear()
    dependency = budget.guest_budget("qa")
    guest = {"sub": "g-1", "realm_access": {"roles": ["guest"]}}

    async def spend(n):
        for _ in range(n):
            await dependency(payload=guest)

    asyncio.run(spend(2))
    with pytest.raises(RateLimitError):
        asyncio.run(spend(1))


def test_the_budget_counter_runs_off_the_event_loop(monkeypatch):
    import budget
    from backend.redis import REDIS

    threads = {}

    def incr(key, ttl):
        threads["redis"] = threading.get_ident()
        return 1

    monkeypatch.setattr(REDIS, "incr_with_ttl", incr)

    async def run():
        threads["loop"] = threading.get_ident()
        await budget.incr_counter("k", 10)

    asyncio.run(run())
    assert threads["redis"] != threads["loop"]


def test_guest_creation_calls_keycloak_off_the_event_loop(monkeypatch):
    import guests

    seen = {"threads": set()}

    class FakeAdmin:
        def _mark(self):
            seen["threads"].add(threading.get_ident())

        def get_realm_role_members(self, role, query=None):
            self._mark()
            return []

        def get_users(self, query=None):
            self._mark()
            return []

        def create_user(self, payload):
            self._mark()
            return "new-user"

        def get_user(self, user_id):
            self._mark()
            return {"attributes": {}}

        def get_realm_role(self, name):
            self._mark()
            return {"name": name}

        def assign_realm_roles(self, user_id, roles):
            self._mark()

    class FakeHousehold:
        async def create(self, spec, creator):
            return {"id": "h-1", "members": [{"id": "m-1"}]}

    import api.v1.households as households

    monkeypatch.setattr(guests, "KEYCLOAK_ADMIN_CLIENT", lambda: FakeAdmin())
    monkeypatch.setattr(households, "HOUSEHOLD", FakeHousehold())

    def token(username, password):
        seen["threads"].add(threading.get_ident())
        return {"access_token": "t"}

    monkeypatch.setattr(guests.kutils, "get_token", token)

    async def run():
        seen["loop"] = threading.get_ident()
        return await guests.create_guest()

    result = asyncio.run(run())
    assert result["guest"]["user_id"] == "new-user"
    assert seen["threads"] and seen["loop"] not in seen["threads"]
