"""A connection pool that belongs to analytics alone.

The recorder writes from background tasks. Left on the pool the rest of the
gateway shares, those writes compete for connections with the requests they are
describing — and they compete hardest exactly when traffic is heaviest, which
is when a user can least afford to wait behind a batch of page views. At four
concurrent writers plus the correlator that is a sixth of the shared pool's
capacity, held by work nobody is waiting for.

So analytics gets its own, and it is deliberately small and hard-capped:
``max_overflow=0`` means it cannot grow under load. When every analytics
connection is busy the recorder waits, its bounded queue absorbs the delay, and
if the delay outlasts the queue it drops events and says so in its counters.
Every one of those outcomes is preferable to a person waiting for a page.

Console reports have a pool of their own too (`report_session_factory`): small,
with a statement timeout on every connection. A report over a year of activity
is somebody's request, but it is not one that may hold connections and CPU the
sign-in page and the meal planner are waiting for, and nothing used to cancel a
slow one.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

_engine: Optional[Any] = None
_session_factory: Optional[Any] = None
_report_engine: Optional[Any] = None
_report_factory: Optional[Any] = None


def report_timeout_ms() -> int:
    """How long one report statement may run before Postgres cancels it."""
    import os

    try:
        value = int(os.getenv("ANALYTICS_REPORT_TIMEOUT_MS", "") or 15_000)
    except ValueError:
        value = 15_000
    return max(1_000, min(value, 300_000))


def report_session_factory():
    """The console reports' session factory, built on first use.

    Three connections and three more under load, then callers wait: a burst of
    console traffic queues behind itself instead of in front of everybody
    else. Every connection carries `statement_timeout`, so a report that would
    run for minutes is cancelled and answered with an error.
    """
    global _report_engine, _report_factory
    if _report_factory is not None:
        return _report_factory

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from backend.postgres import PostgresConnectionSingleton

    try:
        url = PostgresConnectionSingleton._get_database_url(async_driver=True)
        _report_engine = create_async_engine(
            url,
            pool_size=3,
            max_overflow=3,
            pool_timeout=20,
            pool_pre_ping=True,
            pool_recycle=1800,
            connect_args={
                "server_settings": {
                    "statement_timeout": str(report_timeout_ms()),
                    "application_name": "wisefood-analytics-reports",
                }
            },
        )
        _report_factory = async_sessionmaker(_report_engine, expire_on_commit=False)
        logger.info("analytics.report_pool_ready timeout_ms=%d", report_timeout_ms())
    except Exception:
        logger.warning("analytics.report_pool_unavailable_using_shared", exc_info=True)
        from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY

        _report_factory = POSTGRES_ASYNC_SESSION_FACTORY()
    return _report_factory


def session_factory():
    """The analytics session factory, built on first use.

    Lazy because the engine binds to the running event loop, and because a
    deployment with analytics switched off should never open these connections
    at all.
    """
    global _engine, _session_factory
    if _session_factory is not None:
        return _session_factory

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from analytics.recorder import _WRITER_CONCURRENCY
    from backend.postgres import PostgresConnectionSingleton

    try:
        url = PostgresConnectionSingleton._get_database_url(async_driver=True)
        _engine = create_async_engine(
            url,
            # One per writer, plus one for the correlator, and no overflow:
            # this pool exists to have a ceiling.
            pool_size=_WRITER_CONCURRENCY + 1,
            max_overflow=0,
            pool_pre_ping=True,
            # A recycled connection costs a background task nothing and avoids
            # the stale-connection errors that a long-idle pool collects
            # overnight, when analytics is the only thing still writing.
            pool_recycle=1800,
        )
        _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
        logger.info(
            "analytics.pool_ready size=%d", _WRITER_CONCURRENCY + 1
        )
    except Exception:
        # A pool that cannot be built is not a reason to fail: fall back to the
        # shared one, which is how this worked before, and log it loudly enough
        # that somebody notices analytics is now competing for connections.
        logger.warning("analytics.pool_unavailable_using_shared", exc_info=True)
        from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY

        _session_factory = POSTGRES_ASYNC_SESSION_FACTORY()
    return _session_factory


async def close() -> None:
    """Release the analytics connections. Called on shutdown."""
    global _engine, _session_factory, _report_engine, _report_factory
    engines = (_engine, _report_engine)
    _engine = None
    _session_factory = None
    _report_engine = None
    _report_factory = None
    for engine in engines:
        if engine is None:
            continue
        try:
            await engine.dispose()
        except Exception:
            logger.debug("analytics.pool_dispose_failed", exc_info=True)
