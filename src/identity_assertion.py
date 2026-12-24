"""Signed identity for RecipeWrangler and FoodScholar (GW-7).

Both services authenticate nobody: they believe the `X-User-*` headers (and
the `user_id` / `member_id` in bodies) this gateway sends. That trust rested
only on network reachability, on a shared cluster with no NetworkPolicy: any
pod that could reach them could claim to be an admin.

FoodChat already verifies an HMAC assertion the gateway signs
(`X-WiseFood-Member`). This is the same idea for the other two, binding
everything in one signature, so a sniffed admin assertion cannot be paired
with another subject or member:

    X-WiseFood-Identity: v1.<payload_b64>.<sig_hex>

    payload = base64url, no padding, of compact sorted JSON:
      {"aud": "recipewrangler"|"foodscholar", "exp": now + 300,
       "member": <member id the gateway authorized for this request, or null>,
       "roles": [<lowercased, sorted, de-duplicated roles, as auth computes them>],
       "sub": <token sub>}
    sig = hex HMAC-SHA256(secret, "v1." + payload_b64)

Secrets: RECIPEWRANGLER_ASSERTION_SECRET, FOODSCHOLAR_ASSERTION_SECRET. The
header is sent only when the service's secret is configured and the request
carries a verified user token, so nothing changes until the secrets exist;
anonymous and service-originated calls carry none. The X-User-* headers keep
going out alongside; a service that verifies uses the assertion instead.

`member` comes from `context.get_member_id()`, which the routers set only
after the ownership check has passed (`verify_member_access`).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, Mapping, Optional

HEADER = "X-WiseFood-Identity"
#: The FoodScholar assertion riding on a FoodChat call. FoodChat calls
#: FoodScholar for nutrition turns on the member's behalf and forwards this
#: verbatim, so FoodScholar can verify who it is answering.
FOODSCHOLAR_VIA_FOODCHAT_HEADER = "X-WiseFood-Identity-FoodScholar"
VERSION = "v1"
TTL_SECONDS = 300

#: Header names that carry identity downstream. Only this service sets them,
#: from the verified token; any such name arriving from elsewhere in an
#: outgoing header dict is dropped (RW-2).
IDENTITY_HEADER_NAMES = frozenset(
    {
        "x-user-sub",
        "x-user-id",
        "x-user-name",
        "x-user-roles",
        "x-user-email",
        "x-wisefood-identity",
        "x-wisefood-identity-foodscholar",
        "x-wisefood-member",
        "x-wisefood-roles",
    }
)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def sign(secret: str, message: str) -> str:
    """Hex HMAC-SHA256, the primitive FoodChat's member assertion also uses."""
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def build(
    audience: str,
    *,
    sub: str,
    roles,
    member: Optional[str],
    secret: str,
    now: Optional[float] = None,
) -> str:
    claims = {
        "aud": audience,
        "exp": int(now if now is not None else time.time()) + TTL_SECONDS,
        "member": member or None,
        "roles": sorted({str(r).strip().lower() for r in (roles or []) if r}),
        "sub": sub,
    }
    payload_b64 = _b64(
        json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signed = f"{VERSION}.{payload_b64}"
    return f"{signed}.{sign(secret, signed)}"


def _secret(env_name: str) -> Optional[str]:
    value = (os.getenv(env_name) or "").strip()
    return value or None


def header_for(audience: str, secret_env: str) -> Dict[str, str]:
    """The assertion header for the in-flight request, or {}."""
    secret = _secret(secret_env)
    if not secret:
        return {}
    from backend.recipewrangler import CURRENT_TOKEN_PAYLOAD

    payload = CURRENT_TOKEN_PAYLOAD.get()
    if not isinstance(payload, dict):
        return {}
    sub = str(payload.get("sub") or "").strip()
    if not sub:
        return {}
    import context
    from auth import _extract_roles

    return {
        HEADER: build(
            audience,
            sub=sub,
            roles=_extract_roles(payload),
            member=context.get_member_id(),
            secret=secret,
        )
    }


def header_for_subject(
    audience: str,
    secret_env: str,
    *,
    sub: str,
    roles=(),
    member: Optional[str] = None,
) -> Dict[str, str]:
    """An assertion for a named subject, with no token in flight.

    Only for the gateway's own work on that subject's behalf, such as erasing
    an account from the background guest reaper. {} without the secret.
    """
    secret = _secret(secret_env)
    if not secret or not sub:
        return {}
    return {HEADER: build(audience, sub=sub, roles=roles, member=member, secret=secret)}


def without_identity(headers: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """A copy of `headers` with every identity-bearing name removed."""
    return {
        name: value
        for name, value in (headers or {}).items()
        if str(name).lower() not in IDENTITY_HEADER_NAMES
    }
