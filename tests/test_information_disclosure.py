"""Less for an attacker to read (GW-14).

Live, the API served /docs and a 334 KB /openapi.json and an anonymous route
map, reflected the Host header in every response's `help`, allowed
http://localhost:3000 with credentials, and passed Keycloak's and the
backends' internal error text to the browser.
"""
import sys

import httpx
import pytest

sys.path.insert(0, "src")

import main  # noqa: E402
from tests.gateway_stubs import call, main_app  # noqa: E402


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_are_off_unless_asked_for(path):
    assert main.config.settings["API_DOCS_ENABLED"] is False
    assert call(main_app(), "GET", path).status_code == 404


def test_the_route_map_is_not_anonymous():
    assert call(main_app(), "GET", "/api/v1/system/endpoints").status_code == 401


def test_localhost_is_not_an_allowed_origin_by_default():
    preflight = {"Access-Control-Request-Method": "GET"}
    local = call(main_app(), "OPTIONS", "/api/v1/system/ping",
                 headers={"Origin": "http://localhost:3000", **preflight})
    assert "access-control-allow-origin" not in local.headers
    ours = call(main_app(), "OPTIONS", "/api/v1/system/ping",
                headers={"Origin": "https://wisefood.gr", **preflight})
    assert ours.headers.get("access-control-allow-origin") == "https://wisefood.gr"


def test_cors_origins_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example, http://localhost:3000")
    assert main._cors_origins() == ["https://a.example", "http://localhost:3000"]


def test_help_does_not_echo_the_host_or_the_query():
    response = call(main_app(), "GET", "/api/v1/system/ping?token=secret",
                    headers={"Host": "evil.example"})
    assert response.json()["help"] == "/api/v1/system/ping"


def test_keycloaks_internal_text_is_not_passed_on():
    import kutils
    from keycloak import KeycloakGetError
    from exceptions import APIException

    @kutils.raise_keycloak_error
    def broken():
        raise KeycloakGetError(
            error_message="boom", response_code=500,
            response_body=b'{"message": "Connection to http://keycloak:8080/realms/master failed"}',
        )

    with pytest.raises(APIException) as raised:
        broken()
    assert "keycloak:8080" not in raised.value.detail


def test_a_foodchat_failure_is_not_passed_on():
    from backend.foodchat import FoodChat

    error = FoodChat._raise_api_error(httpx.Response(500, json={"detail": "GROQ_API_KEY=gsk_live_x invalid"}))
    assert error.status_code == 502
    assert "GROQ" not in error.detail


def test_a_foodchat_refusal_still_explains_itself():
    from backend.foodchat import FoodChat

    error = FoodChat._raise_api_error(httpx.Response(404, json={"detail": "Session not found"}))
    assert error.status_code == 404 and error.detail == "Session not found"
