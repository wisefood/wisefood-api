"""The trail of privileged reads and changes: who looked at what, and when.

Every expert or admin read that names people — a session, a conversation, the
user list, an export — used to be recorded as an ordinary activity event. That
made the record of *who looked* subject to the same switches as the record of
*what users did*:

* the reader's own analytics consent: an expert who turned "Help improve
  WiseFood" off had their name stripped from every later read, and the
  expert-activity report attributed those reads to nobody;
* the master pause, the per-app switch (`apps.console`) and the capture flags,
  which an admin can flip — and the change that turned `apps.console` off was
  itself dropped, because the switch was applied before it was recorded;
* the recorder's best-effort queue, which drops rows when it is full;
* the 365-day activity retention.

So privileged acts are written here instead: one append-only table, written on
the request (not queued), never consent-stripped, outside every capture switch,
kept for two years. The DDL refuses UPDATE, and refuses DELETE of anything
younger than a year, so the application itself cannot rewrite it.

Two ways in:

* `record()` — awaited, for the reads that matter most (a conversation's words,
  an export). With `required=True` a failed write refuses the read: a
  transcript nobody can account for is not served.
* `record_soon()` — scheduled on the loop, for every other `expert.*` and
  `admin.*` event the gateway emits through `RECORDER.record_event`. Not queued
  behind analytics and not subject to its switches, but a database error loses
  the row (counted in `STATS`).

The only switch is `audit.privileged_access`, which an admin alone can change,
and changing it is itself written here first. Required reads ignore it.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Set

import context

logger = logging.getLogger(__name__)

#: Event types that are privileged acts.
PRIVILEGED_PREFIXES = ("expert.", "admin.")

#: The runtime switch. Admin-only, audited, and ignored by required reads.
SETTING_KEY = "audit.privileged_access"

#: Props that name what was looked at, in the order they are preferred.
_TARGET_KEYS = (
    ("session_id", "session"),
    ("conversation_id", "conversation"),
    ("plan_id", "plan"),
    ("feedback_id", "feedback"),
    ("fingerprint", "error_group"),
    ("target_id", "target"),
    ("key", "setting"),
    ("report", "report"),
)

#: Written, failed, and dropped because no event loop was running.
STATS: Dict[str, int] = {"written": 0, "failed": 0, "skipped": 0}

_pending: Set[asyncio.Task] = set()


def is_privileged(event_type: Optional[str]) -> bool:
    return bool(event_type) and str(event_type).startswith(PRIVILEGED_PREFIXES)


def _enabled() -> bool:
    try:
        from analytics.settings import SETTINGS

        return bool(SETTINGS.get(SETTING_KEY, True))
    except Exception:
        return True


def _target(props: Optional[Dict[str, Any]]):
    for key, kind in _TARGET_KEYS:
        value = (props or {}).get(key)
        if value not in (None, ""):
            return kind, str(value)[:255]
    return None, None


def _row(
    action: str,
    *,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    props: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The row for one act, with the actor taken from the request context.

    Taken when the act happens, not when the row is written: a scheduled write
    runs after the request's context is gone.
    """
    snapshot = context.snapshot()
    if target_type is None and target_id is None:
        target_type, target_id = _target(props)
    return {
        "occurred_at": datetime.now(timezone.utc),
        "actor_id": snapshot.get("user_id"),
        "actor_roles": list(snapshot.get("roles") or []) or None,
        "action": str(action)[:64],
        "target_type": (target_type or None) and str(target_type)[:32],
        "target_id": (target_id or None) and str(target_id)[:255],
        "request_id": snapshot.get("request_id"),
        "props": dict(props or {}),
    }


async def _write(row: Dict[str, Any]) -> bool:
    from sqlalchemy import insert

    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY
    from sql import PrivilegedAccess

    try:
        async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
            await db.execute(insert(PrivilegedAccess.__table__).values(**row))
            await db.commit()
        STATS["written"] += 1
        return True
    except Exception as exc:
        STATS["failed"] += 1
        logger.warning(
            "analytics.privileged_trail_write_failed action=%s: %s", row.get("action"), exc
        )
        return False


async def record(
    action: str,
    *,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    props: Optional[Dict[str, Any]] = None,
    required: bool = False,
) -> bool:
    """Write one privileged act now.

    `required` acts are written whatever the switch says, and a failed write
    raises 503 so the caller does not serve what it could not account for.
    """
    if not required and not _enabled() and action != "admin.settings_changed":
        STATS["skipped"] += 1
        return False
    row = _row(action, target_type=target_type, target_id=target_id, props=props)
    ok = await _write(row)
    if not ok and required:
        from exceptions import ServiceUnavailableError

        raise ServiceUnavailableError(
            detail=(
                "This read could not be written to the access trail, so it was not "
                "served. Try again in a moment."
            ),
            retry_after=5,
        )
    return ok


async def record_many(
    action: str,
    targets,
    *,
    target_type: str,
    props: Optional[Dict[str, Any]] = None,
    required: bool = False,
) -> bool:
    """One row per target, in one statement: an export's conversations."""
    rows = [
        _row(action, target_type=target_type, target_id=str(target), props=props)
        for target in targets
    ]
    if not rows:
        return True
    from sqlalchemy import insert

    from backend.postgres import POSTGRES_ASYNC_SESSION_FACTORY
    from sql import PrivilegedAccess

    try:
        async with POSTGRES_ASYNC_SESSION_FACTORY()() as db:
            await db.execute(insert(PrivilegedAccess.__table__), rows)
            await db.commit()
        STATS["written"] += len(rows)
        return True
    except Exception as exc:
        STATS["failed"] += len(rows)
        logger.warning("analytics.privileged_trail_write_failed action=%s: %s", action, exc)
        if required:
            from exceptions import ServiceUnavailableError

            raise ServiceUnavailableError(
                detail=(
                    "This export could not be written to the access trail, so it was "
                    "not served. Try again in a moment."
                ),
                retry_after=5,
            )
        return False


def record_soon(
    action: str,
    *,
    props: Optional[Dict[str, Any]] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
) -> None:
    """Schedule one privileged act. Never raises, never blocks."""
    try:
        if not _enabled() and action != "admin.settings_changed":
            STATS["skipped"] += 1
            return
        row = _row(action, target_type=target_type, target_id=target_id, props=props)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            STATS["skipped"] += 1
            return
        task = loop.create_task(_write(row))
        _pending.add(task)
        task.add_done_callback(_pending.discard)
    except Exception:
        STATS["failed"] += 1
        logger.debug("analytics.privileged_trail_schedule_failed", exc_info=True)


def health() -> Dict[str, Any]:
    return {**STATS, "pending": len(_pending), "enabled": _enabled()}
