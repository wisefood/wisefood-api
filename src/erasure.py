"""Account and data erasure, shared by guest teardown and self-service deletion.

The teardown order matters and is the reason this lives in one place: external
chat sessions first (they are not in our database and no cascade reaches them),
then the household (which cascades to members, profiles, meal plans, favorites,
adapted recipes and saved items), then the Keycloak user last — the household's
FK to the Keycloak user is ON DELETE SET NULL, so deleting the user first would
leave an orphaned household behind.

What is deliberately NOT erased:

- ``wisefood.user_consent`` rows. The ledger is append-only by contract (see
  ``api.v1.users.UserConsentEntity``): it is the record that a lawful basis
  existed for the processing that happened. Once the Keycloak user is gone the
  stored ``user_id`` no longer resolves to a person, so the retained row is
  pseudonymous. Callers must tell the user this rather than promising that
  literally everything disappears.
- ``analytics.*`` rows. They are anonymised in place rather than deleted, so
  aggregates already reported do not change when someone closes their account.
  Anonymised means more than nulling the account: the rows are PSEUDONYMOUS
  while anything still links them — a browser session reference the person
  may have quoted to support, a request id, the address, the text they typed,
  the pages they were on. So every session the person had is re-keyed to a
  fresh random reference (one per session, the same across tables, so a visit
  still counts as one visit and can no longer be found), request ids are
  dropped, and the address, user agent, typed text, page addresses and error
  context go. That is also what withdrawing analytics consent does.
- Nothing in FoodScholar any more, once it serves DELETE /privacy/users/{sub}:
  its questions, feedback, chat sessions and memory are erased through it
  (see ``_erase_foodscholar``). An older FoodScholar answers 404 and keeps only
  Q&A sessions that expire on their own TTL.
- Langfuse traces of model requests, which live in a separate system this code
  does not reach. They are keyed to the member id, so they become pseudonymous
  once the member rows are gone, but they are NOT deleted. The privacy notice
  says so; do not let a caller claim otherwise.
"""
import logging
import secrets
from typing import Any, Dict

from backend.keycloak import KEYCLOAK_ADMIN_CLIENT

logger = logging.getLogger(__name__)


async def purge_user(
    user_id: str, *, delete_account: bool = True, keep_shares: bool = False
) -> Dict[str, Any]:
    """Erase everything provisioned for a Keycloak user.

    Best-effort per step and never raises for a partial failure: a household
    that will not delete must not stop the Keycloak user from being removed, or
    the caller would be left logged in to an account they asked us to erase.
    Each failure is logged and reported in the returned summary so the caller
    can tell the user what actually happened.

    :param user_id: Keycloak user id (token ``sub`` claim)
    :param delete_account: also delete the Keycloak user itself
    :param keep_shares: leave share links readable for a grace period instead
        of deleting them. For a guest whose lifetime ran out — they never asked
        to be erased, and a link somebody else is holding should not break the
        moment their session did. Never for a request to be erased.
    :return: summary of what was removed and what failed
    """
    from api.v1.households import HOUSEHOLD
    from backend.foodchat import FOODCHAT

    summary: Dict[str, Any] = {
        "user_id": user_id,
        "households_deleted": 0,
        "members_deleted": 0,
        "chat_sessions_deleted": 0,
        "analytics_rows_anonymised": 0,
        "shares_removed": 0,
        "notification_rows_removed": 0,
        "account_deleted": False,
        "failures": [],
    }

    household = None
    try:
        household = await HOUSEHOLD.get_by_owner(user_id)
    except Exception:
        logger.warning("Erasure %s: household lookup failed", user_id, exc_info=True)
        summary["failures"].append("household_lookup")

    await _erase_foodscholar(
        user_id,
        [m.get("id") for m in ((household or {}).get("members") or []) if m.get("id")],
        summary,
    )

    if household:
        members = household.get("members") or []
        for member in members:
            try:
                sessions = await FOODCHAT.get_member_sessions(member["id"])
                for session in sessions or []:
                    await FOODCHAT.delete_session(
                        session_id=session["session_id"], member_id=member["id"]
                    )
                    summary["chat_sessions_deleted"] += 1
            except Exception:
                logger.warning(
                    "Erasure %s: chat session cleanup failed for member %s",
                    user_id,
                    member.get("id"),
                    exc_info=True,
                )
                summary["failures"].append("chat_sessions")

        try:
            await HOUSEHOLD.delete(household["id"])
            summary["households_deleted"] = 1
            summary["members_deleted"] = len(members)
        except Exception:
            logger.warning("Erasure %s: household deletion failed", user_id, exc_info=True)
            summary["failures"].append("household")

    try:
        from sharing import purge_owner_shares

        summary["shares_removed"] = await purge_owner_shares(
            user_id, grace=keep_shares
        )
    except Exception:
        logger.warning("Erasure %s: share cleanup failed", user_id, exc_info=True)
        summary["failures"].append("shares")

    try:
        from notifications import preferences as notification_preferences

        summary["notification_rows_removed"] = await notification_preferences.erase(user_id)
    except Exception:
        # The schema may not be applied; nothing was ever recorded then.
        logger.warning("Erasure %s: notification cleanup failed", user_id, exc_info=True)
        summary["failures"].append("notifications")

    try:
        summary["analytics_rows_anonymised"] = await anonymise_analytics(user_id)
    except Exception:
        logger.warning(
            "Erasure %s: analytics anonymisation failed", user_id, exc_info=True
        )
        summary["failures"].append("analytics")

    if delete_account:
        try:
            from starlette.concurrency import run_in_threadpool

            # Blocking Keycloak call; off the event loop (GW-3).
            await run_in_threadpool(KEYCLOAK_ADMIN_CLIENT().delete_user, user_id)
            summary["account_deleted"] = True
        except Exception:
            logger.warning("Erasure %s: account deletion failed", user_id, exc_info=True)
            summary["failures"].append("account")

    logger.info("Erasure complete for %s: %s", user_id, summary)
    return summary


#: Pause before the one retry of a failed FoodScholar erasure call.
_FOODSCHOLAR_RETRY_DELAY = 0.5


async def _erase_foodscholar(user_id: str, member_ids, summary: Dict[str, Any]) -> None:
    """FoodScholar's own copy: questions, feedback, chat sessions, memory.

    Once per member (while the member ids still exist, so before the
    household goes) and once for the account itself. Each call is tried
    twice; a call that still fails is logged and reported in the summary,
    like every other step. A FoodScholar without the route (404) is not a
    failure: it predates the erasure endpoint.
    """
    import asyncio

    from backend.foodscholar import FOODSCHOLAR
    from exceptions import APIException

    summary.setdefault("foodscholar_erasures", 0)
    for member_id in [*member_ids, None]:
        for attempt in (1, 2):
            try:
                result = await FOODSCHOLAR.erase_user(user_id, member_id=member_id)
                if result is not None:
                    summary["foodscholar_erasures"] += 1
                break
            except Exception as exc:
                retryable = not (
                    isinstance(exc, APIException) and 400 <= exc.status_code < 500
                    and exc.status_code != 429
                )
                if attempt == 1 and retryable:
                    await asyncio.sleep(_FOODSCHOLAR_RETRY_DELAY)
                    continue
                logger.warning(
                    "Erasure %s: FoodScholar erasure failed for member %s",
                    user_id, member_id, exc_info=True,
                )
                if "foodscholar" not in summary["failures"]:
                    summary["failures"].append("foodscholar")
                break


async def anonymise_analytics(user_id: str) -> int:
    """Strip a user's identity, and everything that could re-link it, from
    their activity rows, keeping the rows.

    Run on erasure ("Erase my data", guest expiry) and on withdrawal of
    analytics consent: once consent — the only basis for keeping a person's
    activity attributable — is withdrawn, it must stop being attributable.

    Steps, each table its own transaction so a missing table (a deployment that
    has not applied the analytics schema) is logged rather than raised:

    1. Collect every browser session the person had: from rows attributed to
       them, and from their device rows.
    2. Rows in those sessions, or attributed to them: identity, typed text,
       page addresses, error context and request ids are cleared, and the
       session reference is replaced by a random one (the same replacement in
       every table, so per-visit counts are unchanged). Device rows lose their
       address and user agent and are re-keyed the same way.
    3. Free-text keys inside event `props` go too.

    Returns the number of rows touched.

    Not covered: events for this user still sitting in the recorder's queue
    (at most one flush interval, about two seconds) are written after these
    UPDATEs run. The consent cache is invalidated so they land without an
    identity — and so without a session reference — on this replica; on other
    replicas the bound is the consent TTL.
    """
    from sqlalchemy import update

    from analytics import CONSENT
    from analytics.recorder import _CONDITIONAL_PROP_KEYS, _TEXT_PROP_KEYS
    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY
    from sql import AnalyticsSetting, ExpertReview

    # A cached "may attribute" decision would let events already queued for
    # this user be written with their id after the UPDATEs below ran.
    CONSENT.invalidate(user_id)

    sessions = await _sessions_of(user_id)
    # One fresh reference per session. Random rather than derived: a hash of
    # the old reference could be recomputed by anybody holding it.
    mapping = {old: f"erased-{secrets.token_hex(12)}" for old in sessions}
    old_ids = sorted(mapping)
    new_ids = [mapping[old] for old in old_ids]
    prop_keys = sorted(_TEXT_PROP_KEYS | _CONDITIONAL_PROP_KEYS)

    touched = 0
    for table, assignments in _ANONYMISE.items():
        statements = []
        if old_ids:
            statements.append((
                f"UPDATE analytics.{table} AS t SET {assignments}, "
                "client_session_id = m.new_id "
                "FROM (SELECT unnest(CAST(:old AS text[])) AS old_id, "
                "unnest(CAST(:new AS text[])) AS new_id) AS m "
                "WHERE t.client_session_id = m.old_id",
                {"old": old_ids, "new": new_ids, "keys": prop_keys},
            ))
        statements.append((
            f"UPDATE analytics.{table} AS t SET {assignments} WHERE t.user_id = :user_id",
            {"user_id": user_id, "keys": prop_keys},
        ))
        touched += await _run(user_id, table, statements)

    # The device rows: keyed by the session itself.
    device = []
    if old_ids:
        device.append((
            "UPDATE analytics.client_session AS t SET session_id = m.new_id, "
            "user_id = NULL, member_id = NULL, user_agent = NULL, ip_prefix = NULL "
            "FROM (SELECT unnest(CAST(:old AS text[])) AS old_id, "
            "unnest(CAST(:new AS text[])) AS new_id) AS m "
            "WHERE t.session_id = m.old_id",
            {"old": old_ids, "new": new_ids},
        ))
    device.append((
        "UPDATE analytics.client_session SET user_id = NULL, member_id = NULL, "
        "user_agent = NULL, ip_prefix = NULL WHERE user_id = :user_id",
        {"user_id": user_id},
    ))
    touched += await _run(user_id, "client_session", device)

    # Who reviewed and who changed settings: the subject stays where it is the
    # audit key (reviewer_id), the human-readable name does not.
    for model, subject, values in (
        (ExpertReview, "reviewer_id", {"reviewer_name": None}),
        (AnalyticsSetting, "updated_by", {"updated_by": None}),
    ):
        table = model.__table__
        try:
            async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
                result = await db.execute(
                    update(table).where(table.c[subject] == user_id).values(**values)
                )
                await db.commit()
                touched += result.rowcount or 0
        except Exception:
            logger.warning(
                "Erasure %s: analytics table %s not anonymised",
                user_id,
                table.name,
                exc_info=True,
            )
    return touched


#: table -> the SET list that anonymises one of its rows. Column names are
#: constants; every value is bound. `request_id` goes everywhere: it is the
#: other way a row is found again (it is printed on error pages and in logs).
_ANONYMISE = {
    "event": (
        "user_id = NULL, member_id = NULL, household_id = NULL, roles = NULL, "
        "request_id = NULL, props = COALESCE(t.props, '{}'::jsonb) - CAST(:keys AS text[])"
    ),
    "search_query": (
        "user_id = NULL, member_id = NULL, request_id = NULL, "
        "raw_query = NULL, normalized_query = NULL"
    ),
    "llm_usage": "user_id = NULL, member_id = NULL, request_id = NULL",
    "feedback": "user_id = NULL, member_id = NULL, request_id = NULL, comment = NULL",
    # An error keeps its message, stack and fingerprint — redacted, and what
    # the group is built from — and loses the page it happened on, the steps
    # that led there and the free-form context.
    "client_error": (
        "user_id = NULL, member_id = NULL, request_id = NULL, "
        "context = '{}'::jsonb, breadcrumbs = '[]'::jsonb, url_path = NULL"
    ),
    "ui_interaction": "user_id = NULL, page_path = NULL, element_label = NULL",
    "web_vital": "user_id = NULL",
}

#: Tables that carry a browser session reference, where a person's sessions
#: are looked for.
_SESSION_TABLES = (
    "event", "search_query", "llm_usage", "feedback",
    "client_error", "ui_interaction", "web_vital",
)


async def _sessions_of(user_id: str):
    """Every browser session reference attributed to this person."""
    from sqlalchemy import text

    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY

    found = set()
    queries = [
        f"SELECT DISTINCT client_session_id FROM analytics.{table} "
        "WHERE user_id = :user_id AND client_session_id IS NOT NULL"
        for table in _SESSION_TABLES
    ] + ["SELECT session_id FROM analytics.client_session WHERE user_id = :user_id"]
    for query in queries:
        try:
            async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
                rows = (await db.execute(text(query), {"user_id": user_id})).all()
            found.update(row[0] for row in rows if row[0])
        except Exception:
            logger.warning("Erasure %s: sessions not collected from one table", user_id, exc_info=True)
    return found


async def _run(user_id: str, table: str, statements) -> int:
    """Run one table's statements in one transaction. Never raises."""
    from sqlalchemy import text

    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY

    touched = 0
    try:
        async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
            for sql, params in statements:
                # Only bind what the statement names; asyncpg refuses extras.
                used = {k: v for k, v in params.items() if f":{k}" in sql}
                result = await db.execute(text(sql), used)
                touched += result.rowcount or 0
            await db.commit()
    except Exception:
        logger.warning(
            "Erasure %s: analytics table %s not anonymised", user_id, table, exc_info=True
        )
    return touched
