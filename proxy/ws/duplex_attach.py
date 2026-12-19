"""Full-duplex chat voice — the chat-attach layer.

Runs the LLM half of a duplex session: daemon ``utterance`` frames become
the person's messages in the bridge's chat (any execution layer), the reply
streams back as ``text``/``tool_start``/``tool_end``/``done`` frames (the
exact ``/ws/phone`` vocabulary — the daemon reuses its proven per-turn
routing), and ``abort_turn`` is the talk-over.

- **Spoken words are typed words** (``core/events/chat_steer.py``): each
  utterance asks the one door a typed message asks, read then; it goes into
  the running turn where the engine takes it, else it waits in the chat's
  queue as a typed message waits and goes next. Spoken words never make the
  platform end a turn early. Utterances are handed over one at a time, in
  order, off the socket's loop (``receive_utterance``), so a talk-over is
  answered while a hand-over waits.
- **The open turn** is the newest utterance from the moment its frame
  arrives. A talk-over that names it ends that turn for the phone service
  with its ``done`` and stops the forward of the cut reply; nothing goes
  upstream: no engine abort, no cancel, no Escape into a terminal, no Stop.
  The duplex path never stamps ``last_turn_aborted``.
- **What was heard**: the words after a talk-over carry the note
  (``chat_steer.heard_note``) in what the engine reads, never in the row; a
  new turn of the voice's own also passes ``barge_in_chars`` (Direct LLM
  annotates its own history).
- **The voice speaks from the take**: when a waiting message is taken, its
  ending (``QueuedInput.on_end``) attaches the forward to the taking pump at
  once, under the words' turn id; any other ending ends the service's turn.

The duplex context (``chat_duplex_context``) is injected as a
``<system-reminder>`` prefix on the FIRST duplex turn after each attach —
persisted session history carries it forward, so later turns need no repeat.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, NoReturn, cast

from core import placement
from core.background import CANCEL, FINISH, spawn
from core.events import chat_steer
from core.session import chat_rebuild, interactive_session, session_kind
from storage import database as task_store
from ws import wire_events as wire

if TYPE_CHECKING:
    from core.events.stream_pump import ChatStreamPump
    from core.execution_layer import ExecutionLayer

logger = logging.getLogger("otodock")

#: How long the line a person who lost the chat hears plays before their
#: conversation closes (the phone service speaks it from its own buffer).
_LOST_CHAT_CLOSE_S = 6.0


@dataclass
class _AttachState:
    """Per-bridge attach state (created on the first utterance)."""

    chat_id: str = ""
    session_id: str = ""
    agent: str = ""
    execution_path: str = ""
    layer: ExecutionLayer | None = None
    context_injected: bool = False
    interrupted_last_turn: bool = False
    # The pump WE created for the current duplex turn (never a foreign one).
    pump: ChatStreamPump | None = None
    forward_task: asyncio.Task | None = None
    # Interactive (PTY) chats: no pump to tap — replies feed from the rows
    # the transcript tailer persists (see on_interactive_batch).
    interactive: bool = False
    row_cursor: int = 0
    active_turn: int | None = None
    # Interactive turn-close gate: a `turn_open=False` batch may precede the
    # turn ever OPENING (cold PTY: the injected prompt's own echoed user row
    # persists seconds before the CLI starts responding) — closing on it sent
    # an empty `done` and the whole spoken reply was never forwarded. The
    # close edge only counts once the turn was seen open or reply output was
    # forwarded.
    turn_saw_open: bool = False
    feed_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_states: dict[str, _AttachState] = {}
# Interactive feeds: chat_id → bridge (one duplex session per chat).
_interactive_feeds: dict[str, object] = {}


def on_teardown_resume(duplex_id: str) -> bool:
    """The spoken-mode session is closing — do NOT abort an in-flight
    attached turn (exiting phone mode is not Stop; the dashboard Stop
    button owns deliberate aborts). The producer + pump keep running, so
    the turn finishes into the chat and the dashboard picks it up through
    the normal live-pump reattach. A system note rides the pump's post-turn
    drain so the agent learns the mode changed. Returns True when a live
    turn was left running."""
    st = _states.get(duplex_id)
    if st is None or st.pump is None:
        return False
    queue = getattr(st.pump, "system_queue", None)
    if queue is not None:
        queue.append(
            "System note: the user exited spoken phone mode while you were "
            "responding. The conversation continues as regular text chat — "
            "drop the spoken-style delivery from here on. If your previous "
            "reply already covered everything, confirm briefly and stop."
        )
    return True


def on_teardown_state(duplex_id: str, *, held: bool = False) -> None:
    """A closed conversation speaks nothing more: its forward and its
    terminal feed stop now. Its state goes now, or once its ordered task has
    handed over what it received (``held``)."""
    st = _states.get(duplex_id) if held else _states.pop(duplex_id, None)
    if st is None:
        return
    if st.forward_task is not None:
        st.forward_task.cancel()
    feed = _interactive_feeds.get(st.chat_id)
    if st.interactive and st.chat_id and getattr(feed, "duplex_id", None) == duplex_id:
        _interactive_feeds.pop(st.chat_id, None)


async def _engine_send(bridge, payload: dict) -> None:
    ws = bridge.engine_ws
    if ws is None or bridge.closed:
        return
    with contextlib.suppress(Exception):
        await ws.send_json(payload)


async def _resolve(bridge) -> _AttachState | str:
    """Resolve the bridge's chat to (session, layer). Returns the state or a
    refusal reason. Resolution is row/registry-only — LIVENESS is the
    new-turn chokepoint's job (``_ensure_live_session``), which also heals a
    dead process instead of refusing: voice has no warmup path, so a refusal
    here would strand the session until a dashboard typed turn healed it."""
    st = _states.get(bridge.duplex_id)
    # Interactive states have no layer — without the second clause every
    # utterance re-resolved into a FRESH state and re-injected the whole
    # duplex context prompt into the terminal.
    if st is not None and (st.layer is not None or st.interactive):
        return st

    chat = await asyncio.to_thread(task_store.get_chat, bridge.chat_id)
    if not chat:
        return "chat_not_found"
    session_id = chat.get("session_id") or ""
    if not session_id:
        return "no_session"

    # Interactive (PTY) chats take the row-feed path: replies arrive as
    # tailer-persisted rows, the utterance goes in through the PTY prompt
    # queue (visible pasted text — the CLI echoes it, the tailer persists
    # the user row, so this path never writes its own).
    from core.session import interactive_session
    if interactive_session.find_live_for_chat(bridge.chat_id) is not None:
        rows = await asyncio.to_thread(
            task_store.get_chat_messages, bridge.chat_id, 1)
        st = _AttachState(
            chat_id=bridge.chat_id,
            agent=chat.get("agent") or "",
            execution_path=chat.get("execution_path") or "",
            interactive=True,
            row_cursor=rows[-1]["id"] if rows else 0,
        )
        _states[bridge.duplex_id] = st
        if not bridge.closed:
            _interactive_feeds[bridge.chat_id] = bridge
        return st

    try:
        layer = await _chat_layer(bridge, chat)
    except RuntimeError:
        return "session_unreachable"

    st = _AttachState(
        chat_id=bridge.chat_id,
        session_id=session_id,
        agent=chat.get("agent") or "",
        execution_path=chat.get("execution_path") or "",
        layer=layer,
    )
    _states[bridge.duplex_id] = st
    return st


async def _chat_layer(bridge, chat: dict) -> ExecutionLayer:
    """The chat's layer as every chat door reads it (``layer_for_chat``,
    with the speaker's role, in one store job)."""
    from storage.pg import run_db
    from ws.dashboard import _role_and_layer
    _role, layer = await run_db(_role_and_layer, bridge.sub or "", chat.get("agent") or "", chat)
    return layer


def _build_prompt(st: _AttachState, text: str, barge_in_chars: int | None,
                  focus: str = "", *, steered: bool = False) -> str:
    """What the engine reads of spoken words (never their row): the focus
    line for this turn (the app on the user's newest screen), the spoken-mode
    context the first time, and the note of what the person heard of a cut
    reply. ``steered``: words that go into a running turn or wait for the
    next one, which carry no history rewrite, so the note rides every
    engine's text."""
    parts: list[str] = []
    if focus:
        parts.append(focus)
    if not st.context_injected:
        ctx = task_store.get_platform_setting("chat_duplex_context") or ""
        if ctx.strip():
            parts.append(f"<system-reminder>\n{ctx.strip()}\n</system-reminder>")
        st.context_injected = True
    note = chat_steer.heard_note(barge_in_chars, st.interrupted_last_turn)
    if note and not steered:
        # A new turn of the voice's own: an engine that rebuilds its history
        # from the DB gets the precise annotation through the barge_in_chars
        # kwarg; the note is for the engines that cannot rewrite their own
        # history (an unknown or empty path reads as one of those).
        from core.session.session_manager import get_layer_capabilities
        _caps = get_layer_capabilities(st.execution_path or "")
        if _caps is not None and _caps.behaviour.rebuilds_history_from_db:
            note = ""
    if note:
        parts.append(note)
    st.interrupted_last_turn = False
    parts.append(text)
    return "\n\n".join(parts)


async def _focus_for(bridge) -> str:
    """The focus line for a spoken turn: the user's newest screen (a duplex
    turn has no dashboard connection of its own)."""
    from services.apps.focus_context import focus_line
    try:
        return await asyncio.to_thread(focus_line, bridge.sub or "")
    except Exception:  # noqa: BLE001  # the focus line is optional, a failure must never hold the utterance
        logger.debug("focus line unavailable for duplex %s", bridge.duplex_id, exc_info=True)
        return ""


def receive_utterance(bridge, frame: dict) -> None:
    """A daemon ``utterance`` frame, as it arrives: its turn is the open one
    from this moment (a talk-over that names it is answered at once, whatever
    its hand-over is doing), and the words join the conversation's one
    ordered task, so the socket keeps reading while a steer waits."""
    bridge.open_turn = int(frame.get("turn") or 0)
    bridge.utterances.put_nowait(frame)
    if bridge.utterance_task is None or bridge.utterance_task.done():
        bridge.utterance_task = spawn(_run_utterances(bridge), name=bridge.duplex_id[:8], owner="duplex_attach",
                                      at_stop=FINISH)


async def _run_utterances(bridge) -> None:
    """The conversation's utterances, one at a time, in the order they came.
    A closed conversation still hands over what it received, and its state
    goes once the last is handed over."""
    try:
        while not bridge.utterances.empty():
            frame = bridge.utterances.get_nowait()
            try:
                await run_utterance(bridge, frame)
            except Exception:
                logger.exception("duplex %s: an utterance failed", bridge.duplex_id[:8])
                await _end_turn(bridge, int(frame.get("turn") or 0), error="error")
    finally:
        if bridge.closed:
            on_teardown_state(bridge.duplex_id)


async def _end_turn(bridge, turn: int, *, error: str = "", say: str = "") -> None:
    """The service's turn ends: its ``done``, or an ``error`` with what the
    person hears. A turn already cut by a talk-over got its ``done``."""
    if turn in bridge.cut_turns:
        return
    if error:
        data = {"message": error, **({"say": say} if say else {})}
        await _engine_send(bridge, {"type": wire.ERROR, "turn": turn, "data": data})
    else:
        await _engine_send(bridge, {"type": wire.DONE, "turn": turn, "data": {}})


async def run_utterance(bridge, frame: dict) -> None:
    """One utterance: the door asked for these words, then into the running
    turn or waiting in the chat's queue (``chat_steer.hand_over``), else a
    turn of its own when no turn runs and no starter holds the chat."""
    turn = int(frame.get("turn") or 0)
    text = str(frame.get("text") or "").strip()
    raw_chars = frame.get("barge_in_chars")
    barge_in_chars = int(raw_chars) if raw_chars else None
    # A turn a talk-over cut before its words were handed over keeps its
    # words: the service sends only the new ones next, so these still go
    # to the agent, and only the voice of their answer is gone.
    if not text:
        await _end_turn(bridge, turn)
        return

    # The one door, asked for these words, with the person and their role
    # read now: whoever may no longer drive the chat is refused at once,
    # before any session of the chat is resolved for them.
    hand = chat_steer.Hand(sub=bridge.sub or "", spoken=True, told=bridge)
    refusal = await chat_steer.door(bridge.chat_id, hand)
    if refusal is not None:
        await _refuse(bridge, _states.get(bridge.duplex_id), turn, refusal.sentence, refusal.say,
                      lost=refusal.lost)
        return
    st = await _resolve(bridge)
    if isinstance(st, str):
        await _end_turn(bridge, turn, error=st)
        return
    hand = replace(hand, layer=st.layer)

    if st.interactive:
        try:
            await _run_interactive_utterance(bridge, st, turn, text, barge_in_chars)
        except placement.PlacementRefused as e:
            await _say_refusal(bridge, st, turn, e)
        return

    from core.events import input_queue
    from core.events.stream_pump import _active_pumps
    live = _active_pumps.get(bridge.chat_id)
    if live is not None and not live.is_done:
        await _hand_over(bridge, st, hand, live, turn, text, barge_in_chars)
        return
    if bridge.closed:
        # Received before the conversation closed: no voice turn starts,
        # the words wait and go out as a typed message.
        await _hand_over(bridge, st, hand, None, turn, text, barge_in_chars)
        return
    q = input_queue.get(bridge.chat_id)
    claim = q.try_claim(bridge.sub or "")
    if claim is None:
        # Another starter brings the chat's turn up: the words wait for it.
        await _hand_over(bridge, st, hand, None, turn, text, barge_in_chars)
        return
    try:
        # No live pump to ride, so the session process must actually exist.
        # The dashboard heals a dead process at its turn chokepoint
        # (_resume_dead_session_for_chat); voice has no warmup path, so
        # without this every utterance after a hard abort / idle reap errors
        # into the corpse.
        try:
            await _ensure_live_session(bridge, st)
        except placement.PlacementRefused as e:
            await _say_refusal(bridge, st, turn, e)
            return
        except Exception as e:
            logger.exception(
                "duplex %s: dead-session heal failed: %s",
                bridge.duplex_id[:8], e,
            )
            st.active_turn = None
            await _end_turn(bridge, turn, error="session_dead")
            return
        chat = await asyncio.to_thread(task_store.get_chat, bridge.chat_id) or {"id": bridge.chat_id}
        if not await chat_steer.serves(st.session_id or "", chat, hand):
            # The session still acts for someone else after the heal: it
            # never carries these words, which wait and go out as the
            # speaker's own turn through the typed send's gates.
            q.release(claim)
            claim = None
            await _hand_over(bridge, st, hand, None, turn, text, barge_in_chars)
            return
        await _run_new_turn(bridge, st, turn, text, barge_in_chars)
    finally:
        # Held until the pump is registered: from then on the pump is what
        # other starters see.
        q.release(claim)


async def _hand_over(bridge, st: _AttachState, hand, pump, turn: int, text: str,
                     barge_in_chars: int | None) -> None:
    """Spoken words into the running turn (``pump``), else waiting in the
    chat's queue, as a typed message: steered, the voice speaks the turn
    from the steer on; waiting, the service's turn stays open until the
    words' one ending. What the engine reads of them is built now and lives
    only while the conversation does: their row and their table row hold
    the words alone. A closed conversation's words go as typed: nobody
    waits on the line for them."""
    from core.events.common_events import TurnInput
    if bridge.closed:
        item = TurnInput(text)
    else:
        focus = await _focus_for(bridge)
        item = TurnInput(text, cli_text=_build_prompt(st, text, barge_in_chars, focus, steered=True),
                         spoken=True)

    async def prepare():
        return item

    def on_end(outcome: str, taker, reason: str) -> None:
        _on_words_end(bridge, st, turn, outcome, taker, reason)

    answer = await chat_steer.hand_over(pump, hand, prepare, chat_id=bridge.chat_id, on_end=on_end,
                                        door_asked=True)
    if bridge.closed or turn in bridge.cut_turns:
        return
    if answer.outcome == chat_steer.STEERED:
        if pump.is_done:
            # The turn ended as it took the words (their row was written
            # late): nothing more of it comes to speak.
            await _end_turn(bridge, turn)
            return
        st.active_turn = turn
        _start_forward(bridge, st, pump, turn)
    elif answer.outcome in (chat_steer.REFUSED, chat_steer.FULL):
        st.context_injected = False
        await _refuse(bridge, st, turn, answer.sentence, answer.say, lost=answer.lost)
    else:
        st.active_turn = turn


def _on_words_end(bridge, st: _AttachState, turn: int, outcome: str, taker, reason: str = "") -> None:
    """The waiting words' one ending, on the loop: taken by a turn, the
    voice speaks that turn under their turn id, its forward attached here,
    before the engine has the words, so no frame after the take is missed;
    any other ending closes the service's open turn with its ``done``, and
    only a failed turn's return (``reason``) with an error, which the
    service apologises for. A closed conversation, or a turn a talk-over
    cut, takes nothing more."""
    from core.events import input_queue
    if bridge.closed or turn in bridge.cut_turns:
        return
    if outcome == input_queue.TAKEN and taker is not None and not taker.is_done:
        st.active_turn = turn
        _start_forward(bridge, st, taker, turn)
        return
    if outcome != input_queue.TAKEN:
        # The words came back: the spoken-mode context goes with the next.
        st.context_injected = False
    failed = outcome == input_queue.RETURNED and reason == input_queue.TURN_FAILED
    spawn(_end_turn(bridge, turn, error="returned" if failed else ""),
          name=bridge.duplex_id[:8], owner="duplex_attach", at_stop=FINISH)


async def _refuse(bridge, st: _AttachState | None, turn: int, sentence: str, say: str, *, lost: bool) -> None:
    """A refusal heard at once. A person who may no longer open the chat
    hears it once and the conversation ends: nothing more of the chat
    reaches them, the turn that runs included."""
    if not sentence:
        await _end_turn(bridge, turn)
        return
    await _end_turn(bridge, turn, error=sentence, say=say)
    if lost:
        if st is not None:
            if st.forward_task is not None:
                st.forward_task.cancel()
            st.active_turn = None
        spawn(_close_after_line(bridge), name=bridge.duplex_id[:8], owner="duplex_attach", at_stop=FINISH)


async def _close_after_line(bridge) -> None:
    from ws import duplex
    await asyncio.sleep(_LOST_CHAT_CLOSE_S)
    await duplex.close(bridge, "access_lost")


#: What a spoken turn hears when the machine that holds its chat is away and
#: the compute sentence does not fit (a paired computer's chat, a session
#: another compute machine cannot take over).
MACHINE_AWAY_SENTENCE = "The machine running this chat is not connected. Try again in a few minutes."

#: What a spoken turn hears when its terminal is at a usage limit
#: (``limit_ending``): its own, or its account's that another chat reached.
LIMIT_SENTENCE = ("This chat's AI account has reached its usage limit. "
                  "Try again after it resets, or type in the chat.")


async def _refuse_away(bridge) -> NoReturn:
    """Refuse a spoken turn whose chat's session or terminal is held by a
    machine that is away. A typed message waits for that machine. A spoken
    turn cannot, and its words are never left to be typed in later: every
    path of this door that finds its holder away ends here, with the
    sentence that fits. The compute sentence when no compute machine can
    take the chat, else that the chat's machine is not connected."""
    from core.session.session_manager import no_compute_for
    from services.remote import machine_away
    from storage.pg import run_db
    row = await run_db(task_store.get_chat, bridge.chat_id)
    if row and await run_db(functools.partial(no_compute_for, row, held=False, person=bridge.sub or "")):
        raise placement.NoComputeMachine()
    raise placement.PlacementRefused(await run_db(machine_away.sentence_for_chat, row, MACHINE_AWAY_SENTENCE))


async def _say_refusal(bridge, st: _AttachState, turn: int, refusal: placement.PlacementRefused) -> None:
    """A turn no place can take now: its sentence on the page and spoken,
    at once. A spoken turn does not wait in a queue."""
    logger.info("duplex %s: the turn was refused: %s", bridge.duplex_id[:8], refusal)
    st.active_turn = None
    await _engine_send(bridge, {
        "type": wire.ERROR, "turn": turn, "data": {"message": str(refusal), "say": str(refusal)},
    })


async def _ensure_live_session(bridge, st: _AttachState) -> None:
    """``_heal_session``, from its first line once more when the session came
    back while it was asked about: whose it is by then is judged there."""
    from core.session.dead_session import SessionCameBack
    try:
        await _heal_session(bridge, st)
    except SessionCameBack:
        await _heal_session(bridge, st)


async def _heal_session(bridge, st: _AttachState) -> None:
    """Heal a dead/reaped session before dispatching a NEW turn.

    Dead = process died (hard abort after the soft-interrupt watchdog, a
    satellite-side crash) OR the session left the registry entirely (idle
    reap while the user sat silent in voice). Healing goes through the
    headless resume seam: same session id + ``--resume`` when the on-disk
    history survives, else a fresh session with the DB-history seed flagged.

    Fails toward ALIVE on probe uncertainty (the remote layer's doctrine): a
    wrong "alive" just means this turn errors like today; a wrong "dead"
    would respawn under a recoverable blip. A session whose machine is inside
    its reconnect grace is "reconnecting", never healed: the turn goes to
    the session's holder (``live_session``) when it is back after a short
    wait, and is refused in words when it is not (``_refuse_away``)."""
    from core.session.session_manager import live_session, reconnecting, wait_reconnect
    # The first utterance's attach set the layer.
    layer, sid = cast("ExecutionLayer", st.layer), st.session_id
    # A session a wake built for nobody, or one that acts for another person,
    # never carries a spoken turn: it is closed, and the headless resume
    # below starts the speaker's own.
    from core.session.session_state import runs_for_nobody
    chat_row = (await asyncio.to_thread(task_store.get_chat, bridge.chat_id)) or {"id": bridge.chat_id}
    if (runs_for_nobody(sid, bridge.chat_id) and chat_row.get("origin") != "delegated"
            or not await chat_steer.serves(sid, chat_row, chat_steer.Hand(sub=bridge.sub or ""))):
        with contextlib.suppress(Exception):
            await chat_rebuild.close_chat_session(
                {"id": bridge.chat_id, "session_id": sid}, reason="spoken turn", require_idle=False, lock=False,
                headless_only=True, drop_away=True)
    away = False
    try:
        held = live_session(sid)
        if held is not None and held.grace:
            # Its machine is away and still holds the session. A link that
            # dropped a moment ago is waited for, as every door does. One
            # away for longer is not: a spoken turn must answer.
            from core.remote.satellite_connection import get_connection_manager
            recent = get_connection_manager().machine_dropped_recently(held.machine_id)
            away = not await wait_reconnect(sid, **({} if recent else {"timeout": 0.0}))
            st.layer = held.layer
            if not away:
                return
        dead = away or (await layer.is_session_process_dead(sid)
                        or not await layer.is_session_alive(sid))
    except Exception:  # noqa: BLE001  # a failed liveness probe dispatches the utterance anyway
        logger.debug(
            "duplex %s: liveness probe failed for %s — dispatching anyway",
            bridge.duplex_id[:8], sid[:8], exc_info=True,
        )
        return
    if away:
        # The machine did not come back within the wait: the turn is
        # refused in words, the held session left as it is (the machine's
        # return takes it back). One that signed in during these reads is
        # live again and takes the turn.
        if live_session(sid) is not None and not reconnecting(sid):
            return
        await _refuse_away(bridge)
    if not dead:
        return
    # Someone may already have replaced the session (the dashboard's own
    # auto-resume spawns a FRESH id when --resume is refused) — adopt the
    # chat row's current session instead of resurrecting the stale one,
    # which would fork the chat across two live sessions. If the adopted
    # session is dead too, fall through and heal THAT one (keeping the row
    # consistent).
    chat = await asyncio.to_thread(task_store.get_chat, bridge.chat_id)
    row_sid = (chat or {}).get("session_id") or ""
    if chat and row_sid and row_sid != sid:
        st.session_id = sid = row_sid
        logger.info(
            "duplex %s: adopting replaced session %s from the chat row",
            bridge.duplex_id[:8], sid[:8],
        )
        # The session another start made may run elsewhere: the chat's layer
        # is read again, and asked before anything is healed.
        try:
            st.layer = layer = await _chat_layer(bridge, chat)
        except RuntimeError:
            return
        try:
            if (not await layer.is_session_process_dead(sid)
                    and await layer.is_session_alive(sid)):
                return
        except Exception:  # noqa: BLE001  # a failed liveness probe leaves the session to the turn
            return
    # Nothing holds the session and no compute machine can start it again:
    # refused before anything of it is touched (the resume below prepares
    # the dead session first, then builds).
    from core.session.session_manager import no_compute_for
    from storage.pg import run_db
    if chat and await run_db(functools.partial(no_compute_for, chat, person=bridge.sub or "")):
        raise placement.NoComputeMachine()
    from ws.headless_resume import resume_dead_session_headless
    logger.info(
        "duplex %s: session %s dead — headless auto-resume",
        bridge.duplex_id[:8], sid[:8],
    )
    res = await resume_dead_session_headless(
        bridge.chat_id, sid, layer, user_sub=bridge.sub,
    )
    st.session_id = res.session_id
    st.layer = res.layer
    if not res.resumed:
        # Fresh session — the spoken-mode context prompt died with the old
        # history; re-inject it on this turn (the seed digest only carries
        # the chat transcript).
        st.context_injected = False


async def _run_interactive_utterance(
    bridge, st: _AttachState, turn: int, text: str,
    barge_in_chars: int | None,
) -> None:
    """PTY chats: the utterance goes in through the prompt queue
    (steer-eligible — spoken words are user words, an open turn takes them
    mid-turn), the reply comes back via on_interactive_batch as the tailer
    persists it. Barge-in fidelity is prefix-only here (no engine-history
    rewrite exists for a TUI)."""
    from core.session import interactive_session

    isess = interactive_session.find_live_for_chat(bridge.chat_id)
    if isess is None:
        await _engine_send(bridge, {
            "type": wire.ERROR, "turn": turn, "data": {"message": "session_dead"},
        })
        return
    # The terminal runs as whoever warmed it: a voice that may not type
    # into it may not speak into it either.
    if not isess.may_drive(bridge.sub or ""):
        await _end_turn(bridge, turn, error="access_denied", say=chat_steer.SPOKEN_REFUSED)
        return
    if isess.limit_ending() is not None:
        # A spoken turn never waits in a queue: at the limit it is refused at once.
        raise placement.PlacementRefused(LIMIT_SENTENCE)
    # A terminal whose machine is away stays live for its return, and its
    # queue takes words whatever the link: they would be typed in then,
    # however late.
    from core.remote.satellite_connection import get_connection_manager
    if get_connection_manager().is_pty_in_grace(isess.target):
        await _refuse_away(bridge)
    if st.interrupted_last_turn:
        # The reply a talk-over cut is not spoken under these words: what
        # it wrote so far is passed over.
        rows = await asyncio.to_thread(task_store.get_chat_messages, bridge.chat_id, 1)
        if rows:
            st.row_cursor = max(st.row_cursor, rows[-1]["id"])
    st.active_turn = None if turn in bridge.cut_turns else turn
    st.turn_saw_open = False
    # A closed conversation's words are typed in as they were said.
    prompt = text if bridge.closed else _build_prompt(st, text, barge_in_chars,
                                                      focus=await _focus_for(bridge), steered=True)
    ok = isess.queue_prompt(prompt, "duplex", steer=True, chat_id=bridge.chat_id)
    if not ok:
        st.active_turn = None
        await _engine_send(bridge, {
            "type": wire.ERROR, "turn": turn, "data": {"message": "session_dead"},
        })


def on_interactive_batch(chat_id: str, *, persisted: int, turn_open: bool) -> None:
    """Tailer hook (every persisted batch + turn transitions): feed new
    assistant rows to an attached duplex session and close its turn when
    the PTY turn closes. No-op without an attached duplex session."""
    bridge = _interactive_feeds.get(chat_id)
    if bridge is None or getattr(bridge, "closed", True):
        return
    st = _states.get(getattr(bridge, "duplex_id", ""))
    if st is None or st.active_turn is None:
        return
    spawn(_feed_interactive(bridge, st, persisted, turn_open),
          name="feed-interactive", owner="duplex_attach", at_stop=FINISH)


async def _feed_interactive(
    bridge, st: _AttachState, persisted: int, turn_open: bool,
) -> None:
    async with st.feed_lock:
        turn = st.active_turn
        if turn is None:
            return
        if turn_open:
            st.turn_saw_open = True
        if persisted > 0:
            rows = await asyncio.to_thread(
                task_store.get_chat_messages, bridge.chat_id, 50)
            new = [r for r in rows if r.get("id", 0) > st.row_cursor]
            if new:
                st.row_cursor = new[-1]["id"]
            for r in new:
                if (r.get("role") == "assistant" and not r.get("event_type")
                        and (r.get("content") or "").strip()):
                    st.turn_saw_open = True
                    await _engine_send(bridge, {
                        "type": wire.TEXT, "turn": turn,
                        "data": {"content": r["content"] + "\n"},
                    })
                elif r.get("event_type") in (wire.PERSISTED_TOOL, wire.TASK_SPAWN):
                    # A persisted tool row means the tool already COMPLETED
                    # (interactive rows land post-hoc), so forward the
                    # boundary as tool_end — the engine finalizes the
                    # pre-tool TTS segment instead of letting it sit in the
                    # synthesis context until the turn closes (same rule as
                    # the headless layers' tool frames).
                    st.turn_saw_open = True
                    await _engine_send(bridge, {
                        "type": wire.TOOL_END, "turn": turn, "data": {},
                    })
        if not turn_open:
            if not st.turn_saw_open:
                # PRE-OPEN batch: on a cold PTY the injected prompt's own
                # echoed user row persists BEFORE the CLI opens the turn
                # (injection held while not-quiet + cold-submit ≈ seconds of
                # gap). Closing here sent an empty `done` — the daemon shut
                # its TTS turn with 0 chunks and the whole spoken reply that
                # persisted moments later was never forwarded. Skip: the
                # REAL close edge always follows a seen-open or forwarded
                # output.
                return
            st.active_turn = None
            await _engine_send(bridge, {"type": wire.DONE, "turn": turn, "data": {}})


async def _run_new_turn(
    bridge, st: _AttachState, turn: int, text: str,
    barge_in_chars: int | None,
) -> None:
    from core.events.common_events import (
        ARTIFACT_TURN,
        ERROR,
        PRODUCER_DONE,
        CommonEvent,
        TurnInput,
    )
    from core.events.stream_pump import ChatStreamPump, _active_pumps
    from core.execution_layer import watching_prompt
    from core.session import visibility as _vis
    from core.session.session_state import get_permission_queue

    prompt = _build_prompt(st, text, barge_in_chars, focus=await _focus_for(bridge))
    # A fresh session spawned by the heal (resume refused) has no context —
    # claim the chat's pending DB-history digest into this prompt. Same
    # chokepoint rule as the dashboard turn path; an engine that rebuilds
    # full history from the DB on its own is never seeded.
    if not cast("ExecutionLayer", st.layer).capabilities_for(st.session_id).behaviour.rebuilds_history_from_db:
        from core.session.history_seed import consume_pending_seed
        prompt, _seed_notice = await asyncio.to_thread(
            consume_pending_seed, bridge.chat_id, prompt,
        )
    # The first utterance's attach set the layer.
    layer, sid = cast("ExecutionLayer", st.layer), st.session_id
    # A turn the engine ran by itself since the last one, unread, is
    # recorded above the spoken words, as it happened.
    await layer.record_waiting_turns(sid)
    # Persist the user's spoken words like any user message (the prompt's
    # reminder/interruption framing stays out of the DB row).
    await asyncio.to_thread(
        task_store.add_chat_message, bridge.chat_id, "user", text,
        author_sub=bridge.sub,
    )
    event_queue: asyncio.Queue = asyncio.Queue()
    msg_queue: list = []
    sys_queue: list = []
    art_queue: list = []
    # The chat's queue: a message typed during the call drains as this
    # producer's next turn (on a chat whose session may act for someone
    # else, this person's only).
    from core.events import input_queue
    input_q = await input_queue.loaded(bridge.chat_id)
    from storage.pg import run_db
    chat_row = await run_db(task_store.get_chat, bridge.chat_id) or {}
    hands = await run_db(_vis.hands_over, {**chat_row, "agent": chat_row.get("agent") or st.agent})
    drain_as = (bridge.sub or "") if hands else None

    def _queued_waiting() -> bool:
        # As the dashboard producer: nothing queued starts a turn while new
        # work is held.
        return not input_queue.frozen() and any(
            drain_as is None or qi.author_sub == drain_as for qi in input_q.items)

    from core.events.pump_rows import read_scope

    async def _send_turn(text: str, typed_by: str = "", **kwargs) -> bool:
        """One engine turn onto the pump, typed by ``typed_by`` ("" nobody);
        True when it yielded an ERROR."""
        pump.typed_by, failed = typed_by, False
        with watching_prompt(pump):
            async for event in layer.send_message(sid, text, spoken=True, **kwargs):
                await event_queue.put(event)
                failed = failed or event.type == ERROR
        return failed

    async def _produce():
        try:
            await read_scope(pump)
            async with layer.session_lock(sid):
                failed = await _send_turn(
                    prompt, bridge.sub or "", inject_time=True, barge_in_chars=barge_in_chars)
                # Post-turn drains — the dashboard producer shape: a typed
                # message queued mid-voice must run, not drop. After an ERROR
                # the session may be dead: nothing more is sent, and the pump's
                # end returns or delivers the chat's queue.
                # A close that waits for this pump's end (a team switch's) takes
                # the session once the turn ends: nothing more goes into it, and
                # what waits starts the session the close leaves.
                while not failed and not input_queue.close_waits(bridge.chat_id) and (
                        _queued_waiting() or msg_queue or art_queue or sys_queue):
                    taken = input_q.take(drain_as)
                    own = [input_queue.QueuedInput(
                        queue_id="", chat_id=bridge.chat_id, author_sub=bridge.sub or "",
                        item=it) for it in msg_queue]
                    msg_queue.clear()
                    if taken or own:
                        # The rows land first (and each waiting message ends
                        # as taken), then the engine gets the batch; a batch
                        # whose rows were never written waits again.
                        await pump.hand_batch(taken, own)
                        batch = TurnInput.combine([qi.item for qi in taken + own])
                        # Every turn of a voice conversation is spoken (`_send_turn`).
                        drain_kwargs: dict = {"inject_time": True}
                        if batch.images:
                            drain_kwargs["images"] = batch.images
                        if batch.files:
                            drain_kwargs["files"] = batch.files
                        failed = await _send_turn(batch.cli_text, (taken + own)[0].author_sub, **drain_kwargs)
                    if art_queue and not failed and not input_queue.close_waits(bridge.chat_id):
                        from ws import artifact_interactions as _ai
                        batch = list(art_queue)
                        art_queue.clear()
                        framed = _ai.frame_text(batch)
                        await event_queue.put(CommonEvent(
                            type=ARTIFACT_TURN,
                            data={"interactions": batch, "text": framed},
                        ))
                        failed = await _send_turn(framed, inject_time=True)
                    while sys_queue and not failed and not input_queue.close_waits(bridge.chat_id):
                        # Each an engine turn from its send.
                        failed = await pump.send_system_prompt(_send_turn)
                # No await between the loop's last check and the close: a typed
                # message queued after it waits for the pump's end, an utterance
                # is refused.
                pump.close_queue()
        except Exception as e:  # noqa: BLE001  # the producer turns any failure into an error event for the pump
            await event_queue.put(CommonEvent(type=ERROR, data={"message": str(e)}))
        finally:
            await event_queue.put(CommonEvent(type=PRODUCER_DONE, data={}))

    producer = asyncio.create_task(_produce())
    pump = ChatStreamPump(
        chat_id=bridge.chat_id,
        session_id=sid,
        producer=producer,
        event_queue=event_queue,
        perm_queue=get_permission_queue(sid),
        scope=_vis.SCOPE_AGENT,   # until ``read_scope``
        turn_kind=session_kind.DUPLEX_TURN,
    )
    pump.message_queue = msg_queue
    pump.system_queue = sys_queue
    pump.system_queue_consumer = True  # duplex drains it each turn
    pump.wake_person = bridge.sub or ""  # the turn runs as the bridge's person
    pump.artifact_queue = art_queue
    pump.queue_closed = False  # this producer drains them until it closes them
    _active_pumps[bridge.chat_id] = pump
    pump.start()
    st.pump = pump
    _start_forward(bridge, st, pump, turn)
    # The work the spoken turn leaves running gets its monitors, as a typed
    # turn's does.
    from core.background import spawn
    from core.events.pump_bg_monitors import arm_bg_monitors_after
    spawn(arm_bg_monitors_after(pump, layer, sid, bridge.chat_id),
          name="arm_bg_monitor_after", owner="duplex_attach", at_stop=FINISH)


def _start_forward(bridge, st: _AttachState, pump, turn: int) -> None:
    """Stream one pump's items to the daemon under ``turn`` (a fresh fan-out
    subscription: the dashboard's own is untouched). The subscription is
    taken here, before anything else runs, so no item after this moment is
    missed."""
    if st.forward_task is not None:
        st.forward_task.cancel()
    q = pump.attach()
    st.forward_task = spawn(_forward(bridge, st, pump, turn, q), name=bridge.duplex_id[:8],
                            owner="duplex-forward", at_stop=CANCEL)


async def _forward(bridge, st: _AttachState, pump, turn: int, q) -> None:
    from ws.phone import _pump_item_to_phone_ws

    t_start = time.monotonic()
    first_text_ms = -1.0
    try:
        while True:
            item = await q.get()
            msg = _pump_item_to_phone_ws(item, turn)
            if msg is not None and turn not in bridge.cut_turns:
                # Forward-timing log: pins whether reply latency lives in the
                # engine (late deltas) or downstream (TTS) — tuning aid. The
                # first text frame carries the forward-start elapsed: the
                # proxy-side engine leg, comparable with the daemon's
                # dispatch→text.
                if first_text_ms < 0 and msg.get("type") == wire.TEXT:
                    first_text_ms = (time.monotonic() - t_start) * 1000
                    logger.info(
                        "duplex %s turn %s → text (%d chars, first "
                        "+%.0fms)",
                        bridge.duplex_id[:8], turn,
                        len((msg.get("data") or {}).get("content", "") or ""),
                        first_text_ms,
                    )
                else:
                    logger.info(
                        "duplex %s turn %s → %s (%d chars)",
                        bridge.duplex_id[:8], turn, msg.get("type"),
                        len((msg.get("data") or {}).get("content", "") or ""),
                    )
                await _engine_send(bridge, msg)
            if item.get("pump_type") in (wire.PUMP_ALL_DONE, wire.PUMP_ENDED):
                break
    except asyncio.CancelledError:
        pass
    finally:
        with contextlib.suppress(Exception):
            pump.detach(q)
        # Only the still-registered forward may clear the shared state: a
        # forward replaced by _start_forward (same pump, new turn label —
        # the queued-utterance/barge-in path) is cancelled AFTER the new
        # task is registered, and its cleanup must not null out the state
        # the successor is using.
        if st.forward_task is asyncio.current_task():
            if st.pump is pump:
                st.pump = None
            if st.active_turn == turn:
                st.active_turn = None


async def abort_turn(bridge, frame: dict) -> None:
    """A talk-over: the person spoke over the agent's voice, which the phone
    service already stopped. It cuts only the voice: when the frame names
    the open turn, that turn gets its ``done`` at once and nothing more of it
    is forwarded, and the words that follow carry the note of what was
    heard. Nothing goes upstream: no engine abort, no producer cancel, no
    Escape into a terminal, no Stop noted, in every chat. A stale frame
    (another turn id) does nothing."""
    turn = frame.get("turn")
    if turn is None or turn != bridge.open_turn or turn in bridge.cut_turns:
        return
    bridge.cut_turns.add(turn)
    st = _states.get(bridge.duplex_id)
    if st is not None:
        st.interrupted_last_turn = True
        if st.active_turn == turn:
            st.active_turn = None
    await _engine_send(bridge, {"type": wire.DONE, "turn": turn, "data": {}})


def _feed_listener(chat_id: str, **kw) -> None:
    on_interactive_batch(chat_id, **kw)


# The interactive tailer reports every batch here; a call-time lookup, so a
# patch of ``on_interactive_batch`` reaches the listener.
interactive_session.add_batch_listener(_feed_listener)

