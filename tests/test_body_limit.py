"""Oversized request bodies are refused before anything reads them (GW-1).

FastAPI reads and parses the whole body before `Depends(auth())` runs, so one
anonymous request of a few hundred megabytes used to sit in the single
gateway's memory. The limit has to hold for a declared Content-Length, for a
chunked body that never declares one, and for a body whose length lies.
"""
import asyncio
import sys

import httpx
import pytest
from fastapi import FastAPI, Request

sys.path.insert(0, "src")

from bodylimit import BodySizeLimitMiddleware  # noqa: E402


def _app(**kwargs):
    app = FastAPI(root_path=kwargs.pop("root_path", ""))
    seen = {"handled": 0}

    @app.post("/api/v1/echo")
    async def echo(payload: dict):
        seen["handled"] += 1
        return {"keys": len(payload)}

    @app.post("/api/v1/images")
    async def upload(request: Request):
        body = await request.body()
        seen["handled"] += 1
        return {"bytes": len(body)}

    app.add_middleware(BodySizeLimitMiddleware, **kwargs)
    return app, seen


def _post(app, path, **kwargs):
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.post(path, **kwargs)

    return asyncio.run(run())


def test_a_small_body_goes_through():
    app, seen = _app(default_limit=1024, overrides=[])
    response = _post(app, "/api/v1/echo", json={"a": 1})
    assert response.status_code == 200
    assert seen["handled"] == 1


def test_a_declared_length_above_the_limit_is_refused_before_the_route_runs():
    app, seen = _app(default_limit=1024, overrides=[])
    response = _post(app, "/api/v1/echo", content=b"{" + b" " * 4096 + b"}",
                     headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request/too_large"
    assert seen["handled"] == 0


def test_a_streamed_body_without_a_length_is_cut_off():
    app, seen = _app(default_limit=1024, overrides=[])

    async def chunks():
        for _ in range(64):
            yield b"x" * 256

    response = _post(app, "/api/v1/echo", content=chunks(),
                     headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert seen["handled"] == 0


def test_a_route_with_an_explicit_limit_may_carry_more():
    app, seen = _app(default_limit=1024, overrides=[("POST", r"^/api/v1/images/?$", 8192)])
    ok = _post(app, "/api/v1/images", content=b"x" * 4096)
    assert ok.status_code == 200 and ok.json() == {"bytes": 4096}
    too_big = _post(app, "/api/v1/images", content=b"x" * 9000)
    assert too_big.status_code == 413
    # The larger limit is for that route only.
    other = _post(app, "/api/v1/echo", content=b"{" + b" " * 4096 + b"}",
                  headers={"content-type": "application/json"})
    assert other.status_code == 413


def test_the_override_matches_behind_the_root_path():
    """Production runs behind `/rest`; the route table does not."""
    app, seen = _app(default_limit=1024, overrides=[("POST", r"^/api/v1/images/?$", 8192)],
                     root_path="/rest")
    response = _post(app, "/rest/api/v1/images", content=b"x" * 4096)
    assert response.status_code == 200
    assert seen["handled"] == 1


def test_the_service_installs_the_limit_with_sane_defaults():
    import main

    installed = [m for m in main.api.user_middleware if m.cls is BodySizeLimitMiddleware]
    assert installed, "BodySizeLimitMiddleware is not installed on the API"
    guard = BodySizeLimitMiddleware(lambda *a: None)
    assert guard.limit_for("POST", "/api/v1/system/login") == 2 * 1024 * 1024
    assert guard.limit_for("POST", "/api/v1/recipewrangler/recipes/adapt") == 2 * 1024 * 1024
    assert guard.limit_for("POST", "/api/v1/images") == 6 * 1024 * 1024


def test_an_anonymous_oversized_login_never_reaches_the_route():
    """The original report: a huge body to /system/login, no token."""
    import main

    payload = b'{"username": "' + b"a" * (3 * 1024 * 1024) + b'", "password": "x"}'
    response = _post(main.api, "/api/v1/system/login", content=payload,
                     headers={"content-type": "application/json"})
    assert response.status_code == 413
