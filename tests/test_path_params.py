"""Path parameters cannot reshape upstream URLs (GW-5).

`%3F` arrives decoded, so `/recipes/abc%3Finclude_disabled%3Dtrue` reached the
route with `recipe_id == "abc?include_disabled=true"`, and pasted unquoted into
RecipeWrangler's URL it became a query string RecipeWrangler honoured: any
guest could read withdrawn recipes. `..` walked up upstream routes.
"""
import asyncio
import sys

import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401  (the service's import order)
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402


@pytest.fixture()
def rw(monkeypatch):
    from backend.recipewrangler import RecipeWrangler

    stub_auth(monkeypatch)
    sent = []

    async def fake_get(cls, endpoint, params=None, **kwargs):
        sent.append((endpoint, params))
        return {"recipe_id": "x"}

    monkeypatch.setattr(RecipeWrangler, "get", classmethod(fake_get))
    return sent


@pytest.mark.parametrize("raw", [
    "abc%3Finclude_disabled%3Dtrue",
    "abc%23frag",
    "..",
    "abc..def",
    "abc%0Aevil",
    "abc%5Cdef",
    "abc%2Fdef",
])
def test_a_hostile_id_is_refused_before_anything_is_forwarded(rw, raw):
    response = call(main_app(), "GET", f"/api/v1/recipewrangler/recipes/{raw}",
                    headers=bearer(token_for("guest-1", roles=["guest"])))
    assert response.status_code in (404, 422), response.text
    assert rw == []


def test_an_ordinary_id_goes_through(rw):
    response = call(main_app(), "GET", "/api/v1/recipewrangler/recipes/urn:recipe:abc-123_x",
                    headers=bearer(token_for("u-1")))
    assert response.status_code == 200
    assert rw[0][0] == "/api/v1/recipes/urn%3Arecipe%3Aabc-123_x"


def test_include_disabled_stays_a_console_privilege(rw):
    response = call(main_app(), "GET", "/api/v1/recipewrangler/recipes/abc",
                    params={"include_disabled": "true"},
                    headers=bearer(token_for("guest-1", roles=["guest"])))
    assert response.status_code == 403
    assert rw == []


@pytest.fixture()
def graph(monkeypatch):
    from backend.foodscholar import FoodScholar

    stub_auth(monkeypatch)
    sent = []

    async def fake_get(cls, endpoint, params=None, **kwargs):
        sent.append(endpoint)
        return {"id": "n"}

    monkeypatch.setattr(FoodScholar, "get", classmethod(fake_get))
    return sent


def test_a_path_parameter_may_carry_slashes(graph):
    response = call(main_app(), "GET", "/api/v1/foodscholar/graph/nodes/topic/vitamins/d",
                    headers=bearer(token_for("u-1")))
    assert response.status_code == 200
    assert graph == ["/api/v1/graph/nodes/topic%2Fvitamins%2Fd"]


# Dots are percent-encoded so the test client does not normalise them away;
# uvicorn decodes them, exactly as it does for a client that sends them raw.
@pytest.mark.parametrize("raw", ["topic/%2E%2E/admin", "topic//x", "topic/%2E/x", "topic%3Fx%3D1"])
def test_but_never_dot_segments_or_a_query(graph, raw):
    response = call(main_app(), "GET", f"/api/v1/foodscholar/graph/nodes/{raw}",
                    headers=bearer(token_for("u-1")))
    assert response.status_code in (404, 422)
    assert graph == []


# ------------------------------------------------- the clients quote too --

def _capture(monkeypatch, cls, verbs=("get", "post", "patch", "delete")):
    sent = []

    def make(verb):
        async def fake(klass, endpoint, *args, **kwargs):
            sent.append(endpoint)
            return {}
        return classmethod(fake)

    for verb in verbs:
        monkeypatch.setattr(cls, verb, make(verb))
    return sent


def test_recipewrangler_ids_are_percent_encoded(monkeypatch):
    import main  # noqa: F401
    from backend.recipewrangler import RecipeWrangler

    sent = _capture(monkeypatch, RecipeWrangler)
    asyncio.run(RecipeWrangler.get_recipe("abc?include_disabled=true"))
    asyncio.run(RecipeWrangler.update_recipe("../simulate", {}))
    asyncio.run(RecipeWrangler.simulate("a/b#c", {}))
    assert sent == [
        "/api/v1/recipes/abc%3Finclude_disabled%3Dtrue",
        "/api/v1/recipes/..%2Fsimulate",
        "/api/v1/recipes/a%2Fb%23c/simulate",
    ]


def test_foodchat_ids_are_percent_encoded(monkeypatch):
    import main  # noqa: F401
    from backend.foodchat import FoodChat

    sent = []

    async def fake_request(cls, method, endpoint, **kwargs):
        sent.append(endpoint)
        return {}

    monkeypatch.setattr(FoodChat, "request", classmethod(fake_request))
    asyncio.run(FoodChat.get_session("s?x=1", "m-1"))
    asyncio.run(FoodChat.invoke_tool(tool_name="../admin", member_id="m-1", arguments={}))
    asyncio.run(FoodChat.get_member_sessions("m/1"))
    assert sent == [
        "/foodchat/sessions/s%3Fx%3D1",
        "/foodchat/tools/..%2Fadmin",
        "/foodchat/members/m%2F1/sessions",
    ]


def test_foodchat_still_finds_the_member_in_a_quoted_path():
    import main  # noqa: F401
    from backend.foodchat import FoodChat

    assert FoodChat._member_from("/foodchat/members/m%2F1/sessions", {}) == "m/1"


def test_foodscholar_ids_are_percent_encoded(monkeypatch):
    import main  # noqa: F401
    from backend.foodscholar import FoodScholar

    sent = _capture(monkeypatch, FoodScholar, verbs=("get", "post", "delete"))
    asyncio.run(FoodScholar.import_guidelines("x/../y", {}))
    asyncio.run(FoodScholar.get_session_history("u-1", "s?user_id=other"))
    assert sent == [
        "/api/v1/guidelines/import/x%2F..%2Fy",
        "/api/v1/sessions/s%3Fuser_id%3Dother/history",
    ]


@pytest.mark.parametrize("value,allow_slash,bad", [
    ("abc-123", False, False),
    ("urn:recipe:1", False, False),
    ("a/b", False, True),
    ("a/b", True, False),
    ("a/../b", True, True),
    ("a/./b", True, True),
    ("a//b", True, True),
    (".", False, True),
    ("a?b", True, True),
    ("a#b", True, True),
    ("a\\b", True, True),
    ("a\x00b", False, True),
    ("a\x7fb", False, True),
])
def test_the_guard_rules(value, allow_slash, bad):
    from pathguard import _bad

    assert _bad(value, allow_slash=allow_slash) is bad
