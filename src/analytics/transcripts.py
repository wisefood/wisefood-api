"""Whose FoodChat conversations may be read in the console, and by whom.

A conversation's words are the most personal thing the console can show: what
somebody typed about their household's food, and the profile — health
conditions included — a plan was built around. Until this, any expert could
read and bulk-export every conversation, guests' and research refusers'
included. Raw Langfuse traces, which carry the same content, were already
admin-only for this reason: "expert" is a role granted for curating the corpus.

The rule now:

* **Admins only**, enforced by the routes (`auth("admin")`).
* **Only conversations whose account holder has research consent** — the same
  ledger, and the same reading of it, as `consents.research_eligible_members`,
  which FoodChat's research export already obeys. Users were told their
  conversations are used for testing only if they agree, and that turning it
  off keeps them out of everything made afterwards.
* **Never a guest's.** Guests are told their data is deleted when it expires
  and cannot give research consent.
* **Unknown means no.** The owner of a conversation is known only from the
  analytics rows FoodChat reported for it, and those carry the account only
  when the person agreed to analytics. If there is no single owner on record,
  consent cannot be checked, and the conversation is not shown.

Every read and export is written to the access trail (`analytics.audit`) by
the routes, before anything is fetched.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

GUEST_REASON = (
    "Guest conversations are never shown: a guest's data is promised to expire "
    "with the guest session."
)
UNKNOWN_OWNER_REASON = (
    "Whose conversation this is is not on record, so research consent cannot be "
    "checked. It is not shown."
)
NO_CONSENT_REASON = (
    "The account holder has not agreed to their conversations being used to "
    "test WiseFood, so this conversation is not shown."
)


async def research_consenting(user_ids: Iterable[str]) -> Set[str]:
    """The accounts among `user_ids` whose latest research answer is yes."""
    import consents

    wanted = {uid for uid in user_ids if uid}
    if not wanted:
        return set()
    grant, withdraw = consents.PURPOSES["research"]
    rows = await consents.latest_rows(wanted, [grant, withdraw])
    out: Set[str] = set()
    for uid in wanted:
        granted = rows.get((uid, grant))
        withdrawn = rows.get((uid, withdraw))
        enabled, decided_at = consents.resolve(
            granted["granted_at"] if granted else None,
            withdrawn["granted_at"] if withdrawn else None,
        )
        # Silence is no for research, whatever the analytics mode says.
        if enabled and decided_at is not None:
            out.add(uid)
    return out


async def _guests(user_ids: Iterable[str]) -> Set[str]:
    """The accounts among `user_ids` that are guest accounts right now.

    A Keycloak lookup each, a few at a time. A lookup that fails counts as a
    guest: the answer that is safe to be wrong in.
    """
    from guests import is_guest

    wanted = [uid for uid in set(user_ids) if uid]
    found: Set[str] = set()
    limit = asyncio.Semaphore(4)

    async def check(uid: str) -> None:
        async with limit:
            try:
                if await asyncio.to_thread(is_guest, uid):
                    found.add(uid)
            except Exception:
                logger.info("analytics.transcript_guest_check_failed", exc_info=True)
                found.add(uid)

    await asyncio.gather(*(check(uid) for uid in wanted))
    return found


async def readable_owners(user_ids: Iterable[str]) -> Set[str]:
    """Accounts whose conversations may be read: research yes, not a guest."""
    consenting = await research_consenting(user_ids)
    if not consenting:
        return set()
    return consenting - await _guests(consenting)


async def check_conversation(session_id: str) -> Optional[str]:
    """None if the conversation may be read, otherwise the reason it may not."""
    from analytics.reports import conversation_owner

    owner = await conversation_owner(session_id)
    if owner.get("guest"):
        return GUEST_REASON
    user_id = owner.get("user_id")
    if not user_id:
        return UNKNOWN_OWNER_REASON
    if user_id not in await readable_owners([user_id]):
        return NO_CONSENT_REASON
    return None


async def filter_readable(
    conversations: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """The list's rows an export may include, and how many were withheld.

    Rows come from `foodchat_conversations`, which already carries each
    conversation's single owner (`user_id`, present only with analytics
    consent) and whether a guest held it (`who`).
    """
    candidates = [
        row for row in conversations
        if row.get("who") != "guest" and row.get("user_id")
    ]
    allowed = await readable_owners(row["user_id"] for row in candidates)
    kept = [row for row in candidates if row["user_id"] in allowed]
    return kept, len(conversations) - len(kept)
