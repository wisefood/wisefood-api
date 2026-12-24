"""Who is calling, resolved once per token and remembered briefly.

Two things used to go wrong here (GW-3):

* every distinct `Authorization: Bearer <anything>` was sent to Keycloak's
  introspection endpoint, so random strings from an anonymous client turned
  into Keycloak load and tied up the threadpool that login and image previews
  share;
* routes introspected again themselves, synchronously, inside `async`
  handlers: one slow Keycloak answer froze the single event loop and with it
  every request in flight.

Now a token is checked locally first (`plausible`): it must be a well-formed
JWT that is not long expired, and, once the realm's signing keys are known, it
must carry a valid signature from one of them. Only then is it introspected,
off the event loop, and the answer is cached here: in a bounded LRU keyed by
the token's SHA-256, for at most a minute and never past the token's own
expiry. The request-context middleware does the resolving; routes read the
result from the request (`kutils.current_user` and friends) without any
network call.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

#: Resolution outcomes, as stored on the request.
OK = "ok"
INACTIVE = "inactive"        # Keycloak says the token is not (or no longer) valid
UNAVAILABLE = "unavailable"  # Keycloak could not be asked
REJECTED = "rejected"        # never sent to Keycloak: not a plausible token

#: The longest any answer is remembered, whatever a caller asks for.
MAX_TTL_SECONDS = 60.0

_ALLOWED_ALGS = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384"}
#: Seconds of clock skew tolerated on `exp` before a token is called expired.
_EXP_LEEWAY = 30


def digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TTLCache:
    """A small thread-safe LRU with a per-entry TTL.

    Evicts the least recently used entry when full, never the whole cache:
    clearing everything on overflow (as the middleware used to) let a flood
    of junk tokens push every signed-in user back to Keycloak at once.
    """

    def __init__(self, max_entries: int = 4096):
        self.max_entries = max_entries
        self._data: "OrderedDict[str, Tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Tuple[bool, Any]:
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return False, None
            expires, value = hit
            if expires <= now:
                self._data.pop(key, None)
                return False, None
            self._data.move_to_end(key)
            return True, value

    def put(self, key: str, value: Any, ttl: float) -> None:
        ttl = min(float(ttl), MAX_TTL_SECONDS)
        if ttl <= 0:
            return
        with self._lock:
            self._data[key] = (time.monotonic() + ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


#: token digest -> (status, payload or None)
INTROSPECTION = TTLCache(max_entries=4096)


def ttl_for(payload: Optional[Dict[str, Any]], default: float) -> float:
    """How long a successful introspection may be reused: the configured TTL,
    capped at a minute and at the token's own remaining lifetime."""
    ttl = min(float(default), MAX_TTL_SECONDS)
    exp = (payload or {}).get("exp")
    if isinstance(exp, (int, float)):
        ttl = min(ttl, float(exp) - time.time())
    return ttl


# ------------------------------------------------------------- precheck --

def _b64json(segment: str) -> Optional[Dict[str, Any]]:
    try:
        raw = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
        value = json.loads(raw)
    except Exception:
        return None
    return value if isinstance(value, dict) else None


def unverified_parts(token: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """(header, claims) of a JWT-shaped string, or (None, None)."""
    if not token or len(token) > 16384:
        return None, None
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return None, None
    header = _b64json(parts[0])
    claims = _b64json(parts[1])
    if header is None or claims is None:
        return None, None
    return header, claims


class _KeyState:
    """When the realm's keys were last forced to refresh, or failed to load."""

    last_forced = 0.0
    failed_until = 0.0


_FORCE_INTERVAL = 60.0
_FAILURE_BACKOFF = 30.0


async def _signing_key(kid: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """(known, jwk). `known` is False when the keys cannot be loaded at all,
    in which case the caller falls back to the structural check alone."""
    try:
        import auth
    except Exception:
        return False, None
    get_jwks = getattr(auth, "_get_jwks", None)
    if get_jwks is None:
        return False, None
    now = time.monotonic()
    if now < _KeyState.failed_until:
        return False, None

    def find(jwks):
        for key in (jwks or {}).get("keys", []) or []:
            if key.get("kid") == kid:
                return key
        return None

    try:
        key = find(await get_jwks())
        # An unknown kid may be a key rotation. Look again, but at most once a
        # minute, so a stream of made-up kids cannot become a stream of JWKS
        # fetches.
        if key is None and now - _KeyState.last_forced > _FORCE_INTERVAL:
            _KeyState.last_forced = now
            key = find(await get_jwks(force=True))
    except Exception:
        logger.warning("auth.jwks_unavailable", exc_info=True)
        _KeyState.failed_until = now + _FAILURE_BACKOFF
        return False, None
    return True, key


async def plausible(token: str) -> bool:
    """Whether a bearer string is worth asking Keycloak about.

    Never raises. False for anything that is not a JWT, uses an algorithm the
    realm does not, expired more than half a minute ago, or (once the keys are
    known) is not signed by one of the realm's keys.
    """
    header, claims = unverified_parts(token)
    if header is None:
        return False
    alg = header.get("alg")
    kid = header.get("kid")
    if alg not in _ALLOWED_ALGS or not isinstance(kid, str) or not kid:
        return False
    exp = claims.get("exp")
    if exp is not None:
        if not isinstance(exp, (int, float)) or exp < time.time() - _EXP_LEEWAY:
            return False
    return await verify_signature(token, header)


async def verify_signature(token: str, header: Dict[str, Any]) -> bool:
    known, key = await _signing_key(header["kid"])
    if not known:
        # The keys cannot be read right now. Keycloak is then most likely
        # unreachable for introspection too, and that path has its own
        # short failure cache.
        return True
    if key is None:
        return False
    try:
        from jose import jwt

        jwt.decode(
            token,
            key,
            algorithms=[header["alg"]],
            options={
                "verify_aud": False,
                "verify_iss": False,
                "verify_exp": False,
                "verify_at_hash": False,
            },
        )
        return True
    except Exception:
        return False
