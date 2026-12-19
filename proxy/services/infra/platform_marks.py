"""When the platform was last alive, and how it stopped.

Three ``platform_settings`` keys. ``platform_alive_at`` is written every
``BEAT_S`` while the server runs and once more at its clean stop, so a boot
knows since when the platform was down (a one-time task that came due in
that window fires at boot: ``services/scheduler/scheduler.py``). A database
with no key, or with one older than ``MAX_DOWNTIME``, is a boot that takes
nothing up, and that boot says so in the store
(``storage/chat/cut_records.py``, ``CAUSE_NOT_TAKEN_UP``), since the stamp it
writes reads as caught up to the next one. ``platform_clean_stop`` is set by
the graceful shutdown and cleared at boot: without it the last process
ended with no stop of its own. ``platform_held_at`` is when a drain began to
hold new work, so what it held counts as due in the downtime.
``platform_not_taken_up_runs`` names the runs that were live at the newest
boot that did not catch up (the dump's, after a restore), and those whose
owed report it read: their ends page nobody and their reports wake nobody,
at that boot and at every later one.
``platform_restored`` is the mark ``scripts/restore.sh`` leaves (its full
restore and its ``--marks-only``): the boot reads a restore, whatever else
the database holds, and its stamp clears the mark. A database with neither an
alive mark nor a restore mark was last run by a release that kept no marks
(or never ran): its boot catches nothing up, and sets nothing aside.

Synchronous: the boot calls these directly, everything else on the DB
executor.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from storage import database as task_store

logger = logging.getLogger("otodock")

ALIVE_AT = "platform_alive_at"
CLEAN_STOP = "platform_clean_stop"
HELD_AT = "platform_held_at"
NOT_TAKEN_UP_RUNS = "platform_not_taken_up_runs"
RESTORED = "platform_restored"

#: How often the server says it is alive.
BEAT_S = 60.0
#: A fire this long before the last sign of life may have been missed too.
_SLACK = timedelta(minutes=5)
#: A longer downtime takes nothing up again: no chat is continued, no run
#: reopened, no fire caught up. ``scripts/restore.sh`` removes the keys and
#: leaves ``RESTORED``, so a restore reads the same however old its dump is.
MAX_DOWNTIME = timedelta(hours=24)


@dataclass(frozen=True)
class Boot:
    """What the last process left: ``stamped``, whether a record-keeping
    server ran on this database (the set-aside reads it: an unstamped
    database that no restore marked is an older release's), whether it
    stopped by its own shutdown, since when the platform was down (None on
    an unstamped database, after a restore, or after a downtime longer than
    ``MAX_DOWNTIME``), and ``restored``, whether ``scripts/restore.sh``
    marked it."""

    stamped: bool = False
    clean_stop: bool = False
    down_since: datetime | None = None
    restored: bool = False

    @property
    def catches_up(self) -> bool:
        """The boot takes up what the last process left. False on a first
        start, on a database an older release left, after a restore and after
        a downtime past ``MAX_DOWNTIME``: a chat gets the card and a run fails
        with its one report."""
        return self.down_since is not None


_boot = Boot()
#: The runs of the newest boot that did not catch up, live or with a report
#: it read (``NOT_TAKEN_UP_RUNS``).
_not_taken_up: frozenset[str] = frozenset()


def _parse(value: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def read_at_boot() -> Boot:
    """Read what the last process left. Nothing is written:
    ``stamp_at_boot`` follows once the boot's answer is in the store, so a
    boot that fails before that reads the same marks next time."""
    global _boot, _not_taken_up
    now = datetime.now(timezone.utc)
    _not_taken_up = frozenset(_run_ids(task_store.get_platform_setting(NOT_TAKEN_UP_RUNS)))
    alive = _parse(task_store.get_platform_setting(ALIVE_AT))
    held = _parse(task_store.get_platform_setting(HELD_AT))
    clean = task_store.get_platform_setting(CLEAN_STOP) == "1"
    restored = task_store.get_platform_setting(RESTORED) == "1"
    down_since = None
    if restored:
        logger.warning("The database was restored from a backup: nothing it left open is caught up")
    elif alive is not None:
        down_since = alive - _SLACK
        if held is not None and held < down_since:
            down_since = held
        if now - down_since > MAX_DOWNTIME:
            logger.warning("The platform was last alive at %s: nothing that came due since "
                           "is caught up", alive.isoformat())
            down_since = None
    _boot = Boot(stamped=alive is not None, clean_stop=clean, down_since=down_since,
                 restored=restored)
    return _boot


def _run_ids(raw: str | None) -> list[str]:
    try:
        ids = json.loads(raw or "[]")
    except (TypeError, ValueError):
        logger.warning("platform_not_taken_up_runs: an unreadable value, read as none")
        return []
    return [str(i) for i in ids] if isinstance(ids, list) else []


def note_boot_runs(run_ids: list[str], *, catches_up: bool, beside: bool = False) -> None:
    """The runs live at this boot (``run_recovery.defer_orphaned_runs``). A
    boot that does not catch up keeps them in the store, in place of an
    earlier such boot's, before it stamps: a boot that ends before its stamp
    reads the same marks and writes them again. ``beside``: the runs whose
    owed report the boot read (``run_end.hold_owed``, after the live runs),
    kept beside them, so a report read at such a boot wakes nobody whatever
    boot sends it. A report still owed at a later such boot is read and kept
    again by that boot."""
    global _not_taken_up
    if catches_up:
        return
    _not_taken_up = (_not_taken_up if beside else frozenset()) | frozenset(run_ids)
    task_store.set_platform_setting(NOT_TAKEN_UP_RUNS, json.dumps(sorted(_not_taken_up)))


def of_a_boot_not_taken_up(run_id: str) -> bool:
    """The run was live at the newest boot that did not catch up, or that
    boot read its owed report: its end pages nobody and its report wakes
    nobody, whatever boot ends it or sends it."""
    return run_id in _not_taken_up


def stamp_at_boot() -> None:
    """Mark this process alive: what the last one left has been read once.
    The restore's mark goes last, so a boot that ends before it reads as a
    restore again."""
    task_store.set_platform_setting(CLEAN_STOP, "")
    task_store.set_platform_setting(HELD_AT, "")
    beat()
    task_store.set_platform_setting(RESTORED, "")


def boot() -> Boot:
    """What ``read_at_boot`` found."""
    return _boot


def past_max_downtime(when: str) -> bool:
    """``when`` (an ISO time) lies further back than ``MAX_DOWNTIME``."""
    at = _parse(when)
    return at is not None and datetime.now(timezone.utc) - at > MAX_DOWNTIME


def beat() -> None:
    task_store.set_platform_setting(ALIVE_AT, datetime.now(timezone.utc).isoformat())


def note_held() -> None:
    """A drain holds new work from now."""
    task_store.set_platform_setting(HELD_AT, datetime.now(timezone.utc).isoformat())


def note_resumed() -> None:
    task_store.set_platform_setting(HELD_AT, "")


def note_clean_stop() -> None:
    """The graceful shutdown, while the database is still there."""
    beat()
    task_store.set_platform_setting(CLEAN_STOP, "1")
