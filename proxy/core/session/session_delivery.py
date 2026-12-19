"""Session-delivery primitive: route a server-originated prompt to a chat.

``deliver_prompt`` is the ONE ladder every server-originated in-context prompt
walks — delegation results today; session interjections and schedules-mcp
wake-ups later. Callers describe WHAT to deliver (the prompt text, an optional
UI event, an optional exactly-once persistence hook); this module decides the
best available HOW:

1. **Interactive PTY** — a live PTY owns the chat's session: queue the prompt
   on it for injection at CLI quiescence (visible pasted text in the terminal;
   ``interactive_session._try_drain_prompt_queue`` owns the gating). This rung
   MUST come first: a viewed interactive chat also has a dashboard notify
   queue, but the WS handler's synthesis turn dead-ends for PTY sessions —
   and the one-shot rung below would fork the live TUI's transcript.
2. **WS notify** — a dashboard socket is connected for the target session: the
   notification queue carries the payload and the dashboard handler drives the
   turn (it also owns persistence on this path — see ``persist_event``).
3. **Pump** — a turn is streaming on the chat: queue the prompt for in-context
   delivery after the current turn (no user bubble).
4. **Persistent** — the session's engine process is alive but idle: run the
   echo turn through a headless ChatStreamPump on the chat (direct
   ``send_message`` collection only for chat-less callers).
5. **One-shot** — the session is dead: ``--resume``, then the same headless
   pump turn. Guarded against a live PTY anywhere on the chat (dual-writer
   fork) and an in-flight warmup (the mode-toggle re-warm window). The pump
   is what makes these turns VISIBLE — chat_status broadcasts, live attach
   for a viewer opening the chat mid-turn, unread stamping; the pre-pump
   direct collection ran them silently.

The persistent/one-shot rungs are INJECTED callables (``persistent_fn`` /
``oneshot_fn``) rather than imports: they carry caller-specific identity
resolution (the scheduler's task-scope user/role), and the scheduler's tests
monkeypatch them on the scheduler module — resolving them by name at each call
keeps that surface intact.

Event-persistence asymmetry (deliberate, mirrors the pre-extraction ladder):
the WS rung does NOT invoke ``persist_event`` — the dashboard handler writes
the row of the prompt it runs (a continuation's wake); every other chosen
path invokes it exactly once BEFORE the delivery attempt, so the caller's
event is never lost even when the echo delivery fails. The PTY rung persists
at ENQUEUE time (the injection may happen much later, or be handed back on
close). A delegate result passes none: its row is its send's transaction's,
written before the ladder (``services/scheduler/delivery._do_deliver``).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import psycopg

from core import drain, placement

logger = logging.getLogger("otodock.session-delivery")

# Injected delivery callables:
# (session_id, agent, text, *, user_sub, role, chat_id) -> response|None.
# With a chat_id the rung runs the echo turn through a headless pump and
# returns "" (the pump persisted it); chat-less calls return the collected
# response text for the pending-result flow. None = rung could not deliver.
DeliverFn = Callable[..., "Awaitable[str | None]"]

# In-flight one-shot echo turns, keyed by chat id. An interactive re-warm that
# starts while a one-shot ``--resume`` is still writing the same JSONL renders
# the transcript as-of-open and never re-reads it — the delivered turn is then
# invisible until the next toggle (and the two CLIs dual-write the file). The
# warmup awaits this event (``oneshot_inflight``) before resuming; the one-shot
# registers BEFORE its ``_oneshot_blocked`` check and releases the claim the
# moment it refuses, so a concurrent start resolves deterministically and no
# wait cycle exists (the one-shot never waits while holding a claim).
_oneshot_inflight: dict[str, asyncio.Event] = {}
# Whose turn a delivery brings up on a chat while its ride of a live session
# or its one-shot runs: ``(person, by)``, "" nobody, ``by`` the person who
# set up a turn of no person. The turn is theirs from its first moment
# (``turn_holder.live``). Keyed by chat; the entry object is the holder's.
_delivering: dict[str, tuple[str, str]] = {}

# How long a refused one-shot waits for the blocking warmup to settle before
# giving up on the PTY retry (the event row is already persisted either way).
_ONESHOT_WARMUP_WAIT_S = 90.0


async def chat_layer(chat: dict):
    """The execution layer that owns a chat's session: the engine layer for a
    local chat, the remote placement for a chat pinned to a satellite —
    resolved from the row (agent, stored path, pinned target, the owner's
    acting role) off the loop, since the resolver reads the remote store.
    None when the row cannot be resolved (a target machine that is gone), so
    the caller takes its fallback instead of failing the delivery."""
    from auth.providers import acting_role_of
    from core.session.session_manager import layer_for_chat
    from storage.pg import run_db

    agent = chat.get("agent", "") or ""
    owner = chat.get("user_sub", "") or ""
    try:
        def _resolve():
            role = acting_role_of(owner, agent) if owner else "manager"
            return layer_for_chat(agent, chat, user_sub=owner or None, role=role)
        return await run_db(_resolve)
    except (RuntimeError, ValueError, psycopg.Error):
        logger.warning(
            "chat_layer: layer resolution failed for chat=%s",
            str(chat.get('id', ''))[:8],
            exc_info=True,
        )
        return None


def oneshot_inflight(chat_id: str) -> asyncio.Event | None:
    """The in-flight one-shot delivery on ``chat_id``, or None. Warmups await
    the returned event (set on completion) before resuming the session."""
    return _oneshot_inflight.get(chat_id) if chat_id else None


def delivering_for(chat_id: str) -> tuple[str, str] | None:
    """``(person, by)`` of the turn a delivery brings up on ``chat_id`` now,
    None when none does."""
    return _delivering.get(chat_id) if chat_id else None


@contextlib.contextmanager
def delivering(chat_id: str, person: str | None, by: str = ""):
    """Record whose turn a delivery brings up on ``chat_id`` for as long as it
    runs (``delivering_for``). Another delivery's record already there stays:
    the turn being brought up is that one."""
    if not chat_id or chat_id in _delivering:
        yield
        return
    entry = (person or "", by or "")
    _delivering[chat_id] = entry
    try:
        yield
    finally:
        if _delivering.get(chat_id) is entry:
            _delivering.pop(chat_id, None)


@dataclass
class DeliveryOutcome:
    """Which rung delivered, plus the anchors the caller needs afterwards.

    ``path``: "pty" | "ws" | "steer" | "pump" | "persistent" | "oneshot" |
    "none". "steer" = injected INTO the chat's running turn (Codex
    turn/steer) — consumed at the next sampling-round boundary, exactly-once.
    ``response``: the assistant echo text when a headless echo turn ran
    (persistent/one-shot rungs); None otherwise — including a failed echo and
    the deferred paths (pty/ws/steer/pump), whose response arrives via their
    own machinery.
    ``chat_id`` / ``session_id``: the RESOLVED anchors (the chat row may point
    at a newer session than the caller knew about) — use these to persist an
    echo or a pending result.
    ``tried``: a persistent or one-shot rung was asked (a "none" with it
    false kept the prompt for a later turn without trying any).
    ``refusal``: why the engine refused the turn that rung ran before the
    turn answered anything (``refusal_of``): ``turn_ending.LIMIT`` or
    ``turn_ending.REFUSED_SIGN_IN``, "" when it did not.
    ``unanswered``: that turn went out and ended before it answered
    anything, with no refusal (``unanswered_of``).
    ``stopped``: a person pressed Stop on that turn (``stopped_by_person``).
    """
    path: str
    response: str | None = None
    chat_id: str = ""
    session_id: str = ""
    tried: bool = False
    refusal: str = ""
    unanswered: bool = False
    stopped: bool = False


#: The turns a persistent or one-shot rung ran, as their pumps ended them:
#: the rung's echo turn hands its pump back here (``turn_ran``), and the
#: ladder that asked the rung reads the last one.
_rung_turns: contextvars.ContextVar[list | None] = contextvars.ContextVar("rung_turns", default=None)


@contextlib.contextmanager
def _handed_back():
    """The list the rungs asked inside it hand their turns back to."""
    turns: list = []
    token = _rung_turns.set(turns)
    try:
        yield turns
    finally:
        _rung_turns.reset(token)


def turn_ran(pump) -> None:
    """A rung's turn ended (``lanes._run_echo_turn_pumped``): its pump goes
    back to the ladder that asked the rung, none outside one."""
    turns = _rung_turns.get()
    if turns is not None:
        turns.append(pump)


def refusal_of(pump, *, answered: bool | None = None) -> str:
    """Why the engine ended the pump's turn before the turn answered
    anything, with no other account taking the turn on: its usage limit
    (``turn_ending.LIMIT``) or a sign-in the AI provider refused
    (``turn_ending.REFUSED_SIGN_IN``); "" when it answered or ended otherwise.
    ``answered``: whether the turn in question answered, when it is one
    engine turn of the pump (a system prompt's, ``_give_back_unanswered_prompt``).
    The engine keeps the refused prompt in its own history, so a result put
    back after it may reach the agent a second time (``delivery._keep_refused``)."""
    from core.events import turn_ending
    if (pump.answered if answered is None else answered) or pump.limit_continues:
        return ""
    ending = pump.last_ending
    if ending is not None and ending.reason == turn_ending.LIMIT:
        return turn_ending.LIMIT
    if turn_ending.refuses_sign_in(ending):
        return turn_ending.REFUSED_SIGN_IN
    return ""


def stopped_by_person(pump) -> bool:
    """Whether a person pressed Stop on the pump's turn
    (``ChatStreamPump.stop_by``), not a stop no person pressed on it (an
    access change, an account that left, a session closed by its id, the
    platform's own stop) and not a chat's delete."""
    from core.session.chat_rebuild import STOP_BY_PERSON
    return (bool(getattr(pump, "stopped", False)) and getattr(pump, "stop_by", "") == STOP_BY_PERSON
            and not getattr(pump, "deleting", False))


def unanswered_of(pump) -> bool:
    """Whether the pump's prompt went out (the layer's mark) and its turn
    ended before it answered anything, with no refusal and no other account
    taking it on: a turn lost or stopped, a frame the computer did not
    answer. The engine may hold the prompt, so what the turn carried goes
    back as a second copy (``delivery.keep_unanswered``)."""
    return (bool(getattr(pump, "sent", False)) and not pump.answered and not pump.limit_continues
            and not refusal_of(pump))


async def deliver_prompt(
    chat_id: str,
    text: str,
    *,
    source: str,
    session_id: str = "",
    agent: str = "",
    user_sub: str | None = None,
    role: str,
    notify_payload: dict | None = None,
    pump_event: dict | None = None,
    persist_event: Callable[[str], None] | None = None,
    persistent_fn: DeliverFn | None = None,
    oneshot_fn: DeliverFn | None = None,
    on_outcome: Callable[[DeliveryOutcome], Awaitable[None] | None] | None = None,
    allow_pty: bool = True,
    allow_ws: bool = True,
    allow_live_turn: bool = True,
    hops: int = 0,
    by: str = "",
    cap: str = "",
    nobody_typed: bool = False,
    records: list[dict] | None = None,
) -> DeliveryOutcome:
    """Deliver ``text`` to the chat's session over the best available path.

    ``source`` tags the origin ("delegate_result", …) for logging and future
    per-source routing. ``notify_payload`` is the complete WS-rung notification
    message — its ``session_id``/``chat_id`` keys are overwritten with the
    RESOLVED anchors so the dashboard handler always targets the originating
    chat's current session. ``pump_event`` is a UI event pushed to the live
    pump alongside the WS/pump rungs (best-effort). ``persist_event`` receives
    the resolved chat id ("" when none could be resolved).

    ``on_outcome`` is carried with a PTY-queued item so a close-time handback
    can finish the caller's post-delivery work (e.g. persisting the echo) —
    the direct return value covers the immediate paths.

    ``allow_pty``/``allow_ws``/``hops`` exist for the close-handback re-entry
    (``interactive_session._redeliver_pending``): a handed-back item must not
    ping-pong onto a successor PTY or into the dead-end WS handler, and
    ``hops`` caps the close→handback→close loop.

    ``role`` has no default: a session a rung starts runs at the role its
    caller names (``core/session/chat_rebuild.py`` is the caller of every
    delivery that may start one).

    ``allow_live_turn=False`` never steers into or queues on a turn already
    streaming on the chat (rungs 3a and 3): a person's message sent with a
    key is never folded into someone else's turn, and lands on "none".

    ``cap`` is the role work a capped session set up keeps: a terminal's
    queued item carries it, so its hand-back joins no running turn.

    ``nobody_typed``: a turn no person typed (``chat_rebuild.nobody_typed``).
    It goes into a terminal only when that terminal takes it
    (``_terminal_takes``), at rung 1 and at the one-shot's recovery alike; a
    refusal lands on "none", which the caller keeps.
    """
    from core.session.session_state import (
        _dashboard_notify_queues,
        push_pump_event,
        queue_pump_prompt,
    )
    from storage import database as task_store

    # Exactly-once event persistence across whichever rung is chosen.
    _persisted = False

    def _persist_once(target: str) -> None:
        nonlocal _persisted
        if not _persisted and persist_event is not None:
            _persisted = True
            persist_event(target)

    # Resolve the chat's CURRENT session — it may have been replaced
    # (reconnect, re-warm) since the caller captured its anchor.
    chat = None
    if chat_id:
        chat = await asyncio.to_thread(task_store.get_chat, chat_id)
    target_chat_id = chat_id
    if not target_chat_id and session_id:
        by_session = await asyncio.to_thread(task_store.get_chat_by_session, session_id)
        target_chat_id = by_session["id"] if by_session else ""

    # Sibling-awareness piggyback: server-originated prompts carry the changed
    # parallel-activity line too — the PTY rung writes raw bytes and never
    # passes the layer prepend sites. Hash-deduped per chat, so a downstream
    # layer-site injection won't double it.
    if target_chat_id:
        from core.session import sibling_awareness
        text = await sibling_awareness.prepend_if_changed(target_chat_id, text)

    # Rung 1: a live interactive PTY owns this chat — queue for quiescence
    # injection. The chat is asked, so a session id that drifted across mode
    # toggles / re-warms finds it, and one that names another chat's terminal
    # types nothing into that one; the id answers for a caller with no chat.
    if allow_pty and not drain.holding():
        from core.session import interactive_session
        isess = interactive_session.find_live_for_chat(
            target_chat_id or "", or_session="" if target_chat_id else session_id or "")
        if isess is not None and getattr(isess, "waits_for_machine", False):
            # Its computer is away or has just come back: nothing is typed
            # into nothing. The caller stores the wake, which the terminal's
            # return look hands to it (``hand_stored_wakes_to``).
            logger.info(
                "deliver_prompt[%s]: the chat's terminal waits for its computer, kept: "
                "chat=%s session=%s", source, (target_chat_id or "-")[:8], isess.session_id[:8]
            )
            return await _finish(
                DeliveryOutcome("none", chat_id=target_chat_id or "", session_id=session_id),
                on_outcome,
            )
        if isess is not None and nobody_typed and not await _terminal_takes(target_chat_id or "", isess):
            # A person's own terminal carries no turn nobody typed: the event
            # is written and the caller keeps the turn for that session's end.
            _persist_once(target_chat_id or "")
            logger.info(
                "deliver_prompt[%s]: the chat's terminal does not take it, kept: "
                "chat=%s session=%s", source, (target_chat_id or "-")[:8], isess.session_id[:8]
            )
            return await _finish(
                DeliveryOutcome("none", chat_id=target_chat_id or "", session_id=session_id),
                on_outcome,
            )
        if isess is not None:
            # steer=True: a LOCAL PTY with an open turn injects mid-turn (both
            # TUIs consume typed input between tool calls) — mirrors rung 3a's
            # steer-first semantics for headless. With the turn closed, or on
            # a satellite-attached PTY (turn-end inject by design), the flag
            # is inert and the item waits for quiescence as before.
            # note=True: the prompt's row is the caller's event row (the
            # result's, the wake's), so the transcript tailer skips the
            # journaled copy once the bytes are in the terminal.
            queued = isess.queue_prompt(
                text, source, steer=True, note=True,
                chat_id=target_chat_id or "",
                agent=agent, user_sub=user_sub, role=role, hops=hops,
                persistent_fn=persistent_fn, oneshot_fn=oneshot_fn,
                on_outcome=on_outcome, cap=cap,
            )
            if queued:
                # Persist right after the enqueue (synchronous — the drain task
                # can't run before this coroutine yields): the injection may
                # happen much later, but the event is durable now. A FAILED
                # queue falls through un-persisted so the WS rung's handler
                # can't double-persist.
                _persist_once(target_chat_id or "")
                logger.info(
                    "deliver_prompt[%s]: queued on interactive PTY, "
                    "session=%s", source, isess.session_id[:8]
                )
                outcome = DeliveryOutcome(
                    "pty", chat_id=target_chat_id or "",
                    session_id=isess.session_id,
                )
                return await _finish(outcome, on_outcome)
            # Session died between lookup and queue — fall through (the event
            # is persisted; later rungs skip the duplicate via _persist_once).

    # Rung 2: WS connected — the dashboard handler drives the turn AND owns
    # the event persistence on this path. The chat's CURRENT session is
    # preferred over the caller's captured anchor: a queue registered under a
    # replaced sid is stale until that session's close drops it, and routing
    # under it hands the handler a dead target.
    notify_queue = None
    if chat and chat.get("session_id"):
        current_sid = chat["session_id"]
        queue = _dashboard_notify_queues.get(current_sid)
        if queue:
            notify_queue = queue
            session_id = current_sid
    if not notify_queue and session_id:
        notify_queue = _dashboard_notify_queues.get(session_id)

    logger.info(
        "deliver_prompt[%s]: session=%s, "
        "chat=%s, "
        "notify_queue=%s",
        source, session_id[:8] if session_id else '-',
        target_chat_id[:8] if target_chat_id else '-', 'found' if notify_queue else 'not found'
    )

    # Liveness gate: the WS handler can only run the turn on a session that is
    # actually alive — a dead/reaped target must take the ladder instead
    # (persistent/one-shot warm it, or the durable wake replays on the next
    # warmup). Only a POSITIVE dead verdict skips the route; a resolution
    # failure keeps the old behavior.
    if notify_queue and session_id:
        try:
            # The layer that HOLDS the session answers: a chat on a machine
            # is the remote layer's, which the engine's own layer never holds.
            # One a machine holds elsewhere than the chat's place (a move whose
            # close failed) takes the ladder: the handler runs on the chat's.
            from core.remote.satellite_connection import get_connection_manager
            from core.session.session_manager import live_session
            live = live_session(session_id)
            # A compute machine serves the platform's place: a session it
            # holds agrees with the chat's pin ``local``.
            elsewhere = (live is not None and bool(live.machine_id) and not placement.runs_on(
                (chat or {}).get("execution_target") or placement.LOCAL, live.machine_id,
                platform_machine=get_connection_manager().is_compute(live.machine_id)))
            if live is None or elsewhere or not await live.layer.is_session_alive(session_id):
                logger.info(
                    "deliver_prompt[%s]: session %s not "
                    "alive — skipping WS route, using the ladder", source, session_id[:8]
                )
                notify_queue = None
        except (ImportError, ValueError, psycopg.Error):
            logger.warning(
                "deliver_prompt[%s]: liveness resolution failed for "
                "session %s — keeping the WS route",
                source, session_id[:8], exc_info=True,
            )

    if allow_ws and notify_queue and notify_payload is not None and not drain.holding():
        if target_chat_id and pump_event:
            push_pump_event(target_chat_id, pump_event)
        notify_payload["session_id"] = session_id
        notify_payload["chat_id"] = target_chat_id or None
        await notify_queue.put(notify_payload)
        logger.info(
            "deliver_prompt[%s]: routed via dashboard WS, session=%s",
            source, session_id[:8]
        )
        return await _finish(
            DeliveryOutcome("ws", chat_id=target_chat_id or "", session_id=session_id),
            on_outcome,
        )

    # Rungs 3-5 persist the caller's event EXACTLY ONCE before attempting
    # delivery — the event is the source of truth; the echo below is optional.
    _persist_once(target_chat_id or "")

    # Rung 3a: a pump is streaming this chat AND the engine supports mid-turn
    # steering (Codex turn/steer, Claude's stdin frame) — the prompt goes INTO
    # the running turn, consumed at the next tool boundary. Accept =
    # exactly-once (never also queued); reject (turn just ended,
    # review/compaction turn, a parked card, unsupported engine) falls through
    # to the post-turn queue. The chat's OWN layer answers — the remote
    # placement for a chat pinned to a satellite (the local engine layer
    # never owns that session, so it refused every remote steer) — and only
    # a pump whose kind takes a steer is asked (a meeting or phone turn keeps
    # the queue, like the dashboard's own steer branch).
    if target_chat_id and allow_live_turn:
        from core.events.stream_pump import _active_pumps
        from core.session import session_kind as _kind
        _pump = _active_pumps.get(target_chat_id)
        from core.events import input_queue
        # A turn whose session a close waits to take at its end (a team
        # switch's) takes no prompt in: it waits for the next session.
        if (_pump is not None and not _pump.is_done
                and getattr(_pump, "source_type", _kind.DASHBOARD.source_type)
                in _kind.STEERABLE_SOURCE_TYPES and not input_queue.close_waits(target_chat_id)):
            _layer = await chat_layer(chat or {})
            if _layer is not None and await _layer.steer(_pump.session_id, text):
                if pump_event:
                    push_pump_event(target_chat_id, pump_event)
                logger.info(
                    "deliver_prompt[%s]: steered into live turn, "
                    "chat=%s", source, target_chat_id[:8]
                )
                return await _finish(
                    DeliveryOutcome(
                        "steer", chat_id=target_chat_id,
                        session_id=_pump.session_id,
                    ),
                    on_outcome,
                )

    # Rung 3: a pump is streaming this chat — queue for in-context delivery
    # after the current turn (system=True: no user bubble). Only pumps whose
    # producer drains system_queue accept (pump.system_queue_consumer) — a
    # task/scheduler pump refuses instead of swallowing the prompt forever.
    if allow_live_turn and target_chat_id and queue_pump_prompt(target_chat_id, text, system=True,
                                                                records=records):
        if pump_event:
            push_pump_event(target_chat_id, pump_event)
        logger.info(
            "deliver_prompt[%s]: queued on pump, chat=%s",
            source, target_chat_id[:8]
        )
        return await _finish(
            DeliveryOutcome("pump", chat_id=target_chat_id, session_id=session_id),
            on_outcome,
        )

    # A live pump we could NOT queue on (non-consumer producer — a mid-run
    # task lane receiving a nested delegate's result) also blocks the
    # persistent/one-shot rungs: both would drive a SECOND producer onto the
    # same chat/session (pump-registry clobber + dual-writer). Land on "none"
    # — the persisted event carries the result and the caller parks a durable
    # wake for the next turn chokepoint.
    if target_chat_id:
        from core.events.stream_pump import _active_pumps as _pumps_now
        _live_pump = _pumps_now.get(target_chat_id)
        if _live_pump is not None and not _live_pump.is_done:
            logger.info(
                "deliver_prompt[%s]: live non-consumer pump on "
                "chat=%s — deferring to durable wake",
                source, target_chat_id[:8]
            )
            return await _finish(
                DeliveryOutcome("none", chat_id=target_chat_id, session_id=session_id),
                on_outcome,
            )

    # Rung 4: persistent session alive, no pump. With a chat the rung runs a
    # headless pump turn (visible: chat_status, live attach, unread) and
    # returns "" — the pump persisted the echo itself; the chat-less form
    # collects the response text directly for the pending-result flow.
    response: str | None = None
    path = "none"
    tried = False
    # The ride and the one-shot bring a turn up for ``user_sub`` (``by``: who
    # set up a turn of no person) from their first moment. With neither, no
    # turn comes up here (a kept wake). Its rung bounds the mark: the probe, admission and
    # start time out, and a running turn is its pump's, which the stall watchdog ends.
    with (delivering(target_chat_id if persistent_fn or oneshot_fn else "", user_sub, by),
          _handed_back() as turns):
        if persistent_fn is not None:
            tried = True
            response = await persistent_fn(
                session_id, agent, text, user_sub=user_sub, role=role,
                chat_id=target_chat_id or "",
            )
            if response is not None:
                path = "persistent"

        # Rung 5: session dead — one-shot --resume. Guarded: a --resume while a
        # live PTY holds this session/chat would spawn a SECOND CLI on the same
        # transcript (dual-writer fork); an in-flight warmup (mode-toggle re-warm)
        # is about to own it the same way. A refusal no longer strands the echo:
        # the event is already persisted, and when the blocker is a warmup/live
        # PTY we wait for it to settle and queue on the fresh session's PTY
        # instead (interactive chats get their delegate results interactively).
        if response is None and oneshot_fn is not None:
            inflight_evt: asyncio.Event | None = None

            def _release_inflight() -> None:
                nonlocal inflight_evt
                if inflight_evt is None:
                    return
                if _oneshot_inflight.get(target_chat_id) is inflight_evt:
                    _oneshot_inflight.pop(target_chat_id, None)
                inflight_evt.set()
                inflight_evt = None

            if target_chat_id:
                # Registered BEFORE the blocked check (see _oneshot_inflight).
                inflight_evt = asyncio.Event()
                _oneshot_inflight[target_chat_id] = inflight_evt
            try:
                if _oneshot_blocked(session_id, target_chat_id):
                    _release_inflight()  # refusing — never wait while holding a claim
                    logger.info(
                        "deliver_prompt[%s]: one-shot refused — live interactive "
                        "session/warmup holds chat=%s",
                        source, target_chat_id[:8] if target_chat_id else '-'
                    )
                    if allow_pty and target_chat_id and not drain.holding():
                        retry = await _queue_on_pty_after_warmup(
                            target_chat_id, text, source, nobody_typed=nobody_typed,
                            agent=agent, user_sub=user_sub, role=role, hops=hops,
                            persistent_fn=persistent_fn, oneshot_fn=oneshot_fn,
                            on_outcome=on_outcome,
                        )
                        if retry is not None:
                            return await _finish(retry, on_outcome)
                else:
                    tried = True
                    response = await oneshot_fn(
                        session_id, agent, text, user_sub=user_sub, role=role,
                        chat_id=target_chat_id or "",
                    )
                    if response is not None:
                        path = "oneshot"
            finally:
                _release_inflight()

    return await _finish(
        DeliveryOutcome(
            path, response=response,
            chat_id=target_chat_id or "", session_id=session_id, tried=tried,
            refusal=refusal_of(turns[-1]) if path != "none" and turns else "",
            unanswered=path != "none" and bool(turns) and unanswered_of(turns[-1]),
            stopped=path != "none" and bool(turns) and stopped_by_person(turns[-1]),
        ),
        on_outcome,
    )


async def _terminal_takes(chat_id: str, isess) -> bool:
    """Whether a turn nobody typed may go into ``isess``, the chat's live
    terminal: asked of that terminal's own session (``spender.serves_lane``),
    as the hand-off of stored wakes asks it, never of the session the chat's
    row names. A terminal that starts anew runs under a new id before the row
    is written."""
    if not chat_id:
        return True
    from core.config import spender
    return await asyncio.to_thread(
        spender.serves_lane, chat_id, isess.session_id, built_for=getattr(isess, "payer", None))


async def _queue_on_pty_after_warmup(
    chat_id: str,
    text: str,
    source: str,
    *,
    nobody_typed: bool = False,
    **context,
) -> DeliveryOutcome | None:
    """A refused one-shot's recovery: wait (bounded) for the blocking warmup
    to settle, then queue the prompt on the chat's live PTY for quiescence
    injection. Returns the ``pty`` outcome, or None when no live session
    materialized (caller falls through to the plain refusal — the event row
    is already persisted)."""
    from core.session import interactive_session, warmup_registry

    deadline = time.monotonic() + _ONESHOT_WARMUP_WAIT_S
    # A newer warmup of the chat may follow the one waited for: the entry is
    # read again after each wake.
    while (inflight := warmup_registry.get(chat_id)) is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(inflight.completed.wait(), remaining)
        except TimeoutError:
            break
    isess = interactive_session.find_live_for_chat(chat_id)
    if isess is None or not isess.alive:
        return None
    if nobody_typed and not await _terminal_takes(chat_id, isess):
        # The warm-up made a person's own terminal: the turn is kept.
        return None
    if not isess.queue_prompt(text, source, chat_id=chat_id, note=True, **context):
        return None
    logger.info(
        "deliver_prompt[%s]: one-shot refusal recovered — queued on the "
        "warmed PTY, session=%s, chat=%s",
        source, isess.session_id[:8], chat_id[:8]
    )
    return DeliveryOutcome("pty", chat_id=chat_id, session_id=isess.session_id)


def _oneshot_blocked(session_id: str, chat_id: str) -> bool:
    """True when a ``--resume`` one-shot would dual-write a live interactive
    session's transcript (same sid OR any live PTY on the chat — mode toggles
    reuse the JSONL under a new sid) or race an in-flight warmup re-warm."""
    from core.session import turn_holder as th
    return bool(th.taken({"id": chat_id}, (th.TERMINAL, th.WARMING), session_id=session_id))


async def _finish(
    outcome: DeliveryOutcome,
    on_outcome: Callable[[DeliveryOutcome], Awaitable[None] | None] | None,
) -> DeliveryOutcome:
    """Run the caller's post-delivery hook (echo persistence etc.) and return
    the outcome. The hook also rides PTY-queued items so a close-time handback
    finishes the same work — call sites must therefore tolerate both timings."""
    if on_outcome is not None:
        try:
            res = on_outcome(outcome)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            logger.exception("deliver_prompt: on_outcome hook failed")
    return outcome
