"""The streamed recipe search: POST /recipewrangler/recipes/search/stream.

The UI shows the search's steps as RecipeWrangler emits them. The gateway's
part is narrow and easy to get subtly wrong, so it is pinned here:

* it is the same search as /recipes/search: same body, same checks, same
  guest budget (one stream is one search), same forwarded identity, built by
  the same code so the two cannot drift;
* everything that can fail before RecipeWrangler starts the stream is an
  ordinary JSON error, with a 404 for a RecipeWrangler that lacks the route
  (the UI's cue to fall back to /recipes/search);
* after the 200, frames go out as they arrive, in order, and the stream
  always ends with one terminal frame, even when RecipeWrangler cannot send
  it; a browser that leaves closes the upstream request.
"""
import asyncio
import base64
import json
import sys

import httpx
import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402

PREFIX = "/api/v1/recipewrangler"
STREAM = f"{PREFIX}/recipes/search/stream"
PLAIN = f"{PREFIX}/recipes/search"
UPSTREAM_STREAM = "/api/v1/recipes/search/stream"
UPSTREAM_PLAIN = "/api/v1/recipes/search"


def frame(event: str, **data) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


STEP_RUNNING = frame("step", seq=1, search_id="s-1", id="understand", kind="understand",
                     status="running", label_key="recipeWrangler.searchSteps.understand.running")
STEP_DONE = frame("step", seq=2, search_id="s-1", id="understand", kind="understand",
                  status="done", label_key="recipeWrangler.searchSteps.understand.done")
RESULTS = frame("results", seq=3, search_id="s-1", results=[{"id": "r-1"}], total=1, facets={})
DONE = frame("done", seq=4, search_id="s-1", elapsed_ms=812)
KEEPALIVE = b": keep-alive\n\n"
FULL_STREAM = STEP_RUNNING + STEP_DONE + RESULTS + DONE

SEARCH_BODY = {
    "question": "vegan dessert under 30 minutes",
    "exclude_allergens": ["peanuts"],
    "diet_tags": ["vegan"],
    "preferred_ingredients": ["banana"],
    "exclude_ingredients": ["mushrooms"],
    "region": "IE",
    "dish_types": ["desserts"],
    "cuisines": ["italian"],
    "moods": ["quick"],
    "require_diet_tags": ["vegan"],
    "limit": 12,
    "offset": 0,
}


def parse_frames(body: bytes):
    """(event, data) for every data frame; comments skipped."""
    out = []
    for block in body.decode().split("\n\n"):
        event, data = "message", None
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if data is not None:
            out.append((event, data))
    return out


@pytest.fixture()
def slots(monkeypatch):
    """A fresh slow-call limiter, so no test sees another's slots."""
    from backend import recipewrangler

    limiter = recipewrangler._SlowCallLimiter()
    monkeypatch.setattr(recipewrangler, "_SLOW_CALLS", limiter)
    return limiter


@pytest.fixture()
def rw(monkeypatch, slots):
    """RecipeWrangler's real client over a mock transport.

    `rw.answer(handler)` installs how it answers; `rw.seen` holds every
    request it got. The default answers the plain search with JSON and the
    streamed one with a complete stream.
    """
    from backend.recipewrangler import RecipeWrangler

    stub_auth(monkeypatch)
    monkeypatch.delenv("RECIPEWRANGLER_ASSERTION_SECRET", raising=False)

    class Wire:
        seen = []

        @staticmethod
        def default(request):
            if request.url.path == UPSTREAM_STREAM:
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      content=FULL_STREAM)
            return httpx.Response(200, json={"results": [{"id": "r-1"}], "total": 1, "facets": {}})

        def answer(self, handler):
            def recording(request):
                self.seen.append(request)
                return handler(request)

            client = httpx.AsyncClient(transport=httpx.MockTransport(recording), base_url="http://rw")
            monkeypatch.setattr(RecipeWrangler, "_client", client)

    wire = Wire()
    wire.seen = []
    wire.answer(Wire.default)
    return wire


def member():
    return bearer(token_for("u-1", preferred_username="ana"))


# ------------------------------------------------------------ the route --

def test_the_stream_route_is_registered_next_to_the_plain_search():
    routes = {(getattr(r, "path", ""), m) for r in main_app().routes for m in getattr(r, "methods", set())}
    assert (STREAM, "POST") in routes
    assert (PLAIN, "POST") in routes


def test_the_stream_is_not_wrapped_in_the_json_envelope():
    """`@render()` would turn the live stream into one JSON document at the end."""
    import routers.recipewrangler as rwr

    assert not hasattr(rwr.search_recipes_stream, "__wrapped__")


def test_a_full_stream_reaches_the_browser_unchanged(rw):
    response = call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=member())
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == "no-cache"
    assert response.content == FULL_STREAM
    assert [r.url.path for r in rw.seen] == [UPSTREAM_STREAM]


# ------------------------------------------- the same search as /search --

def _claims(header: str) -> dict:
    payload_b64 = header.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    claims.pop("exp")
    return claims


def test_both_routes_send_recipewrangler_the_same_body_and_identity(rw, monkeypatch):
    monkeypatch.setenv("RECIPEWRANGLER_ASSERTION_SECRET", "s3cret")
    headers = {**bearer(token_for("u-7", roles=["expert"], preferred_username="dr.e")),
               # Spoofed identity is dropped on both routes (RW-2).
               "X-User-Roles": "admin", "X-WiseFood-Identity": "v1.forged.forged"}
    body = {**SEARCH_BODY, "include_disabled": True}

    plain = call(main_app(), "POST", PLAIN, json=body, headers=headers)
    streamed = call(main_app(), "POST", STREAM, json=body, headers=headers)
    assert plain.status_code == 200, plain.text
    assert streamed.status_code == 200, streamed.text

    sent_plain, sent_stream = rw.seen
    assert (sent_plain.url.path, sent_stream.url.path) == (UPSTREAM_PLAIN, UPSTREAM_STREAM)
    assert json.loads(sent_plain.content) == json.loads(sent_stream.content)
    assert json.loads(sent_stream.content)["include_disabled"] is True
    for name in ("x-user-sub", "x-user-name", "x-user-roles"):
        assert sent_plain.headers[name] == sent_stream.headers[name], name
    assert sent_stream.headers["x-user-roles"] == "expert"
    assert _claims(sent_plain.headers["x-wisefood-identity"]) == \
        _claims(sent_stream.headers["x-wisefood-identity"]) == \
        {"aud": "recipewrangler", "member": None, "roles": ["expert"], "sub": "u-7"}
    # The correlation id rides along on both, so RecipeWrangler's search_id joins our logs.
    assert sent_plain.headers["x-request-id"] and sent_stream.headers["x-request-id"]
    assert sent_stream.headers["accept"] == "text/event-stream"


def test_both_routes_build_their_payload_with_the_same_helper(rw):
    """The client side of the same guarantee, without the routes."""
    from backend.recipewrangler import RecipeWrangler

    async def run():
        await RecipeWrangler.search_recipes(question="soup", cuisines=["thai"], limit=5)
        async for _ in RecipeWrangler.search_recipes_stream(question="soup", cuisines=["thai"], limit=5):
            pass

    asyncio.run(run())
    plain, streamed = (json.loads(r.content) for r in rw.seen)
    assert plain == streamed == {
        "question": "soup", "exclude_allergens": [], "diet_tags": [],
        "preferred_ingredients": [], "limit": 5, "cuisines": ["thai"],
    }


def test_include_disabled_still_needs_a_console_role(rw):
    response = call(main_app(), "POST", STREAM, json={**SEARCH_BODY, "include_disabled": True},
                    headers=member())
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("application/json")
    assert rw.seen == []


@pytest.mark.parametrize("body", [
    {"question": "x" * 2001},
    {"question": "soup", "cuisines": ["italian"] * 51},
    {"question": "soup", "limit": 101},
])
def test_validation_is_the_plain_searchs(rw, body):
    for path in (PLAIN, STREAM):
        assert call(main_app(), "POST", path, json=body, headers=member()).status_code == 422, path
    assert rw.seen == []


def test_one_stream_spends_one_search_from_the_guest_budget(rw, monkeypatch):
    """Both routes draw on the same daily `search` budget, one unit a call."""
    import budget
    from backend.redis import REDIS

    def redis_down(key, ttl):
        raise ConnectionError("redis away")

    monkeypatch.setattr(REDIS, "incr_with_ttl", redis_down)
    monkeypatch.setenv("GUEST_BUDGET_SEARCH", "2")
    budget.LOCAL_COUNTERS.clear()
    guest = bearer(token_for("g-1", roles=["guest"]))

    assert call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=guest).status_code == 200
    assert call(main_app(), "POST", PLAIN, json=SEARCH_BODY, headers=guest).status_code == 200
    refused = call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=guest)
    assert refused.status_code == 429
    assert refused.headers["content-type"].startswith("application/json")
    assert len(rw.seen) == 2
    budget.LOCAL_COUNTERS.clear()


def test_an_oversized_body_is_refused_before_the_route(rw):
    response = call(main_app(), "POST", STREAM, headers={**member(), "content-type": "application/json"},
                    content=b'{"question": "' + b"x" * (3 * 1024 * 1024) + b'"}')
    assert response.status_code == 413
    assert rw.seen == []


# --------------------------------------------- failures before the 200 --

@pytest.mark.parametrize("status,detail", [
    (400, "Result window is too large."),
    (422, "Validation failed"),
    (429, "Too many searches right now."),
])
def test_a_recipewrangler_refusal_is_a_normal_json_error(rw, status, detail):
    rw.answer(lambda r: httpx.Response(status, json={"detail": detail}))
    response = call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=member())
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    assert detail in response.text


@pytest.mark.parametrize("status", [500, 401])
def test_a_recipewrangler_failure_keeps_its_internals_to_itself(rw, status):
    rw.answer(lambda r: httpx.Response(status, json={"detail": "ES at 10.244.1.9 refused: password"}))
    response = call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=member())
    assert response.status_code == 502
    assert "10.244" not in response.text and "password" not in response.text


@pytest.mark.parametrize("status", [404, 405])
def test_a_recipewrangler_without_the_stream_route_is_a_404(rw, status):
    """The UI's cue to fall back to /recipes/search for the rest of the session."""
    rw.answer(lambda r: httpx.Response(status, json={"detail": "Not Found"}))
    response = call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=member())
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"]["code"] == "recipewrangler/search_stream_unavailable"


@pytest.mark.parametrize("error,status", [
    (httpx.ConnectError, 503),
    (httpx.ConnectTimeout, 504),
])
def test_no_answer_at_all_is_a_503_or_504(rw, error, status):
    def fail(request):
        raise error("no", request=request)

    rw.answer(fail)
    response = call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=member())
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")


def test_the_stream_uses_its_own_timeouts(rw):
    """`read` is the gap between chunks; RecipeWrangler sends a keep-alive every 10 s."""
    call(main_app(), "POST", STREAM, json=SEARCH_BODY, headers=member())
    assert rw.seen[0].extensions["timeout"] == {"connect": 5.0, "read": 30.0, "write": 10.0, "pool": 10.0}


# ------------------------------------------------ slow-call accounting --

def test_one_caller_cannot_open_more_streams_than_their_slow_call_share(rw, slots, monkeypatch):
    monkeypatch.setenv("RW_SLOW_CALLS_PER_USER", "1")

    async def run():
        async with slots.slot("u-1"):  # an adaptation of theirs, still running
            transport = httpx.ASGITransport(app=main_app())
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.post(STREAM, json=SEARCH_BODY, headers=member())

    response = asyncio.run(run())
    assert response.status_code == 429
    assert "adaptation" not in response.text
    assert rw.seen == []
    assert slots.in_flight == 0


# --------------------------------------------------- after the 200 --

class _Upstream:
    """A RecipeWrangler stream the test paces: each `parts` item is bytes to
    send, an asyncio.Event to wait for, or an exception to raise."""

    def __init__(self, parts):
        self.parts = parts
        self.closed = False

    async def body(self):
        try:
            for part in self.parts:
                if isinstance(part, asyncio.Event):
                    await part.wait()
                elif isinstance(part, BaseException):
                    raise part
                else:
                    yield part
        finally:
            self.closed = True


def _asgi_request(body: dict, headers: dict):
    raw = json.dumps(body).encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": STREAM, "raw_path": STREAM.encode(), "root_path": "", "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                    (b"content-length", str(len(raw)).encode()),
                    *[(k.lower().encode(), v.encode()) for k, v in headers.items()]],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    return scope, raw


async def _drive(upstream: _Upstream, rw, *, disconnect_after_first_body=False, steps=None):
    """Run the app as uvicorn would and collect what it sends, as it sends it.

    httpx's ASGITransport waits for the whole response, so it cannot show
    whether a frame went out before the next one existed; this can.
    """
    rw.answer(lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"},
                                       content=upstream.body()))
    scope, raw = _asgi_request(SEARCH_BODY, member())
    gone = asyncio.Event()
    asked = False

    async def receive():
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    messages = []
    bodies = asyncio.Queue()

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body":
            await bodies.put(message.get("body", b""))

    app_task = asyncio.create_task(main_app()(scope, receive, send))
    received = []
    while True:
        get = asyncio.create_task(bodies.get())
        done, _ = await asyncio.wait({get, app_task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        if get not in done:
            get.cancel()
            if app_task in done:
                break
            raise AssertionError(f"nothing sent within 5 s; so far {received!r}")
        chunk = get.result()
        received.append(chunk)
        if steps is not None and chunk:
            steps(chunk)
        if disconnect_after_first_body and chunk:
            gone.set()
            disconnect_after_first_body = False
    await asyncio.wait_for(app_task, timeout=5)
    return messages, [c for c in received if c]


def test_frames_go_out_as_they_arrive_and_in_order(rw):
    """Each frame is sent before RecipeWrangler has produced the next one.

    The second frame arrives split across chunks; it goes out once, whole, as
    soon as its last byte is in. Keep-alive comments pass through.
    """
    gate_1, gate_2 = asyncio.Event(), asyncio.Event()
    upstream = _Upstream([STEP_RUNNING, gate_1, STEP_DONE[:9], STEP_DONE[9:] + KEEPALIVE,
                          gate_2, RESULTS + DONE])
    sent_before_gate = {}

    def on_body(chunk):
        if not gate_1.is_set():
            sent_before_gate[1] = chunk
            gate_1.set()
        elif not gate_2.is_set() and chunk == KEEPALIVE:
            gate_2.set()

    messages, bodies = asyncio.run(_drive(upstream, rw, steps=on_body))
    assert messages[0]["type"] == "http.response.start" and messages[0]["status"] == 200
    assert sent_before_gate[1] == STEP_RUNNING
    assert bodies == [STEP_RUNNING, STEP_DONE, KEEPALIVE, RESULTS, DONE]
    assert [e for e, _ in parse_frames(b"".join(bodies))] == ["step", "step", "results", "done"]


def test_a_browser_that_leaves_closes_the_upstream_and_frees_the_slot(rw, slots):
    never = asyncio.Event()
    upstream = _Upstream([STEP_RUNNING, never, DONE])

    async def run():
        result = await _drive(upstream, rw, disconnect_after_first_body=True)
        # The cancelled request is closed at its await; give its cleanup a tick.
        for _ in range(50):
            if upstream.closed and slots.in_flight == 0:
                break
            await asyncio.sleep(0.01)
        return result

    _, bodies = asyncio.run(run())
    assert bodies == [STEP_RUNNING]
    assert upstream.closed
    assert slots.in_flight == 0 and slots.by_caller == {}


def test_an_open_stream_holds_one_slow_call_slot(rw, slots):
    gate = asyncio.Event()
    upstream = _Upstream([STEP_RUNNING, gate, RESULTS + DONE])
    seen = {}

    def on_body(chunk):
        if not gate.is_set():
            seen["in_flight"], seen["mine"] = slots.in_flight, slots.by_caller.get("u-1")
            gate.set()

    asyncio.run(_drive(upstream, rw, steps=on_body))
    assert seen == {"in_flight": 1, "mine": 1}
    assert slots.in_flight == 0


def test_a_silent_recipewrangler_ends_with_one_timeout_frame(rw):
    upstream = _Upstream([STEP_RUNNING, httpx.ReadTimeout("quiet for 30 s")])
    messages, bodies = asyncio.run(_drive(upstream, rw))
    frames = parse_frames(b"".join(bodies))
    assert [e for e, _ in frames] == ["step", "error"]
    error = frames[-1][1]
    assert error == {"seq": 2, "search_id": "s-1", "code": "timeout",
                     "message": "Recipe search did not answer in time.",
                     "retryable": True, "status": 504}
    assert messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}


def test_a_dropped_connection_never_forwards_half_a_frame(rw):
    upstream = _Upstream([STEP_RUNNING, RESULTS[:20],
                          httpx.RemoteProtocolError("peer closed connection")])
    _, bodies = asyncio.run(_drive(upstream, rw))
    body = b"".join(bodies)
    assert RESULTS[:20] not in body
    frames = parse_frames(body)
    assert [e for e, _ in frames] == ["step", "error"]
    assert frames[-1][1]["code"] == "search_unavailable" and frames[-1][1]["status"] == 503


def test_a_stream_that_stops_without_done_still_ends_with_an_error(rw):
    upstream = _Upstream([STEP_RUNNING, STEP_DONE])
    _, bodies = asyncio.run(_drive(upstream, rw))
    frames = parse_frames(b"".join(bodies))
    assert [e for e, _ in frames] == ["step", "step", "error"]
    assert frames[-1][1]["seq"] == 3 and frames[-1][1]["code"] == "search_unavailable"


@pytest.mark.parametrize("parts", [
    [FULL_STREAM],
    [STEP_RUNNING, frame("error", seq=2, search_id="s-1", code="extractor_unavailable",
                         message="x", retryable=True, status=503)],
    # RecipeWrangler finished, then its connection dropped: nothing to add.
    [FULL_STREAM, httpx.RemoteProtocolError("closed")],
])
def test_a_finished_stream_gets_nothing_added(rw, parts):
    upstream = _Upstream(parts)
    _, bodies = asyncio.run(_drive(upstream, rw))
    assert b"".join(bodies) == b"".join(p for p in parts if isinstance(p, bytes))


# ----------------------------------------------------------- the relay --

def test_the_relay_splits_frames_whatever_the_chunks():
    from sse_relay import SseRelay

    relay = SseRelay()
    stream = KEEPALIVE + FULL_STREAM
    out = []
    for i in range(0, len(stream), 7):
        out += relay.feed(stream[i:i + 7])
    assert out == [KEEPALIVE, STEP_RUNNING, STEP_DONE, RESULTS, DONE]
    assert relay.finished and relay.seq == 4 and relay.search_id == "s-1"


def test_the_relay_understands_crlf_frames():
    from sse_relay import SseRelay

    crlf = STEP_RUNNING.replace(b"\n", b"\r\n")
    relay = SseRelay()
    assert relay.feed(crlf[:-1]) == []
    assert relay.feed(crlf[-1:]) == [crlf]
    assert relay.seq == 1


def test_the_relay_terminates_a_last_frame_missing_its_blank_line():
    from sse_relay import SseRelay

    relay = SseRelay()
    assert relay.feed(DONE[:-1]) == []
    assert relay.finish() == [DONE]
    assert relay.finished


def test_the_relay_gives_up_framing_an_oversized_frame(monkeypatch):
    import sse_relay

    monkeypatch.setattr(sse_relay, "MAX_PENDING_BYTES", 64)
    relay = sse_relay.SseRelay()
    big = b"data: " + b"x" * 100
    assert relay.feed(big) == [big]
    assert relay.feed(b"\n\nmore") == [b"\n\nmore"]
    # It can no longer tell where a frame starts, so it adds nothing of its own.
    assert not relay.can_end_with_error()


def test_the_relay_error_frame_falls_back_to_the_request_id():
    from sse_relay import SseRelay

    relay = SseRelay(search_id="req-1")
    event, data = parse_frames(relay.error_frame("timeout", "late", 504))[0]
    assert event == "error"
    assert data == {"seq": 1, "search_id": "req-1", "code": "timeout", "message": "late",
                    "retryable": True, "status": 504}
    assert not relay.can_end_with_error()
