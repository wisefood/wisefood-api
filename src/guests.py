"""Ephemeral guest account lifecycle.

Guests are real Keycloak users so every existing ownership check
(``owner_id == sub``) isolates them from each other with no special-casing:
two guests can never collide because each gets a unique ``sub``.

Conventions (Keycloak is the single source of truth — no side registry):
- username:   ``guest-<hex>`` (GUEST_USERNAME_PREFIX)
- realm role: ``guest`` (created by keycloak-init)
- attributes: ``wisefood_guest=true``, ``wisefood_guest_expires_at=<unix ts>``

Each guest is provisioned with a household + one adult member so the UI's
profile gate passes immediately. Both carry placeholder names
(GUEST_HOUSEHOLD_NAME / GUEST_MEMBER_NAME) and the household is tagged
``metadata.guest = true``. When a guest keeps the account (``claim_guest``)
the tag flips and ``metadata.onboarding = "pending"`` is set, which is what
tells the console to run the household setup wizard once on the next
sign-in so the placeholders get replaced by the person's own names. The
wizard writes ``"complete"`` or ``"skipped"`` back through the ordinary
household PATCH; nothing here reads the value again.

Teardown deletes external chat sessions, the household (cascades to
members/plans), then the Keycloak user — in that order, because the
household FK to the Keycloak user is ON DELETE SET NULL and would otherwise
leave an orphaned household behind.
"""
import logging
import secrets
import time
import uuid
from typing import Any, Dict, List

from starlette.concurrency import run_in_threadpool

import kutils
from backend.keycloak import KEYCLOAK_ADMIN_CLIENT
from exceptions import AuthenticationError, AuthorizationError, ConflictError
from main import config

logger = logging.getLogger(__name__)

GUEST_USERNAME_PREFIX = "guest-"
GUEST_ROLE = "guest"
GUEST_ATTRIBUTE = "wisefood_guest"
GUEST_EXPIRES_ATTRIBUTE = "wisefood_guest_expires_at"

#: Placeholder names a guest's household and member are provisioned with.
#: The console treats these exact strings as "never set" when it prefills
#: the setup wizard after a claim, so change them there too if they change.
GUEST_HOUSEHOLD_NAME = "Guest Household"
GUEST_MEMBER_NAME = "Guest"

#: Household metadata key the console reads to decide whether to run the
#: setup wizard, and the value that means "run it".
HOUSEHOLD_ONBOARDING_KEY = "onboarding"
HOUSEHOLD_ONBOARDING_PENDING = "pending"


def _generate_password() -> str:
    # Suffix guarantees the realm password policy
    # (length, special char, upper case, digit) is always satisfied.
    return secrets.token_urlsafe(24) + "!A1a"


def _guest_users(max_results: int) -> List[Dict[str, Any]]:
    """Fetch the guest accounts Keycloak currently holds.

    Identification is by the ``guest`` REALM ROLE, not by the guest attribute.
    Keycloak's declarative user profile rejects unmanaged attributes by default
    from version 24 on, so ``wisefood_guest`` can be silently dropped at
    creation — and an attribute-only filter then matches nothing, which leaves
    every guest un-reaped forever. The role is assigned through its own API call
    and cannot be dropped that way.

    Both guards are kept: the role says it was minted as a guest, and the strict
    username prefix keeps a real user who somehow holds the role out of reach.
    """
    admin = KEYCLOAK_ADMIN_CLIENT()
    users: List[Dict[str, Any]] = []

    try:
        users = admin.get_realm_role_members(
            GUEST_ROLE, query={"max": max_results}
        ) or []
    except Exception:
        logger.warning(
            "Guest lookup by realm role failed — falling back to username search",
            exc_info=True,
        )

    if not users:
        # briefRepresentation=False asks for attributes explicitly rather than
        # relying on the server default, which has changed across versions.
        users = admin.get_users(
            query={
                "username": GUEST_USERNAME_PREFIX,
                "max": max_results,
                "briefRepresentation": False,
            }
        ) or []

    # Keycloak username search is infix — keep strict prefix matches only.
    # With registrationEmailAsUsername the stored username is the synthetic
    # guest email, which carries the same prefix.
    return [
        u for u in users if u.get("username", "").startswith(GUEST_USERNAME_PREFIX)
    ]


def _guest_expires_at(user: Dict[str, Any]) -> int | None:
    """When this guest is due for deletion, or None if it cannot be determined.

    Prefers the expiry attribute written at creation. When that is missing —
    the realm dropped it, or the guest predates it — falls back to Keycloak's
    own ``createdTimestamp`` plus the configured TTL, which is present in every
    user representation.

    Returning None means "do not touch": the previous code defaulted an
    unreadable expiry to 0, which reads as "expired since 1970" and would have
    deleted every guest it could not parse.
    """
    raw = (user.get("attributes") or {}).get(GUEST_EXPIRES_ATTRIBUTE) or []
    if raw:
        try:
            return int(raw[0])
        except (ValueError, TypeError):
            logger.warning(
                "Guest %s: unparseable expiry %r", user.get("username"), raw[0]
            )

    created_ms = user.get("createdTimestamp")
    if created_ms:
        try:
            return int(created_ms) // 1000 + config.settings["GUEST_TTL_SECONDS"]
        except (ValueError, TypeError):
            pass

    return None


def _create_keycloak_guest(username: str, email: str, password: str, expires_at: int) -> str:
    """The Keycloak half of guest creation. Blocking: run it in a thread."""
    admin = KEYCLOAK_ADMIN_CLIENT()
    user_id = admin.create_user(
        {
            "username": username,
            "email": email,
            "firstName": "Guest",
            "lastName": "User",
            "enabled": True,
            "emailVerified": True,
            "attributes": {
                GUEST_ATTRIBUTE: ["true"],
                GUEST_EXPIRES_ATTRIBUTE: [str(expires_at)],
            },
            "credentials": [
                {"type": "password", "value": password, "temporary": False}
            ],
        }
    )

    # Keycloak 24+ drops attributes the realm's user profile does not declare,
    # without erroring. Say so once per creation instead of discovering it as
    # guests that never expire.
    try:
        stored = (admin.get_user(user_id).get("attributes") or {})
        if stored.get(GUEST_EXPIRES_ATTRIBUTE) != [str(expires_at)]:
            logger.warning(
                "Guest %s: realm did not store %s (got %r). Expiry will fall "
                "back to createdTimestamp + TTL; allow unmanaged attributes in "
                "the realm user profile to restore exact expiries.",
                username, GUEST_EXPIRES_ATTRIBUTE,
                stored.get(GUEST_EXPIRES_ATTRIBUTE),
            )
    except Exception:
        logger.debug("Guest %s: attribute read-back failed", username, exc_info=True)
    return user_id


def _assign_guest_role(user_id: str) -> None:
    admin = KEYCLOAK_ADMIN_CLIENT()
    admin.assign_realm_roles(user_id, [admin.get_realm_role(GUEST_ROLE)])


def _guest_token(username: str, email: str, password: str):
    # With registrationEmailAsUsername the realm may have stored the
    # email as the username, so fall back to it for the token grant.
    try:
        return kutils.get_token(username, password)
    except AuthenticationError:
        return kutils.get_token(email, password)


async def create_guest() -> Dict[str, Any]:
    """Create an ephemeral guest: Keycloak user + household/member + token.

    Every Keycloak call runs in a thread: this is an `async` route, and about
    six synchronous admin calls on the event loop stalled every other request
    for as long as Keycloak took to answer them (GW-3).
    """
    if not config.settings["GUEST_ENABLED"]:
        raise AuthorizationError(detail="Guest access is disabled")

    max_active = config.settings["GUEST_MAX_ACTIVE"]
    active = await run_in_threadpool(_guest_users, max_active + 1)
    if len(active) >= max_active:
        raise ConflictError(
            detail="Guest capacity reached — please try again later"
        )

    ttl = config.settings["GUEST_TTL_SECONDS"]
    expires_at = int(time.time()) + ttl
    username = GUEST_USERNAME_PREFIX + uuid.uuid4().hex[:12]
    # The realm requires an email on every user (registrationEmailAsUsername),
    # so guests get a synthetic, never-delivered address. emailVerified=True
    # prevents any verification mail from being triggered.
    email = f"{username}@{config.settings['GUEST_EMAIL_DOMAIN']}"
    password = _generate_password()

    user_id = await run_in_threadpool(
        _create_keycloak_guest, username, email, password, expires_at
    )

    try:
        await run_in_threadpool(_assign_guest_role, user_id)

        from api.v1.households import HOUSEHOLD

        household = await HOUSEHOLD.create(
            spec={
                "name": GUEST_HOUSEHOLD_NAME,
                "metadata": {"guest": True},
                "members": [{"name": GUEST_MEMBER_NAME, "age_group": "adult"}],
            },
            creator={"sub": user_id},
        )

        token = await run_in_threadpool(_guest_token, username, email, password)
    except Exception:
        # Never leave a half-provisioned guest behind.
        logger.exception("Guest provisioning failed — rolling back %s", username)
        await delete_guest(user_id)
        raise

    members = household.get("members") or []
    return {
        "token": token,
        "guest": {
            "user_id": user_id,
            "username": username,
            "expires_at": expires_at,
            "ttl_seconds": ttl,
            "household_id": household["id"],
            "member_id": members[0]["id"] if members else None,
        },
    }


def is_guest(user_id: str) -> bool:
    """Whether this Keycloak user still holds the guest role.

    The role, not the attribute: Keycloak 24+ silently drops attributes the
    realm's user profile does not declare, so `wisefood_guest` may never have
    been stored. The role is assigned through its own API call and survives.
    """
    admin = KEYCLOAK_ADMIN_CLIENT()
    try:
        roles = admin.get_realm_roles_of_user(user_id) or []
    except Exception:
        logger.warning("Could not read roles for %s", user_id, exc_info=True)
        return False
    return any((r or {}).get("name") == GUEST_ROLE for r in roles)


async def mark_household_for_setup(user_id: str) -> bool:
    """Flag the claimed account's household so the console runs setup once.

    The household a guest was given still says "Guest Household" with a
    member called "Guest", and nothing about the claim itself changes that.
    Setting ``metadata.onboarding = "pending"`` (and dropping the ``guest``
    tag, which would otherwise describe a permanent account's household as
    a guest's) is the signal the console's profile gate reads; it sends the
    person through the household wizard in "claim" mode on their next
    sign-in, and the wizard's own PATCH replaces the value.

    Returns whether the flag was written. A missing household — possible if
    the guest erased it before claiming — is reported as not written, not
    raised: the account is already permanent by the time this runs.
    """
    from api.v1.households import HOUSEHOLD

    household = await HOUSEHOLD.get_by_owner(user_id)
    if not household:
        logger.warning("Claim %s: no household to flag for setup", user_id)
        return False

    metadata = dict(household.get("metadata") or {})
    metadata["guest"] = False
    metadata["claimed_at"] = int(time.time())
    metadata[HOUSEHOLD_ONBOARDING_KEY] = HOUSEHOLD_ONBOARDING_PENDING
    await HOUSEHOLD.patch(household["id"], {"metadata": metadata})
    return True


def _claim_in_keycloak(
    user_id: str, email: str, password: str, first_name: str, last_name: str
) -> bool:
    """Steps (1)-(3) of a claim, plus the verification mail. Blocking.

    Returns whether Keycloak accepted the request to send the verification
    mail. See `claim_guest` for why the steps are in this order.
    """
    from exceptions import ConflictError as _Conflict  # local: see module head

    if not is_guest(user_id):
        raise AuthorizationError(detail="This account is not a guest account")

    admin = KEYCLOAK_ADMIN_CLIENT()

    # Refuse a collision rather than trying to merge. Merging two households is
    # a real migration with real ways to lose data, and the share link is the
    # better answer for "I already have an account and want this plan".
    existing = admin.get_users({"email": email}) or []
    if any(u.get("id") != user_id for u in existing):
        raise _Conflict(
            "That email already has a WiseFood account. Sign in to it instead — "
            "you can share this plan to yourself from here first."
        )

    # (1) Identity and credentials. The realm registers email as username, so
    # the username moves too — leaving `guest-<hex>` behind would also leave a
    # permanent account matching the reaper's username guard.
    #
    # VERIFY_EMAIL as a required action (GW-15): the account cannot sign in
    # again until the address is proven through Keycloak's own verification
    # flow. The claim already signs the guest's tab out and sends it to the
    # login page, which is exactly where Keycloak asks for that proof. Someone
    # who types another person's address gets an account they cannot use
    # (and the real owner can still take it over with a password reset).
    identity = {
        "username": email,
        "email": email,
        "emailVerified": False,
        **({"firstName": first_name.strip()} if first_name.strip() else {}),
        **({"lastName": last_name.strip()} if last_name.strip() else {}),
    }
    if config.settings.get("GUEST_CLAIM_REQUIRE_EMAIL_VERIFICATION", True):
        identity["requiredActions"] = ["VERIFY_EMAIL"]
    admin.update_user(user_id, identity)
    admin.set_user_password(user_id, password, temporary=False)

    # (2) The role. After this the account is invisible to `reap_expired_guests`
    # and therefore permanent, which is why it comes before the tidying.
    try:
        admin.delete_realm_roles_of_user(user_id, [admin.get_realm_role(GUEST_ROLE)])
    except Exception:
        logger.exception("Claim %s: guest role could not be removed", user_id)
        raise

    # (3) Tidying. Best-effort: the account is already permanent, and failing
    # the claim here would tell the user it did not work when it did.
    try:
        admin.update_user(user_id, {"attributes": {
            GUEST_ATTRIBUTE: [], GUEST_EXPIRES_ATTRIBUTE: [],
        }})
    except Exception:
        logger.warning("Claim %s: guest attributes not cleared", user_id, exc_info=True)

    try:
        admin.send_verify_email(user_id=user_id)
        return True
    except Exception:
        # Keycloak's SMTP is separate from ours and may not be configured.
        # An unverified address is a smaller problem than a failed claim.
        logger.warning("Claim %s: verification mail not sent", user_id, exc_info=True)
        return False


async def claim_guest(
    user_id: str,
    *,
    email: str,
    password: str,
    first_name: str = "",
    last_name: str = "",
) -> Dict[str, Any]:
    """Turn a guest into a permanent account, in place.

    Nothing moves. A guest is already a real Keycloak user, and everything
    they made is owned by their `sub` or by the household provisioned for it,
    so keeping the same user keeps the meal plans, the chat sessions and the
    household exactly where they are. There is no migration to get wrong and
    no window where their content belongs to nobody.

    The writes are ordered so that a failure falls *backwards* into "still a
    guest", which is retryable, rather than forwards into "no longer a guest
    and cannot sign in", which is not:

    1. credentials and identity — a guest who gains a password is unharmed
    2. the role — once it is gone the reaper cannot see them, so this is the
       step that makes the account permanent
    3. the attributes — cosmetic by then, since the reaper matches on the role
    4. the household flag that sends them through the setup wizard next time

    The email is left unverified and Keycloak is asked to send its own
    verification mail. Marking it verified here would be friendlier by one
    click and would let anybody claim an address they do not own, which
    permanently blocks the real owner from registering it.
    """
    email = (email or "").strip().lower()
    if not email:
        raise ValueError("email is required")

    # Every Keycloak call runs in a thread (GW-3).
    verification_sent = await run_in_threadpool(
        _claim_in_keycloak, user_id, email, password, first_name, last_name
    )

    # (4) The household. Same rule as the attributes: the account is theirs
    # whether or not this lands, and if it does not they simply keep the
    # placeholder names until they rename them from the profile page.
    try:
        household_setup_pending = await mark_household_for_setup(user_id)
    except Exception:
        logger.warning("Claim %s: household not flagged for setup", user_id, exc_info=True)
        household_setup_pending = False

    logger.info("Guest %s claimed as a permanent account", user_id)
    return {
        "user_id": user_id,
        "email": email,
        "email_verified": False,
        "verification_sent": verification_sent,
        "household_setup_pending": household_setup_pending,
    }


async def delete_guest(user_id: str) -> None:
    """Tear down a guest: chat sessions, household (cascades), Keycloak user.

    Shares the teardown with self-service account erasure (``erasure.purge_user``)
    so the two can never drift — a guest and a registered account must be erased
    the same way. Still raises when the Keycloak user survives, because
    ``reap_expired_guests`` counts successes and a guest that outlives its expiry
    has to keep being retried.
    """
    from erasure import purge_user

    # `keep_shares`: a guest whose lifetime ran out never asked to be erased,
    # and a link they sent somebody should not break the moment their session
    # did. The snapshot names nobody, so it is given a grace period rather
    # than deleted — and coming back to keep the account is how it stops
    # expiring at all.
    summary = await purge_user(user_id, keep_shares=True)
    if not summary["account_deleted"]:
        raise RuntimeError(f"Guest {user_id} could not be deleted from Keycloak")
    logger.info("Guest %s deleted", user_id)


async def reap_expired_guests() -> int:
    """Delete every guest whose lifetime is up.

    Logs what it saw, not only what it deleted: a reaper that quietly finds zero
    guests looks identical to a reaper with nothing to do, which is how this went
    unnoticed. Counts are logged whenever any guest exists at all.
    """
    now = int(time.time())
    reaped = 0
    guests = await run_in_threadpool(_guest_users, 1000)
    undetermined = 0

    for user in guests:
        expires_at = _guest_expires_at(user)
        if expires_at is None:
            undetermined += 1
            continue
        if expires_at > now:
            continue
        try:
            await delete_guest(user["id"])
            reaped += 1
        except Exception:
            logger.warning(
                "Failed to reap guest %s", user.get("username"), exc_info=True
            )

    if guests:
        logger.info(
            "Guest reaper: %d guest(s) found, %d expired and removed, "
            "%d with no determinable expiry (left alone)",
            len(guests), reaped, undetermined,
        )
    if undetermined:
        logger.warning(
            "%d guest(s) carry neither an expiry attribute nor a creation "
            "timestamp — they will never be reaped. Check whether the realm's "
            "user profile permits unmanaged attributes.",
            undetermined,
        )
    return reaped
