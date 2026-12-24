"""Request body size limit, enforced before any route reads the body.

FastAPI reads and parses the whole body before it resolves a single
dependency, so `Depends(auth())` cannot protect against a large body: by the
time the token is looked at, the bytes are already in memory (or, for a
multipart upload, spooled to the pod's disk). One anonymous request of a few
hundred megabytes was enough to take the single gateway replica down.

This middleware sits in front of every route and refuses a body that is too
large in two ways:

* a declared `Content-Length` above the limit is answered 413 at once, before
  a byte of the body is read;
* a body without a length (chunked) or with a lying one is counted as it
  streams in, and the request is cut off with a 413 the moment it passes the
  limit. Whatever the application had started to answer is discarded.

The default is small (2 MB); routes that legitimately carry more get an
explicit, larger limit below. The ingress should enforce the same limit before
the pod; this is the backstop for when it does not.

Pure ASGI, like `RequestContextMiddleware`, so it never buffers anything itself.
"""

from __future__ import annotations

import json
import os
import re
from typing import List, Optional, Pattern, Sequence, Tuple

from starlette.datastructures import Headers

#: Two megabytes: far above any JSON body the UI sends (the biggest is an
#: adaptation request carrying a profile response, well under 1 MB).
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024

#: Routes allowed a larger body, as (method, path regex, env var, default).
#: The path is matched with any root path stripped.
_DEFAULT_OVERRIDES: Tuple[Tuple[str, str, str, int], ...] = (
    # Image upload: the service accepts a 5 MB file; multipart framing adds a
    # little on top.
    ("POST", r"^/api/v1/images/?$", "MAX_UPLOAD_BODY_BYTES", 6 * 1024 * 1024),
    # Console bulk status changes accept up to 100 000 recipe ids.
    (
        "POST",
        r"^/api/v1/recipewrangler/recipes/(disable|enable)/?$",
        "MAX_BULK_BODY_BYTES",
        8 * 1024 * 1024,
    ),
)


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


class _BodyTooLarge(Exception):
    """Raised from `receive` when the streamed body passes the limit."""


class BodySizeLimitMiddleware:
    """Refuse request bodies above a per-route byte limit with 413."""

    def __init__(
        self,
        app,
        *,
        default_limit: Optional[int] = None,
        overrides: Optional[Sequence[Tuple[str, str, int]]] = None,
    ):
        self.app = app
        self.default_limit = (
            default_limit
            if default_limit is not None
            else _env_int("MAX_REQUEST_BODY_BYTES", DEFAULT_MAX_BODY_BYTES)
        )
        if overrides is None:
            overrides = [
                (method, pattern, _env_int(env, default))
                for method, pattern, env, default in _DEFAULT_OVERRIDES
            ]
        self._overrides: List[Tuple[str, Pattern[str], int]] = [
            (method.upper(), re.compile(pattern), int(limit))
            for method, pattern, limit in overrides
        ]

    def limit_for(self, method: str, path: str) -> int:
        method = (method or "").upper()
        for allowed_method, pattern, limit in self._overrides:
            if allowed_method == method and pattern.match(path):
                return limit
        return self.default_limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        root = scope.get("root_path") or ""
        if root and path.startswith(root):
            path = path[len(root):] or "/"
        limit = self.limit_for(scope.get("method", "GET"), path)

        declared = Headers(scope=scope).get("content-length")
        if declared is not None:
            try:
                declared_bytes = int(declared)
            except ValueError:
                declared_bytes = None
            if declared_bytes is not None and declared_bytes > limit:
                await _reject(send, limit)
                return

        received = 0
        exceeded = False
        started = False

        async def limited_receive():
            nonlocal received, exceeded
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    exceeded = True
                    raise _BodyTooLarge()
            return message

        async def guarded_send(message):
            nonlocal started
            # Once the body has been cut off, whatever the application makes
            # of it (FastAPI answers "There was an error parsing the body",
            # 400) is not the truth; the 413 below is.
            if exceeded:
                return
            if message.get("type") == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _BodyTooLarge:
            pass
        except Exception:
            if not exceeded:
                raise
        if exceeded and not started:
            await _reject(send, limit)


async def _reject(send, limit: int) -> None:
    megabytes = limit / (1024 * 1024)
    body = json.dumps(
        {
            "success": False,
            "error": {
                "title": "PayloadTooLarge",
                "detail": f"The request body is too large (limit {megabytes:g} MB).",
                "code": "request/too_large",
            },
        }
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
