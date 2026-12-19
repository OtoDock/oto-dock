"""A chat's dead session: resumed, or left for a fresh one, in one order at every door.

Two calls, so a door acts under a claim of its own between them:

* ``settle_dead`` asks and touches nothing. A one-shot wake still writing the
  conversation's file ends first (for a door that waits for one), the resume
  probe is settled (``resume_probe``), and the session is looked at once more:
  one that came back meanwhile is ``ALIVE``. No answer is ``ResumeUndecided``,
  with the chat as it was.
* ``retire`` acts, and only while the session is still gone, read again with
  no await before it acts. The dead session's record goes. With a conversation
  to resume its seat and its slot stay for the start under the same id. With
  none what its process gathered is forgotten, and the id's seat, slot and
  badges go with it, unless the caller keeps the id, or keeps the slot it
  holds under the id for a start under a new one (a task run's continued
  round).

``write_fresh_row`` is the chat's row after a fresh start, on the chat's
writer lane.

The probe comes before the record is dropped: a machine's answer needs the
record's machine, and one that does not answer leaves record and slot alone.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from enum import Enum

from core.execution_layer import ExecutionLayer, MachineReach, ResumeVerdict
from core.session import resume_probe, session_closing
from core.session.resume_probe import ResumeUndecided
from storage import database as task_store
from ws import wire_events as wire

logger = logging.getLogger("otodock.session")

#: How long a warm-up and a heal wait for a one-shot wake of the chat that
#: still writes the conversation's file: resumed under it, the file is written
#: twice. Past it they go on.
ONESHOT_WAIT_S = 120.0


class SessionCameBack(RuntimeError):
    """The session runs again (it came back, or another door started it):
    nothing was touched, and the caller looks at it again."""


class SessionHeld(SessionCameBack):
    """A start declined at its insert: a record of the other kind holds the
    id (a terminal, or a layer's headless record), and one id never has
    both. What the start made is undone, and the door answers as it answers
    a session that came back."""


class Outcome(Enum):
    RESUMABLE = "resumable"
    FRESH = "fresh"
    ALIVE = "alive"


@dataclass(frozen=True)
class Settled:
    """What became of ``session_id``. ``thread``: the engine's thread the
    chat's row named then, the dead one's. ``layer``: whom it was asked of."""

    session_id: str
    outcome: Outcome
    layer: ExecutionLayer | None = None
    thread: str = ""


@dataclass(frozen=True)
class Retired:
    """``session_id``: the id to start under, its own for a resume and for a
    caller that keeps it. ``start``: that caller's start in flight, to be
    ended (``session_closing.end``) once its session started or failed."""

    session_id: str
    outcome: Outcome
    start: session_closing.Start | None = None

    @property
    def alive(self) -> bool:
        return self.outcome is Outcome.ALIVE

    @property
    def resume(self) -> bool:
        return self.outcome is Outcome.RESUMABLE


async def came_back(session_id: str) -> bool:
    """The session runs: its terminal, or the layer that holds it says so.
    No suspension inside: in-memory reads, so the answer stands until the
    caller's next await."""
    from core.session import interactive_registry, session_manager
    terminal = interactive_registry.get(session_id)
    if terminal is not None and terminal.alive:
        return True
    return await session_manager.alive_holder(session_id) is not None


async def settle_dead(layer: ExecutionLayer, session_id: str, *, agent: str, username: str,
                      budget_s: float, chat_id: str = "", thread: str = "", keep_probe: bool = False,
                      external_home: str = "", oneshot_wait_s: float = 0.0) -> Settled:
    """Ask what is left of a dead session, and change nothing. Raises
    ``ResumeUndecided`` when the probe got no answer within ``budget_s``.
    ``keep_probe``: the question outlives the budget for the caller's watcher.
    ``chat_id`` and ``oneshot_wait_s``: the chat whose one-shot wake is waited
    for, and how long."""
    if chat_id and oneshot_wait_s:
        await _oneshot_over(chat_id, oneshot_wait_s)
    verdict = await resume_probe.settle_resume(
        layer, session_id, agent_name=agent, username=username, external_home=external_home,
        budget_s=budget_s, keep_probe=keep_probe)
    if await came_back(session_id):
        logger.info("session %s came back while it was asked about", session_id[:8])
        return Settled(session_id, Outcome.ALIVE, layer, thread)
    if verdict is ResumeVerdict.UNKNOWN:
        reach = layer.resume_machine_reach(session_id, agent_name=agent, username=username)
        raise ResumeUndecided(session_id, local=reach is MachineReach.LOCAL,
                              connected=reach is MachineReach.CONNECTED)
    return Settled(session_id, Outcome.RESUMABLE if verdict is ResumeVerdict.RESUMABLE else Outcome.FRESH,
                   layer, thread)


async def _oneshot_over(chat_id: str, timeout_s: float) -> None:
    from core.session import session_delivery
    inflight = session_delivery.oneshot_inflight(chat_id)
    if inflight is None:
        return
    logger.info("chat=%s: a one-shot wake still writes its conversation, waited for", chat_id[:8])
    try:
        await asyncio.wait_for(inflight.wait(), timeout=timeout_s)
    except TimeoutError:
        logger.warning("chat=%s: a one-shot wake still runs after %.0f s, going on beside it",
                       chat_id[:8], timeout_s)


async def retire(settled: Settled, *, keep_id: bool = False, keep_slot: bool = False) -> Retired:
    """Drop what is left of a dead session, for the start that follows.
    ``keep_id``: a caller whose session keeps its id and its slot (a call, a
    meeting's participant). A close of that id that still runs is waited for,
    and leaves the seat and the slot to the start in flight this returns.
    ``keep_slot``: a caller that starts under a new id and keeps the slot it
    holds under the dead one (a task run's continued round, whose slot is
    its run's): what the dead id's process gathered is forgotten, and its
    seat and the rest of what its start registered go back; the slot
    stays."""
    sid, outcome = settled.session_id, settled.outcome
    start = await session_closing.open_start(sid) if keep_id else None
    try:
        if outcome is Outcome.ALIVE or await came_back(sid):
            session_closing.end(start)
            return Retired(sid, Outcome.ALIVE)
        if settled.layer is not None:
            await settled.layer.prepare_resume(sid)
        if outcome is Outcome.FRESH:
            _forget(sid, keep_id=keep_id, keep_slot=keep_slot)
    except BaseException:
        session_closing.end(start)
        raise
    return Retired(sid if keep_id or outcome is Outcome.RESUMABLE else str(uuid.uuid4()), outcome, start)


def _forget(session_id: str, *, keep_id: bool, keep_slot: bool = False) -> None:
    """What a session with no conversation left leaves behind. Its badges go
    with what it gathered: the work behind them died with its process. A
    caller that starts under a new id gives back what its start registered
    too (its context, its home, its seat and its slot), unless a start of
    the id has it by now. ``give_back`` takes the gathered part with it.
    With ``keep_slot`` all of it goes but the slot, and the caller's own
    start of the dead id (its build) does not hold it back."""
    from core.session import session_state
    if keep_slot:
        if session_closing.free_but_for_mine(session_id):
            session_state.give_back_started(session_id, keep_slot=True)
        elif session_closing.alone(session_id):
            session_state.forget_gathered(session_id)
        return
    if not keep_id and session_closing.free(session_id):
        session_closing.give_back(session_id)
        return
    if session_closing.alone(session_id):
        session_state.forget_gathered(session_id)
    if not keep_id:
        session_closing.leave_to_starts(session_id)


def write_fresh_row(chat_id: str, dead: Settled, new_session_id: str) -> None:
    """The chat's row once a fresh session of it started: its session, the
    history to seed, and no thread of the dead one. A seed the row holds
    already (a move on a summary, a removed machine) stays, so its own card
    and digest are the ones the next turn takes. A thread the fresh start
    wrote first stays. Synchronous: on the chat's writer lane."""
    row = task_store.get_chat(chat_id) or {}
    fields: dict = {"session_id": new_session_id}
    if not row.get("pending_history_seed"):
        fields["pending_history_seed"] = wire.SEED_RESUME_FAILED
    if dead.thread and row.get("codex_thread_id") == dead.thread:
        fields["codex_thread_id"] = None
    task_store.update_chat(chat_id, **fields)
