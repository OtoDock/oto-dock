"""Words into a chat's turn, typed or spoken: one door, one steer, one hand-over.

A person's message reaches a chat whose turn runs the same way whether they
typed it or said it: the door asks whether they may drive the chat now
(``door``), the words go into the running turn where the engine takes them
(``steer_into``), and otherwise they wait in the chat's queue and go next
(``hand_over``). A phone call's own words go only into the call's own turn.

What differs by road stays with its caller: the typed send answers on its
socket (``DashboardConnection._on_chat``), the voice speaks its answer
(``ws/duplex_attach.py``), a call hands its words to its own turn
(``ws/phone.py``, ``ws/phone_attach.py``). Spoken words never make the
platform end the running turn early (``stop_and_send`` is the typed road's
alone).

Nothing here reads a socket: what lives in ``ws/`` reaches it through the
hand (``Hand.conn``, ``Hand.told``) and the caller's ``prepare``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.background import spawn
from core.events import input_queue
from core.session import session_kind, turn_holder
from storage import database as task_store
from storage.pg import run_db

if TYPE_CHECKING:
    from core.events.common_events import TurnInput
    from core.events.stream_pump import ChatStreamPump
    from core.execution_layer import ExecutionLayer

logger = logging.getLogger("otodock")

STEERED, WAITS, REFUSED, FULL, AGAIN = "steered", "waits", "refused", "full", "again"

#: What a refused spoken message hears for every refusal of the rule (a run
#: they may not continue, a pool chat's tier, an outside person, a call's
#: chat, a person who lost the chat): the page keeps the written sentence.
SPOKEN_REFUSED = "You cannot send messages to this chat."
#: A message past the chat's 64 waiting messages.
FULL_TYPED = "Too many messages are waiting. Send it again when the agent has finished."
FULL_SPOKEN = "Too many messages are waiting. Say it again when the agent has finished."
#: What a caller hears for words said on a line whose person may no longer
#: open the chat (a call that acts for a person asks at each utterance).
LINE_GONE = "Sorry, this line is no longer available."
DELETED = "This chat was deleted."
ACCESS_DENIED = "Access denied"
RUN_NOT_FOUND = "Task run not found"


@dataclass(frozen=True)
class Hand:
    """Who hands words to a chat: a person (``sub``) typing or speaking, or a
    phone call (``call``: the call's own pump, whose words only the call
    sends; ``sub`` then names the person the call acts for, "" none)."""

    sub: str = ""
    spoken: bool = False
    call: object | None = None
    origin_conn: str = ""          # the dashboard connection the words came from
    conn: Any = None               # its object, which the queue's delivery may drive as the person
    user: dict | None = None       # the connection's user row, for a role read off it
    told: Any = None               # where "told once" of another person's work is kept (``told_of_work``)
    layer: Any = None              # the layer the caller holds, asked only when it holds the pump's session


@dataclass(frozen=True)
class Refusal:
    """Why a hand may not drive a chat now: the written sentence, its spoken
    form, the page's line of another person's turn, and whether the person
    may no longer open the chat at all (``lost``: the voice ends its
    conversation on it)."""

    sentence: str
    say: str = ""
    turn_for: dict | None = None
    lost: bool = False


@dataclass
class Answer:
    outcome: str
    sentence: str = ""             # REFUSED, FULL: what the person reads ("" when the caller already answered)
    say: str = ""                  # REFUSED, FULL: what a speaker hears
    turn_for: dict | None = None   # REFUSED by another person's turn: the page's line
    lost: bool = False
    queued: input_queue.QueuedInput | None = None
    index: int = -1


def _refused(sentence: str, say: str = "", **kw) -> Refusal:
    return Refusal(sentence, say or SPOKEN_REFUSED, **kw)


async def door(chat_id: str, hand: Hand) -> Refusal | None:
    """Whether ``hand`` may drive ``chat_id`` with words now, read now, every
    time, for every road that hands words to a turn. None when it may.

    A call's words pass: they go only into the call's own turn. A call that
    acts for a person asks only whether that person may still open the chat.
    A person is asked, in order: the chat being deleted; the person and
    their access, read now (``lost``); the placement lock (not on a task
    run's chat); a task run's chat whose run is gone; the rule every door
    asks (``visibility.drive_refusal``, with the role read now); another
    person's turn on a shared chat; another person's background work the
    words would end, told once per hand."""
    if hand.call is not None and not hand.sub:
        return None
    if input_queue.deleting(chat_id):
        return _refused(DELETED, DELETED)
    chat = await run_db(task_store.get_chat, chat_id) if chat_id else None
    if not chat:
        return _refused(DELETED, DELETED)
    if not await run_db(_may_open, hand.sub, chat):
        return _refused(ACCESS_DENIED, LINE_GONE if hand.call is not None else SPOKEN_REFUSED, lost=True)
    if hand.call is not None:
        return None
    task_chat = session_kind.is_task_chat_id(chat_id)
    if not task_chat:
        from services.remote import chat_move
        lock = await run_db(chat_move.lock_sentence, chat, hand.sub)
        if lock:
            return _refused(lock, lock)
    rule = await run_db(_rule, chat, hand, task_chat)
    if rule:
        return _refused(rule)
    agent_chat = {**chat, "agent": chat.get("agent") or ""}
    found = await turn_holder.holder(agent_chat)
    written = turn_holder.send_refusal(found, hand.sub)
    if written:
        return Refusal(written, turn_holder.speak_refusal(found, hand.sub), turn_for=turn_holder.line(found))
    work = await _work_line(agent_chat, hand)
    if work:
        return Refusal(*work)
    return None


def _may_open(sub: str, chat: dict) -> bool:
    """The person, read now, may open the chat. Synchronous: the DB executor."""
    from auth.providers import user_context_for_sub
    from core.session.visibility import can_access_chat
    context = user_context_for_sub(sub) if sub else None
    return context is not None and can_access_chat(context, chat)


def _rule(chat: dict, hand: Hand, task_chat: bool) -> str:
    """A task run's chat whose run is gone, then the rule every door asks,
    with the person's role read now. Synchronous: the DB executor."""
    from auth.providers import acting_role_of
    from core.session.visibility import drive_refusal
    agent = chat.get("agent") or ""
    if task_chat:
        run = task_store.get_run(session_kind.run_id_of_chat(chat["id"]))
        if not run:
            return RUN_NOT_FOUND
        agent = agent or (run.get("agent") or "")
    role = acting_role_of(hand.sub, agent, fallback_user=hand.user)
    return drive_refusal({**chat, "agent": agent}, hand.sub or "", role)


async def _work_line(chat: dict, hand: Hand) -> tuple[str, str] | None:
    """What the words meet on a shared chat whose idle session still runs
    another person's background work, which a turn of theirs would end: the
    written and the spoken sentence, None when they end none. A person who
    may stop the work is told once (on ``hand.told``), and may then send."""
    from auth.providers import acting_role_of
    from core.session import visibility
    now = turn_holder.background_work(chat)
    if now is None or not await run_db(visibility.judged, chat):
        return None
    role = await run_db(acting_role_of, hand.sub, chat.get("agent") or "", fallback_user=hand.user)
    found, said = await run_db(turn_holder.work_in_the_way, chat, now, hand.sub, role)
    if found is None:
        return None
    if said:
        return said, turn_holder.work_refusal(found, hand.sub, role, spoken=True)
    told = hand.told
    if told is not None and getattr(told, "told_of_work", None) == now.token:
        told.told_of_work = None
        return None
    if told is not None:
        told.told_of_work = now.token
    return turn_holder.work_warning(found), turn_holder.work_warning(found, spoken=True)


async def serves(session_id: str, chat: dict, hand: Hand) -> bool:
    """Whether the live session ``session_id`` of ``chat`` acts for the hand:
    always on a chat that is not judged (``visibility.judged``), else the
    person it serves (``spender.session_serves``). A judged chat's session
    with no id carries nothing."""
    from core.config import spender
    from core.session import visibility
    if not await run_db(visibility.judged, chat):
        return True
    if not session_id:
        return False
    facts = await run_db(spender.serving_facts, session_id, hand.sub)
    return spender.session_serves(session_id, chat, hand.sub, facts)


async def is_lane(pump) -> bool:
    """Whether the running turn's chat is a delegated lane's, steered by role
    (``runs_for_nobody``): its row is read only for a session in a mode no
    person picks."""
    from core.session.session_state import runs_for_nobody
    if not runs_for_nobody(pump.session_id, pump.chat_id):
        return False
    return (await run_db(task_store.get_chat, pump.chat_id) or {}).get("origin") == "delegated"


def layer_of(pump, hand: Hand) -> ExecutionLayer | None:
    """The layer that holds the pump's session (``find_layer_for_session``),
    else the caller's own when that one holds it; never another session's."""
    from core.session.session_manager import find_layer_for_session
    sid = getattr(pump, "session_id", "") or ""
    layer = find_layer_for_session(sid)
    if layer is None and hand.layer is not None and sid:
        try:
            if hand.layer.owns_session(sid):
                layer = hand.layer
        except Exception:  # noqa: BLE001  # a layer that cannot answer holds nothing
            layer = None
    return layer


def steerable(pump, item: TurnInput, hand: Hand, *, lane: bool) -> bool:
    """Whether words may go INTO ``pump``'s running turn: a pump whose kind
    takes a steer (a dashboard turn, a task run), or the call's own pump for
    the call's words; not a turn whose session a close waits to take at its
    end (``input_queue.close_waits``: the words wait and start the next
    session); not a turn of nobody (``runs_for_nobody``, the lane flag read
    as ``is_lane`` reads it); an engine that steers; no photo on an engine
    that takes photos only with a turn; and no recording on a session that
    listens (``hears_recording``): its send decides what the engine hears.
    A parked card or question is the engine's own refusal."""
    from core.session.session_state import runs_for_nobody
    if hand.call is not None:
        if pump is not hand.call:
            return False
    elif getattr(pump, "source_type", session_kind.DASHBOARD.source_type) \
            not in session_kind.STEERABLE_SOURCE_TYPES:
        return False
    elif input_queue.close_waits(getattr(pump, "chat_id", "") or ""):
        return False
    sid = getattr(pump, "session_id", "") or ""
    if not sid or (hand.call is None and runs_for_nobody(sid, getattr(pump, "chat_id", ""), lane=lane)):
        return False
    layer = layer_of(pump, hand)
    if layer is None:
        return False
    try:
        behaviour = layer.capabilities_for(sid).behaviour
    except ValueError:
        return True
    if item.images and behaviour.attach_images_inline:
        return False
    files = getattr(item, "files", None)
    if files and layer.hears_recording(sid, files):
        return False
    return bool(behaviour.supports_steer)


async def steer_into(pump, hand: Hand, item: TurnInput, *, behind: Callable[[], bool] = lambda: False,
                     lane: bool | None = None) -> bool:
    """The steer itself: into the running turn of ``pump`` when it takes a
    steer for this hand and nothing earlier of the same hand waits
    (``behind``), on the session's own layer. True when the engine took it.
    The record is the caller's (a person's row, a press's own)."""
    if pump is None or pump.is_done:
        return False
    if lane is None:
        lane = await is_lane(pump)
    if not steerable(pump, item, hand, lane=lane):
        return False
    if hand.call is None:
        chat = await run_db(task_store.get_chat, pump.chat_id) or {"id": pump.chat_id}
        if not await serves(pump.session_id, chat, hand):
            return False
    layer = layer_of(pump, hand)
    if layer is None or behind() or pump.is_done:
        return False
    return bool(await layer.steer(pump.session_id, item.cli_text))


async def hand_over(pump, hand: Hand, prepare: Callable[[], Awaitable[TurnInput | None]], *,
                    chat_id: str = "", queue_id: str = "", queue_only: bool = False,
                    view_chat_id: str = "", serves_hand: Callable[[], Awaitable[bool]] | None = None,
                    on_end: Callable[[str, Any, str], None] | None = None, door_asked: bool = False) -> Answer:
    """Words for a chat whose turn runs (``pump``) or whose next turn
    another starter brings up (``pump`` None: they wait). A typed re-send is
    answered once before the door (``AGAIN``); the door; the words prepared
    (None: the caller answered already); steered into the running turn when
    it acts for the hand, else they wait in the chat's queue, the turn noted
    as cut by a person, and a typed message's stop-and-send fired.
    ``serves_hand``: whether the running turn acts for the hand (default:
    the pump's session serves it). ``on_end``: the waiting words' one
    ending (``QueuedInput.on_end``). ``door_asked``: the caller asked the
    door for these very words already (asked again, a warning told once
    would read as told)."""
    cid = chat_id or (pump.chat_id if pump is not None else "")
    q = await input_queue.loaded(cid)
    if hand.spoken:
        queue_id = input_queue.mint_queue_id()
    else:
        queue_id = queue_id or input_queue.mint_queue_id()
        waiting = q.find(queue_id)
        if waiting is not None and waiting.author_sub == hand.sub:
            input_queue.announce_queued(waiting, q.index_of(queue_id))
            return Answer(AGAIN)
        if waiting is not None:
            # Another person's waiting id: the steer takes its own, so its
            # accept never deletes their row.
            queue_id = input_queue.mint_queue_id()
        if queue_id in q.accepted:
            return Answer(AGAIN)
    refusal = None if door_asked else await door(cid, hand)
    if refusal is not None:
        return Answer(REFUSED, refusal.sentence, refusal.say, refusal.turn_for, refusal.lost)
    item = await prepare()
    if item is None:
        return Answer(REFUSED)
    qi = input_queue.QueuedInput(queue_id=queue_id, chat_id=cid, author_sub=hand.sub, item=item,
                                 origin_conn=hand.origin_conn, conn=hand.conn, view_chat_id=view_chat_id)
    theirs = False
    if pump is not None and not pump.is_done:
        if serves_hand is not None:
            theirs = await serves_hand()
        else:
            chat = await run_db(task_store.get_chat, cid) or {"id": cid}
            theirs = await serves(pump.session_id, chat, hand)
    steered = False
    if pump is not None and not queue_only and theirs:
        sub = hand.sub
        steered = await steer_into(pump, hand, item, behind=lambda: bool(q.of(sub)))
    if not steered and theirs and pump is not None and pump.session_id:
        from core.session import session_events
        session_events.note_user_message(pump.session_id)
    if steered:
        q.accepted.append(queue_id)
        if not pump.record_steer(qi):
            await input_queue.record_steer_late(cid, qi, pump)
        return Answer(STEERED, queued=qi)
    status, queued, idx = await q.add(queue_id, hand.sub, item, origin_conn=hand.origin_conn, conn=hand.conn,
                                      view_chat_id=view_chat_id, on_end=on_end)
    if status == input_queue.FULL:
        return Answer(FULL, FULL_TYPED, FULL_SPOKEN)
    if queued is not None:
        input_queue.announce_queued(queued, idx)
    from core import drain
    if pump is None or pump.is_done:
        input_queue.arm(cid)
    elif (status == input_queue.QUEUED and not queue_only and theirs and not hand.spoken
          and not drain.holding()):
        stop_and_send(pump, hand)
    return Answer(WAITS, queued=queued, index=idx)


def stop_and_send(pump, hand: Hand) -> None:
    """A typed message queued onto a busy turn: a graceful stop-and-send.

    Fires only on pumps whose end delivers the message at once
    (``stop_and_send`` flags present): those ``_start_new_stream`` owns (its
    producer drains the chat's queue) and a turn the engine started by itself
    (``wake_capture``: its pump's end hands the queue on). Foreign producers
    (task runs, meetings, voice turns, delegate-result echoes, recovery
    adopts) never drain typed messages, so interrupting them would destroy
    the turn for nothing. The layer call is graceful only
    (``interrupt_for_queued``): no kill, no watchdog, background work
    survives, and a turn that ignores it degrades to delivery at its end.
    Never for spoken words: the platform does not end a turn early for them.
    Never while a close waits for the turn's end (a team switch's,
    ``input_queue.close_waits``): that answer runs to its end."""
    flags = getattr(pump, "stop_and_send", None)
    if hand.spoken or flags is None or flags["fired"] or input_queue.close_waits(pump.chat_id):
        return
    layer = layer_of(pump, hand)
    if layer is None:
        return
    flags["fired"] = True
    spawn(_fire_stop_and_send(pump, flags, layer), name="fire_stop_and_send", owner="chat_steer")


async def _fire_stop_and_send(pump: ChatStreamPump, flags: dict, layer: ExecutionLayer) -> None:
    from core.events.stream_pump import _active_pumps
    # Read again: the producer may have taken the queue already (the
    # interrupt would land on the turn delivering this very message), the
    # person may have cancelled it, or the pump may have been superseded.
    # Every no-fire path unlatches, so a later typed message can fire.
    if ((not input_queue.peek(pump.chat_id) and not pump.message_queue)
            or _active_pumps.get(pump.chat_id) is not pump):
        flags["fired"] = False
        return
    try:
        if await layer.interrupt_for_queued(pump.session_id):
            flags["note"] = True
            # The interrupt answers a parked card with no: the pump's slot
            # goes too, or the next turn's card waits behind a dead one.
            pump.clear_permission_state()
            logger.info("stop-and-send: graceful interrupt fired for chat=%s", pump.chat_id[:8])
        else:
            flags["fired"] = False
    except Exception:  # noqa: BLE001  # a failed interrupt falls back to the plain stop
        flags["fired"] = False
        logger.warning("stop-and-send: interrupt attempt failed", exc_info=True)


def heard_note(barge_in_chars: int | None, interrupted: bool) -> str:
    """The note the words after a talk-over carry in what the engine reads
    (never in their row): how much of the cut reply the person heard. ""
    when nothing was cut."""
    if not (interrupted or barge_in_chars):
        return ""
    heard = f"; they heard only the first {barge_in_chars} characters" if barge_in_chars else ""
    return f"[The user interrupted your previous spoken reply{heard} — they did not hear the rest.]"
