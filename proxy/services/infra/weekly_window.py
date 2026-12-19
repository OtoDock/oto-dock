"""A job that runs once a week in a quiet window: the community tools'
update and the community apps' update. Each keeps its last run under a
platform setting of its own; the window is the platform's Sunday night.
A job that never ran keeps, under a mark of its own, when the platform
first asked about it, so a missed first window is caught up as any other."""

from __future__ import annotations

import logging
import zoneinfo
from datetime import datetime, timezone

import config
from storage import database as task_store

logger = logging.getLogger(__name__)

WEEKLY_INTERVAL_S = 7 * 86400
CATCHUP_AFTER_S = 8 * 86400        # a missed window runs at the next tick
RUN_WINDOW_WEEKDAY = 6             # Sunday (Mon=0 .. Sun=6)
RUN_WINDOW_START_HOUR = 3          # 03:00 local
RUN_WINDOW_END_HOUR = 5            # ..04:59 local (exclusive)
FIRST_SEEN_SUFFIX = "_first_seen"  # the mark beside a last-run key, never read as a run


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def last_run_at(key: str) -> datetime | None:
    raw = task_store.get_platform_setting(key)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def set_last_run(key: str, dt: datetime) -> None:
    try:
        task_store.set_platform_setting(key, dt.isoformat())
    except Exception:
        logger.exception("weekly job %s: failed to persist its last run", key)


def in_window(now: datetime) -> bool:
    """True if ``now`` (in the platform timezone) is inside the weekly window."""
    try:
        local = now.astimezone(zoneinfo.ZoneInfo(config.get_platform_timezone()))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        local = now
    return local.weekday() == RUN_WINDOW_WEEKDAY and RUN_WINDOW_START_HOUR <= local.hour < RUN_WINDOW_END_HOUR


def _first_seen(key: str, now: datetime) -> datetime:
    """When the platform first asked about a job that never ran; the first
    question records it."""
    mark = key + FIRST_SEEN_SUFFIX
    seen = last_run_at(mark)
    if seen is None:
        set_last_run(mark, now)
        return now
    return seen


def is_due(key: str, now: datetime) -> tuple[bool, bool]:
    """``(due, overdue)``: a week has passed since the job's last run, and long
    enough that it runs outside the window. A job that never ran is due, and
    late once ``CATCHUP_AFTER_S`` has passed since the platform first asked
    about it: its first run waits for the window, so nothing moves in the
    first minutes after an install or an upgrade, and a missed first window
    is caught up as any other."""
    last = last_run_at(key)
    if last is None:
        return True, (now - _first_seen(key, now)).total_seconds() >= CATCHUP_AFTER_S
    elapsed = (now - last).total_seconds()
    return elapsed >= WEEKLY_INTERVAL_S, elapsed >= CATCHUP_AFTER_S
