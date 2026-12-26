from fastapi import APIRouter, Request, Depends, Query
from fastapi.responses import StreamingResponse
from typing import List, Literal, Optional
from pydantic import BaseModel, Field
from routers.generic import render
import logging
import context
from auth import auth, _extract_roles
from backend.recipewrangler import RECIPEWRANGLER
from budget import guest_budget
from exceptions import APIException, AuthorizationError
from sse_relay import SseRelay
from schemas import (
    CatalogSearchRequest,
    RecipeAdaptAnalysedRequest,
    RecipeAdaptSimulateRequest,
    AdaptationGoal,
    AdaptationMode,
    MemberDiet,
    RecipeSimulationRequest,
    RecipeAdaptSimulateResponse,
    RecipeAdaptSuggestionsRequest,
    RecipeAdaptSuggestionsResponse,
    RecipeProfileRequest,
    RecipeScaleRequest,
    RecipeSearchRequest,
    RecipeParamSearchRequest,
    RecipeBulkStatusRequest,
    RecipeCreateRequest,
    RecipeCreateResponse,
    RecipeDetailsBatchRequest,
    RecipeDisableByQueryRequest,
    RecipeDisableRequest,
    RecipeRegionEnum,
    RecipeStatusResponse,
    RecipeSubstituteRequest,
    RecipeSubstituteResponse,
    RecipeUpdateRequest,
    RecipeUpdateResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/recipewrangler", tags=["Recipe Wrangler Operations"])

# Roles allowed to manage recipe status and see disabled recipes.
_CONSOLE_ROLES = {"admin", "expert"}


def _require_console_roles(user: dict, capability: str) -> None:
    roles = {str(r).lower() for r in _extract_roles(user)}
    if not (_CONSOLE_ROLES & roles):
        raise AuthorizationError(
            detail=f"{capability} requires one of: {sorted(_CONSOLE_ROLES)}",
            extra={"roles": sorted(roles)},
        )


@router.get("/status", dependencies=[Depends(auth())])
@render()
async def status(request: Request):
    return await RECIPEWRANGLER.status()


@router.post("/recipes/", dependencies=[Depends(auth("admin,expert"))])
@render()
async def create_recipe(payload: RecipeCreateRequest, request: Request):
    """Create a new structured recipe. Admin and expert roles only."""
    created = await RECIPEWRANGLER.create_recipe(
        payload.model_dump(exclude_none=True)
    )
    return RecipeCreateResponse(**created)


@router.get("/recipes/autocomplete", dependencies=[Depends(auth())])
@render()
async def autocomplete_recipes(
    request: Request,
    q: str = Query(
        default="",
        min_length=0,
        max_length=120,
        description="Query string used to autocomplete recipe titles",
    ),
    limit: int = Query(
        default=8,
        ge=1,
        le=20,
        description="Maximum number of autocomplete suggestions to return",
    ),
):
    """Autocomplete recipe titles from Elasticsearch."""
    return await RECIPEWRANGLER.autocomplete_recipes(q=q, limit=limit)


@router.get("/recipes/count", dependencies=[Depends(auth())])
@render()
async def get_recipe_count(request: Request):
    """Return the total number of recipes in the graph."""
    return await RECIPEWRANGLER.count_recipes()


# ----------------------------------------------------------------------
# Catalog passthrough — RecipeWrangler's /api/v2/recipes surface.
#
# The /recipes/* routes above read Neo4j. The annotation facets (cuisine,
# mood, flavour, food group) are Elasticsearch-owned and exist only on the
# catalog index, so no v1 route can return them however it is called — which
# is why they were unreachable from the UI entirely.
#
# `/catalog/{recipe_id}` is declared last on purpose: FastAPI matches in
# declaration order, so a path parameter registered before /facets, /browse
# or /vocabulary would swallow them and proxy "facets" as a recipe id.
# ----------------------------------------------------------------------


@router.post("/catalog/search", dependencies=[Depends(guest_budget("search"))])
@render()
async def catalog_search(
    payload: CatalogSearchRequest,
    request: Request,
    user: dict = Depends(auth()),
):
    """Search the catalog index. Returns {results, facets, total, max_result_window}."""
    # Gated exactly as include_disabled is on the v1 search paths. RecipeWrangler
    # scopes visibility from the forwarded identity as well, but refusing here
    # gives the caller a real 403 instead of silently narrowed results.
    if payload.include_inactive:
        _require_console_roles(user, "include_inactive")
    return await RECIPEWRANGLER.catalog_search(payload.model_dump())


@router.get("/catalog/facets", dependencies=[Depends(auth())])
@render()
async def catalog_facets(request: Request):
    """List every field that can be passed in `facets` on catalog search."""
    return await RECIPEWRANGLER.catalog_facets()


@router.get("/catalog/browse", dependencies=[Depends(auth())])
@render()
async def catalog_browse(
    request: Request,
    course_type: str | None = Query(
        default=None, description="e.g. desserts, main-dish, soup"
    ),
    cuisine: str | None = Query(default=None, description="e.g. italian, thai"),
    source: str | None = Query(default=None, description="Canonical source slug"),
    q: str | None = Query(default=None, description="Optional free-text query"),
    limit: int = Query(default=24, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    """Browse the catalog by category."""
    return await RECIPEWRANGLER.catalog_browse(
        course_type=course_type,
        cuisine=cuisine,
        source=source,
        q=q,
        limit=limit,
        offset=offset,
    )


@router.get("/catalog/vocabulary", dependencies=[Depends(auth())])
@render()
async def catalog_vocabulary(request: Request):
    """The closed value sets the UI should offer instead of free text."""
    return await RECIPEWRANGLER.catalog_vocabulary()


@router.get("/catalog/{recipe_id}", dependencies=[Depends(auth())])
@render()
async def catalog_get_recipe(recipe_id: str, request: Request):
    """Fetch one recipe document from the catalog index.

    Carries the annotation facets the v1 detail route cannot: `cuisines`,
    `moods`, `flavor_profiles`, `food_groups`.
    """
    return await RECIPEWRANGLER.catalog_get_recipe(recipe_id)


@router.get("/recipes/{recipe_id}")
@render()
async def get_recipe(
    recipe_id: str,
    request: Request,
    region: RecipeRegionEnum | None = Query(
        default=None,
        description="Optional nutrition region selector: IE, HU, EU, or SI.",
    ),
    slim: bool = Query(
        default=False,
        description="When true, return only card-level fields with no nutrition data.",
    ),
    include_disabled: bool = Query(
        default=False,
        description="Console/admin only: also resolve disabled (soft-deleted) recipes.",
    ),
    user: dict = Depends(auth()),
):
    """Retrieve a recipe by id, optionally using its lightweight card representation."""
    if include_disabled:
        _require_console_roles(user, "include_disabled")
    return await RECIPEWRANGLER.get_recipe(
        recipe_id,
        region=region.value if region else None,
        slim=slim,
        include_disabled=include_disabled,
    )


@router.patch("/recipes/{recipe_id}", dependencies=[Depends(auth("admin,expert"))])
@render()
async def update_recipe(
    recipe_id: str,
    payload: RecipeUpdateRequest,
    request: Request,
):
    """Patch mutable recipe fields on an existing recipe. Admin and expert roles only."""
    updated = await RECIPEWRANGLER.update_recipe(
        recipe_id,
        payload.model_dump(exclude_none=True),
    )
    return RecipeUpdateResponse(**updated)


def _search_arguments(payload: RecipeSearchRequest, user: dict) -> dict:
    """What both question-search routes check and forward, in one place.

    Gated exactly as on /recipes/param_search. Withdrawn recipes are visible
    to the console, and a text search is how an expert actually finds one —
    leaving this ungated here would make the param_search gate decorative.
    """
    if payload.include_disabled:
        _require_console_roles(user, "include_disabled")
    return dict(
        question=payload.question,
        exclude_allergens=payload.exclude_allergens,
        diet_tags=payload.diet_tags,
        preferred_ingredients=payload.preferred_ingredients,
        exclude_ingredients=payload.exclude_ingredients,
        region=payload.region,
        include_disabled=payload.include_disabled,
        limit=payload.limit,
        offset=payload.offset,
        # Forwarded by name from the request model. Anything in
        # RECIPEWRANGLER._FILTER_FIELDS that the model also declares goes
        # through, so adding a facet is a schema change only.
        **{
            name: getattr(payload, name)
            for name in RECIPEWRANGLER._FILTER_FIELDS
            if getattr(payload, name, None)
        },
    )


@router.post(
    "/recipes/search",
    dependencies=[Depends(guest_budget("search"))],
)
@render()
async def search_recipes(
    payload: RecipeSearchRequest,
    request: Request,
    user: dict = Depends(auth()),
):
    """Search recipes via the knowledge graph."""
    return await RECIPEWRANGLER.search_recipes(**_search_arguments(payload, user))


#: What the gateway says when it has to end a search stream itself. The UI
#: shows its own words by `code`; these only have to be safe to show.
_STREAM_CUT = {
    "timeout": "Recipe search did not answer in time.",
    "search_unavailable": "Recipe search is unavailable right now.",
    "internal": "Recipe search could not be completed.",
}


async def _relay_search(first_chunk: bytes, upstream, relay: SseRelay):
    """RecipeWrangler's frames as they arrive, then exactly one ending.

    RecipeWrangler ends every search with `done` or `error`. When it cannot
    (it fell silent past the read timeout, or its connection dropped), the
    gateway ends the stream with the contract's `error` frame instead of
    cutting the connection after the 200. A browser that leaves cancels this
    generator at its current await, which closes the upstream request and
    frees its slow-call slot; nothing is caught on that path.
    """
    failure = None
    try:
        for frame in relay.feed(first_chunk):
            yield frame
        async for chunk in upstream:
            for frame in relay.feed(chunk):
                yield frame
        for frame in relay.finish():
            yield frame
        if not relay.finished:
            failure = ("search_unavailable", 502)
            logger.warning("recipewrangler.search_stream.unfinished",
                           extra={"search_id": relay.search_id, "seq": relay.seq})
    except APIException as exc:
        failure = ("timeout", 504) if exc.status_code == 504 else ("search_unavailable", exc.status_code)
        logger.warning("recipewrangler.search_stream.cut",
                       extra={"search_id": relay.search_id, "seq": relay.seq,
                              "status": exc.status_code})
    except Exception:
        failure = ("internal", 500)
        logger.exception("recipewrangler.search_stream.failed",
                         extra={"search_id": relay.search_id, "seq": relay.seq})
    if failure and relay.can_end_with_error():
        code, status = failure
        yield relay.error_frame(code, _STREAM_CUT[code], status)


@router.post(
    "/recipes/search/stream",
    dependencies=[Depends(guest_budget("search"))],
)
async def search_recipes_stream(
    payload: RecipeSearchRequest,
    request: Request,
    user: dict = Depends(auth()),
):
    """The question search, streamed: its steps as Server-Sent Events.

    The same body, checks, guest budget (one stream is one search) and
    forwarded identity as `/recipes/search`. RecipeWrangler's `step`,
    `results`, `done` and `error` frames pass through as they come, without
    the JSON envelope, as FoodScholar's QA stream does; `results` carries the
    body `/recipes/search` answers with.

    Not wrapped in `@render()`, and primed: the first frame is read before
    the response starts, so a refusal (403, 422, 429), an upstream error or a
    RecipeWrangler without this route (404: the UI then uses
    `/recipes/search`) is an ordinary JSON error, never a 200 that says
    nothing.
    """
    arguments = _search_arguments(payload, user)
    relay = SseRelay(search_id=context.get_request_id())
    upstream = RECIPEWRANGLER.search_recipes_stream(**arguments)
    try:
        first_chunk = await upstream.__anext__()
    except StopAsyncIteration:
        first_chunk = b""

    return StreamingResponse(
        _relay_search(first_chunk, upstream, relay),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # Without this an nginx-style ingress may buffer the stream and
            # the steps arrive all at once, at the end.
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/recipes/param_search",
    dependencies=[Depends(guest_budget("search"))],
)
@render()
async def param_search_recipes(
    payload: RecipeParamSearchRequest,
    request: Request,
    user: dict = Depends(auth()),
):
    """Run deterministic parameter-based recipe search."""
    if payload.include_disabled:
        _require_console_roles(user, "include_disabled")
    return await RECIPEWRANGLER.param_search_recipes(
        include_ingredients=payload.include_ingredients,
        exclude_ingredients=payload.exclude_ingredients,
        exclude_allergens=payload.exclude_allergens,
        diet_tags=payload.diet_tags,
        preferred_ingredients=payload.preferred_ingredients,
        sources=payload.sources,
        dish_types=payload.dish_types,
        max_duration_minutes=payload.max_duration_minutes,
        limit=payload.limit,
        offset=payload.offset,
        sort_by=payload.sort_by,
        include_facets=payload.include_facets,
        include_disabled=payload.include_disabled,
        # Same name-driven forwarding as /recipes/search, minus the fields
        # already passed by name above — repeating one would be a duplicate
        # keyword argument, not a harmless overwrite.
        **{
            name: getattr(payload, name)
            for name in RECIPEWRANGLER._FILTER_FIELDS
            if name not in {"sources", "dish_types"} and getattr(payload, name, None)
        },
    )


@router.post(
    "/recipes/details",
    dependencies=[Depends(auth())],
)
@render()
async def recipe_details_batch(payload: RecipeDetailsBatchRequest, request: Request):
    """Batch-resolve recipe ids to slim cards (favourites hydrate through this)."""
    return await RECIPEWRANGLER.recipe_details_batch(
        recipe_ids=payload.recipe_ids,
        region=payload.region,
    )


@router.post(
    "/recipes/scale",
    dependencies=[Depends(auth())],
)
@render()
async def scale_recipe(payload: RecipeScaleRequest, request: Request):
    """Rewrite a recipe's measurements for a different serving count.

    No guest budget: upstream this is string arithmetic with no model call and
    no catalog read, and it sits behind a serving stepper a member may click
    several times in a row.
    """
    return await RECIPEWRANGLER.scale_recipe(
        measurements=payload.measurements,
        from_serves=payload.from_serves,
        to_serves=payload.to_serves,
    )


@router.post(
    "/recipes/profile",
    dependencies=[Depends(guest_budget("search"))],
)
@render()
async def profile_recipe(
    payload: RecipeProfileRequest,
    request: Request,
    user: dict = Depends(auth()),
):
    """Run parsing + profiling pipeline on raw recipe text."""
    # `persist_trace` makes RecipeWrangler write the result over the stored
    # nutrition profile of whichever catalogue recipe's title matches the
    # pasted text (RW-1). Console roles only; anybody else's value is ignored
    # rather than refused, so a client that always sends it keeps working.
    # RecipeWrangler now also needs the editor to name the recipe
    # (`recipe_id`); both travel only for the console, together.
    roles = {str(r).lower() for r in _extract_roles(user)}
    persist_trace = bool(payload.persist_trace) and bool(_CONSOLE_ROLES & roles)
    return await RECIPEWRANGLER.profile_recipe(
        raw_recipe=payload.raw_recipe,
        region=payload.region,
        persist_trace=persist_trace,
        parse_only=payload.parse_only,
        annotate=payload.annotate,
        recipe_id=payload.recipe_id if persist_trace else None,
    )


@router.post(
    "/recipes/{recipe_id}/substitute",
    dependencies=[Depends(auth()), Depends(guest_budget("search"))],
)
@render()
async def substitute_recipe_ingredient(
    recipe_id: str,
    payload: RecipeSubstituteRequest,
    request: Request,
):
    """Substitute an ingredient and return the updated nutrition profile."""
    substituted = await RECIPEWRANGLER.substitute_recipe_ingredient(
        recipe_id=recipe_id,
        ingredient=payload.ingredient,
        region=payload.region.value,
    )
    return RecipeSubstituteResponse(**substituted)


@router.post(
    "/recipes/{recipe_id}/adapt/suggestions",
    dependencies=[Depends(auth()), Depends(guest_budget("search"))],
)
@render()
async def adapt_recipe_suggestions(
    recipe_id: str,
    payload: RecipeAdaptSuggestionsRequest,
    request: Request,
):
    """Ranked ingredient-swap suggestions to improve the recipe's Nutri-Score or CO2e."""
    suggestions = await RECIPEWRANGLER.adapt_suggestions(
        recipe_id=recipe_id,
        region=payload.region.value,
        mode=payload.mode.value,
        max_swaps=payload.max_swaps,
        use_llm=payload.use_llm,
        goal_nutrients=payload.goal_nutrients,
    )
    return RecipeAdaptSuggestionsResponse(**suggestions)


@router.post(
    "/recipes/{recipe_id}/adapt/simulate",
    dependencies=[Depends(auth()), Depends(guest_budget("search"))],
)
@render()
async def adapt_recipe_simulate(
    recipe_id: str,
    payload: RecipeAdaptSimulateRequest,
    request: Request,
):
    """Simulate one specific ingredient swap and return the nutrition deltas."""
    simulated = await RECIPEWRANGLER.adapt_simulate(
        recipe_id=recipe_id,
        region=payload.region.value,
        original_ingredient=payload.swap.original_ingredient,
        substitute_ingredient=payload.swap.substitute_ingredient,
        weight_g=payload.swap.weight_g,
    )
    return RecipeAdaptSimulateResponse(**simulated)


@router.get(
    "/recipes/{recipe_id}/adaptations",
    dependencies=[Depends(auth()), Depends(guest_budget("search"))],
)
@render()
async def recipe_adaptation(
    recipe_id: str,
    request: Request,
    region: RecipeRegionEnum,
    mode: Optional[AdaptationMode] = Query(None, description="Default `nutrition`. Not with `goals`."),
    goals: Optional[List[AdaptationGoal]] = Query(None, description="What to improve: nutrition, sustainability and/or cost (cheaper). Repeat the parameter. Replaces `mode`."),
    allergens: List[str] = Query(default=[], description="Member allergens; no swap may contain them. Repeat the parameter."),
    diet: Optional[MemberDiet] = Query(default=None),
    cost: Literal["any", "same", "cheaper"] = Query("any", description="Budget limit: any, keep the same cost, or make it cheaper."),
    time: Literal["any", "same", "faster"] = Query("any", description="Cooking-time limit: any, no longer than now, or faster."),
):
    """One adaptation of the recipe for the member's goals and region, under
    their budget and time limits, in the same row shape for every goal. Goals
    are any of nutrition, sustainability and cost; with cost the swap is
    cheaper and a goal left out does not get worse. The answer may be
    `pending` with `retry_after_seconds`: the UI asks again.

    Passed through untouched: the shape is the recipe backend's
    `AdaptationResponse`, whose nested parts differ per mode, so a gateway
    schema would only drop fields the UI reads. With allergens or a diet the
    backend never serves a stored row unchecked.
    """
    if goals and mode:
        raise APIException(status_code=422, detail="send goals or mode, not both", code="recipewrangler/goals_and_mode",
                           extra={"title": "RequestValidationError"})
    return await RECIPEWRANGLER.get_adaptation(
        recipe_id=recipe_id,
        mode=None if goals else (mode or "nutrition"),
        goals=goals or None,
        region=region.value,
        allergens=allergens,
        diet=diet,
        cost=cost,
        time=time,
    )


@router.post(
    "/recipes/adapt",
    dependencies=[Depends(auth()), Depends(guest_budget("search"))],
)
@render()
async def adapt_analysed_recipe(payload: RecipeAdaptAnalysedRequest, request: Request):
    """Improve a member's own recipe: the same answer as
    `GET /recipes/{id}/adaptations`, from the unchanged POST /recipes/profile
    response the member got for it. Computed in the request (tens of seconds),
    nothing is saved. 409 `profile_outdated`: analyse the recipe again.
    """
    return await RECIPEWRANGLER.adapt_analysed(payload.model_dump(mode="json", exclude_none=True))


@router.get(
    "/recipes/{recipe_id}/simulate",
    dependencies=[Depends(auth()), Depends(guest_budget("simulate"))],
)
@render()
async def recipe_simulation_options(recipe_id: str, request: Request, region: RecipeRegionEnum):
    """Start of "Try your own swaps": the recipe's lines (main ingredient first,
    flags for the line costing the most Nutri-Score points and the one with the
    most CO2e) and the baseline nutrition and CO2e per serving."""
    return await RECIPEWRANGLER.simulation_options(recipe_id=recipe_id, region=region.value)


@router.get(
    "/recipes/{recipe_id}/simulate/foods",
    dependencies=[Depends(auth()), Depends(guest_budget("simulate"))],
)
@render()
async def recipe_simulation_foods(
    recipe_id: str,
    request: Request,
    region: RecipeRegionEnum,
    position: int = Query(..., description="The line to replace, from GET /simulate."),
    q: str = Query("", max_length=80, description="Words that must all appear in the food's name."),
    limit: int = Query(30, ge=1, le=100),
    allergens: List[str] = Query(default=[], description="Member allergens; foods with them are left out."),
    diet: Optional[MemberDiet] = Query(default=None),
):
    """Foods that may replace one line, our own suggestions first. Called as the member types."""
    return await RECIPEWRANGLER.simulation_foods(
        recipe_id=recipe_id, region=region.value, position=position, q=q, limit=limit, allergens=allergens, diet=diet,
    )


@router.post(
    "/recipes/{recipe_id}/simulate",
    dependencies=[Depends(auth()), Depends(guest_budget("simulate"))],
)
@render()
async def recipe_simulation(recipe_id: str, payload: RecipeSimulationRequest, request: Request):
    """Nutrition and CO2e per serving before and after the member's own edits
    (swap, grams, remove), a cost verdict and allergen or diet warnings. Not a
    recommendation; nothing is saved."""
    return await RECIPEWRANGLER.simulate(recipe_id=recipe_id, payload=payload.model_dump(mode="json"))


@router.post(
    "/recipes/{recipe_id}/simulate/recipe",
    # Not the generous "simulate" budget: this one asks a hosted model to
    # rewrite the steps, so it counts like a search (GW-4).
    dependencies=[Depends(auth()), Depends(guest_budget("search"))],
)
@render()
async def recipe_simulation_recipe(recipe_id: str, payload: RecipeSimulationRequest, request: Request):
    """The recipe after the member's edits: title, lines (`changed_lines` marks
    the edited ones), steps (`steps_rewritten` says whether a model adjusted
    them) and the recipe's time."""
    return await RECIPEWRANGLER.simulated_recipe(recipe_id=recipe_id, payload=payload.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Recipe soft-delete (disable/enable) — console/admin operations
# ---------------------------------------------------------------------------

@router.post(
    "/recipes/disable",
    dependencies=[Depends(auth("admin,expert"))],
)
@render()
async def bulk_disable_recipes(payload: RecipeBulkStatusRequest, request: Request):
    """Bulk disable (soft-delete) recipes by explicit IDs. Reversible."""
    result = await RECIPEWRANGLER.bulk_disable_recipes(
        payload.recipe_ids, reason=payload.reason
    )
    return RecipeStatusResponse(**result)


@router.post(
    "/recipes/enable",
    dependencies=[Depends(auth("admin,expert"))],
)
@render()
async def bulk_enable_recipes(payload: RecipeBulkStatusRequest, request: Request):
    """Bulk re-enable previously disabled recipes by explicit IDs."""
    result = await RECIPEWRANGLER.bulk_enable_recipes(payload.recipe_ids)
    return RecipeStatusResponse(**result)


@router.post(
    "/recipes/disable-by-query",
    dependencies=[Depends(auth("admin,expert"))],
)
@render()
async def disable_recipes_by_query(
    payload: RecipeDisableByQueryRequest,
    request: Request,
    user: dict = Depends(auth()),
):
    """Bulk disable every recipe matching param_search filters.

    Refuses an unconstrained query unless allow_unfiltered is set (and, at
    RecipeWrangler, an admin's confirm="disable-every-recipe").
    """
    body = payload.model_dump(exclude_none=True)
    # Withdrawing the whole corpus is an admin's call: an expert's `confirm`
    # is not forwarded, so RecipeWrangler refuses it as unconfirmed.
    if "admin" not in {str(r).lower() for r in _extract_roles(user)}:
        body.pop("confirm", None)
    result = await RECIPEWRANGLER.disable_recipes_by_query(body)
    return RecipeStatusResponse(**result)


@router.post(
    "/recipes/{recipe_id}/disable",
    dependencies=[Depends(auth("admin,expert"))],
)
@render()
async def disable_recipe(
    recipe_id: str,
    request: Request,
    payload: RecipeDisableRequest | None = None,
):
    """Disable (soft-delete) a single recipe so it is never served anywhere."""
    result = await RECIPEWRANGLER.disable_recipe(
        recipe_id, reason=payload.reason if payload else None
    )
    return RecipeStatusResponse(**result)


@router.post(
    "/recipes/{recipe_id}/enable",
    dependencies=[Depends(auth("admin,expert"))],
)
@render()
async def enable_recipe(recipe_id: str, request: Request):
    """Re-enable a previously disabled recipe."""
    result = await RECIPEWRANGLER.enable_recipe(recipe_id)
    return RecipeStatusResponse(**result)


# ---------------------------------------------------------------------------
# Source import
#
# Admin and expert only. It writes recipes into the corpus and fetches at
# length from somebody else's site; neither is a participant-facing action.
# ---------------------------------------------------------------------------

class SourceImportBody(BaseModel):
    location: str = Field(max_length=2000)
    source_slug: Optional[str] = Field(default=None, max_length=64)
    region: str = Field(default="IE", max_length=8)
    include: Optional[str] = Field(default=None, max_length=300)
    exclude: Optional[str] = Field(default=None, max_length=300)
    limit: int = Field(default=200, ge=1, le=5000)
    delay: float = Field(default=1.0, ge=0, le=30)
    respect_robots: bool = True
    #: Defaults to a preview, on both sides. Reading a source costs fetches;
    #: writing it costs a profiling run per recipe and is much harder to undo.
    dry_run: bool = True


@router.post("/ingest/source", dependencies=[Depends(auth("admin,expert"))])
@render()
async def start_source_import(payload: SourceImportBody, request: Request):
    """Start importing a source from its sitemap or feed. Returns a run to poll."""
    return await RECIPEWRANGLER.start_source_import(payload.model_dump())


@router.get("/ingest/source/runs", dependencies=[Depends(auth("admin,expert"))])
@render()
async def list_source_imports(request: Request, limit: int = 20):
    """Recent source imports, newest first."""
    return await RECIPEWRANGLER.source_import_runs(limit)


@router.get("/ingest/source/runs/{run_id}", dependencies=[Depends(auth("admin,expert"))])
@render()
async def get_source_import(run_id: str, request: Request):
    """One source import and how far it has got."""
    return await RECIPEWRANGLER.source_import_run(run_id)


@router.get("/ingest/sources", dependencies=[Depends(auth("admin,expert"))])
@render()
async def list_ingest_sources(request: Request):
    """The source registry, with what each licence permits."""
    return await RECIPEWRANGLER.ingest_sources()
