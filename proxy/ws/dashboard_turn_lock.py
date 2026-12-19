"""The socket's doors to a shared chat's running turn: whose turn runs there
and who may act on it (``core/session/turn_holder.py``), for this
connection's person.

Every door asks its question right before it acts: a send, a card's answer,
a frame that drives the chat, a Stop. Each answers the refusal's sentence,
"" when this person may act. A refused Stop or driving frame is answered
with ``turn_refused``, which the page shows without ending the turn on it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.session import turn_holder
from storage import database as task_store
from storage.pg import run_db
from ws import wire_events as wire

if TYPE_CHECKING:
    from auth.providers import UserContext
    from ws.dashboard_host import DashboardHost

logger = logging.getLogger("otodock")

#: The driving frames with a rule of their own: a Stop (``stop_refusal``), a
#: card's answer (``card_refusal``, answered with ``card_refused``), a press
#: (its result says why), a terminal's keys and files (its controller alone
#: types, at every moment), and an engine switch (its owner's rule, then the
#: Stop's for a turn that waits on a card, ``switch_hold``).
OWN_RULE = frozenset({
    wire.IN_ABORT, wire.IN_SWITCH_ENGINE, wire.IN_PERMISSION_RESPONSE, wire.IN_QUESTION_RESPONSE,
    wire.IN_LOCATION_RESPONSE, wire.IN_PLAN_REVIEW_RESPONSE,
    wire.IN_ARTIFACT_INTERACTION, wire.IN_APP_ACTION,
    wire.IN_PTY_INPUT, wire.IN_PTY_ATTACHMENTS,
})


async def holder(conn: DashboardHost, chat_id: str | None) -> turn_holder.Holder | None:
    """Whose turn runs on ``chat_id`` now (``turn_holder.holder``), None when
    nothing runs, the chat is not shared or not found, or it is not this
    connection's chat and its person may not open it (a name is said only to
    those who may read the chat; the door's own access check refuses them)."""
    def viewer() -> UserContext:
        return conn._viewer_context()

    return await _holder_for(chat_id, viewer, viewed=conn.chat_id, agent=conn.agent_name or "")


async def holder_for(viewer: UserContext, chat_id: str | None) -> turn_holder.Holder | None:
    """:func:`holder` for the person ``viewer``, with no socket and so no
    viewed chat: the chat is always one they must be able to open."""
    return await _holder_for(chat_id, lambda: viewer, viewed=None, agent="")


async def _holder_for(chat_id: str | None, viewer_of: Callable[[], UserContext], *,
                      viewed: str | None, agent: str) -> turn_holder.Holder | None:
    if not chat_id:
        return None
    chat = await run_db(task_store.get_chat, chat_id)
    if not chat:
        return None
    if chat_id != viewed:
        from core.session.visibility import can_access_chat
        if not await run_db(can_access_chat, viewer_of(), chat):
            return None
    return await turn_holder.holder({**chat, "agent": chat.get("agent") or agent})


async def line_of_pump(pump) -> dict:
    """``{"turn_for": line}`` of the turn ``pump`` runs, for the status a page
    gets when it attaches to it: a page that watches the chat gets the turn
    start's broadcast only after the turn. Empty off a shared chat."""
    if pump.is_done or not pump.chat_id:
        return {}
    now = turn_holder.live_of_pump(pump)
    chat = await run_db(task_store.get_chat, pump.chat_id) or {}
    line = await run_db(turn_holder.line_on, chat, now)
    return {"turn_for": line} if line else {}


async def send_refusal(conn: DashboardHost, chat_id: str | None) -> str:
    said = turn_holder.send_refusal(await holder(conn, chat_id), conn.user_sub or "")
    return said or await work_line(conn, chat_id, told=True)


async def refuse_send(conn: DashboardHost, chat_id: str | None, queue_id: str = "") -> bool:
    """A message sent while another person's turn runs or starts on a shared
    chat: refused with the sentence, whose turn it is riding with it so the
    page shows the line, and the text handed back. True when refused. One
    that would end another person's background work is refused the same way,
    with no turn to show: whoever may stop the work sends it again."""
    found = await holder(conn, chat_id)
    sentence = turn_holder.send_refusal(found, conn.user_sub or "")
    if sentence:
        await conn._refuse_input(sentence, queue_id, turn_for=turn_holder.line(found),
                                 chat_id=chat_id or "")
        return True
    sentence = await work_line(conn, chat_id)
    if sentence:
        await conn._refuse_input(sentence, queue_id)
    return bool(sentence)


async def work_line(conn: DashboardHost, chat_id: str | None, *, told: bool = False,
                    pick: bool = False, press: bool = False, session_id: str = "") -> str:
    """What this person's message meets on a shared chat whose idle session
    still runs another person's background work, which the message would end
    with that session: the sentence that names whose work it is, "" when it
    ends none. A person who may stop the work is told once, and may then send
    (``told``: no need, for a message they sent before; ``pick`` and
    ``press``: a pick or a button, not a message, is what they do again;
    ``session_id``: the session the door closes, when not the row's)."""
    chat = await run_db(task_store.get_chat, chat_id) if chat_id else None
    if not chat:
        return ""
    chat = {**chat, "agent": chat.get("agent") or conn.agent_name or "",
            "session_id": session_id or chat.get("session_id") or ""}
    now = turn_holder.background_work(chat)
    if now is None or not await run_db(_judged_and_open, conn, chat):
        return ""
    found, said = await run_db(turn_holder.work_in_the_way, chat, now, conn.user_sub or "",
                               await _role(conn, chat_id))
    if found is None or said or told:
        return said
    if conn.told_of_work == now.token:
        conn.told_of_work = None
        return ""
    conn.told_of_work = now.token
    return turn_holder.work_warning(found, pick=pick, press=press)


def _judged_and_open(conn: DashboardHost, chat: dict) -> bool:
    """A shared chat this connection's person may read (a name is said to no
    one else). Synchronous: the DB executor."""
    from core.session import visibility
    return visibility.judged(chat) and (
        chat["id"] == conn.chat_id or visibility.can_access_chat(conn._viewer_context(), chat))


async def card_refusal(conn: DashboardHost, chat_id: str | None) -> str:
    """The card's rule (``turn_holder.card_refusal``), with this person's role
    on the chat's agent read now."""
    found = await holder(conn, chat_id)
    if found is None:
        return ""
    return turn_holder.card_refusal(found, conn.user_sub or "", await _role(conn, chat_id))


async def drive_refusal(conn: DashboardHost, chat_id: str | None) -> str:
    return turn_holder.drive_refusal(await holder(conn, chat_id), conn.user_sub or "")


async def _role(conn: DashboardHost, chat_id: str | None) -> str:
    from auth.providers import acting_role_of
    chat = await run_db(task_store.get_chat, chat_id) if chat_id else None
    return await run_db(acting_role_of, conn.user_sub or "",
                        (chat or {}).get("agent") or conn.agent_name or "", fallback_user=conn.user)


@dataclass(frozen=True)
class StopDecision:
    """A Stop's answer on one chat: ``refusal`` its sentence ("" when this
    person may stop), ``manager`` True when they may only as a manager of the
    agent (another person's turn on a shared chat), and what was read, so the
    act can tell that nothing moved since (``moved``)."""
    refusal: str
    holder: turn_holder.Holder | None
    manager: bool
    chat: dict
    now: turn_holder.Live | None


async def stop_decision(conn: DashboardHost, chat_id: str | None) -> StopDecision:
    """The Stop's rule: the turn's person, the person who set up a turn of no
    person, and a manager of the chat's agent (their role on it read now, an
    admin is one). Off a shared chat nothing is refused here and nobody stops
    as a manager. What runs is the last thing read, with no await after."""
    from auth import roles
    chat = await run_db(task_store.get_chat, chat_id) if chat_id else None
    if not chat:
        return StopDecision("", None, False, {}, None)
    chat = {**chat, "agent": chat.get("agent") or conn.agent_name or ""}
    role = await _role(conn, chat_id)
    found = await turn_holder.holder(chat)
    now = turn_holder.live(chat)
    if found is None:
        return StopDecision("", None, False, chat, now)
    sub = conn.user_sub or ""
    refusal = turn_holder.stop_refusal(found, sub, role)
    own = (bool(sub) and found.sub == sub) or (not found.sub and bool(sub) and found.by == sub)
    return StopDecision(refusal, found, not refusal and not own and roles.can_manage(role), chat, now)


def moved(decision: StopDecision) -> bool:
    """Whether what runs on the chat changed since ``decision`` was read. No
    await: read right before the act."""
    return bool(decision.chat) and turn_holder.live(decision.chat) != decision.now


async def refuse(conn: DashboardHost, chat_id: str | None, sentence: str,
                 found: turn_holder.Holder | None) -> None:
    """A refused Stop or driving frame: its sentence and whose turn runs, in a
    frame of its own that ends nothing on the page (``turn_refused``)."""
    await conn._send({"type": wire.TURN_REFUSED, "chat_id": chat_id or "", "message": sentence,
                      "turn_for": turn_holder.line(found)})


#: Driving frames whose handler acts on the chat this connection is on,
#: whatever chat the frame names: they are judged there.
ACTS_ON_BOUND = frozenset({wire.IN_IMPLEMENT_PLAN, wire.IN_COMPACT_CONTEXT, wire.IN_SWITCH_ENGINE})

#: A frame of ``ACTS_ON_BOUND`` that names another chat than this
#: connection's.
OTHER_CHAT = "This is for a chat this connection is not on. Reopen the chat and try again."


async def refused(conn: DashboardHost, spec: wire.Inbound, msg: dict) -> bool:
    """A frame that drives the chat while another person's turn runs there:
    answered with the turn's sentence (``refuse``), True. It is judged on the
    chat its handler acts on, so a frame of ``ACTS_ON_BOUND`` that names
    another chat is refused first, a frame with a rule of its own too.
    Frames with a rule of their own (``OWN_RULE``) and frames that drive
    nothing pass."""
    kind = msg.get("type")
    if not spec.drives:
        return False
    named = msg.get("chat_id") or ""
    if kind in ACTS_ON_BOUND and named and conn.chat_id and named != conn.chat_id:
        await refuse(conn, named, OTHER_CHAT, None)
        return True
    if kind in OWN_RULE:
        return False
    if kind in ACTS_ON_BOUND:
        chat_id = conn.chat_id
    else:
        chat_id = named or conn.chat_id
    found = await holder(conn, chat_id)
    sentence = turn_holder.drive_refusal(found, conn.user_sub or "")
    if sentence:
        await refuse(conn, chat_id, sentence, found)
    return bool(sentence)


#: A press refused because another starter holds the chat.
PRESS_BUSY = "This chat is busy. Please wait until the agent has finished, then try again."


async def claim_for_press(conn: DashboardHost, chat_id: str) -> tuple[tuple | None, str]:
    """A press's own turn holds the chat's claim for its person from before
    its row is written to its turn's start, as a typed send does, and asks
    the rule under it: ``((queue, claim), "")``, or ``(None, why)`` with
    nothing held. A read that fails under the claim, or a cancel, holds
    nothing past it."""
    from core.events import input_queue
    q = await input_queue.loaded(chat_id)
    claim = q.try_claim(conn.user_sub or "")
    try:
        said = await drive_refusal(conn, chat_id)
    except BaseException:
        q.release(claim)
        raise
    if claim is None or said:
        q.release(claim)
        return None, said or PRESS_BUSY
    return (q, claim), ""


def release_framed(msg: dict) -> None:
    """Give back the claim a press's framed turn holds (``claim_for_press``),
    once its turn started or did not; a second release changes nothing."""
    held = msg.get("_framed_claim")
    if held is not None:
        held[0].release(held[1])


# -- an engine switch under a waiting card ------------------------------------------------

#: The chat's line after a switch that closed a question with its turn.
QUESTION_CLOSED = "The engine was changed. This question was not answered."
#: Why a switch waits for the chat's session to end.
STILL_ACTIVE = "The session is still active. You can switch engines once it has ended."


def card_of(pump) -> str:
    """The card a running pump shows a person (a tool's approval, a question
    or a plan review): its request id, "" for none."""
    if pump is None or pump.is_done:
        return ""
    return str((pump._permission_active or {}).get("request_id") or "")


async def switch_hold(conn: DashboardHost, chat: dict) -> tuple[str, str, bool | None]:
    """What holds an engine switch of ``chat`` now: why it may not ("" when it
    may), the card of the turn it stopped, and whether the page reads the
    session as live. A turn that waits on a card is stopped as a Stop stops
    it, by those who may stop it (``stop_under_card``); anything else that
    holds the chat answers as before."""
    from core.events.stream_pump import _active_pumps
    from ws.dashboard import chat_process_alive
    held = turn_holder.taken(chat, turn_holder.HOLDS_A_SWITCH)
    if (conn._warmup_task and not conn._warmup_task.done()) or held not in ("", turn_holder.PUMP_RUNS):
        return "The chat is still getting ready. Try again in a moment.", "", None
    card = card_of(_active_pumps.get(chat["id"])) if held or conn.streaming else ""
    if card:
        return await stop_under_card(conn, chat["id"], card), card, True
    if conn.streaming or held:
        return "Finish or stop the current turn before switching engines.", "", True
    if await chat_process_alive(chat):
        return STILL_ACTIVE, "", True
    return "", "", None


async def stop_under_card(conn: DashboardHost, chat_id: str, card: str) -> str:
    """A switch's stop of the turn that waits on ``card``: the Stop's rule,
    then, with no await between, the card read again and the one stop
    (``chat_rebuild.stop_running_turn``, which denies the card first). Why it
    may not, "" once stopped."""
    from core.events.stream_pump import _active_pumps
    from core.session import chat_rebuild
    decision = await stop_decision(conn, chat_id)
    if decision.refusal:
        return decision.refusal
    pump = _active_pumps.get(chat_id)
    if moved(decision) or pump is None or card_of(pump) != card:
        return "Finish or stop the current turn before switching engines."
    # The person ends the turn that waits on the card, through the Stop's
    # rule, to switch the engine: a person's Stop of that turn.
    await chat_rebuild.stop_running_turn(pump.session_id, by=chat_rebuild.STOP_BY_PERSON)
    return ""


async def close_for_switch(chat: dict) -> bool:
    """The switch's teardown of the chat's session, whatever its link; False
    when the close raised."""
    from core.session import chat_rebuild
    try:
        await chat_rebuild.close_chat_session(chat, reason="engine_switch", require_idle=False, lock=False,
                                              drop_away=True, unheld_too=True)
    except Exception:  # noqa: BLE001  # a dead session's teardown goes on; a stopped one's is refused
        logger.warning("switch: the close failed for chat=%s", chat.get("id"), exc_info=True)
        return False
    return True


async def after_the_close(chat: dict, closed: bool) -> str:
    """Why a switch that stopped a turn under a card may not bind the new
    engine: its close raised, or its session still runs."""
    from ws.dashboard import chat_process_alive
    if not closed:
        return "The chat changed while switching. Try again."
    return STILL_ACTIVE if await chat_process_alive(chat) else ""
