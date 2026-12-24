"""FoodChat forwards a FoodScholar assertion to FoodScholar for nutrition
turns, so the gateway signs one (`X-WiseFood-Identity-FoodScholar`, aud
"foodscholar", member only once checked) on every FoodChat call made with a
user token, and only with FOODSCHOLAR_ASSERTION_SECRET set.
"""
import asyncio
import sys

import httpx
import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402
from tests.test_identity_assertion import SPOOFED, _decode  # noqa: E402


# ------------------------------------------- 1. FoodChat -> FoodScholar --

@pytest.fixture()
def fc_wire(monkeypatch):
    from backend.foodchat import FoodChat
    from routers import foodchat as router

    stub_auth(monkeypatch)
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fc")
    monkeypatch.setattr(FoodChat, "_client", client)

    async def member(member_id):
        return {"id": member_id, "household_id": "h-1"}

    async def household(household_id):
        return {"id": household_id, "owner_id": "u-1"}

    monkeypatch.setattr(router.HOUSEHOLD_MEMBER, "aget_entity", member)
    monkeypatch.setattr(router.HOUSEHOLD, "aget_entity", household)
    return seen


def test_foodchat_calls_carry_a_foodscholar_assertion(fc_wire, monkeypatch):
    monkeypatch.setenv("FOODSCHOLAR_ASSERTION_SECRET", "fs-secret")
    response = call(main_app(), "GET", "/api/v1/foodchat/members/m-mine/sessions",
                    headers={**bearer(token_for("u-1", roles=["guest"])), **SPOOFED,
                             "X-WiseFood-Identity-FoodScholar": "v1.forged.forged"})
    assert response.status_code == 200, response.text
    header = fc_wire[0].headers["x-wisefood-identity-foodscholar"]
    claims = _decode(header, "fs-secret")
    assert (claims["aud"], claims["sub"], claims["member"], claims["roles"]) == (
        "foodscholar", "u-1", "m-mine", ["guest"]
    )


def test_no_foodscholar_assertion_without_its_secret(fc_wire, monkeypatch):
    monkeypatch.delenv("FOODSCHOLAR_ASSERTION_SECRET", raising=False)
    call(main_app(), "GET", "/api/v1/foodchat/members/m-mine/sessions",
         headers={**bearer(token_for("u-1")), "X-WiseFood-Identity-FoodScholar": "v1.forged.forged"})
    assert "x-wisefood-identity-foodscholar" not in fc_wire[0].headers


def test_foodchat_without_a_token_carries_none(monkeypatch):
    """The reaper deleting a guest's FoodChat sessions has no token in flight."""
    from backend.foodchat import FoodChat

    monkeypatch.setenv("FOODSCHOLAR_ASSERTION_SECRET", "fs-secret")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[])

    monkeypatch.setattr(FoodChat, "_client",
                        httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fc"))
    asyncio.run(FoodChat.get_member_sessions("m-1"))
    assert "x-wisefood-identity-foodscholar" not in seen[0].headers
