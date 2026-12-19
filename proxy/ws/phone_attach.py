"""An outbound call that runs inside the caller's own chat.

The daemon's per-call socket presents a grant (``services/phone/
in_session_calls.py``) at its warmup instead of asking for a session of its
own: the call attaches to the chat's live session and runs as ONE call
turn, a pump that lives for the whole call. The chat's queue sees a live
pump, so a message typed meanwhile waits and is delivered at the call's
end; the pump is of the phone kind, which only the call's own words steer.

Each daemon utterance is one engine turn on the chat's session: the
person's words land as a user row prefixed ``Phone (<number>):`` (the
``queue_turn`` accept writes the row and echoes the bubble to the chat's
viewers), the reply streams back as the ``/ws/phone`` frames the daemon
already speaks, and the pump's turn boundary becomes that turn's ``done``.
A ``system`` utterance (the opening prompt, the resume note) writes no row.
The first utterance waits for the chat's current turn to end (the make_call
turn is usually still finishing) in its own task, so the socket keeps
reading meanwhile. After it, each utterance is handed over in order, off the
socket: the person the call acts for is read again, then the words go into
the running engine turn when it takes them and nothing earlier waits, else
onto the pump's producer. A talk-over cuts only the voice (``abort``).
The attach never closes the chat's session nor releases its slot: the
session is the chat's, the call only borrows it.

The person is never left on a silent line. An engine error in ONE turn is
that turn's: the daemon gets the error frame (its client says so, as on any
call) and the pump goes on; a session that died, a chat stopped or deleted
and a first claim that never came END the attach, and the end is told: the
proxy closes the call's socket (the daemon's client marks the attach lost
and the pipeline hangs up with its apology) and leaves the chat a durable
note for its next turn. A proxy restart ends the attach with its socket
alone: the daemon's client notices, and no note is left. The daemon sends a resume note
(``system``, ``resume``) on every end path it owns and closes; a socket that
ends without one makes the producer send a short note itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from core import background
from storage import database as task_store
from ws import wire_events as wire

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from core.events.stream_pump import ChatStreamPump
    from core.execution_layer import ExecutionLayer

logger = logging.getLogger("otodock")

#: How long the first utterance waits for the chat's turn to end (the
#: daemon's opening wait is longer); later utterances never wait here.
FIRST_CLAIM_WAIT_S = 60.0
DEAD_LINE = "The chat's session is not running; the call cannot run in it."
FALLBACK_RESUME_NOTE = (
    "[The phone call ended; the line is closed. You are back in the text chat: the "
    "phone rules no longer apply. Summarise the call's outcome for the user in one "
    "or two sentences and continue your task.]")
TERMINATED_NOTE = (
    "[The phone call that ran in this chat was cut short: {why}. The line was closed "
    "with an apology to the person. You are back in the text chat: the phone rules "
    "no longer apply. Tell the user the call did not finish and continue your task.]")
_IN_SESSION_CONTEXT = (
    "You are now on a live phone call inside this chat. The person's words arrive as "
    "messages prefixed \"Phone (<number>):\"; answer each as speech, one to three short "
    "sentences, in their language. Messages the user types meanwhile wait until the "
    "call ends. Avoid slow tools: the line is silent while you work. The question rule "
    "above does not apply on this call: no agent placed it for you, so neither the "
    "ask_initiating_agent tool nor a [QUESTION:] line reaches anyone. Decide from what "
    "you know.")


@dataclass
class _TurnOutcome:
    saw_done: bool = False
    error: str = ""


@dataclass
class CallAttach:
    """One in-session call: the chat, its session and the long-lived pump."""

    grant: str
    chat_id: str
    session_id: str
    agent: str
    sub: str
    number: str
    layer: ExecutionLayer
    send: Callable[[dict], Awaitable[None]]           # a frame to the daemon
    close: Callable[[], Awaitable[None]] | None = None  # end the daemon's socket
    context_text: str = ""
    utterances: asyncio.Queue = field(default_factory=asyncio.Queue)
    turns: deque = field(default_factory=deque)   # turn ids in engine order
    pump: ChatStreamPump | None = None
    producer: asyncio.Task | None = None
    forward_task: asyncio.Task | None = None
    start_task: asyncio.Task | None = None
    turn_task: asyncio.Task | None = None
    started: bool = False
    context_injected: bool = False
    interrupted_last_turn: bool = False
    # The newest utterance received, from the moment its frame arrives (a
    # talk-over that names it is answered at once), and the turns a talk-over
    # cut: each got its ``done``, its later frames are dropped, and its
    # engine turn's end pops it with no second ``done``.
    open_turn: int | None = None
    cut_turns: set = field(default_factory=set)
    # The person's words handed over one at a time, off the socket: into the
    # running engine turn when it takes them, else onto ``utterances``.
    steers: asyncio.Queue = field(default_factory=asyncio.Queue)
    steer_task: asyncio.Task | None = None
    steer_labels: dict = field(default_factory=dict)   # queue id → the turn it answers
    resume_seen: bool = False
    ended: bool = False               # the daemon's socket is gone
    dead: bool = False                # the attach ended under a live call
    terminate_reason: str = ""        # why, when the producer ended it


_attaches: dict[str, CallAttach] = {}    # chat id → the live attach


def live_for_chat(chat_id: str) -> CallAttach | None:
    return _attaches.get(chat_id)


async def begin(msg: dict, send, close=None) -> CallAttach | str:
    """The daemon's warmup with a grant: the attach, or a refusal line."""
    from core import drain
    from services.phone import call_control, in_session_calls
    if drain.holding():
        # The grant is kept: the agent may place the call again after the update.
        return drain.refusal("OtoDock is updating. Place the call again in a few minutes.")
    agent = str(msg.get("model") or "")
    session_id = str(msg.get("attach_session_id") or "")
    grant = str(msg.get("attach_grant") or "")
    g = in_session_calls.claim(grant, agent=agent, session_id=session_id)
    if g is None:
        return "The call's grant is unknown or expired."
    live = _attaches.get(g.chat_id)
    if live is not None and not live.ended:
        return in_session_calls.BUSY_LINE
    chat = await asyncio.to_thread(task_store.get_chat, g.chat_id)
    if not chat or (chat.get("session_id") or "") != session_id:
        in_session_calls.release(grant)
        return "The chat moved to another session; the call cannot run in it."
    from services.remote import chat_move
    lock = await asyncio.to_thread(chat_move.lock_sentence, chat, g.user_sub)
    if lock:
        in_session_calls.release(grant)
        return lock
    layer = await _live_layer(chat, g.user_sub, agent, session_id)
    if layer is None:
        in_session_calls.release(grant)
        return DEAD_LINE
    number = str(msg.get("caller_phone") or g.phone_number or "")
    attach = CallAttach(
        grant=grant, chat_id=g.chat_id, session_id=session_id, agent=agent,
        sub=g.user_sub, number=number, layer=layer, send=send, close=close,
        context_text=await asyncio.to_thread(
            _context_text, str(msg.get("phone_route_id") or ""),
            bool(msg.get("transfer", True))),
    )
    _attaches[g.chat_id] = attach
    call_control.bind(session_id, send, ask_back=False)
    logger.info(
        "phone attach: call in chat=%s session=%s "
        "agent=%s", g.chat_id[:8], session_id[:8], agent)
    return attach


async def _chat_layer(chat: dict, sub: str, agent: str) -> ExecutionLayer:
    """The chat's layer as every chat door reads it (``layer_for_chat``,
    with the role, in one store job)."""
    from storage.pg import run_db
    from ws.dashboard import _role_and_layer
    _role, layer = await run_db(_role_and_layer, sub, agent, chat)
    return layer


async def _live_layer(chat: dict, sub: str, agent: str, sid: str) -> ExecutionLayer | None:
    """The chat's layer while its session answers there, else None. A machine
    that reconnects is waited for on the session's holder, and the layer read
    before it is the chat's after it too (``layer_for_chat`` names a
    reconnecting compute machine's)."""
    from core.session.session_manager import wait_reconnect
    try:
        layer = await _chat_layer(chat, sub, agent)
        if await layer.is_session_alive(sid):
            return layer
        return layer if await wait_reconnect(sid) and await layer.is_session_alive(sid) else None
    except Exception:  # noqa: BLE001  # a layer that cannot be read or probed reads as not alive
        logger.warning("phone attach: no live layer for session %s", sid[:8], exc_info=True)
        return None


def _context_text(route_id: str, can_transfer: bool = True) -> str:
    """The call context the chat's session lacks (its prompt is the
    dashboard's): the outbound rules, the call tools with the route's
    targets (only on a line that can hand the caller over), and the
    in-session lines."""
    from adapters.phone import OUTBOUND, PhoneAdapter, call_tools_block
    from storage.phone import phone_route_store
    targets: list[dict] = []
    if route_id and can_transfer:
        route = phone_route_store.get_route(route_id) or {}
        targets = [t for t in (route.get("transfer_targets") or []) if isinstance(t, dict)]
    return "\n".join([
        PhoneAdapter.get_phone_context(OUTBOUND).strip(),
        call_tools_block(ask_back=False, transfer_targets=targets).strip(),
        _IN_SESSION_CONTEXT,
    ])


def _build_prompt(attach: CallAttach, text: str, barge_in_chars: int | None, *,
                  steered: bool = False) -> str:
    """What the engine reads of an utterance: the call's context the first
    time, and the note of what the person heard of a cut reply (``steered``:
    words into the running turn, which carry no history rewrite, so the note
    rides every engine's text)."""
    from core.events import chat_steer
    parts: list[str] = []
    if not attach.context_injected:
        parts.append(f"<system-reminder>\n{attach.context_text}\n</system-reminder>")
        attach.context_injected = True
    note = chat_steer.heard_note(barge_in_chars, attach.interrupted_last_turn)
    if note and not steered:
        # An engine that rebuilds its history from the DB gets the precise
        # annotation through the kwarg; the others need the note in text.
        if attach.layer.capabilities_for(attach.session_id).behaviour.rebuilds_history_from_db:
            note = ""
    if note:
        parts.append(note)
    attach.interrupted_last_turn = False
    parts.append(text)
    return "\n\n".join(parts)


async def utterance(attach: CallAttach, frame: dict) -> None:
    """A ``chat`` frame from the daemon: queued onto the call's pump (the
    first one starts it, in its own task: the socket keeps reading)."""
    turn = int(frame.get("turn") or 0)
    text = str(frame.get("prompt") or "")
    system = bool(frame.get("system"))
    resume = bool(frame.get("resume"))
    if resume:
        attach.resume_seen = True
    if attach.dead or (attach.ended and not resume):
        await _send(attach, {"type": wire.ERROR, "turn": turn,
                             "data": {"message": DEAD_LINE}})
        return
    attach.open_turn = turn
    item = (turn, text, system, frame.get("barge_in_chars"), resume)
    if not attach.started:
        attach.utterances.put_nowait(item)
        attach.started = True
        attach.start_task = background.spawn(_start_or_terminate(attach), name=attach.chat_id[:8],
                                             owner="call-attach", at_stop=background.FINISH)
        return
    # Later utterances go in order through one task, so the socket keeps
    # reading while a steer waits (the talk-over's frame included).
    attach.steers.put_nowait(item)
    if attach.steer_task is None or attach.steer_task.done():
        attach.steer_task = background.spawn(_run_steers(attach), name=attach.chat_id[:8],
                                             owner="call-steers", at_stop=background.CANCEL)


async def _run_steers(attach: CallAttach) -> None:
    while not attach.steers.empty():
        item = attach.steers.get_nowait()
        if item is None or attach.dead:
            # The call's end, after every utterance before it.
            attach.utterances.put_nowait(item)
            continue
        try:
            if await _refused(attach, item):
                continue
        except Exception as e:
            # A door that could not answer refuses: the words reach nothing,
            # and the caller hears the turn's error, as on a call of its own.
            logger.exception("phone attach: the door could not answer for an utterance")
            if item[0] not in attach.cut_turns:
                await _send(attach, {"type": wire.ERROR, "turn": item[0],
                                     "data": {"message": str(e) or "The words were not handed over."}})
            continue
        try:
            if not await _steer(attach, item):
                attach.utterances.put_nowait(item)
        except Exception:
            logger.exception("phone attach: an utterance's hand-over failed")
            attach.utterances.put_nowait(item)


async def _refused(attach: CallAttach, item: tuple) -> bool:
    """The person the call acts for read again for one utterance: a refusal
    answers the words, which reach nothing. A note the phone service wrote
    (``system``, ``resume``) asks nothing."""
    from core.events import chat_steer
    turn, _text, system, _barge_in_chars, resume = item
    if system or resume:
        return False
    hand = chat_steer.Hand(sub=attach.sub, spoken=True, call=attach.pump or attach, layer=attach.layer)
    refusal = await chat_steer.door(attach.chat_id, hand)
    if refusal is None:
        return False
    if turn not in attach.cut_turns:
        await _send(attach, {"type": wire.ERROR, "turn": turn,
                             "data": {"message": refusal.sentence, "say": refusal.say}})
    return True


async def _steer(attach: CallAttach, item: tuple) -> bool:
    """One utterance into the call's running engine turn, its door already
    asked: the words, with the call's line prefix, steered when the engine
    takes them and nothing earlier of the call waits. A note the phone
    service wrote (``system``, ``resume``) never steers. False: the
    utterance goes onto the call's queue, as before."""
    from core.events import chat_steer, input_queue
    from core.events.common_events import TurnInput
    turn, text, system, barge_in_chars, resume = item
    if system or resume:
        return False
    hand = chat_steer.Hand(sub=attach.sub, spoken=True, call=attach.pump or attach, layer=attach.layer)
    task = attach.turn_task
    if attach.pump is None or task is None or task.done() or turn in attach.cut_turns:
        return False
    line = f"Phone ({attach.number}): {text}" if attach.number else text
    injected, interrupted = attach.context_injected, attach.interrupted_last_turn
    steered_turn = TurnInput(line, cli_text=_build_prompt(attach, line, barge_in_chars, steered=True), spoken=True)
    if not await chat_steer.steer_into(attach.pump, hand, steered_turn,
                                       behind=lambda: not attach.utterances.empty(), lane=False):
        # Not taken: the queue's turn builds the engine's text again.
        attach.context_injected, attach.interrupted_last_turn = injected, interrupted
        return False
    qi = input_queue.QueuedInput(queue_id=input_queue.mint_queue_id(), chat_id=attach.chat_id,
                                 author_sub=attach.sub, item=steered_turn)
    attach.steer_labels[qi.queue_id] = turn
    if not attach.pump.record_steer(qi):
        await input_queue.record_steer_late(attach.chat_id, qi, attach.pump)
    return True


async def _start_or_terminate(attach: CallAttach) -> None:
    try:
        ok = await _start(attach)
    except Exception as e:
        logger.exception("phone attach start error: %s", e)
        ok = False
    if not ok:
        await _terminate(attach, "the chat stayed busy with its own turn")


async def _start(attach: CallAttach) -> bool:
    """Claim the chat once its current turn ends and start the one pump."""
    from core.events import input_queue
    from core.events.common_events import ERROR, PRODUCER_DONE, CommonEvent
    from core.events.pump_rows import read_scope
    from core.events.stream_pump import ChatStreamPump, _active_pumps
    from core.session import session_kind, visibility as _vis
    from core.session.session_state import get_permission_queue

    queue = input_queue.get(attach.chat_id)
    claim = await input_queue.claim_when_free(attach.chat_id, timeout=FIRST_CLAIM_WAIT_S)
    if claim is None:
        return False
    if attach.ended:
        queue.release(claim)
        return False
    event_queue: asyncio.Queue = asyncio.Queue()

    async def _produce():
        try:
            await read_scope(pump)
            await _run_call(attach, event_queue)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("phone attach producer error: %s", e)
            await event_queue.put(CommonEvent(type=ERROR, data={"message": str(e)}))
        finally:
            with contextlib.suppress(Exception):
                event_queue.put_nowait(CommonEvent(type=PRODUCER_DONE, data={}))

    producer = asyncio.create_task(_produce())
    pump = ChatStreamPump(
        chat_id=attach.chat_id,
        session_id=attach.session_id,
        producer=producer,
        event_queue=event_queue,
        perm_queue=get_permission_queue(attach.session_id),
        scope=_vis.SCOPE_AGENT,   # until ``read_scope``
        source_type=session_kind.PHONE.source_type,
    )
    pump.wake_person = attach.sub
    _active_pumps[attach.chat_id] = pump
    queue.release(claim)
    pump.start()
    attach.pump = pump
    attach.producer = producer
    attach.forward_task = background.spawn(_forward(attach, pump), name=attach.chat_id[:8],
                                           owner="call-forward", at_stop=background.CANCEL)
    return True


async def _run_call(attach: CallAttach, event_queue: asyncio.Queue) -> None:
    """The producer: every utterance an engine turn on the chat's session,
    under its lock for the whole call."""
    from core.events.common_events import DONE, QUEUE_TURN, CommonEvent
    from services.phone import call_control
    layer, sid = attach.layer, attach.session_id
    async with layer.session_lock(sid):
        while True:
            item = await attach.utterances.get()
            if item is None:
                break
            turn, text, system, barge_in_chars, resume = item
            if not system:
                # The person's words: the row the chat shows and the prompt
                # the engine gets carry the same line.
                text = f"Phone ({attach.number}): {text}" if attach.number else text
                accepted = asyncio.get_running_loop().create_future()
                await event_queue.put(CommonEvent(type=QUEUE_TURN, data={
                    "text": text, "accepted": accepted,
                }))
                await accepted
            prompt = _build_prompt(attach, text, barge_in_chars)
            attach.turns.append(turn)
            call_control.set_turn(sid, turn)
            attach.turn_task = asyncio.create_task(
                _engine_turn(layer, sid, prompt, barge_in_chars, event_queue))
            try:
                await asyncio.wait({attach.turn_task})
            except asyncio.CancelledError:
                attach.turn_task.cancel()
                raise
            finally:
                call_control.set_turn(sid, None)
            task, attach.turn_task = attach.turn_task, None
            outcome = _TurnOutcome()
            if not task.cancelled() and task.exception() is None:
                outcome = task.result()
            if outcome.error:
                # One engine turn failed: the daemon hears it for that turn
                # (its client says so and the call goes on, as on any call);
                # the pump never sees the ERROR, which would end it.
                await _send(attach, {"type": wire.ERROR, "turn": turn,
                                     "data": {"message": outcome.error}})
            if not outcome.saw_done:
                # The engine's own boundary never came (an aborted stream, an
                # error): the pump closes the turn and the daemon gets its done.
                await event_queue.put(CommonEvent(type=DONE, data={}))
            if outcome.error and not await _session_alive(layer, sid):
                # Nothing would answer the next utterance: the attach ends
                # (the forward's end terminates it) rather than the person
                # hearing an error on every turn.
                logger.warning("phone attach: session %s died under the call", sid[:8])
                attach.terminate_reason = "the chat's session stopped running"
                break
            if resume:
                break
        if attach.pump is not None:
            attach.pump.close_queue()


async def _session_alive(layer, sid: str) -> bool:
    """Whether the call's session still answers on its layer, after one
    short wait while its machine reconnects (the turn that failed was told)."""
    from core.session.session_manager import wait_reconnect
    try:
        if await layer.is_session_alive(sid):
            return True
        return await wait_reconnect(sid) and bool(await layer.is_session_alive(sid))
    except Exception:  # noqa: BLE001  # a failed liveness probe reads as not alive
        return False


async def _engine_turn(layer, sid: str, prompt: str, barge_in_chars, event_queue) -> _TurnOutcome:
    """One engine turn onto the pump: whether the engine closed it itself,
    and the error it ended on (kept off the pump)."""
    from core.events.common_events import DONE, ERROR
    outcome = _TurnOutcome()
    try:
        async for event in layer.send_message(
                sid, prompt, barge_in_chars=barge_in_chars, inject_time=True, spoken=True):
            if event.type == ERROR:
                outcome.error = str((event.data or {}).get("message") or "engine error")
                continue
            await event_queue.put(event)
            outcome.saw_done = outcome.saw_done or event.type == DONE
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001  # the engine's failure becomes the call's error, never a dead call
        outcome.error = str(e) or "engine error"
    return outcome


async def _forward(attach: CallAttach, pump) -> None:
    """The pump's items to the daemon, each stamped with the turn it belongs
    to (the producer's order); a turn boundary is that turn's ``done``."""
    from services.phone import call_control
    from ws.phone import _pump_item_to_phone_ws
    q = pump.attach()
    try:
        while True:
            item = await q.get()
            pt = item.get("pump_type", "")
            event = item.get("event") or {}
            if pt == wire.PUMP_WS_EVENT and event.get("type") == wire.STEERED:
                # The person's words this engine turn took: it answers them
                # under their turn id from here on (the head label switches),
                # and the call tools name that turn.
                new = attach.steer_labels.pop(str(event.get("queue_id") or ""), None)
                if new is not None and attach.turns:
                    attach.turns[0] = new
                    call_control.set_turn(attach.session_id, new)
                continue
            turn = attach.turns[0] if attach.turns else 0
            if pt == wire.PUMP_IS_DONE:
                if attach.turns:
                    attach.turns.popleft()
                if turn not in attach.cut_turns:
                    await _send(attach, {"type": wire.DONE, "turn": turn, "data": {}})
                continue
            if pt in wire.PUMP_TERMINAL:
                if pt == wire.PUMP_ERROR and turn not in attach.cut_turns:
                    await _send(attach, {"type": wire.ERROR, "turn": turn, "data": {
                        "message": item.get("message", "Unknown error")}})
                while attach.turns:
                    left = attach.turns.popleft()
                    if left not in attach.cut_turns:
                        await _send(attach, {"type": wire.DONE, "turn": left, "data": {}})
                break
            msg = _pump_item_to_phone_ws(item, turn)
            if msg is not None and msg.get("type") != wire.DONE and turn not in attach.cut_turns:
                await _send(attach, msg)
    except asyncio.CancelledError:
        pass
    finally:
        with contextlib.suppress(Exception):
            pump.detach(q)
        if attach.ended or attach.resume_seen:
            # The call ended its own way: the daemon's note ran (or the
            # socket's end queued ours).
            _release(attach)
        else:
            # The pump ended under a live call (a Stop, a deleted chat, a
            # session that died): the person is told and the line closes.
            await _terminate(attach, attach.terminate_reason or "the chat's turn was stopped")


async def abort(attach: CallAttach, frame: dict) -> None:
    """A talk-over: it cuts only the voice. When the frame names the open
    turn, that turn gets its ``done`` at once; its label stays in the list
    marked cut, so its later frames are dropped and its engine turn's end
    pops it with no second ``done``. The engine turn goes on, and the words
    that follow carry the note of what was heard. No engine abort, no cancel:
    a talk-over on a call never stops the chat's work."""
    turn = frame.get("turn")
    if turn is None or turn != attach.open_turn or turn in attach.cut_turns:
        return
    attach.cut_turns.add(turn)
    attach.interrupted_last_turn = True
    logger.info("phone attach: turn %s cut by a talk-over, chat=%s", turn, attach.chat_id[:8])
    await _send(attach, {"type": wire.DONE, "turn": turn, "data": {}})


async def _terminate(attach: CallAttach, why: str) -> None:
    """The attach ends under a live call. The daemon's socket closes (its
    client marks the attach lost and the pipeline hangs up with the apology),
    the chat gets a durable note for its next turn, the grant goes."""
    if attach.dead:
        return
    attach.dead = True
    from services.phone import call_control
    call_control.unbind(attach.session_id, attach.send)
    logger.warning("phone attach: chat=%s ended under the call: %s", attach.chat_id[:8], why)
    if not attach.resume_seen:
        _store_note(attach, TERMINATED_NOTE.format(why=why))
    if attach.close is not None and not attach.ended:
        with contextlib.suppress(Exception):
            await attach.close()
    _release(attach)


def _store_note(attach: CallAttach, text: str) -> None:
    """A note the chat's next turn replays (the pump is gone; a direct turn
    would race the chat's own)."""
    from core.events import chat_writer
    from core.events.stream_pump import store_chat_wake
    try:
        chat_writer.submit(
            attach.chat_id,
            functools.partial(store_chat_wake, attach.chat_id, text, attach.sub),
            label="phone_attach_note",
        )
    except RuntimeError as e:
        logger.warning("phone attach: the chat's note was not stored: %s", e)


def end(attach: CallAttach) -> None:
    """The daemon's socket is gone. A pump that runs finishes its queue (the
    resume note the daemon sent, or a note of our own) and exits; nothing of
    the chat's session is closed."""
    if attach.ended:
        return
    attach.ended = True
    from services.phone import call_control
    call_control.unbind(attach.session_id, attach.send)
    if attach.start_task is not None and not attach.start_task.done() and attach.pump is None:
        # The daemon left while the chat's own turn still ran: nothing to
        # drain, and the chat learns of the call at its next turn.
        attach.start_task.cancel()
        attach.dead = True
        _store_note(attach, FALLBACK_RESUME_NOTE)
    if attach.started and not attach.dead and attach.producer is not None \
            and not attach.producer.done():
        # Behind the utterances still being handed over (the resume note the
        # daemon sent last among them), never ahead.
        tail = attach.steers if attach.steer_task is not None and not attach.steer_task.done() \
            else attach.utterances
        if not attach.resume_seen:
            tail.put_nowait((0, FALLBACK_RESUME_NOTE, True, None, True))
        tail.put_nowait(None)
    else:
        _release(attach)


def _release(attach: CallAttach) -> None:
    from services.phone import in_session_calls
    in_session_calls.release(attach.grant)
    if _attaches.get(attach.chat_id) is attach:
        _attaches.pop(attach.chat_id, None)


async def _send(attach: CallAttach, payload: dict) -> None:
    if attach.ended:
        return
    with contextlib.suppress(Exception):
        await attach.send(payload)


def reset() -> None:
    """Tests only."""
    _attaches.clear()


__all__ = ["CallAttach", "begin", "utterance", "abort", "end", "live_for_chat",
           "FIRST_CLAIM_WAIT_S", "DEAD_LINE", "FALLBACK_RESUME_NOTE", "TERMINATED_NOTE"]
