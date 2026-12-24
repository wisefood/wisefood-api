"""Reject path parameters that could reshape an upstream URL (GW-5).

The ingress passes `%3F` through and uvicorn decodes it, so
`/recipes/abc%3Finclude_disabled%3Dtrue` reaches a route with
`recipe_id == "abc?include_disabled=true"`. Pasted into an upstream URL that
became a query string RecipeWrangler honoured (withdrawn recipes for anyone),
and `..` walked up the upstream's routes.

Two layers: every backend client percent-encodes each segment it interpolates
(`_seg` in backend/*.py), and this dependency, installed on the whole app,
refuses an id that has no business containing such characters in the first
place, with a 422, before any handler runs:

* `?`, `#`, `\\`, `..` or a control character, in any path parameter;
* `/`, except in parameters declared `{name:path}` (graph node ids, URNs),
  which may contain slashes but still no empty, `.` or `..` segment.
"""

from __future__ import annotations

from fastapi import Request
from starlette.convertors import PathConvertor

from exceptions import DataError

_FORBIDDEN = ("?", "#", "\\", "..")


def _bad(value: str, *, allow_slash: bool) -> bool:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return True
    if any(token in value for token in _FORBIDDEN):
        return True
    if "/" in value:
        if not allow_slash:
            return True
        if any(segment in ("", ".") for segment in value.split("/")):
            return True
    return value == "."


async def safe_path_params(request: Request) -> None:
    params = request.path_params or {}
    if not params:
        return
    route = request.scope.get("route")
    convertors = getattr(route, "param_convertors", {}) or {}
    for name, value in params.items():
        if not isinstance(value, str):
            continue
        allow_slash = isinstance(convertors.get(name), PathConvertor)
        if _bad(value, allow_slash=allow_slash):
            raise DataError(
                detail=f"Invalid path parameter: {name}",
                extra={"title": "RequestValidationError"},
            )
