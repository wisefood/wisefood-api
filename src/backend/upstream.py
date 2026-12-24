"""One mapping from a backend's HTTP error to ours (GW-12, GW-14).

FoodScholar's 404/409/422 and its timeouts used to surface as 500s (an
`httpx.HTTPStatusError` falling into the catch-all), and RecipeWrangler's and
FoodChat's 5xx bodies were passed to the browser word for word. The rule now,
for every backend:

* a 4xx keeps its status and the backend's short explanation: those are
  written for the person ("Profile the recipe first") and the UI shows them;
* a 401 from a backend means the backend refused the gateway, not the user,
  and becomes a 502;
* a 5xx becomes a generic 502/503/504 with the backend's name and nothing
  else; the backend's own text goes to the log.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import httpx

from exceptions import APIException

logger = logging.getLogger(__name__)

_MAX_DETAIL = 300


class UpstreamHTTPError(APIException):
    """An error answer from a backend, mapped. Keeps the raw `response`."""

    def __init__(self, status_code: int, detail: str, *, response: httpx.Response,
                 code: str, retry_after: Optional[int] = None, errors: Any = None):
        super().__init__(
            status_code,
            detail,
            code=code,
            errors=errors,
            extra={"title": "UpstreamError", "upstream_status": response.status_code},
            retry_after=retry_after,
        )
        self.response = response


def _detail_of(response: httpx.Response) -> tuple[str, Any]:
    try:
        body = response.json()
    except Exception:
        return "", None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("detail") or error.get("message") or ""), error.get("errors")
        detail = body.get("detail")
        if isinstance(detail, str):
            return detail, None
        if isinstance(detail, list):
            return "Validation failed", detail
        if isinstance(detail, dict):
            return str(detail.get("message") or detail.get("code") or ""), None
        if isinstance(body.get("message"), str):
            return body["message"], None
    return "", None


def error_for(service: str, response: httpx.Response, *, label: Optional[str] = None) -> UpstreamHTTPError:
    label = label or service
    status = response.status_code
    retry_after_raw = response.headers.get("Retry-After")
    retry_after = int(retry_after_raw) if retry_after_raw and retry_after_raw.isdigit() else None

    if status >= 500 or status == 401:
        logger.warning(
            "upstream.error",
            extra={"service": service, "status": status, "body": (response.text or "")[:500]},
        )
        if status == 503:
            mapped, text = 503, f"{label} is unavailable right now. Please try again shortly."
        elif status == 504:
            mapped, text = 504, f"{label} did not answer in time."
        else:
            mapped, text = 502, f"{label} could not complete the request."
        return UpstreamHTTPError(mapped, text, response=response, code=f"upstream/{service}",
                                 retry_after=retry_after)

    detail, errors = _detail_of(response)
    detail = (detail or f"{label} refused the request").strip()[:_MAX_DETAIL]
    return UpstreamHTTPError(status, detail, response=response, code=f"upstream/{service}",
                             retry_after=retry_after, errors=errors)
