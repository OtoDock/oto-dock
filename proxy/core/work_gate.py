"""Why new work may not start now: the one answer every door of new work asks
beside the drain's hold (``core.drain.holding``). New work is a person's
message, a press that sends to a chat, a key turn, a new run of a task and a
new meeting. The reasons are their owners', asked in this order: the pause of
an agent on a hosted install's plan (``auth/license.pause_refusal``), which
refuses a wake and a continue too and passes only the last step of work under
way (``last_step``); then the disk's (``storage/files/disk_floor.full``), which
a wake, a continue, a reopen, a steer and a running reply pass (``wake``).
Reads memory only.
"""

from auth import license
from storage.files import disk_floor

DISK_FULL = "The server's disk is almost full, so new work cannot start now."


def refusal(agent: str, *, wake: bool = False, last_step: bool = False) -> str | None:
    """Why new work for ``agent`` may not start now, or None. ``wake`` is work
    under way, which the disk never stops; for a pause it is new work.
    ``last_step``: the last step of work under way at a pause (a check's
    judge, a call's wrap-up), which a pause passes; a pause refuses every
    other new work, a wake and a continue included."""
    if paused := license.pause_refusal(agent, last_step=last_step):
        return paused
    if not wake and disk_floor.full():
        return DISK_FULL
    return None
