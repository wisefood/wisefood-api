"""Signed identity to RecipeWrangler and FoodScholar (GW-7), and no
client-supplied identity header ever reaching a backend (RW-2).

RecipeWrangler and FoodScholar authenticate nobody; they believe what this
gateway says. RW-2 showed that a spoofed `X-User-Roles: admin` turns a 403 into
a 200 at RecipeWrangler, so (a) the gateway must build identity headers only
from the verified token, and (b) with a shared secret it now also signs one
assertion binding sub, roles, member, audience and expiry together.
"""
import base64
import hashlib
import hmac
import json
import sys
import time

import httpx
import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402

SPOOFED = {
    "X-User-Roles": "admin",
    "X-User-Sub": "someone-else",
    "X-User-Id": "someone-else",
    "X-User-Name": "root",
    "X-WiseFood-Identity": "v1.forged.forged",
    "X-WiseFood-Member": "m-theirs.9999999999.forged",
}


def _decode(header: str, secret: str) -> dict:
    version, payload_b64, sig = header.split(".")
    assert version == "v1"
    expected = hmac.new(secret.encode(), f"v1.{payload_b64}".encode(), hashlib.sha256).hexdigest()
    assert hmac.compare_digest(sig, expected), "signature does not verify"
    raw = base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4))
    # Compact, sorted JSON: exactly what the backends re-derive nothing from,
    # but what the contract says.
    assert raw == json.dumps(json.loads(raw), separators=(",", ":"), sort_keys=True).encode()
    return json.loads(raw)


@pytest.fixture()
def rw_wire(monkeypatch):
    """RecipeWrangler's real client, answering from a mock transport."""
    from backend.recipewrangler import RecipeWrangler

    stub_auth(monkeypatch)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": [], "recipe_id": "x"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://rw")
    monkeypatch.setattr(RecipeWrangler, "_client", client)
    return seen


@pytest.fixture()
def fs_wire(monkeypatch):
    from backend.foodscholar import FoodScholar

    stub_auth(monkeypatch)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"tips": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fs")
    monkeypatch.setattr(FoodScholar, "_client", client)
    return seen


# ------------------------------------------------------------------ RW-2 --

def test_spoofed_identity_headers_never_reach_recipewrangler(rw_wire, monkeypatch):
    monkeypatch.delenv("RECIPEWRANGLER_ASSERTION_SECRET", raising=False)
    response = call(main_app(), "GET", "/api/v1/recipewrangler/recipes/autocomplete",
                    params={"q": "pan"},
                    headers={**bearer(token_for("u-1", roles=["guest"])), **SPOOFED})
    assert response.status_code == 200, response.text
    sent = rw_wire[0].headers
    assert sent["x-user-sub"] == "u-1"
    assert sent["x-user-roles"] == "guest"
    assert "x-user-id" not in sent
    assert "x-wisefood-identity" not in sent
    assert "x-wisefood-member" not in sent


def test_spoofed_identity_headers_never_reach_foodscholar(fs_wire, monkeypatch):
    monkeypatch.delenv("FOODSCHOLAR_ASSERTION_SECRET", raising=False)
    response = call(main_app(), "GET", "/api/v1/foodscholar/qa/tips", params={"language": "en"},
                    headers={**bearer(token_for("u-1")), **SPOOFED})
    assert response.status_code == 200, response.text
    sent = {k.lower() for k in fs_wire[0].headers.keys()}
    assert not (sent & {"x-user-roles", "x-user-sub", "x-user-id", "x-wisefood-identity",
                        "x-wisefood-member"})


def test_an_identity_name_passed_internally_is_dropped_too():
    from identity_assertion import without_identity

    assert without_identity({"X-User-Roles": "admin", "Accept": "text/event-stream",
                             "x-wisefood-identity": "v1.a.b"}) == {"Accept": "text/event-stream"}


# ------------------------------------------------------------------ GW-7 --

def test_recipewrangler_gets_a_signed_assertion_when_the_secret_is_set(rw_wire, monkeypatch):
    monkeypatch.setenv("RECIPEWRANGLER_ASSERTION_SECRET", "rw-secret")
    before = int(time.time())
    response = call(main_app(), "GET", "/api/v1/recipewrangler/recipes/autocomplete",
                    params={"q": "pan"},
                    headers={**bearer(token_for("u-1", roles=["Expert", "expert", "offline_access"])),
                             **SPOOFED})
    assert response.status_code == 200
    sent = rw_wire[0].headers
    claims = _decode(sent["x-wisefood-identity"], "rw-secret")
    assert claims["aud"] == "recipewrangler"
    assert claims["sub"] == "u-1"
    assert claims["roles"] == ["expert", "offline_access"]
    assert claims["member"] is None
    assert before + 300 <= claims["exp"] <= int(time.time()) + 300
    # The plain headers still go out, built from the same token.
    assert sent["x-user-sub"] == "u-1"
    assert sent["x-user-roles"] == "expert,offline_access"


def test_no_assertion_without_the_secret(rw_wire, monkeypatch):
    monkeypatch.delenv("RECIPEWRANGLER_ASSERTION_SECRET", raising=False)
    call(main_app(), "GET", "/api/v1/recipewrangler/recipes/autocomplete", params={"q": "pan"},
         headers=bearer(token_for("u-1")))
    assert "x-wisefood-identity" not in rw_wire[0].headers


def test_a_signature_from_the_wrong_secret_does_not_verify(rw_wire, monkeypatch):
    monkeypatch.setenv("RECIPEWRANGLER_ASSERTION_SECRET", "rw-secret")
    call(main_app(), "GET", "/api/v1/recipewrangler/recipes/autocomplete", params={"q": "pan"},
         headers=bearer(token_for("u-1")))
    with pytest.raises(AssertionError):
        _decode(rw_wire[0].headers["x-wisefood-identity"], "another-secret")


def test_foodscholar_gets_its_own_assertion_with_the_checked_member(fs_wire, monkeypatch):
    from routers import foodscholar as router

    monkeypatch.setenv("FOODSCHOLAR_ASSERTION_SECRET", "fs-secret")
    monkeypatch.setenv("RECIPEWRANGLER_ASSERTION_SECRET", "rw-secret")

    async def member(member_id):
        return {"id": member_id, "household_id": "h-1"}

    async def household(household_id):
        return {"id": household_id, "owner_id": "u-1"}

    monkeypatch.setattr(router.HOUSEHOLD_MEMBER, "aget_entity", member)
    monkeypatch.setattr(router.HOUSEHOLD, "aget_entity", household)
    response = call(main_app(), "GET", "/api/v1/foodscholar/qa/tips",
                    params={"language": "en", "member_id": "m-mine"},
                    headers=bearer(token_for("u-1")))
    assert response.status_code == 200, response.text
    claims = _decode(fs_wire[0].headers["x-wisefood-identity"], "fs-secret")
    assert (claims["aud"], claims["sub"], claims["member"], claims["roles"]) == (
        "foodscholar", "u-1", "m-mine", []
    )


def test_no_foodscholar_assertion_without_its_secret(fs_wire, monkeypatch):
    monkeypatch.delenv("FOODSCHOLAR_ASSERTION_SECRET", raising=False)
    monkeypatch.setenv("RECIPEWRANGLER_ASSERTION_SECRET", "rw-secret")
    call(main_app(), "GET", "/api/v1/foodscholar/qa/tips", params={"language": "en"},
         headers=bearer(token_for("u-1")))
    assert "x-wisefood-identity" not in fs_wire[0].headers


def test_anonymous_and_service_calls_carry_no_assertion(monkeypatch):
    """No token in flight (a background job, an anonymous call): no header."""
    import identity_assertion

    monkeypatch.setenv("RECIPEWRANGLER_ASSERTION_SECRET", "rw-secret")
    assert identity_assertion.header_for("recipewrangler", "RECIPEWRANGLER_ASSERTION_SECRET") == {}


def test_the_format_is_the_documented_one():
    import identity_assertion

    header = identity_assertion.build("foodscholar", sub="s", roles=["b", "A", "a"],
                                      member="m", secret="k", now=1000)
    claims = _decode(header, "k")
    assert claims == {"aud": "foodscholar", "exp": 1300, "member": "m", "roles": ["a", "b"], "sub": "s"}
