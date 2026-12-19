"""One rebuild of a chat's engine session: close what is live keeping the
transcript, then run a turn on a session built from scratch.

Three names. ``close_chat_session`` is the one closer: the terminal of a
chat, its headless session on this host, or its session on a machine. It
never removes a transcript, a rollout or a thread id, so the engine's own
resume finds the conversation again. ``closed`` is the hold a rebuild takes
while it closes (the chat's queue claim and the warm-up registry), with the
idle check under it. ``rebuild_and_resume`` runs a turn with no socket: it
rides the chat's live session or starts one through the delivery ladder
(``core/session/session_delivery.py``), resumed by the engine's own means or
fresh from the history when nothing can be resumed.

Nothing is defaulted that decides what a session may do: the role, the mode,
the kind of session and the builder are the caller's words. A session this
module starts is built from the stored state of that moment (the agent's
tools, the person's accounts and role, the chat's place), never from the
session it replaces, so a rebuild widens nothing.

A start that carries no turn is a socket's own (the switch between a
terminal and a headless chat, the plan's fresh start): it closes here and
starts through the dashboard's funnel, which adopts the session into the
socket and answers with frames.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.session.session_delivery import DeliveryOutcome

logger = logging.getLogger("otodock.session-delivery")

#: The builder of a session this module starts. ``AS_CHAT``: what the
#: person's own warm-up of the chat builds (``build_agent_config``), at the
#: role the dashboard reads for them at that moment. ``AS_WAKE``: the
#: delivery's own builder (``wake_session._spawn_wake_session``), for a
#: session that runs as whoever a stored wake names.
AS_CHAT = "chat"
AS_WAKE = "wake"
BUILDS = frozenset({AS_CHAT, AS_WAKE})

#: The sources of a rebuilt turn whose text a person wrote: such a turn is
#: theirs to pay for in whatever chat it lands (``core/config/spender.py``).
#: A reload, a continue and a limit's continuation resume a person's cut
#: turn and build that person's own session (``AS_CHAT``): theirs too. What
#: is left, a delegated result, a scheduled wake or a move's resume built
#: as a wake, is a turn nobody typed (``nobody_typed``).
TYPED = frozenset({"api_key"})


def nobody_typed(source: str, build: str) -> bool:
    """Whether a rebuilt turn is nobody's own: not a person's typed text
    (``TYPED``), and not the platform's resume of a person's cut turn,
    which builds that person's own session (``AS_CHAT``). Such a turn in a
    lane's chat is paid as the lane's newest round, and never rides a live
    session that serves another person (``rebuild_and_resume``)."""
    return source not in TYPED and build != AS_CHAT

def carries_wake(identity: str | None, person: str, creator: str, *, built_for: str = "") -> bool:
    """Whether a session whose identity is ``identity`` (``spender.session_person``:
    a sub, "" the agent's own session, None unknown) carries a wake of
    ``person`` ("" nobody) created by ``creator`` (``wake_creator``), whatever
    the session's mode: a wake of a person on that person's session, or on a
    session of no person that this person's own wake started
    (``built_for``, ``session_state.built_for``: it runs at their role or
    below); a wake that names nobody on a session of no person or of its
    creator. Never on a session whose context names another person."""
    if identity is None:
        return False
    if person:
        return identity == person or (identity == "" and built_for == person)
    return identity == "" or (bool(creator) and identity == creator)


def carries_wake_on(session_id: str, person: str, by: str, chat_id: str) -> bool:
    """``carries_wake`` for the live session ``session_id`` (its identity and
    whom it was started for) and a wake of ``person`` that ``by`` created,
    on ``chat_id``'s agent (``wake_creator``). Synchronous: the DB executor."""
    from core.config import spender
    from storage import database as task_store
    chat = task_store.get_chat(chat_id) if chat_id else None
    creator = "" if person else wake_creator(by, (chat or {}).get("agent") or "")
    return carries_wake(spender.session_person(session_id), person, creator,
                        built_for=built_for_now(session_id, (chat or {}).get("agent") or ""))


def built_for_now(session_id: str, agent: str) -> str:
    """``session_state.built_for`` while its person's role on ``agent`` still
    reaches the role the session was built with, "" otherwise: a person
    lowered since rides it no more. Synchronous: the DB executor."""
    from auth.providers import acting_role_of
    from core.session import session_state
    person = session_state.built_for(session_id)
    own = acting_role_of(person, agent) if person and agent else ""
    return person if own and within_cap(own, session_state.built_role(session_id)) else ""


def note_built_for_creator(session_id: str, creator: str, agent: str) -> None:
    """A wake of nobody that ``creator`` set up started ``session_id``: it is
    noted as built for them (``session_state.built_for``, their own wakes
    ride it) only when it was built at or below their own role on ``agent``.
    Synchronous: the DB executor."""
    from auth.providers import acting_role_of
    from core.session import session_state
    own = acting_role_of(creator, agent) if creator and agent else ""
    if session_id and own and within_cap(own, session_state.built_role(session_id)):
        session_state.note_built_for(session_id, creator)


def within_cap(cap: str, built: str) -> bool:
    """Whether a session built at ``built`` carries work that keeps ``cap``
    (``auth/providers.work_cap``): no cap, or a session built at or below it
    (one with no registered role carries none)."""
    from auth import roles
    return not cap or (bool(built) and roles.rank(built) <= roles.rank(cap))


def cap_taker(session_id: str) -> Callable[[dict], bool]:
    """Which stored wakes a turn on ``session_id`` carries on a chat nobody
    shares: every one but a capped record above the role the session was
    built at (``within_cap``)."""
    from core.session import session_state
    built = session_state.built_role(session_id)
    return lambda record: within_cap(record.get("cap") or "", built)


def turn_taker(take: Callable[[dict], bool], typed: bool) -> Callable[[dict], bool]:
    """``take`` for a turn on a page: a wake the engine refused waits for
    its person's own turn (``typed``) through its hold
    (``delivery.held_after_refusal``)."""
    if typed:
        return take
    from services.scheduler.delivery import held_after_refusal
    return lambda record: take(record) and not held_after_refusal(record)


def takes_wake(identity: str | None, agent: str, *, built_for: str = "",
               built: str = "", lane: bool = False) -> Callable[[dict], bool]:
    """Which stored wakes and notes a turn on a session whose identity is
    ``identity`` carries on a judged chat (``visibility.judged``), by
    ``carries_wake``: a wake that names nobody and no creator (the agent's
    own work) only on a session of no person. A note of the agent's own work
    (a meeting it convened) is context, not work: the chat's next typed turn
    carries it, whoever types. On a typist's session of a chat the agent
    works in as itself (``lane``) a wake that names nobody is its round's.
    The rest stay stored for their own delivery.
    Synchronous: the DB executor (``wake_creator``)."""
    from storage.chat.db_chats import WAKE_NOTE

    def take(record: dict) -> bool:
        if not within_cap(record.get("cap") or "", built):
            return False
        person = record.get("person") or ""
        creator = wake_creator(record.get("by") or "", agent)
        if record.get("kind") == WAKE_NOTE and not person and not creator:
            return identity is not None
        if lane and not person:
            return False
        return carries_wake(identity, person, creator, built_for=built_for)
    return take


def wake_creator(by: str, agent: str) -> str:
    """The person who created a wake that names nobody, "" for the agent's
    own work (no creator, the agent itself or any agent's name).
    Synchronous: the DB executor."""
    from storage.agents import agent_store
    if not by or by == agent or agent_store.agent_exists(by):
        return ""
    return by


def judged_chat(chat_id: str) -> bool:
    """``visibility.judged`` for a chat named by its id. Synchronous: the DB
    executor."""
    from core.session import visibility
    from storage import database as task_store
    chat = task_store.get_chat(chat_id) if chat_id else None
    return chat is not None and visibility.judged(chat)


def wake_taker(chat_id: str, session_id: str) -> Callable[[dict], bool] | None:
    """``takes_wake`` for a turn on ``session_id``: None (every record) on a
    chat that is not judged, else the rule for that session's identity
    (``spender.session_person``). Synchronous: the DB executor."""
    from core.config import spender
    from core.session import visibility
    from storage import database as task_store
    chat = task_store.get_chat(chat_id) if chat_id else None
    if not chat:
        return None
    if not visibility.judged(chat):
        return cap_taker(session_id)
    from core.session import session_state
    return takes_wake(spender.session_person(session_id), chat.get("agent") or "",
                      built_for=built_for_now(session_id, chat.get("agent") or ""),
                      built=session_state.built_role(session_id), lane=chat.get("origin") == "delegated")


#: The mode word a wake of a person's chat passes: never a mode itself. The
#: session it starts takes the chat's own mode, read from the row once the
#: wake holds its slot (``own_mode``), so a mode lowered while it waited is
#: the one it runs in.
CHAT_OWN_MODE = "chat-own"


@dataclass(frozen=True)
class WakeBuild:
    """What a session a wake starts takes: the builder, the mode word and
    the kind (``wake_build``)."""

    build: str
    mode: str
    kind: str


def calls_leftover(chat: dict | None, session_id: str) -> bool:
    """Whether ``session_id``, in a chat a call wrote for a person (a
    Shared-only agent's shared chat included), is a call's own that outlived
    its call: no call of this process holds it any more (its close failed, a
    socket ended without its teardown, a restart ended the call). Only a
    session the index records as a chat's is the chat's own: the session
    index is written behind the security index, so a crash can leave a
    call's context with no kind beside it. No turn of the chat runs on such
    a session: the dashboard's start closes it, a wake replaces it, recovery
    declines it (``run_readopt._a_cut_call``) and a driven turn does not
    count it as the chat's. Synchronous: memory reads."""
    from core.session import session_kind, session_state, visibility
    from services.phone import call_chats
    if not chat or not session_id or visibility.is_phone_chat_owner(chat.get("user_sub") or ""):
        return False
    if (session_kind.of_chat(chat) is not session_kind.PHONE
            or session_state.get_session_client_type(session_id) == session_kind.DASHBOARD.name):
        return False
    return call_chats.held_by(chat.get("id") or "") != session_id


def persons_chat(chat: dict | None, person: str | None) -> bool:
    """Whether the chat is this person's to run as: their own chat, or the
    agent's shared chat of an agent that is Shared-only now. Synchronous
    (the agent's mode is read): call it on the DB executor."""
    from core.session.visibility import is_shared_only, shared_chat_owner
    agent = (chat or {}).get("agent") or ""
    if not person or not agent:
        return False
    owner = (chat or {}).get("user_sub") or ""
    if owner == person:
        return True
    return owner == shared_chat_owner(agent) and is_shared_only(agent)


def wake_build(chat: dict | None, person: str | None, role: str) -> WakeBuild:
    """The one decision of what a wake of ``chat`` starts: a person's own
    dashboard chat, or one a call wrote for them once the call ended
    (``visibility.runs_as_chat``), is built as the chat (``AS_CHAT``, its own
    mode, the dashboard kind); every other chat as today, a session nobody drives
    (``AS_WAKE``, the unattended mode, no kind). Never the chat's build for
    an outside person, a task run's, a worker's or a machine's own CLI chat.
    Synchronous: call it on the DB executor."""
    from auth import roles
    from core.permission_modes import UNATTENDED_MODE
    from core.session import session_kind, visibility
    unattended = WakeBuild(AS_WAKE, UNATTENDED_MODE, "")
    if (not chat or not person or roles.is_external(role)
            or not visibility.runs_as_chat(chat)
            or chat.get("origin") in ("delegated", "otodock")
            or not persons_chat(chat, person)):
        return unattended
    return WakeBuild(AS_CHAT, CHAT_OWN_MODE, session_kind.DASHBOARD.name)


def new_chat_mode(agent: str, owner: str, role: str, word: str = "") -> str:
    """The mode a new chat of ``owner`` on ``agent`` is stored with: the
    person's pick ``word``, and with none Auto, the page's own seed when it
    holds no pick of theirs. An agent's shared chat made below the editor
    role stores Ask: it runs as the agent, so no pick of theirs stays on it.
    The warm-up holds the word against the modes the chat's engine offers.
    A chat a call wrote for a person takes this too: after the call it is
    theirs. Synchronous."""
    from auth import roles
    from core.permission_modes import ASK_MODE, AUTO_REVIEW_MODE, entry_mode
    from core.session.visibility import is_shared_chat_owner
    if is_shared_chat_owner(owner) and not roles.can_edit(role):
        return ASK_MODE
    return entry_mode(word or AUTO_REVIEW_MODE)


def own_mode(chat: dict) -> str:
    """The mode a wake of a person's chat runs in: the chat's own, Ask when
    the row holds a word no person picks (it fails closed)."""
    from core.permission_modes import ASK_MODE, STORED_ONLY_MODES
    mode = chat_mode(chat)
    return ASK_MODE if mode in STORED_ONLY_MODES else mode


class ChatBusy(Exception):
    """The chat is taken (a turn, a warm-up, a move, another rebuild): a
    rebuild that closes never runs under it. Its text says when one session
    of the chat was closed before the turn opened."""


@dataclass(frozen=True)
class Closed:
    """What ``closed`` holds: the chat's row read under the hold, whether a
    live session was closed, and the sentence that names the background work
    that ended with it ("" for none)."""

    chat: dict
    was_live: bool
    ended: str = ""


#: What holds a chat's turn open (``open_turn``): a running pump, a one-shot
#: delivery on its way, a card waiting on a person, a terminal.
OPEN_PUMP, OPEN_ONESHOT, OPEN_PROMPT, OPEN_TERMINAL = "pump", "oneshot", "prompt", "terminal"


@dataclass(frozen=True)
class OpenTurn:
    """What holds a chat's turn open: its kind and the object itself (the
    pump, the one-shot's event, the session id a card waits on, the
    terminal), compared by identity when a reader looks again."""
    kind: str
    holder: object


def open_turn(chat: dict) -> OpenTurn | None:
    """What holds a turn open on a chat whose holder owns its warm-up
    registry entry: a pump running, a one-shot delivery in flight, a card
    waiting on a person, a terminal's turn, a terminal parked on its question
    or holding the background work its last Stop reported (the reaper's busy
    reasons). None when nothing does. No await: read with the act it guards."""
    from core.events.stream_pump import _active_pumps
    from core.session import interactive_registry, interactive_session, session_delivery
    from core.session.session_state import has_pending_prompt
    cid, sid = chat.get("id") or "", chat.get("session_id") or ""
    pump = _active_pumps.get(cid)
    if pump is not None and not pump.is_done:
        return OpenTurn(OPEN_PUMP, pump)
    inflight = session_delivery.oneshot_inflight(cid)
    if inflight is not None:
        return OpenTurn(OPEN_ONESHOT, inflight)
    if sid and has_pending_prompt(sid):
        return OpenTurn(OPEN_PROMPT, sid)
    isess = interactive_session.find_live_for_chat(cid)
    if isess is not None and (isess.turn_open or isess.question_parked or isess.submit_settling
                              or interactive_registry.background_reported(isess)):
        return OpenTurn(OPEN_TERMINAL, isess)
    return None


def turn_open_while_held(chat: dict) -> bool:
    """Whether a turn is open on the chat (``open_turn``). No await: read with
    the close it guards."""
    return open_turn(chat) is not None


def chat_mode(chat: dict) -> str:
    """The chat's own permission mode, as its engine offers it. Synchronous
    (the engine is read from the chat's agent)."""
    from core.permission_modes import offered_mode
    from core.session.session_manager import get_layer_capabilities
    from services.remote import chat_targets
    caps = get_layer_capabilities(chat_targets.chat_engine(chat))
    stored = chat.get("permission_mode") or ""
    return (offered_mode(stored, caps.permission_modes) if caps and caps.permission_modes
            else offered_mode(stored))


def live_terminals(chat_id: str) -> tuple:
    """The chat's live terminals now, as objects: one started later under the
    same id is another."""
    from core.session import interactive_session
    return tuple(t for t in interactive_session.live_sessions() if chat_id and t.chat_id == chat_id)


def still_live(chat: dict, session_id: str, terminals: tuple) -> bool:
    """Whether what a chat had live at a moment still is: the session its row
    named, held and still the row's, or one of its terminals of then."""
    from core.session import session_state
    if session_id and chat.get("session_id") == session_id and session_state.session_is_held(session_id):
        return True
    return any(t.alive for t in terminals)


#: How often a chat's terminals are read again behind a close: a respawn can
#: leave a second one for a moment, and a close that failed left its own.
_TERMINAL_READS = 4


#: How long a stop waits for the turn it stopped to end.
REPLY_ENDS_S = 5.0


#: Who stopped a turn (``note_stopped``).
STOP_BY_PERSON = "person"
STOP_BY_PLATFORM = "platform"


def mark_stopped(pump, *, by: str) -> None:
    """The one setter of a pump's stop (``stopped``, and who stopped it in
    ``stop_by``), at every door: the page's Stop, a run's Stop and
    ``offboarding_sessions.stop_turn``. A person's Stop, once set on the
    turn, stays: a later stop of the platform on the same turn does not make
    it one try (``session_delivery.stopped_by_person``)."""
    pump.stopped = True
    if getattr(pump, "stop_by", "") != STOP_BY_PERSON:
        pump.stop_by = by


def note_stopped(chat_id: str, session_id: str, *, by: str,
                 graceful: bool = False) -> Awaitable[object] | None:
    """A turn was stopped: the one note of it. On the session the turn runs
    on, at once (before the caller awaits anything): no check judges the cut
    turn or starts a fix round, a task's settle ends on it. A person's Stop
    also sets the chat's flags on its lane (``db_chats.mark_turn_aborted``),
    whose job is the answer for a caller that must have them written before
    the engine's abort. A stop the platform made sets no flag: the run's end
    is the platform's, never a person's interruption."""
    from core.events import chat_writer
    from core.session import session_events
    from storage import database as task_store
    if session_id:
        session_events.note_stop(session_id)
        # A tool's job not yet handed on stops with the reply.
        from services.tool_jobs import jobs as tool_jobs
        tool_jobs.stop_session(session_id)
    if by != STOP_BY_PERSON or not chat_id:
        return None
    return chat_writer.submit(chat_id, functools.partial(task_store.mark_turn_aborted, chat_id, graceful),
                              label="abort_flags")


async def stop_running_turn(session_id: str, *, by: str) -> bool:
    """Stop the turn that runs on ``session_id`` as the Stop button's hard
    path stops it, before its session is closed, False when none runs. Its
    waiting cards are denied first, and again with the abort, so a card the
    engine raised while the chat's row took the stop is denied too. The row
    says it was stopped, the engine is interrupted, what waits in the chat's
    queue goes back to its authors, and the reply's end and the pump's own
    are waited for (``REPLY_ENDS_S``): until then a switch still counts it.
    ``by``: who stops it, on the pump (``offboarding_sessions.stop_turn``)."""
    import asyncio

    from core.session import session_manager
    from core.session.session_state import resolve_session_permissions
    from services.agents import offboarding_sessions
    pump = offboarding_sessions.running_pump(session_id)
    if pump is None:
        return False
    resolve_session_permissions(session_id, approved=False)
    flags = note_stopped(pump.chat_id or "", session_id, by=STOP_BY_PERSON)
    if flags is not None:
        await flags
    resolve_session_permissions(session_id, approved=False)
    offboarding_sessions.stop_turn(pump, queue_reason="stopped", by=by)
    holder = session_manager.find_layer_for_session(session_id)
    if holder is not None:
        with contextlib.suppress(Exception):
            await holder.abort(session_id)
    ends = {t for t in (getattr(pump, "producer", None), getattr(pump, "_task", None))
            if t is not None and not t.done()}
    if ends:
        await asyncio.wait(ends, timeout=REPLY_ENDS_S)
    return True


async def close_chat_session(chat: dict, *, reason: str, require_idle: bool, lock: bool,
                             headless_only: bool = False, terminals_only: bool = False,
                             terminal_by_id: bool = False, drop_queued: bool = False,
                             drop_away: bool = False, unheld_too: bool = False) -> bool:
    """Close every live session of the chat where it runs, keeping its
    transcript: its terminals, and the headless session under its id (the
    judged one, when the caller passes another than the row's) and under the
    id of each terminal closed. True when one was closed.

    ``require_idle``: refuse (``ChatBusy``) while a turn is open, read with
    no await before each close. A caller that stops a running turn on purpose
    (the switch, whose confirm says so) passes False, and so does one that
    checked under its own hold. ``lock``: close a headless session under its
    layer's session lock, which a delivery into the session holds while it
    sends.

    ``headless_only``: a person's terminal is left alone. ``terminals_only``:
    a headless session is. ``terminal_by_id``: the terminal under the id is
    closed too, for a caller that acts on an id and knows no chat.
    ``drop_queued``: a terminal's queued server prompts go, never handed back
    (the chat goes, or its person lost access).

    A headless session on a machine closes only while its machine is linked:
    one that is away is sent nothing and its record goes with the reaper's
    next pass. ``drop_away``: the record goes now, the machine told nothing,
    for a session that must not be ridden when the machine is back.
    ``unheld_too``: with nothing to close, what the id still holds (a dead
    session's seat and slot) is given back; that answers False. Never for a
    caller that holds its own slot under the id.

    A terminal whose close fails is logged and read again. An error of a
    headless close is the caller's to judge, once every one was tried."""
    from core.session import interactive_session, session_manager
    cid, sid = chat.get("id") or "", chat.get("session_id") or ""
    tried: list = []
    closed = False

    def _refuse_busy() -> None:
        if require_idle and turn_open_while_held(chat):
            raise ChatBusy(f"{cid}: a turn opened after one of its sessions was closed" if closed else cid)

    _refuse_busy()
    for _ in range(0 if headless_only else _TERMINAL_READS):
        terminal = interactive_session.find_live_for_chat(cid)
        if terminal is None and terminal_by_id and all(t.session_id != sid for t in tried):
            terminal = interactive_session.get(sid)
        if terminal is None:
            break
        _refuse_busy()
        # The terminal's close tails its transcript into the chat's rows. A
        # terminal on a machine is closed by the token of its open, so one
        # started again under the id never takes the old one's exit: nothing
        # waits for the machine's report here.
        closed = True
        tried.append(terminal)
        try:
            await interactive_session.close_session(terminal.session_id, reason=reason, drop_queued=drop_queued)
        except Exception:
            logger.exception("chat rebuild: terminal %s of chat=%s did not close (%s)",
                             terminal.session_id[:8], cid[:8], reason)
    failed: Exception | None = None
    ids = [] if terminals_only else [*([sid] if sid else []), *(t.session_id for t in tried)]
    for hid in dict.fromkeys(ids):
        try:
            live = session_manager.live_session(hid)
            if live is None or (live.machine_id and not live.linked and not drop_away):
                continue
            guard: contextlib.AbstractAsyncContextManager = (
                live.layer.session_lock(hid) if lock else contextlib.nullcontext())
            async with guard:
                _refuse_busy()
                await live.layer.close_session(hid)
        except ChatBusy:
            raise
        except Exception as e:  # noqa: BLE001  # the next session of the chat is closed first, then the caller is told
            failed = e
            continue
        closed = True
        logger.info("chat rebuild: session %s of chat=%s closed (%s)", hid[:8], cid[:8], reason)
    if failed is not None:
        raise failed
    if not closed and unheld_too and sid and session_manager.live_session(sid) is None:
        session_manager.release_unheld(sid)
        logger.info("chat rebuild: what session %s of chat=%s still held was released (%s)",
                    sid[:8], cid[:8], reason)
    return closed


@asynccontextmanager
async def closed(chat_id: str, *, reason: str, by: str, claim: object | None = None,
                 hold: Callable[[], bool] | None = None):
    """Hold the chat and close its live session: the chat's queue claim
    (``claim``: the caller's own, else taken here), its warm-up registry
    entry, the row read again, the idle check, the close. Yields ``Closed``.
    ``hold``: the caller's own reason to keep the session for now (a
    terminal's unsent text), read with the idle check, no await before the
    close: ``ChatBusy`` while it holds.
    Leaving it gives the registry entry and the claim back, the caller's
    included, with the queue armed again, so a message that waited goes out.

    Nothing starts a session inside it: the ladder's guards read the hold as
    someone else's turn. ``ChatBusy`` when the chat is taken or a turn is
    open, ``LookupError`` when the chat is gone. ``by``: the sub the hold is
    registered for."""
    from core.events import input_queue
    from core.session import background_leash, warmup_registry
    from storage import database as task_store
    from storage.pg import run_db
    q = await input_queue.loaded(chat_id)
    if claim is None:
        claim = q.try_claim()
        if claim is None:
            raise ChatBusy(chat_id)
    registered = False
    try:
        chat = await run_db(task_store.get_chat, chat_id)
        if not chat:
            raise LookupError(chat_id)
        # A person's warm-up holds no claim: the entry is made only when the
        # chat has none, so this hold's end never removes another's.
        if await warmup_registry.register_new(chat_id, by, chat.get("agent") or "") is None:
            raise ChatBusy(chat_id)
        registered = True
        held = await run_db(task_store.get_chat, chat_id)
        if not held:
            raise LookupError(chat_id)
        if hold is not None and hold():
            raise ChatBusy(chat_id)
        ended = background_leash.ended_sentence(held.get("session_id") or "")
        was_live = await close_chat_session(held, reason=reason, require_idle=True, lock=True)
        yield Closed(chat=held, was_live=was_live, ended=ended if was_live else "")
    finally:
        try:
            if registered:
                await warmup_registry.unregister(chat_id)
        finally:
            # Given back whatever the registry's step did.
            q.release(claim, rearm=True)


#: Where a wake of a judged chat may run (``_wake_place``).
RIDE, RIDE_TERMINAL, ONE_SHOT, RECYCLE, KEEP = "ride", "ride_terminal", "one_shot", "recycle", "keep"

#: The outcome of a wake kept for its own person: stored, replayed later.
KEPT = "kept"


async def _wake_place(chat: dict, person: str | None, *, spawns: bool, by: str = "",
                      cap: str = "") -> str:
    """Where a wake of a judged chat runs: on a live session or terminal
    whose identity carries it
    (``carries_wake``: a wake of a person on that person's session, a wake
    that names nobody on a session of no person or of its creator, ``by``,
    whatever its mode). ``RIDE`` its headless session, ``RIDE_TERMINAL`` its
    terminal; ``ONE_SHOT`` when nothing is live; ``RECYCLE`` an idle headless
    session of another person, for a wake of a person (closed, then the
    one-shot); ``KEEP`` while another turn runs or starts on the chat, or
    background work or a terminal of someone else is open, for a wake of
    nobody, or when the wake may start nothing."""
    from core.config import spender
    from core.session import (
        background_leash,
        interactive_session,
        session_manager,
        session_state,
        turn_holder,
        visibility,
    )
    from storage.pg import run_db
    sub = person or ""
    creator = "" if sub else await run_db(wake_creator, by, chat.get("agent") or "")

    async def _carries(sid: str) -> bool:
        if calls_leftover(chat, sid) or not within_cap(cap, session_state.built_role(sid)):
            return False
        if not await run_db(visibility.judged, chat):
            return True
        return carries_wake(await run_db(spender.session_person, sid), sub, creator,
                            built_for=await run_db(built_for_now, sid, chat.get("agent") or ""))

    terminal = interactive_session.find_live_for_chat(chat.get("id") or "")
    if terminal is not None and terminal.alive:
        return RIDE_TERMINAL if await _carries(terminal.session_id) else KEEP
    sid = chat.get("session_id") or ""
    alive = bool(sid) and session_manager.live_session(sid) is not None
    # A turn running or starting on the chat (``turn_holder.live``, the one
    # answer) keeps the wake for its end, unless it runs on the live session
    # that carries the wake.
    now = turn_holder.live(chat)
    if alive and (now is None or now.session_id == sid) and await _carries(sid):
        return RIDE
    if now is not None:
        return KEEP
    if not alive:
        return ONE_SHOT
    # A wake for nobody never closes a person's session: it waits for its
    # creator's turn or a session of nobody (``takes_wake``).
    if not sub or not spawns or background_leash.holds_session(sid):
        return KEEP
    return RECYCLE


async def rebuild_and_resume(
    chat_id: str,
    text: str,
    *,
    source: str,
    person: str | None,
    role: str,
    mode: str,
    kind: str,
    build: str,
    session_id: str = "",
    agent: str = "",
    spawns: bool = True,
    fresh_without_session: bool = False,
    notify_payload: dict | None = None,
    pump_event: dict | None = None,
    persist_event: Callable[[str], None] | None = None,
    on_outcome: Callable[[DeliveryOutcome], Awaitable[None] | None] | None = None,
    allow_pty: bool = True,
    allow_ws: bool = True,
    allow_live_turn: bool = True,
    hops: int = 0,
    by: str = "",
    stores_when_held: bool = True,
    cap: str = "",
    records: list[dict] | None = None,
) -> DeliveryOutcome:
    """Run ``text`` as a turn of the chat, on its live session or on one
    started for it, with no socket.

    ``person`` is the sub the session runs as (None: the agent itself) and
    ``role`` their role, read by the caller at that moment and read again by
    the rung that starts a session. ``mode`` and ``kind`` are the permission
    mode and the kind of session a started session takes (``CHAT_OWN_MODE``:
    the chat's own, read when the session is built), ``build`` its builder
    (``AS_CHAT`` or ``AS_WAKE``). None of the five has a default.

    A caller that rebuilds closes first, under ``closed``, and calls this
    once the hold is given back, so the turn runs on a session built now.
    ``spawns`` False: the turn rides a live process only (a wake that runs
    as nobody below the editor tier starts no session). A wake built as
    nobody's in a chat a call holds never starts one either: it rides the
    call's session or is kept, so nothing it starts lands after the hang-up. ``fresh_without_session``: a
    chat with no session at all starts fresh, its pending history seed ahead
    of the turn. ``by``: the creator whose role a wake that names nobody
    runs at, stored with it when it is kept. ``stores_when_held`` False: a
    caller that resumes a person's own turn (a restart's continue, a move's
    or a reload's resume) gets "none" where another person holds a judged
    chat, nothing stored, and its own undo runs (it is never told ``kept``).
    ``cap``: the role work a capped session set up keeps
    (``auth/providers.work_cap``): on every chat it rides only a session
    built at or below it, else it is placed as for another person.
    ``records``: the stored records ``text`` was claimed from (a replay's,
    a report's): a wake kept here puts them back as they were; without
    them (a continuation's wake, a check-back) the kept wake is a first
    store.
    The other arguments are the ladder's own
    (``session_delivery.deliver_prompt``), and so is the answer.

    A rung that raises is the caller's to recover from: each caller keeps
    its own undo (a stored wake, a row taken back).
    """
    if build not in BUILDS:
        raise ValueError(f"unknown session build: {build!r}")
    if build == AS_CHAT and not person:
        raise ValueError("a chat-built session runs as a person")
    if mode == CHAT_OWN_MODE and build != AS_CHAT:
        raise ValueError("only a chat-built session takes the chat's own mode")
    if not role:
        raise ValueError("a rebuild names the role its session runs at")
    from services.phone import call_chats
    if build == AS_WAKE and call_chats.holds(chat_id):
        # A call writes there: the turn rides the call's session or is kept.
        spawns = False
    # Read at call time: the ladder and its two rungs are what tests patch.
    from core.config import spender
    from core.session import session_delivery
    from services.scheduler import delivery
    from storage.pg import run_db
    # A turn nobody typed into a lane's chat whose live session serves
    # another person never runs on it, and no second process starts on the
    # conversation that session holds: the caller stores the wake, replayed
    # once a session of the lane's person may take it.
    rides = not nobody_typed(source, build) or await run_db(spender.wake_rides, chat_id, session_id)
    if not rides:
        allow_pty = allow_ws = allow_live_turn = False
    # A judged chat's wake acts for its own person: it rides only a session
    # that acts for them, closes an idle one that does not, and is kept for
    # them while someone else's turn is open (a key's turn has its own door).
    place = ""
    started_for = ""  # who created a wake of nobody that may start a session here
    if source not in TYPED and chat_id:
        from core.session import visibility
        from storage import database as task_store
        chat_row = await run_db(task_store.get_chat, chat_id)
        if chat_row and (cap or calls_leftover(chat_row, chat_row.get("session_id") or "")
                         or await run_db(visibility.judged, chat_row)):
            place = await _wake_place(chat_row, person, spawns=spawns, by=by, cap=cap)
            if not person:
                started_for = await run_db(wake_creator, by, chat_row.get("agent") or "")
            if place == RECYCLE:
                try:
                    # The turn is the wake's person's from the close on.
                    with session_delivery.delivering(chat_id, person, by):
                        async with closed(chat_id, reason="a wake acts for its own person",
                                          by=person or agent):
                            pass
                    place = ONE_SHOT
                except (ChatBusy, LookupError):
                    place = KEEP
            if place != RIDE:
                allow_ws = allow_live_turn = False
            if place != RIDE_TERMINAL:
                allow_pty = False
            if place in (ONE_SHOT, KEEP, RIDE_TERMINAL):
                rides = rides and place == ONE_SHOT
            if cap:
                # Kept only where its cap is stored with it: no socket and no
                # running turn's queue parks it.
                allow_ws = allow_live_turn = False
            if notify_payload is not None:
                # Whom the wake is for, as a socket that carries it must keep
                # it: its own person, its creator and the role it runs at.
                notify_payload.update(wake_person=person or "", wake_by=by, wake_role=role)
    persistent = functools.partial(
        delivery._deliver_via_persistent, driven_by=source) if rides and place != ONE_SHOT else None
    # What started the turn rides to the pump that runs it (``driven_by``):
    # a limit that cuts a turn nobody watches reads it (``pool_limits``).
    oneshot = functools.partial(
        delivery._deliver_via_oneshot, permission_mode=mode, client_type=kind, build=build,
        fresh_without_session=fresh_without_session, driven_by=source, cap=cap,
    ) if spawns and rides else None
    outcome = await session_delivery.deliver_prompt(
        chat_id, text, source=source, session_id=session_id, agent=agent,
        user_sub=person, role=role,
        notify_payload=notify_payload, pump_event=pump_event, persist_event=persist_event,
        persistent_fn=persistent,
        oneshot_fn=oneshot,
        on_outcome=None if place == KEEP and stores_when_held else on_outcome,
        allow_pty=allow_pty, allow_ws=allow_ws, allow_live_turn=allow_live_turn, hops=hops,
        by=by, cap=cap, nobody_typed=nobody_typed(source, build), records=records,
    )
    if place == ONE_SHOT and started_for and outcome.path == "oneshot":
        # The session it started is the one the chat names now (a fresh
        # start takes a new id).
        from storage import database as task_store
        started = await run_db(task_store.get_chat, chat_id) or {}
        await run_db(note_built_for_creator, started.get("session_id") or "", started_for,
                     agent or started.get("agent") or "")
    if place != KEEP or not stores_when_held:
        return outcome
    from storage import database as task_store
    # Kept here, once, whatever the caller does with an undelivered wake: the
    # end of the turn that holds the chat, the close of the session or
    # terminal that held it, or its person's next turn replays it. The
    # delivery's take is marked as it stores, and a cancel during the reads
    # after it puts nothing back beside it.
    delivery._took()
    await asyncio.shield(delivery._store_undelivered_wakes(
        chat_id, [text], person=person or "", role=role, by=by, cap=cap, records=records))
    # What held the chat may have let go between the decision and the store:
    # then nothing else would replay it. Only a ride or a one-shot replays: a
    # recycle needs the chat's hold, which may be what kept the wake.
    held = await run_db(task_store.get_chat, chat_id)
    if held and (await _wake_place(held, person, spawns=spawns, by=by, cap=cap)) in (
            RIDE, RIDE_TERMINAL, ONE_SHOT):
        from core.events.stream_pump import replay_noted_wakes
        replay_noted_wakes(chat_id)
    from core.session.session_delivery import DeliveryOutcome
    kept = DeliveryOutcome(KEPT, chat_id=outcome.chat_id or chat_id, session_id=outcome.session_id)
    if on_outcome is not None:
        done = on_outcome(kept)
        if done is not None:
            await done
    return kept
