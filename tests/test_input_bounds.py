"""Bounded inputs (GW-11), and one user cannot starve the recipe backend, and
backend errors map to the right status (GW-12).

GW-11: prompts of many megabytes to paid models within a guest's budget, and
Postgres rows of any size or number. GW-12: one account holding every
RecipeWrangler connection with slow adaptations; FoodScholar's 404/409 and
timeouts as 500s; RecipeWrangler's refused connection as a 500.
"""
import asyncio
import sys

import httpx
import pytest
from pydantic import ValidationError

sys.path.insert(0, "src")

import main  # noqa: E402,F401
import schemas  # noqa: E402


def _big(n):
    return "x" * n


# --------------------------------------------------------------- GW-11 --

@pytest.mark.parametrize("build", [
    lambda: schemas.RecipeProfileRequest(raw_recipe=_big(20001)),
    lambda: schemas.RecipeSearchRequest(question=_big(2001)),
    lambda: schemas.RecipeSearchRequest(exclude_ingredients=["a"] * 51),
    lambda: schemas.RecipeSearchRequest(preferred_ingredients=[_big(201)]),
    lambda: schemas.RecipeParamSearchRequest(include_ingredients=["a"] * 51),
    lambda: schemas.FoodChatChatRequest(content=_big(4001), member_id="m"),
    lambda: schemas.ChatRequest(message=_big(4001)),
    lambda: schemas.SummarizeRequest(query="q", results=[{"t": "a"}] * 26),
    lambda: schemas.SummarizeRequest(query="q", results=[{"abstract": _big(40000)}]),
    lambda: schemas.RecipeSubstituteRequest(ingredient=_big(201)),
    lambda: schemas.RecipeAdaptAnalysedRequest(region="IE", analysis={"blob": _big(1024 * 1024 + 1)}),
    lambda: schemas.RecipeSimulationRequest(region="IE", edits=[{"position": 1, "op": "remove"}] * 51),
    lambda: schemas.MemberAdaptedRecipeStoreRequest(payload={"blob": _big(512 * 1024 + 1)}),
    lambda: schemas.HouseholdCreate(name="h", metadata={"blob": _big(64 * 1024 + 1)}),
    lambda: schemas.HouseholdUpdate(metadata={"blob": _big(64 * 1024 + 1)}),
    lambda: schemas.HouseholdMemberProfileUpdate(nutritional_preferences={"blob": _big(64 * 1024 + 1)}),
    lambda: schemas.HouseholdMemberProfileCreate(allergies=["milk"] * 51),
    lambda: schemas.FoodChatToolInvokeRequest(member_id="m", arguments={"blob": _big(64 * 1024 + 1)}),
    lambda: schemas.FoodChatComposeRequest(member_id="m", picks=[], message=_big(4001)),
    lambda: schemas.CatalogSearchRequest(fq=["a"] * 51),
])
def test_oversized_input_is_refused(build):
    with pytest.raises(ValidationError):
        build()


def test_what_the_ui_sends_still_fits():
    schemas.RecipeProfileRequest(raw_recipe="Pancakes\n" + "2 eggs\n" * 500)
    schemas.RecipeSearchRequest(question="quick vegan dinner", exclude_allergens=["milk", "egg"],
                                diet_tags=["vegan"], cuisines=["italian", "greek"])
    schemas.SummarizeRequest(query="omega-3", results=[{"urn": "u", "title": "t", "abstract": _big(3000)}] * 6)
    schemas.RecipeAdaptAnalysedRequest(region="IE", analysis={"ingredients": [{"name": "x"}] * 40})
    schemas.CatalogSearchRequest(fq=["cuisines:(" + " OR ".join(["italian"] * 100) + ")"])
    schemas.HouseholdMemberProfileUpdate(nutritional_preferences={"dietary_preferences": {"fruit": {"apple": "like"}}})


class _FakeDB:
    def __init__(self, count):
        self.count = count

    async def scalar(self, statement):
        return self.count


def test_a_member_cannot_grow_a_table_without_bound():
    from api.v1.household_members import _refuse_if_full
    from exceptions import ConflictError
    from sql import MemberSavedItem

    asyncio.run(_refuse_if_full(_FakeDB(999), MemberSavedItem, 1000, "saved items",
                                MemberSavedItem.member_id == "m"))
    with pytest.raises(ConflictError):
        asyncio.run(_refuse_if_full(_FakeDB(1000), MemberSavedItem, 1000, "saved items",
                                    MemberSavedItem.member_id == "m"))


# --------------------------------------------------------------- GW-12 --

def test_one_caller_cannot_hold_every_slow_slot(monkeypatch):
    from backend.recipewrangler import _SlowCallLimiter
    from exceptions import RateLimitError

    monkeypatch.setenv("RW_SLOW_CALLS_PER_USER", "2")
    monkeypatch.setenv("RW_SLOW_CALLS_TOTAL", "8")
    limiter = _SlowCallLimiter()

    async def run():
        async with limiter.slot("u-1"):
            async with limiter.slot("u-1"):
                with pytest.raises(RateLimitError):
                    async with limiter.slot("u-1"):
                        pass
                # Somebody else is not affected.
                async with limiter.slot("u-2"):
                    assert limiter.in_flight == 3
        assert limiter.in_flight == 0 and limiter.by_caller == {}

    asyncio.run(run())


def test_slow_calls_leave_connections_for_fast_reads(monkeypatch):
    from backend.recipewrangler import _SlowCallLimiter
    from exceptions import ServiceUnavailableError

    monkeypatch.setenv("RW_SLOW_CALLS_TOTAL", "2")
    monkeypatch.setenv("RW_SLOW_CALLS_PER_USER", "5")
    limiter = _SlowCallLimiter()

    async def run():
        async with limiter.slot("a"):
            async with limiter.slot("b"):
                with pytest.raises(ServiceUnavailableError):
                    async with limiter.slot("c", wait_seconds=0.2):
                        pass

    asyncio.run(run())


def test_member_facing_timeouts_stay_inside_the_ingress():
    from backend import recipewrangler

    assert 60 <= recipewrangler.MEMBER_CALL_TIMEOUT < 120


@pytest.fixture()
def rw_answers(monkeypatch):
    from backend.recipewrangler import RecipeWrangler

    def install(handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://rw")
        monkeypatch.setattr(RecipeWrangler, "_client", client)
        return RecipeWrangler

    return install


def test_a_recipewrangler_5xx_is_not_reflected(rw_answers):
    from exceptions import APIException

    rw = rw_answers(lambda r: httpx.Response(500, json={"detail": "Neo4j at 10.244.1.9 refused: password"}))
    with pytest.raises(APIException) as raised:
        asyncio.run(rw.count_recipes())
    assert raised.value.status_code == 502
    assert "Neo4j" not in raised.value.detail and "10.244" not in raised.value.detail


def test_a_recipewrangler_4xx_keeps_its_explanation(rw_answers):
    from exceptions import APIException

    rw = rw_answers(lambda r: httpx.Response(404, json={"detail": "No profile found. Profile the recipe first."}))
    with pytest.raises(APIException) as raised:
        asyncio.run(rw.count_recipes())
    assert raised.value.status_code == 404
    assert "Profile the recipe first" in raised.value.detail


def test_a_refused_recipewrangler_connection_is_a_503(rw_answers):
    from exceptions import APIException

    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    rw = rw_answers(refuse)
    with pytest.raises(APIException) as raised:
        asyncio.run(rw.count_recipes())
    assert raised.value.status_code == 503


@pytest.fixture()
def fs_answers(monkeypatch):
    from backend.foodscholar import FoodScholar

    def install(handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fs")
        monkeypatch.setattr(FoodScholar, "_client", client)
        return FoodScholar

    return install


@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_foodscholar_refusals_keep_their_status(fs_answers, status):
    from exceptions import APIException

    fs = fs_answers(lambda r: httpx.Response(status, json={"detail": "no such guide"}))
    with pytest.raises(APIException) as raised:
        asyncio.run(fs.get_guideline_storage("abc"))
    assert raised.value.status_code == status


def test_a_foodscholar_failure_is_a_generic_502(fs_answers):
    from exceptions import APIException

    fs = fs_answers(lambda r: httpx.Response(500, text="Traceback (most recent call last): ..."))
    with pytest.raises(APIException) as raised:
        asyncio.run(fs.get_guideline_storage("abc"))
    assert raised.value.status_code == 502
    assert "Traceback" not in raised.value.detail


def test_a_foodscholar_timeout_is_a_504(fs_answers):
    from exceptions import APIException

    def slow(request):
        raise httpx.ReadTimeout("timed out", request=request)

    fs = fs_answers(slow)
    with pytest.raises(APIException) as raised:
        asyncio.run(fs.get_guideline_storage("abc"))
    assert raised.value.status_code == 504


def test_a_foodscholar_stream_refusal_keeps_its_status(fs_answers):
    from exceptions import APIException

    fs = fs_answers(lambda r: httpx.Response(404, json={"detail": "no such session"}))

    async def first():
        return await fs.ask_question_stream({"question": "x"}).__anext__()

    with pytest.raises(APIException) as raised:
        asyncio.run(first())
    assert raised.value.status_code == 404
