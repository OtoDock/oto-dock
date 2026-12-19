"""What the permission hook keeps per session: its last activity, the calls it handed to a
terminal's engine that may ask the person, the marks beside the mode (the mode left for Plan,
the engine's paused review, the mode word a terminal last reported, the tools allowed for the
session), a meeting agent's link to its parent chat and pump, and the waits on a person's
answer (open, answered, released, retired)."""

import asyncio
import logging
import time

from core.permission_modes import ASK_MODE

logger = logging.getLogger("otodock")


# session_id -> the mode a session left when it entered Plan (a reject
# goes back to it).
_pre_plan_modes: dict[str, str] = {}


# Sessions whose engine's own review is paused after its decline limit:
# Auto answers with the platform's cards until the next mode change.
_review_paused: set[str] = set()


# session_id -> how often the engine re-entered its review after that limit.
_review_reentries: dict[str, int] = {}


# session_id -> the last mode word an interactive terminal reported in a
# hook call (the terminal follows Shift+Tab on a change of it).
_live_words: dict[str, str] = {}


# session_id -> MCP tool names the user already clicked Allow for this session.
# One Allow per tool per session: without this, default mode re-prompts on
# EVERY call (N cards for N calls of the same tool). MCP tools only — Bash
# risk varies per command, so shell approvals are never remembered.
_session_tool_allows: dict[str, set[str]] = {}


_permission_events: dict[str, asyncio.Event] = {}  # request_id -> event (unblocks hook)


_permission_decisions: dict[str, bool] = {}  # request_id -> approved


# session_id -> set of its pending request_ids. The waiters above are keyed by
# request_id only, so without this index there is no way to release a session's
# pending prompts on abort/close. A warm app-server daemon (Codex) + its MCP
# subprocesses + the stdio interceptor all SURVIVE turn/interrupt, so a pending
# MCP-permission wait would otherwise hang to its 7-day timeout and hold the
# interceptor pipe. resolve_session_permissions() walks this to deny them.
_session_permission_requests: dict[str, set[str]] = {}  # session_id -> {request_id}


_permission_request_sessions: dict[str, str] = {}  # request_id -> session_id (reverse)


# The prompts whose card a caller retires when their wait ends with no answer
# (``watch_prompt``): request_id -> True once the wait ran out or an abort /
# close released it. Only watched ids are recorded, and the caller always
# takes its id back (``took_no_answer``), so the table holds live waits only.
_prompt_watch: dict[str, bool] = {}


# SSE emitters: when a hook requests permission in Ask, this callback
# emits the permission_request/question event to the downstream SSE stream
_permission_emitters: dict[str, asyncio.Queue] = {}  # session_id -> queue of permission requests


# Hook activity tracking: updated every time a permission hook fires for a session.
# Used by settle mode to detect that internal background agents are still working
# (they fire hooks but don't produce stdout stream events).
_session_hook_activity: dict[str, float] = {}  # session_id -> monotonic timestamp


_session_terminal_ask: dict[str, dict[str, float]] = {}  # session_id -> {tool_use_id: monotonic}
# A terminal's call its engine's own reviewer judges: no question shows while
# the reviewer answers, and one may show once it stopped judging. Held like
# an ask by what OtoDock types, never read as a question by a woken
# terminal's notice.
_session_judged_calls: dict[str, dict[str, float]] = {}  # session_id -> {tool_use_id: monotonic}


# Meeting session mapping: links meeting agent sessions back to parent + pump.
# Used by hook_permission() to inherit the parent chat's permission mode and
# route permission prompts to the meeting pump's perm_queue.
_meeting_session_info: dict[str, dict] = {}  # agent_session_id → {parent_session_id, pump_session_id, agent_slug}


# ---------------------------------------------------------------------------
# Hook activity tracking
# ---------------------------------------------------------------------------

def record_hook_activity(session_id: str, *, ago: float = 0.0) -> None:
    """Record that a permission hook fired for this session (tool call in
    progress); ``ago``: as many seconds back (a terminal taken back keeps the
    clock of its last Stop)."""
    _session_hook_activity[session_id] = time.monotonic() - ago


def get_hook_activity(session_id: str) -> float:
    """Get the last hook activity monotonic timestamp for a session."""
    return _session_hook_activity.get(session_id, 0)


def note_terminal_ask(session_id: str, tool_use_id: str = "", *, judged: bool = False) -> None:
    """The hook handed a call to a terminal's engine, which may ask the
    person on screen: the moment, per call, read by a woken terminal's wait
    and ended when that call ran (``end_terminal_ask``). ``judged``: the
    engine's own reviewer answers it, and a question shows only once that
    reviewer stopped judging (``terminal_may_ask`` reads it, the wait does
    not)."""
    calls = _session_judged_calls if judged else _session_terminal_ask
    calls.setdefault(session_id, {})[tool_use_id] = time.monotonic()


def end_terminal_ask(session_id: str, tool_use_id: str = "") -> None:
    """A call finished (``session_events.post_tool``, every placement's
    result of a call, a terminal's tailers included): its question, if it was
    one, is answered. A record with no call id ends at any call that ran."""
    for calls in (_session_terminal_ask, _session_judged_calls):
        asks = calls.get(session_id)
        if not asks:
            continue
        asks.pop(tool_use_id, None)
        asks.pop("", None)
        if not asks:
            calls.pop(session_id, None)


def clear_terminal_asks(session_id: str) -> None:
    """The turn ended: no call of it waits on the person any more (a
    sub-agent's spawn, or an engine whose hook id differs from its result's,
    never reaches ``end_terminal_ask``)."""
    _session_terminal_ask.pop(session_id, None)
    _session_judged_calls.pop(session_id, None)


def terminal_ask_since(session_id: str) -> float:
    """When the oldest call still waiting on the terminal's engine was
    handed to it, 0 when none waits. The tailers end records from a worker
    thread: the values are copied before they are read."""
    asks = _session_terminal_ask.get(session_id)
    return min(list(asks.values()), default=0.0) if asks else 0.0


def terminal_ask_newest(session_id: str) -> float:
    """When the newest call still waiting on the terminal's engine was
    handed to it, 0 when none waits: a second question in one reply starts
    its own first key."""
    asks = _session_terminal_ask.get(session_id)
    return max(list(asks.values()), default=0.0) if asks else 0.0


def terminal_may_ask(session_id: str) -> bool:
    """Whether a question about a call may show on the terminal now: a call
    handed to its engine's question, or one its engine's reviewer judges,
    that has not ended. Nothing OtoDock types goes in meanwhile."""
    return bool(_session_terminal_ask.get(session_id) or _session_judged_calls.get(session_id))


def pre_plan_mode(session_id: str) -> str:
    """The mode the session left when it entered Plan, Ask when unknown."""
    return _pre_plan_modes.get(session_id) or ASK_MODE


def pause_review(session_id: str) -> None:
    """The engine's own review paused (its decline limit came back twice):
    Auto answers with the platform's cards until the mode changes."""
    _review_paused.add(session_id)


def review_paused(session_id: str) -> bool:
    return session_id in _review_paused


def note_review_reentry(session_id: str) -> int:
    """Count one re-entry of the engine's review; the count before it."""
    done = _review_reentries.get(session_id, 0)
    _review_reentries[session_id] = done + 1
    return done


def note_live_word(session_id: str, word: str) -> bool:
    """Record the mode word an interactive terminal reported with a hook
    call; True when it differs from the last one (the word the session was
    spawned with, recorded at its registration, before the first). With no
    word recorded (a session re-adopted after a restart) the first report is
    recorded and is not a change."""
    prev = _live_words.get(session_id)
    _live_words[session_id] = word
    return prev is not None and word != prev


def remember_session_tool_allow(session_id: str, tool_name: str) -> None:
    """Record a user-approved MCP tool so the same tool doesn't re-prompt for
    the rest of this session. Never called for a critical-tier tool — those
    re-prompt per call by design."""
    _session_tool_allows.setdefault(session_id, set()).add(tool_name)


def is_session_tool_allowed(session_id: str, tool_name: str) -> bool:
    """True if the user already clicked Allow for this tool this session."""
    return tool_name in _session_tool_allows.get(session_id, ())


def remembers_tool_allows(session_id: str) -> bool:
    """True if this session holds any tool the user allowed: such a tool
    runs with no card for as long as the session lives."""
    return bool(_session_tool_allows.get(session_id))


def get_permission_queue(session_id: str) -> asyncio.Queue:
    """Get or create a permission request queue for a session."""
    if session_id not in _permission_emitters:
        _permission_emitters[session_id] = asyncio.Queue()
    return _permission_emitters[session_id]


# How long a prompt waits on a person (a permission card, a plan review, a
# question), local and remote alike. A parked prompt keeps its engine process
# alive (the reapers spare a session while one is pending), so it is bounded.
PROMPT_WAIT_S = 3 * 24 * 3600


def has_pending_prompt(session_id: str) -> bool:
    """Whether the session waits on a person: a permission card or a plan
    review (a question waits on nothing: its card is a block of the turn).
    The reapers spare it meanwhile; the prompt's own wait (``PROMPT_WAIT_S``)
    bounds that."""
    return any(
        rid in _permission_events
        for rid in _session_permission_requests.get(session_id, ())
    )


def prompt_waits(request_id: str) -> bool:
    """Whether this prompt's wait is still open (its card can be answered)."""
    return request_id in _permission_events


async def wait_for_permission(
    request_id: str, session_id: str = "", timeout: float = 120.0,
) -> bool:
    """Block until the user responds to a permission request. Returns True if approved.

    ``session_id`` indexes the request so an abort/close can release it;
    pass it for every gate that a warm daemon could leave pending. A request
    opened before (``open_permission_wait``) is adopted with any answer it
    already has.
    """
    event = open_permission_wait(request_id, session_id)
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
        return _permission_decisions.pop(request_id, True)
    except asyncio.TimeoutError:
        # Fail CLOSED: an unanswered gate must never turn into an approval
        # (matches the hook gate's transport-failure posture).
        _note_no_answer(request_id)
        return False
    finally:
        _permission_events.pop(request_id, None)
        if session_id:
            _permission_request_sessions.pop(request_id, None)
            reqs = _session_permission_requests.get(session_id)
            if reqs is not None:
                reqs.discard(request_id)
                if not reqs:
                    _session_permission_requests.pop(session_id, None)


def open_permission_wait(request_id: str, session_id: str = "") -> asyncio.Event:
    """Register a permission request now (it counts as pending and can be
    answered or released) for a wait that starts later."""
    event = _permission_events.get(request_id)
    if event is None:
        event = asyncio.Event()
        _permission_events[request_id] = event
    if session_id:
        _session_permission_requests.setdefault(session_id, set()).add(request_id)
        _permission_request_sessions[request_id] = session_id
    return event


def watch_prompt(request_id: str) -> None:
    """Record whether this prompt's wait ends with no answer: it runs out, or
    an abort or a session close releases it. The caller takes the verdict
    with ``took_no_answer`` once the wait is over."""
    _prompt_watch[request_id] = False


def took_no_answer(request_id: str) -> bool:
    """Whether the watched prompt's wait ended with no answer; forgets it."""
    return _prompt_watch.pop(request_id, False)


def _note_no_answer(request_id: str) -> None:
    if request_id in _prompt_watch:
        _prompt_watch[request_id] = True


def resolve_permission(request_id: str, approved: bool) -> bool:
    """Resolve a pending permission request. True when this answer took it:
    a request that is unknown, or already answered (the waiter leaves a
    loop tick after the first answer, and a second socket's answer can
    land in that tick), is refused so one answer wins."""
    event = _permission_events.get(request_id)
    if event is None or event.is_set():
        return False
    _permission_decisions[request_id] = approved
    event.set()
    return True


def prompt_answered(request_id: str) -> bool:
    """Whether the prompt's wait was answered and its waiter has not left
    yet (an answer in that tick must change nothing more)."""
    event = _permission_events.get(request_id)
    return event is not None and event.is_set()


def get_permission_request_session(request_id: str) -> str | None:
    """The session a pending permission request is bound to.

    ``None`` for an unknown request or one whose ``wait_for_permission``
    call didn't pass a session_id. Responder paths use this to check that
    whoever answers a permission/plan prompt is actually driving the
    session it belongs to.
    """
    return _permission_request_sessions.get(request_id)


def resolve_session_permissions(session_id: str, approved: bool = False) -> int:
    """Release every pending permission request for a session (deny).

    Called on abort / session close / daemon death. Under the warm app-server
    model the daemon, its MCP subprocesses and the stdio interceptor all survive
    ``turn/interrupt`` — nothing drops the in-flight hook connection — so without
    an explicit release a pending wait hangs to its 7-day timeout and holds the
    interceptor pipe. Returns the number of waiters released.
    """
    rids = list(_session_permission_requests.get(session_id, ()))
    released = 0
    for rid in rids:
        _note_no_answer(rid)
        if resolve_permission(rid, approved):
            released += 1
    _session_permission_requests.pop(session_id, None)
    if released:
        logger.info(
            "resolve_session_permissions: released %s pending "
            "permission(s) for session=%s (approved=%s)",
            released, session_id[:8], approved
        )
    return released


def set_meeting_session_info(
    agent_session_id: str,
    parent_session_id: str,
    pump_session_id: str,
    agent_slug: str,
    parent_chat_id: str,
    is_moderator: bool = False,
) -> None:
    """Register a meeting agent session's parent and pump context.

    Called by the meeting orchestrator after creating agent sessions.
    The hook route resolver (api/hooks) uses this to inherit the parent
    chat's permission mode and rebind every out-of-band hook event —
    permission prompts, tool results, media artifacts, subagent stops —
    to the meeting pump's queue and the meeting's parent chat.
    """
    _meeting_session_info[agent_session_id] = {
        "parent_session_id": parent_session_id,
        "pump_session_id": pump_session_id,
        "agent_slug": agent_slug,
        "parent_chat_id": parent_chat_id,
        "is_moderator": is_moderator,
        # Per-turn state of the turn-end backstop (api/hooks): the routing
        # tool the hook saw this turn ("" = none yet) and how much response
        # text the orchestrator has collected — the deny reason and the
        # end_meeting summary salvage read the same number.
        "routed_tool": "",
        "turn_text_chars": 0,
    }


def get_meeting_session_info(agent_session_id: str) -> dict | None:
    """Get meeting context for an agent session, or None if not a meeting session."""
    return _meeting_session_info.get(agent_session_id)


def meeting_session_of(pump_session_id: str, agent_slug: str) -> str:
    """The session a meeting's participant speaks in, by the meeting pump's
    session and the agent; "" when none is registered."""
    return next((sid for sid, info in _meeting_session_info.items()
                 if info["pump_session_id"] == pump_session_id and info["agent_slug"] == agent_slug), "")


def mark_meeting_turn_routed(agent_session_id: str, tool: str) -> None:
    """Record that a meeting participant's turn passed a routing tool
    (``direct_to`` / ``end_meeting`` / ``propose_conclude`` /
    ``leave_meeting``). No-op for non-meeting sessions."""
    info = _meeting_session_info.get(agent_session_id)
    if info is None:
        return
    # First routing call wins, except that a CLOSING call (end_meeting /
    # leave_meeting) after a direct_to supersedes it — it is the stronger,
    # final signal and unlocks the on-the-way-out memory writes.
    if not info.get("routed_tool") or tool in ("end_meeting", "leave_meeting"):
        info["routed_tool"] = tool


def clear_meeting_turn_routed(agent_session_id: str) -> None:
    """Reset the per-turn backstop state at a turn boundary."""
    info = _meeting_session_info.get(agent_session_id)
    if info is not None:
        info["routed_tool"] = ""
        info["turn_text_chars"] = 0


def note_meeting_turn_text(agent_session_id: str, chars: int) -> None:
    """Record the response text collected so far in the current turn."""
    info = _meeting_session_info.get(agent_session_id)
    if info is not None:
        info["turn_text_chars"] = chars


def cleanup_meeting_session_info(agent_session_id: str) -> None:
    """Remove meeting session mapping (agent left or meeting ended)."""
    _meeting_session_info.pop(agent_session_id, None)
