import uuid
from urllib.parse import quote

import httpx

import context
from typing import Any, Dict, Optional
from main import config
from backend.upstream import error_for
from exceptions import GatewayTimeoutError, ServiceUnavailableError
from api.v1.households import HOUSEHOLD
from api.v1.household_members import HOUSEHOLD_MEMBER
import logging

logger = logging.getLogger(__name__)


def _seg(value: Any) -> str:
    """One path segment for an upstream URL, percent-encoded.

    Every id a caller supplies goes through this before it is put into a
    path (GW-5): unquoted, `abc?include_disabled=true` became a query string
    on the upstream call and `..` walked up the upstream's routes.
    """
    return quote(str(value), safe="")


#: The header the Source Integrator's caller token travels in.
#:
#: Only the integrator sends it, and only because its agent reads and writes
#: the catalog on the caller's behalf: the catalog then applies *their* roles
#: rather than a service account's, so the assistant cannot do what the person
#: driving it may not. Every other FoodScholar surface identifies the caller by
#: subject in the body and needs no credential of theirs.
DELEGATED_TOKEN_HEADER = "X-WiseFood-Delegated-Token"


def _delegated(token: Optional[str]) -> Optional[Dict[str, str]]:
    return {DELEGATED_TOKEN_HEADER: token} if token else None


class FoodScholar:
    """Singleton HTTP client for accessing the FoodScholar API with connection pooling."""

    _client: Optional[httpx.AsyncClient] = None

    @classmethod
    def get_client(
        cls,
        base_url: str = config.settings["FOODSCHOLAR_URL"],
        timeout: float = 15.0,
        max_connections: int = 15,
        max_keepalive_connections: int = 7,
        verify: bool = True,
        http2: bool = True,
    ) -> "FoodScholar":
        """Get or create a singleton FoodScholar client instance."""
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

    @classmethod
    def _require_client(cls) -> httpx.AsyncClient:
        if cls._client is None:
            raise RuntimeError(
                "FoodScholar client not initialized. Call get_client() first."
            )
        return cls._client

    @classmethod
    def _headers(
        cls,
        supplied: Optional[Dict[str, str]] = None,
        assert_as: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, str]:
        """Headers for a downstream call: the correlation id, plus the caller's.

        FoodScholar receives identity in the request body (`user_id`,
        `member_id`). With FOODSCHOLAR_ASSERTION_SECRET set, the same identity
        also goes out signed in X-WiseFood-Identity (GW-7), so FoodScholar can
        check the body against it. No identity header name is ever taken from
        `supplied` (RW-2).
        """
        import identity_assertion

        if assert_as is not None:
            # The gateway acting for a named subject with no token in flight
            # (account erasure, the guest reaper).
            asserted = identity_assertion.header_for_subject(
                "foodscholar", "FOODSCHOLAR_ASSERTION_SECRET", **assert_as
            )
        else:
            asserted = identity_assertion.header_for("foodscholar", "FOODSCHOLAR_ASSERTION_SECRET")
        return {
            **context.outbound_headers(),
            **identity_assertion.without_identity(supplied),
            **asserted,
        }

    @classmethod
    async def _request(cls, method: str, endpoint: str, **kwargs) -> httpx.Response:
        """The single place every non-streaming FoodScholar call goes through.

        Previously each verb duplicated the client check and the raise; a header
        added to four methods is a header missing from the fifth one somebody
        adds later.
        """
        client = cls._require_client()
        kwargs["headers"] = cls._headers(
            kwargs.pop("headers", None), assert_as=kwargs.pop("assert_as", None)
        )
        try:
            response = await client.request(method, endpoint, **kwargs)
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(detail="FoodScholar did not answer in time.") from exc
        except httpx.RequestError as exc:
            raise ServiceUnavailableError(detail="FoodScholar is unavailable right now.") from exc
        # FoodScholar's 404/409/422 used to surface as a 500 (GW-12).
        if response.status_code >= 400:
            raise error_for("foodscholar", response, label="FoodScholar")
        return response

    @classmethod
    async def _raise_for_stream(cls, response: httpx.Response) -> None:
        if response.status_code >= 400:
            await response.aread()
            raise error_for("foodscholar", response, label="FoodScholar")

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
    async def delete(cls, endpoint: str, **kwargs):
        response = await cls._request("DELETE", endpoint, **kwargs)
        return response.json() if response.text else {"status": "deleted"}

    @classmethod
    async def aclose(cls):
        if cls._client:
            await cls._client.aclose()
            cls._client = None

    @classmethod
    async def status(cls):
        return await cls.get("/")

    @classmethod
    async def erase_user(cls, user_id: str, member_id: Optional[str] = None):
        """Erase FoodScholar's data for an account: questions, feedback,
        chat sessions and thread memory (FoodScholar's DELETE
        /privacy/users/{sub}). Signed as that user, for that member.

        None when FoodScholar does not have the route yet (404): an older
        FoodScholar keeps nothing this could erase beyond its own TTLs.
        """
        from backend.upstream import UpstreamHTTPError

        params = {"member_id": member_id} if member_id else None
        try:
            return await cls.delete(
                f"/api/v1/privacy/users/{_seg(user_id)}",
                params=params,
                assert_as={"sub": user_id, "roles": [], "member": member_id},
            )
        except UpstreamHTTPError as exc:
            if exc.status_code == 404:
                return None
            raise

    @classmethod
    async def get_user_sessions(cls, user_id: str):
        return await cls.get(f"/api/v1/sessions/users/{_seg(user_id)}")

    @classmethod
    async def get_session_history(cls, user_id: str, session_id: str):
        return await cls.get(
            f"/api/v1/sessions/{_seg(session_id)}/history",
            params={"user_id": user_id},
        )

    @classmethod
    async def create_session(cls, user: dict, member_id: Optional[str] = None):

        context = "Name: " + user.get("name", "Anonymous")
        if member_id:
            # Member/profile live on HOUSEHOLD_MEMBER — calling them on
            # HOUSEHOLD raised AttributeError and 500'd every session-create
            # that carried a member_id (fixed in M1).
            household = await HOUSEHOLD.get_by_owner(user["sub"])
            member = await HOUSEHOLD_MEMBER.get(member_id)
            member_profile = await HOUSEHOLD_MEMBER.get_member_profile(member_id)
            if member_profile:
                context += f"Name: {member.get('name', 'Unknown member')}"
                context += f", Region (ISO-3166-1 alpha-2): {household.get('region', 'Unknown region')}"
                context += f", Age: {member.get('age_group', 'Unknown age group')}"
                context += f", Gender: {member_profile.get('nutritional_preferences', {}).get('gender', 'Unknown gender')}"
                context += f" with profile: dietary groups: {', '.join(member_profile.get('dietary_groups', []))}"
                dietary_preferences = member_profile.get('nutritional_preferences', {}).get('dietary_preferences', {})
                preferences_text = []
                for category, items in dietary_preferences.items():
                    preferences_text.append(f"{category}: " + ", ".join([f"{item} ({preference})" for item, preference in items.items()]))
                context += f" with nutritional preferences: {member_profile.get('nutritional_preferences', {}).get('notes', '')}. Dietary preferences: " + "; ".join(preferences_text)

        # Not the text itself: it carries the member's diet, allergies and
        # preferences, and DEBUG is one environment variable away (GW-16).
        logger.debug("foodscholar.session_context", extra={"chars": len(context)})
        spec = {
            "session_id": str(uuid.uuid4()),
            "user_context": str(context),
            "user_id": user["sub"],
            "max_history": 20,
        }
        return await FOODSCHOLAR.post("/api/v1/sessions/start", json=spec)

    @classmethod
    async def chat_message(cls, session_id: str, user: dict, message: str):
        spec = {
            "session_id": session_id,
            "user_id": user["sub"],
            "message": message,
        }
        return await FOODSCHOLAR.post("/api/v1/sessions/chat", json=spec)


    @classmethod
    async def get_search_summary(cls, query: str, results: list, language: str, user_id: str, expertise_level: str):
        spec = {
            "results": results,
            "query": query
        }
        return await FOODSCHOLAR.post("/api/v1/search/summarize", json=spec)

    @classmethod
    async def enrich_article(cls, urn: str, title: str, abstract: str, authors: Optional[str] = None):
        spec = {
            "urn": urn,
            "title": title,
            "abstract": abstract,
            "authors": authors,
        }
        return await FOODSCHOLAR.post("/api/v1/enrich/article", json=spec)

    @classmethod
    async def ask_question(cls, payload: dict):
        return await FOODSCHOLAR.post("/api/v1/qa/ask", json=payload)

    @classmethod
    async def ask_question_stream(cls, payload: dict):
        """Proxy FoodScholar's streaming QA endpoint as raw SSE bytes.

        An async generator over the upstream ``text/event-stream`` body,
        yielded chunk-for-chunk with no buffering or reframing — the agentic
        pipeline's stage/step/answer_delta events pass through untouched.

        The pooled client's 15 s default timeout would kill a stream mid-
        answer, so reads get a generous window; the upstream sends keep-alive
        comments every 15 s, which keeps the read timer fed even during long
        LLM calls.
        """
        client = cls._require_client()
        timeout = httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=10.0)
        try:
            async with client.stream(
                "POST",
                "/api/v1/qa/ask/stream",
                json=payload,
                timeout=timeout,
                headers=cls._headers()
            ) as response:
                await cls._raise_for_stream(response)
                async for chunk in response.aiter_bytes():
                    yield chunk
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(detail="FoodScholar did not answer in time.") from exc
        except httpx.RequestError as exc:
            raise ServiceUnavailableError(detail="FoodScholar is unavailable right now.") from exc

    # ------------------------------------------------------------ review --
    @classmethod
    async def list_qa_requests(cls, params: dict):
        """Questions that were asked. Gateway-side this is admin/expert only."""
        return await cls.get("/api/v1/qa/requests", params=params)

    @classmethod
    async def get_qa_request(cls, request_id: str):
        return await cls.get(f"/api/v1/qa/requests/{quote(str(request_id), safe='')}")

    @classmethod
    async def list_qa_feedback(cls, params: dict):
        return await cls.get("/api/v1/qa/feedback/list", params=params)

    @classmethod
    async def submit_qa_feedback(cls, payload: dict):
        return await FOODSCHOLAR.post("/api/v1/qa/feedback", json=payload)

    @classmethod
    async def submit_memory_decision(cls, payload: dict):
        """Accept/decline a memory nudge surfaced by a QA answer."""
        return await FOODSCHOLAR.post("/api/v1/qa/memory", json=payload)

    @classmethod
    async def list_qa_models(cls):
        return await FOODSCHOLAR.get("/api/v1/qa/models")

    @classmethod
    async def get_suggested_questions(cls):
        return await FOODSCHOLAR.get("/api/v1/qa/questions")

    @classmethod
    async def get_tips(
        cls, member_id: Optional[str] = None, language: Optional[str] = None
    ):
        # member_id personalizes tips against the member's accumulated
        # profile (FoodScholar falls back to generic content without it).
        # language decides what the generated text is written in, and is part
        # of FoodScholar's cache key, so it must be sent rather than assumed.
        params: dict = {}
        if member_id:
            params["member_id"] = member_id
        if language:
            params["language"] = language
        return await FOODSCHOLAR.get("/api/v1/qa/tips", params=params or None)

    @classmethod
    async def get_quiz(
        cls,
        member_id: Optional[str] = None,
        language: Optional[str] = None,
        count: Optional[int] = None,
    ):
        # Today's quiz for FoodScholar Learn: multiple-choice questions written
        # from FoodScholar's own sources, each with the passage it rests on.
        # Generated and cached per day like the tips, so the same rules apply:
        # language is part of the cache key and must be sent.
        params: dict = {}
        if member_id:
            params["member_id"] = member_id
        if language:
            params["language"] = language
        if count:
            params["count"] = count
        return await FOODSCHOLAR.get("/api/v1/qa/quiz", params=params or None)

    @classmethod
    async def enqueue_article_enrichment(cls, urn: str, payload: dict):
        """Queue selective enrichment for a single catalog article."""
        return await cls.post(f"/api/v1/enrich/articles/{_seg(urn)}", json=payload)

    @classmethod
    async def enqueue_articles_enrichment(cls, payload: dict):
        """Queue selective enrichment for several catalog articles."""
        return await cls.post("/api/v1/enrich/articles", json=payload)

    @classmethod
    async def get_article_enrichment_status(cls, urn: str):
        return await cls.get(f"/api/v1/enrich/articles/{_seg(urn)}")

    @classmethod
    async def get_article_enrichment_statuses(cls, urns: list[str]):
        # FoodScholar expects the parameter repeated once per URN.
        return await cls.get("/api/v1/enrich/jobs", params={"urns": urns})

    @classmethod
    async def reset_article_enrichment(cls, urn: str):
        return await cls.delete(f"/api/v1/enrich/articles/{_seg(urn)}")

    @classmethod
    async def get_enrichment_overview(cls):
        return await cls.get("/api/v1/enrich/overview")

    # ---------------------------------------------------------------------
    # Source Integrator
    #
    # FoodScholar takes the caller's subject in the body, as every other
    # surface here does — it authenticates nobody and trusts this gateway to
    # say who is calling. The routes above are role-gated at this end, which
    # is what makes that trust sound.
    # ---------------------------------------------------------------------

    @classmethod
    async def integrator_create_session(cls, payload: dict):
        return await cls.post("/api/v1/integrator/sessions", json=payload)

    @classmethod
    async def integrator_list_sessions(cls, user_sub: str, limit: int = 50):
        return await cls.get("/api/v1/integrator/sessions",
                             params={"user_sub": user_sub, "limit": limit})

    @classmethod
    async def integrator_history(cls, session_id: str, user_sub: str):
        return await cls.get(f"/api/v1/integrator/sessions/{_seg(session_id)}/history",
                             params={"user_sub": user_sub})

    @classmethod
    async def integrator_chat(cls, session_id: str, payload: dict,
                              delegated_token: Optional[str] = None):
        return await cls.post(f"/api/v1/integrator/sessions/{_seg(session_id)}/chat",
                              headers=_delegated(delegated_token),
                              json=payload)

    @classmethod
    async def integrator_list_proposals(cls, params: dict):
        return await cls.get("/api/v1/integrator/proposals", params=params)

    @classmethod
    async def integrator_get_proposal(cls, proposal_id: str):
        return await cls.get(f"/api/v1/integrator/proposals/{_seg(proposal_id)}")

    @classmethod
    async def integrator_create_proposal(cls, payload: dict):
        return await cls.post("/api/v1/integrator/proposals", json=payload)

    @classmethod
    async def integrator_approve(cls, proposal_id: str, payload: dict):
        return await cls.post(
            f"/api/v1/integrator/proposals/{_seg(proposal_id)}/approve", json=payload)

    @classmethod
    async def integrator_reject(cls, proposal_id: str, payload: dict):
        return await cls.post(
            f"/api/v1/integrator/proposals/{_seg(proposal_id)}/reject", json=payload)

    @classmethod
    async def integrator_rerank(cls, payload: dict):
        return await cls.post("/api/v1/integrator/proposals/rerank", json=payload)

    @classmethod
    async def integrator_backlog(cls, params: dict):
        return await cls.get("/api/v1/integrator/backlog", params=params)

    @classmethod
    async def integrator_audit(cls, params: dict):
        return await cls.get("/api/v1/integrator/audit", params=params)

    @classmethod
    async def integrator_integrate(cls, proposal_id: str, payload: dict,
                                   delegated_token: Optional[str] = None):
        return await cls.post(
            f"/api/v1/integrator/proposals/{_seg(proposal_id)}/integrate", json=payload,
            headers=_delegated(delegated_token))

    @classmethod
    async def integrator_chat_stream(cls, session_id: str, payload: dict,
                                     delegated_token: str | None = None):
        """Proxy the integrator's streamed turn as raw SSE bytes.

        Chunk-for-chunk with no reframing, exactly as the QA stream is
        proxied. The read timeout is generous because a turn can spend a
        minute inside one web search; the upstream's keep-alive comments are
        what stop that looking like a dead connection.
        """
        client = cls._require_client()
        timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
        headers = {**cls._headers(), **(_delegated(delegated_token) or {})}
        try:
            async with client.stream(
                "POST",
                f"/api/v1/integrator/sessions/{_seg(session_id)}/chat/stream",
                json=payload,
                timeout=timeout,
                headers=headers,
            ) as response:
                await cls._raise_for_stream(response)
                async for chunk in response.aiter_bytes():
                    yield chunk
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(detail="FoodScholar did not answer in time.") from exc
        except httpx.RequestError as exc:
            raise ServiceUnavailableError(detail="FoodScholar is unavailable right now.") from exc

    @classmethod
    async def integrator_run(cls, run_id: str):
        return await cls.get(f"/api/v1/integrator/runs/{_seg(run_id)}")

    @classmethod
    async def integrator_runs(cls, params: dict):
        return await cls.get("/api/v1/integrator/runs", params=params)

    @classmethod
    async def enqueue_enrichment_batch(cls, payload: dict):
        return await cls.post("/api/v1/enrich/batches", json=payload)

    @classmethod
    async def list_enrichment_batches(cls):
        return await cls.get("/api/v1/enrich/batches")

    @classmethod
    async def get_enrichment_batch(cls, batch_id: str):
        return await cls.get(f"/api/v1/enrich/batches/{_seg(batch_id)}")

    @classmethod
    async def get_enrichment_worker_status(cls):
        return await cls.get("/api/v1/enrich/worker")

    @classmethod
    async def set_enrichment_sweeper_paused(cls, paused: bool):
        return await cls.post("/api/v1/enrich/worker/pause", json={"paused": paused})

    @classmethod
    async def restart_enrichment_workers(cls, payload: dict):
        return await cls.post("/api/v1/enrich/worker/restart", json=payload)

    @classmethod
    async def get_guideline_storage(cls, artifact_uuid: str):
        return await cls.get(f"/api/v1/guidelines/storage/{_seg(artifact_uuid)}")

    @classmethod
    async def enqueue_guideline_extraction(cls, artifact_uuid: str, payload: dict | None = None):
        # The payload carries guide_id and the document-profiling options; an
        # empty body means the run has no idea which guide it is reading, and
        # every rule it extracts loses its population context.
        return await cls.post(
            f"/api/v1/guidelines/extract/{_seg(artifact_uuid)}", json=payload or {}
        )

    @classmethod
    async def get_guideline_worker_status(cls):
        return await cls.get("/api/v1/guidelines/worker/status")

    @classmethod
    async def get_guideline_extraction_status(cls, artifact_uuid: str):
        return await cls.get(f"/api/v1/guidelines/extract/{_seg(artifact_uuid)}")

    @classmethod
    async def import_guidelines(cls, artifact_uuid: str, payload: dict):
        return await cls.post(f"/api/v1/guidelines/import/{_seg(artifact_uuid)}", json=payload)

    # ------------------------------------------------------------------ #
    # Guide Excel export (console)
    # ------------------------------------------------------------------ #
    @classmethod
    async def enqueue_guide_export(cls, guide_urn: str, payload: dict | None = None):
        return await cls.post(
            f"/api/v1/guidelines/export/{quote(guide_urn, safe=':')}", json=payload or {}
        )

    @classmethod
    async def get_guide_export_status(cls, guide_urn: str):
        return await cls.get(f"/api/v1/guidelines/export/{quote(guide_urn, safe=':')}")

    @classmethod
    async def download_guide_export(cls, guide_urn: str) -> httpx.Response:
        """The finished workbook as the raw upstream response.

        Bytes and headers, not JSON: `get()` would try to parse an .xlsx. A
        large guide's workbook is a few megabytes, so the read gets more than
        the pooled client's 15 s default.
        """
        return await cls._request(
            "GET",
            f"/api/v1/guidelines/export/{quote(guide_urn, safe=':')}/download",
            timeout=60.0,
        )

    # ------------------------------------------------------------------ #
    # Guideline facet enrichment (post-extraction)
    # ------------------------------------------------------------------ #

    @classmethod
    async def preview_guideline_enrichment(cls, payload: dict):
        return await cls.post("/api/v1/guidelines/enrichment/preview", json=payload)

    @classmethod
    async def enqueue_guideline_enrichment(cls, payload: dict):
        return await cls.post("/api/v1/guidelines/enrichment/enqueue", json=payload)

    @classmethod
    async def get_guideline_enrichment_status(cls):
        return await cls.get("/api/v1/guidelines/enrichment/status")

    @classmethod
    async def get_guideline_enrichment_worker_status(cls):
        return await cls.get("/api/v1/guidelines/enrichment/worker/status")

    # ------------------------------------------------------------------ #
    # Guideline corpus state and activation
    # ------------------------------------------------------------------ #

    @classmethod
    async def audit_guideline_corpus(cls):
        return await cls.get("/api/v1/guidelines/corpus/audit")

    @classmethod
    async def get_guideline_activation_plan(cls, require_verified: bool = True):
        return await cls.get(
            "/api/v1/guidelines/corpus/activation-plan",
            params={"require_verified": require_verified},
        )

    @classmethod
    async def backfill_guide_page_summaries(
        cls, guide_urn: str, *, dry_run: bool = True
    ):
        """Write extraction page summaries onto a guide's existing rules."""
        return await cls.post(
            f"/api/v1/guidelines/corpus/page-summaries/backfill/{_seg(guide_urn)}",
            params={"dry_run": dry_run},
        )

    @classmethod
    async def activate_guide_guidelines(
        cls,
        guide_urn: str,
        *,
        require_verified: bool = True,
        dry_run: bool = True,
    ):
        return await cls.post(
            f"/api/v1/guidelines/corpus/activate/{_seg(guide_urn)}",
            params={"require_verified": require_verified, "dry_run": dry_run},
        )

    # ------------------------------------------------------------------ #
    # Knowledge graph browsing
    #
    # Read-only, and every route is a pass-through. FoodScholar's graph routes
    # answer in its own {help, success, result} envelope (its QA routes do
    # not), and this gateway's render() adds ours, so forwarding the body
    # verbatim nests one envelope in another. The browser strips exactly one
    # and then reads `built`, `items` and `node_id` off the wrong object: the
    # hierarchy page saw no `built` flag and reported the graph as not built.
    # `_unwrapped` takes FoodScholar's envelope off so every proxied route
    # looks the same from outside. The filter vocabulary
    # (kind, facet, status, under, depth_max, min_chunks, discovered_by,
    # evidence_quality, has_card, q, limit, cursor) lives upstream and is
    # forwarded verbatim rather than re-declared here: FoodScholar validates
    # it and owns the contract, and a gateway that restates ten query
    # parameters is a gateway that silently drops the eleventh one somebody
    # adds. Paths stay closed — nothing here interpolates a caller-supplied
    # segment except the ids, which are quoted.
    # ------------------------------------------------------------------ #

    @staticmethod
    def _unwrapped(payload: Any) -> Any:
        """FoodScholar's result, out of its envelope; anything else untouched."""
        if (
            isinstance(payload, dict)
            and {"help", "success", "result"} <= payload.keys()
        ):
            return payload["result"]
        return payload

    @classmethod
    async def graph_summary(cls):
        return cls._unwrapped(await cls.get("/api/v1/graph/summary"))

    @classmethod
    async def graph_facets(cls):
        return cls._unwrapped(await cls.get("/api/v1/graph/facets"))

    @classmethod
    async def graph_facet_roots(cls, facet: str, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get(
            f"/api/v1/graph/facets/{quote(str(facet), safe='')}/roots", params=params
        ))

    @classmethod
    async def graph_node(cls, node_id: str):
        return cls._unwrapped(await cls.get(f"/api/v1/graph/nodes/{quote(str(node_id), safe='')}"))

    @classmethod
    async def graph_node_children(cls, node_id: str, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get(
            f"/api/v1/graph/nodes/{quote(str(node_id), safe='')}/children", params=params
        ))

    @classmethod
    async def graph_node_themes(cls, node_id: str, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get(
            f"/api/v1/graph/nodes/{quote(str(node_id), safe='')}/themes", params=params
        ))

    @classmethod
    async def graph_node_breadcrumb(cls, node_id: str):
        return cls._unwrapped(await cls.get(
            f"/api/v1/graph/nodes/{quote(str(node_id), safe='')}/breadcrumb"
        ))

    @classmethod
    async def graph_node_chunks(cls, node_id: str, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get(
            f"/api/v1/graph/nodes/{quote(str(node_id), safe='')}/chunks", params=params
        ))

    @classmethod
    async def graph_card(cls, target_id: str):
        return cls._unwrapped(await cls.get(f"/api/v1/graph/cards/{quote(str(target_id), safe='')}"))

    @classmethod
    async def graph_search(cls, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get("/api/v1/graph/search", params=params))

    @classmethod
    async def graph_suggest(cls, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get("/api/v1/graph/suggest", params=params))

    @classmethod
    async def graph_filters(cls, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get("/api/v1/graph/filters", params=params))

    @classmethod
    async def graph_entities(cls, params: Optional[Dict[str, Any]] = None):
        return cls._unwrapped(await cls.get("/api/v1/graph/entities", params=params))

    @classmethod
    async def graph_entity(cls, ontology_id: str):
        return cls._unwrapped(await cls.get(
            f"/api/v1/graph/entities/{quote(str(ontology_id), safe='')}"
        ))

    @classmethod
    async def graph_entity_chunks(
        cls, ontology_id: str, params: Optional[Dict[str, Any]] = None
    ):
        return cls._unwrapped(await cls.get(
            f"/api/v1/graph/entities/{quote(str(ontology_id), safe='')}/chunks",
            params=params,
        ))

    @classmethod
    async def graph_reindex(cls, params: Optional[Dict[str, Any]] = None):
        """Rebuild the browse index. Slow by nature — it reads the whole graph.

        The pooled client's 15 s timeout is nowhere near enough, so this call
        gets its own. Upstream holds a lock, so a second caller gets a conflict
        rather than a second pass over Neo4j.
        """
        response = await cls._request(
            "POST",
            "/api/v1/graph/reindex",
            params=params,
            timeout=httpx.Timeout(connect=10.0, read=1800.0, write=30.0, pool=10.0),
        )
        return cls._unwrapped(response.json())

    @classmethod
    async def graph_stream(cls, path: str, params: Optional[Dict[str, Any]] = None):
        """Proxy a graph SSE stream as raw bytes, chunk for chunk.

        `path` is chosen by the router from a fixed set, never by a caller.

        The read timeout is generous for the same reason the QA stream's is: a
        wide slice of the graph is many Elasticsearch pages, and the upstream's
        keep-alive comments are what stop a quiet stretch looking like a dead
        connection. Nothing is reframed — `meta`, `nodes`, `edges`, `progress`
        and the terminal `done`/`error` reach the browser exactly as sent, seq
        numbers intact, which is what lets a client detect a gap.
        """
        client = cls._require_client()
        timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
        try:
            async with client.stream(
                "GET",
                path,
                params=params,
                timeout=timeout,
                headers=cls._headers({"Accept": "text/event-stream"}),
            ) as response:
                await cls._raise_for_stream(response)
                async for chunk in response.aiter_bytes():
                    yield chunk
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(detail="FoodScholar did not answer in time.") from exc
        except httpx.RequestError as exc:
            raise ServiceUnavailableError(detail="FoodScholar is unavailable right now.") from exc



FOODSCHOLAR = FoodScholar.get_client()
