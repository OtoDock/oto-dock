"""How the session hub reaches a chat outside its pump's own stream: the pump callbacks startup
registers (push a frame, inject an event, queue a prompt), the chats' live streaming state and
the badges of background work in it (marked, resolved, cleared, reconciled with the CLI's
snapshot, dropped when a session dies), and a chat frame broadcast to every live dashboard
socket."""

import asyncio
import contextlib
import logging

from core.session.state.subagents import _subagent_registries, get_subagent_registry
from storage.automation import run_status
from ws import wire_events as wire

logger = logging.getLogger("otodock")


# Per-session notification queue for server-initiated events (bg agent completion,
# task delegation results) to reach the dashboard WebSocket between turns.
# Stored in this shared module to avoid circular imports — the WS layer
# (ws/dashboard.py), api/tasks and the scheduler all push/read these queues.
_dashboard_notify_queues: dict[str, asyncio.Queue] = {}  # session_id → queue


# Per-chat live streaming state — enables reconnecting clients to see in-progress work.
# Updated by _stream_chat_turn(), read by _handle_resume_chat() on reconnect
# (both in ws/dashboard.py).
_chat_streaming_state: dict[str, dict] = {}  # chat_id → state dict


# ---------------------------------------------------------------------------
# Pump callbacks (set by startup.py at boot to avoid circular imports)
# ---------------------------------------------------------------------------

_push_pump_event_fn = None   # (chat_id, event) -> bool


_queue_pump_message_fn = None  # (chat_id, text, system) -> bool


_inject_pump_event_fn = None  # (chat_id, common_event) -> bool


def set_pump_callbacks(push_event_fn, queue_message_fn, inject_event_fn=None):
    """Register pump access callbacks (called by startup.py at boot)."""
    global _push_pump_event_fn, _queue_pump_message_fn, _inject_pump_event_fn
    _push_pump_event_fn = push_event_fn
    _queue_pump_message_fn = queue_message_fn
    _inject_pump_event_fn = inject_event_fn


def push_pump_event(chat_id: str, event: dict) -> bool:
    """Push a WS event to the active pump for immediate frontend delivery. Best-effort."""
    if _push_pump_event_fn:
        return _push_pump_event_fn(chat_id, event)
    return False


def inject_pump_event(chat_id: str, event) -> bool:
    """Inject a CommonEvent into the active pump's stream for in-order processing
    (persisted in the turn's blocks + live-state, then forwarded to the
    frontend). Best-effort; returns False if there's no live pump for chat_id.
    Used by the proxy to emit a delegate_spawn at task-create time so the badge
    appears only once the delegate actually starts.
    """
    if _inject_pump_event_fn:
        return _inject_pump_event_fn(chat_id, event)
    return False


class SystemPrompt(str):
    """A system prompt queued on a running pump with the stored records it
    was claimed from (``queue_pump_prompt``). It reads as its text
    everywhere; it is sent marked on its own (``PumpQueueMixin.send_system_prompt``),
    and a pump that closes with it still queued puts the records back as they
    were (``close_queue``)."""

    records: list[dict]
    sent: bool
    _open: bool
    _taken: int

    def __new__(cls, text: str, records: list[dict]) -> "SystemPrompt":
        made = super().__new__(cls, text)
        made.records, made.sent = list(records), False
        made._open, made._taken = False, 0
        return made

    def handed(self) -> None:
        """A frame of its send is about to be written: the one before it,
        not refused, was taken."""
        self._taken += self._open
        self._open = self.sent = True

    def refused(self) -> None:
        """A frame of its send was refused: the prompt stays sent once an
        earlier frame of that send was taken (its own, before the turn-end
        loop's next one)."""
        self._open = False
        if not self._taken:
            self.sent = False


def queue_pump_prompt(chat_id: str, text: str, system: bool = False,
                      records: list[dict] | None = None) -> bool:
    """Queue a prompt on the active pump for in-context delivery after current turn.
    system=True suppresses user bubble (used for notification prompts).
    ``records``: the stored records ``text`` was claimed from, queued with it.
    """
    if _queue_pump_message_fn:
        return _queue_pump_message_fn(chat_id, SystemPrompt(text, records) if records else text, system)
    return False


def mark_delegate_completed(chat_id: str, task_name: str, task_id: str = "",
                            status: str = run_status.COMPLETED):
    """Update live state when a delegate task reaches a terminal. Matches by task_id
    (the stable correlation key) when present, else falls back to task_name. Records
    the terminal ``status`` (a ``run_status.DELEGATE_RESULTS`` word: completed /
    failed / cancelled / user_interrupted) so the badge resolves to the right icon
    instead of a misleading green check. Mutates in-place so the shared
    dict ref in live_blocks also updates.
    """
    live = _chat_streaming_state.get(chat_id)
    if live:
        for d in live["active_delegates"]:
            if (task_id and d.get("task_id") == task_id) or \
                    (not task_id and d.get("task_name") == task_name):
                d["active"] = False
                d["status"] = status
                break


def mark_bg_agents_completed(chat_id: str):
    """Update live state when all background agents have settled (nudge)."""
    live = _chat_streaming_state.get(chat_id)
    if live:
        for a in live["active_agents"]:
            a["active"] = False


def mark_subagent_done(chat_id: str, tool_use_id: str) -> None:
    """Update live state when one subagent finishes — keyed by tool_use_id.

    Order-independent (replaces the old FIFO oldest-active match) so parallel
    agents that finish out of order each clear their own widget. Mutates in
    place so the shared dict ref in live_blocks updates too.
    """
    if not tool_use_id:
        return
    live = _chat_streaming_state.get(chat_id)
    if live:
        for a in live["active_agents"]:
            if a.get("tool_use_id") == tool_use_id:
                a["active"] = False
                break


def resolve_bg_subagent(session_id: str, sub_tid: str, translator=None) -> bool:
    """Resolve a finished background sub-agent's completion side-effects.

    Marks the per-session ``SubagentRegistry`` done, clears the sub-agent's
    dashboard badge (live-state + WS ``bg_agent_done``, keyed by the tool use
    that spawned it, its own id when none is known), and tombstones it in the
    translator so a later ``collabAgentToolCall`` snapshot can't re-open a phantom
    badge. The single source of truth of the Codex bg supervisor (the remote
    adapter's, ``core/layers/codex/remote.py``, fed by the events a machine
    forwards).

    Idempotent: ``reg.mark_done`` returns True only on the resolving transition,
    so the badge/WS clear fires exactly once across a supervisor's ``finally`` and
    the teardown backstop. The caller pops its own per-thread buffer/supervisor
    bookkeeping before calling this (that state is layer-specific)."""
    reg = get_subagent_registry(session_id)
    if not reg.mark_done(sub_tid):
        return False
    chat_id, badge = reg.chat_id, reg.tuid_for(sub_tid) or sub_tid
    if chat_id:
        mark_subagent_done(chat_id, badge)
        _push_to_chat(chat_id, {"type": wire.BG_AGENT_DONE, "tool_use_id": badge})
    if translator is not None:
        with contextlib.suppress(Exception):
            translator.subagent_end_event(sub_tid)
    return True


def mark_command_done(chat_id: str, tool_use_id: str) -> None:
    """Update live state when one background bash command finishes — keyed by
    tool_use_id. Mirror of mark_subagent_done: mutates the shared active_commands
    dict ref in place so the ordered live_blocks reconstruction updates too."""
    if not tool_use_id:
        return
    live = _chat_streaming_state.get(chat_id)
    if live:
        for c in live.get("active_commands", []):
            if c.get("tool_use_id") == tool_use_id:
                c["active"] = False
                break


def resolve_bg_command(session_id: str, task_id: str, status: str = "completed") -> bool:
    """Resolve a finished background bash command's completion side-effects: mark
    the BackgroundCommandRegistry done, clear its dashboard badge (live-state
    active_commands + WS ``bg_command_done``). Mirror of resolve_bg_subagent for
    the paths that have no pump event loop in scope — the bg-command monitor and
    the stale-output drain (background bash has NO completion hook, so completion
    is only observed by actively reading stdout).

    Idempotent: ``mark_done`` returns True only on the resolving transition, so
    the badge clear fires exactly once across the drain + monitor paths."""
    from core.events.bg_command_state import get_bg_command_registry
    reg = get_bg_command_registry(session_id)
    # Every caller here observes the completion AFTER the turn's generation
    # (idle/stale stdout drains + the post-turn monitor) — the model never saw
    # it, so it must count toward the task producer's review-turn decision.
    if not reg.mark_done(task_id, surfaced=False):
        return False
    if reg.chat_id:
        clear_bg_command(reg.chat_id, reg.tuid_for(task_id), status)
    return True


def clear_bg_command(chat_id: str, tool_use_id: str, status: str = "completed") -> None:
    """One finished background command's badge, cleared on its chat: the
    live state and the ``bg_command_done`` frame (``_push_to_chat``). The one
    body for a resolve here and for a completion a translator already marked
    in the registry (Codex's between-turns ``item/completed``)."""
    mark_command_done(chat_id, tool_use_id)
    _push_to_chat(chat_id, {
        "type": wire.BG_COMMAND_DONE, "tool_use_id": tool_use_id, "status": status,
    })


def clear_ended_bg_commands(session_id: str, events: list) -> None:
    """The badges of the background commands a between-turns translation
    ended: no pump consumes those events, so each ``BG_COMMAND_END`` is
    cleared on the session's chat here."""
    from core.events.bg_command_state import peek_bg_command_registry
    from core.events.common_events import BG_COMMAND_END
    reg = peek_bg_command_registry(session_id)
    if reg is None or not reg.chat_id:
        return
    for ev in events:
        if ev.type == BG_COMMAND_END:
            data = ev.data or {}
            clear_bg_command(reg.chat_id, data.get("tool_use_id", ""),
                             data.get("status", "completed"))


def _push_to_chat(chat_id: str, event: dict) -> None:
    """A background-work frame for a chat: to its pump while a turn runs,
    else to every socket viewing the chat (a completion a monitor or a
    drain reads between turns clears its badge live too)."""
    if not push_pump_event(chat_id, event):
        broadcast_chat_frame(chat_id, event)


def resolve_bg_command_frame(session_id: str, data: dict) -> bool:
    """If a raw stream-json ``system`` frame is a background-command completion
    (``task_updated{patch.status in TERMINAL}`` or ``task_notification``) for a
    tracked command, resolve it. Returns True only on the resolving transition.
    Lets the idle/stale stdout drains clear a bg command WITHOUT the per-turn
    translator (which is reset between turns)."""
    # The CLI's frame vocabulary is the translator's, which imports session_state.
    from core.layers.cli.translator import terminal_task_status
    status = terminal_task_status(data)
    task_id = data.get("task_id", "")
    if status is None or not task_id:
        return False
    return resolve_bg_command(session_id, task_id, status)


def reconcile_background_snapshot(session_id: str, data: dict) -> bool:
    """Apply a ``system/background_tasks_changed`` snapshot (CLI ≥2.1.243) to
    BOTH registries: any PENDING entry absent from the snapshot's task list is
    resolved done (its completion frame was lost — idle router windows,
    truncated drains). Additions are ignored — ``task_started`` remains the
    authoritative spawn signal (a snapshot row carries no tool_use_id to bind
    a badge to). Returns True when the frame was a snapshot (callers suppress
    it from chat blocks). Only ever called in stream order by the single
    reader that owns the session's stdout/event-queue."""
    if (data.get("type") != "system"
            or data.get("subtype") != "background_tasks_changed"):
        return False
    tasks = [t for t in (data.get("tasks") or []) if isinstance(t, dict)]
    alive = {t.get("task_id") for t in tasks}
    reg = _subagent_registries.get(session_id)
    if reg is not None:
        # A sub-agent's own command (``parent_task_id``), one still listed
        # after the CLI forgot its parent (it drops the field once the agent
        # is evicted, about 30 s after its end), and a finished agent the CLI
        # starts again to read that command's end: all work the monitor reads
        # on for, until the CLI's wake.
        prev = reg.owned_alive
        reg.owned_alive = {
            t.get("task_id", "") for t in tasks
            if t.get("parent_task_id") or t.get("task_id") in prev
            or t.get("task_id") in reg.completed
        }
        for task_id in list(reg.spawned - reg.completed):
            # The snapshot lands before the agent's SubagentStop hook, which
            # then answers a duplicate: this is where its badge clears.
            if task_id not in alive and reg.mark_done(task_id) and reg.chat_id:
                tuid = reg.tuid_for(task_id)
                if tuid:
                    mark_subagent_done(reg.chat_id, tuid)
                    _push_to_chat(reg.chat_id, {"type": wire.BG_AGENT_DONE, "tool_use_id": tuid})
    from core.events.bg_command_state import _bg_command_registries
    bgreg = _bg_command_registries.get(session_id)
    if bgreg is not None:
        for task_id in list(bgreg.spawned - bgreg.completed):
            if task_id not in alive:
                resolve_bg_command(session_id, task_id, "completed")
    return True


def clear_session_liveness(session_id: str, *, reason: str = "") -> None:
    """Clear a DEAD session's dashboard liveness — agent badges and
    background-command spinners — everywhere they could outlive it.

    The normal clears ride the session's own lifecycle signals (SubagentStop
    hooks, stdout ``task_updated`` frames, the ``*_complete`` WS frames), which
    a dead CLI can no longer emit — so every place the proxy declares a session
    dead calls this instead: the layer close paths
    (``cleanup_session_permission_state`` covers the remote, terminal and
    meeting closes), the explicit dashboard Stop
    (CLI only — the abort kills the whole process group), and the warmup fresh
    branch that replaces a dead session. Death-only by design: background work
    legitimately outlives turn ends, so this must NEVER run on a mere turn end
    — and it is NOT called on a satellite reconnect blip (grace-held sessions
    are alive; only the post-grace reaper close lands here).

    Three effects, all idempotent:
      * pops the session's chats from ``_chat_streaming_state`` (matched by the
        entry's ``session_id``, so a chat already re-warmed onto a NEW session
        is never touched) — a reconnect can't resurrect badges via
        ``live_state``;
      * broadcasts a ``liveness_clear`` item to every live dashboard socket —
        the WS consumer emits the ``*_complete`` frames to sockets viewing an
        affected chat, clearing live badges without a reload;
      * drops both per-session registries so stale pending entries can't leak
        (a monitor still watching them exits on its own ``is_session_alive``
        poll; ``_subagent_registries`` was already popped on cleanup, the
        bg-command registry previously leaked).
    """
    from core.events.bg_command_state import _bg_command_registries

    chats: set[str] = set()
    reg = _subagent_registries.pop(session_id, None)
    if reg is not None and reg.chat_id:
        chats.add(reg.chat_id)
    bgreg = _bg_command_registries.pop(session_id, None)
    if bgreg is not None and bgreg.chat_id:
        chats.add(bgreg.chat_id)
    from core.events import wake_capture as _wake
    _wake.forget_session(session_id)
    for cid, live in list(_chat_streaming_state.items()):
        if live.get("session_id") == session_id:
            chats.add(cid)
            _chat_streaming_state.pop(cid, None)
    if not chats:
        return

    logger.info(
        "clear_session_liveness: session=%s reason=%s "
        "chats=%s", session_id[:8], reason or '-', sorted(chats)
    )
    for queue in _viewer_queues():
        for cid in chats:
            with contextlib.suppress(Exception):
                queue.put_nowait({
                    "type": wire.NOTIFY_LIVENESS_CLEAR,
                    "chat_id": cid,
                    "session_id": session_id,
                    "reason": reason,
                })


def _viewer_queues() -> list:
    """Every live dashboard socket's notify queue, once each: the session
    sinks and every connection, a view-only one or a second tab on the same
    chat included (only the last socket to warm a session holds its sink).
    Each socket's handler keeps what is for the chat it views."""
    from core.events.input_queue import _connections_by_user
    queues: list = []
    seen: set[int] = set()
    conns = [c for group in list(_connections_by_user.values()) for c in list(group)]
    for queue in [*_dashboard_notify_queues.values(), *(getattr(c, "notify_queue", None) for c in conns)]:
        if queue is None or id(queue) in seen:
            continue
        seen.add(id(queue))
        queues.append(queue)
    return queues


def broadcast_chat_frame(chat_id: str, frame: dict, *, skip: object = None) -> None:
    """Push a chat-scoped UI frame to every live dashboard socket.

    Each socket's server-events handler forwards ``frame`` verbatim only when
    it is viewing ``chat_id`` — a chat-targeted sibling of the
    ``liveness_clear`` broadcast above. Used for UI-state frames that must
    reach a live viewer INDEPENDENT of any delivery path (e.g. the terminal
    ``delegate_result`` badge frame when the wake itself lands on the
    pty/persistent/one-shot/none rungs, which carry no socket). Fire-and-
    forget; sockets not viewing the chat drop it. ``skip`` is the one queue
    left out: the socket that already sent the frame itself.
    """
    if not chat_id:
        return
    for queue in _viewer_queues():
        if queue is skip:
            continue
        with contextlib.suppress(Exception):
            queue.put_nowait({
                "type": wire.NOTIFY_CHAT_UI_FRAME,
                "chat_id": chat_id,
                "frame": frame,
            })
