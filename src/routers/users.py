"""
User account endpoints (scoped to the authenticated Keycloak USER — the
token `sub` claim — NOT a household member).

Hosts GDPR-style consent recording: after login the UI shows a consent bar
("cookies + processing of personal information solely for service
provision"); acceptance is recorded per user with timestamp and client IP.
The user id is ALWAYS derived from the verified token, never from client
input, and the endpoints are available to any authenticated user,
including guests.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request

import kutils
from auth import auth
from budget import ip_rate_limit
from exceptions import DataError, InternalError
from routers.generic import render
from schemas import (
    AnalyticsConsentStatus,
    AnalyticsConsentUpdate,
    ConsentAcceptance,
    ConsentPurposeUpdate,
    UserConsentCreate,
    UserConsentRecord,
    UserConsentStatus,
    GuestClaim,
    NotificationPreferences,
    NotificationPreferencesUpdate,
)
from api.v1.users import USER_CONSENT, DEFAULT_CONSENT_TYPE

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/users", tags=["User Account Operations"])


def client_ip(request: Request) -> Optional[str]:
    """
    Best-effort client IP for consent audit records.

    X-Forwarded-For is read only when the socket peer is one of our own
    proxies, and from the right: the first entry is whatever the client
    wrote, which made the audit trail forgeable (GW-9). See clientip.py.
    Returns None only if no address is available (e.g. some test clients).
    """
    from clientip import client_ip as _resolve_client_ip

    return _resolve_client_ip(request)


# ========== Account Erasure ==========


@router.delete(
    "/me",
    dependencies=[Depends(auth())],
    summary="Delete the authenticated account and all of its data",
    description=(
        "Irreversible. Deletes the caller's household and every member in it, "
        "their profiles, meal plans, favorites, adapted recipes and saved "
        "items (all by database cascade), their FoodChat conversations, and "
        "finally the account itself.\n\n"
        "FoodScholar's questions, feedback and chat sessions are erased too. "
        "Two things survive, and the privacy notice says so: the append-only "
        "consent ledger, which is the record that a lawful basis existed for "
        "the processing that already happened and which no longer resolves to "
        "a person once the account is gone; and Langfuse traces of model "
        "requests, which live in a separate system this flow does not reach.\n\n"
        "Household members other than the owner are deleted with the "
        "household — a household cannot outlive the account that owns it."
    ),
)
@render()
async def api_delete_my_account(request: Request):
    """
    Erase the calling user: their data first, their account last.

    Reports what actually happened rather than assuming success — a household
    that refuses to delete must not be reported to the user as erased.
    """
    from erasure import purge_user

    user_id = kutils.current_user(request)["sub"]
    summary = await purge_user(user_id)

    if not summary["account_deleted"]:
        logger.error("Account erasure incomplete for %s: %s", user_id, summary)
        raise InternalError(
            detail=(
                "We could not finish deleting your account. Nothing has been "
                "left in an unusable state — please try again, or contact us "
                "so we can complete it manually."
            )
        )

    logger.info("Account erased on user request: %s", summary)
    return {
        "erased": True,
        "households_deleted": summary["households_deleted"],
        "members_deleted": summary["members_deleted"],
        "chat_sessions_deleted": summary["chat_sessions_deleted"],
        "retained": ["consent_ledger", "model_request_traces"],
    }


# ========== User Consent Endpoints ==========


@router.get(
    "/me/consent",
    dependencies=[Depends(auth())],
    summary="Get the current user's consent status",
    description=(
        "Return the latest recorded consent for the authenticated user and "
        "the given consent type. granted=false with null version/granted_at "
        "means the user has never accepted it. Consent covers cookies and "
        "the processing of personal information solely for the provision of "
        "the service. Available to any authenticated user, including guests."
    ),
)
@render()
async def api_get_my_consent(
    request: Request,
    consent_type: str = Query(
        DEFAULT_CONSENT_TYPE,
        min_length=1,
        max_length=64,
        description="Kind of consent to check",
    ),
):
    """
    Get the authenticated user's latest consent for a consent type.

    The consent covers processing of personal information solely for the
    provision of the service. The user id is taken from the token's `sub`
    claim (Keycloak user, not household member).
    """
    user_id = kutils.current_user(request)["sub"]

    consent = await USER_CONSENT.get_latest_consent(user_id, consent_type)
    if consent is None:
        return UserConsentStatus(
            granted=False,
            consent_type=consent_type,
            version=None,
            granted_at=None,
        )

    return UserConsentStatus(
        granted=True,
        consent_type=consent["consent_type"],
        version=consent["version"],
        granted_at=consent["granted_at"],
    )


@router.post(
    "/me/consent",
    dependencies=[Depends(auth())],
    summary="Record the current user's consent acceptance",
    description=(
        "Record that the authenticated user accepted the consent bar "
        "(cookies + processing of personal information solely for service "
        "provision). Appends a new row with timestamp and client IP; the "
        "ledger is append-only for auditability. Available to any "
        "authenticated user, including guests."
    ),
)
@render()
async def api_record_my_consent(
    request: Request,
    consent_data: UserConsentCreate,
):
    """
    Record a consent acceptance for the authenticated user.

    The consent covers processing of personal information solely for the
    provision of the service. The user id is ALWAYS taken from the token's
    `sub` claim — never from the request body — and the client IP is
    captured for the audit trail.
    """
    user_id = kutils.current_user(request)["sub"]

    consent = await USER_CONSENT.record_consent(
        user_id=user_id,
        version=consent_data.version,
        consent_type=consent_data.consent_type,
        ip_address=client_ip(request),
    )

    return UserConsentRecord(**consent)


@router.post(
    "/me/claim",
    dependencies=[
        Depends(auth()),
        # Each claim writes an identity into Keycloak and asks it to send a
        # mail: throttled per client address (GW-15), and per account below.
        Depends(ip_rate_limit("guest_claim", limit=5, window_seconds=3600)),
    ],
    summary="Turn the current guest account into a permanent one",
    description=(
        "Keep a guest session as a real account. Nothing is copied or moved: "
        "a guest is already a Keycloak user, so the same account gains an "
        "email and a password and stops expiring, and every meal plan, chat "
        "and household setting stays exactly where it is. The email is left "
        "unverified and Keycloak is asked to send its verification mail; "
        "the account cannot sign in again until the address is verified. "
        "The household keeps its guest placeholder names until the person "
        "signs in again: it is flagged `metadata.onboarding = \"pending\"` so "
        "the console runs the setup wizard once (`household_setup_pending` in "
        "the response says whether the flag was written). "
        "Refuses if the email already belongs to an account — merging two "
        "households is not something this can do safely."
    ),
)
@render()
async def api_claim_guest_account(request: Request, body: GuestClaim):
    """Upgrade the caller's own guest account. The user id comes from the
    token's `sub`, never from the body — this must never be able to claim
    somebody else's session."""
    from budget import incr_counter
    from exceptions import RateLimitError
    from guests import claim_guest

    user_id = kutils.current_user(request)["sub"]
    if await incr_counter(f"ratelimit:guest_claim_user:{user_id}", 3600) > 5:
        raise RateLimitError(
            detail="Too many attempts to keep this account. Please try again later.",
            retry_after=3600,
        )
    return await claim_guest(
        user_id,
        email=body.email,
        password=body.password,
        first_name=body.first_name,
        last_name=body.last_name,
    )


@router.get(
    "/me/analytics-consent",
    dependencies=[Depends(auth())],
    summary="Whether this user's activity may be recorded under their name",
)
@render()
async def api_get_my_analytics_consent(request: Request):
    """Resolve the analytics consent question to a single yes or no.

    The ledger is append-only and has no notion of revocation, so withdrawal is
    recorded as its own row kind and the later of the two answers wins. The UI
    should not have to know that: it gets one boolean.
    """
    from analytics import CONSENT_GRANT, CONSENT_OPT_OUT, consent_mode

    user_id = kutils.current_user(request)["sub"]
    granted = await USER_CONSENT.get_latest_consent(user_id, CONSENT_GRANT)
    declined = await USER_CONSENT.get_latest_consent(user_id, CONSENT_OPT_OUT)

    granted_at = granted["granted_at"] if granted else None
    declined_at = declined["granted_at"] if declined else None

    if declined_at and (not granted_at or declined_at >= granted_at):
        enabled, decided_at = False, declined_at
    elif granted_at:
        enabled, decided_at = True, granted_at
    else:
        # Never asked. What silence means is a deployment decision.
        enabled, decided_at = consent_mode() == "opt_out", None

    return AnalyticsConsentStatus(
        enabled=enabled,
        decided=bool(granted_at or declined_at),
        decided_at=decided_at,
        mode=consent_mode(),
    )


@router.put(
    "/me/analytics-consent",
    dependencies=[Depends(auth())],
    summary="Allow or withdraw recording of this user's activity",
)
@render()
async def api_set_my_analytics_consent(
    request: Request, body: AnalyticsConsentUpdate
):
    """Record the user's answer, and make it take effect immediately.

    Both answers append to the same append-only ledger, so the audit trail
    shows what was agreed and when, including a later change of mind. The
    recorder caches consent decisions, so the cache entry is dropped here
    rather than left to expire — a user who has just withdrawn consent should
    not see their next few minutes recorded anyway.
    """
    from analytics import CONSENT, CONSENT_GRANT, CONSENT_OPT_OUT, consent_mode

    user_id = kutils.current_user(request)["sub"]
    consent_type = CONSENT_GRANT if body.enabled else CONSENT_OPT_OUT
    consent = await USER_CONSENT.record_consent(
        user_id=user_id,
        version=body.version,
        consent_type=consent_type,
        ip_address=client_ip(request),
    )
    CONSENT.invalidate(user_id)
    if not body.enabled:
        await _withdraw_analytics(user_id)

    return AnalyticsConsentStatus(
        enabled=body.enabled,
        decided=True,
        decided_at=consent["granted_at"],
        mode=consent_mode(),
    )


@router.get(
    "/me/consents",
    dependencies=[Depends(auth())],
    summary="Everything this user has agreed to, in one answer",
)
@render()
async def api_get_my_consents(request: Request):
    """The terms, whether they are the current ones, and each purpose.

    One consent covers running the service, naming the person on their
    activity, and using their conversations — with identifying details
    removed — to test WiseFood. The last two can each be withdrawn on their
    own, so the answer lists them separately.
    """
    import consents
    from analytics import consent_mode

    user_id = kutils.current_user(request)["sub"]
    result = await consents.status(user_id, analytics_silence=consent_mode() == "opt_out")
    result["purposes"]["analytics"]["mode"] = consent_mode()
    # A guest is never asked about research and can never give it: their data
    # is promised to expire.
    result["purposes"]["research"]["available"] = not _is_guest_request(request)
    return result


@router.post(
    "/me/consents",
    dependencies=[Depends(auth())],
    summary="Accept the terms, and with them every purpose they name",
)
@render()
async def api_accept_my_consents(request: Request, body: ConsentAcceptance):
    """The terms, plus whichever optional purposes the person ticked.

    One transaction, one row per item in the ledger. Analytics and research are
    not conditions of the service, so they are recorded only when named in
    `purposes` — accepting the terms alone (which is all an older client
    sends) records the terms alone. A guest cannot give research consent.
    """
    import consents
    from analytics import CONSENT, consent_mode

    user_id = kutils.current_user(request)["sub"]
    purposes = [
        p for p in dict.fromkeys(body.purposes)
        if p in consents.PURPOSES and (p != "research" or not _is_guest_request(request))
    ]
    await consents.accept_all(
        user_id, body.version, ip_address=client_ip(request), purposes=purposes
    )
    CONSENT.invalidate(user_id)
    result = await consents.status(user_id, analytics_silence=consent_mode() == "opt_out")
    result["purposes"]["analytics"]["mode"] = consent_mode()
    result["purposes"]["research"]["available"] = not _is_guest_request(request)
    return result


@router.put(
    "/me/consents/{purpose}",
    dependencies=[Depends(auth())],
    summary="Withdraw, or give again, one purpose",
)
@render()
async def api_set_my_consent_purpose(
    request: Request, purpose: str, body: ConsentPurposeUpdate
):
    """The profile switches. Takes effect on the next recorded action."""
    import consents
    from analytics import CONSENT, consent_mode

    if purpose not in consents.PURPOSES:
        raise DataError(detail=f"Unknown purpose '{purpose}'")
    if purpose == "research" and body.enabled and _is_guest_request(request):
        raise DataError(
            detail="A guest session cannot be used for research: it is deleted when it expires."
        )
    user_id = kutils.current_user(request)["sub"]
    grant, withdraw = consents.PURPOSES[purpose]
    await USER_CONSENT.record_consent(
        user_id=user_id,
        version=body.version,
        consent_type=grant if body.enabled else withdraw,
        ip_address=client_ip(request),
    )
    if purpose == "analytics":
        CONSENT.invalidate(user_id)
        if not body.enabled:
            await _withdraw_analytics(user_id)
    result = await consents.status(user_id, analytics_silence=consent_mode() == "opt_out")
    result["purposes"]["analytics"]["mode"] = consent_mode()
    result["purposes"]["research"]["available"] = not _is_guest_request(request)
    return result


async def _withdraw_analytics(user_id: str) -> None:
    """Make what was recorded under this person's consent unattributable.

    Consent was the only basis for keeping their activity linked to them, so
    withdrawing it does what erasure does to their activity rows: identity,
    session references, request ids, the address and the text they typed go.
    New activity is already recorded without them (the consent cache was just
    dropped). Never fails the request: the answer is recorded either way, and a
    failure here is logged for an operator to re-run.
    """
    try:
        from erasure import anonymise_analytics

        await anonymise_analytics(user_id)
    except Exception:
        logger.warning("Analytics withdrawal for %s not fully applied", user_id, exc_info=True)


def _is_guest_request(request: Request) -> bool:
    """Whether the caller is a guest, from the token the gateway verified."""
    import context

    return context.is_guest()


@router.get(
    "/me/notification-preferences",
    dependencies=[Depends(auth())],
    summary="Whether this user wants reminder emails",
)
@render()
async def api_get_my_notification_preferences(request: Request):
    """The switch on the profile page.

    Never fails the profile page: a guest, or a deployment that has not applied
    the notifications schema, gets the default with ``applies`` false, and the
    page hides the switch rather than showing one that cannot be saved.
    """
    from notifications import preferences

    user_id = kutils.current_user(request)["sub"]
    if kutils.is_guest(request):
        return NotificationPreferences(applies=False)
    try:
        current = await preferences.get(user_id)
    except Exception:
        logger.debug("notifications.preferences_unavailable", exc_info=True)
        return NotificationPreferences(applies=False)
    return NotificationPreferences(**current)


@router.put(
    "/me/notification-preferences",
    dependencies=[Depends(auth())],
    summary="Turn reminder emails on or off for this user",
)
@render()
async def api_set_my_notification_preferences(
    request: Request, body: NotificationPreferencesUpdate
):
    """Takes effect for the next cycle; nothing already sent can be recalled."""
    from exceptions import NotAllowedError, ServiceUnavailableError
    from notifications import preferences

    user_id = kutils.current_user(request)["sub"]
    if kutils.is_guest(request):
        raise NotAllowedError(detail="Guest accounts do not receive reminder emails.")
    try:
        current = await preferences.set_inactivity_reminders(
            user_id, body.inactivity_reminders, via="profile"
        )
    except Exception as exc:
        logger.warning("notifications.preferences_write_failed", exc_info=True)
        raise ServiceUnavailableError(
            detail="Email preferences cannot be saved on this deployment yet."
        ) from exc
    return NotificationPreferences(**current)
