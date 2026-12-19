"""The close a team account's switch waits to make.

When a manager switches whose accounts an agent's chats use
(``chat_reload.team_account_changed``), each chat's live session closes once
the answer open on it ends, so a message that waited behind that answer, a
wake and the chat's next message start a session built on the accounts the
chat has now. An answer is never stopped. The close is made under the chat's
claim: taken at the pump's end before the queue's delivery
(``input_queue.close_at_pump_end``, registered for every chat of the switch
before its first await, ``closes_after_switch``), or asked for with a short bound
(``SETUP_HOLD_S``) once a turn that runs no pump has ended. While it waits,
nothing more goes into the session (``input_queue.close_waits``): the
producer takes no next turn and a message is not steered in. The claim is
given back when the close is done, and at once when it cannot be made now:
the chat's computer is away or a phone call placed from the chat keeps the
session (both with no delivery armed: the computer's return and the call's
end wake the close first), its terminal holds text typed and not sent
(``pool_moves.terminal_hold``, which tells it ``TERMINAL_HELD`` after a
while), a turn that takes no claim is open, or a continuation after a limit
still waits for the chat (its continued answer runs on the session first).
A try that fails is logged and the next pump end or poll tries again; for
a computer that is away the poll is slow (``AWAY_LOOK_S``), since its
return wakes the close (``look_again_on``). The close tells the chat the
background work it ended.

One waiter a chat, beside the chat's other waiters, which never replace it
and which it never replaces: a reload, a move or a continuation
(``chat_reload``, ``chat_move``), the pool's and an account's close
(``chat_reload.close_when_idle``), a person's waiting ``otodock`` command,
which takes the claim at the pump's end first. Its row is the ``setup`` slot
of ``chat_pending_rebuilds``. The wait ends when the session it found ends,
whoever closed it, or the chat has a new one; its row goes with it. A session
whose computer is away keeps its row and its waiter: after a restart the boot
settles the row (``settle_after_restart``), and the computer's report is
judged where every session that comes back is (``run_readopt``).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
from collections.abc import Callable

from core import drain
from core.session import session_state
from services.remote import chat_move
from storage.chat import pending_rebuilds

logger = logging.getLogger("otodock.remote")

#: How long the close waits for the chat's claim once the answer has ended.
SETUP_HOLD_S = 10.0

#: How often a close whose computer is away looks again by itself: its return
#: wakes it (``look_again_on``); the look ends a wait whose session's record went.
AWAY_LOOK_S = 60.0

#: What a terminal that holds typed text over a switch is told after a while.
TERMINAL_HELD = ("This chat follows the agent's account setting when the text in its "
                 "terminal is sent or cleared.")
#: Before the sentence that names the background work the close ended.
CLOSED_OVER_WORK = "The session closed to follow the agent's account setting."

# Chat id -> the close waiting for its session's answer to end, and that session;
# the event that wakes it (the pump's end took the claim for it, or its computer is back).
_waiters: dict[str, tuple[asyncio.Task, _Life]] = {}
_wakes: dict[str, asyncio.Event] = {}


@dataclasses.dataclass(frozen=True)
class _Life:
    """The session a switch found on a chat: its id, the floor of its token
    (a session started again under the id has a later one), and the chat's
    live terminals then (one started later is another)."""
    session_id: str
    floor: int
    terminals: tuple = ()

    def target(self) -> str:
        """Its row's ``target``."""
        return json.dumps({"session_id": self.session_id, "floor": self.floor})

    @classmethod
    def from_target(cls, target: str) -> _Life | None:
        try:
            raw = json.loads(target or "{}")
            return cls(session_id=str(raw["session_id"]), floor=int(raw["floor"]))
        except (KeyError, TypeError, ValueError):
            return None


def waits(chat_id: str) -> bool:
    """A switch's close waits for the chat's answer to end."""
    held = _waiters.get(chat_id)
    return held is not None and not held[0].done()


def _waits_for(chat_id: str, life: _Life) -> bool:
    """The chat's waiting close is the one for the session ``life`` names."""
    held = _waiters.get(chat_id)
    return (held is not None and not held[0].done()
            and (held[1].session_id, held[1].floor) == (life.session_id, life.floor))


def _floor(session_id: str) -> int:
    """The floor of the token the session's process carries, as this process
    knows it (kept across a restart until its computer reports), 0 when
    unknown."""
    _mode, floor = session_state.reloaded_state(session_id)
    return int(floor or session_state.live_state(session_id)[1] or 0)


def _ended(chat: dict | None, life: _Life) -> bool:
    """Whether the session ``life`` names no longer runs for the chat: the
    chat is gone or has another session, a later start holds its id, or
    nothing holds it and it was closed (a close forgets its context) or was
    the platform's own. A session of a computer that nothing holds while its
    context stays is one whose computer is away: it has not ended.
    Synchronous."""
    if not chat:
        return True
    if any(t.alive for t in life.terminals):
        return False
    sid = life.session_id
    if (chat.get("session_id") or "") != sid:
        return True
    if session_state.session_is_held(sid):
        floor = _floor(sid)
        return bool(floor and life.floor and floor != life.floor)
    return session_state.get_session_security(sid) is None or not session_state.placed_on(sid, chat["id"])


def closes_waiting_for(session_ids: list[str]) -> set[str]:
    """The sessions of ``session_ids`` a switch's close waits for. Synchronous."""
    wanted = set(session_ids)
    if not wanted:
        return set()
    lives = (_Life.from_target(row.get("target") or "")
             for row in pending_rebuilds.listed(pending_rebuilds.SETUP_SLOT))
    return {life.session_id for life in lives if life is not None and life.session_id in wanted}


def look_again(chat_id: str) -> None:
    """The chat's computer is back: its waiting close asks for the claim now,
    ahead of the queue's delivery, which the computer's return arms after
    its grace. No await."""
    wake = _wakes.get(chat_id)
    if wake is not None and waits(chat_id):
        wake.set()


def look_again_on(machine_id: str) -> None:
    """The computer ``machine_id`` is back: every close that waits for one of
    its sessions looks again (``look_again``), a chat with no message
    waiting included. No await."""
    for chat_id, (_task, life) in list(_waiters.items()):
        context = session_state.get_session_security(life.session_id)
        if machine_id and getattr(getattr(context, "placement", None), "machine_id", "") == machine_id:
            look_again(chat_id)


async def closes_after_switch(agent_name: str, live: list[str], line: str) -> dict[str, str]:
    """The switch's closes of the agent's live sessions ``live``, and of
    the sessions of its people's chats that a computer the platform does not
    hold keeps (``session_state.kept_unheld``: away, or not reported since a
    restart; a chat that continues delegated work keeps such a session),
    taken as the account change takes them
    (``account_closing._sessions_to_close``): a pre-warm closed outright,
    every chat's session once its answer ends (``close_after_switch``), one
    whose computer is away once it is back. Before the first await, and for
    every chat before the first close, the close is registered at the chat's
    pump end: nothing starts on an old session once its answer ends. Returns
    the line each chat is told. On the loop."""
    from core.session import session_state
    from services.agents import offboarding_sessions as closer
    from services.remote.account_closing import _sessions_to_close
    from storage.pg import run_db
    unheld = [sid for sid in session_state.kept_unheld(agent_name) if sid not in live]
    live = [*live, *unheld]
    ends = _hold_ends(_answering(live))
    told: dict[str, str] = {}
    try:
        held: list[dict] = []
        closing = await _sessions_to_close(live, agent_name, held=held)
        for sid in unheld:
            # A worker's waiting session that a restart found keeps its
            # accounts, to its idle time at the latest (decision 40).
            chat = closing.get(sid, (None, None))[1]
            if chat is not None and await run_db(chat_move._continues_delegated_work, chat):
                closing.pop(sid)
        picked = {chat["id"] for _victim, chat in closing.values() if chat is not None} | {c["id"] for c in held}
        _let_go({cid: ends.pop(cid) for cid in list(ends) if cid not in picked})
        ends.update(_hold_ends(picked))
        for victim, chat in [*closing.values(), *((None, chat) for chat in held)]:
            if chat is None:
                await closer.close_sessions([victim], f"team account of {agent_name} changed",
                                            reason="team-account", revoked=False)
                continue
            try:
                await close_after_switch(chat)
            except Exception:  # noqa: BLE001  # the chat is told either way; its next start resolves anew
                logger.warning("setup reload: chat=%s was not closed for the team account",
                               chat["id"][:8], exc_info=True)
            finally:
                _let_go({chat["id"]: ends.pop(chat["id"])} if chat["id"] in ends else {})
            told[chat["id"]] = line
    finally:
        _let_go(ends)
    return told


def _answering(session_ids: list[str]) -> list[str]:
    """The chats whose pump runs one of ``session_ids`` now. No await."""
    from core.events.stream_pump import _active_pumps
    wanted = set(session_ids)
    return [cid for cid, pump in list(_active_pumps.items())
            if not pump.is_done and getattr(pump, "session_id", "") in wanted]


def _hold_ends(chat_ids) -> dict:
    """A close registered at the pump's end of each chat of ``chat_ids``
    where none waits yet: an answer that ends from here on leaves its chat's
    claim to the close before anything else starts on its session, and
    nothing more goes into it meanwhile. The chat's waiter takes the
    registration over; ``_let_go`` drops one none took. No await."""
    from core.events import input_queue
    return {cid: input_queue.close_at_pump_end(cid) for cid in dict.fromkeys(chat_ids)
            if not input_queue.close_waits(cid)}


def _let_go(ends: dict) -> None:
    """The registrations of ``ends`` (``_hold_ends``) that no waiter took
    over go, with a claim a pump's end took for one (to a close that waits
    for the same end, else back to the queue, armed). No await."""
    from core.events import input_queue
    for cid, end in ends.items():
        input_queue.drop_end_claim(cid, end)


async def close_after_switch(chat: dict) -> None:
    """The switch found a live session on ``chat``: it is closed now when no
    answer is open on it and its claim is free, else once the answer ends,
    and its row says it waits; a first try that fails leaves it to the
    waiter. A chat whose close already waits for that session keeps it. On
    the loop."""
    from core.events import input_queue
    from core.session import chat_rebuild
    from services.engines import pool_moves
    cid = chat["id"]
    sid = chat.get("session_id") or ""
    life = _Life(sid, _floor(sid) if sid else 0, chat_rebuild.live_terminals(cid))
    if _waits_for(cid, life):
        return
    hold = pool_moves.terminal_hold(cid, TERMINAL_HELD)
    try:
        claim = input_queue.get(cid).try_claim()
        if claim is not None and await _attempt(cid, life, hold, claim) is None:
            return
    except Exception:  # noqa: BLE001  # the waiter tries again at the next turn end or poll
        logger.warning("setup reload: chat=%s: a try at the close failed", cid[:8], exc_info=True)
    await _wait_again(cid, life, hold)


async def _wait_again(chat_id: str, life: _Life, hold: Callable[[], bool]) -> None:
    """Write the chat's row and start its waiter, unless one already waits
    for that session (its row is written again: the caller may have taken
    it); one that waits for an earlier session gives way, and the claim a
    pump's end took for the close goes to the new one. A row that cannot be
    written leaves the wait to this process. The row's deadline is the
    session's idle bound, which nothing reads back."""
    from core import background
    from core.events import input_queue
    from core.session.state import liveness
    from storage.pg import run_db
    try:
        await run_db(pending_rebuilds.save, chat_id, pending_rebuilds.SETUP, person="",
                     wait_s=float(await liveness.cached_idle_timeout()), reason=TERMINAL_HELD,
                     target=life.target())
    except Exception:  # noqa: BLE001  # the waiter still runs; a restart does not find the wait
        logger.warning("setup reload: chat=%s: the close's row was not written", chat_id[:8], exc_info=True)
    if _waits_for(chat_id, life):
        return
    earlier = _waiters.pop(chat_id, None)
    if earlier is not None:
        earlier[0].cancel()
    taken = _wakes[chat_id] = asyncio.Event()
    end = input_queue.close_at_pump_end(chat_id, taken.set)
    _waiters[chat_id] = (background.spawn(_wait(chat_id, life, hold, end, taken), name="setup-close-wait",
                                          owner="setup_reload"), life)


async def _attempt(chat_id: str, life: _Life, hold: Callable[[], bool], claim: object) -> float | None:
    """One try at the close under the chat's claim ``claim``, given back
    whatever happens. None when the wait is over: the session was closed
    here or had ended; else how long the waiter waits for a wake before it
    tries again. A turn that takes no claim, a continuation that still
    waits for the chat, a phone call placed from the chat (``_call_runs``), a
    computer that is away and a terminal's unsent text keep the session for
    now, and its row. The claim goes back with the queue armed, except while
    a call keeps the session or the computer is away: what waited behind the
    answer goes out after the close, which the call's end or the computer's
    return wakes."""
    from core.events import input_queue
    from core.session import chat_rebuild
    from services.remote import chat_reload
    from storage import database as task_store
    from storage.pg import run_db
    rearm = True
    try:
        chat = await run_db(task_store.get_chat, chat_id)
        if await run_db(_ended, chat, life):
            return None
        if _call_runs(chat_id):
            rearm = False
            return chat_move.TURN_POLL_S
        if chat_reload.continuation_waits(chat_id) or await run_db(chat_move.open_turn, chat):
            return chat_move.TURN_POLL_S
        if await run_db(chat_reload._away_machine, chat):
            rearm = False
            return AWAY_LOOK_S
        try:
            async with chat_rebuild.closed(chat_id, reason="team-account", by="", claim=claim,
                                           hold=hold) as closed:
                ended = closed.ended
        except chat_rebuild.ChatBusy:
            return chat_move.TURN_POLL_S
        except LookupError:
            return None
        if not await run_db(_ended, await run_db(task_store.get_chat, chat_id), life):
            return chat_move.TURN_POLL_S
        # The wakes the claim held back start on the chat's next session.
        from core.events.stream_pump import replay_noted_wakes
        replay_noted_wakes(chat_id)
        if ended:
            await chat_reload.note_account_change(chat_id, f"{CLOSED_OVER_WORK} {ended}")
        return None
    finally:
        input_queue.get(chat_id).release(claim, rearm=rearm)


def _call_runs(chat_id: str) -> bool:
    """A phone call placed from the chat runs in its session, or its grant
    waits for the call to attach (``in_session_calls``): the call keeps the
    session to its end, and its pump's end takes the claim for the close."""
    import time

    from services.phone import in_session_calls
    grant = in_session_calls.live_for_chat(chat_id)
    return grant is not None and (
        grant.claimed or time.monotonic() - grant.created <= in_session_calls.GRANT_TTL_S)


async def _asked(chat_id: str, taken: asyncio.Event) -> object | None:
    """The chat's claim asked for within ``SETUP_HOLD_S``: None when it was
    not free by then, or when the pump's end took it for the close meanwhile
    (``taken``)."""
    from core.events import input_queue
    asking = asyncio.ensure_future(input_queue.claim_when_free(chat_id, timeout=SETUP_HOLD_S))
    woken = asyncio.ensure_future(taken.wait())

    async def _settled() -> object | None:
        woken.cancel()
        asking.cancel()   # between two polls it holds nothing; a finished ask keeps its claim
        with contextlib.suppress(asyncio.CancelledError):
            return await asking
        return None

    try:
        await asyncio.wait({asking, woken}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        claim = await _settled()
        if claim is not None:
            input_queue.get(chat_id).release(claim, rearm=True)
        raise
    return await _settled()


async def _wait(chat_id: str, life: _Life, hold: Callable[[], bool], end, taken: asyncio.Event) -> None:
    """The chat's waiter: the claim its pump's end took for it (``end``,
    ``taken`` set then), else, with no turn open, the claim asked for within
    ``SETUP_HOLD_S``; then one try at the close, and again after the next
    pump end, wake or poll (``_attempt`` says how long), a try that failed
    included. Whatever ends it, a cancel
    included, gives a claim it holds back. Its row goes with it, unless the
    platform's own stop cut the wait: the next boot settles it."""
    from core.events import input_queue
    from storage import database as task_store
    from storage.pg import run_db
    keep_row = False
    try:
        while True:
            taken.clear()
            claim, pause = None, chat_move.TURN_POLL_S
            try:
                if end.token is None:
                    chat = await run_db(task_store.get_chat, chat_id)
                    if await run_db(_ended, chat, life):
                        return
                    if end.token is None and not await run_db(chat_move.open_turn, chat):
                        claim = await _asked(chat_id, taken)
                if claim is None:
                    claim, end.token = end.token, None
                if claim is not None:
                    waits_for = await _attempt(chat_id, life, hold, claim)
                    if waits_for is None:
                        logger.info("setup reload: chat=%s: its session closed after the team switch",
                                    chat_id[:8])
                        return
                    pause = waits_for
            except Exception:  # noqa: BLE001  # the next turn end or poll tries again
                pause = chat_move.TURN_POLL_S
                logger.warning("setup reload: chat=%s: a try at the close failed", chat_id[:8],
                               exc_info=True)
            if end.token is None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(taken.wait(), pause)
    except asyncio.CancelledError:
        keep_row = drain.stopping()
        raise
    finally:
        input_queue.drop_end_claim(chat_id, end)
        if _wakes.get(chat_id) is taken:
            _wakes.pop(chat_id, None)
        held = _waiters.get(chat_id)
        if held is not None and held[0] is asyncio.current_task():
            _waiters.pop(chat_id, None)
        if not keep_row:
            with contextlib.suppress(Exception):
                await asyncio.shield(run_db(pending_rebuilds.clear, chat_id, pending_rebuilds.SETUP,
                                            target=life.target()))


async def settle_after_restart(row: dict, *, continued: bool) -> None:
    """A switch's close that waited when the platform stopped (taken by the
    caller, so this runs once per row). A chat the platform continues starts
    on a build of now, which ends the wait. Else, while the chat still runs
    the session the row names, held or on a computer that has not reported
    yet, it waits again with its row. The chat is told nothing."""
    from core.session import chat_rebuild
    from services.engines import pool_moves
    from storage import database as task_store
    from storage.pg import run_db
    life = _Life.from_target(row.get("target") or "")
    if continued or life is None:
        return
    chat_id = row["chat_id"]
    if await run_db(_ended, await run_db(task_store.get_chat, chat_id), life):
        return
    life = dataclasses.replace(life, terminals=chat_rebuild.live_terminals(chat_id))
    await _wait_again(chat_id, life, pool_moves.terminal_hold(chat_id, TERMINAL_HELD))
    logger.info("setup reload: chat=%s: its close waits again after the restart", chat_id[:8])


async def taken_back(chat_id: str, session_id: str) -> None:
    """A session its computer reported with an answer running was taken
    back: the switch's close that waits for it waits for the answer's end
    (its waiter started again when none runs). The chat is told nothing. On
    the loop."""
    from storage.pg import run_db
    for row in await run_db(pending_rebuilds.listed, pending_rebuilds.SETUP_SLOT):
        life = _Life.from_target(row.get("target") or "")
        if row["chat_id"] == chat_id and life is not None and life.session_id == session_id:
            await settle_after_restart(row, continued=False)
