"""The analytics privacy fixes against a real Postgres.

Needs a database with `schemas/50`–`53` applied (POSTGRES_* as for the other
e2e tests). Skipped when none is reachable. Covers what only the database can
show: the erasure statements, the session upsert's ownership rule, the
append-only access trail, the retention steps and the report timeout.
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

import main  # noqa: F401 — config for backend.postgres

pytestmark = pytest.mark.asyncio(loop_scope="module")


async def _db():
    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY

    return POSTGRES_ASYNC_SESSION_FACTORY()()


@pytest_asyncio.fixture(autouse=True, loop_scope="module")
async def database():
    try:
        async with await _db() as db:
            await db.execute(text("SELECT 1 FROM analytics.privileged_access LIMIT 1"))
    except Exception as exc:  # pragma: no cover — environment
        pytest.skip(f"no analytics database: {exc}")
    yield


def _sid():
    alphabet = "23456789abcdefghjkmnpqrstuvwxyz"
    raw = uuid.uuid4().int
    chars = []
    for _ in range(12):
        raw, i = divmod(raw, len(alphabet))
        chars.append(alphabet[i])
    s = "".join(chars)
    return f"{s[:4]}-{s[4:8]}-{s[8:]}"


async def test_erasure_rekeys_sessions_and_clears_what_relinks(monkeypatch):
    from erasure import anonymise_analytics

    user = f"u-{uuid.uuid4().hex[:8]}"
    marker = f"h-{uuid.uuid4().hex[:12]}"
    session, untouched = _sid(), _sid()
    async with await _db() as db:
        for sql, params in (
            ("INSERT INTO analytics.event (app, event_type, user_id, client_session_id, request_id, props) "
             "VALUES ('platform','page.view',:u,:s,'req-1', CAST(:p AS jsonb))",
             {"u": user, "s": session, "p": '{"q": "coeliac", "path": "/x", "count": 2}'}),
            # Recorded before consent: no user, same session.
            ("INSERT INTO analytics.event (app, event_type, client_session_id, request_id, props) "
             "VALUES ('platform','page.view',:s,'req-0','{}')", {"s": session}),
            ("INSERT INTO analytics.search_query (app, surface, user_id, client_session_id, request_id, raw_query, normalized_query, query_hash) "
             "VALUES ('recipewrangler','recipes',:u,:s,'req-2','Coeliac','coeliac',:h)",
             {"u": user, "s": session, "h": marker}),
            ("INSERT INTO analytics.client_session (session_id, user_id, user_agent, ip_prefix) "
             "VALUES (:s, :u, 'UA', '81.4.127.66')", {"s": session, "u": user}),
            ("INSERT INTO analytics.ui_interaction (app, path, kind, client_session_id, page_path) "
             "VALUES ('platform','/shared/[token]','click',:s,'/app/shared/abc')", {"s": session}),
            ("INSERT INTO analytics.event (app, event_type, client_session_id, props) "
             "VALUES ('platform','page.view',:s,'{}')", {"s": untouched}),
        ):
            await db.execute(text(sql), params)
        await db.commit()

    touched = await anonymise_analytics(user)
    assert touched >= 5

    async with await _db() as db:
        assert (await db.execute(text(
            "SELECT count(*) FROM analytics.event WHERE user_id = :u OR client_session_id = :s"),
            {"u": user, "s": session})).scalar() == 0
        rows = (await db.execute(text(
            "SELECT DISTINCT client_session_id FROM analytics.event WHERE request_id IS NULL "
            "AND client_session_id LIKE 'erased-%' AND event_type='page.view' "
            "AND client_session_id IN (SELECT client_session_id FROM analytics.search_query "
            "WHERE query_hash = :h AND normalized_query IS NULL AND raw_query IS NULL)"),
            {"h": marker})).all()
        # One replacement, shared by the event, the pre-consent event and the search.
        assert len(rows) == 1
        new_id = rows[0][0]
        props = (await db.execute(text(
            "SELECT props FROM analytics.event WHERE client_session_id = :n AND props ? 'count'"),
            {"n": new_id})).scalar()
        assert props == {"count": 2}
        device = (await db.execute(text(
            "SELECT user_id, user_agent, ip_prefix FROM analytics.client_session WHERE session_id = :n"),
            {"n": new_id})).one()
        assert tuple(device) == (None, None, None)
        assert (await db.execute(text(
            "SELECT page_path FROM analytics.ui_interaction WHERE client_session_id = :n"),
            {"n": new_id})).scalar() is None
        # Somebody else's session is left alone.
        assert (await db.execute(text(
            "SELECT count(*) FROM analytics.event WHERE client_session_id = :s"),
            {"s": untouched})).scalar() == 1


async def test_a_session_row_belongs_to_its_first_person():
    from analytics.recorder import ActivityRecorder
    from sql import ClientSession

    session = _sid()
    now = datetime.now(timezone.utc)
    table = ClientSession.__table__

    def row(user, agent, viewport):
        return {"session_id": session, "started_at": now, "last_seen_at": now,
                "user_id": user, "user_agent": agent, "ip_prefix": f"10.0.{viewport % 250}.0/24",
                "viewport_w": viewport, "is_bot": False}

    async with await _db() as db:
        await ActivityRecorder._upsert_sessions(db, table, [row("owner", "UA-1", 1000)])
        await db.commit()
        # Somebody quoting the same reference changes nothing.
        await ActivityRecorder._upsert_sessions(db, table, [row("intruder", "UA-2", 400)])
        await db.commit()
        # The owner's later report refines what is unknown, never who or what.
        await ActivityRecorder._upsert_sessions(db, table, [row("owner", "UA-3", 1200)])
        await db.commit()
        stored = (await db.execute(text(
            "SELECT user_id, user_agent, viewport_w FROM analytics.client_session WHERE session_id = :s"),
            {"s": session})).one()
    assert tuple(stored) == ("owner", "UA-1", 1200)


async def test_the_session_owner_lookup_reads_the_device_table():
    from analytics.recorder import ActivityRecorder

    session = _sid()
    async with await _db() as db:
        await db.execute(text(
            "INSERT INTO analytics.client_session (session_id, user_id) VALUES (:s, 'owner-x')"),
            {"s": session})
        await db.commit()
    owners = await ActivityRecorder._session_owners({session, _sid()})
    assert owners == {session: "owner-x"}


async def test_the_trail_is_written_and_read_back():
    import context
    from analytics import audit
    from analytics.reports import expert_activity

    actor = f"expert-{uuid.uuid4().hex[:6]}"
    tokens = context.bind(request_id="rq", user_sub=actor, user_roles=["expert"])
    try:
        assert await audit.record("expert.session_reviewed", props={"session_id": "abc"})
        assert await audit.record_many(
            "expert.conversation_read", ["c1", "c2"], target_type="conversation", required=True
        )
    finally:
        context.reset(tokens)
    report = await expert_activity(days=1)
    assert report["source"] == "privileged_access"
    mine = [row for row in report["by_actor"] if row["user_id"] == actor]
    assert {row["action"]: row["count"] for row in mine} == {
        "expert.session_reviewed": 1, "expert.conversation_read": 2,
    }
    async with await _db() as db:
        with pytest.raises(Exception):
            await db.execute(text(
                "UPDATE analytics.privileged_access SET actor_id = 'someone-else' WHERE actor_id = :a"),
                {"a": actor})
            await db.commit()


async def test_retention_covers_what_used_to_be_kept_forever(monkeypatch):
    from analytics.reports import apply_retention

    old = datetime.now(timezone.utc) - timedelta(days=400)
    marker = uuid.uuid4().hex[:8]
    async with await _db() as db:
        await db.execute(text(
            "INSERT INTO analytics.feedback (occurred_at, app, target_type, rating_kind, rating_value, "
            "comment, user_id, status, source) VALUES (:t,'platform','platform','thumbs','down',:c,'u','new','ui')"),
            {"t": old, "c": f"my name is {marker}"})
        await db.execute(text(
            "INSERT INTO analytics.error_group (fingerprint, app, kind, first_seen_at, last_seen_at) "
            "VALUES (:f,'platform','error',:t,:t)"), {"f": f"fp-{marker}", "t": old})
        await db.commit()
    removed = await apply_retention(365)
    assert removed["feedback"] >= 1 and removed["error_group"] >= 1
    assert removed["privileged_access"] >= 0
    async with await _db() as db:
        kept = (await db.execute(text(
            "SELECT rating_value, comment, user_id FROM analytics.feedback WHERE occurred_at = :t "
            "AND rating_value = 'down' AND comment IS NULL"), {"t": old})).first()
        assert kept is not None and kept[2] is None
        assert (await db.execute(text(
            "SELECT count(*) FROM analytics.error_group WHERE fingerprint = :f"),
            {"f": f"fp-{marker}"})).scalar() == 0


async def test_a_slow_report_is_cancelled(monkeypatch):
    from analytics import db as analytics_db

    monkeypatch.setenv("ANALYTICS_REPORT_TIMEOUT_MS", "1000")
    monkeypatch.setattr(analytics_db, "_report_factory", None)
    monkeypatch.setattr(analytics_db, "_report_engine", None)
    async with analytics_db.report_session_factory()() as db:
        with pytest.raises(Exception) as caught:
            await db.execute(text("SELECT pg_sleep(3)"))
    assert "timeout" in str(caught.value).lower() or "cancel" in str(caught.value).lower()
    await analytics_db._report_engine.dispose()
    monkeypatch.setattr(analytics_db, "_report_factory", None)
    monkeypatch.setattr(analytics_db, "_report_engine", None)


async def test_the_conversation_owner_lookup():
    from analytics.reports import conversation_owner

    conv = f"conv-{uuid.uuid4().hex[:8]}"
    async with await _db() as db:
        await db.execute(text(
            "INSERT INTO analytics.event (app, event_type, user_id, props) VALUES "
            "('foodchat','chat.turn','owner-1', CAST(:p AS jsonb)),"
            "('foodchat','chat.plan_generated', NULL, CAST(:p AS jsonb))"),
            {"p": f'{{"session_id": "{conv}"}}'})
        await db.commit()
    owner = await conversation_owner(conv)
    assert owner == {"events": 2, "user_id": "owner-1", "guest": False}
