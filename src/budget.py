"""Per-guest usage budgets for expensive (mostly LLM-backed) endpoints.

Guests are anonymous and free, so the costly operations they can trigger
(chat turns, QA, LLM-backed search, session creation) are capped per guest
per day. Regular authenticated users are unaffected.

Usage — add alongside the auth dependency on a route:

    @router.post("/chat", dependencies=[Depends(auth()), Depends(guest_budget("chat"))])

Counters live in Redis (``guest:budget:<sub>:<category>:<day>``) with a
24h TTL so they clean themselves up. Redis is called off the event loop, with
short socket timeouts. If it is unavailable the count falls back to an
in-process counter: still a cap (per replica rather than global), instead of
the free-for-all that failing open was for every model-backed route.

``deny_guests`` fully blocks a route for guests (expert workflows such as
guideline extraction).
"""
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Tuple

from fastapi import Depends, Request
from starlette.concurrency import run_in_threadpool

from auth import auth, _extract_roles
from backend.redis import REDIS
from exceptions import AuthorizationError, RateLimitError

logger = logging.getLogger(__name__)

_BUDGET_TTL = 24 * 3600

# Requests per guest per day, by category. Overridable via env through
# config (GUEST_BUDGET_<CATEGORY>); these are the fallbacks.
_DEFAULT_BUDGETS = {
    "chat": 30,        # conversational LLM turns (foodchat / foodscholar)
    "qa": 20,          # foodscholar Q&A
    "search": 60,      # LLM-backed recipe/literature search
    "sessions": 10,    # chat session creations
    # /simulate: deterministic recalculation, no model call, but the food search
    # runs as the member types, so it needs far more than a search budget.
    "simulate": 600,
    # Telemetry batches, not user actions: one batch carries up to 50 events,
    # so this is a ceiling on volume rather than on what a guest may do.
    "analytics": 300,
    # Image preview links: one call signs a whole result page (up to 60).
    "images": 300,
    "default": 40,
}


def _budget_limit(category: str) -> int:
    env_key = f"GUEST_BUDGET_{category.upper()}"
    raw = os.getenv(env_key)
    if raw is not None:
        try:
            return int(raw)
        except ValueError:
            logger.warning("Invalid %s=%r — using default", env_key, raw)
    return _DEFAULT_BUDGETS.get(category, _DEFAULT_BUDGETS["default"])


class _LocalCounters:
    """In-process stand-in for Redis counters while Redis is unreachable.

    Bounded: expired windows are dropped as they are passed, and if the table
    still grows past its cap the oldest windows go first.
    """

    _MAX_KEYS = 50_000

    def __init__(self):
        self._data: Dict[str, Tuple[int, float]] = {}
        self._lock = threading.Lock()

    def incr(self, key: str, ttl_seconds: int) -> int:
        now = time.monotonic()
        with self._lock:
            count, expires = self._data.get(key, (0, now + ttl_seconds))
            if expires <= now:
                count, expires = 0, now + ttl_seconds
            count += 1
            self._data[key] = (count, expires)
            if len(self._data) > self._MAX_KEYS:
                for stale in [k for k, (_, e) in self._data.items() if e <= now]:
                    self._data.pop(stale, None)
                while len(self._data) > self._MAX_KEYS:
                    self._data.pop(next(iter(self._data)))
            return count

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


LOCAL_COUNTERS = _LocalCounters()
_last_fallback_log = 0.0


async def incr_counter(key: str, ttl_seconds: int) -> int:
    """Increment a windowed counter in Redis, off the event loop.

    Falls back to the in-process counter when Redis cannot be reached, and
    says so in the log at most once a minute rather than once per request.
    """
    global _last_fallback_log
    try:
        return await run_in_threadpool(REDIS.incr_with_ttl, key, ttl_seconds)
    except Exception:
        now = time.monotonic()
        if now - _last_fallback_log > 60:
            _last_fallback_log = now
            logger.warning(
                "Rate counters unavailable (Redis?) — counting in-process", exc_info=True
            )
        return LOCAL_COUNTERS.incr(key, ttl_seconds)


def _budget_key(sub: str, category: str) -> str:
    day = time.strftime("%Y%m%d", time.gmtime())
    return f"guest:budget:{sub}:{category}:{day}"


def guest_budget(category: str) -> Callable[..., Any]:
    """Dependency enforcing a daily per-guest budget for one category."""

    async def dependency(payload: Dict[str, Any] = Depends(auth())) -> None:
        if "guest" not in _extract_roles(payload):
            return
        limit = _budget_limit(category)
        count = await incr_counter(_budget_key(payload["sub"], category), _BUDGET_TTL)
        if count > limit:
            raise RateLimitError(
                detail=(
                    f"Guest budget exceeded for '{category}' "
                    f"({limit} per day). Create a free account to continue."
                )
            )

    return dependency


async def deny_guests(payload: Dict[str, Any] = Depends(auth())) -> None:
    """Dependency blocking guests entirely from a route."""
    if "guest" in _extract_roles(payload):
        raise AuthorizationError(
            detail="This feature is not available to guest accounts."
        )


def _client_ip(request: Request) -> str:
    """The client address, trusting X-Forwarded-For only from our own
    proxies (GW-9). See clientip.py."""
    from clientip import client_ip

    return client_ip(request) or "unknown"


def ip_rate_limit(
    category: str, limit: int, window_seconds: int
) -> Callable[..., Any]:
    """Dependency throttling an (unauthenticated) route per client IP.

    Used on anonymous entry points such as guest creation, where there is
    no token yet to budget against. Counts in-process if Redis is unavailable.
    """

    async def dependency(request: Request) -> None:
        env_key = f"RATE_LIMIT_{category.upper()}"
        try:
            effective_limit = int(os.getenv(env_key, limit))
        except ValueError:
            effective_limit = limit
        key = f"ratelimit:{category}:{_client_ip(request)}"
        count = await incr_counter(key, window_seconds)
        if count > effective_limit:
            raise RateLimitError(
                detail="Too many requests — please try again later."
            )

    return dependency


def global_rate_limit(
    category: str, limit: int, window_seconds: int
) -> Callable[..., Any]:
    """Dependency capping a route for everybody together.

    For anonymous routes that draw on a shared pool: guest creation fills a
    fixed number of guest slots, so even with honest per-IP limits forty
    addresses could fill it. RATE_LIMIT_<CATEGORY> overrides the limit.
    """

    async def dependency() -> None:
        env_key = f"RATE_LIMIT_{category.upper()}"
        try:
            effective_limit = int(os.getenv(env_key, limit))
        except ValueError:
            effective_limit = limit
        window = int(time.time()) // window_seconds
        count = await incr_counter(f"ratelimit:{category}:all:{window}", window_seconds)
        if count > effective_limit:
            raise RateLimitError(
                detail="Too many requests — please try again later.",
                retry_after=window_seconds,
            )

    return dependency
