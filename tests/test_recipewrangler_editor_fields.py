"""RecipeWrangler now saves a profile over a catalogue recipe only for an
editor who names `recipe_id`, and withdraws the whole corpus only with an
admin's `confirm`. The gateway forwards both, to those roles only.
"""
import asyncio
import sys

import httpx
import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402
from tests.test_identity_assertion import SPOOFED, _decode  # noqa: E402


# ------------------------------------------------- 3. RecipeWrangler ---

@pytest.fixture()
def rw_posts(monkeypatch):
    from backend.recipewrangler import RecipeWrangler

    stub_auth(monkeypatch)
    sent = []

    async def fake_post(cls, endpoint, data=None, json=None, **kwargs):
        sent.append(json)
        return {"status": "ok", "requested": 0, "updated": 0, "title": "x"}

    monkeypatch.setattr(RecipeWrangler, "post", classmethod(fake_post))
    return sent


@pytest.mark.parametrize("role", ["admin", "expert"])
def test_an_editor_names_the_recipe_to_save_over(rw_posts, role):
    response = call(main_app(), "POST", "/api/v1/recipewrangler/recipes/profile",
                    json={"raw_recipe": "Pancakes", "persist_trace": True, "recipe_id": "urn:recipe:1"},
                    headers=bearer(token_for("u-1", roles=[role])))
    assert response.status_code == 200, response.text
    assert rw_posts[0]["persist_trace"] is True and rw_posts[0]["recipe_id"] == "urn:recipe:1"


@pytest.mark.parametrize("roles", [(), ("guest",)])
def test_nobody_else_can_name_a_recipe(rw_posts, roles):
    call(main_app(), "POST", "/api/v1/recipewrangler/recipes/profile",
         json={"raw_recipe": "Pancakes", "persist_trace": True, "recipe_id": "urn:recipe:1"},
         headers=bearer(token_for("u-1", roles=roles)))
    assert rw_posts[0]["persist_trace"] is False and "recipe_id" not in rw_posts[0]


def test_recipe_id_without_persist_trace_is_not_sent(rw_posts):
    call(main_app(), "POST", "/api/v1/recipewrangler/recipes/profile",
         json={"raw_recipe": "Pancakes", "recipe_id": "urn:recipe:1"},
         headers=bearer(token_for("u-1", roles=["expert"])))
    assert "recipe_id" not in rw_posts[0]


def test_an_admin_can_confirm_a_whole_corpus_disable(rw_posts):
    response = call(main_app(), "POST", "/api/v1/recipewrangler/recipes/disable-by-query",
                    json={"allow_unfiltered": True, "confirm": "disable-every-recipe"},
                    headers=bearer(token_for("u-1", roles=["admin"])))
    assert response.status_code == 200, response.text
    assert rw_posts[0]["confirm"] == "disable-every-recipe"
    assert rw_posts[0]["allow_unfiltered"] is True


def test_an_experts_confirm_is_not_forwarded(rw_posts):
    response = call(main_app(), "POST", "/api/v1/recipewrangler/recipes/disable-by-query",
                    json={"allow_unfiltered": True, "confirm": "disable-every-recipe"},
                    headers=bearer(token_for("u-1", roles=["expert"])))
    assert response.status_code == 200
    assert "confirm" not in rw_posts[0]
