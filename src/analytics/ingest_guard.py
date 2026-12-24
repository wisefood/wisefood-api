"""Bounds on what reaches the analytics router before anything parses it.

Three guards, all applied before a body is turned into Python objects:

* **Body size, per route.** The ingress accepts bodies up to 1920m and the
  application set no limit, so one guest could post hundreds of megabytes to
  `/analytics/errors` — parsed whole into memory first, then written into JSONB
  on the volume every service shares. Every analytics route now reads its body
  through `BoundedBodyRoute`, which refuses a declared `Content-Length` over the
  route's limit and stops reading a streamed body the moment it passes it
  (413). The signed service ingest is bounded the same way, before its
  signature is checked, so an unauthenticated caller cannot use it as a memory
  sink either. This is independent of any platform-wide limit the gateway
  sets; whichever is lower wins.
* **Replay, for the signed service ingest.** A signature is valid for five
  minutes either side of its timestamp. Within that window the same signed
  request is accepted once (`ReplayCache`).
* **Which events a service may report.** The signed channel trusts identity in
  the body, so it must not be a way to mint the platform's own records: no
  `expert.*` / `admin.*` audit events, no `http.*` request rows, and only the
  service namespaces below (`internal_type_allowed`).
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections import OrderedDict
from typing import Callable, Optional

from fastapi import Request
from fastapi.routing import APIRoute

logger = logging.getLogger(__name__)


def _bytes(name: str, default: int) -> int:
    try:
        return max(1024, int(os.getenv(name, "") or default))
    except ValueError:
        return default


#: Browser and SDK ingest, per request. Fifty events with full 4000-character
#: props are about 210 KB; two hundred clicks about 160 KB.
INGEST_MAX_BYTES = _bytes("ANALYTICS_INGEST_MAX_BYTES", 256 * 1024)
#: Error batches carry stacks and breadcrumbs: twenty-five errors at the
#: browser's own caps are about 225 KB, so they get twice the room.
ERRORS_MAX_BYTES = _bytes("ANALYTICS_ERRORS_MAX_BYTES", 512 * 1024)
#: The signed service ingest: up to two hundred events a batch.
INTERNAL_MAX_BYTES = _bytes("ANALYTICS_INTERNAL_MAX_BYTES", 1024 * 1024)
#: Everything else on the router — console reads, settings, reviews.
DEFAULT_MAX_BYTES = 64 * 1024

_LIMITS = (
    ("/internal/events", lambda: INTERNAL_MAX_BYTES),
    ("/errors", lambda: ERRORS_MAX_BYTES),
    ("/events", lambda: INGEST_MAX_BYTES),
    ("/interactions", lambda: INGEST_MAX_BYTES),
    ("/vitals", lambda: 64 * 1024),
    ("/session", lambda: 16 * 1024),
    ("/feedback", lambda: 16 * 1024),
    ("/runtime-flags", lambda: 4 * 1024),
)


def body_limit_for(path: str) -> int:
    """The largest body the route at `path` (its template) will read."""
    for suffix, limit in _LIMITS:
        if path.endswith(suffix):
            return limit()
    return DEFAULT_MAX_BYTES


def _too_large(request: Request, limit: int):
    from exceptions import APIException

    return APIException(
        413,
        detail=f"Request body too large for this endpoint (limit {limit} bytes).",
        code="request/too_large",
        extra={"title": "PayloadTooLarge", "limit_bytes": limit},
    ).to_response(request)


class BoundedBodyRoute(APIRoute):
    """An APIRoute that reads its body with a ceiling, before FastAPI parses it.

    The bytes read are kept on the request (`request._body`, which Starlette's
    `body()` and `json()` return as-is) and their count on
    `request.state.analytics_body_bytes`, which the ingest byte budget charges.
    """

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()
        limit = body_limit_for(self.path)

        async def bounded(request: Request):
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    if int(declared) > limit:
                        return _too_large(request, limit)
                except ValueError:
                    return _too_large(request, limit)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > limit:
                    return _too_large(request, limit)
            request._body = bytes(body)
            request.state.analytics_body_bytes = len(body)
            return await original(request)

        return bounded


class ReplayCache:
    """Signatures already accepted, for as long as they could be replayed.

    Process-local: across N replicas a captured request could be replayed up
    to N-1 more times inside the window. Production runs one gateway replica;
    a shared cache would put a network round trip on every service report.
    """

    def __init__(self, ttl_seconds: float = 600.0, max_entries: int = 100_000):
        self._ttl = ttl_seconds
        self._max = max_entries
        self._seen: "OrderedDict[str, float]" = OrderedDict()

    def _evict(self, now: float) -> None:
        while self._seen:
            key, expires = next(iter(self._seen.items()))
            if expires > now:
                break
            self._seen.popitem(last=False)
        while len(self._seen) >= self._max:
            self._seen.popitem(last=False)

    def first_use(self, signature: str) -> bool:
        """True the first time a signature is seen within its window."""
        now = time.monotonic()
        self._evict(now)
        if signature in self._seen:
            return False
        self._seen[signature] = now + self._ttl
        return True

    def clear(self) -> None:
        self._seen.clear()


REPLAYS = ReplayCache()

#: The namespaces the platform's services report in. A new kind of service
#: event is added here deliberately, rather than accepted because it was sent.
_SERVICE_NAMESPACES = frozenset({
    "chat", "qa", "search", "llm", "feedback", "recipe", "recipes", "catalog",
    "graph", "plan", "meal_plan", "adaptation", "guide", "guideline", "learn",
    "enrichment", "foodchat", "foodscholar", "recipewrangler",
})
#: Never from a service: the platform's own audit and request records.
_RESERVED_NAMESPACES = frozenset({"expert", "admin", "http", "console", "auth"})
_EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_]{0,30}(?:\.[a-z0-9_]{1,30}){1,3}$")


def internal_type_allowed(event_type: Optional[str]) -> bool:
    """Whether a service may report an event of this type."""
    if not event_type or len(event_type) > 64 or not _EVENT_TYPE.match(event_type):
        return False
    namespace = event_type.split(".", 1)[0]
    if namespace in _RESERVED_NAMESPACES:
        return False
    return namespace in _SERVICE_NAMESPACES


_warned_short_secret = False


def warn_if_short_secret(secret: str) -> None:
    """Say so, once, if the service ingest secret is shorter than 32 bytes.

    Not refused: an endpoint closing itself in production because a secret is
    a few characters short would silently stop every service reporting. The
    deployment doc asks for 32+ random characters.
    """
    global _warned_short_secret
    if secret and len(secret.encode()) < 32 and not _warned_short_secret:
        _warned_short_secret = True
        logger.warning(
            "analytics.ingest_secret_short length=%d (use at least 32 random bytes)",
            len(secret.encode()),
        )
