"""Console-only work needs a console role (GW-10), and every RecipeWrangler
write the gateway exposes is gated on admin/expert (RW-2).

Guideline extraction and import, and single-article enrichment, were gated
only by "not a guest": any registered account, or a guest that had just
claimed an unverified address, could run model jobs over PDFs and write
guideline entries into published guides.
"""
import sys

import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402


def _route(path, method):
    for route in main_app().routes:
        if getattr(route, "path", "") == path and method in getattr(route, "methods", set()):
            return route
    raise AssertionError(f"{method} {path} is not registered")


def _required_roles(route):
    """The roles an `auth(...)` dependency on this route demands."""
    required = []

    def walk(dependant):
        for dep in dependant.dependencies:
            fn = dep.call
            code = getattr(fn, "__code__", None)
            if code is not None and fn.__qualname__.startswith("auth.") and fn.__closure__:
                cells = dict(zip(code.co_freevars, fn.__closure__))
                if "required" in cells:
                    required.append(set(cells["required"].cell_contents))
            walk(dep)

    walk(route.dependant)
    return required


@pytest.mark.parametrize("path,method", [
    ("/api/v1/foodscholar/enrich/article", "POST"),
    ("/api/v1/foodscholar/guidelines/extract/{artifact_uuid}", "POST"),
    ("/api/v1/foodscholar/guidelines/import/{artifact_uuid}", "POST"),
    # RW-2: every RecipeWrangler write or privileged read the gateway exposes.
    ("/api/v1/recipewrangler/recipes/", "POST"),
    ("/api/v1/recipewrangler/recipes/{recipe_id}", "PATCH"),
    ("/api/v1/recipewrangler/recipes/disable", "POST"),
    ("/api/v1/recipewrangler/recipes/enable", "POST"),
    ("/api/v1/recipewrangler/recipes/disable-by-query", "POST"),
    ("/api/v1/recipewrangler/recipes/{recipe_id}/disable", "POST"),
    ("/api/v1/recipewrangler/recipes/{recipe_id}/enable", "POST"),
    ("/api/v1/recipewrangler/ingest/source", "POST"),
    ("/api/v1/recipewrangler/ingest/source/runs", "GET"),
    ("/api/v1/recipewrangler/ingest/source/runs/{run_id}", "GET"),
    ("/api/v1/recipewrangler/ingest/sources", "GET"),
])
def test_console_routes_require_admin_or_expert(path, method):
    required = _required_roles(_route(path, method))
    assert {"admin", "expert"} in required, required


def test_no_route_reaches_a_recipewrangler_url_import_ungated():
    """RecipeWrangler's own URL/import and write routes have no role check;
    the gateway must not expose any it does not gate."""
    for route in main_app().routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/v1/recipewrangler/"):
            continue
        if any(word in path for word in ("import", "ingest", "disable", "enable")):
            assert _required_roles(route), f"{path} has no role gate"


@pytest.mark.parametrize("roles", [(), ("guest",)])
def test_a_member_cannot_import_guidelines(monkeypatch, roles):
    from backend.foodscholar import FoodScholar

    stub_auth(monkeypatch)
    called = []

    async def fake_post(cls, endpoint, data=None, json=None, **kwargs):
        called.append(endpoint)
        return {}

    monkeypatch.setattr(FoodScholar, "post", classmethod(fake_post))
    response = call(main_app(), "POST", "/api/v1/foodscholar/guidelines/import/abc",
                    json={"guide_id": "g-1"}, headers=bearer(token_for("u-1", roles=roles)))
    assert response.status_code == 403
    assert called == []


@pytest.mark.parametrize("path,query", [
    ("/api/v1/recipewrangler/recipes/abc", {"include_disabled": "true"}),
])
def test_withdrawn_recipes_stay_a_console_read(monkeypatch, path, query):
    from backend.recipewrangler import RecipeWrangler

    stub_auth(monkeypatch)

    async def fake_get(cls, endpoint, params=None, **kwargs):
        return {"params": params}

    monkeypatch.setattr(RecipeWrangler, "get", classmethod(fake_get))
    member = call(main_app(), "GET", path, params=query, headers=bearer(token_for("u-1")))
    expert = call(main_app(), "GET", path, params=query,
                  headers=bearer(token_for("u-2", roles=["expert"])))
    assert member.status_code == 403
    assert expert.status_code == 200
    assert expert.json()["result"]["params"]["include_disabled"] is True
