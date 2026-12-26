from urllib.parse import quote

import asyncio
import os
import time
from contextlib import asynccontextmanager

import httpx
import context
from contextvars import ContextVar
from typing import Any, Dict, List, Optional
from main import config
from exceptions import APIException, ServiceUnavailableError
import logging

logger = logging.getLogger(__name__)


def _seg(value: Any) -> str:
    """One path segment for an upstream URL, percent-encoded.

    Every id a caller supplies goes through this before it is put into a
    path (GW-5): unquoted, `abc?include_disabled=true` became a query string
    on the upstream call and `..` walked up the upstream's routes.
    """
    return quote(str(value), safe="")

# The verified token payload for the in-flight request.
#
# Set by the identity middleware in main.py and read by `_request`, so every
# proxied call forwards the caller automatically. The alternative was threading
# a `headers=` argument through all eighteen routes, which fails the moment
# someone adds a nineteenth and forgets.
CURRENT_TOKEN_PAYLOAD: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "rw_current_token_payload", default=None
)


def _raise_for_upstream(response: httpx.Response) -> None:
    """Propagate RecipeWrangler errors with their real status and detail.

    raise_for_status() used to surface every upstream 4xx as an opaque 500
    InternalError, hiding messages like "No profile found ... Profile the
    recipe first." from clients.

    A 5xx (or a 401, which means RecipeWrangler refused this gateway, not the
    user) gets the shared generic text instead: its body is RecipeWrangler's
    internals, not something to show a browser (GW-14).
    """
    if response.status_code < 400:
        return
    if response.status_code >= 500 or response.status_code == 401:
        from backend.upstream import error_for

        raise error_for("recipewrangler", response, label="RecipeWrangler")
    detail = ""
    code = None
    try:
        body = response.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                detail = str(err.get("detail") or "")
                code = err.get("code")
            if not detail and body.get("detail") is not None:
                raw = body.get("detail")
                if isinstance(raw, dict) and raw.get("code"):
                    # /simulate refusals: {code, message, reason}. The UI acts on the code.
                    detail = str(raw.get("message") or raw["code"])
                    code = f"recipewrangler/{raw['code']}"
                else:
                    detail = raw if isinstance(raw, str) else str(raw)
    except Exception:
        detail = (response.text or "")[:300]
    raise APIException(
        status_code=response.status_code,
        detail=detail or f"RecipeWrangler returned HTTP {response.status_code}",
        code=code or "upstream/recipewrangler",
        extra={"title": "UpstreamError", "upstream_status": response.status_code},
    )


#: Every member-facing call stays under the ingress's 120 s read timeout, so
#: the gateway never keeps working on an answer nobody will read (GW-12).
def _member_timeout() -> float:
    try:
        return float(os.getenv("RW_MEMBER_TIMEOUT_SECONDS", "110"))
    except ValueError:
        return 110.0


#: Raise RW_MEMBER_TIMEOUT_SECONDS only together with the ingress's
#: proxy-read-timeout for the same paths.
MEMBER_CALL_TIMEOUT = _member_timeout()


def _env_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


class _SlowCallLimiter:
    """Bounds the slow, model-backed RecipeWrangler calls (GW-12).

    Live adaptations take 18-60 s and own-recipe adaptation up to minutes;
    with one shared pool of 15 connections, one account holding 15 of them
    made every recipe page, search and favourites load wait and fail. Slow
    calls now get at most RW_SLOW_CALLS_TOTAL connections in all (the rest
    stay free for fast reads) and at most RW_SLOW_CALLS_PER_USER per caller.

    A counter on the single event loop, not an asyncio.Semaphore, so it is not
    bound to whichever loop first touched it.
    """

    def __init__(self):
        self.in_flight = 0
        self.by_caller: Dict[str, int] = {}

    @property
    def total(self) -> int:
        return _env_int("RW_SLOW_CALLS_TOTAL", 8)

    @property
    def per_caller(self) -> int:
        return _env_int("RW_SLOW_CALLS_PER_USER", 3)

    @asynccontextmanager
    async def slot(
        self,
        caller: str,
        wait_seconds: float = 10.0,
        *,
        own_detail: str = "You already have recipe adaptations in progress. "
                          "Please wait for them to finish.",
        busy_detail: str = "Recipe adaptation is busy right now. Please try again in a moment.",
    ):
        from exceptions import RateLimitError

        deadline = time.monotonic() + wait_seconds
        while True:
            if self.by_caller.get(caller, 0) >= self.per_caller:
                raise RateLimitError(detail=own_detail, retry_after=5)
            if self.in_flight < self.total:
                break
            if time.monotonic() >= deadline:
                raise ServiceUnavailableError(detail=busy_detail, retry_after=5)
            await asyncio.sleep(0.1)
        self.in_flight += 1
        self.by_caller[caller] = self.by_caller.get(caller, 0) + 1
        try:
            yield
        finally:
            self.in_flight -= 1
            remaining = self.by_caller.get(caller, 1) - 1
            if remaining > 0:
                self.by_caller[caller] = remaining
            else:
                self.by_caller.pop(caller, None)


_SLOW_CALLS = _SlowCallLimiter()


def _caller_key() -> str:
    payload = CURRENT_TOKEN_PAYLOAD.get() or {}
    return str(payload.get("sub") or "anonymous")


class RecipeWrangler:
    """Singleton HTTP client for accessing the RecipeWrangler API with connection pooling."""

    _client: Optional[httpx.AsyncClient] = None

    @classmethod
    def get_client(
        cls,
        base_url: str = config.settings["RECIPEWRANGLER_URL"],
        timeout: float = 60.0,
        max_connections: int = 15,
        max_keepalive_connections: int = 7,
        verify: bool = True,
        http2: bool = True,
    ) -> "RecipeWrangler":
        """Get or create a singleton RecipeWrangler client instance."""
        if cls._client is None:
            cls._client = httpx.AsyncClient(
                base_url=base_url.rstrip("/"),
                timeout=timeout,
                verify=verify,
                http2=http2,
                limits=httpx.Limits(
                    max_connections=max_connections,
                    max_keepalive_connections=max_keepalive_connections,
                ),
            )
        return cls

    @staticmethod
    def identity_headers(token_payload: Optional[Dict[str, Any]]) -> Dict[str, str]:
        """Identity headers for a downstream RecipeWrangler call.

        RecipeWrangler performs no authentication of its own — this service
        has already verified the token, so it forwards the result. Without
        these headers every downstream caller is anonymous: writes record no
        creator, and `creator` plus withdrawn recipes stay hidden.

        Roles are taken from the same resolution this service uses for its own
        authorization (`auth._extract_roles`: realm_access.roles merged with
        resource_access[client].roles, lowercased), so the two cannot disagree
        about who an expert is.

        Only safe while RecipeWrangler is ClusterIP-only. If it is ever exposed
        through an ingress these become spoofable and must be replaced with
        token verification downstream.
        """
        if not token_payload:
            return {}
        from auth import _extract_roles

        headers: Dict[str, str] = {}
        sub = str(token_payload.get("sub") or "").strip()
        if sub:
            headers["X-User-Sub"] = sub
        username = str(token_payload.get("preferred_username") or "").strip()
        if username:
            headers["X-User-Name"] = username
        roles = _extract_roles(token_payload)
        if roles:
            headers["X-User-Roles"] = ",".join(roles)
        return headers

    @classmethod
    def _require_client(cls) -> httpx.AsyncClient:
        if cls._client is None:
            raise RuntimeError(
                "RecipeWrangler client not initialized. Call get_client() first."
            )
        return cls._client

    @classmethod
    def _forwarded_headers(cls, supplied: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Headers for every RecipeWrangler call, streamed or not.

        Forward who is asking. RecipeWrangler authenticates nobody; it trusts
        this service to have done so. The correlation id rides along so
        RecipeWrangler's log lines for this call carry the same id as ours.

        Identity is built here and only here, from the verified token: an
        identity header name in `supplied` is dropped, and the token's values
        always win (RW-2). With RECIPEWRANGLER_ASSERTION_SECRET set, the same
        identity also goes out signed in X-WiseFood-Identity (GW-7). The
        streamed search uses this too, so the two search routes cannot forward
        different callers.
        """
        import identity_assertion

        return {
            **identity_assertion.without_identity(supplied),
            **context.outbound_headers(),
            **cls.identity_headers(CURRENT_TOKEN_PAYLOAD.get()),
            **identity_assertion.header_for(
                "recipewrangler", "RECIPEWRANGLER_ASSERTION_SECRET"
            ),
        }

    @staticmethod
    def _transport_error(exc: httpx.HTTPError) -> APIException:
        """Our error for a call that never got an HTTP answer."""
        if isinstance(exc, httpx.TimeoutException):
            return APIException(
                status_code=504,
                detail="RecipeWrangler did not answer in time.",
                code="upstream/timeout",
                extra={"title": "UpstreamTimeout"},
            )
        # A refused or reset connection is "unavailable", not a 500.
        return ServiceUnavailableError(
            detail="RecipeWrangler is unavailable right now.", retry_after=5
        )

    @classmethod
    async def _request(cls, method: str, endpoint: str, *, slow: bool = False, **kwargs) -> httpx.Response:
        client = cls._require_client()
        forwarded = cls._forwarded_headers(kwargs.get('headers'))
        if forwarded:
            kwargs['headers'] = forwarded
        else:
            kwargs.pop('headers', None)

        try:
            if slow:
                async with _SLOW_CALLS.slot(_caller_key()):
                    response = await client.request(method, endpoint, **kwargs)
            else:
                response = await client.request(method, endpoint, **kwargs)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise cls._transport_error(exc) from exc
        _raise_for_upstream(response)
        return response

    @classmethod
    async def get(
        cls, endpoint: str, params: Optional[Dict[str, Any]] = None, **kwargs
    ):
        response = await cls._request("GET", endpoint, params=params, **kwargs)
        return response.json()

    @classmethod
    async def post(cls, endpoint: str, data: Any = None, json: Any = None, **kwargs):
        response = await cls._request("POST", endpoint, data=data, json=json, **kwargs)
        return response.json()

    @classmethod
    async def put(cls, endpoint: str, data: Any = None, json: Any = None, **kwargs):
        response = await cls._request("PUT", endpoint, data=data, json=json, **kwargs)
        return response.json()

    @classmethod
    async def patch(cls, endpoint: str, data: Any = None, json: Any = None, **kwargs):
        response = await cls._request("PATCH", endpoint, data=data, json=json, **kwargs)
        return response.json()

    @classmethod
    async def delete(cls, endpoint: str, **kwargs):
        response = await cls._request("DELETE", endpoint, **kwargs)
        return response.json() if response.text else {"status": "deleted"}

    @classmethod
    async def aclose(cls):
        if cls._client:
            await cls._client.aclose()
            cls._client = None

    # The transport already forwards the caller's identity headers, so
    # RecipeWrangler applies this person's roles without anything extra here.
    @classmethod
    async def start_source_import(cls, payload: dict):
        return await cls.post("/api/v1/ingest/source", json=payload)

    @classmethod
    async def source_import_runs(cls, limit: int = 20):
        return await cls.get("/api/v1/ingest/source/runs", params={"limit": limit})

    @classmethod
    async def source_import_run(cls, run_id: str):
        return await cls.get(f"/api/v1/ingest/source/runs/{_seg(run_id)}")

    @classmethod
    async def ingest_sources(cls):
        return await cls.get("/api/v1/ingest/sources")

    @classmethod
    async def status(cls):
        return await cls.get("/health")

    @classmethod
    async def get_recipe(
        cls,
        recipe_id: str,
        *,
        region: Optional[str] = None,
        slim: bool = False,
        include_disabled: bool = False,
    ):
        """Retrieve a recipe by id, optionally requesting a slim response."""
        params: Dict[str, Any] = {}
        if region is not None:
            params["region"] = region.strip().upper()
        if slim:
            params["slim"] = True
        if include_disabled:
            params["include_disabled"] = True
        return await cls.get(
            f"/api/v1/recipes/{_seg(recipe_id)}",
            params=params or None,
        )

    # Filter fields forwarded verbatim on both search paths.
    #
    # Listed once rather than spelled out per method: every one of these had to
    # be added in four places (schema, route, method signature, payload dict),
    # and the facet filters were silently dropped for exactly that reason —
    # a field absent from the payload dict reaches RecipeWrangler as "no
    # filter", so the request succeeds and quietly ignores what was asked.
    _FILTER_FIELDS = (
        "dish_types",
        "sources",
        "cuisines",
        "moods",
        "flavor_profiles",
        "food_groups",
        "require_diet_tags",
    )

    @classmethod
    def _search_payload(
        cls,
        question: str,
        exclude_allergens: list[str] = None,
        diet_tags: list[str] = None,
        preferred_ingredients: list[str] = None,
        region: str = None,
        include_disabled: bool = False,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
        exclude_ingredients: list[str] = None,
        **filters,
    ) -> Dict[str, Any]:
        """The body of a question search, for the plain and the streamed route alike."""
        payload = {
            "question": question,
            "exclude_allergens": exclude_allergens or [],
            "diet_tags": diet_tags or [],
            "preferred_ingredients": preferred_ingredients or [],
        }
        if exclude_ingredients:
            payload["exclude_ingredients"] = exclude_ingredients
        # Only sent when the caller asked for them, so an unpaged client keeps
        # getting RecipeWrangler's own defaults rather than ours.
        if limit is not None:
            payload["limit"] = limit
        if offset is not None:
            payload["offset"] = offset
        if region:
            payload["region"] = region
        if include_disabled:
            payload["include_disabled"] = True
        # Only non-empty filters go out. An empty list is not a constraint, and
        # omitting it keeps the request readable in the RecipeWrangler logs.
        payload.update(
            {name: filters[name] for name in cls._FILTER_FIELDS if filters.get(name)}
        )
        return payload

    @classmethod
    async def search_recipes(cls, question: str, **kwargs):
        """Search recipes from a question (and the caller's filters)."""
        return await cls.post(
            "/api/v1/recipes/search", json=cls._search_payload(question, **kwargs)
        )

    #: The streamed search's timeouts. `read` is the longest gap allowed
    #: between two chunks, not the length of the search: RecipeWrangler sends a
    #: keep-alive comment every 10 s and ends a search itself after 45 s.
    SEARCH_STREAM_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=10.0)
    SEARCH_STREAM_PATH = "/api/v1/recipes/search/stream"

    @classmethod
    async def search_recipes_stream(cls, question: str, **kwargs):
        """The same search as `search_recipes`, as RecipeWrangler's SSE bytes.

        An async generator, read like FoodScholar's QA stream: the caller pulls
        the first chunk before it answers, so everything that can go wrong
        before RecipeWrangler starts the stream is an ordinary error response:

        * 404 or 405 (a RecipeWrangler without the stream route) becomes a 404,
          on which the UI falls back to the plain search for the session;
        * any other 4xx keeps its status and RecipeWrangler's short text, a 5xx
          or 401 the generic one (`_raise_for_upstream`, as for every call);
        * no answer at all is a 504 or a 503, as for every call.

        The same body and the same identity headers as `search_recipes`, built
        by the same two helpers. While the stream is open it holds one of the
        slow-call slots, so a page of open searches cannot take every pooled
        connection to RecipeWrangler from the fast reads (GW-12).
        """
        client = cls._require_client()
        payload = cls._search_payload(question, **kwargs)
        headers = cls._forwarded_headers({"Accept": "text/event-stream"})
        try:
            async with _SLOW_CALLS.slot(
                _caller_key(),
                own_detail="You already have several recipe requests in progress. "
                           "Please wait for one to finish.",
                busy_detail="Recipe search is busy right now. Please try again in a moment.",
            ):
                async with client.stream(
                    "POST",
                    cls.SEARCH_STREAM_PATH,
                    json=payload,
                    headers=headers,
                    timeout=cls.SEARCH_STREAM_TIMEOUT,
                ) as response:
                    if response.status_code in (404, 405):
                        raise APIException(
                            status_code=404,
                            detail="Streamed recipe search is not available.",
                            code="recipewrangler/search_stream_unavailable",
                            extra={"title": "NotFound", "upstream_status": response.status_code},
                        )
                    if response.status_code >= 400:
                        await response.aread()
                        _raise_for_upstream(response)
                    async for chunk in response.aiter_bytes():
                        yield chunk
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            raise cls._transport_error(exc) from exc

    @classmethod
    async def param_search_recipes(
        cls,
        include_ingredients: list[str] = None,
        exclude_ingredients: list[str] = None,
        exclude_allergens: list[str] = None,
        diet_tags: list[str] = None,
        sources: list[str] = None,
        dish_types: list[str] = None,
        preferred_ingredients: list[str] = None,
        max_duration_minutes: Optional[int] = None,
        limit: int = 10,
        offset: int = 0,
        sort_by: str = "title_asc",
        include_facets: bool = False,
        include_disabled: bool = False,
        **filters,
    ):
        """Run deterministic parameter-based recipe search."""
        payload = {
            "include_ingredients": include_ingredients or [],
            "exclude_ingredients": exclude_ingredients or [],
            "exclude_allergens": exclude_allergens or [],
            "diet_tags": diet_tags or [],
            "preferred_ingredients": preferred_ingredients or [],
            "sources": sources or [],
            "dish_types": dish_types or [],
            "max_duration_minutes": max_duration_minutes,
            "limit": limit,
            "offset": offset,
            "sort_by": sort_by,
            "include_facets": include_facets,
            "include_disabled": include_disabled,
        }
        payload.update(
            {name: filters[name] for name in cls._FILTER_FIELDS if filters.get(name)}
        )
        return await cls.post("/api/v1/recipes/param_search", json=payload)

    @classmethod
    async def profile_recipe(
        cls,
        raw_recipe: str,
        region: Optional[str] = None,
        persist_trace: bool = False,
        parse_only: bool = False,
        annotate: bool = True,
        recipe_id: Optional[str] = None,
    ):
        """Run parsing + profiling pipeline on raw recipe text.

        ``annotate`` is forwarded explicitly rather than left to the upstream
        default: a flag missing from this payload reaches RecipeWrangler as
        "annotate", so a client that opted out would still pay for the call.
        """
        payload = {
            "raw_recipe": raw_recipe,
            "persist_trace": persist_trace,
            "parse_only": parse_only,
            "annotate": annotate,
        }
        if region is not None:
            payload["region"] = region
        if persist_trace and recipe_id:
            payload["recipe_id"] = recipe_id
        return await cls.post("/api/v1/recipes/profile", json=payload, slow=True)

    @classmethod
    async def scale_recipe(
        cls,
        measurements: list,
        from_serves: float,
        to_serves: float,
    ):
        """Rewrite measurements for a different serving count."""
        return await cls.post(
            "/api/v1/recipes/scale",
            json={
                "measurements": measurements,
                "from_serves": from_serves,
                "to_serves": to_serves,
            },
        )

    @classmethod
    async def recipe_details_batch(
        cls,
        recipe_ids: list[str],
        region: Optional[str] = None,
    ):
        """Batch-resolve recipe ids to slim cards with per-serving macros."""
        payload: dict = {"recipe_ids": recipe_ids}
        if region:
            payload["region"] = region
        return await cls.post("/api/v1/recipes/details", json=payload)

    @classmethod
    async def autocomplete_recipes(cls, q: str = "", limit: int = 8):
        """Autocomplete recipe titles from Elasticsearch."""
        return await cls.get(
            "/api/v1/recipes/autocomplete",
            params={"q": q, "limit": limit},
        )

    @classmethod
    async def count_recipes(cls):
        """Return the total number of recipes in the graph."""
        return await cls.get("/api/v1/recipes/count")

    # ------------------------------------------------------------------
    # Catalog (RecipeWrangler /api/v2/recipes)
    #
    # The v1 recipe routes read Neo4j, which has never held the annotation
    # facets — cuisine, mood, flavour, food group live only on the catalog
    # index. A client that needs them has no way to get there through the v1
    # surface, which is why the recipe page could not show a cuisine it had
    # already been classified with.
    #
    # These proxy RecipeWrangler's v2 catalog contract unchanged. They stay
    # under this service's own /api/v1 prefix: the version in our path is our
    # contract with the UI, not RecipeWrangler's with us.
    # ------------------------------------------------------------------

    @classmethod
    async def catalog_search(cls, payload: Dict[str, Any]):
        """Search the catalog index (q/fq/fl/sort/facets contract)."""
        return await cls.post("/api/v2/recipes/search", json=payload)

    @classmethod
    async def catalog_facets(cls):
        """List every field the catalog index can facet on."""
        return await cls.get("/api/v2/recipes/facets")

    @classmethod
    async def catalog_browse(
        cls,
        *,
        course_type: Optional[str] = None,
        cuisine: Optional[str] = None,
        source: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 24,
        offset: int = 0,
    ):
        """Browse the catalog by category."""
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if course_type:
            params["course_type"] = course_type
        if cuisine:
            params["cuisine"] = cuisine
        if source:
            params["source"] = source
        if q:
            params["q"] = q
        return await cls.get("/api/v2/recipes/browse", params=params)

    @classmethod
    async def catalog_vocabulary(cls):
        """The closed value sets the UI should offer instead of free text."""
        return await cls.get("/api/v2/recipes/vocabulary")

    @classmethod
    async def catalog_get_recipe(cls, recipe_id: str):
        """Fetch one recipe document from the catalog index."""
        return await cls.get(f"/api/v2/recipes/{_seg(recipe_id)}")

    @classmethod
    async def create_recipe(cls, payload: Dict[str, Any]):
        """Create a new structured recipe."""
        return await cls.post("/api/v1/recipes/", json=payload)

    @classmethod
    async def update_recipe(cls, recipe_id: str, payload: Dict[str, Any]):
        """Patch mutable recipe fields on an existing recipe."""
        return await cls.patch(f"/api/v1/recipes/{_seg(recipe_id)}", json=payload)

    @classmethod
    async def disable_recipe(cls, recipe_id: str, reason: Optional[str] = None):
        """Disable (soft-delete) a single recipe."""
        return await cls.post(
            f"/api/v1/recipes/{_seg(recipe_id)}/disable",
            json={"reason": reason},
        )

    @classmethod
    async def enable_recipe(cls, recipe_id: str):
        """Re-enable a previously disabled recipe."""
        return await cls.post(f"/api/v1/recipes/{_seg(recipe_id)}/enable", json={})

    @classmethod
    async def bulk_disable_recipes(cls, recipe_ids: list[str], reason: Optional[str] = None):
        """Bulk disable recipes by explicit IDs."""
        return await cls.post(
            "/api/v1/recipes/disable",
            json={"recipe_ids": recipe_ids, "reason": reason},
        )

    @classmethod
    async def bulk_enable_recipes(cls, recipe_ids: list[str]):
        """Bulk re-enable recipes by explicit IDs."""
        return await cls.post(
            "/api/v1/recipes/enable",
            json={"recipe_ids": recipe_ids},
        )

    @classmethod
    async def disable_recipes_by_query(cls, payload: Dict[str, Any]):
        """Bulk disable every recipe matching param_search filters."""
        return await cls.post(
            "/api/v1/recipes/disable-by-query",
            json=payload,
            timeout=300.0,  # by-query operations can touch large ID sets
        )

    @classmethod
    async def substitute_recipe_ingredient(
        cls,
        recipe_id: str,
        ingredient: str,
        region: str = "IE",
    ):
        """Substitute an ingredient and return the updated nutrition profile."""
        payload = {
            "ingredient": ingredient,
            "region": region,
        }
        return await cls.post(
            f"/api/v1/recipes/{_seg(recipe_id)}/substitute", json=payload, slow=True,
            timeout=MEMBER_CALL_TIMEOUT,
        )

    @classmethod
    async def adapt_suggestions(
        cls,
        recipe_id: str,
        region: str = "IE",
        mode: str = "nutrition",
        max_swaps: int = 1,
        use_llm: bool = False,
        goal_nutrients: list[str] = None,
    ):
        """Ranked ingredient-swap suggestions to improve Nutri-Score or CO2e."""
        payload = {
            "region": region,
            "mode": mode,
            "max_swaps": max_swaps,
            "use_llm": use_llm,
            "goal_nutrients": goal_nutrients or [],
        }
        return await cls.post(
            f"/api/v1/recipes/{_seg(recipe_id)}/adapt/suggestions",
            json=payload,
            timeout=MEMBER_CALL_TIMEOUT,  # candidate search + optional LLM judge can be slow
            slow=True,
        )

    @classmethod
    async def adapt_simulate(
        cls,
        recipe_id: str,
        region: str,
        original_ingredient: str,
        substitute_ingredient: str,
        weight_g: Optional[float] = None,
    ):
        """Simulate one specific ingredient swap and return nutrition deltas."""
        payload = {
            "region": region,
            "swap": {
                "original_ingredient": original_ingredient,
                "substitute_ingredient": substitute_ingredient,
                "weight_g": weight_g,
            },
        }
        return await cls.post(
            f"/api/v1/recipes/{_seg(recipe_id)}/adapt/simulate",
            json=payload,
            timeout=MEMBER_CALL_TIMEOUT,
            slow=True,
        )

    @classmethod
    async def get_adaptation(
        cls,
        recipe_id: str,
        mode: Optional[str],
        region: str,
        allergens: Optional[List[str]] = None,
        diet: Optional[str] = None,
        cost: str = "any",
        time: str = "any",
        goals: Optional[List[str]] = None,
    ):
        """One adaptation row, under the user's budget and time limits. `goals` (nutrition, sustainability
        and/or cost) replaces `mode`; the backend refuses both at once."""
        params: Dict[str, Any] = {"goals": list(goals)} if goals else {"mode": mode}
        params["region"] = region
        if allergens:
            params["allergens"] = list(allergens)  # httpx repeats list params
        if diet:
            params["diet"] = diet
        # "any" is the backend default: leaving it out keeps the request identical to the stored-answer one
        if cost and cost != "any":
            params["cost"] = cost
        if time and time != "any":
            params["time"] = time
        return await cls.get(
            f"/api/v1/recipes/{_seg(recipe_id)}/adaptations",
            params=params,
            timeout=MEMBER_CALL_TIMEOUT,  # a live nutrition run takes 18-60 s
            slow=True,
        )

    @classmethod
    async def adapt_analysed(cls, payload: Dict[str, Any]):
        """The adaptation of a member's own recipe from its /profile response; computed in the request, nothing saved."""
        return await cls.post("/api/v1/recipes/adapt", json=payload, timeout=MEMBER_CALL_TIMEOUT, slow=True)

    @classmethod
    async def simulation_options(cls, recipe_id: str, region: str):
        """/simulate start: the recipe's lines with flags and the baseline numbers."""
        # the first call after a backend restart loads the food data (30-60 s on a cold cache)
        return await cls.get(
            f"/api/v1/recipes/{_seg(recipe_id)}/simulate", params={"region": region},
            timeout=MEMBER_CALL_TIMEOUT, slow=True,
        )

    @classmethod
    async def simulation_foods(
        cls,
        recipe_id: str,
        region: str,
        position: int,
        q: str = "",
        limit: int = 30,
        allergens: Optional[List[str]] = None,
        diet: Optional[str] = None,
    ):
        """Foods that may replace the line at `position`, filtered by the words of `q`."""
        params: Dict[str, Any] = {"region": region, "position": position, "limit": limit}
        if q:
            params["q"] = q
        if allergens:
            params["allergens"] = list(allergens)
        if diet:
            params["diet"] = diet
        # Not a slow call: it runs as the member types and is a lookup once the
        # food data is loaded. The timeout covers the cold start.
        return await cls.get(
            f"/api/v1/recipes/{_seg(recipe_id)}/simulate/foods", params=params,
            timeout=MEMBER_CALL_TIMEOUT,
        )

    @classmethod
    async def simulate(cls, recipe_id: str, payload: Dict[str, Any]):
        """Before and after a member's own edits, with cost verdict and allergen or diet warnings."""
        return await cls.post(
            f"/api/v1/recipes/{_seg(recipe_id)}/simulate", json=payload,
            timeout=MEMBER_CALL_TIMEOUT, slow=True,
        )

    @classmethod
    async def simulated_recipe(cls, recipe_id: str, payload: Dict[str, Any]):
        """The recipe card after a member's edits; the steps may be rewritten by a hosted model."""
        return await cls.post(
            f"/api/v1/recipes/{_seg(recipe_id)}/simulate/recipe", json=payload,
            timeout=MEMBER_CALL_TIMEOUT, slow=True,
        )

RECIPEWRANGLER = RecipeWrangler.get_client()
