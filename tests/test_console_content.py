"""The console shows what people did, and lets a reviewer take it away.

Three rules, and what each replaced:

* A product was used when something was done in it. Any request to FoodChat
  used to count, and the dashboard makes several on every load.
* Trouble is told once, and only what was trouble. The browser reported each
  batch of page views it could not post as an error, the app's ordinary "no
  profile yet" was a failed request, and every failure was told twice.
* Conversations are a list that can be read and taken away. There was none.

These pin the rules; `test_console_content_e2e.py` runs the queries.
"""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import main  # noqa: F401 — `sql` imports `backend.postgres`, which needs config

from analytics import noise, reports, story
from analytics.story import build_story

T0 = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def failed(seconds, route, status, method="GET"):
    return {"occurred_at": at(seconds), "event_type": "http.request", "app": "platform",
            "route": route, "method": method, "status": status, "props": {}}


def browser_error(seconds, name, message, path=None):
    return {"occurred_at": at(seconds), "name": name, "message": message,
            "url_path": path, "handled": True}


def page(seconds, path="/dashboard"):
    return {"occurred_at": at(seconds), "event_type": "page.view", "app": "platform",
            "props": {"path": path}}


def tell(events=(), client_errors=()):
    return build_story(
        journey={"foodchat": {"conversations": []}, "foodscholar": {"questions": []}},
        searches=[], events=list(events), feedback=[], client_errors=list(client_errors),
    )


def moments(result):
    return [m for chapter in result["chapters"] for m in chapter["moments"]]


PAGE_VIEWS_BLOCKED = "POST /rest/api/v1/analytics/events failed"


class TestWhatIsNotSomethingGoingWrong:
    def test_the_recorder_delivering_itself_is_named_by_method_and_address(self):
        assert noise.is_ingest_call("POST", "/rest/api/v1/analytics/events")
        assert noise.is_ingest_call("POST", "/api/v1/analytics/errors")
        assert noise.is_ingest_call("GET", "/api/v1/analytics/client-flags")

    def test_the_console_reading_the_same_addresses_is_not(self):
        # Somebody opening the error list, a session, an error group.
        assert not noise.is_ingest_call("GET", "/api/v1/analytics/errors")
        assert not noise.is_ingest_call("GET", "/api/v1/analytics/sessions/k3f9-2xa7-m4qd")
        assert not noise.is_ingest_call("POST", "/api/v1/analytics/errors/abc123")
        assert not noise.is_ingest_call("POST", "/api/v1/foodchat/sessions")

    def test_no_profile_yet_is_an_answer(self):
        route = "/api/v1/members/{member_id}/profile"
        assert noise.is_expected_response("GET", route, 404)
        # The same address failing any other way is a failure.
        assert not noise.is_expected_response("GET", route, 500)
        assert not noise.is_expected_response("POST", route, 404)

    def test_a_browsers_address_is_matched_to_the_gateways_route(self):
        assert noise.same_route(
            "/api/v1/members/{member_id}/profile", "/rest/api/v1/members/[uuid]/profile"
        )
        assert noise.same_route(
            "/api/v1/foodchat/tools/{tool_name}", "/rest/api/v1/foodchat/tools/search_recipes"
        )
        assert not noise.same_route(
            "/api/v1/members/{member_id}/profile", "/rest/api/v1/members/[uuid]/favorites"
        )
        assert not noise.same_route("/api/v1/members/{member_id}", "/rest/api/v1/members/[uuid]/profile")

    def test_only_an_answered_call_can_repeat_the_gateway(self):
        gateway = [(at(10), "GET", "/api/v1/foodscholar/qa/tips", 500)]
        assert noise.echoes_gateway("GET /rest/api/v1/foodscholar/qa/tips -> 500", at(11), gateway)
        # A different status, a different time, or a call that never arrived.
        assert not noise.echoes_gateway("GET /rest/api/v1/foodscholar/qa/tips -> 404", at(11), gateway)
        assert not noise.echoes_gateway("GET /rest/api/v1/foodscholar/qa/tips -> 500", at(120), gateway)
        assert not noise.echoes_gateway("GET /rest/api/v1/foodscholar/qa/tips failed", at(11), gateway)

    def test_an_expected_route_reads_as_a_browser_address(self):
        import re

        pattern = noise._route_regex("/api/v1/members/{member_id}/profile")
        assert re.search(pattern, "/rest/api/v1/members/[uuid]/profile")
        assert not re.search(pattern, "/rest/api/v1/members/[uuid]/profile/photo")


class TestTroubleIsToldOnce:
    def test_the_same_error_again_is_one_moment_that_says_how_often(self):
        result = tell(
            events=[page(0)],
            client_errors=[
                browser_error(10 + i, "img failed to load", "/img/soup.jpg", "/img/soup.jpg")
                for i in range(5)
            ],
        )
        errors = [m for m in moments(result) if m["kind"] == "client_error"]
        assert len(errors) == 1
        assert errors[0]["repeats"] == 5 and errors[0]["last_offset_seconds"] == 14
        # One thing went wrong, five times: the chapter counts the thing.
        assert result["chapters"][0]["counts"]["errors"] == 1
        assert result["moments"] == 2 and result["total"] == 2

    def test_a_different_error_is_its_own_moment(self):
        result = tell(client_errors=[
            browser_error(1, "img failed to load", "/img/a.jpg", "/img/a.jpg"),
            browser_error(2, "img failed to load", "/img/b.jpg", "/img/b.jpg"),
        ])
        assert [m.get("repeats") for m in moments(result)] == [1, 1]

    def test_coming_back_later_tells_it_again(self):
        """A repeat belongs to its part of the visit, not to the whole of it."""
        result = tell(client_errors=[
            browser_error(0, "TypeError", "x is null", "/foodchat"),
            browser_error(3 * 3600, "TypeError", "x is null", "/foodchat"),
        ])
        assert len(result["chapters"]) == 2
        assert [m["repeats"] for m in moments(result)] == [1, 1]

    def test_the_same_failed_request_again_is_one_moment(self):
        result = tell(events=[
            failed(1, "/api/v1/foodscholar/qa/tips", 500),
            failed(2, "/api/v1/foodscholar/qa/tips", 500),
            failed(3, "/api/v1/recipewrangler/recipes/count", 500),
        ])
        assert [(m["route"], m["repeats"]) for m in moments(result)] == [
            ("/api/v1/foodscholar/qa/tips", 2),
            ("/api/v1/recipewrangler/recipes/count", 1),
        ]

    def test_repeats_do_not_use_up_the_storys_allowance(self, monkeypatch):
        """Forty-six copies of one error used to push the visit off the page."""
        monkeypatch.setattr(story, "MAX_STORY_MOMENTS", 3)
        result = tell(
            events=[page(100, "/foodchat"), page(101, "/recipes")],
            client_errors=[
                browser_error(i, "img failed to load", "/img/a.jpg", "/img/a.jpg") for i in range(46)
            ],
        )
        assert result["moments"] == 3 and not result["truncated"]
        assert moments(result)[0]["repeats"] == 46


class TestTheRecorderDoesNotReportOnItself:
    def test_page_views_that_could_not_be_posted_are_not_moments(self):
        result = tell(
            events=[page(0), failed(5, "/api/v1/analytics/events", 429, method="POST")],
            client_errors=[
                browser_error(i, "NetworkError", PAGE_VIEWS_BLOCKED, "/rest/api/v1/analytics/events")
                for i in range(1, 47)
            ],
        )
        assert [m["kind"] for m in moments(result)] == ["page"]

    def test_the_gateway_refuses_to_store_them_from_an_older_client(self):
        from routers import analytics

        source = inspect.getsource(analytics.ingest_client_errors)
        assert "is_ingest_error(event.message, event.url_path)" in source
        assert noise.is_ingest_error(PAGE_VIEWS_BLOCKED, "/rest/api/v1/analytics/events")
        assert noise.is_ingest_error("POST /rest/api/v1/analytics/vitals -> 401")
        # Somebody's own request that happens to fail is still theirs.
        assert not noise.is_ingest_error("POST /rest/api/v1/foodchat/sessions failed")
        assert not noise.is_ingest_error("TypeError: e.avatar is null", "/dashboard")

    def test_the_error_list_leaves_the_group_out(self):
        assert "recorder_delivery(ErrorGroup, ErrorGroup.culprit)" in inspect.getsource(
            reports.error_groups
        )


class TestAnAnswerIsNotAFailure:
    def test_no_profile_yet_is_not_a_moment_from_either_side(self):
        result = tell(
            events=[page(0), failed(1, "/api/v1/members/{member_id}/profile", 404)],
            client_errors=[browser_error(
                1.2, "HTTP 404", "GET /rest/api/v1/members/[uuid]/profile -> 404",
                "/rest/api/v1/members/[uuid]/profile",
            )],
        )
        assert [m["kind"] for m in moments(result)] == ["page"]

    def test_a_real_failure_is_told_by_the_gateway_and_not_again_by_the_browser(self):
        result = tell(
            events=[failed(10, "/api/v1/foodscholar/qa/tips", 500)],
            client_errors=[browser_error(
                10.4, "HTTP 500", "GET /rest/api/v1/foodscholar/qa/tips -> 500",
                "/rest/api/v1/foodscholar/qa/tips",
            )],
        )
        assert [(m["kind"], m.get("status")) for m in moments(result)] == [("error", 500)]

    def test_a_failure_only_the_browser_saw_stays(self):
        """A call past the gateway, or one that never arrived, has no other record."""
        result = tell(client_errors=[
            browser_error(1, "HTTP 500", "POST /dc/api/v1/articles/search -> 500", "/dc/api/v1/articles/search"),
            browser_error(2, "NetworkError", "GET /rest/api/v1/foodscholar/qa/tips failed",
                          "/rest/api/v1/foodscholar/qa/tips"),
        ])
        assert [m["name"] for m in moments(result)] == ["HTTP 500", "NetworkError"]

    def test_the_counts_follow_the_same_rules(self):
        assert "felt_failure(ActivityEvent)" in inspect.getsource(reports.session_summary)
        board = inspect.getsource(reports.session_board)
        assert "felt_failure(ActivityEvent)" in board and "real_browser_error(ClientError)" in board


class TestADeviceTabSaysEachErrorOnce:
    def _error(self, fingerprint, seconds, message="x.jpg"):
        return SimpleNamespace(
            fingerprint=fingerprint, kind="resource", name="img failed to load", message=message,
            occurred_at=at(seconds),
            to_dict=lambda: {"fingerprint": fingerprint, "message": message},
        )

    def test_one_fault_is_one_row_with_its_count(self):
        told = reports._errors_told_once(
            [self._error("a", 1), self._error("b", 2, "y.jpg"), self._error("a", 9)]
        )
        assert [(row["fingerprint"], row["repeats"]) for row in told] == [("a", 2), ("b", 1)]
        assert told[0]["last_occurred_at"] == at(9).isoformat()

    def test_undelivered_batches_are_a_number_not_a_list(self):
        source = inspect.getsource(reports.session_device)
        assert '"undelivered_batches"' in source and "~recorder_delivery(ClientError)" in source


class TestTheBoardListsEveryVisit:
    def test_a_visit_needs_activity_not_a_device_record(self):
        """679 visits had activity in a month; 86 had a device record."""
        source = inspect.getsource(reports.session_board)
        assert "full=True" in source
        assert '"without_device"' in source and '"has_device"' in source

    def test_a_visit_without_a_device_has_the_same_shape(self):
        from sql import ClientSession

        row = reports._visit_without_device("s1", at(0), at(60), "u1", None, True)
        device_keys = set(ClientSession(session_id="s2").to_dict())
        assert device_keys <= set(row)
        assert row["has_device"] is False and row["is_guest"] and row["browser"] is None
        assert row["started_at"] == at(0).isoformat()

    def test_using_a_product_is_doing_something_in_it(self):
        """Opening the dashboard reads saved plans from FoodChat; that is not a chat."""
        assert reports._NOT_USE == ("http.request",)
        source = inspect.getsource(reports.session_board)
        assert source.count("notin_(_NOT_USE)") == 2  # the filter, and the row's products
        assert reports._BOARD_PRODUCT_APPS["foodscholar"] == ("foodscholar", "catalog")


class TestConversationsAreAList:
    def _route(self, suffix):
        from routers import analytics

        return next(r for r in analytics.router.routes if r.path.endswith(suffix))

    def test_only_reviewers_may_list_or_export(self):
        # The list and its spreadsheet carry how conversations went, never
        # what was said: reviewers.
        for suffix in ("/foodchat/conversations", "/foodchat/conversations.csv"):
            dependency = self._route(suffix).dependencies[0].dependency
            required = inspect.getclosurevars(dependency).nonlocals.get("required")
            assert sorted(required) == ["admin", "expert"], suffix

    def test_only_admins_may_export_what_was_said(self):
        """The words, in bulk, leaving the platform: administrators only, like
        the raw Langfuse traces that carry the same content."""
        dependency = self._route("/foodchat/conversations.jsonl").dependencies[0].dependency
        required = inspect.getclosurevars(dependency).nonlocals.get("required")
        assert sorted(required) == ["admin"]

    def test_every_way_of_reading_them_is_recorded(self):
        from routers import analytics

        assert '"expert.conversations_reviewed"' in inspect.getsource(analytics.foodchat_conversation_list)
        assert '"expert.report_exported"' in inspect.getsource(analytics.foodchat_conversation_list_csv)
        export = inspect.getsource(analytics.foodchat_conversation_export)
        # The export as a whole, and each conversation in it as a read.
        assert '"expert.conversations_exported"' in export
        assert '"expert.conversation_read"' in export and '"via": "export"' in export

    def test_an_export_is_bounded_and_names_nobody(self):
        from routers import analytics

        assert analytics.MAX_TRANSCRIPT_EXPORT <= 500
        assert 'if key != "user_id"' in inspect.getsource(analytics.foodchat_conversation_export)

    def test_an_unknown_filter_is_refused_rather_than_ignored(self):
        import pytest

        from exceptions import DataError
        from routers import analytics

        with pytest.raises(DataError):
            analytics._conversation_filters(30, None, None, None, "went_well", None, None, None)
        with pytest.raises(DataError):
            analytics._conversation_filters(30, None, None, None, None, "everybody", None, None)
        kept = analytics._conversation_filters(30, None, None, "daily_plan", "failed", "guests", " ", 2)
        assert kept["outcome"] == "failed" and kept["who"] == "guests" and kept["min_turns"] == 2

    def test_a_row_says_how_it_went_and_never_what_was_said(self):
        row = SimpleNamespace(
            id="c1", first_at=at(0), last_at=at(90), turns=3, failed=1, busy=0, plans=2, refined=1,
            saved=1, steps=["daily_plan", "refine_plan", "refine_plan", "error"],
            intents=["refine_plan", "daily_plan"], avg_latency=9100.4, max_latency=14000,
            visits=["v2", "v1"], requests=["r1", "r2"], guest=True, unhappy=False, user_id=None,
        )
        shaped = reports._conversation_row(row, {"r1": (2, 0.01), "r2": (1, 0.002)})
        assert shaped["duration_seconds"] == 90 and shaped["who"] == "guest"
        assert shaped["path"] == [
            {"step": "daily_plan", "repeats": 1}, {"step": "refine_plan", "repeats": 2},
            {"step": "error", "repeats": 1},
        ]
        assert shaped["visits"] == ["v1", "v2"] and shaped["intents"] == ["daily_plan", "refine_plan"]
        assert shaped["llm_calls"] == 3 and shaped["cost_usd"] == 0.012
        assert not {"messages", "content", "text"} & set(shaped)

    def test_a_rating_goes_to_the_conversation_under_way_when_it_was_left(self):
        rows = [
            SimpleNamespace(visits=["v1"], first_at=at(0)),
            SimpleNamespace(visits=["v1"], first_at=at(600)),
            SimpleNamespace(visits=["v2"], first_at=at(0)),
        ]
        conversations = [{"rated_up": 0, "rated_down": 0, "down_reasons": []} for _ in rows]
        reports._attach_chat_ratings(conversations, rows, [
            ("v1", at(300), "down", "wrong_diet", "Ignored that I am vegetarian"),
            ("v1", at(700), "up", None, None),
            ("v9", at(10), "down", None, None),  # a visit that is not on this page
        ])
        assert conversations[0]["rated_down"] == 1
        assert conversations[0]["down_reasons"] == ["Ignored that I am vegetarian"]
        assert conversations[1]["rated_up"] == 1 and conversations[2]["rated_down"] == 0

    def test_a_spreadsheet_row_has_no_nested_cells(self):
        from routers import analytics

        flat = analytics._conversation_csv_row({
            "conversation_id": "c1", "turns": 3,
            "path": [{"step": "daily_plan", "repeats": 1}, {"step": "edit_plan_slot", "repeats": 3}],
            "down_reasons": ["too salty", "no fish"], "visits": ["v1", "v2"], "user_id": "u-1",
        })
        assert "user_id" not in flat
        assert flat["path"] == "daily_plan > edit_plan_slot x3"
        assert flat["down_reasons"] == "too salty | no fish"
        assert analytics._csv_cell(flat["visits"]) == "v1; v2"

    def test_an_export_reads_each_conversation_and_keeps_the_lists_order(self, monkeypatch):
        import asyncio

        async def transcript(conversation_id):
            if conversation_id == "gone":
                return {"available": False, "reason": "This conversation is no longer stored.",
                        "transcript": None}
            return {"available": True, "reason": None, "transcript": {
                "truncated": False,
                "messages": [{"id": 1, "role": "user", "content": f"hello from {conversation_id}",
                              "truncated": False, "intent": "chat", "plan_id": None,
                              "timestamp": "t", "attribution": {"internal": True}}],
                "plans": [{"plan_id": "p1"}],
            }}

        monkeypatch.setattr(reports, "conversation_transcript", transcript)

        async def collect():
            rows = [{"conversation_id": name} for name in ("a", "gone", "b", "c", "d", "e")]
            return [record async for record in reports.conversations_with_transcripts(rows)]

        records = asyncio.run(collect())
        assert [r["conversation_id"] for r in records] == ["a", "gone", "b", "c", "d", "e"]
        assert records[0]["messages"][0]["content"] == "hello from a"
        # Only what a reviewer reads: FoodChat's internal provenance stays behind.
        assert "attribution" not in records[0]["messages"][0]
        assert records[1]["available"] is False and records[1]["messages"] == []
        assert "no longer stored" in records[1]["reason"]
