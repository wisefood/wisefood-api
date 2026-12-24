"""Shared stubs for tests that drive the real API through its routes.

Keycloak is stubbed at its two seams: local token verification
(`auth.api_verify_token`, which every `Depends(auth())` uses) and
introspection (`kutils.get_user_by_token`, which the request-context
middleware uses). Tokens are JWT-shaped, because the middleware refuses to
introspect anything that is not; the payload rides in the middle segment so a
test can mint any caller it needs.
"""
import asyncio
import base64
import json
import sys

import httpx

sys.path.insert(0, "src")


def _b64(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def token_for(sub: str, roles=(), **claims) -> str:
    payload = {"sub": sub, "azp": "wisefood-ui", "realm_access": {"roles": list(roles)}, **claims}
    header = {"alg": "RS256", "kid": "test-key", "typ": "JWT"}
    return f"{_b64(header)}.{_b64(payload)}.c2ln"


def payload_of(token: str) -> dict:
    middle = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(middle + "=" * (-len(middle) % 4)))


def stub_auth(monkeypatch):
    """Make every JWT-shaped test token valid, with the claims it carries."""
    import auth
    import kutils

    async def fake_verify(token):
        try:
            return payload_of(token)
        except Exception:
            from exceptions import AuthenticationError

            raise AuthenticationError(detail="Error decoding token")

    monkeypatch.setattr(auth, "api_verify_token", fake_verify)
    monkeypatch.setattr(kutils, "get_user_by_token", lambda token: payload_of(token))
    import tokencache

    async def signed(token, header):
        return True

    # The realm's keys are not reachable from a test; signature checking has
    # its own tests (test_blocking_io.py).
    monkeypatch.setattr(tokencache, "verify_signature", signed)
    tokencache.INTROSPECTION.clear()
    return fake_verify


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def call(app, method: str, path: str, **kwargs) -> httpx.Response:
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(run())


def main_app():
    import main

    return main.api
