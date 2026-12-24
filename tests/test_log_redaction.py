"""No credentials or health data in the logs (GW-16).

The access log recorded `/api/v1/shares/public/<token>` in full, and that
token is the only thing protecting a share. FoodScholar session creation
logged the member's diet, allergies and preferences at DEBUG.
"""
import logging
import sys

import pytest

sys.path.insert(0, "src")

from redact import AccessLogRedactor, redact_path  # noqa: E402

TOKEN = "Zx81qP0mT4kLw9VbN2cR7yHs"


@pytest.mark.parametrize("path,secret", [
    (f"/rest/api/v1/shares/public/{TOKEN}", TOKEN),
    (f"/api/v1/shares/{TOKEN}/email", TOKEN),
    (f"/api/v1/shares/{TOKEN}", TOKEN),
    (f"/api/v1/notifications/unsubscribe?token={TOKEN}&source=page", TOKEN),
    (f"/api/v1/images/preview?src=https%3A%2F%2Fimg.example%2Fa.png&w=480&exp=1&sig={TOKEN}", TOKEN),
])
def test_credentials_are_shortened(path, secret):
    redacted = redact_path(path)
    assert secret not in redacted
    assert secret[:6] in redacted


def test_ordinary_paths_are_left_alone():
    path = "/api/v1/households/members/4b0e/profile?region=IE"
    assert redact_path(path) == path


def test_the_access_log_filter_rewrites_the_path_argument():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.244.0.1:5000", "GET", f"/rest/api/v1/shares/public/{TOKEN}", "1.1", 200),
        None,
    )
    assert AccessLogRedactor().filter(record) is True
    assert TOKEN not in record.getMessage()


def test_the_service_installs_the_filter_on_the_access_log():
    import main  # noqa: F401

    handler = logging.getLogger("uvicorn.access").handlers[0]
    assert any(isinstance(f, AccessLogRedactor) for f in handler.filters)


def test_the_member_profile_is_not_logged(monkeypatch, caplog):
    import asyncio

    import main  # noqa: F401
    from backend import foodscholar as fs

    async def owner(sub):
        return {"region": "IE"}

    async def member(member_id):
        return {"name": "Ana", "age_group": "adult"}

    async def profile(member_id):
        return {"dietary_groups": ["vegan"],
                "nutritional_preferences": {"notes": "severe peanut allergy",
                                            "dietary_preferences": {}}}

    async def post(endpoint, json=None, **kwargs):
        return {"ok": True}

    monkeypatch.setattr(fs.HOUSEHOLD, "get_by_owner", owner)
    monkeypatch.setattr(fs.HOUSEHOLD_MEMBER, "get", member)
    monkeypatch.setattr(fs.HOUSEHOLD_MEMBER, "get_member_profile", profile)
    monkeypatch.setattr(fs.FOODSCHOLAR, "post", post)
    with caplog.at_level(logging.DEBUG, logger="backend.foodscholar"):
        asyncio.run(fs.FOODSCHOLAR.create_session({"sub": "u-1", "name": "Ana"}, member_id="m-1"))
    assert "peanut" not in caplog.text
