"""The admins told about the disk that holds the agents' files: once when its
free space falls under the notice line, once when new work stops, once when it
cannot be read, and again only after it was back over the line. What was told
is kept in a platform setting, read once per process, so a restart does not
tell it again. The reading is ``storage/files/disk_floor``'s, taken by the
health loop.
"""

from __future__ import annotations

import asyncio
import logging

from storage import database as task_store
from storage.files import disk_floor

logger = logging.getLogger("otodock")

#: The level last told ("low", "full", "unknown"; "" when nothing is told).
TOLD = "disk_watch_told"
_GIB = 1024 ** 3

_told: str | None = None

NOTICES = {
    "low": ("The server's disk is almost full",
            "{free} GB of {total} GB is free on the disk that holds the agents' files, {where}. New chats, "
            "tasks and meetings stop when less than {floor} GB is free. Free some space on the server."),
    "full": ("New work has stopped: the server's disk is full",
             "{free} GB is free on the disk that holds the agents' files, {where}. New chats, tasks and "
             "meetings start again when more than {floor} GB is free."),
    # The "low" notice where new work never stops (``OTODOCK_MIN_FREE_DISK_MB=0``).
    "low-open": ("The server's disk is almost full",
                 "{free} GB of {total} GB is free on the disk that holds the agents' files, {where}. "
                 "Free some space on the server."),
    "unknown": ("The server's disk is not watched",
                "OtoDock cannot read the free space of the disk that holds the agents' files. So it cannot "
                "warn you before the disk is full. {reason}"),
}


def level(reading: disk_floor.Reading) -> str:
    """"unknown", "full", "low" or "" (enough room) for one reading."""
    if reading.unknown:
        return "unknown"
    floor = disk_floor.new_work_floor_bytes()
    if floor and reading.free < floor:
        return "full"
    if reading.free < disk_floor.notice_floor_bytes(reading.total):
        return "low"
    return ""


def _gb(n: int) -> str:
    return f"{n / _GIB:.1f}".rstrip("0").rstrip(".")


async def after_reading(reading: disk_floor.Reading) -> str | None:
    """Tell the admins what changed since the level last told; the level told,
    or None when nothing was. Back over the line, the level told is cleared."""
    global _told
    now = level(reading)
    if _told is None:
        _told = await asyncio.to_thread(task_store.get_platform_setting, TOLD) or ""
    told = _told
    if now == told:
        return None
    # What this process told is kept in memory before it is written, so a
    # write that fails never tells the same crossing again at the next round.
    if not now or (now == "low" and told == "full"):
        # Back over the line, or from "full" to "low": the disk is getting
        # better, which tells nothing.
        _told = now
        await asyncio.to_thread(task_store.set_platform_setting, TOLD, now)
        return None
    floor = disk_floor.new_work_floor_bytes()
    title, body = NOTICES["low-open" if now == "low" and not floor else now]
    words = body.format(free=_gb(reading.free), total=_gb(reading.total), where=reading.where,
                        floor=_gb(floor), reason=reading.unknown)
    from services.notifications import notification_manager
    await notification_manager.fire_notification(
        title=title, body=words, severity="warning", scope="admin", source="platform",
        source_id=f"disk/{now}")
    _told = now
    await asyncio.to_thread(task_store.set_platform_setting, TOLD, now)
    logger.warning("The disk of the agents' files: %s, %s GB free of %s GB", now, _gb(reading.free),
                   _gb(reading.total))
    return now


def reset_for_tests() -> None:
    global _told
    _told = None
