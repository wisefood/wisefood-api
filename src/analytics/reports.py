"""Reading the activity record back.

The write path is deliberately dumb — snapshot, queue, insert — so everything
that needs a join, a count or a window lives here instead.

The first report is the one a user can trigger themselves: the page footer shows
them a session id, and quoting it to support has to lead somewhere. That is what
:func:`session_summary` is for. Reading it stays admin- and expert-only; what the
user gets is the id, not the data behind it.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import Numeric, and_, func, select
from sqlalchemy.dialects.postgresql import JSONB

from analytics.recorder import label_allowed

logger = logging.getLogger(__name__)


def _report_session():
    """A database session for a console report.

    From the report pool (`analytics.db.report_session_factory`): small, its
    own, and with a statement timeout on every connection, so a slow report
    over a year of data is cancelled rather than holding connections and CPU
    the rest of the gateway needs. Retention, which deletes in bulk from the
    CronJob, keeps the shared pool.
    """
    from analytics.db import report_session_factory

    return report_session_factory()()


#: The deepest a list may be paged with `offset`. Past this, narrow the
#: period: an offset scan re-reads every skipped row on every page.
MAX_OFFSET = 10_000

#: How far before a window a FoodChat conversation's earlier turns are looked
#: for, so a conversation still going on is not shown cut in half — without
#: re-aggregating every chat event ever recorded on every page of the list.
CONVERSATION_LOOKBACK = timedelta(days=30)

MAX_TIMELINE = 500

#: What separates a click's area from the rest of its key — the browser writes
#: `foodchat.plan › div.px-3>span` for a click inside a named part of a page.
AREA_SEPARATOR = " › "


def _area_of(key: Optional[str]) -> Optional[str]:
    """The named part of the page a click was in, or None for an unmarked one."""
    if key and AREA_SEPARATOR in key:
        return key.split(AREA_SEPARATOR, 1)[0] or None
    return None


#: Rating values that count as a complaint. Spelled once: the same list was
#: written out at five call sites, so adding a scale meant remembering all five.
_NEGATIVE_VALUES = ("down", "not_helpful", "bad", "awful")

#: Search surfaces that are not somebody looking for something. `qa` is the
#: retrieval behind a FoodScholar question, `tools` is FoodChat looking up
#: recipes on a member's behalf, and `autocomplete` is one row per keystroke.
#: Counted as searches, they turned one question into a search, one chat turn
#: into three, and one typed word into eight.
_NOT_PERSON_SEARCHES = ("qa", "tools", "autocomplete")

#: The product events a session's journey is read from. Bounded by type
#: rather than read whole, because `http.request` is most of any session and
#: tells this view nothing the timeline does not.
_JOURNEY_EVENTS = (
    "chat.turn",
    "chat.plan_generated",
    "chat.plan_saved",
    "qa.ask",
    "qa.answered",
    "qa.citation_opened",
    "recipe.view",
    "recipe.result_click",
    "recipe.compare",
    "favorite.add",
    "favorite.remove",
)

#: Steps a journey keeps per conversation before saying how many it left out.
MAX_JOURNEY_STEPS = 200

#: Events a session's story reads. Failed requests and product events only,
#: so even a long visit is a few hundred; the story itself keeps fewer.
STORY_EVENT_LIMIT = 1500


def _collapse(sequence: List[Optional[str]]) -> List[Dict[str, Any]]:
    """A run of the same step as one step with a count.

    "refine, refine, refine" is one thing somebody did three times, and
    spelled out it pushes the step after it — the one that says whether the
    refining worked — off the end of a row.
    """
    out: List[Dict[str, Any]] = []
    for step in sequence:
        name = step or "unknown"
        if out and out[-1]["step"] == name:
            out[-1]["repeats"] += 1
        else:
            out.append({"step": name, "repeats": 1})
    return out


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _build_journey(
    events: List[Dict[str, Any]],
    searches: List[Dict[str, Any]],
    llm_by_request: Dict[str, Dict[str, Any]],
    feedback: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """What one session did in each product, as steps rather than rows.

    The timeline answers "what requests were made". This answers the question
    somebody reading a session actually has: what did they try to do, and did
    it work. A FoodChat conversation becomes its turns in order, each with the
    intent it was routed to, whether it failed, the plan it produced and the
    lookups and model calls it took. A FoodScholar visit becomes its questions
    with their answers' provenance and rating. Recipe search becomes counts
    of searching, opening and keeping.

    No text a member typed into chat appears here: FoodChat never reports it.
    A question's words appear only where the gateway kept them — for people
    who agreed, while capture of typed text is on — exactly as on the search
    list.

    Pure, so the shaping can be tested without a database.
    """
    turns_by_request: Dict[str, Dict[str, Any]] = {}
    conversation_by_request: Dict[str, Dict[str, Any]] = {}
    conversations: Dict[str, Dict[str, Any]] = {}

    def conversation(conversation_id: str, at: Optional[datetime]) -> Dict[str, Any]:
        found = conversations.get(conversation_id)
        if found is None:
            found = conversations[conversation_id] = {
                "conversation_id": conversation_id,
                "started_at": at,
                "ended_at": at,
                "turns": 0,
                "failed_turns": 0,
                "busy_turns": 0,
                "plans_generated": 0,
                "plans_refined": 0,
                "plans_saved": 0,
                "lookups": 0,
                "llm_calls": 0,
                "cost_usd": 0.0,
                "steps": [],
                "_intents": [],
            }
        if at is not None:
            if found["started_at"] is None or at < found["started_at"]:
                found["started_at"] = at
            if found["ended_at"] is None or at > found["ended_at"]:
                found["ended_at"] = at
        return found

    # Turns first, so a plan or a lookup reported during a turn — which
    # arrives *before* the turn's own row, because the turn reports when it
    # finishes — can be hung on the turn that produced it.
    for event in events:
        if event["event_type"] != "chat.turn":
            continue
        props = event.get("props") or {}
        conv = conversation(str(props.get("session_id") or "unknown"), event.get("occurred_at"))
        outcome = props.get("outcome") or "ok"
        model = llm_by_request.get(event.get("request_id") or "", {})
        step = {
            "kind": "turn",
            "occurred_at": _iso(event.get("occurred_at")),
            "intent": props.get("intent"),
            "outcome": outcome,
            "opening_turn": bool(props.get("opening_turn")),
            "latency_ms": props.get("latency_ms"),
            "llm_calls": int(model.get("calls") or 0),
            "cost_usd": model.get("cost_usd"),
            "plan": None,
            "lookups": [],
        }
        conv["turns"] += 1
        conv["failed_turns"] += 1 if outcome == "error" else 0
        conv["busy_turns"] += 1 if outcome == "busy" else 0
        conv["llm_calls"] += step["llm_calls"]
        conv["cost_usd"] += float(model.get("cost_usd") or 0)
        conv["steps"].append(step)
        # A refused or failed turn routed nowhere; it is still a step the
        # person took, and the one most worth seeing in a path.
        conv["_intents"].append(
            props.get("intent") if outcome == "ok" else outcome
        )
        if event.get("request_id"):
            turns_by_request[event["request_id"]] = step
            conversation_by_request[event["request_id"]] = conv

    for event in events:
        kind = event["event_type"]
        if kind not in ("chat.plan_generated", "chat.plan_saved"):
            continue
        props = event.get("props") or {}
        conv = conversation(str(props.get("session_id") or "unknown"), event.get("occurred_at"))
        if kind == "chat.plan_generated":
            plan = {
                "plan_id": props.get("plan_id"),
                "plan_type": props.get("plan_type"),
                "version": props.get("version"),
                "refinement": bool(props.get("refinement")),
                "item_count": props.get("item_count"),
            }
            conv["plans_generated"] += 1
            conv["plans_refined"] += 1 if plan["refinement"] else 0
            turn = turns_by_request.get(event.get("request_id") or "")
            if turn is not None and turn["plan"] is None:
                turn["plan"] = plan
            else:
                conv["steps"].append({
                    "kind": "plan_generated",
                    "occurred_at": _iso(event.get("occurred_at")),
                    **plan,
                })
        else:
            conv["plans_saved"] += 1
            conv["steps"].append({
                "kind": "plan_saved",
                "occurred_at": _iso(event.get("occurred_at")),
                "plan_id": props.get("plan_id"),
            })
            conv["_intents"].append("saved")

    # FoodChat's recipe lookups: hung on their turn by request, so a turn that
    # produced no plan can be seen to have searched and found nothing.
    for row in searches:
        if row.get("surface") != "tools":
            continue
        turn = turns_by_request.get(row.get("request_id") or "")
        if turn is None:
            continue
        turn["lookups"].append({
            "query": row.get("query"),
            "results": row.get("results"),
            "zero_result": bool(row.get("zero_result")),
            "relaxed": bool(row.get("relaxed")),
        })
        conversation_by_request[row["request_id"]]["lookups"] += 1

    chat_ratings = [row for row in feedback if row.get("target_type") == "chat_message"]

    conversation_rows = []
    for conv in sorted(
        conversations.values(),
        key=lambda c: c["started_at"] or datetime.min.replace(tzinfo=timezone.utc),
    ):
        steps = sorted(conv["steps"], key=lambda s: s.get("occurred_at") or "")
        conversation_rows.append({
            **{k: v for k, v in conv.items() if not k.startswith("_") and k != "steps"},
            "started_at": _iso(conv["started_at"]),
            "ended_at": _iso(conv["ended_at"]),
            "cost_usd": round(conv["cost_usd"], 6),
            "path": _collapse(conv["_intents"]),
            "steps": steps[:MAX_JOURNEY_STEPS],
            "steps_truncated": len(steps) > MAX_JOURNEY_STEPS,
        })

    # FoodScholar: a question is its retrieval, its answer, or both, joined on
    # the request. Either can be missing — retrieval is skipped with RAG off,
    # and the answer event is not sent when saving the answer failed — and a
    # question with only one half is still a question somebody asked.
    questions: Dict[str, Dict[str, Any]] = {}
    unkeyed: List[Dict[str, Any]] = []

    def question(request_id: Optional[str], at: Optional[datetime]) -> Dict[str, Any]:
        blank = {
            "occurred_at": _iso(at),
            "question": None,
            "mode": None,
            "language": None,
            "cache_hit": None,
            "confidence": None,
            "articles_consulted": None,
            "sources_found": None,
            "latency_ms": None,
            "qa_request_id": None,
            "rating": None,
            "answered": False,
        }
        if not request_id:
            unkeyed.append(blank)
            return blank
        return questions.setdefault(request_id, blank)

    for row in searches:
        if row.get("surface") != "qa":
            continue
        q = question(row.get("request_id"), row.get("occurred_at_dt"))
        q["question"] = row.get("query")
        q["sources_found"] = row.get("results")
        q["latency_ms"] = row.get("latency_ms")

    for event in events:
        if event["event_type"] != "qa.answered":
            continue
        props = event.get("props") or {}
        q = question(event.get("request_id"), event.get("occurred_at"))
        q.update({
            "answered": True,
            "mode": props.get("mode"),
            "language": props.get("language"),
            "cache_hit": props.get("cache_hit"),
            "confidence": props.get("confidence"),
            "articles_consulted": props.get("articles_consulted"),
            "qa_request_id": props.get("qa_request_id"),
        })
        if q["occurred_at"] is None:
            q["occurred_at"] = _iso(event.get("occurred_at"))

    ratings = {
        str(row.get("target_id")): row
        for row in feedback
        if row.get("target_type") == "qa_answer" and row.get("target_id")
    }
    question_rows = sorted(
        list(questions.values()) + unkeyed, key=lambda q: q.get("occurred_at") or ""
    )
    for q in question_rows:
        rated = ratings.get(str(q.get("qa_request_id") or ""))
        if rated:
            q["rating"] = rated.get("rating_value")

    asked_in_browser = sum(1 for e in events if e["event_type"] == "qa.ask")

    def count(kind: str) -> int:
        return sum(1 for e in events if e["event_type"] == kind)

    person_searches = [
        row for row in searches if row.get("surface") not in _NOT_PERSON_SEARCHES
    ]
    searched_then_opened = False
    first_search = min(
        (row.get("occurred_at_dt") for row in person_searches if row.get("occurred_at_dt")),
        default=None,
    )
    if first_search is not None:
        searched_then_opened = any(
            e["event_type"] in ("recipe.view", "recipe.result_click")
            and e.get("occurred_at") and e["occurred_at"] >= first_search
            for e in events
        )

    return {
        "foodchat": {
            "conversations": conversation_rows,
            "totals": {
                "conversations": len(conversation_rows),
                "turns": sum(c["turns"] for c in conversation_rows),
                "failed_turns": sum(c["failed_turns"] for c in conversation_rows),
                "busy_turns": sum(c["busy_turns"] for c in conversation_rows),
                "plans_generated": sum(c["plans_generated"] for c in conversation_rows),
                "plans_refined": sum(c["plans_refined"] for c in conversation_rows),
                "plans_saved": sum(c["plans_saved"] for c in conversation_rows),
                "lookups": sum(c["lookups"] for c in conversation_rows),
                "rated_up": sum(1 for r in chat_ratings if r.get("rating_value") == "up"),
                "rated_down": sum(
                    1 for r in chat_ratings if r.get("rating_value") in _NEGATIVE_VALUES
                ),
            },
        },
        "foodscholar": {
            "questions": question_rows[:MAX_JOURNEY_STEPS],
            "totals": {
                # The browser's own count as a floor: a question whose answer
                # never came back reported nothing from the service side.
                "questions": max(len(question_rows), asked_in_browser),
                "answered": sum(1 for q in question_rows if q["answered"]),
                "from_cache": sum(1 for q in question_rows if q.get("cache_hit")),
                "rated": sum(1 for q in question_rows if q.get("rating")),
                "rated_negative": sum(
                    1 for q in question_rows if q.get("rating") in _NEGATIVE_VALUES
                ),
                "citations_opened": count("qa.citation_opened"),
            },
        },
        "recipes": {
            "totals": {
                "searches": len(person_searches),
                "found_nothing": sum(1 for row in person_searches if row.get("zero_result")),
                "loosened": sum(1 for row in person_searches if row.get("relaxed")),
                "suggestions": sum(
                    1 for row in searches if row.get("surface") == "autocomplete"
                ),
                "results_opened": count("recipe.result_click"),
                "recipes_viewed": count("recipe.view"),
                "compared": count("recipe.compare"),
                "favourited": count("favorite.add"),
                "unfavourited": count("favorite.remove"),
                "searched_then_opened": searched_then_opened,
            },
        },
    }



async def session_summary(
    session_id: str, *, timeline_limit: int = 100, timeline_offset: int = 0
) -> Dict[str, Any]:
    """Everything one browser session did, counted and in order.

    Answers the questions the requirement actually names — how many searches,
    how many questions, how many meal plans — without the caller having to know
    which table each of those lives in.
    """
    from analytics.noise import felt_failure, recorder_delivery
    from sql import ActivityEvent, ClientError, FeedbackRecord, LLMUsage, SearchQuery, UIInteraction

    limit = max(1, min(int(timeline_limit or 100), MAX_TIMELINE))
    start = max(0, int(timeline_offset or 0))

    async with _report_session() as db:
        counts_by_type = (
            await db.execute(
                select(ActivityEvent.event_type, func.count())
                .where(ActivityEvent.client_session_id == session_id)
                .group_by(ActivityEvent.event_type)
            )
        ).all()

        span = (
            await db.execute(
                select(
                    func.min(ActivityEvent.occurred_at),
                    func.max(ActivityEvent.occurred_at),
                    func.count(func.distinct(ActivityEvent.user_id)),
                    # Not every 4xx: the recorder's own refused batches and the
                    # answers the app expects are not failures (analytics.noise).
                    func.count().filter(felt_failure(ActivityEvent)),
                    func.count().filter(ActivityEvent.status >= 500),
                    func.percentile_disc(0.95).within_group(ActivityEvent.duration_ms),
                ).where(ActivityEvent.client_session_id == session_id)
            )
        ).one()

        # The ids themselves, not just how many. A count told the reader that
        # the session belonged to somebody and refused to say who, so the page
        # could not link on to that person's other sessions — which is the
        # first thing anyone wants after reading one.
        # One row per person, not per (person, household member) pair. A
        # household with three members produced the same user id three times
        # on the page, which read as three people. The member ids are kept as
        # a list against the one person they belong to.
        who = (
            await db.execute(
                select(
                    ActivityEvent.user_id,
                    func.array_agg(func.distinct(ActivityEvent.member_id)).filter(
                        ActivityEvent.member_id.isnot(None)
                    ),
                    func.count(),
                )
                .where(
                    ActivityEvent.client_session_id == session_id,
                    (ActivityEvent.user_id.isnot(None))
                    | (ActivityEvent.member_id.isnot(None)),
                )
                .group_by(ActivityEvent.user_id)
                .order_by(func.count().desc())
                .limit(10)
            )
        ).all()

        apps = (
            await db.execute(
                select(ActivityEvent.app, func.count())
                .where(ActivityEvent.client_session_id == session_id)
                .group_by(ActivityEvent.app)
                .order_by(func.count().desc())
            )
        ).all()

        # The individual model calls, so a costly session can be explained
        # rather than merely totalled.
        llm_rows = (
            await db.execute(
                select(
                    LLMUsage.occurred_at,
                    LLMUsage.app,
                    LLMUsage.feature,
                    LLMUsage.model,
                    LLMUsage.input_tokens,
                    LLMUsage.output_tokens,
                    LLMUsage.total_tokens,
                    LLMUsage.cost_usd,
                    LLMUsage.latency_ms,
                    LLMUsage.trace_id,
                )
                .where(LLMUsage.client_session_id == session_id)
                .order_by(LLMUsage.occurred_at.asc())
                .limit(200)
            )
        ).all()

        # What the person searched for, apart from the rows that only look like
        # searches: a question's retrieval, FoodChat's own lookups and one row
        # per keystroke of autocomplete. Each has its own place on the page.
        person_search = SearchQuery.surface.notin_(_NOT_PERSON_SEARCHES)
        searches = (
            await db.execute(
                select(
                    func.count().filter(person_search),
                    func.count().filter(person_search, SearchQuery.zero_result.is_(True)),
                    func.count().filter(SearchQuery.surface == "autocomplete"),
                ).where(SearchQuery.client_session_id == session_id)
            )
        ).one()

        # Listed, not just counted. "3 pieces of feedback" is a number; the
        # words somebody typed are the reason anyone opened this session.
        feedback_rows = (
            (
                await db.execute(
                    select(FeedbackRecord)
                    .where(FeedbackRecord.client_session_id == session_id)
                    .order_by(FeedbackRecord.occurred_at.asc())
                )
            )
            .scalars()
            .all()
        )

        # Same for searches: the queries themselves, with whether each one had
        # to be loosened to return anything.
        search_rows = (
            (
                await db.execute(
                    select(SearchQuery)
                    .where(
                        SearchQuery.client_session_id == session_id,
                        # Keystrokes would take the whole limit on a busy
                        # visit; they are counted above instead.
                        SearchQuery.surface != "autocomplete",
                    )
                    .order_by(SearchQuery.occurred_at.asc())
                    .limit(MAX_TIMELINE)
                )
            )
            .scalars()
            .all()
        )

        # The product events the journey is read from, and the model calls per
        # request so a chat turn can say what it cost.
        journey_events = (
            await db.execute(
                select(
                    ActivityEvent.occurred_at,
                    ActivityEvent.event_type,
                    ActivityEvent.request_id,
                    ActivityEvent.props,
                )
                .where(
                    ActivityEvent.client_session_id == session_id,
                    ActivityEvent.event_type.in_(_JOURNEY_EVENTS),
                )
                .order_by(ActivityEvent.occurred_at.asc(), ActivityEvent.id.asc())
                .limit(MAX_TIMELINE * 4)
            )
        ).all()

        # What the story reads beyond the journey: every product event, the
        # page views between them, and the requests that failed. Successful
        # requests are most of any session and say nothing a moment does.
        story_events = (
            await db.execute(
                select(
                    ActivityEvent.occurred_at,
                    ActivityEvent.event_type,
                    ActivityEvent.app,
                    ActivityEvent.route,
                    ActivityEvent.method,
                    ActivityEvent.status,
                    ActivityEvent.duration_ms,
                    ActivityEvent.props,
                )
                .where(
                    ActivityEvent.client_session_id == session_id,
                    (ActivityEvent.event_type != "http.request")
                    | (ActivityEvent.status >= 400),
                )
                .order_by(ActivityEvent.occurred_at.asc(), ActivityEvent.id.asc())
                .limit(STORY_EVENT_LIMIT)
            )
        ).all()

        story_errors = (
            await db.execute(
                select(
                    ClientError.occurred_at,
                    ClientError.name,
                    ClientError.message,
                    ClientError.url_path,
                    ClientError.handled,
                )
                # The recorder's own failed deliveries are left out here, not
                # only in the story: forty-six of them used to fill this read's
                # whole allowance and push the real errors off the end of it.
                .where(
                    ClientError.client_session_id == session_id,
                    ~recorder_delivery(ClientError),
                )
                .order_by(ClientError.occurred_at.asc())
                .limit(200)
            )
        ).all()

        story_clicks = (
            await db.execute(
                select(
                    UIInteraction.occurred_at,
                    UIInteraction.kind,
                    UIInteraction.path,
                    UIInteraction.element_key,
                    UIInteraction.element_label,
                    UIInteraction.element_role,
                    UIInteraction.repeats,
                )
                .where(
                    UIInteraction.client_session_id == session_id,
                    UIInteraction.kind.in_(("rage", "dead")),
                )
                .order_by(UIInteraction.occurred_at.asc())
                .limit(100)
            )
        ).all()

        llm_per_request = (
            await db.execute(
                select(
                    LLMUsage.request_id,
                    func.count(),
                    func.sum(LLMUsage.cost_usd),
                )
                .where(
                    LLMUsage.client_session_id == session_id,
                    LLMUsage.request_id.isnot(None),
                )
                .group_by(LLMUsage.request_id)
            )
        ).all()

        usage = (
            await db.execute(
                select(
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0),
                    func.coalesce(func.sum(LLMUsage.cost_usd), 0),
                    func.count(),
                ).where(LLMUsage.client_session_id == session_id)
            )
        ).one()

        # How many actions there are in total, so the page can say "100 of 4,312"
        # rather than a silent "truncated" footnote — the previous version gave
        # no way to reach action 101 at all.
        timeline_total = await db.scalar(
            select(func.count()).where(ActivityEvent.client_session_id == session_id)
        )

        timeline_rows = (
            (
                await db.execute(
                    select(ActivityEvent)
                    .where(ActivityEvent.client_session_id == session_id)
                    .order_by(ActivityEvent.occurred_at.asc(), ActivityEvent.id.asc())
                    .limit(limit)
                    .offset(start)
                )
            )
            .scalars()
            .all()
        )

    by_type = {event_type: int(count) for event_type, count in counts_by_type}
    started_at, ended_at, distinct_users, errors, server_errors, slowest = span

    search_dicts = [
        {
            "occurred_at": _iso(row.occurred_at),
            "occurred_at_dt": row.occurred_at,
            "request_id": row.request_id,
            "surface": row.surface,
            # raw_query is absent for anyone who did not consent to it being
            # kept; the normalised form is always there.
            "query": row.raw_query or row.normalized_query,
            "results": row.result_count_final,
            "zero_result": bool(row.zero_result),
            # A search that only returned anything because the constraints
            # were loosened is a different outcome from one that just worked.
            "relaxed": bool(row.relaxed),
            "lexical_fallback": bool(row.lexical_fallback),
            "latency_ms": row.latency_ms,
        }
        for row in search_rows
    ]
    journey = _build_journey(
        [
            {
                "occurred_at": at,
                "event_type": kind,
                "request_id": request_id,
                "props": props or {},
            }
            for at, kind, request_id, props in journey_events
        ],
        search_dicts,
        {
            request_id: {
                "calls": int(calls or 0),
                "cost_usd": float(cost) if cost is not None else None,
            }
            for request_id, calls, cost in llm_per_request
        },
        [row.to_dict() for row in feedback_rows],
    )
    journey["recipes"]["totals"]["suggestions"] = int(searches[2] or 0)
    chat = journey["foodchat"]["totals"]

    from analytics.story import build_story

    story = build_story(
        journey=journey,
        searches=[row for row in search_dicts if row["surface"] not in _NOT_PERSON_SEARCHES],
        events=[
            {
                "occurred_at": at,
                "event_type": kind,
                "app": app,
                "route": route,
                "method": method,
                "status": status,
                "duration_ms": duration,
                "props": props or {},
            }
            for at, kind, app, route, method, status, duration, props in story_events
        ],
        feedback=[row.to_dict() for row in feedback_rows],
        client_errors=[
            {"occurred_at": at, "name": name, "message": message, "url_path": path, "handled": handled}
            for at, name, message, path, handled in story_errors
        ],
        frustration=[
            {
                "occurred_at": at,
                "kind": kind,
                "path": path,
                "element_key": key,
                # The same guard as every other read of a click's label: text
                # that was under the pointer but not on a control is not shown.
                "element_label": label if label_allowed(role, key) else None,
                "element_role": role,
                "area": _area_of(key),
                "repeats": repeats,
            }
            for at, kind, path, key, label, role, repeats in story_clicks
        ],
    )

    from analytics.people import resolve_people

    people = await resolve_people(user_id for user_id, _members, _count in who)

    return {
        "session_id": session_id,
        "started_at": started_at.isoformat() if started_at else None,
        "ended_at": ended_at.isoformat() if ended_at else None,
        "events": sum(by_type.values()),
        "events_by_type": by_type,
        # Named counts, so a console does not have to know which event type
        # means "asked a question".
        # The browser reports `qa.ask` and FoodScholar reports `qa.answered`
        # for the same question; adding them counted every question twice
        # once the service's rows reached the session.
        "questions_asked": journey["foodscholar"]["totals"]["questions"],
        "chat_turns": by_type.get("chat.turn", 0) + by_type.get("chat.message", 0),
        "conversations": chat["conversations"],
        "meal_plans_generated": by_type.get("chat.plan_generated", 0),
        "meal_plans_refined": chat["plans_refined"],
        "meal_plans_saved": by_type.get("chat.plan_saved", 0),
        "recipes_viewed": by_type.get("recipe.view", 0),
        "searches": int(searches[0] or 0),
        "searches_with_no_results": int(searches[1] or 0),
        "feedback_given": len(feedback_rows),
        "feedback": [row.to_dict() for row in feedback_rows],
        # The person's own searches. Questions and FoodChat's lookups are in
        # the journey, under the question or the turn they belong to.
        "searches_performed": [
            {k: v for k, v in row.items() if k not in ("occurred_at_dt", "request_id")}
            for row in search_dicts
            if row["surface"] not in _NOT_PERSON_SEARCHES
        ],
        "journey": journey,
        # The same session told once, in order, chapter by chapter — what the
        # page leads with. The sections above stay for the tabs that list them.
        "story": story,
        "llm_calls": int(usage[2] or 0),
        "total_tokens": int(usage[0] or 0),
        "cost_usd": float(usage[1] or 0),
        # Zero when nobody in the session had consented; the counts above still
        # hold, because they never needed an identity.
        "identified_users": int(distinct_users or 0),
        # Named, not just identified. A subject reaches this row only because
        # the person consented to being named, and then showing them as a UUID
        # withholds the one thing they agreed to. Resolved here, for this one
        # session — deliberately not on the board of fifty, where a name per
        # row is a Keycloak call per row and nobody reads rows that closely.
        "users": [
            {
                "user_id": user_id,
                # First member for the field the UI already renders, the whole
                # list for anything that wants it.
                "member_id": (members or [None])[0],
                "member_ids": list(members or []),
                "events": int(count),
                **{
                    k: v
                    for k, v in people.get(user_id or "", {}).items()
                    if k in ("display_name", "username", "household_name", "resolved")
                },
            }
            for user_id, members, count in who
        ],
        "apps": [{"app": app, "events": int(count)} for app, count in apps],
        "duration_seconds": (
            int((ended_at - started_at).total_seconds())
            if started_at and ended_at
            else None
        ),
        # A session where things went wrong is the one worth reading, and the
        # page that exists to explain what went wrong for somebody was showing
        # no errors at all.
        "errors": int(errors or 0),
        "server_errors": int(server_errors or 0),
        "slowest_request_ms": int(slowest) if slowest is not None else None,
        "llm_calls_detail": [
            {
                "occurred_at": at.isoformat() if at else None,
                "app": app,
                "feature": feature,
                "model": model,
                "input_tokens": inp,
                "output_tokens": out,
                "total_tokens": total,
                "cost_usd": float(cost) if cost is not None else None,
                "latency_ms": latency,
                "trace_id": trace,
            }
            for at, app, feature, model, inp, out, total, cost, latency, trace in llm_rows
        ],
        "timeline": _timeline(timeline_rows),
        "timeline_total": int(timeline_total or 0),
        "timeline_offset": start,
        "timeline_limit": limit,
        "timeline_truncated": (start + len(timeline_rows)) < int(timeline_total or 0),
    }


async def recent_sessions(
    *, limit: int = 50, user_id: Optional[str] = None, days: int = 30
) -> List[Dict[str, Any]]:
    """The most recent sessions, newest first, within a time window.

    Windowed on purpose: an unbounded GROUP BY over the whole event table on
    every console load would become the slowest query in the application by the
    end of the first year. Only sessions that carry an identity can be filtered
    by user — an unconsented session is still counted, it just cannot be
    attributed.
    """
    from sql import ActivityEvent

    size = max(1, min(int(limit or 50), 200))
    since = datetime.now(timezone.utc) - timedelta(days=max(1, min(int(days or 30), 365)))
    query = (
        select(
            ActivityEvent.client_session_id,
            func.min(ActivityEvent.occurred_at).label("started_at"),
            func.max(ActivityEvent.occurred_at).label("ended_at"),
            func.count().label("events"),
            func.max(ActivityEvent.user_id).label("user_id"),
        )
        .where(ActivityEvent.client_session_id.isnot(None))
        .where(ActivityEvent.occurred_at >= since)
        .group_by(ActivityEvent.client_session_id)
        .order_by(func.max(ActivityEvent.occurred_at).desc())
        .limit(size)
    )
    if user_id:
        query = query.where(ActivityEvent.user_id == user_id)

    async with _report_session() as db:
        rows = (await db.execute(query)).all()

    return [
        {
            "session_id": row.client_session_id,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "ended_at": row.ended_at.isoformat() if row.ended_at else None,
            "events": int(row.events or 0),
            "user_id": row.user_id,
        }
        for row in rows
    ]

# ---------------------------------------------------------------- journeys --

#: Steps of a conversation path shown before it is cut. Six is where paths
#: stop sharing a shape: past it nearly every conversation is its own path,
#: and a table of paths seen once says nothing.
PATH_STEPS = 6

#: Chat events read per report. A ceiling, not a sample: at today's volumes it
#: is never reached, and if it is the report says so rather than quietly
#: describing the first part of the period.
MAX_JOURNEY_ROWS = 100_000


def _bucket(n: int) -> str:
    if n <= 2:
        return str(n)
    return "3–5" if n <= 5 else "6+"


def _conversation_flows(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """How FoodChat conversations unfold, from their turns and plans.

    Rows are chat events in time order: `event_type`, `conversation_id`,
    `client_session_id`, `intent`, `outcome`, `refinement`. Each conversation
    becomes the sequence of what the member did — the intent each turn was
    routed to, a refused or failed turn as itself, a kept plan as "saved" —
    with repeats collapsed, and the report is read off those sequences: the
    common paths, the step each one ends on, and what follows what.

    Pure, so it can be tested without a database.
    """
    conversations: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        conversation_id = row.get("conversation_id")
        if not conversation_id:
            continue
        conv = conversations.setdefault(conversation_id, {
            "steps": [], "turns": 0, "failed": 0, "busy": 0,
            "plans": 0, "refined": 0, "saved": 0, "sessions": set(),
        })
        if row.get("client_session_id"):
            conv["sessions"].add(row["client_session_id"])
        kind = row.get("event_type")
        if kind == "chat.turn":
            outcome = row.get("outcome") or "ok"
            conv["turns"] += 1
            conv["failed"] += 1 if outcome == "error" else 0
            conv["busy"] += 1 if outcome == "busy" else 0
            conv["steps"].append(row.get("intent") if outcome == "ok" else outcome)
        elif kind == "chat.plan_generated":
            conv["plans"] += 1
            conv["refined"] += 1 if row.get("refinement") else 0
        elif kind == "chat.plan_saved":
            conv["saved"] += 1
            conv["steps"].append("saved")

    paths: Dict[tuple, Dict[str, Any]] = {}
    entries: Dict[str, int] = {}
    exits: Dict[str, Dict[str, int]] = {}
    transitions: Dict[tuple, int] = {}
    per_conversation: Dict[str, int] = {}
    per_session: Dict[str, int] = {}
    turn_counts: List[int] = []

    for conv in conversations.values():
        collapsed = _collapse(conv["steps"])
        if not collapsed:
            continue
        turn_counts.append(conv["turns"])
        saved = conv["saved"] > 0
        names = [step["step"] for step in collapsed]

        # Three refinements and seven are the same shape of conversation, so a
        # run is grouped as one, two, or three-or-more.
        key = tuple((s["step"], min(s["repeats"], 3)) for s in collapsed[:PATH_STEPS])
        path = paths.setdefault(key, {
            "path": [{"step": s, "repeats": r, "or_more": r >= 3} for s, r in key],
            "more": False, "conversations": 0, "saved": 0,
        })
        path["conversations"] += 1
        path["saved"] += 1 if saved else 0
        path["more"] = path["more"] or len(collapsed) > PATH_STEPS

        entries[names[0]] = entries.get(names[0], 0) + 1
        last = exits.setdefault(names[-1], {"conversations": 0, "turns": 0})
        last["conversations"] += 1
        last["turns"] += conv["turns"]
        for before, after in zip(["start"] + names, names + ["end"]):
            transitions[(before, after)] = transitions.get((before, after), 0) + 1

        bucket = _bucket(conv["plans"])
        per_conversation[bucket] = per_conversation.get(bucket, 0) + 1

    # Plans per browser session, which is the unit somebody means by "how
    # many plans did they make in one go". Only conversations linked to a
    # session count here, and the report says how many that was.
    session_plans: Dict[str, int] = {}
    for conv in conversations.values():
        for sid in conv["sessions"]:
            session_plans[sid] = session_plans.get(sid, 0) + conv["plans"]
    for plans in session_plans.values():
        bucket = _bucket(plans)
        per_session[bucket] = per_session.get(bucket, 0) + 1

    active = [c for c in conversations.values() if c["steps"]]
    total = len(active)
    with_plan = sum(1 for c in active if c["plans"])
    turn_counts.sort()

    def at(fraction: float) -> Optional[int]:
        if not turn_counts:
            return None
        return turn_counts[min(len(turn_counts) - 1, int(fraction * len(turn_counts)))]

    order = ["0", "1", "2", "3–5", "6+"]
    return {
        "conversations": total,
        "turns": sum(c["turns"] for c in active),
        "median_turns": at(0.5),
        "p90_turns": at(0.9),
        "failed_turns": sum(c["failed"] for c in active),
        "busy_turns": sum(c["busy"] for c in active),
        "with_plan": with_plan,
        "plans_generated": sum(c["plans"] for c in active),
        "plans_refined": sum(c["refined"] for c in active),
        "plans_saved": sum(c["saved"] for c in active),
        "conversations_saved": sum(1 for c in active if c["saved"]),
        # Of the conversations that produced a plan, how many kept one: the
        # one number that says whether planning is working.
        "save_rate": _ratio(sum(1 for c in active if c["plans"] and c["saved"]), with_plan),
        "sessions_linked": len(session_plans),
        "paths": [
            {**p, "share": _ratio(p["conversations"], total)}
            for p in sorted(paths.values(), key=lambda p: -p["conversations"])[:20]
        ],
        "entries": [
            {"step": step, "conversations": n, "share": _ratio(n, total)}
            for step, n in sorted(entries.items(), key=lambda kv: -kv[1])
        ],
        "exits": [
            {
                "step": step,
                "conversations": v["conversations"],
                "share": _ratio(v["conversations"], total),
                "avg_turns": round(v["turns"] / v["conversations"], 1),
            }
            for step, v in sorted(exits.items(), key=lambda kv: -kv[1]["conversations"])
        ],
        "transitions": [
            {"from": a, "to": b, "count": n}
            for (a, b), n in sorted(transitions.items(), key=lambda kv: -kv[1])[:30]
        ],
        "plans_per_conversation": [
            {"bucket": b, "count": per_conversation.get(b, 0)} for b in order
        ],
        "plans_per_session": [
            {"bucket": b, "count": per_session.get(b, 0)} for b in order
        ],
    }


async def journeys(
    *, days: int = 30, since: Optional[str] = None, until: Optional[str] = None
) -> Dict[str, Any]:
    """How visits unfold in each product, and where they stop.

    The other reports count things. This one follows them: a conversation from
    its first intent to the step it ended on, a question to whether anybody
    asked a second, a search to whether anything was opened after it. Those
    are the shapes that say whether a product is doing its job — a FoodChat
    that generates plans nobody keeps, or a search that is always followed by
    a second search, look healthy in every count.
    """
    from sql import ActivityEvent, FeedbackRecord, SearchQuery

    window = _window(days, since, until)
    in_window = ActivityEvent.occurred_at.between(window.since, window.until)
    props = ActivityEvent.props

    async with _report_session() as db:
        chat_rows = (
            await db.execute(
                select(
                    ActivityEvent.event_type,
                    ActivityEvent.client_session_id,
                    props["session_id"].astext,
                    props["intent"].astext,
                    props["outcome"].astext,
                    props["refinement"].astext,
                )
                .where(
                    in_window,
                    ActivityEvent.event_type.in_(
                        ("chat.turn", "chat.plan_generated", "chat.plan_saved")
                    ),
                )
                .order_by(ActivityEvent.occurred_at.asc(), ActivityEvent.id.asc())
                .limit(MAX_JOURNEY_ROWS + 1)
            )
        ).all()

        # FoodScholar, per browser session. Read from the browser's own
        # `qa.ask`, which always carries the session; the service's rows only
        # do once correlated.
        asks = (
            select(
                ActivityEvent.client_session_id.label("sid"),
                func.count().label("n"),
            )
            .where(
                in_window,
                ActivityEvent.event_type == "qa.ask",
                ActivityEvent.client_session_id.isnot(None),
            )
            .group_by(ActivityEvent.client_session_id)
            .subquery()
        )
        cited = (
            select(ActivityEvent.client_session_id.label("sid"))
            .where(
                in_window,
                ActivityEvent.event_type == "qa.citation_opened",
                ActivityEvent.client_session_id.isnot(None),
            )
            .distinct()
            .subquery()
        )
        qa_sessions = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(asks.c.n >= 2),
                    func.percentile_disc(0.5).within_group(asks.c.n),
                    func.coalesce(func.sum(asks.c.n), 0),
                    func.count(cited.c.sid),
                ).select_from(asks.outerjoin(cited, cited.c.sid == asks.c.sid))
            )
        ).one()
        qa_answers = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(props["cache_hit"].astext.in_(("true", "True"))),
                ).where(in_window, ActivityEvent.event_type == "qa.answered")
            )
        ).one()
        # One expression object for SELECT and GROUP BY: built twice, each
        # carries its own bound key, and Postgres refuses to see `$1` and `$5`
        # as the same column.
        mode = props["mode"].astext
        qa_modes = (
            await db.execute(
                select(mode, func.count())
                .where(in_window, ActivityEvent.event_type == "qa.answered")
                .group_by(mode)
                .order_by(func.count().desc())
                .limit(10)
            )
        ).all()
        qa_ratings = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(FeedbackRecord.rating_value.in_(_NEGATIVE_VALUES)),
                ).where(
                    FeedbackRecord.occurred_at.between(window.since, window.until),
                    FeedbackRecord.target_type == "qa_answer",
                )
            )
        ).one()

        # Recipe search, per browser session: did anything get opened after
        # the first search, and did they have to search again.
        searched = (
            select(
                ActivityEvent.client_session_id.label("sid"),
                func.min(ActivityEvent.occurred_at).label("first_at"),
                func.count().label("n"),
            )
            .where(
                in_window,
                ActivityEvent.event_type == "recipe.search",
                ActivityEvent.client_session_id.isnot(None),
            )
            .group_by(ActivityEvent.client_session_id)
            .subquery()
        )
        opened = (
            select(
                ActivityEvent.client_session_id.label("sid"),
                func.max(ActivityEvent.occurred_at).label("last_at"),
            )
            .where(
                in_window,
                ActivityEvent.event_type.in_(("recipe.view", "recipe.result_click")),
                ActivityEvent.client_session_id.isnot(None),
            )
            .group_by(ActivityEvent.client_session_id)
            .subquery()
        )
        favourited = (
            select(ActivityEvent.client_session_id.label("sid"))
            .where(
                in_window,
                ActivityEvent.event_type == "favorite.add",
                ActivityEvent.client_session_id.isnot(None),
            )
            .distinct()
            .subquery()
        )
        search_sessions = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(searched.c.n >= 2),
                    func.count().filter(opened.c.last_at >= searched.c.first_at),
                    func.count(favourited.c.sid),
                ).select_from(
                    searched.outerjoin(opened, opened.c.sid == searched.c.sid).outerjoin(
                        favourited, favourited.c.sid == searched.c.sid
                    )
                )
            )
        ).one()
        person_search = SearchQuery.surface.notin_(_NOT_PERSON_SEARCHES)
        search_rows = (
            await db.execute(
                select(
                    func.count().filter(person_search),
                    func.count().filter(person_search, SearchQuery.zero_result.is_(True)),
                    func.count().filter(person_search, SearchQuery.relaxed.is_(True)),
                    func.count().filter(SearchQuery.surface == "tools"),
                    func.count().filter(
                        SearchQuery.surface == "tools", SearchQuery.zero_result.is_(True)
                    ),
                ).where(SearchQuery.occurred_at.between(window.since, window.until))
            )
        ).one()

    truncated = len(chat_rows) > MAX_JOURNEY_ROWS
    flows = _conversation_flows([
        {
            "event_type": kind,
            "client_session_id": sid,
            "conversation_id": conversation_id,
            "intent": intent,
            "outcome": outcome,
            "refinement": refinement == "true",
        }
        for kind, sid, conversation_id, intent, outcome, refinement in chat_rows[:MAX_JOURNEY_ROWS]
    ])

    asking, follow_up, median_asked, asked, citing = qa_sessions
    searching, searched_again, searched_then_opened, searched_then_kept = search_sessions
    searches, zero, loosened, lookups, empty_lookups = search_rows

    return {
        **window,
        "foodchat": {**flows, "truncated": truncated},
        "foodscholar": {
            "questions": max(int(asked or 0), int(qa_answers[0] or 0)),
            "answered": int(qa_answers[0] or 0),
            "from_cache": int(qa_answers[1] or 0),
            "sessions": int(asking or 0),
            "median_per_session": int(median_asked) if median_asked is not None else None,
            # A second question in the same visit is either a follow-up or a
            # rephrasing of a first answer that missed. Both are worth knowing.
            "follow_up_sessions": int(follow_up or 0),
            "follow_up_rate": _ratio(int(follow_up or 0), int(asking or 0)),
            "citation_sessions": int(citing or 0),
            "citation_rate": _ratio(int(citing or 0), int(asking or 0)),
            "rated": int(qa_ratings[0] or 0),
            "rated_negative": int(qa_ratings[1] or 0),
            "by_mode": [{"mode": m or "unknown", "count": int(n)} for m, n in qa_modes],
        },
        "recipes": {
            "searches": int(searches or 0),
            "found_nothing": int(zero or 0),
            "zero_result_rate": _ratio(int(zero or 0), int(searches or 0)),
            "loosened": int(loosened or 0),
            "sessions": int(searching or 0),
            "searched_again": int(searched_again or 0),
            "searched_again_rate": _ratio(int(searched_again or 0), int(searching or 0)),
            "opened_after_search": int(searched_then_opened or 0),
            "opened_after_search_rate": _ratio(int(searched_then_opened or 0), int(searching or 0)),
            "favourited_sessions": int(searched_then_kept or 0),
            # FoodChat's own lookups, apart from people's searches: a lookup
            # that finds nothing is a turn that had nothing to plan with.
            "assistant_lookups": int(lookups or 0),
            "assistant_lookups_empty": int(empty_lookups or 0),
        },
    }


# ---------------------------------------------------------------- overview --
async def overview(*, days: int = 7, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """The numbers the console's front page needs, in one round trip.

    One call rather than eight, because the alternative is a dashboard that
    fires eight queries on load and shows eight separate spinners.
    """
    from sql import ActivityEvent, FeedbackRecord, LLMUsage, SearchQuery

    window = _window(days, since, until)
    since = window.since

    async with _report_session() as db:
        totals = (
            await db.execute(
                select(
                    func.count(),
                    func.count(func.distinct(ActivityEvent.user_id)),
                    func.count(func.distinct(ActivityEvent.client_session_id)),
                ).where(ActivityEvent.occurred_at >= since)
            )
        ).one()

        by_app = (
            await db.execute(
                select(ActivityEvent.app, func.count())
                .where(ActivityEvent.occurred_at >= since)
                .group_by(ActivityEvent.app)
                .order_by(func.count().desc())
            )
        ).all()

        by_day = (
            await db.execute(
                select(
                    func.date_trunc("day", ActivityEvent.occurred_at).label("day"),
                    func.count(),
                    func.count(func.distinct(ActivityEvent.user_id)),
                )
                .where(ActivityEvent.occurred_at >= since)
                .group_by("day")
                .order_by("day")
            )
        ).all()

        searches = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(SearchQuery.zero_result.is_(True)),
                ).where(SearchQuery.occurred_at >= since)
            )
        ).one()

        feedback = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(FeedbackRecord.status == "new"),
                    func.count().filter(
                        FeedbackRecord.rating_value.in_(
                            _NEGATIVE_VALUES
                        )
                    ),
                ).where(FeedbackRecord.occurred_at >= since)
            )
        ).one()

        usage = (
            await db.execute(
                select(
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0),
                    func.coalesce(func.sum(LLMUsage.cost_usd), 0),
                    func.count(),
                ).where(LLMUsage.occurred_at >= since)
            )
        ).one()

        guests = await db.scalar(
            select(func.count(func.distinct(ActivityEvent.client_session_id))).where(
                ActivityEvent.occurred_at >= since, ActivityEvent.is_guest.is_(True)
            )
        )

    previous = await _totals_for(window.previous_since, since)

    searches_total = int(searches[0] or 0)
    feedback_total = int(feedback[0] or 0)

    # Why the per-person figures may read zero.
    #
    # Under opt-in, activity is counted but nobody is named until they agree,
    # so "identified users: 0" is the setting working rather than a fault —
    # and a bare zero beside a healthy session count reads exactly like one.
    # The console needs the mode and the number of people who have agreed in
    # order to tell the reader which of the two it is looking at.
    from analytics.settings import CONSENT_GRANT, CONSENT_OPT_OUT, consent_mode
    from sql import UserConsent

    consented = 0
    try:
        async with _report_session() as db:
            rows = (
                await db.execute(
                    select(UserConsent.user_id, UserConsent.consent_type)
                    .where(
                        UserConsent.consent_type.in_([CONSENT_GRANT, CONSENT_OPT_OUT])
                    )
                    .order_by(UserConsent.granted_at.desc(), UserConsent.id.desc())
                )
            ).all()
        # The ledger is append-only, so a user's newest row is their current
        # answer — the same rule the write path applies.
        latest: Dict[str, str] = {}
        for user_id, consent_type in rows:
            latest.setdefault(user_id, consent_type)
        consented = sum(1 for kind in latest.values() if kind == CONSENT_GRANT)
    except Exception:
        # The ledger being absent is not a reason to fail the whole overview.
        logger.debug("analytics.consent_count_unavailable", exc_info=True)

    return {
        "consent": {
            "mode": consent_mode(),
            # People who have actively agreed to be named. Under opt-in this is
            # the ceiling on every per-person figure in the console.
            "consented_users": int(consented or 0),
        },
        # The same figures for the period before this one. A number with
        # nothing to compare it against cannot tell you whether to act.
        "previous": previous,
        **window,
        "events": int(totals[0] or 0),
        # Distinct *identified* users. Anyone who has not consented is counted
        # in `sessions` but cannot appear here, so this is a floor, not a total.
        "active_users": int(totals[1] or 0),
        "sessions": int(totals[2] or 0),
        "guest_sessions": int(guests or 0),
        "events_by_app": [{"app": app, "events": int(n)} for app, n in by_app],
        "daily": [
            {
                "day": day.date().isoformat() if hasattr(day, "date") else str(day),
                "events": int(events),
                "active_users": int(users),
            }
            for day, events, users in by_day
        ],
        "searches": searches_total,
        "searches_with_no_results": int(searches[1] or 0),
        "zero_result_rate": _ratio(int(searches[1] or 0), searches_total),
        "feedback": feedback_total,
        "feedback_new": int(feedback[1] or 0),
        "feedback_negative": int(feedback[2] or 0),
        "negative_feedback_rate": _ratio(int(feedback[2] or 0), feedback_total),
        "llm_calls": int(usage[2] or 0),
        "total_tokens": int(usage[0] or 0),
        "cost_usd": float(usage[1] or 0),
    }


async def _totals_for(since, until) -> Dict[str, Any]:
    """The handful of figures the overview compares between two periods."""
    from sql import ActivityEvent, FeedbackRecord, LLMUsage, SearchQuery

    async with _report_session() as db:
        events, users, sessions = (
            await db.execute(
                select(
                    func.count(),
                    func.count(func.distinct(ActivityEvent.user_id)),
                    func.count(func.distinct(ActivityEvent.client_session_id)),
                ).where(
                    ActivityEvent.occurred_at >= since, ActivityEvent.occurred_at < until
                )
            )
        ).one()
        searches, zero = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(SearchQuery.zero_result.is_(True)),
                ).where(
                    SearchQuery.occurred_at >= since, SearchQuery.occurred_at < until
                )
            )
        ).one()
        feedback, negative = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(
                        FeedbackRecord.rating_value.in_(
                            _NEGATIVE_VALUES
                        )
                    ),
                ).where(
                    FeedbackRecord.occurred_at >= since,
                    FeedbackRecord.occurred_at < until,
                )
            )
        ).one()
        cost = await db.scalar(
            select(func.coalesce(func.sum(LLMUsage.cost_usd), 0)).where(
                LLMUsage.occurred_at >= since, LLMUsage.occurred_at < until
            )
        )
    return {
        "events": int(events or 0),
        "active_users": int(users or 0),
        "sessions": int(sessions or 0),
        "searches": int(searches or 0),
        "searches_with_no_results": int(zero or 0),
        "zero_result_rate": _ratio(int(zero or 0), int(searches or 0)),
        "feedback": int(feedback or 0),
        "feedback_negative": int(negative or 0),
        "negative_feedback_rate": _ratio(int(negative or 0), int(feedback or 0)),
        "cost_usd": float(cost or 0),
    }


async def attention(*, days: int = 7, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """What is worth doing something about, with the number that justifies it.

    A dashboard of totals tells you the product is being used. This tells you
    where it is failing: the searches that found nothing, the complaints nobody
    has read, the answers an expert marked wrong and never followed up. Each
    item carries a count, a severity and the page that acts on it — a number
    with no action attached is decoration.
    """
    from sql import ActivityEvent, ExpertReview, FeedbackRecord, LLMUsage, SearchQuery

    window = _window(days, since, until)
    since = window.since
    items: List[Dict[str, Any]] = []

    async with _report_session() as db:
        zero_total, zero_distinct = (
            await db.execute(
                select(func.count(), func.count(func.distinct(SearchQuery.query_hash)))
                .where(
                    SearchQuery.occurred_at >= since,
                    SearchQuery.zero_result.is_(True),
                )
            )
        ).one()
        worst = (
            await db.execute(
                select(func.min(SearchQuery.normalized_query), func.count())
                .where(
                    SearchQuery.occurred_at >= since,
                    SearchQuery.zero_result.is_(True),
                    SearchQuery.query_hash.isnot(None),
                )
                .group_by(SearchQuery.query_hash)
                .order_by(func.count().desc())
                .limit(1)
            )
        ).first()

        untriaged = await db.scalar(
            select(func.count()).where(
                FeedbackRecord.status == "new",
                FeedbackRecord.rating_value.in_(
                    _NEGATIVE_VALUES
                ),
            )
        )
        untriaged_all = await db.scalar(
            select(func.count()).where(FeedbackRecord.status == "new")
        )

        # Negative feedback on an answer that no expert has judged. The join is
        # the point: an unread complaint and one that was read and dismissed are
        # different states, and only the first needs someone.
        reviewed = select(ExpertReview.target_id).where(
            ExpertReview.target_type == "qa_answer"
        )
        unreviewed = await db.scalar(
            select(func.count()).where(
                FeedbackRecord.target_type == "qa_answer",
                FeedbackRecord.rating_value.in_(
                    _NEGATIVE_VALUES
                ),
                FeedbackRecord.target_id.isnot(None),
                FeedbackRecord.target_id.notin_(reviewed),
            )
        )

        stale_sessions = await db.scalar(
            select(func.count(func.distinct(ActivityEvent.client_session_id))).where(
                ActivityEvent.occurred_at >= since,
                ActivityEvent.user_id.is_(None),
                ActivityEvent.client_session_id.isnot(None),
            )
        )

        # FoodScholar says so explicitly when it answers a question and then
        # fails to store it. The signal has been arriving since the first
        # release and appearing in no report and on no page.
        persist_failed = await db.scalar(
            select(func.count()).where(
                ActivityEvent.occurred_at >= since,
                ActivityEvent.event_type == "qa.persist_failed",
            )
        )

        # Asked and never answered. Not proof of a fault on its own — a
        # question can straddle the window edge — but a standing gap is people
        # who got nothing back.
        asked, answered = (
            await db.execute(
                select(
                    func.count().filter(ActivityEvent.event_type == "qa.ask"),
                    func.count().filter(ActivityEvent.event_type == "qa.answered"),
                ).where(ActivityEvent.occurred_at >= since)
            )
        ).one()

        # An endpoint that fails for most callers is the one thing here a user
        # cannot report, because it stops them before they reach the feedback
        # button.
        failing = (
            await db.execute(
                select(
                    ActivityEvent.route,
                    func.count(),
                    func.count().filter(ActivityEvent.status >= 500),
                )
                .where(
                    ActivityEvent.occurred_at >= since,
                    ActivityEvent.event_type == "http.request",
                    ActivityEvent.route.isnot(None),
                )
                .group_by(ActivityEvent.route)
                .having(func.count().filter(ActivityEvent.status >= 500) > 0)
                .order_by(func.count().filter(ActivityEvent.status >= 500).desc())
                .limit(1)
            )
        ).first()

        # A model nobody has priced makes the spend figure quietly partial.
        unpriced = await db.scalar(
            select(func.count()).where(
                LLMUsage.occurred_at >= since, LLMUsage.cost_usd.is_(None)
            )
        )

    if zero_total:
        items.append(
            {
                "key": "zero_result",
                "severity": "warning" if zero_total < 50 else "error",
                "count": int(zero_total),
                "title": f"{int(zero_total)} searches found nothing",
                "detail": (
                    f"{int(zero_distinct or 0)} distinct queries"
                    + (f", most often \u201c{worst[0]}\u201d ({int(worst[1])}\u00d7)" if worst else "")
                ),
                "action": "Review the gaps",
                "to": "/console/insights/queries",
            }
        )
    if untriaged:
        items.append(
            {
                "key": "untriaged_negative",
                "severity": "error",
                "count": int(untriaged),
                "title": f"{int(untriaged)} negative comments not yet read",
                "detail": f"{int(untriaged_all or 0)} pieces of feedback are still marked new",
                "action": "Open the inbox",
                "to": "/console/insights/feedback",
            }
        )
    if unreviewed:
        items.append(
            {
                "key": "unreviewed_answers",
                "severity": "warning",
                "count": int(unreviewed),
                "title": f"{int(unreviewed)} criticised answers have no expert verdict",
                "detail": "Someone said the answer was unhelpful and no expert has judged it",
                "action": "Review answers",
                "to": "/console/insights/qa?negative=1",
            }
        )
    if failing:
        route, requests, server_errors = failing
        items.append(
            {
                "key": "failing_route",
                "severity": "error",
                "count": int(server_errors),
                "title": f"{int(server_errors)} server errors on {route}",
                "detail": (
                    f"{_ratio(int(server_errors), int(requests))}% of "
                    f"{int(requests)} requests to this endpoint crashed"
                ),
                "action": "See service health",
                "to": "/console/insights/performance",
            }
        )
    if persist_failed:
        items.append(
            {
                "key": "qa_persist_failed",
                "severity": "error",
                "count": int(persist_failed),
                "title": f"{int(persist_failed)} answers were not saved",
                "detail": (
                    "FoodScholar answered the question and then failed to store "
                    "it, so it is missing from review and from the user's history."
                ),
                "action": "See Q&A",
                "to": "/console/insights/qa",
            }
        )
    unanswered = max(int(asked or 0) - int(answered or 0), 0)
    if unanswered and int(asked or 0) >= 10 and unanswered / int(asked) > 0.1:
        items.append(
            {
                "key": "unanswered_questions",
                "severity": "warning",
                "count": unanswered,
                "title": f"{unanswered} questions produced no answer",
                "detail": (
                    f"{int(asked)} asked, {int(answered)} answered. Some of the gap "
                    "is questions still in flight at the window edge."
                ),
                "action": "See Q&A",
                "to": "/console/insights/qa",
            }
        )
    if unpriced:
        items.append(
            {
                "key": "unpriced_models",
                "severity": "info",
                "count": int(unpriced),
                "title": f"{int(unpriced)} model calls could not be priced",
                "detail": (
                    "Their model has no rate, so their tokens are counted and "
                    "their cost is not. Add a rate under model pricing."
                ),
                "action": "See model usage",
                "to": "/console/insights/usage",
            }
        )
    if stale_sessions:
        items.append(
            {
                "key": "unattributed",
                "severity": "info",
                "count": int(stale_sessions),
                "title": f"{int(stale_sessions)} sessions are unattributed",
                "detail": (
                    "Activity from people who have not agreed to be named. Counted "
                    "in totals, absent from per-person views — expected under opt-in."
                ),
                "action": "See people",
                "to": "/console/insights/users",
            }
        )

    return {**window, "items": items}


# ----------------------------------------------------------------- queries --
async def trending_queries(*, days: int = 7, limit: int = 20, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """What people are searching for, and what is newly popular.

    "Rising" compares the window against the one before it. A query that ran
    twice yesterday and forty times today matters more than one that has run
    forty times a day for a month, and a raw top-N never shows it.
    """
    from sql import SearchQuery

    window = _window(days, since, until)
    since, previous_since = window.since, window.previous_since
    size = _clamp(limit, 20, 100)

    async with _report_session() as db:
        current = (
            await db.execute(
                select(
                    SearchQuery.query_hash,
                    func.min(SearchQuery.normalized_query).label("query"),
                    func.count().label("searches"),
                    func.count(func.distinct(SearchQuery.client_session_id)),
                    func.count().filter(SearchQuery.zero_result.is_(True)),
                )
                .where(
                    SearchQuery.occurred_at >= since,
                    SearchQuery.query_hash.isnot(None),
                )
                .group_by(SearchQuery.query_hash)
                .order_by(func.count().desc())
                .limit(size)
            )
        ).all()

        previous = dict(
            (
                await db.execute(
                    select(SearchQuery.query_hash, func.count())
                    .where(
                        SearchQuery.occurred_at >= previous_since,
                        SearchQuery.occurred_at < since,
                        SearchQuery.query_hash.isnot(None),
                    )
                    .group_by(SearchQuery.query_hash)
                )
            ).all()
        )

    top = []
    for query_hash, query, searches, sessions, zero in current:
        before = int(previous.get(query_hash, 0) or 0)
        top.append(
            {
                "query": query,
                "query_hash": query_hash,
                "searches": int(searches),
                "sessions": int(sessions or 0),
                "zero_result": int(zero or 0),
                "previous": before,
                # None rather than infinity for a query that is new this
                # window: "no previous data" is not "up 100%".
                "change_pct": (
                    None if before == 0 else round(((int(searches) - before) / before) * 100, 1)
                ),
                "is_new": before == 0,
            }
        )
    rising = sorted(
        (row for row in top if row["searches"] >= 3),
        key=lambda row: (row["change_pct"] is None, row["change_pct"] or 0),
        reverse=True,
    )[:10]
    return {**window, "top": top, "rising": rising}


async def zero_result_queries(*, days: int = 7, limit: int = 20,
    offset: int = 0, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Searches that found nothing — the catalogue's to-do list."""
    from sql import SearchQuery

    window = _window(days, since, until)
    size, start = _page(limit, offset, 20, 100)

    async with _report_session() as db:
        rows = (
            await db.execute(
                select(
                    func.min(SearchQuery.normalized_query),
                    func.count(),
                    func.count(func.distinct(SearchQuery.client_session_id)),
                    func.max(SearchQuery.occurred_at),
                    func.min(SearchQuery.surface),
                )
                .where(
                    SearchQuery.occurred_at >= window.since,
                    SearchQuery.zero_result.is_(True),
                    SearchQuery.query_hash.isnot(None),
                )
                .group_by(SearchQuery.query_hash)
                .order_by(func.count().desc())
                .limit(size)
                .offset(start)
            )
        ).all()

        total = await db.scalar(
            select(func.count(func.distinct(SearchQuery.query_hash))).where(
                SearchQuery.occurred_at.between(window.since, window.until),
                SearchQuery.zero_result.is_(True),
            )
        )

    return {
        **window,
        "total": int(total or 0),
        "offset": start,
        "limit": size,
        "queries": [
            {
                "query": query,
                "searches": int(count),
                "sessions": int(sessions or 0),
                "last_seen": last.isoformat() if last else None,
                "surface": surface,
            }
            for query, count, sessions, last, surface in rows
        ],
    }


# ------------------------------------------------------------- performance --
async def route_performance(*, days: int = 7, limit: int = 25,
    offset: int = 0, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Latency and error rate per route.

    `status` and `duration_ms` have been recorded on every request since the
    first release and read by nothing. They are the two figures that say
    whether the platform is healthy for the people using it, as opposed to
    healthy from the outside: a route that answers in eight seconds is up, and
    a route that 403s for everyone is up.

    Percentiles rather than an average, because an average latency hides the
    tail that people actually notice.
    """
    from sql import ActivityEvent

    window = _window(days, since, until)
    size, start = _page(limit, offset, 25, 100)
    requests_only = [
        ActivityEvent.occurred_at >= window.since,
        ActivityEvent.event_type == "http.request",
        ActivityEvent.route.isnot(None),
    ]

    async with _report_session() as db:
        rows = (
            await db.execute(
                select(
                    ActivityEvent.route,
                    ActivityEvent.app,
                    # Without the verb, `GET /recipes/{id}` and
                    # `DELETE /recipes/{id}` were one row, averaging a read
                    # against a write and hiding whichever was slower.
                    ActivityEvent.method,
                    func.count(),
                    func.count().filter(ActivityEvent.status >= 400),
                    func.count().filter(ActivityEvent.status >= 500),
                    func.percentile_disc(0.5)
                    .within_group(ActivityEvent.duration_ms)
                    .label("p50"),
                    func.percentile_disc(0.95)
                    .within_group(ActivityEvent.duration_ms)
                    .label("p95"),
                    func.max(ActivityEvent.duration_ms),
                )
                .where(*requests_only)
                .group_by(ActivityEvent.route, ActivityEvent.app, ActivityEvent.method)
                .order_by(func.count().desc())
                .limit(size)
                .offset(start)
            )
        ).all()

        by_status = (
            await db.execute(
                select(ActivityEvent.status, func.count())
                .where(*requests_only)
                .group_by(ActivityEvent.status)
                .order_by(ActivityEvent.status)
            )
        ).all()

    routes = [
        {
            "route": route,
            "app": app,
            "method": method,
            "requests": int(count),
            "errors": int(errors or 0),
            "server_errors": int(server or 0),
            "error_rate": _ratio(int(errors or 0), int(count)),
            "p50_ms": int(p50) if p50 is not None else None,
            "p95_ms": int(p95) if p95 is not None else None,
            "max_ms": int(worst) if worst is not None else None,
        }
        for route, app, method, count, errors, server, p50, p95, worst in rows
    ]
    return {
        **window,
        "routes": routes,
        # Ranked by what to look at first, not by traffic.
        # Keyed by verb and route together, so two entries for the same path
        # do not collide in a list the console renders by route.
        "slowest": sorted(
            (r for r in routes if r["p95_ms"] is not None),
            key=lambda r: r["p95_ms"],
            reverse=True,
        )[:10],
        "most_errors": sorted(
            (r for r in routes if r["errors"]),
            key=lambda r: (r["error_rate"], r["errors"]),
            reverse=True,
        )[:10],
        "by_status": [
            {"status": int(status) if status is not None else None, "count": int(n)}
            for status, n in by_status
        ],
    }


async def search_quality(*, days: int = 7, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """How well search is actually working, beyond "did it return rows".

    `relaxed` and `lexical_fallback` are recorded on every recipe search and
    have never been shown. A search that only returned results because the
    constraints were loosened looks identical to a good one in a hit count, and
    it is the clearest signal that the query understanding is producing
    unsatisfiable filters.
    """
    from sql import SearchQuery

    window = _window(days, since, until)
    scoped = [SearchQuery.occurred_at >= window.since]

    async with _report_session() as db:
        totals = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(SearchQuery.zero_result.is_(True)),
                    func.count().filter(SearchQuery.relaxed.is_(True)),
                    func.count().filter(SearchQuery.lexical_fallback.is_(True)),
                    func.percentile_disc(0.5)
                    .within_group(SearchQuery.latency_ms)
                    .label("p50"),
                    func.percentile_disc(0.95)
                    .within_group(SearchQuery.latency_ms)
                    .label("p95"),
                ).where(*scoped)
            )
        ).one()

        by_surface = (
            await db.execute(
                select(
                    SearchQuery.surface,
                    func.count(),
                    func.count().filter(SearchQuery.zero_result.is_(True)),
                    func.count().filter(SearchQuery.relaxed.is_(True)),
                    func.percentile_disc(0.95)
                    .within_group(SearchQuery.latency_ms)
                    .label("p95"),
                )
                .where(*scoped)
                .group_by(SearchQuery.surface)
                .order_by(func.count().desc())
            )
        ).all()

        # Queries that only worked after loosening. The catalogue has something
        # near enough, but the query understanding could not reach it.
        rescued = (
            await db.execute(
                select(
                    func.min(SearchQuery.normalized_query),
                    func.count(),
                )
                .where(*scoped, SearchQuery.relaxed.is_(True))
                .group_by(SearchQuery.query_hash)
                .order_by(func.count().desc())
                .limit(15)
            )
        ).all()

    total = int(totals[0] or 0)
    return {
        **window,
        "searches": total,
        "zero_result": int(totals[1] or 0),
        "zero_result_rate": _ratio(int(totals[1] or 0), total),
        "relaxed": int(totals[2] or 0),
        "relaxed_rate": _ratio(int(totals[2] or 0), total),
        "lexical_fallback": int(totals[3] or 0),
        "p50_ms": int(totals[4]) if totals[4] is not None else None,
        "p95_ms": int(totals[5]) if totals[5] is not None else None,
        "by_surface": [
            {
                "surface": surface,
                "searches": int(count),
                "zero_result": int(zero or 0),
                "zero_result_rate": _ratio(int(zero or 0), int(count)),
                "relaxed": int(relaxed or 0),
                "p95_ms": int(p95) if p95 is not None else None,
            }
            for surface, count, zero, relaxed, p95 in by_surface
        ],
        "rescued_by_relaxing": [
            {"query": query, "searches": int(count)} for query, count in rescued
        ],
    }


async def feedback_by_target(*, days: int = 30, limit: int = 25,
    offset: int = 0, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Which specific things draw complaints.

    Aggregate rates say the product is or is not liked. This says *what* is
    disliked — the recipe, the article, the answer — which is the version
    somebody can go and fix.
    """
    from sql import FeedbackRecord

    window = _window(days, since, until)
    size, start = _page(limit, offset, 25, 100)
    negative = FeedbackRecord.rating_value.in_(_NEGATIVE_VALUES)

    async with _report_session() as db:
        rows = (
            await db.execute(
                select(
                    FeedbackRecord.target_type,
                    FeedbackRecord.target_id,
                    FeedbackRecord.app,
                    func.count(),
                    func.count().filter(negative),
                    func.max(FeedbackRecord.occurred_at),
                )
                .where(
                    FeedbackRecord.occurred_at >= window.since,
                    FeedbackRecord.target_id.isnot(None),
                )
                .group_by(
                    FeedbackRecord.target_type,
                    FeedbackRecord.target_id,
                    FeedbackRecord.app,
                )
                .having(func.count().filter(negative) > 0)
                .order_by(func.count().filter(negative).desc())
                .limit(size)
                .offset(start)
            )
        ).all()

        total = await db.scalar(
            select(
                func.count(
                    func.distinct(
                        func.concat(FeedbackRecord.target_type, FeedbackRecord.target_id)
                    )
                )
            ).where(
                FeedbackRecord.occurred_at.between(window.since, window.until),
                FeedbackRecord.target_id.isnot(None),
            )
        )

    from analytics.people import resolve_titles

    titles = await resolve_titles(
        (target_type, target_id) for target_type, target_id, *_rest in rows
    )

    return {
        **window,
        "total": int(total or 0),
        "offset": start,
        "limit": size,
        "targets": [
            {
                "target_type": target_type,
                "target_id": target_id,
                # The dish, not its uuid. A curator cannot recognise
                # `960c01f9-9a7b-…`, and cannot tell two rows apart without
                # opening both.
                "title": titles.get(str(target_id) or ""),
                "app": app,
                "feedback": int(count),
                "negative": int(bad or 0),
                "negative_rate": _ratio(int(bad or 0), int(count)),
                "last_seen": last.isoformat() if last else None,
            }
            for target_type, target_id, app, count, bad, last in rows
        ],
    }


async def search_funnel(*, days: int = 7, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Search, then click, then open. Where people fall out.

    Uses the three client events already emitted. A high search count with few
    clicks is a results page that is not persuading anyone, which no count of
    searches alone reveals.
    """
    from sql import ActivityEvent

    window = _window(days, since, until)

    async def step(db, event_type):
        return (
            await db.execute(
                select(
                    func.count(),
                    func.count(func.distinct(ActivityEvent.client_session_id)),
                ).where(
                    ActivityEvent.occurred_at >= window.since,
                    ActivityEvent.event_type == event_type,
                )
            )
        ).one()

    async with _report_session() as db:
        searched = await step(db, "recipe.search")
        clicked = await step(db, "recipe.result_click")
        viewed = await step(db, "recipe.view")

    stages = [
        {"stage": "Searched", "events": int(searched[0] or 0), "sessions": int(searched[1] or 0)},
        {"stage": "Clicked a result", "events": int(clicked[0] or 0), "sessions": int(clicked[1] or 0)},
        {"stage": "Opened a recipe", "events": int(viewed[0] or 0), "sessions": int(viewed[1] or 0)},
    ]
    base = stages[0]["sessions"]
    for stage in stages:
        # Against the first stage, by sessions: one person searching six times
        # and clicking once is one person who got somewhere.
        stage["rate"] = _ratio(stage["sessions"], base)
    return {**window, "stages": stages}


# ------------------------------------------------------------------- users --
async def user_activity(
    *,
    days: int = 30,
    limit: int = 50,
    offset: int = 0,
    since: Optional[str] = None,
    until: Optional[str] = None,
) -> Dict[str, Any]:
    """Per-user activity and cost, for people whose consent allows naming them.

    Named and paged. The list was a bare top-fifty of opaque subjects with no
    way past it: an expert looking for one person could neither recognise them
    nor reach page two.
    """
    from sql import ActivityEvent, FeedbackRecord, LLMUsage, SearchQuery

    window = _window(days, since, until)
    since = window.since
    size = _clamp(limit, 50, 200)
    start = max(0, int(offset or 0))
    # How many people there are in total, so the table can say "50 of 214"
    # and offer a next page rather than ending in a silent truncation.
    total = 0

    async with _report_session() as db:
        rows = (
            await db.execute(
                select(
                    ActivityEvent.user_id,
                    func.count().label("events"),
                    func.count(func.distinct(ActivityEvent.client_session_id)),
                    func.min(ActivityEvent.occurred_at),
                    func.max(ActivityEvent.occurred_at),
                    func.count().filter(
                        ActivityEvent.event_type.in_(["qa.ask", "qa.answered"])
                    ),
                    func.count().filter(
                        ActivityEvent.event_type.in_(["chat.turn", "chat.message"])
                    ),
                    func.count().filter(ActivityEvent.event_type == "recipe.view"),
                    func.count().filter(ActivityEvent.event_type == "page.view"),
                )
                .where(
                    ActivityEvent.occurred_at >= since,
                    ActivityEvent.user_id.isnot(None),
                )
                .group_by(ActivityEvent.user_id)
                .order_by(func.count().desc())
                .limit(size)
            )
        ).all()

        total = await db.scalar(
            select(func.count(func.distinct(ActivityEvent.user_id))).where(
                ActivityEvent.occurred_at >= since,
                ActivityEvent.user_id.isnot(None),
            )
        )

        # Searches come from search_query, not from the `recipe.search` event.
        # Only the browser emits that event, so counting it here meant the
        # per-user "Searches" column and the overview's "Searches" tile were
        # two different measurements wearing one label: every SDK search, and
        # every catalogue, tools, autocomplete and parameter search the
        # services record, was missing from the per-user figure.
        searches = dict(
            (user_id, (int(n), int(zero or 0)))
            for user_id, n, zero in (
                await db.execute(
                    select(
                        SearchQuery.user_id,
                        func.count(),
                        func.count().filter(SearchQuery.zero_result),
                    )
                    .where(
                        SearchQuery.occurred_at >= since,
                        SearchQuery.user_id.isnot(None),
                    )
                    .group_by(SearchQuery.user_id)
                )
            ).all()
        )

        feedback_given = dict(
            (user_id, (int(n), int(bad or 0)))
            for user_id, n, bad in (
                await db.execute(
                    select(
                        FeedbackRecord.user_id,
                        func.count(),
                        func.count().filter(
                            FeedbackRecord.rating_value.in_(_NEGATIVE_VALUES)
                        ),
                    )
                    .where(
                        FeedbackRecord.occurred_at >= since,
                        FeedbackRecord.user_id.isnot(None),
                    )
                    .group_by(FeedbackRecord.user_id)
                )
            ).all()
        )

        costs = dict(
            [
                (user_id, (int(tokens or 0), float(cost or 0)))
                for user_id, tokens, cost in (
                    await db.execute(
                        select(
                            LLMUsage.user_id,
                            func.coalesce(func.sum(LLMUsage.total_tokens), 0),
                            func.coalesce(func.sum(LLMUsage.cost_usd), 0),
                        )
                        .where(
                            LLMUsage.occurred_at >= since,
                            LLMUsage.user_id.isnot(None),
                        )
                        .group_by(LLMUsage.user_id)
                    )
                ).all()
            ]
        )

        # Time is read from the same events, in one pass, rather than a
        # query per row: the table shows fifty people and the window
        # functions cost the same for all of them as for one.
        attention = await time_on_app(db, since, window.until)

    from analytics.people import resolve_people

    # One page's worth of names. Bounded by the page size and cached, so the
    # cost is a handful of Keycloak calls per page rather than per row per
    # render — and this table is the one place a name is the whole point.
    people = await resolve_people(row[0] for row in rows)

    return {
        **window,
        "total": int(total or 0),
        "offset": start,
        "limit": size,
        # Said once, here, so every surface showing these numbers can repeat
        # the same caveat instead of inventing its own.
        "time_basis": {
            "estimated": True,
            "idle_gap_minutes": IDLE_GAP_MINUTES,
            "tail_seconds": VISIT_TAIL_SECONDS,
            "note": ("time is read from event timestamps, not from when a tab "
                     "was open: a visit ends after "
                     f"{IDLE_GAP_MINUTES} minutes of silence"),
        },
        "users": [
            {
                "user_id": user_id,
                **{
                    k: v
                    for k, v in people.get(user_id or "", {}).items()
                    if k in ("display_name", "username", "household_name", "resolved")
                },
                "events": int(events),
                "sessions": int(sessions or 0),
                "first_seen": first.isoformat() if first else None,
                "last_seen": last.isoformat() if last else None,
                # Estimated, and named so: derived from event timestamps
                # rather than measured, because nothing records a closed tab.
                "seconds_active": attention.get(user_id or "", {}).get("seconds", 0),
                "visits": attention.get(user_id or "", {}).get("visits", 0),
                "time_by_app": attention.get(user_id or "", {}).get("by_app", {}),
                "questions_asked": int(questions or 0),
                "chat_turns": int(turns or 0),
                "recipes_viewed": int(viewed or 0),
                "page_views": int(pages or 0),
                "searches": searches.get(user_id, (0, 0))[0],
                "searches_with_no_results": searches.get(user_id, (0, 0))[1],
                "feedback_given": feedback_given.get(user_id, (0, 0))[0],
                "feedback_negative": feedback_given.get(user_id, (0, 0))[1],
                "total_tokens": costs.get(user_id, (0, 0.0))[0],
                "cost_usd": costs.get(user_id, (0, 0.0))[1],
                # Someone whose first event in the whole record falls inside
                # the window is new; the column is what makes a cohort read
                # possible without a second request.
                "is_new": bool(first and first >= since),
            }
            for user_id, events, sessions, first, last, questions, turns, viewed, pages in rows
        ],
    }


async def llm_usage_report(*, days: int = 30, limit: int = 50, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Tokens and cost, sliced the ways that get asked for.

    By user is the one Langfuse cannot answer: its metrics API dropped userId
    as a grouping dimension, which is why this table exists at all.

    Input and output tokens are reported apart as well as together. They are
    not interchangeable — output costs three to five times input on every
    provider here — so a single total is the one number from which cost cannot
    be reconstructed. Calls whose model has no known rate are counted and
    named, because a spend figure that silently omits them reads the same as a
    platform nobody used.
    """
    from sql import LLMUsage

    window = _window(days, since, until)
    since = window.since
    size = _clamp(limit, 50, 200)

    def totals(*group):
        return (
            select(
                *group,
                func.count(),
                func.coalesce(func.sum(LLMUsage.total_tokens), 0),
                func.coalesce(func.sum(LLMUsage.cost_usd), 0),
                func.coalesce(func.sum(LLMUsage.input_tokens), 0),
                func.coalesce(func.sum(LLMUsage.output_tokens), 0),
                func.count().filter(LLMUsage.cost_usd.is_(None)),
                func.percentile_disc(0.95).within_group(LLMUsage.latency_ms),
            )
            .where(LLMUsage.occurred_at >= since)
            .group_by(*group)
            .order_by(func.coalesce(func.sum(LLMUsage.cost_usd), 0).desc())
            .limit(size)
        )

    async with _report_session() as db:
        by_model = (await db.execute(totals(LLMUsage.model))).all()
        by_app = (await db.execute(totals(LLMUsage.app))).all()
        by_feature = (await db.execute(totals(LLMUsage.feature))).all()
        by_user = (
            await db.execute(totals(LLMUsage.user_id).where(LLMUsage.user_id.isnot(None)))
        ).all()
        by_provider = (await db.execute(totals(LLMUsage.provider))).all()
        # How much of the spend figure is real. An unpriced call still shows
        # its tokens; it just contributes nothing to the money, and a report
        # that does not say so is misleading rather than merely incomplete.
        coverage = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(LLMUsage.cost_usd.is_(None)),
                    func.coalesce(
                        func.sum(LLMUsage.total_tokens).filter(LLMUsage.cost_usd.is_(None)), 0
                    ),
                    func.count(func.distinct(LLMUsage.model)).filter(
                        LLMUsage.cost_usd.is_(None)
                    ),
                ).where(LLMUsage.occurred_at >= since)
            )
        ).one()
        unpriced_models = (
            await db.execute(
                select(LLMUsage.model, func.count())
                .where(LLMUsage.occurred_at >= since, LLMUsage.cost_usd.is_(None))
                .group_by(LLMUsage.model)
                .order_by(func.count().desc())
                .limit(20)
            )
        ).all()
        daily = (
            await db.execute(
                select(
                    func.date_trunc("day", LLMUsage.occurred_at).label("day"),
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0),
                    func.coalesce(func.sum(LLMUsage.cost_usd), 0),
                )
                .where(LLMUsage.occurred_at >= since)
                .group_by("day")
                .order_by("day")
            )
        ).all()

    def rows(result, key):
        return [
            {
                key: value,
                "calls": int(calls),
                "total_tokens": int(tokens or 0),
                "cost_usd": float(cost or 0),
                "input_tokens": int(inp or 0),
                "output_tokens": int(out or 0),
                "unpriced_calls": int(unpriced or 0),
                "p95_ms": int(p95) if p95 is not None else None,
            }
            for value, calls, tokens, cost, inp, out, unpriced, p95 in result
        ]

    calls = int(coverage[0] or 0)
    unpriced = int(coverage[1] or 0)

    return {
        **window,
        "by_model": rows(by_model, "model"),
        "by_app": rows(by_app, "app"),
        "by_feature": rows(by_feature, "feature"),
        "by_user": rows(by_user, "user_id"),
        "by_provider": rows(by_provider, "provider"),
        "pricing": {
            "calls": calls,
            "unpriced_calls": unpriced,
            # The honest headline: what share of the money figure is grounded.
            "priced_share": _ratio(calls - unpriced, calls),
            "unpriced_tokens": int(coverage[2] or 0),
            "unpriced_models": [
                {"model": model, "calls": int(n)} for model, n in unpriced_models
            ],
            "rates_as_of": _prices_as_of(),
        },
        "daily": [
            {
                "day": day.date().isoformat() if hasattr(day, "date") else str(day),
                "total_tokens": int(tokens or 0),
                "cost_usd": float(cost or 0),
            }
            for day, tokens, cost in daily
        ],
    }


# ---------------------------------------------------------------- feedback --
async def feedback_inbox(
    *,
    limit: int = 50,
    offset: int = 0,
    status: Optional[str] = None,
    app: Optional[str] = None,
    negative_only: bool = False,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Every surface's feedback in one triage list.

    Filterable by target so a curator opening one recipe can see what people
    said about *that* recipe. Without it the only route to a complaint was the
    platform-wide inbox, which is the wrong place to stand when the question is
    "is there anything wrong with this dish".
    """
    from sql import FeedbackRecord

    size, start = _clamp(limit, 50, 200), max(0, int(offset or 0))
    query = select(FeedbackRecord)
    if status:
        query = query.where(FeedbackRecord.status == status)
    if app:
        query = query.where(FeedbackRecord.app == app)
    if negative_only:
        query = query.where(
            FeedbackRecord.rating_value.in_(_NEGATIVE_VALUES)
        )
    if target_type:
        query = query.where(FeedbackRecord.target_type == target_type)
    if target_id:
        query = query.where(FeedbackRecord.target_id == str(target_id))

    async with _report_session() as db:
        total = await db.scalar(select(func.count()).select_from(query.subquery()))
        rows = (
            (
                await db.execute(
                    query.order_by(FeedbackRecord.occurred_at.desc())
                    .limit(size)
                    .offset(start)
                )
            )
            .scalars()
            .all()
        )
    return {
        "total": int(total or 0),
        "limit": size,
        "offset": start,
        "items": [row.to_dict() for row in rows],
    }


async def set_feedback_status(feedback_id: int, status: str) -> bool:
    """Move one feedback item through the triage workflow."""
    from sqlalchemy import update

    from sql import FeedbackRecord

    if status not in ("new", "triaged", "resolved"):
        raise ValueError("status must be new, triaged or resolved")
    async with _report_session() as db:
        result = await db.execute(
            update(FeedbackRecord.__table__)
            .where(FeedbackRecord.__table__.c.id == int(feedback_id))
            .values(status=status)
        )
        await db.commit()
    return bool(result.rowcount)


# ----------------------------------------------------------------- reviews --
async def record_review(
    *,
    reviewer_id: str,
    reviewer_name: Optional[str],
    target_type: str,
    target_id: str,
    verdict: str,
    notes: Optional[str] = None,
    tags: Optional[List[str]] = None,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record an expert's verdict, replacing their previous one on the same target.

    One verdict per reviewer per target: an expert revisiting a question is
    changing their mind, not adding a second opinion. A second expert's verdict
    is a separate row, which is the point.
    """
    from sqlalchemy.dialects.postgresql import insert

    from sql import ExpertReview

    table = ExpertReview.__table__
    values = {
        "reviewer_id": reviewer_id,
        "reviewer_name": reviewer_name,
        "target_type": target_type,
        "target_id": str(target_id),
        "verdict": verdict,
        "notes": notes,
        "tags": list(tags or []) or None,
        "request_id": request_id,
    }
    async with _report_session() as db:
        stmt = insert(table).values(**values)
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    table.c.reviewer_id,
                    table.c.target_type,
                    table.c.target_id,
                ],
                set_={
                    "verdict": verdict,
                    "notes": notes,
                    "tags": values["tags"],
                    "created_at": func.now(),
                },
            )
        )
        await db.commit()

    # Push the verdict to Langfuse as an annotation on the trace it is about.
    # After the commit, never before: the review is the record that matters and
    # a third-party outage must not be able to lose it. A failure here leaves
    # `langfuse_score_id` NULL, which is exactly what it meant before.
    values["langfuse_score_id"] = await _annotate_trace(
        target_type=target_type,
        target_id=str(target_id),
        request_id=request_id,
        verdict=verdict,
        notes=notes,
        reviewer_id=reviewer_id,
    )
    return values


#: An expert verdict as a number Langfuse can chart. Named verdicts are what
#: the console stores; a score has to be ordinal to be worth plotting.
_VERDICT_SCORES = {
    "correct": 1.0,
    "good": 1.0,
    "acceptable": 0.5,
    "partial": 0.5,
    "unclear": 0.5,
    "incorrect": 0.0,
    "wrong": 0.0,
    "harmful": -1.0,
}


async def _annotate_trace(
    *,
    target_type: str,
    target_id: str,
    request_id: Optional[str],
    verdict: str,
    notes: Optional[str],
    reviewer_id: str,
) -> Optional[str]:
    """Attach a verdict to its Langfuse trace, and store the score's id.

    The trace is found through the request that produced the answer: the model
    call recorded its own trace id against the same `request_id`, so the two
    join without anything having to carry a trace id around the platform.

    Never raises. Every failure path — no request id, no trace recorded,
    Langfuse switched off or unreachable — ends in the same place, which is the
    NULL this column has always held.
    """
    if not request_id:
        return None
    try:
        from backend.langfuse_read import LangfuseReadClient
        from sql import ExpertReview, LLMUsage

        async with _report_session() as db:
            trace_id = await db.scalar(
                select(LLMUsage.trace_id)
                .where(LLMUsage.request_id == request_id, LLMUsage.trace_id.isnot(None))
                .order_by(LLMUsage.occurred_at.desc())
                .limit(1)
            )
        if not trace_id:
            return None

        score_id = await LangfuseReadClient.push_score(
            trace_id=trace_id,
            name=f"expert_{target_type}",
            value=_VERDICT_SCORES.get(verdict.lower(), 0.5),
            comment=notes,
        )
        if not score_id:
            return None

        from sqlalchemy import update

        async with _report_session() as db:
            await db.execute(
                update(ExpertReview.__table__)
                .where(
                    ExpertReview.reviewer_id == reviewer_id,
                    ExpertReview.target_type == target_type,
                    ExpertReview.target_id == target_id,
                )
                .values(langfuse_score_id=score_id)
            )
            await db.commit()
        return score_id
    except Exception:
        logger.debug("analytics.annotate_trace_failed", exc_info=True)
        return None


async def list_reviews(
    *,
    limit: int = 50,
    offset: int = 0,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    reviewer_id: Optional[str] = None,
) -> Dict[str, Any]:
    from sql import ExpertReview

    size, start = _clamp(limit, 50, 200), max(0, int(offset or 0))
    query = select(ExpertReview)
    if target_type:
        query = query.where(ExpertReview.target_type == target_type)
    if target_id:
        query = query.where(ExpertReview.target_id == str(target_id))
    if reviewer_id:
        query = query.where(ExpertReview.reviewer_id == reviewer_id)

    async with _report_session() as db:
        total = await db.scalar(select(func.count()).select_from(query.subquery()))
        rows = (
            (
                await db.execute(
                    query.order_by(ExpertReview.created_at.desc())
                    .limit(size)
                    .offset(start)
                )
            )
            .scalars()
            .all()
        )
    return {
        "total": int(total or 0),
        "limit": size,
        "offset": start,
        "items": [row.to_dict() for row in rows],
    }


# --------------------------------------------------------- expert activity --
async def expert_activity(*, days: int = 30, limit: int = 100,
    offset: int = 0, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Who did what with their privileges.

    Read from the access trail (`analytics.privileged_access`), which neither
    the reader's consent nor any capture switch can thin out. Falls back to the
    activity events this used to be built from when the trail's table has not
    been created yet, and says which one it read.
    """
    from sql import PrivilegedAccess

    window = _window(days, since, until)
    size, start = _page(limit, offset, 100, 500)
    trail = PrivilegedAccess

    try:
        async with _report_session() as db:
            by_actor = (
                await db.execute(
                    select(
                        trail.actor_id,
                        trail.action,
                        func.count(),
                        func.max(trail.occurred_at),
                    )
                    .where(trail.occurred_at.between(window.since, window.until))
                    .group_by(trail.actor_id, trail.action)
                    .order_by(func.count().desc())
                )
            ).all()
            recent = (
                (
                    await db.execute(
                        select(trail)
                        .where(trail.occurred_at.between(window.since, window.until))
                        .order_by(trail.occurred_at.desc(), trail.id.desc())
                        .limit(size)
                        .offset(start)
                    )
                )
                .scalars()
                .all()
            )
        source = "privileged_access"
    except Exception:
        logger.warning("analytics.privileged_trail_unreadable_falling_back", exc_info=True)
        by_actor, recent = await _expert_activity_from_events(window, size, start)
        source = "event"

    return {
        **window,
        "source": source,
        "by_actor": [
            {
                "user_id": user_id,
                "action": action,
                "count": int(count),
                "last_seen": last.isoformat() if last else None,
            }
            for user_id, action, count, last in by_actor
        ],
        "recent": [row.to_dict() for row in recent],
    }


async def _expert_activity_from_events(window, size: int, start: int):
    """The pre-trail reading: `expert.*` / `admin.*` activity events."""
    from sql import ActivityEvent

    privileged = ActivityEvent.event_type.like("expert.%") | ActivityEvent.event_type.like(
        "admin.%"
    )
    async with _report_session() as db:
        by_actor = (
            await db.execute(
                select(
                    ActivityEvent.user_id,
                    ActivityEvent.event_type,
                    func.count(),
                    func.max(ActivityEvent.occurred_at),
                )
                .where(ActivityEvent.occurred_at >= window.since, privileged)
                .group_by(ActivityEvent.user_id, ActivityEvent.event_type)
                .order_by(func.count().desc())
            )
        ).all()
        recent = (
            (
                await db.execute(
                    select(ActivityEvent)
                    .where(ActivityEvent.occurred_at >= window.since, privileged)
                    .order_by(ActivityEvent.occurred_at.desc())
                    .limit(size)
                    .offset(start)
                )
            )
            .scalars()
            .all()
        )
    return by_actor, recent


# --------------------------------------------------------------- retention --
async def apply_retention(days: int) -> Dict[str, int]:
    """Delete activity older than the retention window.

    Deleted in batches so a first run against a year of data does not hold one
    long transaction and a table lock while it works.
    """
    from sqlalchemy import delete

    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY
    from sql import (
        ActivityEvent,
        ClientError,
        ClientSession,
        LLMUsage,
        SearchQuery,
        UIInteraction,
        WebVital,
    )

    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))
    removed: Dict[str, int] = {}
    batch = 10_000

    for model, column in (
        (ActivityEvent, ActivityEvent.occurred_at),
        (SearchQuery, SearchQuery.occurred_at),
        (LLMUsage, LLMUsage.occurred_at),
        # Real user monitoring. Clicks and vitals are by far the highest-volume
        # tables here, so they matter most to a retention run.
        (ClientError, ClientError.occurred_at),
        (UIInteraction, UIInteraction.occurred_at),
        (WebVital, WebVital.occurred_at),
        # Feedback and expert reviews are not deleted — a rating feeds
        # aggregates, and a verdict is the record of a judgement — but their
        # words and the person behind them are, below.
    ):
        table = model.__table__
        total = 0
        while True:
            async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
                ids = (
                    await db.execute(
                        select(table.c.id).where(column < cutoff).limit(batch)
                    )
                ).scalars().all()
                if not ids:
                    break
                result = await db.execute(delete(table).where(table.c.id.in_(ids)))
                await db.commit()
                total += result.rowcount or 0
            if len(ids) < batch:
                break
        removed[table.name] = total

    # Session rows have no `id` column, so they cannot go through the batched
    # loop above. Deleted by their own key, and only once nothing points at
    # them any more — a session whose errors are still within retention is
    # still the explanation for those errors.
    from sqlalchemy import delete as sql_delete

    total = 0
    while True:
        async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
            ids = (
                await db.execute(
                    select(ClientSession.session_id)
                    .where(ClientSession.last_seen_at < cutoff)
                    .limit(batch)
                )
            ).scalars().all()
            if not ids:
                break
            result = await db.execute(
                sql_delete(ClientSession.__table__).where(
                    ClientSession.__table__.c.session_id.in_(ids)
                )
            )
            await db.commit()
            total += result.rowcount or 0
        if len(ids) < batch:
            break
    removed["client_session"] = total

    # What used to be kept forever. Each step is its own transaction and a
    # failure is logged, not raised: one missing table must not stop the rest.
    from sqlalchemy import or_, update

    from sql import ErrorGroup, ExpertReview, FeedbackRecord, PrivilegedAccess

    steps = (
        # A rating keeps its value and target, so the trend and the per-recipe
        # counts stay right; the comment (up to 4000 characters, named for
        # anyone who consented) and the links to a person and a visit go.
        (
            "feedback",
            update(FeedbackRecord.__table__)
            .where(
                FeedbackRecord.occurred_at < cutoff,
                or_(
                    FeedbackRecord.comment.isnot(None),
                    FeedbackRecord.user_id.isnot(None),
                    FeedbackRecord.member_id.isnot(None),
                    FeedbackRecord.client_session_id.isnot(None),
                    FeedbackRecord.request_id.isnot(None),
                ),
            )
            .values(
                comment=None,
                user_id=None,
                member_id=None,
                client_session_id=None,
                request_id=None,
            ),
        ),
        # An expert's notes are about somebody's answer; the verdict stays.
        (
            "expert_review",
            update(ExpertReview.__table__)
            .where(
                ExpertReview.created_at < cutoff,
                or_(ExpertReview.notes.isnot(None), ExpertReview.reviewer_name.isnot(None)),
            )
            .values(notes=None, reviewer_name=None),
        ),
        # A failure nobody has seen within the retention period has no
        # occurrences left to explain.
        ("error_group", delete(ErrorGroup.__table__).where(ErrorGroup.last_seen_at < cutoff)),
    )
    for name, statement in steps:
        try:
            async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
                result = await db.execute(statement)
                await db.commit()
                removed[name] = int(result.rowcount or 0)
        except Exception:
            logger.warning("analytics.retention_step_failed table=%s", name, exc_info=True)
            removed[name] = -1

    # The access trail has its own, longer period (two years by default) and
    # a floor of one year that its own trigger enforces.
    audit_days = _audit_retention_days()
    audit_cutoff = datetime.now(timezone.utc) - timedelta(days=audit_days)
    try:
        async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
            result = await db.execute(
                delete(PrivilegedAccess.__table__).where(
                    PrivilegedAccess.occurred_at < audit_cutoff
                )
            )
            await db.commit()
            removed["privileged_access"] = int(result.rowcount or 0)
    except Exception:
        logger.warning("analytics.retention_step_failed table=privileged_access", exc_info=True)
        removed["privileged_access"] = -1
    return removed


def _audit_retention_days() -> int:
    """How long the access trail is kept. At least a year, two by default."""
    import os

    try:
        days = int(os.getenv("ANALYTICS_AUDIT_RETENTION_DAYS", "") or 730)
    except ValueError:
        days = 730
    return max(366, days)


def _timeline(rows: List[Any]) -> List[Dict[str, Any]]:
    """The ordered actions, each with the pause that preceded it.

    The gap matters more than the timestamp: a forty-second pause before a
    second search is somebody reading results and not finding what they wanted,
    and that is invisible in a list of times.
    """
    entries: List[Dict[str, Any]] = []
    previous = None
    for row in rows:
        gap = None
        if previous is not None and row.occurred_at is not None:
            gap = max(0, int((row.occurred_at - previous).total_seconds()))
        previous = row.occurred_at
        entries.append(
            {
                "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
                "event_type": row.event_type,
                "app": row.app,
                "route": row.route,
                "status": row.status,
                "duration_ms": row.duration_ms,
                "gap_seconds": gap,
                "props": row.props or {},
            }
        )
    return entries


# ----------------------------------------------------------------- helpers --
class _Window:
    """The reporting period, with the query bounds and the JSON view separated.

    Spreading raw datetimes into a response works until something in the chain
    stops encoding them; the `meta` form is what goes over the wire, and
    `previous_since` never does — it is an implementation detail of "rising".
    """

    __slots__ = ("days", "since", "until", "previous_since")

    def __init__(self, days: int, since: Optional[str] = None, until: Optional[str] = None):
        start = _parse_instant(since)
        end = _parse_instant(until)
        if start is not None or end is not None:
            # An explicit range wins. `days` becomes a description of the range
            # rather than its definition, so a caller that reads it back gets a
            # number consistent with the bounds it asked for.
            self.until = end or datetime.now(timezone.utc)
            self.since = start or (self.until - timedelta(days=max(1, int(days or 7))))
            if self.since > self.until:
                self.since, self.until = self.until, self.since
            span = self.until - self.since
            # Same ceiling as the day-based path, applied to the range itself
            # so an explicit `since` cannot ask for the whole table.
            if span > timedelta(days=365):
                self.since = self.until - timedelta(days=365)
                span = timedelta(days=365)
            self.days = max(1, round(span.total_seconds() / 86400))
        else:
            self.days = max(1, min(int(days or 7), 365))
            self.until = datetime.now(timezone.utc)
            self.since = self.until - timedelta(days=self.days)
        # "Rising" compares a window against one of the same length before it.
        self.previous_since = self.since - (self.until - self.since)

    def keys(self):
        return ("days", "since", "until")

    def __getitem__(self, key):
        if key == "days":
            return self.days
        if key == "since":
            return self.since.isoformat()
        if key == "until":
            return self.until.isoformat()
        raise KeyError(key)


#: How long a pause before somebody is taken to have stopped using an app.
#: Thirty minutes is the convention analytics tools settled on, and the
#: number matters less than saying it out loud: the figure is derived from
#: timestamps, so it depends entirely on where the visits are cut.
IDLE_GAP_MINUTES = 30

#: Credited to a visit for the time after its last event. Without it a visit
#: of one event lasts zero seconds, and somebody who opened a page and read
#: it for five minutes would show as having spent no time at all.
VISIT_TAIL_SECONDS = 30

#: Reading a visit out of event timestamps. Events are ordered per person per
#: app; a gap longer than the idle threshold starts a new visit; a visit
#: lasts from its first event to its last.
#:
#: Every parameter is cast explicitly. SQLAlchemy Core adds the casts itself,
#: but a raw `text()` does not, and asyncpg prepares statements — so `:until`,
#: which appears only in `IS NULL` and a comparison, had no type it could
#: infer and the whole report returned 500 with
#: `could not determine data type of parameter $2`.
_TIME_ON_APP_SQL = """
WITH ordered AS (
    SELECT user_id, app, occurred_at,
           LAG(occurred_at) OVER (
               PARTITION BY user_id, app ORDER BY occurred_at) AS previous
    FROM analytics.event
    WHERE user_id IS NOT NULL
      AND occurred_at >= CAST(:since AS timestamptz)
      AND (CAST(:until AS timestamptz) IS NULL
           OR occurred_at < CAST(:until AS timestamptz))
), marked AS (
    SELECT user_id, app, occurred_at,
           CASE WHEN previous IS NULL
                     OR occurred_at - previous
                        > make_interval(mins => CAST(:gap AS integer))
                THEN 1 ELSE 0 END AS starts_visit
    FROM ordered
), visits AS (
    SELECT user_id, app, occurred_at,
           SUM(starts_visit) OVER (
               PARTITION BY user_id, app ORDER BY occurred_at) AS visit
    FROM marked
), spans AS (
    SELECT user_id, app, visit,
           EXTRACT(EPOCH FROM (MAX(occurred_at) - MIN(occurred_at))) AS seconds
    FROM visits GROUP BY user_id, app, visit
)
SELECT user_id, app,
       SUM(seconds) + COUNT(*) * CAST(:tail AS integer) AS seconds,
       COUNT(*) AS visits
FROM spans GROUP BY user_id, app
"""


async def time_on_app(
    db, since: datetime, until: Optional[datetime] = None
) -> Dict[str, Dict[str, Any]]:
    """Estimated time each person spent in each app.

    Derived, and worth saying so wherever it is shown: nothing records when
    somebody closes a tab, so this reads visits out of the events they
    produced. A visit runs from its first event to its last, ends after
    `IDLE_GAP_MINUTES` of silence, and is credited a little tail for the
    reading somebody does after their last click.

    It therefore undercounts time spent reading one page and overcounts a tab
    left open beside an active one. It is an estimate of attention, not a
    measurement of presence.
    """
    from sqlalchemy import text

    rows = (
        await db.execute(
            text(_TIME_ON_APP_SQL),
            {"since": since, "until": until,
             "gap": IDLE_GAP_MINUTES, "tail": VISIT_TAIL_SECONDS},
        )
    ).all()

    per_user: Dict[str, Dict[str, Any]] = {}
    for user_id, app, seconds, visits in rows:
        entry = per_user.setdefault(
            user_id, {"seconds": 0, "visits": 0, "by_app": {}})
        seconds = int(seconds or 0)
        entry["by_app"][app or "unknown"] = {
            "seconds": seconds, "visits": int(visits or 0)}
        entry["seconds"] += seconds
        entry["visits"] += int(visits or 0)
    return per_user


def _window(
    days: int, since: Optional[str] = None, until: Optional[str] = None
) -> "_Window":
    return _Window(days, since, until)


def _parse_instant(raw: Optional[str]) -> Optional[datetime]:
    """An ISO-8601 bound from a query string, or None.

    Bad input is ignored rather than rejected: a malformed `since` falls back
    to the day count, which is a working report rather than an error page. A
    naive timestamp is read as UTC, because every stored time is UTC and
    guessing a local zone here would silently shift the whole window.
    """
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _clamp(value: Optional[int], default: int, maximum: int) -> int:
    try:
        size = int(value) if value is not None else default
    except (TypeError, ValueError):
        size = default
    return max(1, min(size, maximum))


def _prices_as_of() -> str:
    from analytics.pricing import PRICES_AS_OF

    return PRICES_AS_OF


def _page(limit: Optional[int], offset: Optional[int], default: int, maximum: int):
    """One page's bounds, and the fields a caller needs to render a pager.

    Every list report capped itself with a LIMIT and said nothing about it, so
    a table showing twenty-five rows and a table showing all twenty-five rows
    looked identical — and there was no way to reach row twenty-six. This gives
    each of them the same three fields, so the console can page them the same
    way rather than each page inventing its own.
    """
    size = _clamp(limit, default, maximum)
    try:
        start = max(0, int(offset or 0))
    except (TypeError, ValueError):
        start = 0
    return size, min(start, MAX_OFFSET)


def _ratio(part: int, whole: int) -> float:
    return round((part / whole) * 100, 1) if whole else 0.0


# ------------------------------------------------------------- engagement --
async def engagement_patterns(*, days: int = 30, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """When people use the platform, and whether they come back.

    Three questions a count of events cannot answer. *When* decides when a
    deploy is cheap and when a slow endpoint is felt. *Coming back* is the only
    honest read on whether the product is useful, because a first visit measures
    marketing and a second measures the product. *How much per visit* separates
    a hundred people glancing once from ten people working seriously.
    """
    from sqlalchemy import Integer, cast, distinct, extract

    from sql import ActivityEvent

    window = _window(days, since, until)
    in_window = ActivityEvent.occurred_at.between(window.since, window.until)

    async with _report_session() as db:
        hour = cast(extract("hour", ActivityEvent.occurred_at), Integer)
        by_hour = (
            await db.execute(
                select(
                    hour,
                    func.count(),
                    func.count(distinct(ActivityEvent.client_session_id)),
                )
                .where(in_window)
                .group_by(hour)
                .order_by(hour)
            )
        ).all()

        # PostgreSQL's dow is 0=Sunday. Kept as the raw number here and named
        # once, below, rather than in every caller.
        dow = cast(extract("dow", ActivityEvent.occurred_at), Integer)
        by_weekday = (
            await db.execute(
                select(
                    dow,
                    func.count(),
                    func.count(distinct(ActivityEvent.client_session_id)),
                )
                .where(in_window)
                .group_by(dow)
                .order_by(dow)
            )
        ).all()

        # Actions per session, as a distribution rather than a mean: an average
        # of 4 hides both "everyone does 4" and "most do 1 and one did 300",
        # which call for opposite responses.
        per_session = (
            select(func.count().label("actions"))
            .where(in_window, ActivityEvent.client_session_id.isnot(None))
            .group_by(ActivityEvent.client_session_id)
            .subquery()
        )
        depth = (
            await db.execute(
                select(
                    func.count(),
                    func.percentile_disc(0.5).within_group(per_session.c.actions),
                    func.percentile_disc(0.9).within_group(per_session.c.actions),
                    func.max(per_session.c.actions),
                    func.count().filter(per_session.c.actions == 1),
                    func.count().filter(per_session.c.actions.between(2, 5)),
                    func.count().filter(per_session.c.actions.between(6, 20)),
                    func.count().filter(per_session.c.actions > 20),
                ).select_from(per_session)
            )
        ).one()

        # Returning vs new, against the whole record and not just this window:
        # someone whose first-ever event predates the window is a returning
        # user even if the window is the only place they appear.
        first_seen = (
            select(
                ActivityEvent.user_id.label("user_id"),
                func.min(ActivityEvent.occurred_at).label("first_seen"),
            )
            .where(ActivityEvent.user_id.isnot(None))
            .group_by(ActivityEvent.user_id)
            .subquery()
        )
        active = (
            select(distinct(ActivityEvent.user_id).label("user_id"))
            .where(in_window, ActivityEvent.user_id.isnot(None))
            .subquery()
        )
        cohorts = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(first_seen.c.first_seen >= window.since),
                ).select_from(
                    active.join(first_seen, active.c.user_id == first_seen.c.user_id)
                )
            )
        ).one()

    sessions_total = int(depth[0] or 0)
    identified = int(cohorts[0] or 0)
    new_users = int(cohorts[1] or 0)

    return {
        **window,
        "by_hour": [
            {"hour": int(h), "events": int(n), "sessions": int(s)}
            for h, n, s in by_hour
        ],
        "by_weekday": [
            {"weekday": int(d), "label": _WEEKDAYS[int(d) % 7], "events": int(n), "sessions": int(s)}
            for d, n, s in by_weekday
        ],
        "busiest_hour": (
            max(by_hour, key=lambda row: row[1])[0] if by_hour else None
        ),
        "session_depth": {
            "sessions": sessions_total,
            "median_actions": int(depth[1]) if depth[1] is not None else None,
            "p90_actions": int(depth[2]) if depth[2] is not None else None,
            "max_actions": int(depth[3]) if depth[3] is not None else None,
            "buckets": [
                {"label": "1 action", "sessions": int(depth[4] or 0)},
                {"label": "2-5", "sessions": int(depth[5] or 0)},
                {"label": "6-20", "sessions": int(depth[6] or 0)},
                {"label": "21+", "sessions": int(depth[7] or 0)},
            ],
            # A session of one action is someone who arrived and left.
            "bounce_rate": _ratio(int(depth[4] or 0), sessions_total),
        },
        "retention": {
            # Only counts people who can be named at all: under opt-in consent
            # this is a subset of activity, and calling it "users" without
            # saying so would understate the platform.
            "identified_users": identified,
            "new_users": new_users,
            "returning_users": max(identified - new_users, 0),
            "returning_rate": _ratio(max(identified - new_users, 0), identified),
        },
    }


_WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


# ---------------------------------------------------------------- content --
async def content_report(*, days: int = 7, limit: int = 20, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """What the answers, chats and pages themselves look like.

    Every event carries a `props` object and, until this, nothing ever read
    one — the richest thing the platform records was also the only thing no
    report touched. FoodScholar stamps each answer with its mode, language,
    whether retrieval ran and whether the cache was hit; FoodChat stamps each
    turn with the intent it classified and how long it took; the browser stamps
    each navigation with its path. All of that was going into a column and
    staying there.
    """
    from sql import ActivityEvent

    window = _window(days, since, until)
    size = _clamp(limit, 20, 100)
    in_window = ActivityEvent.occurred_at.between(window.since, window.until)

    def prop(key: str):
        return ActivityEvent.props[key].astext

    async def top_by(db, event_type: str, key: str, cap: int = 12):
        value = prop(key)
        rows = (
            await db.execute(
                select(value, func.count())
                .where(in_window, ActivityEvent.event_type == event_type, value.isnot(None))
                .group_by(value)
                .order_by(func.count().desc())
                .limit(cap)
            )
        ).all()
        return [{"value": v, "count": int(n)} for v, n in rows]

    async with _report_session() as db:
        answered = ActivityEvent.event_type == "qa.answered"
        # FoodScholar reports confidence as a word — "high", "medium", "low" —
        # on some paths and as a number on others. Casting the word to NUMERIC
        # failed the whole report. Only values that look numeric are averaged;
        # the words get their own distribution below, which is the more
        # useful reading of them anyway.
        numeric = r"^-?[0-9]+(\.[0-9]+)?$"
        qa = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(prop("cache_hit").in_(("true", "True"))),
                    func.count().filter(prop("rag_enabled").in_(("true", "True"))),
                    func.avg(func.cast(prop("confidence"), Numeric)).filter(
                        prop("confidence").op("~")(numeric)
                    ),
                    func.avg(func.cast(prop("articles_consulted"), Numeric)).filter(
                        prop("articles_consulted").op("~")(numeric)
                    ),
                ).where(in_window, answered)
            )
        ).one()
        qa_confidence_words = await top_by(db, "qa.answered", "confidence")

        qa_modes = await top_by(db, "qa.answered", "mode")
        qa_languages = await top_by(db, "qa.answered", "language")
        qa_models = await top_by(db, "qa.answered", "model")

        # Asked versus answered. Every question that produced no answer event
        # is a person who got nothing, and no report has ever counted them.
        asked = (
            await db.execute(
                select(func.count()).where(in_window, ActivityEvent.event_type == "qa.ask")
            )
        ).scalar() or 0
        persist_failed = (
            await db.execute(
                select(func.count()).where(
                    in_window, ActivityEvent.event_type == "qa.persist_failed"
                )
            )
        ).scalar() or 0

        chat_intents = await top_by(db, "chat.turn", "intent")
        chat_latency = (
            await db.execute(
                select(
                    func.count(),
                    func.percentile_disc(0.5).within_group(
                        func.cast(prop("latency_ms"), Numeric)
                    ),
                    func.percentile_disc(0.95).within_group(
                        func.cast(prop("latency_ms"), Numeric)
                    ),
                ).where(
                    in_window,
                    ActivityEvent.event_type == "chat.turn",
                    prop("latency_ms").isnot(None),
                )
            )
        ).one()

        path = prop("path")
        pages = (
            await db.execute(
                select(
                    path,
                    func.count(),
                    func.count(func.distinct(ActivityEvent.client_session_id)),
                )
                .where(in_window, ActivityEvent.event_type == "page.view", path.isnot(None))
                .group_by(path)
                .order_by(func.count().desc())
                .limit(size)
            )
        ).all()

        # Where people land. A page.view with no referring route is an entry
        # point — the door people actually come in through.
        entries = (
            await db.execute(
                select(path, func.count())
                .where(
                    in_window,
                    ActivityEvent.event_type == "page.view",
                    path.isnot(None),
                    prop("from").is_(None),
                )
                .group_by(path)
                .order_by(func.count().desc())
                .limit(10)
            )
        ).all()

        search_cache = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(prop("from_cache").in_(("true", "True"))),
                ).where(in_window, ActivityEvent.event_type == "recipe.search")
            )
        ).one()

    answers = int(qa[0] or 0)
    chat_turns = int(chat_latency[0] or 0)
    searches = int(search_cache[0] or 0)

    return {
        **window,
        "qa": {
            "asked": int(asked),
            "answered": answers,
            # Not necessarily a bug — a question can be asked and answered
            # either side of the window boundary — but a persistent gap is
            # people whose question died somewhere.
            "unanswered": max(int(asked) - answers, 0),
            "answer_rate": _ratio(answers, int(asked)),
            "persist_failed": int(persist_failed),
            "cache_hits": int(qa[1] or 0),
            "cache_hit_rate": _ratio(int(qa[1] or 0), answers),
            "with_retrieval": int(qa[2] or 0),
            "retrieval_rate": _ratio(int(qa[2] or 0), answers),
            "avg_confidence": round(float(qa[3]), 3) if qa[3] is not None else None,
            # The word-valued confidence, as a distribution. Where the service
            # says "high" rather than 0.8 this is the only reading there is.
            "by_confidence": [
                row for row in qa_confidence_words
                if not re.match(numeric, str(row["value"]))
            ],
            "avg_articles": round(float(qa[4]), 1) if qa[4] is not None else None,
            "by_mode": qa_modes,
            "by_language": qa_languages,
            "by_model": qa_models,
        },
        "chat": {
            "turns": chat_turns,
            "by_intent": chat_intents,
            "p50_ms": int(chat_latency[1]) if chat_latency[1] is not None else None,
            "p95_ms": int(chat_latency[2]) if chat_latency[2] is not None else None,
        },
        "pages": [
            {"path": p, "views": int(n), "sessions": int(s)} for p, n, s in pages
        ],
        "entry_pages": [{"path": p, "sessions": int(n)} for p, n in entries],
        "search_cache": {
            "searches": searches,
            "from_cache": int(search_cache[1] or 0),
            "cache_hit_rate": _ratio(int(search_cache[1] or 0), searches),
        },
    }


# --------------------------------------------------------------- feedback --
async def feedback_quality(*, days: int = 30, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Feedback as a measurement, not an inbox.

    The inbox answers "what did people say"; this answers "is it getting
    better". Three things were being recorded and never read: the numeric score
    behind a star rating, the reason category behind a complaint, and the scale
    the rating was given on. That last one matters more than it sounds — the
    single negative-feedback rate on the overview pools thumbs-down, a one-star
    likert and an A/B preference, and an A/B preference can never be negative,
    so preference votes were quietly diluting the complaint rate.
    """
    from sql import FeedbackRecord

    window = _window(days, since, until)
    in_window = FeedbackRecord.occurred_at.between(window.since, window.until)
    negative = FeedbackRecord.rating_value.in_(_NEGATIVE_VALUES)

    async with _report_session() as db:
        by_kind = (
            await db.execute(
                select(
                    FeedbackRecord.rating_kind,
                    func.count(),
                    func.count().filter(negative),
                    func.avg(FeedbackRecord.rating_value_num),
                )
                .where(in_window)
                .group_by(FeedbackRecord.rating_kind)
                .order_by(func.count().desc())
            )
        ).all()

        reasons = (
            await db.execute(
                select(
                    FeedbackRecord.reason,
                    func.count(),
                    func.count().filter(negative),
                )
                .where(in_window, FeedbackRecord.reason.isnot(None))
                .group_by(FeedbackRecord.reason)
                .order_by(func.count().desc())
                .limit(20)
            )
        ).all()

        by_source = (
            await db.execute(
                select(FeedbackRecord.source, func.count())
                .where(in_window)
                .group_by(FeedbackRecord.source)
            )
        ).all()

        day = func.date_trunc("day", FeedbackRecord.occurred_at)
        daily = (
            await db.execute(
                select(
                    day,
                    func.count(),
                    func.count().filter(negative),
                    func.avg(FeedbackRecord.rating_value_num),
                )
                .where(in_window)
                .group_by(day)
                .order_by(day)
            )
        ).all()

        # The score, on its own scale. Averaging a thumbs-up with a four-star
        # would produce a number that means nothing, so this is likert only.
        scored = (
            await db.execute(
                select(
                    func.count(),
                    func.avg(FeedbackRecord.rating_value_num),
                    func.percentile_disc(0.5).within_group(
                        FeedbackRecord.rating_value_num
                    ),
                ).where(
                    in_window,
                    FeedbackRecord.rating_kind == "likert5",
                    FeedbackRecord.rating_value_num.isnot(None),
                )
            )
        ).one()

        backlog = (
            await db.execute(
                select(FeedbackRecord.status, func.count())
                .where(in_window)
                .group_by(FeedbackRecord.status)
            )
        ).all()

        # How long an untriaged complaint has been sitting. A backlog count
        # says how much; this says how bad.
        oldest = (
            await db.execute(
                select(func.min(FeedbackRecord.occurred_at)).where(
                    FeedbackRecord.status == "new", negative
                )
            )
        ).scalar()

    return {
        **window,
        "by_kind": [
            {
                "rating_kind": kind,
                "feedback": int(count),
                "negative": int(bad or 0),
                # Per scale, so an A/B preference no longer dilutes the rate
                # for the scales on which a complaint is possible.
                "negative_rate": _ratio(int(bad or 0), int(count)),
                "can_be_negative": kind in _NEGATABLE_KINDS,
                "avg_score": round(float(avg), 2) if avg is not None else None,
            }
            for kind, count, bad, avg in by_kind
        ],
        "reasons": [
            {"reason": reason, "count": int(n), "negative": int(bad or 0)}
            for reason, n, bad in reasons
        ],
        "by_source": [{"source": src or "ui", "count": int(n)} for src, n in by_source],
        "daily": [
            {
                "day": d.date().isoformat(),
                "feedback": int(n),
                "negative": int(bad or 0),
                "avg_score": round(float(avg), 2) if avg is not None else None,
            }
            for d, n, bad, avg in daily
        ],
        "score": {
            "responses": int(scored[0] or 0),
            "mean": round(float(scored[1]), 2) if scored[1] is not None else None,
            "median": float(scored[2]) if scored[2] is not None else None,
            "scale": "1-5",
        },
        "backlog": [{"status": s or "new", "count": int(n)} for s, n in backlog],
        "oldest_untriaged": oldest.isoformat() if oldest else None,
    }


#: Rating kinds on which a complaint is even expressible. `ab` records which of
#: two options someone preferred; neither answer is negative.
_NEGATABLE_KINDS = ("thumbs", "likert5", "helpful")


# ----------------------------------------------------------- search facets --
async def search_filters(*, days: int = 30, limit: int = 20, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Which filters people apply, and which combinations find nothing.

    `search_query.filters` has been written in full since the first release and
    read by nothing. A facet that nobody touches is UI to remove; a facet that
    correlates with an empty result page is a catalogue gap with a name on it.
    """
    from sqlalchemy import String, cast

    from sql import SearchQuery

    window = _window(days, since, until)
    size = _clamp(limit, 20, 100)
    in_window = SearchQuery.occurred_at.between(window.since, window.until)

    # How many facets one search carried. Used to tell a filtered search from a
    # bare one, and to average how many people apply at once.
    #
    # A correlated subquery over `jsonb_object_keys` rather than
    # `jsonb_path_query_array`: that function's second argument is `jsonpath`,
    # and a bound parameter arrives as `character varying`, so Postgres finds
    # no matching signature and the whole report 500s. Counting keys needs no
    # jsonpath at all.
    facet_count = (
        select(func.count())
        .select_from(func.jsonb_object_keys(SearchQuery.filters).alias("k"))
        .scalar_subquery()
    )

    async with _report_session() as db:
        # One row per key, so a search carrying three facets counts once
        # against each of them.
        #
        # Expanded in the select list of a subquery, which is the one form of
        # this that works without ceremony. A set-returning function in the
        # FROM clause needs LATERAL to see the table's own column, and even
        # then SQLAlchemy renders the alias without a column name — the
        # resulting `anon_1.facet does not exist` names the symptom and not
        # the cause. Postgres expands a set-returning function in the select
        # list directly, so this needs neither.
        expanded = (
            select(
                func.jsonb_object_keys(SearchQuery.filters).label("facet"),
                SearchQuery.zero_result.label("zero_result"),
            )
            .where(in_window)
            .subquery()
        )
        rows = (
            await db.execute(
                select(
                    expanded.c.facet,
                    func.count(),
                    func.count().filter(expanded.c.zero_result),
                )
                .group_by(expanded.c.facet)
                .order_by(func.count().desc())
                .limit(size)
            )
        ).all()

        breadth = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(facet_count == 0),
                    func.avg(facet_count).filter(facet_count > 0),
                ).where(in_window)
            )
        ).one()

        # The whole point of keeping two result counts: a search that found
        # nothing on the first pass and something after relaxing is a near
        # miss, not a miss, and the two have never been told apart.
        recovery = (
            await db.execute(
                select(
                    func.count().filter(SearchQuery.result_count_first_pass == 0),
                    func.count().filter(
                        (SearchQuery.result_count_first_pass == 0)
                        & (SearchQuery.result_count_final > 0)
                    ),
                    func.count().filter(SearchQuery.zero_result),
                ).where(in_window, SearchQuery.result_count_first_pass.isnot(None))
            )
        ).one()

        # The exact filter object, as text, for the combinations that keep
        # coming back empty. A facet-by-facet rate cannot show that it is
        # *vegan plus under-20-minutes* that has nothing behind it.
        combo = cast(SearchQuery.filters, String)
        combos = (
            await db.execute(
                select(combo, func.count())
                .where(in_window, facet_count > 0, SearchQuery.zero_result)
                .group_by(combo)
                .order_by(func.count().desc())
                .limit(10)
            )
        ).all()

    total = int(breadth[0] or 0)
    unfiltered = int(breadth[1] or 0)
    empty_first = int(recovery[0] or 0)

    return {
        **window,
        "facets": [
            {
                "facet": name,
                "searches": int(n),
                "zero_result": int(bad or 0),
                "zero_result_rate": _ratio(int(bad or 0), int(n)),
            }
            for name, n, bad in rows
        ],
        "searches": total,
        "unfiltered": unfiltered,
        "filtered_rate": _ratio(total - unfiltered, total),
        "avg_facets_when_filtered": (
            round(float(breadth[2]), 1) if breadth[2] is not None else None
        ),
        "recovery": {
            "empty_first_pass": empty_first,
            "rescued": int(recovery[1] or 0),
            "recovery_rate": _ratio(int(recovery[1] or 0), empty_first),
            "true_misses": int(recovery[2] or 0),
        },
        "empty_combinations": [
            {"filters": combo, "searches": int(n)} for combo, n in combos
        ],
    }


# ----------------------------------------------------------------- audience --
async def audience_breakdown(*, days: int = 30, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """Who is calling, in what language, from what.

    Three columns recorded on every event and read by nothing: the client that
    sent it, the roles the caller held, and the locale the interface was in.
    For a trilingual product the language split is not a curiosity, and "how
    much of our traffic is the SDK rather than the browser" was unanswerable.
    """
    from sqlalchemy import distinct, func as sqlfunc

    from sql import ActivityEvent

    window = _window(days, since, until)
    in_window = ActivityEvent.occurred_at.between(window.since, window.until)

    async def group(db, column):
        rows = (
            await db.execute(
                select(
                    column,
                    func.count(),
                    func.count(distinct(ActivityEvent.client_session_id)),
                )
                .where(in_window)
                .group_by(column)
                .order_by(func.count().desc())
                .limit(25)
            )
        ).all()
        return [
            {"value": v, "events": int(n), "sessions": int(s)} for v, n, s in rows
        ]

    async with _report_session() as db:
        by_client = await group(db, ActivityEvent.client)
        by_locale = await group(db, ActivityEvent.locale)

        # Where traffic with no client label comes from. "Unattributed" alone
        # was a fifth of all activity and no way to find out what it was; the
        # route and event type say whether it is a page of ours that forgot
        # its headers, an old SDK, or somebody else entirely.
        route = sqlfunc.coalesce(ActivityEvent.route, ActivityEvent.event_type)
        unlabelled = (
            await db.execute(
                select(route, ActivityEvent.event_type, sqlfunc.count())
                .where(in_window, ActivityEvent.client.is_(None))
                .group_by(route, ActivityEvent.event_type)
                .order_by(sqlfunc.count().desc())
                .limit(15)
            )
        ).all()

        # roles is a text[]; unnest so one event held by an expert counts once
        # against "expert" rather than once against the whole array. Expanded
        # in a subquery rather than joined laterally in place — the aggregate
        # needs the user id alongside the role, and a subquery keeps both
        # visible without a correlation Postgres has to be told about.
        expanded = (
            select(
                sqlfunc.unnest(ActivityEvent.roles).label("role"),
                ActivityEvent.user_id.label("user_id"),
            )
            .where(in_window, ActivityEvent.roles.isnot(None))
            .subquery()
        )
        by_role = (
            await db.execute(
                select(
                    expanded.c.role,
                    func.count(distinct(expanded.c.user_id)),
                    func.count(),
                )
                .group_by(expanded.c.role)
                .order_by(func.count().desc())
                .limit(25)
            )
        ).all()

        guests = (
            await db.execute(
                select(
                    func.count().filter(ActivityEvent.is_guest),
                    func.count().filter(~ActivityEvent.is_guest),
                    func.count(distinct(ActivityEvent.household_id)),
                ).where(in_window)
            )
        ).one()

        # occurred_at is the client's clock, received_at is ours. A large gap
        # is a wrong device clock or a batch that sat in a closed laptop, and
        # both change how a timeline should be read.
        skew = (
            await db.execute(
                select(
                    func.count().filter(
                        func.abs(
                            func.extract(
                                "epoch", ActivityEvent.received_at - ActivityEvent.occurred_at
                            )
                        )
                        > 300
                    ),
                    func.max(
                        func.abs(
                            func.extract(
                                "epoch", ActivityEvent.received_at - ActivityEvent.occurred_at
                            )
                        )
                    ),
                ).where(in_window, ActivityEvent.received_at.isnot(None))
            )
        ).one()

    return {
        **window,
        "by_client": by_client,
        "unattributed_routes": [
            {"route": r, "event_type": t, "events": int(n)} for r, t, n in unlabelled
        ],
        "by_locale": by_locale,
        "by_role": [
            {"role": r, "users": int(u), "events": int(n)} for r, u, n in by_role
        ],
        "guest_events": int(guests[0] or 0),
        "signed_in_events": int(guests[1] or 0),
        "households": int(guests[2] or 0),
        "clock_skew": {
            # Not a fault to act on unless it is large or growing; it is here
            # so a timeline that looks impossible has an explanation.
            "events_over_5min": int(skew[0] or 0),
            "worst_seconds": int(skew[1]) if skew[1] is not None else None,
        },
    }


# ------------------------------------------------------------------ review --
async def review_summary(*, days: int = 90, since: Optional[str] = None, until: Optional[str] = None) -> Dict[str, Any]:
    """What the experts concluded, in aggregate.

    Verdicts have been stored per target since the beginning and never counted.
    A console that lets experts record judgements but cannot say what they
    judged is a data-entry form, not a review tool.
    """
    from sqlalchemy import distinct

    from sql import ExpertReview

    window = _window(days, since, until)
    in_window = ExpertReview.created_at.between(window.since, window.until)

    async with _report_session() as db:
        verdicts = (
            await db.execute(
                select(ExpertReview.verdict, func.count())
                .where(in_window)
                .group_by(ExpertReview.verdict)
                .order_by(func.count().desc())
            )
        ).all()

        reviewers = (
            await db.execute(
                select(
                    ExpertReview.reviewer_id,
                    func.max(ExpertReview.reviewer_name),
                    func.count(),
                    func.count(distinct(ExpertReview.target_id)),
                    func.max(ExpertReview.created_at),
                )
                .where(in_window)
                .group_by(ExpertReview.reviewer_id)
                .order_by(func.count().desc())
                .limit(50)
            )
        ).all()

        by_target_type = (
            await db.execute(
                select(
                    ExpertReview.target_type,
                    func.count(),
                    func.count(distinct(ExpertReview.target_id)),
                )
                .where(in_window)
                .group_by(ExpertReview.target_type)
            )
        ).all()

        # Expanded in a subquery for the same reason as the roles above: a
        # set-returning function reading a column of the table cannot sit
        # beside it in the FROM list without LATERAL, and the error it gives
        # — "missing FROM-clause entry" — names the table, not the cause.
        tag_rows = (
            select(func.unnest(ExpertReview.tags).label("tag"))
            .where(in_window, ExpertReview.tags.isnot(None))
            .subquery()
        )
        tags = (
            await db.execute(
                select(tag_rows.c.tag, func.count())
                .group_by(tag_rows.c.tag)
                .order_by(func.count().desc())
                .limit(25)
            )
        ).all()

        # More than one expert on the same thing is the only place disagreement
        # can show up, so it is worth knowing how often it happens at all.
        per_target = (
            select(
                ExpertReview.target_type,
                ExpertReview.target_id,
                func.count().label("reviews"),
                func.count(distinct(ExpertReview.verdict)).label("verdicts"),
            )
            .where(in_window)
            .group_by(ExpertReview.target_type, ExpertReview.target_id)
            .subquery()
        )
        agreement = (
            await db.execute(
                select(
                    func.count(),
                    func.count().filter(per_target.c.reviews > 1),
                    func.count().filter(per_target.c.verdicts > 1),
                ).select_from(per_target)
            )
        ).one()

    total = sum(int(n) for _v, n in verdicts)
    reviewed_twice = int(agreement[1] or 0)

    return {
        **window,
        "reviews": total,
        "by_verdict": [
            {"verdict": v, "count": int(n), "share": _ratio(int(n), total)}
            for v, n in verdicts
        ],
        "by_reviewer": [
            {
                "reviewer_id": rid,
                "reviewer_name": name,
                "reviews": int(n),
                "targets": int(t),
                "last_review": last.isoformat() if last else None,
            }
            for rid, name, n, t, last in reviewers
        ],
        "by_target_type": [
            {"target_type": t, "reviews": int(n), "targets": int(d)}
            for t, n, d in by_target_type
        ],
        "tags": [{"tag": t, "count": int(n)} for t, n in tags],
        "agreement": {
            "targets_reviewed": int(agreement[0] or 0),
            "reviewed_more_than_once": reviewed_twice,
            "disagreements": int(agreement[2] or 0),
            "disagreement_rate": _ratio(int(agreement[2] or 0), reviewed_twice),
        },
    }


# =============================================================================
# Real user monitoring. Reading back the device, the crashes, the clicks and
# the speed — see analytics/recorder.py for how any of it arrives.
# =============================================================================


#: What the board's "did" filter means, as the event types that show it.
_BOARD_ACTIVITY = {
    "plans": ("chat.plan_generated",),
    "saved_plans": ("chat.plan_saved",),
    "chat": ("chat.turn",),
    "questions": ("qa.ask", "qa.answered"),
    "recipes": ("recipe.view", "recipe.result_click"),
}

#: Which apps' events make a product, for the board's product filter. The
#: catalogue is where FoodScholar's articles and guides are read.
_BOARD_PRODUCT_APPS = {
    "foodchat": ("foodchat",),
    "foodscholar": ("foodscholar", "catalog"),
    "catalog": ("catalog",),
    "recipewrangler": ("recipewrangler",),
}

#: Requests are not use. The dashboard reads the member's saved and current
#: plans from FoodChat on every load, so "any FoodChat request" was true of
#: everybody who opened the app: 325 sessions in a month, of which 121 had a
#: conversation. A product was used when something was done in it.
_NOT_USE = ("http.request",)


async def session_board(
    *,
    days: int = 7,
    limit: int = 50,
    offset: int = 0,
    since: Optional[str] = None,
    until: Optional[str] = None,
    user_id: Optional[str] = None,
    device_type: Optional[str] = None,
    browser: Optional[str] = None,
    os: Optional[str] = None,
    country: Optional[str] = None,
    has_errors: Optional[bool] = None,
    search: Optional[str] = None,
    include_bots: bool = False,
    app: Optional[str] = None,
    activity: Optional[str] = None,
) -> Dict[str, Any]:
    """Sessions as a board: who, on what, for how long, and did it break.

    The list the support conversation starts from. Somebody quotes the
    reference from the page footer, or says "it broke on my phone yesterday",
    and this is the only view that can turn either of those into a row.

    Filterable on every column anyone would think to ask about, because the
    question is never "show me all sessions" — it is "show me the ones on
    Safari", or "the ones that errored", or "this person's".

    **Every visit that did anything is a row**, whether or not its browser
    sent a device record. The board used to list device records, and a browser
    only sends one while browser recording is on and nothing blocks it: in the
    month this was written 679 visits had recorded activity and 86 had a
    device record, so 115 of the 121 visits with a FoodChat conversation could
    not be found here at all. A visit without one is listed from its activity,
    says so (`has_device`), and is simply not matched by a device filter.
    """
    from sqlalchemy import distinct, or_

    from analytics.noise import felt_failure, real_browser_error
    from sql import (
        ActivityEvent,
        ClientError,
        ClientSession,
        FeedbackRecord,
        SearchQuery,
        UIInteraction,
    )

    window = _window(days, since, until)
    size = _clamp(limit, 50, 200)
    start = max(0, int(offset or 0))

    # What the activity record knows of each visit in the window, for the
    # visits no device record describes.
    seen = (
        select(
            ActivityEvent.client_session_id.label("sid"),
            func.min(ActivityEvent.occurred_at).label("first_at"),
            func.max(ActivityEvent.occurred_at).label("last_at"),
            func.max(ActivityEvent.user_id).label("user_id"),
            func.max(ActivityEvent.member_id).label("member_id"),
            func.bool_or(ActivityEvent.is_guest).label("is_guest"),
        )
        .where(
            ActivityEvent.client_session_id.isnot(None),
            ActivityEvent.occurred_at.between(window.since, window.until),
        )
        .group_by(ActivityEvent.client_session_id)
        .subquery("seen")
    )
    visits = seen.join(ClientSession, ClientSession.session_id == seen.c.sid, full=True)
    visit_id = func.coalesce(ClientSession.session_id, seen.c.sid)
    started = func.coalesce(ClientSession.started_at, seen.c.first_at)
    person = func.coalesce(ClientSession.user_id, seen.c.user_id)
    has_device = ClientSession.session_id.isnot(None)

    # In the window: it began in it, or did something in it (`seen` holds
    # only activity inside the window).
    filters = [or_(seen.c.sid.isnot(None), started.between(window.since, window.until))]
    if not include_bots:
        # A crawler is not a person and a board full of them hides the ones
        # that are. Counted separately below rather than silently dropped. A
        # visit with no device record cannot be told apart, and is kept.
        filters.append(func.coalesce(ClientSession.is_bot, False).is_(False))
    if user_id:
        filters.append(person == user_id)
    if device_type:
        filters.append(ClientSession.device_type == device_type)
    if browser:
        filters.append(ClientSession.browser == browser)
    if os:
        filters.append(ClientSession.os == os)
    if country:
        filters.append(ClientSession.country == country.upper())
    if search:
        # A prefix match on the session reference, which is what someone reads
        # off the footer and quotes with a typo in the last character.
        filters.append(visit_id.ilike(f"{search.strip()}%"))

    # Which product, and what was done in it. "Find me the FoodChat sessions"
    # had no answer short of opening every session in the window, which is the
    # question most people arrive at this board with. Both are subqueries over
    # the activity in the window rather than a correlated EXISTS per session,
    # so they ride the (app, time) and (type, time) indexes.
    def sessions_where(*conditions):
        return (
            select(ActivityEvent.client_session_id)
            .where(
                ActivityEvent.client_session_id.isnot(None),
                ActivityEvent.occurred_at >= window.since,
                *conditions,
            )
        )

    if app:
        filters.append(
            visit_id.in_(
                sessions_where(
                    ActivityEvent.app.in_(_BOARD_PRODUCT_APPS.get(app, (app,))),
                    ActivityEvent.event_type.notin_(_NOT_USE),
                )
            )
        )
    activity_types = _BOARD_ACTIVITY.get(activity or "")
    if activity == "searches":
        filters.append(
            visit_id.in_(
                select(SearchQuery.client_session_id).where(
                    SearchQuery.client_session_id.isnot(None),
                    SearchQuery.occurred_at >= window.since,
                    SearchQuery.surface.notin_(_NOT_PERSON_SEARCHES),
                )
            )
        )
    elif activity_types:
        filters.append(visit_id.in_(sessions_where(ActivityEvent.event_type.in_(activity_types))))

    # The sessions somebody should read first: a person said a reply was
    # wrong, clicked something that would not respond, or hit an error.
    rated_down = select(FeedbackRecord.client_session_id).where(
        FeedbackRecord.client_session_id.isnot(None),
        FeedbackRecord.occurred_at >= window.since,
        FeedbackRecord.rating_value.in_(_NEGATIVE_VALUES),
    )
    frustrated = select(UIInteraction.client_session_id).where(
        UIInteraction.client_session_id.isnot(None),
        UIInteraction.occurred_at >= window.since,
        UIInteraction.kind.in_(("rage", "dead")),
    )
    # Something broke: in the browser, or in a request. Counted from the rows
    # rather than read off the device record's own tally, which counts the
    # recorder's failed deliveries and does not exist for most visits.
    broke_in_browser = select(ClientError.client_session_id).where(
        ClientError.client_session_id.isnot(None),
        ClientError.occurred_at >= window.since,
        real_browser_error(ClientError),
    )
    if has_errors is True:
        filters.append(
            or_(
                visit_id.in_(broke_in_browser),
                visit_id.in_(sessions_where(felt_failure(ActivityEvent))),
            )
        )
    elif has_errors is False:
        filters.append(visit_id.notin_(broke_in_browser))
        filters.append(visit_id.notin_(sessions_where(felt_failure(ActivityEvent))))
    if activity == "rated_down":
        filters.append(visit_id.in_(rated_down))
    elif activity == "frustrated":
        filters.append(visit_id.in_(frustrated))
    elif activity == "needs_look":
        filters.append(
            or_(
                visit_id.in_(rated_down),
                visit_id.in_(frustrated),
                visit_id.in_(broke_in_browser),
                visit_id.in_(sessions_where(ActivityEvent.status >= 500)),
            )
        )

    async with _report_session() as db:
        counted = (
            await db.execute(
                select(func.count(), func.count().filter(~has_device))
                .select_from(visits)
                .where(*filters)
            )
        ).one()
        total, without_device = int(counted[0] or 0), int(counted[1] or 0)
        bots = await db.scalar(
            select(func.count())
            .select_from(ClientSession)
            .where(
                ClientSession.started_at.between(window.since, window.until),
                ClientSession.is_bot.is_(True),
            )
        )
        rows = (
            await db.execute(
                select(
                    ClientSession,
                    seen.c.sid,
                    seen.c.first_at,
                    seen.c.last_at,
                    seen.c.user_id,
                    seen.c.member_id,
                    seen.c.is_guest,
                )
                .select_from(visits)
                .where(*filters)
                .order_by(started.desc(), visit_id.asc())
                .limit(size)
                .offset(start)
            )
        ).all()

        # Activity is counted from the event table rather than trusted from the
        # session row's own rollup: the rollup is maintained on a best-effort
        # basis and this list is where a discrepancy would be believed.
        ids = [(device.session_id if device is not None else sid) for device, sid, *_ in rows]
        activity = {}
        if ids:
            activity = {
                sid: (int(n), first, last, int(errors or 0))
                for sid, n, first, last, errors in (
                    await db.execute(
                        select(
                            ActivityEvent.client_session_id,
                            func.count(),
                            func.min(ActivityEvent.occurred_at),
                            func.max(ActivityEvent.occurred_at),
                            # Each failing call once, however often it was
                            # retried: the row says how many things went
                            # wrong, as the visit's story does.
                            func.count(
                                distinct(
                                    func.concat_ws(
                                        " ",
                                        ActivityEvent.method,
                                        ActivityEvent.route,
                                        ActivityEvent.status,
                                    )
                                )
                            ).filter(felt_failure(ActivityEvent)),
                        )
                        .where(ActivityEvent.client_session_id.in_(ids))
                        .group_by(ActivityEvent.client_session_id)
                    )
                ).all()
            }

        # What each visible session did, so the board says "3 plans, 1 saved"
        # before anybody opens a row — the reason to open one is usually that.
        done: Dict[str, Dict[str, Any]] = {}
        if ids:
            kind = ActivityEvent.event_type
            for sid, turns, plans, saved, asked, answered, viewed, apps in (
                await db.execute(
                    select(
                        ActivityEvent.client_session_id,
                        func.count().filter(kind == "chat.turn"),
                        func.count().filter(kind == "chat.plan_generated"),
                        func.count().filter(kind == "chat.plan_saved"),
                        func.count().filter(kind == "qa.ask"),
                        func.count().filter(kind == "qa.answered"),
                        func.count().filter(kind == "recipe.view"),
                        # The products used, by the same rule as the filter:
                        # a request is not use.
                        func.array_agg(func.distinct(ActivityEvent.app)).filter(
                            kind.notin_(_NOT_USE)
                        ),
                    )
                    .where(ActivityEvent.client_session_id.in_(ids))
                    .group_by(ActivityEvent.client_session_id)
                )
            ).all():
                done[sid] = {
                    "chat_turns": int(turns or 0),
                    "meal_plans_generated": int(plans or 0),
                    "meal_plans_saved": int(saved or 0),
                    # The browser and FoodScholar each report the same
                    # question once; the larger is the count, not the sum.
                    "questions_asked": max(int(asked or 0), int(answered or 0)),
                    "recipes_viewed": int(viewed or 0),
                    "apps": sorted(
                        a for a in (apps or []) if a and a not in ("platform", "console")
                    ),
                }
            for sid, n in (
                await db.execute(
                    select(SearchQuery.client_session_id, func.count())
                    .where(
                        SearchQuery.client_session_id.in_(ids),
                        SearchQuery.surface.notin_(_NOT_PERSON_SEARCHES),
                    )
                    .group_by(SearchQuery.client_session_id)
                )
            ).all():
                done.setdefault(sid, {})["searches"] = int(n or 0)

            # How it went, beside what was done: the ratings with the words
            # left with them, and the clicks that got no response.
            for sid, value, reason, comment in (
                await db.execute(
                    select(
                        FeedbackRecord.client_session_id,
                        FeedbackRecord.rating_value,
                        FeedbackRecord.reason,
                        FeedbackRecord.comment,
                    )
                    .where(FeedbackRecord.client_session_id.in_(ids))
                    .order_by(FeedbackRecord.occurred_at.asc())
                )
            ).all():
                row = done.setdefault(sid, {})
                if value in _NEGATIVE_VALUES:
                    row["rated_down"] = row.get("rated_down", 0) + 1
                    said = (comment or reason or "").strip()
                    if said and len(row.setdefault("down_reasons", [])) < 2:
                        row["down_reasons"].append(said[:120])
                elif value:
                    row["rated_up"] = row.get("rated_up", 0) + 1
            for sid, clicks in (
                await db.execute(
                    select(UIInteraction.client_session_id, func.sum(UIInteraction.repeats))
                    .where(
                        UIInteraction.client_session_id.in_(ids),
                        UIInteraction.kind.in_(("rage", "dead")),
                    )
                    .group_by(UIInteraction.client_session_id)
                )
            ).all():
                done.setdefault(sid, {})["frustrated_clicks"] = int(clicks or 0)
            for sid, failed in (
                await db.execute(
                    select(ActivityEvent.client_session_id, func.count())
                    .where(
                        ActivityEvent.client_session_id.in_(ids),
                        ActivityEvent.event_type == "chat.turn",
                        ActivityEvent.props["outcome"].astext == "error",
                    )
                    .group_by(ActivityEvent.client_session_id)
                )
            ).all():
                done.setdefault(sid, {})["failed_turns"] = int(failed or 0)

        # Distinct things that broke in the browser, per visible visit: one
        # image failing on a page opened six times is one error, not six.
        broke: Dict[str, int] = {}
        if ids:
            broke = {
                sid: int(n or 0)
                for sid, n in (
                    await db.execute(
                        select(
                            ClientError.client_session_id,
                            func.count(distinct(ClientError.fingerprint)),
                        )
                        .where(
                            ClientError.client_session_id.in_(ids),
                            real_browser_error(ClientError),
                        )
                        .group_by(ClientError.client_session_id)
                    )
                ).all()
            }

        # The mix, over the whole filtered set rather than the visible page —
        # otherwise the summary describes the scroll position. Of the visits
        # that have a device record: the rest have no device to be counted by.
        def mix(column):
            return (
                select(column, func.count(), func.count(distinct(person)))
                .select_from(visits)
                .where(*filters, has_device)
                .group_by(column)
                .order_by(func.count().desc())
                .limit(15)
            )

        by_device = (await db.execute(mix(ClientSession.device_type))).all()
        by_browser = (await db.execute(mix(ClientSession.browser))).all()
        by_os = (await db.execute(mix(ClientSession.os))).all()
        by_country = (await db.execute(mix(ClientSession.country))).all()

        # Viewport widths, bucketed the way a responsive layout thinks: the
        # useful question is "how many people are below the tablet breakpoint",
        # not "what is the mean width".
        widths = (
            await db.execute(
                select(
                    func.count().filter(ClientSession.viewport_w < 640),
                    func.count().filter(ClientSession.viewport_w.between(640, 1023)),
                    func.count().filter(ClientSession.viewport_w.between(1024, 1439)),
                    func.count().filter(ClientSession.viewport_w >= 1440),
                    func.percentile_disc(0.5).within_group(ClientSession.viewport_w),
                )
                .select_from(visits)
                .where(*filters, has_device)
            )
        ).one()

    sessions = []
    for device, sid, first_at, last_at, seen_user, seen_member, seen_guest in rows:
        if device is not None:
            payload = device.to_dict()
            payload["has_device"] = True
            # A device record written before anybody signed in has no person
            # on it; the activity that followed may.
            payload["user_id"] = payload["user_id"] or seen_user
            payload["member_id"] = payload["member_id"] or seen_member
            payload["is_guest"] = bool(payload["is_guest"] or seen_guest)
        else:
            payload = _visit_without_device(
                sid, first_at, last_at, seen_user, seen_member, bool(seen_guest)
            )
        key = payload["session_id"]
        events, first, last, errors = activity.get(key, (0, None, None, 0))
        payload["events"] = events
        payload["errors"] = broke.get(key, 0)
        payload["failed_requests"] = errors
        payload["did"] = {
            "chat_turns": 0,
            "meal_plans_generated": 0,
            "meal_plans_saved": 0,
            "questions_asked": 0,
            "recipes_viewed": 0,
            "searches": 0,
            "apps": [],
            "rated_up": 0,
            "rated_down": 0,
            "down_reasons": [],
            "frustrated_clicks": 0,
            "failed_turns": 0,
            **done.get(key, {}),
        }
        span_start = first or (device.started_at if device is not None else first_at)
        span_end = last or (device.last_seen_at if device is not None else last_at)
        payload["duration_seconds"] = (
            int((span_end - span_start).total_seconds())
            if span_start and span_end
            else None
        )
        sessions.append(payload)

    def named(rows_in, key):
        return [
            {key: value or "unknown", "sessions": int(n), "users": int(u or 0)}
            for value, n, u in rows_in
        ]

    return {
        **window,
        "total": total,
        # Of `total`, the visits listed from their activity alone. The device
        # breakdowns below describe the others.
        "without_device": without_device,
        # Excluded from every figure above unless asked for. Shown so a big
        # gap between traffic and sessions has a visible explanation.
        "bots": int(bots or 0),
        "offset": start,
        "limit": size,
        "sessions": sessions,
        "by_device": named(by_device, "device_type"),
        "by_browser": named(by_browser, "browser"),
        "by_os": named(by_os, "os"),
        "by_country": named(by_country, "country"),
        "viewports": {
            "phone": int(widths[0] or 0),
            "tablet": int(widths[1] or 0),
            "laptop": int(widths[2] or 0),
            "desktop": int(widths[3] or 0),
            "median_width": int(widths[4]) if widths[4] is not None else None,
        },
    }


def _visit_without_device(
    session_id: str,
    first_at: Optional[datetime],
    last_at: Optional[datetime],
    user_id: Optional[str],
    member_id: Optional[str],
    is_guest: bool,
) -> Dict[str, Any]:
    """A board row for a visit known only from what it did.

    The same keys as a device record's row, so a console reads one shape; the
    device half is honestly empty rather than guessed.
    """
    return {
        "session_id": session_id,
        "has_device": False,
        "started_at": first_at.isoformat() if first_at else None,
        "last_seen_at": last_at.isoformat() if last_at else None,
        "user_id": user_id,
        "member_id": member_id,
        "is_guest": is_guest,
        "app": None,
        "client": None,
        "release": None,
        "browser": None,
        "browser_version": None,
        "os": None,
        "os_version": None,
        "device_type": None,
        "is_bot": False,
        "screen": None,
        "viewport": None,
        "screen_w": None,
        "screen_h": None,
        "viewport_w": None,
        "viewport_h": None,
        "device_pixel_ratio": None,
        "color_scheme": None,
        "reduced_motion": None,
        "ip_prefix": None,
        "country": None,
        "timezone": None,
        "connection": None,
        "locale": None,
        "events": 0,
        "errors": 0,
        "pages": 0,
    }


def _errors_told_once(errors: List[Any]) -> List[Dict[str, Any]]:
    """A session's browser errors, each distinct one once with how often.

    One image that fails to load on a page somebody keeps returning to is one
    thing to fix, not twelve rows to read past. Grouped by the fingerprint the
    recorder already gives a failure, in the order each was first seen.
    """
    told: Dict[str, Dict[str, Any]] = {}
    for error in errors:
        key = error.fingerprint or f"{error.kind}|{error.name}|{error.message}"
        found = told.get(key)
        if found is None:
            found = told[key] = {**error.to_dict(), "repeats": 0, "last_occurred_at": None}
        found["repeats"] += 1
        found["last_occurred_at"] = error.occurred_at.isoformat() if error.occurred_at else None
    return list(told.values())


async def session_device(session_id: str) -> Optional[Dict[str, Any]]:
    """The machine one session ran on, and what broke on it."""
    from analytics.noise import expected_answer_copy, recorder_delivery
    from sql import ClientError, ClientSession, UIInteraction, WebVital

    async with _report_session() as db:
        row = await db.get(ClientSession, session_id)
        errors = (
            (
                await db.execute(
                    select(ClientError)
                    .where(
                        ClientError.client_session_id == session_id,
                        ~recorder_delivery(ClientError),
                        ~expected_answer_copy(ClientError),
                    )
                    .order_by(ClientError.occurred_at.asc())
                    .limit(500)
                )
            )
            .scalars()
            .all()
        )
        undelivered = await db.scalar(
            select(func.count()).where(
                ClientError.client_session_id == session_id,
                recorder_delivery(ClientError),
            )
        )
        vitals = (
            await db.execute(
                select(WebVital.metric, WebVital.path, WebVital.value, WebVital.rating)
                .where(WebVital.client_session_id == session_id)
                .order_by(WebVital.occurred_at.asc())
                .limit(50)
            )
        ).all()
        trouble = (
            await db.execute(
                select(
                    UIInteraction.kind,
                    UIInteraction.path,
                    UIInteraction.element_key,
                    func.sum(UIInteraction.repeats),
                    func.max(UIInteraction.element_label),
                    func.max(UIInteraction.element_role),
                )
                .where(
                    UIInteraction.client_session_id == session_id,
                    UIInteraction.kind.in_(("rage", "dead")),
                )
                .group_by(UIInteraction.kind, UIInteraction.path, UIInteraction.element_key)
                .order_by(func.sum(UIInteraction.repeats).desc())
                .limit(20)
            )
        ).all()

    if row is None and not errors and not undelivered:
        return None

    device = row.to_dict() if row is not None else None
    if device is not None:
        # The record's own tally counts every undelivered batch; the header
        # that shows it sits above a list that leaves them out.
        device["errors"] = len(errors)

    return {
        "device": device,
        "errors": _errors_told_once(errors)[:50],
        # How many batches of its own recording the browser could not deliver.
        # Not an error of the product: it says this visit's page views and
        # clicks are incomplete, usually because an extension blocks them.
        "undelivered_batches": int(undelivered or 0),
        "vitals": [
            {"metric": m, "path": p, "value": float(v), "rating": r}
            for m, p, v, r in vitals
        ],
        # Somebody clicking the same thing five times, or clicking something
        # that does nothing. The clearest signal of frustration the platform
        # can record, and the reason to open a session at all.
        "frustration": [
            {
                "kind": k, "path": p, "element_key": e, "clicks": int(n or 0),
                "element_label": label if label_allowed(role, e) else None,
                "element_role": role,
                "area": _area_of(e),
            }
            for k, p, e, n, label, role in trouble
        ],
    }


async def error_groups(
    *,
    days: int = 7,
    limit: int = 50,
    since: Optional[str] = None,
    until: Optional[str] = None,
    status: Optional[str] = None,
    app: Optional[str] = None,
) -> Dict[str, Any]:
    """Distinct failures, worst first.

    Ranked by people affected rather than by occurrence count. A loop that
    throws two thousand times for one person is a bug; the same error hitting
    two hundred people is an incident, and an occurrence count puts them the
    wrong way round.
    """
    from analytics.noise import recorder_delivery
    from sql import ClientError, ErrorGroup

    window = _window(days, since, until)
    size = _clamp(limit, 50, 200)

    # A browser that could not post its own page views is not a failure of
    # the product, and as a group it outranked most that were: it repeats on
    # every batch for anybody whose browser blocks the address.
    filters = [
        ErrorGroup.last_seen_at >= window.since,
        ~recorder_delivery(ErrorGroup, ErrorGroup.culprit),
    ]
    if status:
        filters.append(ErrorGroup.status == status)
    if app:
        filters.append(ErrorGroup.app == app)

    async with _report_session() as db:
        groups = (
            (
                await db.execute(
                    select(ErrorGroup)
                    .where(*filters)
                    .order_by(ErrorGroup.sessions.desc(), ErrorGroup.last_seen_at.desc())
                    .limit(size)
                )
            )
            .scalars()
            .all()
        )
        total = await db.scalar(select(func.count()).select_from(ErrorGroup).where(*filters))

        in_window = and_(
            ClientError.occurred_at.between(window.since, window.until),
            ~recorder_delivery(ClientError),
        )
        totals = (
            await db.execute(
                select(
                    func.count(),
                    func.count(func.distinct(ClientError.client_session_id)),
                    func.count(func.distinct(ClientError.fingerprint)),
                    func.count().filter(~ClientError.handled),
                ).where(in_window)
            )
        ).one()

        day = func.date_trunc("day", ClientError.occurred_at)
        daily = (
            await db.execute(
                select(day, func.count(), func.count(func.distinct(ClientError.client_session_id)))
                .where(in_window)
                .group_by(day)
                .order_by(day)
            )
        ).all()

        by_browser = (
            await db.execute(
                select(ClientError.browser, func.count())
                .where(in_window)
                .group_by(ClientError.browser)
                .order_by(func.count().desc())
                .limit(10)
            )
        ).all()

        # New in this window: a group first seen inside it is a regression, and
        # is the one thing here that points at a specific deploy.
        new_groups = (
            await db.execute(
                select(func.count()).where(
                    ErrorGroup.first_seen_at >= window.since,
                    ErrorGroup.last_seen_at >= window.since,
                )
            )
        ).scalar()

    occurrences = int(totals[0] or 0)
    return {
        **window,
        "total_groups": int(total or 0),
        "groups": [group.to_dict() for group in groups],
        "occurrences": occurrences,
        "sessions_affected": int(totals[1] or 0),
        "distinct_errors": int(totals[2] or 0),
        "unhandled": int(totals[3] or 0),
        "unhandled_rate": _ratio(int(totals[3] or 0), occurrences),
        "new_groups": int(new_groups or 0),
        "daily": [
            {"day": d.date().isoformat(), "errors": int(n), "sessions": int(s)}
            for d, n, s in daily
        ],
        "by_browser": [
            {"browser": b or "unknown", "errors": int(n)} for b, n in by_browser
        ],
    }


async def error_group_detail(fingerprint: str, *, limit: int = 25) -> Optional[Dict[str, Any]]:
    """One failure: its occurrences, and what they had in common.

    The "what they had in common" is the part that shortens a debugging
    session. An error on one browser is a compatibility bug, on one route a
    logic bug, and for one user a data bug — and those are three different
    afternoons.
    """
    from sql import ClientError, ErrorGroup

    size = _clamp(limit, 25, 100)

    async with _report_session() as db:
        group = await db.get(ErrorGroup, fingerprint)
        if group is None:
            return None
        same = ClientError.fingerprint == fingerprint
        occurrences = (
            (
                await db.execute(
                    select(ClientError)
                    .where(same)
                    .order_by(ClientError.occurred_at.desc())
                    .limit(size)
                )
            )
            .scalars()
            .all()
        )

        async def common(column, cap: int = 8):
            rows = (
                await db.execute(
                    select(column, func.count())
                    .where(same)
                    .group_by(column)
                    .order_by(func.count().desc())
                    .limit(cap)
                )
            ).all()
            return [{"value": v or "unknown", "count": int(n)} for v, n in rows]

        by_browser = await common(ClientError.browser)
        by_os = await common(ClientError.os)
        by_device = await common(ClientError.device_type)
        by_path = await common(ClientError.url_path, 12)
        by_release = await common(ClientError.release)

        day = func.date_trunc("day", ClientError.occurred_at)
        daily = (
            await db.execute(
                select(day, func.count()).where(same).group_by(day).order_by(day)
            )
        ).all()

    return {
        "group": group.to_dict(),
        "occurrences": [occurrence.to_dict() for occurrence in occurrences],
        "by_browser": by_browser,
        "by_os": by_os,
        "by_device": by_device,
        "by_path": by_path,
        "by_release": by_release,
        "daily": [{"day": d.date().isoformat(), "errors": int(n)} for d, n in daily],
    }


async def set_error_status(
    fingerprint: str, status: str, *, actor: Optional[str] = None
) -> bool:
    """Mark a failure acknowledged, resolved or ignored."""
    from sqlalchemy import update

    from sql import ErrorGroup

    if status not in ERROR_STATUSES:
        raise ValueError(f"status must be one of {', '.join(sorted(ERROR_STATUSES))}")

    async with _report_session() as db:
        values: Dict[str, Any] = {"status": status}
        if status == "resolved":
            values["resolved_at"] = datetime.now(timezone.utc)
            values["resolved_by"] = actor
        else:
            # Un-resolving clears the record of who resolved it, so a group
            # cannot show as reopened and still credit somebody with the fix.
            values["resolved_at"] = None
            values["resolved_by"] = None
        result = await db.execute(
            update(ErrorGroup).where(ErrorGroup.fingerprint == fingerprint).values(**values)
        )
        await db.commit()
        return bool(result.rowcount)


#: What an error group's status may be. `new` is where everything starts;
#: a group that recurs after being resolved is moved back to it automatically.
ERROR_STATUSES = ("new", "acknowledged", "resolved", "ignored")


def _safe_example(value: Optional[str]) -> Optional[str]:
    from schemas import safe_page_path

    return safe_page_path(value)


async def click_map(
    *,
    path: str,
    days: int = 30,
    grid: int = 40,
    since: Optional[str] = None,
    until: Optional[str] = None,
    device_type: Optional[str] = None,
    rows: Optional[int] = None,
) -> Dict[str, Any]:
    """Where people clicked on one page, two ways.

    By element and by coordinate, from the same rows, because they answer
    different questions. The element list names things you can change — a
    control nobody uses is UI to remove. The grid draws the picture, and the
    picture is what shows people clicking something that is not a button.

    Aggregated server-side into a grid rather than returned as points: a busy
    page is hundreds of thousands of clicks, and a browser asked to plot those
    individually will simply stop responding. The grid is the same picture at a
    thousandth of the size.
    """
    from sqlalchemy import Integer, cast

    from sql import UIInteraction

    window = _window(days, since, until)
    # Bounded because the response is grid x grid cells: 100 is ten thousand.
    cells = max(8, min(int(grid or 40), 100))
    # Rows as many as the page's shape needs. A square grid over a phone page
    # four thousand pixels tall makes cells ten wide and a hundred tall — heat
    # drawn as stripes, a cell's height away from the control. The console
    # measures the page and asks for square cells; the total stays bounded.
    row_cells = max(8, min(int(rows or cells), 400))

    page_filters = [
        UIInteraction.occurred_at.between(window.since, window.until),
        UIInteraction.path == path,
    ]
    filters = list(page_filters)
    if device_type:
        filters.append(UIInteraction.viewport_w.isnot(None))
        if device_type == "phone":
            filters.append(UIInteraction.viewport_w < 640)
        elif device_type == "tablet":
            filters.append(UIInteraction.viewport_w.between(640, 1023))
        else:
            filters.append(UIInteraction.viewport_w >= 1024)

    positioned = filters + [
        UIInteraction.x_pct.isnot(None),
        UIInteraction.y_pct.isnot(None),
    ]

    async with _report_session() as db:
        # Integer division onto the grid. `least` keeps a click at exactly the
        # right or bottom edge inside the last cell instead of one past it.
        col = func.least(cast(UIInteraction.x_pct * cells / 10000, Integer), cells - 1)
        row = func.least(cast(UIInteraction.y_pct * row_cells / 10000, Integer), row_cells - 1)
        heat = (
            await db.execute(
                select(
                    col,
                    row,
                    func.sum(UIInteraction.repeats),
                    func.count().filter(UIInteraction.kind == "rage"),
                    func.count().filter(UIInteraction.kind == "dead"),
                )
                .where(*positioned)
                .group_by(col, row)
                .order_by(func.sum(UIInteraction.repeats).desc())
                .limit(cells * row_cells)
            )
        ).all()

        elements = (
            await db.execute(
                select(
                    UIInteraction.element_key,
                    UIInteraction.element_role,
                    func.sum(UIInteraction.repeats),
                    func.count(func.distinct(UIInteraction.client_session_id)),
                    func.count().filter(UIInteraction.kind == "rage"),
                    func.count().filter(UIInteraction.kind == "dead"),
                    # What the control calls itself. Grouped on the key, not
                    # the label, because a label can change with a translation
                    # while the control stays the same thing — so the newest
                    # one wins and the history stays in one row.
                    func.max(UIInteraction.element_label),
                    # Where on the page this control sits, averaged over its
                    # clicks. The map is otherwise an abstract cloud with no
                    # reference points — which reads as broken rather than as
                    # a density plot. Labelling the hot regions with the thing
                    # that was clicked is what a screenshot would have given,
                    # from data already on the row.
                    func.avg(UIInteraction.x_pct),
                    func.avg(UIInteraction.y_pct),
                )
                .where(*filters, UIInteraction.element_key.isnot(None))
                .group_by(UIInteraction.element_key, UIInteraction.element_role)
                .order_by(func.sum(UIInteraction.repeats).desc())
                .limit(60)
            )
        ).all()

        totals = (
            await db.execute(
                select(
                    func.coalesce(func.sum(UIInteraction.repeats), 0),
                    func.count(func.distinct(UIInteraction.client_session_id)),
                    func.count().filter(UIInteraction.kind == "rage"),
                    func.count().filter(UIInteraction.kind == "dead"),
                    func.percentile_disc(0.5).within_group(UIInteraction.depth_pct),
                ).where(*filters)
            )
        ).one()

        # How far down people actually get. A page whose median reader stops at
        # 30% has everything below that written for nobody.
        depth = (
            await db.execute(
                select(
                    func.count().filter(UIInteraction.depth_pct >= 2500),
                    func.count().filter(UIInteraction.depth_pct >= 5000),
                    func.count().filter(UIInteraction.depth_pct >= 7500),
                    func.count().filter(UIInteraction.depth_pct >= 9500),
                    func.count(),
                ).where(*filters, UIInteraction.kind == "scroll")
            )
        ).one()

        # Clicks per named part of the page. On a page that changes as it is
        # used — a conversation, an open plan — no single rendering can hold
        # every click, and "the plan panel took 60 clicks, 30 of them on
        # nothing" is the reading that survives. NULL is the unmarked rest.
        area = func.nullif(
            func.split_part(UIInteraction.element_key, AREA_SEPARATOR, 1),
            UIInteraction.element_key,
        )
        by_area = (
            await db.execute(
                select(
                    area,
                    func.coalesce(func.sum(UIInteraction.repeats), 0),
                    func.count(func.distinct(UIInteraction.client_session_id)),
                    func.count().filter(UIInteraction.kind == "rage"),
                    func.count().filter(UIInteraction.kind == "dead"),
                )
                .where(*filters, UIInteraction.element_key.isnot(None))
                .group_by(area)
                .order_by(func.coalesce(func.sum(UIInteraction.repeats), 0).desc())
                .limit(20)
            )
        ).all()

        # Clicks per screen size, whatever size is selected. A phone and a
        # laptop lay the same page out differently, so a map pooled across
        # both puts heat on neither layout; the console uses this to open on
        # the size most clicks came from, and to say what the others hold.
        width = UIInteraction.viewport_w
        sizes = (
            await db.execute(
                select(
                    func.coalesce(func.sum(UIInteraction.repeats).filter(width < 640), 0),
                    func.coalesce(
                        func.sum(UIInteraction.repeats).filter(width.between(640, 1023)), 0
                    ),
                    func.coalesce(func.sum(UIInteraction.repeats).filter(width >= 1024), 0),
                ).where(
                    *page_filters,
                    UIInteraction.x_pct.isnot(None),
                    UIInteraction.y_pct.isnot(None),
                )
            )
        ).one()

        # The window those clicks were made in. The page is drawn behind the
        # map at this size, because positions are fractions of the page each
        # visitor had — and a page laid out at another width is another page.
        viewport = (
            await db.execute(
                select(
                    func.percentile_disc(0.5).within_group(UIInteraction.viewport_w),
                    func.percentile_disc(0.5).within_group(UIInteraction.viewport_h),
                ).where(*positioned, UIInteraction.viewport_w.isnot(None))
            )
        ).one()

        # Real addresses this pattern was seen at, most recent first. The map
        # is drawn over a page, and `/recipes/[id]` cannot be opened — one of
        # these can. Several are offered rather than one because the newest
        # visit may have been to something since deleted.
        examples = (
            await db.execute(
                select(
                    UIInteraction.page_path,
                    func.max(UIInteraction.occurred_at).label("seen"),
                )
                .where(*filters, UIInteraction.page_path.isnot(None))
                .group_by(UIInteraction.page_path)
                .order_by(func.max(UIInteraction.occurred_at).desc())
                .limit(10)
            )
        ).all()

    scrolls = int(depth[4] or 0)
    peak = max((int(n or 0) for _c, _r, n, _g, _d in heat), default=0)

    return {
        **window,
        "path": path,
        # Checked again on the way out, so a row stored before the ingest
        # check existed (a `javascript:` address, another origin) never
        # reaches the frame the console loads it into.
        "example_paths": [
            path for path in (_safe_example(row[0]) for row in examples) if path
        ],
        "grid": cells,
        "rows": row_cells,
        "areas": [
            {
                "area": name,
                "clicks": int(n or 0),
                "sessions": int(sess or 0),
                "rage": int(rage or 0),
                "dead": int(dead or 0),
            }
            for name, n, sess, rage, dead in by_area
        ],
        "by_device": {
            "phone": int(sizes[0] or 0),
            "tablet": int(sizes[1] or 0),
            "desktop": int(sizes[2] or 0),
        },
        "viewport": {
            "width": int(viewport[0]) if viewport[0] is not None else None,
            "height": int(viewport[1]) if viewport[1] is not None else None,
        },
        "clicks": int(totals[0] or 0),
        "sessions": int(totals[1] or 0),
        "rage_clicks": int(totals[2] or 0),
        "dead_clicks": int(totals[3] or 0),
        "median_scroll_depth": (
            round(float(totals[4]) / 100, 1) if totals[4] is not None else None
        ),
        # The busiest cell, so a client can scale its colours against the real
        # maximum instead of guessing one.
        "peak": peak,
        "cells": [
            {
                "x": int(c),
                "y": int(r),
                "clicks": int(n or 0),
                "rage": int(rage or 0),
                "dead": int(dead or 0),
                # Pre-divided, so the drawing code does not have to find the
                # maximum before it can render a single cell.
                "intensity": round(int(n or 0) / peak, 4) if peak else 0.0,
            }
            for c, r, n, rage, dead in heat
        ],
        "elements": [
            {
                "element_key": key,
                "element_label": (label or None) if label_allowed(role, key) else None,
                "element_role": role,
                "area": _area_of(key),
                "clicks": int(n or 0),
                "sessions": int(s or 0),
                "rage": int(rage or 0),
                "dead": int(dead or 0),
                # Ten-thousandths of the page box, same scale as the cells.
                "x_pct": int(x) if x is not None else None,
                "y_pct": int(y) if y is not None else None,
            }
            for key, role, n, s, rage, dead, label, x, y in elements
        ],
        "scroll_depth": {
            "measured": scrolls,
            "reached_25": _ratio(int(depth[0] or 0), scrolls),
            "reached_50": _ratio(int(depth[1] or 0), scrolls),
            "reached_75": _ratio(int(depth[2] or 0), scrolls),
            "reached_bottom": _ratio(int(depth[3] or 0), scrolls),
        },
    }


async def interaction_overview(
    *, days: int = 30, limit: int = 25,
    offset: int = 0, since: Optional[str] = None, until: Optional[str] = None
) -> Dict[str, Any]:
    """Which pages people click on, and which ones frustrate them.

    The index into the heatmaps. Sorted so the pages worth opening are the ones
    at the top: a page with rage clicks is a page where something looks like it
    should work and does not.
    """
    from sql import UIInteraction

    window = _window(days, since, until)
    size, start = _page(limit, offset, 25, 100)
    in_window = UIInteraction.occurred_at.between(window.since, window.until)

    async with _report_session() as db:
        pages = (
            await db.execute(
                select(
                    UIInteraction.path,
                    func.coalesce(func.sum(UIInteraction.repeats), 0),
                    func.count(func.distinct(UIInteraction.client_session_id)),
                    func.count().filter(UIInteraction.kind == "rage"),
                    func.count().filter(UIInteraction.kind == "dead"),
                    func.percentile_disc(0.5).within_group(UIInteraction.depth_pct),
                )
                .where(in_window)
                .group_by(UIInteraction.path)
                .order_by(func.coalesce(func.sum(UIInteraction.repeats), 0).desc())
                .limit(size)
                .offset(start)
            )
        ).all()

        worst = (
            await db.execute(
                select(
                    UIInteraction.path,
                    UIInteraction.element_key,
                    UIInteraction.kind,
                    func.count(),
                    func.count(func.distinct(UIInteraction.client_session_id)),
                    func.max(UIInteraction.element_label),
                    func.max(UIInteraction.element_role),
                )
                .where(in_window, UIInteraction.kind.in_(("rage", "dead")))
                .group_by(UIInteraction.path, UIInteraction.element_key, UIInteraction.kind)
                .order_by(func.count(func.distinct(UIInteraction.client_session_id)).desc())
                .limit(20)
            )
        ).all()

    return {
        **window,
        "pages": [
            {
                "path": path,
                "clicks": int(clicks or 0),
                "sessions": int(sessions or 0),
                "rage": int(rage or 0),
                "dead": int(dead or 0),
                "median_scroll_depth": (
                    round(float(depth) / 100, 1) if depth is not None else None
                ),
            }
            for path, clicks, sessions, rage, dead, depth in pages
        ],
        "frustration": [
            {
                "path": path,
                "element_key": element,
                "element_label": label if label_allowed(role, element) else None,
                "element_role": role,
                "area": _area_of(element),
                "kind": kind,
                "count": int(n),
                "sessions": int(s or 0),
            }
            for path, element, kind, n, s, label, role in worst
        ],
    }


async def vitals_report(
    *, days: int = 7, limit: int = 25, since: Optional[str] = None, until: Optional[str] = None
) -> Dict[str, Any]:
    """How fast pages felt, as the browser measured it.

    Percentiles, and the 75th specifically, because that is the threshold the
    web-vitals standard itself is defined against: a page passes if three
    quarters of visits are good. A mean would let a fast desktop majority hide
    a phone minority for whom the page is unusable.
    """
    from sql import WebVital

    window = _window(days, since, until)
    size = _clamp(limit, 25, 100)
    in_window = WebVital.occurred_at.between(window.since, window.until)

    async with _report_session() as db:
        def measures(*group):
            return (
                select(
                    *group,
                    func.count(),
                    func.percentile_disc(0.5).within_group(WebVital.value),
                    func.percentile_disc(0.75).within_group(WebVital.value),
                    func.percentile_disc(0.95).within_group(WebVital.value),
                    func.count().filter(WebVital.rating == "good"),
                    func.count().filter(WebVital.rating == "poor"),
                )
                .where(in_window)
                .group_by(*group)
            )

        by_metric = (await db.execute(measures(WebVital.metric))).all()
        by_device = (
            await db.execute(measures(WebVital.metric, WebVital.device_type))
        ).all()
        by_path = (
            await db.execute(
                measures(WebVital.path, WebVital.metric)
                .order_by(func.count().desc())
                .limit(size * 5)
            )
        ).all()

    def summarise(count, p50, p75, p95, good, poor):
        total = int(count or 0)
        return {
            "samples": total,
            "p50": float(p50) if p50 is not None else None,
            # The number the standard is judged on.
            "p75": float(p75) if p75 is not None else None,
            "p95": float(p95) if p95 is not None else None,
            "good_rate": _ratio(int(good or 0), total),
            "poor_rate": _ratio(int(poor or 0), total),
        }

    return {
        **window,
        "by_metric": [
            {"metric": metric, **summarise(*rest)} for metric, *rest in by_metric
        ],
        "by_device": [
            {"metric": metric, "device_type": device or "unknown", **summarise(*rest)}
            for metric, device, *rest in by_device
        ],
        "by_path": [
            {"path": path, "metric": metric, **summarise(*rest)}
            for path, metric, *rest in by_path
        ],
    }


# --------------------------------------------------- feedback in context --
def _review_id(raw: Any) -> Optional[str]:
    """An id fit to put in a FoodChat review path, or None.

    Ids here come from untrusted ingest (feedback `target_id`, a session id
    in `props`). httpx resolves dot segments against the base URL, so an
    unencoded `../plans/X` aimed the reviewer-signed request somewhere else.
    Checked for shape, then percent-encoded with nothing left safe.
    """
    from urllib.parse import quote

    import context as request_context

    cleaned = request_context.clean_id(str(raw)) if raw is not None else None
    if not cleaned or cleaned in (".", ".."):
        return None
    return quote(cleaned, safe="")


async def feedback_record(feedback_id: int) -> Optional[Dict[str, Any]]:
    """One feedback row, or None. What the context route decides on before it
    asks any service for the exchange."""
    from sql import FeedbackRecord

    async with _report_session() as db:
        row = await db.get(FeedbackRecord, feedback_id)
    return row.to_dict() if row is not None else None


async def feedback_context(feedback_id: int) -> Optional[Dict[str, Any]]:
    """What a piece of feedback was actually about.

    A rating arrives in the inbox as a verdict, a target type and an opaque id.
    The reviewer sees that somebody was unhappy and no way to see with what —
    which makes the inbox a list of complaints nobody can act on.

    Resolved at read time rather than captured with the rating, for three
    reasons. The conversation already lives in the service that owns it, so
    copying it into the analytics tables would duplicate personal data into a
    second place that then needs its own erasure path. It works retroactively
    on every rating already collected. And a reviewer opening one item is a
    handful of requests a day, not a cost on the write path.

    Never raises: a service being down, or a conversation having been pruned,
    returns context with `available: false` and the inbox still renders.
    """
    from exceptions import NotFoundError
    from sql import FeedbackRecord

    async with _report_session() as db:
        row = await db.get(FeedbackRecord, feedback_id)
    if row is None:
        return None

    context: Dict[str, Any] = {
        "feedback": row.to_dict(),
        "kind": row.target_type,
        "available": False,
        # Why it is not available, when it is not. "We could not reach the
        # service" and "this conversation no longer exists" are different
        # facts and a reviewer should not have to guess which they hit.
        "reason": None,
        "exchange": None,
    }
    if not row.target_id:
        context["reason"] = "This rating was not attached to anything specific."
        return context

    try:
        if row.target_type == "chat_message":
            # `FOODCHAT`: this imported a `FoodchatBackend` that never existed,
            # so every chat rating read "the service did not answer".
            from backend.foodchat import FOODCHAT

            # Any string a client sent as `target_id`. Quoted, so a value
            # with `../` in it cannot point the reviewer's signed request at
            # another conversation, plan or service path.
            message_id = _review_id(row.target_id)
            if message_id is None:
                context["reason"] = "This rating does not name a message FoodChat stores."
                return context
            context["exchange"] = await FOODCHAT.review_get(
                f"/foodchat/review/messages/{message_id}/context"
            )
        elif row.target_type == "qa_answer":
            from backend.foodscholar import FOODSCHOLAR

            # The Q&A review service already returns the question, the answer
            # and its sources — the same payload the review page reads.
            context["exchange"] = await FOODSCHOLAR.get_qa_request(str(row.target_id))
        else:
            context["reason"] = (
                f"No conversation is stored for a '{row.target_type}' rating."
            )
            return context
    except NotFoundError:
        context["reason"] = (
            "The exchange is no longer stored. Conversations are pruned, and a "
            "rating outlives the thing it was about."
        )
        return context
    except Exception:
        logger.info(
            "analytics.feedback_context_unavailable",
            extra={"feedback_id": feedback_id, "target": row.target_type},
            exc_info=True,
        )
        context["reason"] = "The service that holds this conversation did not answer."
        return context

    if not context["exchange"]:
        context["reason"] = (
            "The exchange is no longer stored. Conversations are pruned, and a "
            "rating outlives the thing it was about."
        )
        return context

    context["available"] = True
    return context


async def plan_review(plan_id: str) -> Dict[str, Any]:
    """What one FoodChat meal plan contained, for somebody reading a session.

    A session recorded that a plan was made — its type, version and size —
    and never what was in it, so "rated the plan down" could not be checked
    against the plan. Read from FoodChat on demand, for the same reasons the
    rated exchange is: the plan lives there, a copy here would need its own
    erasure path, and it works for every plan already made.

    Never raises for the ordinary failures: a plan that died with its
    conversation and a service that did not answer are both sentences.
    """
    from backend.foodchat import FOODCHAT
    from exceptions import NotFoundError

    result: Dict[str, Any] = {"plan_id": plan_id, "available": False, "reason": None, "plan": None}
    try:
        safe = _review_id(plan_id)
        if safe is None:
            result["reason"] = "Not a plan id."
            return result
        result["plan"] = await FOODCHAT.review_get(f"/foodchat/review/plans/{safe}")
    except NotFoundError:
        result["reason"] = (
            "This plan is no longer stored. Plans are kept with their conversation "
            "unless the member saved them."
        )
        return result
    except Exception:
        logger.info("analytics.plan_review_unavailable", extra={"plan_id": plan_id}, exc_info=True)
        result["reason"] = "FoodChat did not answer."
        return result
    result["available"] = bool(result["plan"])
    if not result["available"]:
        result["reason"] = "FoodChat returned nothing for this plan."
    return result


async def conversation_transcript(session_id: str) -> Dict[str, Any]:
    """One FoodChat conversation as it happened, for somebody reading a session.

    A session's story said "Turn 3 · Chatted, answered in 12s" and never what
    was said, so a researcher studying how FoodChat reads a request could not
    see the request. This is every message in order, the intent FoodChat read
    and the plan a reply made, and for each plan what it was asked for (the
    message, FoodChat's reading, the profile planned around). Read from
    FoodChat on demand like `plan_review`: the conversation lives there, and a
    copy here would need its own erasure path.

    Never raises for the ordinary failures: a deleted conversation and a
    service that did not answer are both sentences.
    """
    from backend.foodchat import FOODCHAT
    from exceptions import NotFoundError

    result: Dict[str, Any] = {
        "session_id": session_id, "available": False, "reason": None, "transcript": None,
    }
    try:
        safe = _review_id(session_id)
        if safe is None:
            result["reason"] = "Not a conversation id."
            return result
        result["transcript"] = await FOODCHAT.review_get(
            f"/foodchat/review/sessions/{safe}/transcript"
        )
    except NotFoundError:
        result["reason"] = (
            "This conversation is no longer stored. The member may have deleted it, "
            "and old conversations are pruned."
        )
        return result
    except Exception:
        logger.info(
            "analytics.conversation_unavailable", extra={"session_id": session_id}, exc_info=True
        )
        result["reason"] = "FoodChat did not answer."
        return result
    result["available"] = bool(result["transcript"])
    if not result["available"]:
        result["reason"] = "FoodChat returned nothing for this conversation."
    return result


#: FoodChat's own events: what a conversation is made of.
_CHAT_EVENTS = ("chat.turn", "chat.plan_generated", "chat.plan_saved")


async def conversation_owner(session_id: str) -> Dict[str, Any]:
    """Who a FoodChat conversation belongs to, as far as the record says.

    The account is on FoodChat's rows only once correlated from the gateway's
    row for the same request, which carries it only for a person who agreed to
    analytics. `user_id` is set only when exactly one account is on record.
    """
    from sql import ActivityEvent

    event = ActivityEvent
    async with _report_session() as db:
        events, owners, user_id, guest = (
            await db.execute(
                select(
                    func.count(),
                    func.count(func.distinct(event.user_id)),
                    func.max(event.user_id),
                    func.bool_or(func.coalesce(event.is_guest, False)),
                ).where(
                    event.event_type.in_(_CHAT_EVENTS),
                    event.props["session_id"].astext == str(session_id),
                )
            )
        ).one()
    return {
        "events": int(events or 0),
        "user_id": user_id if int(owners or 0) == 1 else None,
        "guest": bool(guest),
    }

#: What a conversations list may be narrowed to, by how it went.
CONVERSATION_OUTCOMES = ("failed", "plans", "no_plan", "saved", "rated_down")


async def foodchat_conversations(
    *,
    days: int = 30,
    limit: int = 50,
    offset: int = 0,
    since: Optional[str] = None,
    until: Optional[str] = None,
    intent: Optional[str] = None,
    outcome: Optional[str] = None,
    who: Optional[str] = None,
    search: Optional[str] = None,
    min_turns: Optional[int] = None,
) -> Dict[str, Any]:
    """FoodChat conversations, one row each, newest first.

    A conversation could only be reached through the visit it happened in:
    find the visit on the board, open its story, find the FoodChat chapter. To
    a reviewer of FoodChat the conversation is the unit, and there was no
    list of them — nor any way to say "the ones that made no plan" or "the
    ones where a turn failed" without opening every visit.

    Built from what FoodChat reports about each turn (the intent it read, how
    the turn ended, how long it took, the plan it made), so a row is how the
    conversation went and never what was said. The words are one read further,
    per conversation, and that read is recorded.

    A conversation is in the window when its last activity is. Its counts are
    of the whole conversation, so one that began before the window is not
    shown cut in half.
    """
    from sqlalchemy import case, literal, or_
    from sqlalchemy.dialects.postgresql import aggregate_order_by

    from sql import ActivityEvent, FeedbackRecord, LLMUsage

    window = _window(days, since, until)
    size, start = _page(limit, offset, 50, 1000)

    event = ActivityEvent
    conversation_id = event.props["session_id"].astext
    is_turn = event.event_type == "chat.turn"
    made_plan = event.event_type == "chat.plan_generated"
    how_it_ended = func.coalesce(event.props["outcome"].astext, "ok")
    read_as = event.props["intent"].astext
    took = event.props["latency_ms"].astext
    latency = case((took.op("~")(r"^[0-9]+(\.[0-9]+)?$"), took.cast(Numeric)), else_=None)
    # A refused or failed turn was routed nowhere; in a path it is the step.
    step = case((how_it_ended != "ok", how_it_ended), else_=read_as)

    # Who was talking is on the gateway's rows for the same visit: FoodChat's
    # own reports do not all say whether the caller was a guest.
    guest_visits = select(event.client_session_id).where(
        event.client_session_id.isnot(None),
        event.is_guest.is_(True),
        event.occurred_at >= window.since,
    )
    lookback = window.since - CONVERSATION_LOOKBACK
    unhappy_visits = select(FeedbackRecord.client_session_id).where(
        FeedbackRecord.client_session_id.isnot(None),
        FeedbackRecord.target_type == "chat_message",
        FeedbackRecord.rating_value.in_(_NEGATIVE_VALUES),
        FeedbackRecord.occurred_at >= lookback,
    )

    conv = (
        select(
            conversation_id.label("id"),
            func.min(event.occurred_at).label("first_at"),
            func.max(event.occurred_at).label("last_at"),
            func.count().filter(is_turn).label("turns"),
            func.count().filter(is_turn, how_it_ended == "error").label("failed"),
            func.count().filter(is_turn, how_it_ended == "busy").label("busy"),
            func.count().filter(made_plan).label("plans"),
            func.count()
            .filter(made_plan, event.props["refinement"].astext == "true")
            .label("refined"),
            func.count().filter(event.event_type == "chat.plan_saved").label("saved"),
            func.avg(latency).filter(is_turn).label("avg_latency"),
            func.max(latency).filter(is_turn).label("max_latency"),
            func.array_agg(aggregate_order_by(step, event.occurred_at.asc(), event.id.asc()))
            .filter(is_turn)
            .label("steps"),
            func.array_agg(func.distinct(read_as))
            .filter(is_turn, read_as.isnot(None))
            .label("intents"),
            func.array_agg(func.distinct(event.client_session_id))
            .filter(event.client_session_id.isnot(None))
            .label("visits"),
            func.array_agg(func.distinct(event.request_id))
            .filter(is_turn, event.request_id.isnot(None))
            .label("requests"),
            func.bool_or(
                func.coalesce(event.is_guest, False)
                | event.client_session_id.in_(guest_visits)
            ).label("guest"),
            func.bool_or(event.client_session_id.in_(unhappy_visits)).label("unhappy"),
            func.max(event.user_id).label("user_id"),
        )
        .where(
            event.event_type.in_(_CHAT_EVENTS),
            conversation_id.isnot(None),
            # Bounded: every page of the list (and every export page) used to
            # re-aggregate every chat event in the retention period.
            event.occurred_at >= lookback,
            event.occurred_at <= window.until,
        )
        .group_by(conversation_id)
        .subquery("conv")
    )

    in_window = conv.c.last_at.between(window.since, window.until)
    filters = [in_window]
    if intent:
        filters.append(literal(intent) == func.any(conv.c.intents))
    if outcome == "failed":
        filters.append(conv.c.failed > 0)
    elif outcome == "plans":
        filters.append(conv.c.plans > 0)
    elif outcome == "no_plan":
        filters.append(conv.c.plans == 0)
    elif outcome == "saved":
        filters.append(conv.c.saved > 0)
    elif outcome == "rated_down":
        filters.append(conv.c.unhappy.is_(True))
    if who == "guests":
        filters.append(conv.c.guest.is_(True))
    elif who == "signed_in":
        filters.append(func.coalesce(conv.c.guest, False).is_(False))
    if search and search.strip():
        # A conversation's id, or the reference of a visit it happened in:
        # whichever of the two somebody is holding.
        term = search.strip()
        filters.append(
            or_(
                conv.c.id.ilike(f"{term}%"),
                func.array_to_string(conv.c.visits, " ").ilike(f"%{term}%"),
            )
        )
    if min_turns:
        filters.append(conv.c.turns >= max(1, int(min_turns)))

    async with _report_session() as db:
        summed = (
            await db.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(conv.c.turns), 0),
                    func.coalesce(func.sum(conv.c.failed), 0),
                    func.coalesce(func.sum(conv.c.plans), 0),
                    func.coalesce(func.sum(conv.c.saved), 0),
                    func.count().filter(conv.c.plans > 0),
                    func.count().filter(conv.c.saved > 0),
                    func.count().filter(conv.c.failed > 0),
                    func.count().filter(conv.c.guest.is_(True)),
                    func.count().filter(conv.c.unhappy.is_(True)),
                    func.percentile_cont(0.5).within_group(conv.c.avg_latency),
                ).where(*filters)
            )
        ).one()
        rows = (
            await db.execute(
                select(conv)
                .where(*filters)
                .order_by(conv.c.last_at.desc(), conv.c.id.asc())
                .limit(size)
                .offset(start)
            )
        ).all()

        # What FoodChat read turns as, across the period (not the filtered
        # set), so the list can offer each as a filter with its size.
        intents = (
            await db.execute(
                select(read_as, func.count(func.distinct(conversation_id)), func.count())
                .where(
                    is_turn,
                    conversation_id.isnot(None),
                    event.occurred_at.between(window.since, window.until),
                )
                .group_by(read_as)
                .order_by(func.count(func.distinct(conversation_id)).desc())
                .limit(40)
            )
        ).all()

        requests = [rid for row in rows for rid in (row.requests or [])]
        visits = sorted({sid for row in rows for sid in (row.visits or [])})
        spend: Dict[str, Any] = {}
        if requests:
            spend = {
                rid: (int(calls or 0), float(cost or 0))
                for rid, calls, cost in (
                    await db.execute(
                        select(LLMUsage.request_id, func.count(), func.sum(LLMUsage.cost_usd))
                        .where(LLMUsage.request_id.in_(requests))
                        .group_by(LLMUsage.request_id)
                    )
                ).all()
            }
        ratings = []
        if visits:
            ratings = (
                await db.execute(
                    select(
                        FeedbackRecord.client_session_id,
                        FeedbackRecord.occurred_at,
                        FeedbackRecord.rating_value,
                        FeedbackRecord.reason,
                        FeedbackRecord.comment,
                    )
                    .where(
                        FeedbackRecord.client_session_id.in_(visits),
                        FeedbackRecord.target_type == "chat_message",
                    )
                    .order_by(FeedbackRecord.occurred_at.asc())
                )
            ).all()

    conversations = [_conversation_row(row, spend) for row in rows]
    _attach_chat_ratings(conversations, rows, ratings)

    return {
        **window,
        "total": int(summed[0] or 0),
        "offset": start,
        "limit": size,
        "totals": {
            "conversations": int(summed[0] or 0),
            "turns": int(summed[1] or 0),
            "failed_turns": int(summed[2] or 0),
            "plans_generated": int(summed[3] or 0),
            "plans_saved": int(summed[4] or 0),
            "with_a_plan": int(summed[5] or 0),
            "with_a_saved_plan": int(summed[6] or 0),
            "with_a_failed_turn": int(summed[7] or 0),
            "by_guests": int(summed[8] or 0),
            "rated_down": int(summed[9] or 0),
            # The middle conversation's average wait for a reply.
            "median_latency_ms": int(summed[10]) if summed[10] is not None else None,
        },
        "intents": [
            {"intent": name, "conversations": int(n or 0), "turns": int(turns or 0)}
            for name, n, turns in intents
            if name
        ],
        "conversations": conversations,
    }


def _conversation_row(row: Any, spend: Dict[str, Any]) -> Dict[str, Any]:
    """One conversation as the list shows it: how it went, never what was said."""
    calls = sum(spend.get(rid, (0, 0.0))[0] for rid in (row.requests or []))
    cost = sum(spend.get(rid, (0, 0.0))[1] for rid in (row.requests or []))
    return {
        "conversation_id": row.id,
        "started_at": _iso(row.first_at),
        "ended_at": _iso(row.last_at),
        "duration_seconds": (
            int((row.last_at - row.first_at).total_seconds())
            if row.first_at and row.last_at
            else None
        ),
        "turns": int(row.turns or 0),
        "failed_turns": int(row.failed or 0),
        "busy_turns": int(row.busy or 0),
        "plans_generated": int(row.plans or 0),
        "plans_refined": int(row.refined or 0),
        "plans_saved": int(row.saved or 0),
        "path": _collapse(list(row.steps or [])),
        "intents": sorted(name for name in (row.intents or []) if name),
        "avg_latency_ms": int(row.avg_latency) if row.avg_latency is not None else None,
        "max_latency_ms": int(row.max_latency) if row.max_latency is not None else None,
        # The visits it happened in: where its story is, and how a reference
        # quoted from a page footer finds it.
        "visits": sorted(row.visits or []),
        "who": "guest" if row.guest else "signed_in",
        # Present only where the person agreed to be identified.
        "user_id": row.user_id,
        "llm_calls": calls,
        "cost_usd": round(cost, 6),
        "rated_up": 0,
        "rated_down": 0,
        "down_reasons": [],
    }


def _attach_chat_ratings(
    conversations: List[Dict[str, Any]], rows: List[Any], ratings: List[Any]
) -> None:
    """Hang each chat rating on the conversation it was most likely about.

    A rating names a message and the visit it was left in, not a conversation.
    It goes to the conversation that was under way in that visit when it was
    left: the latest one there that had already begun.
    """
    by_visit: Dict[str, List[Any]] = {}
    for index, row in enumerate(rows):
        for visit in row.visits or []:
            by_visit.setdefault(visit, []).append((row.first_at, index))
    for visit, at, value, reason, comment in ratings:
        begun = [
            (first, index)
            for first, index in by_visit.get(visit, [])
            if first is None or at is None or first <= at
        ] or by_visit.get(visit, [])
        if not begun:
            continue
        _first, index = max(
            begun, key=lambda pair: pair[0] or datetime.min.replace(tzinfo=timezone.utc)
        )
        target = conversations[index]
        if value in _NEGATIVE_VALUES:
            target["rated_down"] += 1
            said = (comment or reason or "").strip()
            if said and len(target["down_reasons"]) < 2:
                target["down_reasons"].append(said[:120])
        elif value:
            target["rated_up"] += 1


#: Conversations read from FoodChat at once while an export is assembled.
EXPORT_CONCURRENCY = 4


async def conversations_with_transcripts(
    conversations: List[Dict[str, Any]],
):
    """Each conversation with what was said in it, in the order given.

    For an export: the list's row, then FoodChat's own record of the
    conversation (its messages, and every plan with what it was asked for).
    Read a few at a time so a long export is not one conversation per round
    trip, and in order so the file reads like the list it came from. A
    conversation FoodChat no longer holds is still a line, saying so.
    """
    import asyncio

    for begin in range(0, len(conversations), EXPORT_CONCURRENCY):
        batch = conversations[begin:begin + EXPORT_CONCURRENCY]
        reads = await asyncio.gather(
            *(conversation_transcript(row["conversation_id"]) for row in batch)
        )
        for row, read in zip(batch, reads):
            transcript = read.get("transcript") or {}
            yield {
                **row,
                "available": bool(read.get("available")),
                "reason": read.get("reason"),
                "truncated": bool(transcript.get("truncated")),
                "messages": [
                    {
                        "id": message.get("id"),
                        "role": message.get("role"),
                        "content": message.get("content"),
                        "truncated": bool(message.get("truncated")),
                        "intent": message.get("intent"),
                        "plan_id": message.get("plan_id"),
                        "timestamp": message.get("timestamp"),
                    }
                    for message in transcript.get("messages") or []
                ],
                "plans": transcript.get("plans") or [],
            }


async def complaint_counts(target_type: str, target_ids: List[str]) -> Dict[str, Dict[str, int]]:
    """Open and total complaints for a set of things, in one statement.

    So a curation list can carry a badge. Until this, a report could only be
    found by opening the recipe you already suspected — which is the wrong way
    round: the list is where you go to find out *which* one to suspect.

    Keyed by target id; ids with nothing against them are simply absent, so a
    caller renders a badge only where there is something to say.
    """
    wanted = [str(t) for t in target_ids if t]
    if not wanted:
        return {}
    from sql import FeedbackRecord

    try:
        async with _report_session() as db:
            rows = (
                await db.execute(
                    select(
                        FeedbackRecord.target_id,
                        func.count(),
                        func.count().filter(FeedbackRecord.status != "resolved"),
                    )
                    .where(
                        FeedbackRecord.target_type == target_type,
                        FeedbackRecord.target_id.in_(wanted),
                    )
                    .group_by(FeedbackRecord.target_id)
                )
            ).all()
    except Exception:
        # A badge is not worth failing the list it sits on.
        logger.debug("analytics.complaint_counts_failed", exc_info=True)
        return {}
    return {
        str(target_id): {"total": int(total), "open": int(open_count or 0)}
        for target_id, total, open_count in rows
    }
