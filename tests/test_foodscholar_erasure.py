"""Account erasure, and the guest reaper, erase FoodScholar's copy of the
user's questions, feedback and chat sessions through its DELETE
/privacy/users/{sub}: signed as that user, once per member and once for the
account. Failures are retried once and recorded; a FoodScholar without the
route yet (404) is not a failure.
"""
import asyncio
import sys

import httpx
import pytest

sys.path.insert(0, "src")

import main  # noqa: E402,F401
from tests.gateway_stubs import bearer, call, main_app, stub_auth, token_for  # noqa: E402
from tests.test_identity_assertion import SPOOFED, _decode  # noqa: E402


# ----------------------------------------------------------- 2. erasure --

@pytest.fixture()
def erasure(monkeypatch):
    """purge_user with every step but FoodScholar stubbed out."""
    import api.v1.households as households
    from backend.foodchat import FOODCHAT
    from backend.foodscholar import FoodScholar
    import erasure as module

    class FakeHousehold:
        async def get_by_owner(self, owner_id):
            return {"id": "h-1", "members": [{"id": "m-1"}, {"id": "m-2"}]}

        async def delete(self, household_id):
            return True

    async def no_sessions(member_id):
        return []

    async def nothing(*args, **kwargs):
        return 0

    monkeypatch.setattr(households, "HOUSEHOLD", FakeHousehold())
    monkeypatch.setattr(FOODCHAT, "get_member_sessions", no_sessions)
    monkeypatch.setattr(module, "anonymise_analytics", nothing)
    import sharing
    from notifications import preferences

    monkeypatch.setattr(sharing, "purge_owner_shares", nothing)
    monkeypatch.setattr(preferences, "erase", nothing)
    monkeypatch.setattr(module, "_FOODSCHOLAR_RETRY_DELAY", 0)
    seen = []
    answers = {"status": 200}

    def handler(request):
        seen.append(request)
        status = answers["status"]
        if callable(status):
            status = status(len(seen))
        return httpx.Response(status, json={"erased": True})

    monkeypatch.setattr(FoodScholar, "_client",
                        httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://fs"))
    return module, seen, answers


def _purge(module, user_id="u-gone"):
    return asyncio.run(module.purge_user(user_id, delete_account=False))


def test_foodscholar_is_erased_per_member_and_for_the_account(erasure, monkeypatch):
    module, seen, _ = erasure
    monkeypatch.setenv("FOODSCHOLAR_ASSERTION_SECRET", "fs-secret")
    summary = _purge(module)
    assert [(r.method, r.url.path, r.url.params.get("member_id")) for r in seen] == [
        ("DELETE", "/api/v1/privacy/users/u-gone", "m-1"),
        ("DELETE", "/api/v1/privacy/users/u-gone", "m-2"),
        ("DELETE", "/api/v1/privacy/users/u-gone", None),
    ]
    members = [_decode(r.headers["x-wisefood-identity"], "fs-secret") for r in seen]
    assert [c["sub"] for c in members] == ["u-gone"] * 3
    assert [c["member"] for c in members] == ["m-1", "m-2", None]
    assert summary["foodscholar_erasures"] == 3
    assert "foodscholar" not in summary["failures"]


def test_without_the_secret_the_call_goes_out_unsigned(erasure, monkeypatch):
    module, seen, _ = erasure
    monkeypatch.delenv("FOODSCHOLAR_ASSERTION_SECRET", raising=False)
    _purge(module)
    assert len(seen) == 3
    assert all("x-wisefood-identity" not in r.headers for r in seen)


def test_an_older_foodscholar_without_the_route_is_not_a_failure(erasure):
    module, seen, answers = erasure
    answers["status"] = 404
    summary = _purge(module)
    assert len(seen) == 3
    assert summary["foodscholar_erasures"] == 0
    assert "foodscholar" not in summary["failures"]


def test_a_transient_failure_is_retried(erasure):
    module, seen, answers = erasure
    answers["status"] = lambda n: 503 if n == 1 else 200
    summary = _purge(module)
    assert len(seen) == 4  # first member twice, then the other two
    assert summary["foodscholar_erasures"] == 3
    assert "foodscholar" not in summary["failures"]


def test_a_lasting_failure_is_recorded_not_dropped(erasure):
    module, seen, answers = erasure
    answers["status"] = 500
    summary = _purge(module)
    assert "foodscholar" in summary["failures"]
    assert summary["foodscholar_erasures"] == 0
