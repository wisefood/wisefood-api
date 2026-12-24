"""Who is an admin, and which tokens count at all (GW-6).

`_extract_roles` read the client id with `getattr` on a dict, which always
returned None, so it merged the roles of every client in the token: an `admin`
role on any other application in the (shared, master) realm made its holder a
WiseFood admin. And any token with the `account` audience was accepted,
whichever application it was issued to.
"""
import asyncio
import sys
import time

import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
import auth  # noqa: E402
from exceptions import AuthenticationError  # noqa: E402


def test_realm_roles_count():
    assert auth._extract_roles({"realm_access": {"roles": ["Expert", "guest"]}}) == ["expert", "guest"]


def test_this_apis_own_client_roles_count():
    payload = {"resource_access": {"wisefood-api": {"roles": ["agent"]}}}
    assert auth._extract_roles(payload) == ["agent"]


@pytest.mark.parametrize("client", ["minio", "master-realm", "account", "some-test-client"])
def test_other_applications_roles_do_not(client):
    payload = {"realm_access": {"roles": []}, "resource_access": {client: {"roles": ["admin", "expert"]}}}
    assert auth._extract_roles(payload) == []


def test_the_role_clients_are_configurable(monkeypatch):
    monkeypatch.setitem(main.config.settings, "KEYCLOAK_ROLE_CLIENTS", ["wisefood-api", "wisefood-ui"])
    payload = {"resource_access": {"wisefood-ui": {"roles": ["expert"]}, "minio": {"roles": ["admin"]}}}
    assert auth._extract_roles(payload) == ["expert"]


@pytest.mark.parametrize("azp,allowed", [
    ("wisefood-ui", True),
    ("wisefood-api", True),
    ("foodchat", True),
    ("minio", False),
    ("security-admin-console", False),
    (None, False),
])
def test_only_tokens_issued_to_platform_clients_count(azp, allowed):
    payload = {"sub": "u"} if azp is None else {"sub": "u", "azp": azp}
    assert auth.azp_allowed(payload) is allowed


def test_the_azp_check_can_be_switched_off(monkeypatch):
    monkeypatch.setitem(main.config.settings, "KEYCLOAK_ALLOWED_AZP", [])
    assert auth.azp_allowed({"sub": "u", "azp": "minio"}) is True


@pytest.fixture()
def signed(monkeypatch):
    """Tokens signed by a stand-in realm key that api_verify_token trusts."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jose import jwk, jwt

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    public = jwk.construct(pem, "RS256").public_key().to_dict()
    public.update(kid="k1", use="sig")

    async def fake_jwks(force=False):
        return {"keys": [public]}

    monkeypatch.setattr(auth, "_get_jwks", fake_jwks)
    issuer = main.config.settings["KEYCLOAK_ISSUER_URL"]

    def make(**claims):
        body = {"sub": "u-1", "iss": issuer, "aud": "account", "exp": int(time.time()) + 300, **claims}
        return jwt.encode(body, pem, algorithm="RS256", headers={"kid": "k1"})

    return make


def test_a_ui_token_is_accepted(signed):
    claims = asyncio.run(auth.api_verify_token(signed(azp="wisefood-ui")))
    assert claims["sub"] == "u-1"


def test_a_token_minted_for_another_application_is_refused(signed):
    with pytest.raises(AuthenticationError):
        asyncio.run(auth.api_verify_token(signed(azp="minio")))


def test_the_middleware_treats_a_foreign_token_as_anonymous(monkeypatch):
    from middleware import RequestContextMiddleware

    assert RequestContextMiddleware._issued_to_us({"sub": "u", "azp": "wisefood-ui"}) is True
    assert RequestContextMiddleware._issued_to_us({"sub": "u", "azp": "minio"}) is False
