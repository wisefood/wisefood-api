"""The sessions board and the conversations list against a real Postgres.

Needs a database with schemas/50_analytics.sql, 51 and 52 applied, at the
POSTGRES_* settings — like test_sharing_e2e.py. Auth and FoodChat are stubbed
at their seams; the SQL is what is under test, because that is where each of
these went wrong: a board that could only list visits with a device record, a
product filter that matched a request, counts that included the recorder's
own failed deliveries.

The visits are shaped like the month that prompted this: guests whose browser
sent no device record, a dashboard that reads FoodChat on every load, and one
reviewer whose browser blocks the page-view batches.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

import main

pytestmark = pytest.mark.asyncio(loop_scope="module")

#: Far from any real activity, so the cleanup below can never touch real rows
#: in a shared development database.
NOW = datetime(2031, 3, 4, 12, 0, tzinfo=timezone.utc)
WINDOW = {"since": (NOW - timedelta(days=2)).isoformat(), "until": (NOW + timedelta(hours=1)).isoformat()}
PREFIX = "e2e-console-"
REVIEWER = "e2e-console-visit-reviewer"

EXPERT = {"sub": "e2e-console-expert", "email": "expert@wisefood.gr",
          "realm_access": {"roles": ["expert"]}}


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


async def _sql(statement, **params):
    from sqlalchemy import text

    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY

    async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
        await db.execute(text(statement), params)
        await db.commit()


async def _event(visit, minutes, app, kind, *, route=None, method=None, status=None, props=None,
                 guest=False, user=None, request_id=None):
    await _sql(
        "insert into analytics.event (occurred_at, received_at, request_id, client_session_id,"
        " user_id, is_guest, app, client, event_type, route, method, status, props)"
        " values (:at, :at, :rid, :visit, :user, :guest, :app, 'e2e', :kind, :route, :method,"
        " :status, cast(:props as jsonb))",
        at=ago(minutes), rid=request_id, visit=PREFIX + visit, user=user, guest=guest, app=app,
        kind=kind, route=route, method=method, status=status, props=json.dumps(props or {}),
    )


async def _dashboard(visit, minutes, **who):
    """What every dashboard load does: reads plans from FoodChat, asks for a profile."""
    await _event(visit, minutes, "foodchat", "http.request", method="GET", status=200,
                 route="/api/v1/foodchat/members/{member_id}/current-plans", **who)
    await _event(visit, minutes, "platform", "http.request", method="GET", status=404,
                 route="/api/v1/members/{member_id}/profile", **who)
    await _event(visit, minutes, "platform", "page.view", props={"path": "/dashboard"}, **who)


async def _turn(visit, minutes, conversation, intent, *, outcome="ok", latency=9000, plan=None,
                request_id=None, **who):
    conversation = PREFIX + conversation
    if plan:
        await _event(visit, minutes + 0.01, "foodchat", "chat.plan_generated", request_id=request_id,
                     props={"session_id": conversation, "plan_id": plan, "plan_type": "daily",
                            "refinement": intent == "refine_plan"})
    await _event(visit, minutes, "foodchat", "chat.turn", request_id=request_id, user=who.get("user"),
                 props={"session_id": conversation, "intent": intent, "outcome": outcome,
                        "latency_ms": latency, "plan_id": plan})


async def _browser_error(visit, minutes, kind, name, message, path, fingerprint):
    await _sql(
        "insert into analytics.client_error (occurred_at, received_at, client_session_id, is_guest,"
        " app, fingerprint, kind, name, message, culprit, url_path, handled, breadcrumbs, context)"
        " values (:at, :at, :visit, false, 'platform', :fp, :kind, :name, :message, :path, :path,"
        " true, '[]'::jsonb, '{}'::jsonb)",
        at=ago(minutes), visit=PREFIX + visit, fp=PREFIX + fingerprint, kind=kind, name=name,
        message=message, path=path,
    )


async def _wipe():
    for table, column in (
        ("event", "client_session_id"), ("client_error", "client_session_id"),
        ("client_session", "session_id"), ("feedback", "client_session_id"),
        ("llm_usage", "request_id"),
    ):
        await _sql(f"delete from analytics.{table} where {column} like :prefix", prefix=PREFIX + "%")


@pytest_asyncio.fixture(loop_scope="module", scope="module", autouse=True)
async def a_month_like_the_real_one():
    await _wipe()

    # Guests who only opened the dashboard: FoodChat was read, nothing was said.
    for n in range(3):
        await _dashboard(f"visit-dash-{n}", 600 + n, guest=True)

    # A guest who used the recipes.
    await _dashboard("visit-recipes", 500, guest=True)
    await _event("visit-recipes", 499, "recipewrangler", "recipe.view", props={"recipe_id": "r1"}, guest=True)

    # Guests who talked to FoodChat. No device record for any of them.
    await _dashboard("visit-chat-a", 400, guest=True)
    await _turn("visit-chat-a", 399, "conv-a", "daily_plan", plan="pa1", request_id=PREFIX + "req-a1")
    await _turn("visit-chat-a", 397, "conv-a", "edit_plan_slot", plan="pa2", latency=15000)
    await _event("visit-chat-a", 396, "foodchat", "chat.plan_saved",
                 props={"session_id": PREFIX + "conv-a", "plan_id": "pa2"})
    await _dashboard("visit-chat-b", 300, guest=True)
    await _turn("visit-chat-b", 299, "conv-b", "weekly_plan", outcome="error", latency=60000)
    await _turn("visit-chat-b", 298, "conv-b2", "chat", latency=2000)
    await _sql(
        "insert into analytics.llm_usage (occurred_at, request_id, app, model, total_tokens, cost_usd)"
        " values (:at, :rid, 'foodchat', 'm', 900, 0.0125), (:at, :rid, 'foodchat', 'm', 300, 0.0040)",
        at=ago(399), rid=PREFIX + "req-a1",
    )

    # A signed-in reviewer with a device record, whose browser blocks page-view batches.
    await _sql(
        "insert into analytics.client_session (session_id, started_at, last_seen_at, user_id,"
        " is_guest, browser, os, device_type, is_bot, viewport_w, country, errors)"
        " values (:id, :at, :at, 'e2e-console-member', false, 'Firefox', 'macOS', 'desktop', false,"
        " 1500, 'GR', 49)",
        id=REVIEWER, at=ago(120),
    )
    visit = "visit-reviewer"
    await _dashboard(visit, 119, user="e2e-console-member")
    await _turn(visit, 118, "conv-signed", "daily_plan", plan="pl1", user="e2e-console-member")
    await _turn(visit, 116, "conv-signed", "refine_plan", plan="pl2", user="e2e-console-member")
    for n in range(46):
        await _browser_error(visit, 119 - n * 0.5, "http", "NetworkError",
                             "POST /rest/api/v1/analytics/events failed",
                             "/rest/api/v1/analytics/events", "fp-ingest")
    await _browser_error(visit, 119, "http", "HTTP 404", "GET /rest/api/v1/members/[uuid]/profile -> 404",
                         "/rest/api/v1/members/[uuid]/profile", "fp-profile")
    for n in range(3):
        await _browser_error(visit, 110 - n, "resource", "img failed to load", "/img/mofongo.jpg",
                             "/img/mofongo.jpg", "fp-img")
    await _event(visit, 108, "foodscholar", "http.request", method="GET", status=500,
                 route="/api/v1/foodscholar/qa/tips", user="e2e-console-member")
    await _sql(
        "insert into analytics.feedback (occurred_at, client_session_id, app, target_type, target_id,"
        " rating_kind, rating_value, comment, source, status)"
        " values (:at, :visit, 'foodchat', 'chat_message', '991', 'thumbs', 'down',"
        " 'The plan ignored that I am vegetarian', 'ui', 'new')",
        at=ago(115), visit=REVIEWER,
    )

    yield
    await _wipe()


@pytest_asyncio.fixture(loop_scope="module")
async def console(monkeypatch):
    import auth as auth_module

    async def verify(token):
        return EXPERT

    monkeypatch.setattr(auth_module, "api_verify_token", verify)
    async with AsyncClient(
        transport=ASGITransport(app=main.api), base_url="http://t",
        headers={"Authorization": "Bearer test-token"},
    ) as c:
        yield c


async def _board(console, **params):
    response = await console.get("/api/v1/analytics/board", params={**WINDOW, "limit": 200, **params})
    assert response.status_code == 200, response.text
    board = response.json()["result"]
    board["mine"] = {
        row["session_id"][len(PREFIX):]: row
        for row in board["sessions"] if row["session_id"].startswith(PREFIX)
    }
    return board


async def _conversations(console, **params):
    response = await console.get("/api/v1/analytics/foodchat/conversations",
                                 params={**WINDOW, "limit": 200, **params})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    result["mine"] = {
        row["conversation_id"][len(PREFIX):]: row
        for row in result["conversations"] if row["conversation_id"].startswith(PREFIX)
    }
    return result


async def test_a_visit_is_listed_whether_or_not_its_browser_described_itself(console):
    board = await _board(console)
    assert set(board["mine"]) == {
        "visit-dash-0", "visit-dash-1", "visit-dash-2", "visit-recipes",
        "visit-chat-a", "visit-chat-b", "visit-reviewer",
    }
    assert board["mine"]["visit-reviewer"]["has_device"] is True
    assert board["mine"]["visit-chat-a"]["has_device"] is False
    assert board["mine"]["visit-chat-a"]["is_guest"] is True
    assert board["without_device"] >= 6
    # Newest first, across both kinds of row.
    order = [row["session_id"] for row in board["sessions"] if row["session_id"].startswith(PREFIX)]
    assert order[0] == REVIEWER and order[-1].endswith("visit-dash-2")


async def test_the_foodchat_filter_means_somebody_talked_to_foodchat(console):
    board = await _board(console, app="foodchat")
    assert set(board["mine"]) == {"visit-chat-a", "visit-chat-b", "visit-reviewer"}
    # The dashboard-only visits read FoodChat too, and are not FoodChat visits.
    assert (await _board(console))["mine"]["visit-dash-0"]["did"]["apps"] == []
    assert board["mine"]["visit-chat-a"]["did"]["apps"] == ["foodchat"]
    assert set((await _board(console, app="recipewrangler"))["mine"]) == {"visit-recipes"}


async def test_an_error_count_is_of_things_that_broke(console):
    row = (await _board(console))["mine"]["visit-reviewer"]
    # One image, three times. Not the 46 undelivered batches, not the "no
    # profile yet", and not the browser's copy of either.
    assert row["errors"] == 1
    assert row["failed_requests"] == 1  # the 500
    assert (await _board(console))["mine"]["visit-dash-0"]["failed_requests"] == 0
    assert set((await _board(console, has_errors="true"))["mine"]) == {"visit-reviewer"}
    assert "visit-reviewer" not in (await _board(console, has_errors="false"))["mine"]
    assert set((await _board(console, activity="needs_look"))["mine"]) == {"visit-reviewer"}


async def test_a_device_filter_only_matches_visits_with_a_device(console):
    assert set((await _board(console, browser="Firefox"))["mine"]) == {"visit-reviewer"}
    assert set((await _board(console, user_id="e2e-console-member"))["mine"]) == {"visit-reviewer"}
    assert set((await _board(console, search=PREFIX + "visit-chat"))["mine"]) == {"visit-chat-a", "visit-chat-b"}


async def test_the_story_says_what_went_wrong_once(console):
    response = await console.get(f"/api/v1/analytics/sessions/{REVIEWER}")
    assert response.status_code == 200, response.text
    session = response.json()["result"]
    told = [
        (m["kind"], m.get("repeats"))
        for chapter in session["story"]["chapters"] for m in chapter["moments"]
        if m["kind"] in ("error", "client_error")
    ]
    assert told == [("client_error", 3), ("error", 1)]
    assert session["errors"] == 1  # failed requests somebody could have felt

    device = (await console.get(f"/api/v1/analytics/sessions/{REVIEWER}/device")).json()["result"]
    assert [(e["name"], e["repeats"]) for e in device["errors"]] == [("img failed to load", 3)]
    assert device["undelivered_batches"] == 46


async def test_conversations_are_a_list(console):
    result = await _conversations(console)
    assert set(result["mine"]) == {"conv-a", "conv-b", "conv-b2", "conv-signed"}

    kept = result["mine"]["conv-a"]
    assert (kept["turns"], kept["plans_generated"], kept["plans_saved"]) == (2, 2, 1)
    assert [step["step"] for step in kept["path"]] == ["daily_plan", "edit_plan_slot"]
    assert kept["who"] == "guest" and kept["visits"] == [PREFIX + "visit-chat-a"]
    assert (kept["avg_latency_ms"], kept["max_latency_ms"]) == (12000, 15000)
    assert (kept["llm_calls"], kept["cost_usd"]) == (2, 0.0165)

    theirs = result["mine"]["conv-signed"]
    assert theirs["who"] == "signed_in" and theirs["plans_refined"] == 1
    assert theirs["rated_down"] == 1
    assert theirs["down_reasons"] == ["The plan ignored that I am vegetarian"]
    assert {row["intent"] for row in result["intents"]} >= {"daily_plan", "weekly_plan", "chat"}


async def test_conversations_can_be_narrowed_by_how_they_went(console):
    async def only(**params):
        return set((await _conversations(console, **params))["mine"])

    assert await only(outcome="failed") == {"conv-b"}
    assert await only(outcome="saved") == {"conv-a"}
    assert await only(outcome="no_plan") == {"conv-b", "conv-b2"}
    assert await only(outcome="rated_down") == {"conv-signed"}
    assert await only(who="guests") == {"conv-a", "conv-b", "conv-b2"}
    assert await only(who="signed_in") == {"conv-signed"}
    assert await only(intent="refine_plan") == {"conv-signed"}
    assert await only(search=REVIEWER) == {"conv-signed"}
    assert await only(search=PREFIX + "conv-b") == {"conv-b", "conv-b2"}
    assert await only(min_turns=2) == {"conv-a", "conv-signed"}

    refused = await console.get("/api/v1/analytics/foodchat/conversations",
                                params={**WINDOW, "outcome": "went_well"})
    assert refused.status_code >= 400


async def test_the_list_downloads_as_a_spreadsheet(console):
    response = await console.get("/api/v1/analytics/foodchat/conversations.csv",
                                 params={**WINDOW, "who": "signed_in"})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    lines = [line for line in response.text.splitlines() if PREFIX + "conv-signed" in line]
    assert len(lines) == 1 and "daily_plan > refine_plan" in lines[0]
    assert "e2e-console-member" not in response.text and "user_id" not in response.text


async def test_conversations_download_with_what_was_said(console, monkeypatch):
    from analytics import RECORDER
    from backend.foodchat import FOODCHAT

    async def transcript(endpoint, *args, **kwargs):
        conversation = endpoint.split("/sessions/")[1].split("/")[0]
        return {"session_id": conversation, "truncated": False, "plans": [],
                "messages": [{"id": 1, "role": "user", "content": "A vegetarian day, please",
                              "truncated": False, "intent": "daily_plan", "plan_id": None,
                              "timestamp": "2031-03-04T10:02:00+00:00"}]}

    recorded = []
    monkeypatch.setattr(FOODCHAT, "review_get", transcript)
    monkeypatch.setattr(RECORDER, "record_event",
                        lambda kind, **fields: recorded.append((kind, fields.get("props") or {})))

    response = await console.get("/api/v1/analytics/foodchat/conversations.jsonl",
                                 params={**WINDOW, "search": PREFIX + "conv"})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    records = [json.loads(line) for line in response.text.splitlines() if line]
    mine = {r["conversation_id"][len(PREFIX):]: r for r in records}
    assert set(mine) == {"conv-a", "conv-b", "conv-b2", "conv-signed"}
    assert int(response.headers["x-total-count"]) == 4

    record = mine["conv-signed"]
    assert record["available"] and record["messages"][0]["content"] == "A vegetarian day, please"
    # How it went travels with what was said; who it was does not.
    assert record["turns"] == 2 and "user_id" not in record
    assert "e2e-console-member" not in response.text

    # The export, and each conversation in it, are on the record.
    assert [props["rows"] for kind, props in recorded if kind == "expert.conversations_exported"] == [4]
    read = {props["session_id"] for kind, props in recorded if kind == "expert.conversation_read"}
    assert read == {PREFIX + name for name in mine}


async def test_a_member_cannot_read_any_of_it(monkeypatch):
    import auth as auth_module

    async def verify(token):
        return {"sub": "someone", "realm_access": {"roles": ["user"]}}

    monkeypatch.setattr(auth_module, "api_verify_token", verify)
    async with AsyncClient(
        transport=ASGITransport(app=main.api), base_url="http://t",
        headers={"Authorization": "Bearer test-token"},
    ) as client:
        for path in ("/foodchat/conversations", "/foodchat/conversations.csv",
                     "/foodchat/conversations.jsonl", "/board"):
            response = await client.get(f"/api/v1/analytics{path}", params=WINDOW)
            assert response.status_code in (401, 403), path
