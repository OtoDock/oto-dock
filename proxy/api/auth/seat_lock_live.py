"""What a seat pass ends at once, after its write: the live half of a newly
locked person's sign-out, and a newly paused agent's chats. Nothing is
deleted, and nothing in the store moves (no token epoch, no sign-in row, no
key, no push registration, no app schedule).

- A locked person: the holder cache forgets them, their sockets, editors and
  voice conversations are judged again (and refused), their chats close, and
  their own runs under way stop with the plan's sentence. A meeting they
  started and a call on their line end by themselves: nothing new starts in
  them for the person. The work of an agent that runs on an account they
  lend it stops using that account, an app's next press builds its tools
  again, and no chat is closed (``account_closing.lender_left``).
- A paused agent: nothing under way is cut. What waits in its chats'
  queues goes back to its authors; each chat closes now when no turn is
  open on it, else once the open turn ends (``chat_reload.close_once_idle``,
  which asks ``chat_rebuild.open_turn``: a reply, a terminal's turn, a
  delivery in flight, a card that waits on a person), and a message queued
  meanwhile goes back at that turn's end (the queue's sender gate asks
  ``work_gate.refusal``, which asks ``license.pause_refusal`` first). A
  meeting it moderates winds down after its round,
  it leaves a meeting it joined (which goes on), and its apps' servers stop
  (their schedules and triggers stay). A task run or a call under way runs
  to its end with its check or its wrap-up; the next start of either is
  refused with the plan's sentence (``spend_env``, ``runner._limit_refusal``).

A start that passed its check before the write is caught by a second sweep
a few seconds later.
"""

from __future__ import annotations

import asyncio
import logging

from auth import license as L
from core.background import spawn
from storage import database as task_store
from storage.identity.db_seats import SeatChanges
from storage.pg import run_db

logger = logging.getLogger("otodock")

REASON = "no_seat"
SECOND_SWEEP_S = 5.0


async def _end_person(sub: str) -> None:
    from api.auth import sign_ins
    from services.agents import offboarding_sessions
    from services.remote import account_closing
    username = await run_db(task_store.get_username_by_sub, sub) or ""
    await sign_ins.end_live(sub, username, REASON)
    await offboarding_sessions.stop_person_runs(sub, L.NO_SEAT_WORK)
    await account_closing.lender_left(sub)


async def _end_meetings(agent: str) -> None:
    from services.meetings import meeting_orchestrator
    from storage.chat import meeting_status
    for meeting in await run_db(task_store.list_live_meetings_of_agent, agent):
        try:
            if meeting.get("moderator") == agent:
                if meeting["status"] in meeting_status.ENDABLE:
                    await meeting_orchestrator.end_meeting(meeting["id"], None)
                else:
                    await meeting_orchestrator.fail_meeting(meeting["id"], L.AGENT_PAUSED)
            else:
                await meeting_orchestrator.leave_meeting(meeting["id"], agent, L.AGENT_PAUSED)
        except Exception:  # noqa: BLE001  # each meeting is ended alone: one failure must not stop the rest
            logger.warning("Seats: meeting %s of paused agent %s was not ended", meeting["id"], agent,
                           exc_info=True)


#: Why a message queued in a paused agent's chat goes back to its author.
QUEUE_RETURNED = "drive_refused"


async def _end_agent(agent: str) -> None:
    from core.events import input_queue
    from services.agents import offboarding_sessions as off
    from services.apps import app_lifecycle
    from services.remote import chat_reload
    chats = await chat_reload.close_once_idle(
        [v.session_id for v in off.agent_chat_sessions(agent)], agent,
        reason=L.PAUSE_CLOSE, why=f"agent {agent} is paused")
    for cid in chats:
        await input_queue.return_all(cid, QUEUE_RETURNED)
    await _end_meetings(agent)
    await app_lifecycle.stop_agent_servers(agent)


async def _sweep(changes: SeatChanges) -> None:
    for sub in changes.lock:
        try:
            await _end_person(sub)
        except Exception:  # each person is ended alone
            logger.exception("Seats: the live sessions of %s were not ended", sub)
    for agent in changes.pause:
        try:
            await _end_agent(agent)
        except Exception:  # each agent is ended alone
            logger.exception("Seats: the live work of agent %s was not ended", agent)


async def _second_sweep(changes: SeatChanges) -> None:
    await asyncio.sleep(SECOND_SWEEP_S)
    still = SeatChanges(
        lock=[sub for sub in changes.lock if await run_db(L.sub_seat_locked, sub)],
        pause=[agent for agent in changes.pause if await run_db(L.agent_paused, agent)])
    if still:
        await _sweep(still)


async def end(changes: SeatChanges) -> None:
    """End what is live of each newly locked person and paused agent now,
    and again a few seconds later. A person whose seat is back is forgotten
    by the holder cache, so no answer judged while they were locked outlives
    the lock."""
    from auth import token_holder
    for sub in changes.unlock:
        token_holder.forget(sub)
    if not (changes.lock or changes.pause):
        return
    await _sweep(changes)
    spawn(_second_sweep(changes), name="seat second sweep", owner="seats")
