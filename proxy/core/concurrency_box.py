"""A session's box: which box a session reserves on (the platform's own, a
compute machine's, or none for a personal or admin machine), whether a
compute box a task waits on stayed away too long, and what an eviction gave
back on a compute box before its next memory report. Read by the admission
gate (``core.concurrency``); it imports nothing of it.
"""

import time

from core import placement
from core.concurrency_scan import placed_on_compute, report_age

# How long a task, a delegated lane, a judge and a wrap-up wait for a compute
# machine before their run fails with that sentence.
NO_COMPUTE_WAIT_S = 300.0


# A compute box's evicted estimates since its last report: the report is
# the only read of its free memory and an eviction does not change it, so
# each one counts as freed until a report newer than it (box -> [(when, MB)]).
_evicted_credit: dict[str, list[tuple[float, int]]] = {}


def _reported_at(box: str) -> float:
    """When a compute machine's last memory report was taken (monotonic)."""
    return time.monotonic() - report_age(box)


def _note_evicted_credit(box: str, mb: int) -> None:
    """What an eviction on a compute box gives back until its next report,
    with the credits that report already shows dropped. On the loop."""
    reported_at = _reported_at(box)
    kept = [c for c in _evicted_credit.get(box, []) if c[0] > reported_at]
    _evicted_credit[box] = [*kept, (time.monotonic(), mb)]


def _box_for(session_id: str, target: str) -> str | None:
    """The box a session reserves on: the compute machine its registered
    placement names (a resume or a re-attach passes the chat's ``local``
    pin) while that machine is connected or the remote layer still holds the
    session (its machine in its grace), else its caller's target, ``""`` for
    the platform's own and a connected compute machine's id for one
    (``placement.admission_target``); None for a personal or admin machine,
    which counts its own sessions. A placement kept across a restart whose
    machine is gone resumes on the platform: its box knows nothing."""
    from core.remote.satellite_connection import get_connection_manager
    from core.session import session_manager
    manager = get_connection_manager()
    machine = placed_on_compute(session_id)
    if machine and (manager.is_compute(machine) or session_manager.live_session(session_id) is not None):
        return machine
    if placement.is_local(target):
        return ""
    return target if manager.is_compute(target) else None


def _no_machine(session_id: str, target: str) -> bool:
    """Whether the session is the platform's with no compute machine to take
    it (``placement.NO_COMPUTE``, what ``placement.admission_target`` answers
    for it) and no machine holds it already."""
    return target == placement.NO_COMPUTE and not _box_for(session_id, placement.LOCAL)


#: When each compute box a task waits on was first seen away.
_box_away_since: dict[str, float] = {}


def _box_left(box: str) -> bool:
    """Whether a waiting task's compute machine has been away for longer than
    ``NO_COMPUTE_WAIT_S``: the ticket then gives up and its run's build
    decides (another machine, or the sentence). While the machine is away
    for less, its box knows nothing and the ticket stays parked: a sign-in
    wakes it (``compute_signed_in``), so a short restart of the compute
    machine costs a waiting run nothing."""
    if not box:
        return False
    from core.remote.satellite_connection import get_connection_manager
    if get_connection_manager().is_compute(box):
        _box_away_since.pop(box, None)
        return False
    return time.monotonic() - _box_away_since.setdefault(box, time.monotonic()) > NO_COMPUTE_WAIT_S
