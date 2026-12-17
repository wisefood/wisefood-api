"""What the console does not count as something going wrong.

A reviewer opening a session to see how FoodChat did was met by forty-six
copies of "POST /analytics/events failed" and a 404 on every dashboard load.
Neither is a fault of the product, and between them they buried the two rows
that were. Three kinds of row are named here, once, so the story, the board and
the error list leave out the same things:

* **The recorder reporting on itself.** A browser that cannot post its batch of
  page views (an ad blocker refuses the address by name; the batch sent as the
  page closes is cancelled) reported each failed batch as an error. That says
  the recording is incomplete, not that anything broke for the person.
* **Answers that are a "no".** The app asks for a member's profile on every
  dashboard load, and for somebody who has not filled one in the answer is 404.
* **The browser repeating the gateway.** A failed call is recorded by the
  gateway as a request and again by the browser as an error. One of them is
  enough.

Pure: the SQL forms take the model as an argument so nothing here imports it.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, List, Optional, Sequence, Tuple

#: The endpoints a browser posts its own recording to. Anchored at the end so
#: the console's reads (`/analytics/sessions/{id}`, `/analytics/errors/{fp}`)
#: are not mistaken for them; the method tells `POST /analytics/errors` (a
#: report arriving) from `GET /analytics/errors` (somebody reading the list).
_INGEST_POST = re.compile(r"/analytics/(?:events|session|errors|interactions|vitals)/?$")
_INGEST_GET = re.compile(r"/analytics/client-flags/?$")

#: The same two patterns for Postgres' `~`.
INGEST_POST_SQL = r"/analytics/(events|session|errors|interactions|vitals)/?$"
INGEST_GET_SQL = r"/analytics/client-flags/?$"

#: (method, gateway route, status) that is an ordinary answer rather than a
#: failure. Kept short on purpose: every entry hides something, so each one is
#: a response the app expects and handles without the person noticing.
EXPECTED_RESPONSES = frozenset({
    # No profile yet. Asked on every dashboard load; "there isn't one" is how
    # the app learns to offer the profile form.
    ("GET", "/api/v1/members/{member_id}/profile", 404),
})

#: How the browser words a failed call (see `useErrorCapture` in the UI).
_BROWSER_FAILED = re.compile(r"^(?P<method>[A-Z]+) (?P<path>\S+) failed$")
_BROWSER_STATUS = re.compile(r"^(?P<method>[A-Z]+) (?P<path>\S+) -> (?P<status>\d{3})$")

#: A gateway failure and the browser's report of it land within this long.
ECHO_SECONDS = 15


def is_ingest_call(method: Optional[str], path: Optional[str]) -> bool:
    """Whether this is the browser delivering its own recording."""
    verb = (method or "").upper()
    text = (path or "").split("?", 1)[0]
    if verb == "POST":
        return bool(_INGEST_POST.search(text))
    if verb == "GET":
        return bool(_INGEST_GET.search(text))
    return False


def is_expected_response(method: Optional[str], route: Optional[str], status: Any) -> bool:
    """Whether a failed-looking request is an answer the app asked for."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return False
    return ((method or "").upper(), route or "", code) in EXPECTED_RESPONSES


def browser_call(message: Optional[str]) -> Optional[Tuple[str, str, Optional[int]]]:
    """(method, path, status) from a browser's failed-call message, or None.

    The status is None when the call never got an answer (a network error).
    """
    text = (message or "").strip()
    found = _BROWSER_STATUS.match(text)
    if found:
        return found["method"], found["path"], int(found["status"])
    found = _BROWSER_FAILED.match(text)
    if found:
        return found["method"], found["path"], None
    return None


def is_ingest_error(message: Optional[str], path: Optional[str] = None) -> bool:
    """Whether a browser error is the recorder failing to deliver itself."""
    call = browser_call(message)
    if call is None:
        return False
    method, called, _status = call
    return is_ingest_call(method, called) or is_ingest_call(method, path)


def _segments(path: Optional[str]) -> List[str]:
    """A path from `/api/v1` on, with every placeholder reduced to `*`.

    The gateway names a route by its pattern (`/members/{member_id}/profile`);
    the browser reports the address with ids redacted (`/members/[uuid]/…`)
    and behind whatever prefix the deployment serves the API from.
    """
    text = (path or "").split("?", 1)[0]
    marker = text.find("/api/v")
    if marker > 0:
        text = text[marker:]
    return [
        "*" if (part.startswith("{") or part.startswith("[")) else part
        for part in text.strip("/").split("/")
        if part
    ]


def same_route(route: Optional[str], path: Optional[str]) -> bool:
    """Whether a browser's address is the gateway's route pattern."""
    left, right = _segments(route), _segments(path)
    if not left or len(left) != len(right):
        return False
    return all(a == b or a == "*" or b == "*" for a, b in zip(left, right))


def echoes_gateway(
    message: Optional[str],
    at: Optional[datetime],
    gateway_failures: Sequence[Tuple[datetime, Optional[str], Optional[str], Any]],
) -> bool:
    """Whether a browser error repeats a failure the gateway already recorded.

    `gateway_failures` are (when, method, route, status) of the session's
    failed requests, expected ones included: the browser's copy of a "no" is
    as much noise as the gateway's.
    """
    call = browser_call(message)
    if call is None or call[2] is None or at is None:
        return False
    method, path, status = call
    window = timedelta(seconds=ECHO_SECONDS)
    for when, verb, route, code in gateway_failures:
        if code != status or (verb or "").upper() != method:
            continue
        if when is not None and abs(when - at) > window:
            continue
        if same_route(route, path):
            return True
    return False


def felt_failure(event: Any) -> Any:
    """SQL: this request failed in a way worth a reviewer's attention."""
    from sqlalchemy import and_, not_, or_

    clauses = [
        event.status >= 400,
        not_(and_(event.method == "POST", event.route.op("~")(INGEST_POST_SQL))),
    ]
    expected = [
        and_(event.method == method, event.route == route, event.status == status)
        for method, route, status in sorted(EXPECTED_RESPONSES)
    ]
    if expected:
        clauses.append(not_(or_(*expected)))
    return and_(*clauses)


def recorder_delivery(error: Any, path: Any = None) -> Any:
    """SQL: a browser error that is the recorder failing to deliver itself.

    `path` is the column holding the address that was called: an error's own
    `url_path` by default, a group's `culprit` when asked about groups.
    """
    from sqlalchemy import and_, or_

    called = error.url_path if path is None else path
    return and_(
        error.kind == "http",
        or_(
            and_(error.message.like("POST %"), called.op("~")(INGEST_POST_SQL)),
            and_(error.message.like("GET %"), called.op("~")(INGEST_GET_SQL)),
        ),
    )


def _route_regex(route: str) -> str:
    """A gateway route pattern as a Postgres regex for a browser's address."""
    parts = [
        "[^/]+" if part.startswith("{") else re.escape(part)
        for part in route.strip("/").split("/")
    ]
    return "/" + "/".join(parts) + "/?$"


def expected_answer_copy(error: Any) -> Any:
    """SQL: the browser's own report of an answer the app expects.

    The gateway's row for an expected "no" is left out of the counts
    (`felt_failure`); this is the same answer as the browser recorded it.
    """
    from sqlalchemy import and_, false, or_

    copies = [
        and_(
            error.kind == "http",
            error.name == f"HTTP {status}",
            error.message.like(f"{method} %"),
            error.url_path.op("~")(_route_regex(route)),
        )
        for method, route, status in sorted(EXPECTED_RESPONSES)
    ]
    return or_(*copies) if copies else false()


def real_browser_error(error: Any) -> Any:
    """SQL: a browser error that is not the recorder reporting on itself,
    and not the browser's copy of an HTTP answer the gateway recorded.

    For counting, where the two cannot be lined up row by row: the story does
    that itself (`echoes_gateway`) and only leaves out a copy it has matched.
    """
    from sqlalchemy import and_, not_

    # "HTTP 404", "HTTP 500": the answer came back, so the gateway has the
    # request. A call that never arrived ("NetworkError") is the browser's
    # alone and stays.
    answered = and_(
        error.kind == "http",
        error.name.op("~")(r"^HTTP [0-9]{3}$"),
        error.url_path.like("%/api/v%"),
    )
    return and_(not_(recorder_delivery(error)), not_(answered))


def collapse_key(moment: dict) -> Optional[tuple]:
    """What makes two trouble moments "the same thing again", or None."""
    kind = moment.get("kind")
    if kind == "error":
        return ("error", moment.get("status"), moment.get("method"), moment.get("route"))
    if kind == "client_error":
        return ("client_error", moment.get("name"), moment.get("message"), moment.get("path"))
    return None
