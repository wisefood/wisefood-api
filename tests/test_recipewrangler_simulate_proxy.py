"""The member-facing adaptation routes added for RecipeWrangler's goals, own-recipe adaptation and /simulate.

The UI's prod transport reaches RecipeWrangler only through this gateway, so a missing route is a 404 only the
browser sees. Pin the paths and verbs, what the client forwards, and how a /simulate refusal reaches the UI.
"""
import asyncio
import sys

import httpx
import pytest

PREFIX = "/api/v1/recipewrangler"


def _routes():
    sys.path.insert(0, "src")
    import main

    return {(getattr(r, "path", ""), m) for r in main.api.routes for m in getattr(r, "methods", set())}


@pytest.mark.parametrize("path,method", [
    ("/recipes/adapt", "POST"),
    ("/recipes/{recipe_id}/simulate", "GET"),
    ("/recipes/{recipe_id}/simulate/foods", "GET"),
    ("/recipes/{recipe_id}/simulate", "POST"),
    ("/recipes/{recipe_id}/simulate/recipe", "POST"),
])
def test_route_is_registered(path, method):
    assert (PREFIX + path, method) in _routes()


def _client(monkeypatch):
    sys.path.insert(0, "src")
    from backend.recipewrangler import RecipeWrangler

    seen = {}

    async def fake_get(cls, endpoint, params=None, **kwargs):
        seen.update(verb="GET", endpoint=endpoint, params=params, kwargs=kwargs)
        return {"ok": True}

    async def fake_post(cls, endpoint, data=None, json=None, **kwargs):
        seen.update(verb="POST", endpoint=endpoint, json=json, kwargs=kwargs)
        return {"ok": True}

    monkeypatch.setattr(RecipeWrangler, "get", classmethod(fake_get))
    monkeypatch.setattr(RecipeWrangler, "post", classmethod(fake_post))
    return RecipeWrangler, seen


def test_adapt_forwards_the_body(monkeypatch):
    client, seen = _client(monkeypatch)
    body = {"goals": ["nutrition"], "region": "IE", "analysis": {"title": "x"}}
    asyncio.run(client.adapt_analysed(body))
    assert (seen["verb"], seen["endpoint"], seen["json"]) == ("POST", "/api/v1/recipes/adapt", body)
    assert 100 <= seen["kwargs"]["timeout"] < 120  # long enough for a live run, inside the ingress's 120 s


def test_foods_forwards_the_search_and_repeats_allergens(monkeypatch):
    client, seen = _client(monkeypatch)
    asyncio.run(client.simulation_foods("r1", region="IE", position=4, q="chick", limit=10, allergens=["milk"], diet="vegetarian"))
    assert seen["endpoint"] == "/api/v1/recipes/r1/simulate/foods"
    assert seen["params"] == {"region": "IE", "position": 4, "limit": 10, "q": "chick", "allergens": ["milk"], "diet": "vegetarian"}


def test_foods_sends_no_empty_search_or_restriction(monkeypatch):
    client, seen = _client(monkeypatch)
    asyncio.run(client.simulation_foods("r1", region="EU", position=0))
    assert seen["params"] == {"region": "EU", "position": 0, "limit": 30}


def test_simulate_and_recipe_post_to_their_paths(monkeypatch):
    client, seen = _client(monkeypatch)
    body = {"region": "IE", "edits": [{"position": 4, "op": "remove"}], "allergens": [], "diet": None}
    asyncio.run(client.simulate("r1", body))
    assert (seen["endpoint"], seen["json"]) == ("/api/v1/recipes/r1/simulate", body)
    asyncio.run(client.simulated_recipe("r1", body))
    assert seen["endpoint"] == "/api/v1/recipes/r1/simulate/recipe"


def test_options_waits_for_a_cold_start(monkeypatch):
    client, seen = _client(monkeypatch)
    asyncio.run(client.simulation_options("r1", "IE"))
    assert seen["endpoint"] == "/api/v1/recipes/r1/simulate" and seen["params"] == {"region": "IE"}
    assert 100 <= seen["kwargs"]["timeout"] < 120  # long enough for a live run, inside the ingress's 120 s


def test_a_simulate_refusal_keeps_its_code():
    sys.path.insert(0, "src")
    from backend.recipewrangler import _raise_for_upstream
    from exceptions import APIException

    response = httpx.Response(422, json={"detail": {"code": "bad_candidate", "message": "This food cannot replace this line.", "reason": "bad_candidate:4"}})
    with pytest.raises(APIException) as caught:
        _raise_for_upstream(response)
    assert caught.value.status_code == 422
    assert caught.value.code == "recipewrangler/bad_candidate"
    assert caught.value.detail == "This food cannot replace this line."


def test_a_string_refusal_is_unchanged():
    sys.path.insert(0, "src")
    from backend.recipewrangler import _raise_for_upstream
    from exceptions import APIException

    with pytest.raises(APIException) as caught:
        _raise_for_upstream(httpx.Response(409, json={"detail": "profile_outdated"}))
    assert (caught.value.status_code, caught.value.detail, caught.value.code) == (409, "profile_outdated", "upstream/recipewrangler")


def test_goals_and_mode_together_are_refused():
    sys.path.insert(0, "src")
    from schemas import RecipeAdaptAnalysedRequest

    with pytest.raises(ValueError):
        RecipeAdaptAnalysedRequest(goals=["nutrition"], mode="combined", region="IE", analysis={})
