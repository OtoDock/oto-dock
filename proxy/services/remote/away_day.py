"""One day for a computer that went away.

The one owner of "this computer went away at T, and its day ends at T plus
``AWAY_DAY``". What waits for a computer that went away (a turn, a parked
run, a stored wake, a scheduled continuation, a delegation's result) is
kept up to its day. Back within the day, everything resumes. After the day
nothing starts by itself, and nothing is lost: a stored wake rides the
person's next message in its chat.

T is the mark on the machine's row (``remote_machines.away_since``,
``storage/away_store.py``), so a restart of the platform keeps it:

* ``away_since``: T for a machine that is away, None for one that is there
  (``remote_status``'s live state) and for the platform's own (no machine,
  ``local``, a compute machine). T is the mark when no newer contact came
  after it; else the machine's last contact (``last_seen``), written as the
  mark: a contact newer than an old mark means the machine came back in
  between and left again, and its new leave starts a new day, unless that
  contact came after the mark's day (a return after its day that no
  complete report judged: the mark stays). A machine never seen counts from
  its pairing (its row's creation).
* ``mark_away``: every machine that is away gets its mark, at boot before
  any machine can sign in, and on the wake retry's tick. A sign-in writes
  its contact before anything here runs: only the mark carries T across it.
* ``came_back``: the machine's return takes T, and answers whether it came
  back within its day. Within it, the mark is cleared in the same
  statement. After it, the mark stays on the row until a complete report of
  the machine has judged that return (``judged``, from
  ``cut_turns.machine_reported``), so a restart in between, or a first
  report that is not complete, judges the next return by the same T.
* ``past_its_day``: what waits for the machine starts nothing by itself: it
  is away past its day, or it came back after it and no complete report has
  judged that return yet. The continue pass asks it (``continue_pass.judge``).
* ``terminals_past_day``: the terminals the platform holds for a machine
  end. A paired machine's day is ``past_its_day``'s. A compute machine has
  no mark: its day counts from its last contact. A machine no longer paired
  never comes back. The reaper's sweep asks it
  (``machine_sessions.sweep_away_terminals``).
* ``away``: also the reaper's, once per machine that is not connected: a held
  turn of a machine away within its day is kept (``remote_reaper._verdict``).
* ``chat_away``: whether the machine a chat's place names now (its pin, else
  its session's own record) is away, so a chat moved to another machine
  meanwhile is served by the new machine's doors.

Synchronous: call them off the loop (``run_db``).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from core import placement

logger = logging.getLogger("otodock.remote")

#: How long what waits for a computer that went away is kept, from when it
#: left.
AWAY_DAY = timedelta(days=1)


class Away(NamedTuple):
    """A machine that is away, and since when."""

    machine_id: str
    since: datetime

    @property
    def ends(self) -> datetime:
        """When its day ends."""
        return self.since + AWAY_DAY

    def past(self, now: datetime | None = None) -> bool:
        """Its day is over."""
        return (now or _now()) > self.ends


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _there(machine_id: str) -> bool:
    from services.remote import remote_status
    return remote_status.is_reachable(machine_id)


def _marked(row: dict) -> datetime:
    """T of a machine that is away, its mark written when it was not."""
    from storage import away_store
    mark, seen = _parse(row.get("away_since")), _parse(row.get("last_seen"))
    if mark is not None and (seen is None or mark >= seen or seen - mark > AWAY_DAY):
        return mark
    when = seen or _parse(row.get("created_at")) or _now()
    if away_store.mark(row["id"], when.isoformat(), last_seen=row.get("last_seen")):
        logger.info("Machine %s is away since %s", placement.log_id(row["id"]), when.isoformat())
    return when


def away(machine_id: str) -> Away | None:
    """The machine is away, since when; None when it is there or is the
    platform's own."""
    if not machine_id:
        return None
    from storage import away_store
    row = away_store.row_of(machine_id)
    if row is None or placement.machine_is_compute(row) or _there(machine_id):
        return None
    return Away(machine_id, _marked(row))


def past_its_day(machine_id: str) -> bool:
    """Nothing that waited for the machine starts by itself: it is away past
    its day, or it came back after its day and no complete report of it has
    judged that return yet (its mark stays until ``judged``)."""
    if not machine_id:
        return False
    gone = away(machine_id)
    if gone is not None:
        return gone.past()
    from storage import away_store
    mark = _parse((away_store.row_of(machine_id) or {}).get("away_since"))
    return mark is not None and _now() - mark > AWAY_DAY


def terminals_past_day(machine_id: str) -> bool:
    """The terminals the platform holds for the machine end: a paired
    machine is past its day (``past_its_day``), a compute machine's last
    contact (its pairing when never seen) is more than ``AWAY_DAY`` ago, or
    the machine is no longer paired. A compute machine that is there keeps
    them."""
    if not machine_id:
        return False
    from storage import away_store
    row = away_store.row_of(machine_id)
    if row is None:
        return True
    if not placement.machine_is_compute(row):
        return past_its_day(machine_id)
    if _there(machine_id):
        return False
    since = _parse(row.get("last_seen")) or _parse(row.get("created_at"))
    return since is None or _now() - since > AWAY_DAY


def came_back(machine_id: str) -> bool | None:
    """The machine is back: its mark, taken in one statement. True when it
    came back within its day (the mark is cleared), False after it (the
    mark stays until a complete report has judged this return,
    ``judged``), None when no mark was set (it was away for less than
    anyone noticed, which counts as within the day)."""
    from storage import away_store
    now = _now()
    taken = _parse(away_store.take(machine_id, keep_before=(now - AWAY_DAY).isoformat()))
    if taken is None:
        return None
    if now - taken <= AWAY_DAY:
        return True
    logger.info("Machine %s came back after its day (away since %s): nothing that waited "
                "for it starts by itself", placement.log_id(machine_id), taken.isoformat())
    return False


def judged(machine_id: str) -> None:
    """A complete report of the machine judged its return after its day
    (``cut_turns.machine_reported``): its mark goes, and what is cut there
    from now on goes on as anywhere."""
    from storage import away_store
    if away_store.take(machine_id) is not None:
        logger.info("Machine %s: its return after its day is judged", placement.log_id(machine_id))


def mark_away() -> int:
    """Every machine that is away (not a compute machine) gets its mark.
    Returns how many are away."""
    from storage import away_store
    gone = 0
    for row in away_store.rows():
        if _there(row["id"]):
            continue
        _marked(row)
        gone += 1
    return gone


def machine_of_chat(chat: dict | None) -> str:
    """The machine a chat's place names now: its pin, else, for a chat with
    none, the machine its session runs on by its own record
    (``session_state.placed_on``). ``""`` for the platform's place."""
    row = chat or {}
    pin = row.get("execution_target") or ""
    if pin:
        return placement.machine_of(pin)
    from core.session.session_state import placed_on
    return placed_on(row.get("session_id") or "", row.get("id") or "") or ""


def chat_away(chat: dict | None) -> Away | None:
    """The machine a chat's place names now is away, since when; None when
    it is there or the chat is the platform's."""
    return away(machine_of_chat(chat))
