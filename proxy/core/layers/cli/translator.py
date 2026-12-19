"""Claude Code CLI raw-event translator.

Pure per-turn parser. Takes raw NDJSON dicts from `claude -p --output-format
stream-json`, yields `ClaudeStreamChunk` objects. No I/O, no subprocess
management, no settle decisions — those live in `session.py` (for local) and
`core/remote/remote_turn.py` (for remote).

This is the shared piece that guarantees identical event semantics between
local-sandboxed and remote-unsandboxed Claude CLI sessions.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING

from core.events import tool_fees, turn_ending
from core.events.bg_command_state import (
    TERMINAL_STATUSES,
    get_bg_command_registry,
    shorten_label,
)
from core.events.common_events import NOTE_MARK
from core.layers.cli.helpers import (
    _SKIP_INLINE_TOOLS,
    ClaudeStreamChunk,
    _extract_context_window,
    _extract_tool_summary,
    _extract_turn_context,
)
from core.session.session_state import get_subagent_registry

if TYPE_CHECKING:
    pass

logger = logging.getLogger("cli-translator")


# Sessions already warned about a context-window mismatch (see
# _warn_context_window_drift). Module-level because the translator itself is
# rebuilt every turn — a per-instance flag would fire once per TURN.
_ctx_window_warned: set[str] = set()

# The (session, kind) pairs of a line the translator does not know that were
# already logged (``_first_sight``): module-level for the same reason, and
# emptied at the cap so a long-lived proxy holds a bounded set.
_unknown_logged: set[tuple[str, str]] = set()
_UNKNOWN_LOGGED_CAP = 4096


# The CLI's fixed `--resume` handshake reply. String-matching CLI-synthesized
# text is tolerable because the fleet CLI version is pinned (VERSIONS.md);
# settle.is_foreign_result's content-count guard catches the shape even if
# this string drifts. Lives here (not settle.py) because _handle_result also
# suppresses its fallback emission and settle imports this module.
RESUME_HANDSHAKE_RESULT = "No response requested."


# CLI system subtypes we never surface to the client — pure heartbeat noise.
# `task_started` / `task_progress` are NOT suppressed: the former drives the
# deterministic subagent registry + workflow start, the latter carries the
# live workflow phase/agent tree. `thinking_tokens` is not silent either —
# it becomes a LIVE-ONLY thinking progress gauge (see `_handle_system`).
_SILENT_SYSTEM_SUBTYPES = frozenset({
    "status",           # CLI heartbeat / state ping
    # 2.1.312, frames of cloud sessions, Remote Control and the self-hosted
    # runner that a platform spawn does not emit: known, never chat content.
    "checkpoint_done", "inherited_asks_settled", "turn_began_before_init",
    "alive_before_init",
    # 2.1.312, the transcript's stand-in record of a rewind.
    "rewind_stand_in",
})
# The frames Claude Code prints for every ``SessionStart`` (and ``Setup``)
# hook command, whatever the spawn's flags: one at its start, one per change
# of its output while it runs, one at its end with the whole output. The
# platform registers ten such commands (the start's parts), and a response
# holds the start's data at a compaction: never a row, never a frame.
_HOOK_FRAME_SUBTYPES = frozenset({"hook_started", "hook_progress", "hook_response"})
# The system subtypes a reader of the translated stream matches, yielded as
# they come: the compaction (``layer.cli_chunk_to_events``) and a paired
# computer's failed connections (``core/remote/computer_reach.py``). Any other
# subtype this module does not handle is no event and no row.
_PASS_THROUGH_SUBTYPES = ("compacting", "compact_boundary", "api_retry")

# Cap on per-agent preview strings inside a workflow_progress tree so a busy
# workflow can't blow the satellite WS frame/queue caps.
_WORKFLOW_PREVIEW_CAP = 500
_WORKFLOW_PREVIEW_KEYS = ("resultPreview", "promptPreview", "result_preview", "prompt_preview")


# What a stream-json line read between turns is (``background_frames``): a
# background worker's (a sub-agent's own line, a task frame, the snapshot),
# the main agent's (an answer nobody read), or neither (status, rate limits).
FRAME_BACKGROUND = "background"
FRAME_MAIN = "main"
FRAME_NEUTRAL = "neutral"
_BACKGROUND_SUBTYPES = frozenset({
    "background_tasks_changed", "task_started", "task_progress", "task_updated",
    "task_notification",
})
# Lines that are no one's answer: the account's limits, the control channel,
# a long hook's heartbeat, the stream's liveness line. Known kinds: none is
# logged as unknown.
_NEUTRAL_TYPES = frozenset({
    "rate_limit_event", "control_request", "control_response", "control_cancel_request",
    "tool_progress", "keep_alive",
})
# The platform's own lines that a wake capture may hand on: the end of a
# turn the computer marked, and the computer's error frame. Not the engine's.
_PLATFORM_LINES = frozenset({"_turn_ended", "error"})
# The main thread's own lines: its messages, its stream events, its result.
_MAIN_TYPES = frozenset({"assistant", "user", "stream_event", "result"})


def frame_kind(data: dict) -> str:
    """Whose a line read between turns is (``FRAME_*``): a line of the main
    thread (its messages, stream events, a result) is an answer nobody read,
    and a kind the translator does not know is nobody's."""
    if not isinstance(data, dict):
        return FRAME_NEUTRAL
    if data.get("parent_tool_use_id"):
        return FRAME_BACKGROUND
    msg_type = data.get("type")
    if msg_type == "system":
        return FRAME_BACKGROUND if data.get("subtype") in _BACKGROUND_SUBTYPES else FRAME_NEUTRAL
    return FRAME_MAIN if msg_type in _MAIN_TYPES else FRAME_NEUTRAL


def liveness_only(data) -> bool:
    """Whether a stream-json line only says the stream is alive: no reader
    moves the session's activity or silence clock on it (the idle reaper, a
    turn's silence, a wake bracket's gap)."""
    return isinstance(data, dict) and data.get("type") == "keep_alive"


def _kind_name(value) -> str:
    """A line's ``type`` or ``subtype`` as a log may name it: never more of
    the line than that."""
    return value[:64] if isinstance(value, str) else type(value).__name__


def terminal_task_status(data: dict) -> str | None:
    """The status a task frame ends its task with, however the line is
    read: a ``task_updated`` whose patch carries a terminal status, or a
    ``task_notification`` (``completed``); ``None`` for any other line."""
    if not isinstance(data, dict) or data.get("type") != "system":
        return None
    subtype = data.get("subtype")
    if subtype == "task_updated":
        status = (data.get("patch") or {}).get("status", "")
        return status if status in TERMINAL_STATUSES else None
    return "completed" if subtype == "task_notification" else None


def _subagent_owned(data: dict) -> bool:
    """A task frame of a sub-agent's own command (Claude Code names the
    owner: ``owned_by_subagent``, ``parent_task_id``)."""
    return bool(data.get("owned_by_subagent") or data.get("parent_task_id"))


def _main_background(data: dict) -> bool:
    """A ``local_bash`` task that is the main agent's background command:
    not a sub-agent's, and not announced in the foreground (an older CLI
    sends no ``is_backgrounded``: background, as it only announced those)."""
    return not _subagent_owned(data) and data.get("is_backgrounded") is not False


def _tool_result_text(block: dict) -> str:
    """Flatten a tool_result block's content (string or text-part list)."""
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(
            p.get("text", "") for p in c
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


# TaskCreate results carry the CLI-assigned id: "Task #7 created successfully: …"
_TASK_CREATED_RE = re.compile(r"Task #(\d+)")


def _truncate_workflow_previews(workflow_progress):
    """Cap long preview strings in a workflow_progress tree (size guard for
    the satellite WS). Returns a shallow-copied list — never mutates the CLI
    event in place. Non-list input is returned unchanged."""
    if not isinstance(workflow_progress, list):
        return workflow_progress
    out = []
    for entry in workflow_progress:
        if isinstance(entry, dict):
            e = dict(entry)
            for k in _WORKFLOW_PREVIEW_KEYS:
                v = e.get(k)
                if isinstance(v, str) and len(v) > _WORKFLOW_PREVIEW_CAP:
                    e[k] = v[:_WORKFLOW_PREVIEW_CAP] + "…"
            out.append(e)
        else:
            out.append(entry)
    return out


def _reached_window(info: dict) -> str:
    """The window a rejected ``rate_limit_event`` reached, in the windows' own
    keys: ``five_hour`` / ``seven_day`` (account-wide), ``scoped:<family>``
    for a model family's weekly window (``seven_day_<family>``); "" for a
    type the platform does not know (no window: the pool's usual cooldown).
    The same rule files the event's window sample (``usage.from_event``)."""
    from core.layers.cli.usage import event_reached_key
    return event_reached_key(info.get("rateLimitType"))


def _rejected_resets_at(info: dict) -> str:
    """The reset instant of a rejected ``rate_limit_event``: its own
    ``resetsAt``, else the reached window's."""
    at = turn_ending.epoch_to_iso(info.get("resetsAt"))
    if at:
        return at
    unified = info.get("unifiedWindows")
    windows = unified if isinstance(unified, dict) else {}
    reached = windows.get(str(info.get("rateLimitType") or ""))
    return turn_ending.epoch_to_iso(reached.get("resetsAt")) if isinstance(reached, dict) else ""


# Claude Code 2.1.322 opens no limit menu for Fable's weekly limit nor when
# the vendor says credits are required (an ``errorCode`` the row's
# ``rate_limit_info`` carries when the vendor's answer names it); 2.1.323
# and later open it for both (read in the 2.1.322 and 2.1.325 bundles).
_NO_MENU_BEFORE_2_1_323 = frozenset({"seven_day_overage_included"})
_NO_MENU_CODE_BEFORE_2_1_323 = "credits_required"


def _cli_older(version, than: tuple[int, int, int]) -> bool:
    """Whether a row's CLI ``version`` (``x.y.z``) is older than ``than``. A
    version that cannot be read counts as new."""
    parts = str(version or "").split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return False
    return tuple(int(p) for p in parts) < than


#: The ``error`` of the message Claude Code writes for a request the vendor
#: refused for its sign-in (a 401 or 403 it could not renew past, with the
#: platform's blank renewal token every one): the stream's assistant frame
#: and the transcript's row alike. ``oauth_org_not_allowed`` is the account's
#: plan, which no renewal repairs.
SIGN_IN_REFUSED = "authentication_failed"


def api_error_ending(row: dict) -> turn_ending.TurnEnding:
    """The typed ending of an API-error row of Claude Code's transcript
    (``isApiErrorMessage``), the terminal's twin of the stream's: a limit when
    the row says ``error: "rate_limit"``, its text is the limit notice, or the
    pool's markers call it one, with the reset and the window of its
    ``apiErrorParams.rate_limit_info`` (the stream event's own shape); any
    other API error an ``error`` ending with the engine's words, and so a
    row of the vendor's brief throttle, which says ``rate_limit`` too: one
    the CLI marks ``apiErrorIsTransient``, or one that carries the CLI's own
    sentence, the sign the stream reads. Either ends the terminal's turn:
    the engine's turn loop returns on the row."""
    from services.engines.pool_rests import _THROTTLE_COOLDOWN_S, throttle_cooldown_for
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    text = "".join(
        b.get("text", "") for b in (content or []) if isinstance(b, dict) and b.get("type") == "text"
    ).strip() if isinstance(content, list) else ""
    params = row.get("apiErrorParams")
    info = params.get("rate_limit_info") if isinstance(params, dict) else None
    info = info if isinstance(info, dict) else {}
    if row.get("apiErrorIsTransient") is True or turn_ending.is_brief_throttle_text(text):
        return turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=text)
    if row.get("error") == SIGN_IN_REFUSED:
        return turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=text, sign_in=True)
    if (row.get("error") == "rate_limit" or turn_ending.is_limit_text(text)
            or (throttle_cooldown_for(text) or 0) >= _THROTTLE_COOLDOWN_S):
        return turn_ending.TurnEnding(reason=turn_ending.LIMIT, resets_at=_rejected_resets_at(info),
                                      detail=text, window=_reached_window(info))
    return turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=text)


def limit_menu_opens(row: dict) -> bool:
    """Whether the terminal opened its own limit menu on this row: a rejected
    limit with a reset, not on overage, of a type the row's CLI version serves
    (each transcript row carries its ``version``)."""
    params = row.get("apiErrorParams")
    info = params.get("rate_limit_info") if isinstance(params, dict) else None
    if not (isinstance(info, dict) and info.get("status") == "rejected" and info.get("resetsAt")
            and not info.get("isUsingOverage")):
        return False
    return not (_cli_older(row.get("version"), (2, 1, 323))
                and (info.get("rateLimitType") in _NO_MENU_BEFORE_2_1_323
                     or info.get("errorCode") == _NO_MENU_CODE_BEFORE_2_1_323))


class ClaudeCLIEventTranslator:
    """Stateful per-turn translator: raw NDJSON → ClaudeStreamChunk.

    One instance is created per CLI session and reused across turns.
    Callers call `reset_for_new_turn()` when a new turn begins, and
    `reset_for_settle()` when entering settle mode after a `result` event
    (preserves cross-turn counters but wipes parsing state).

    The one reading of a Claude Code stream: a machine session's adapter
    feeds it the lines the machine forwards.
    """

    __slots__ = (
        "session_id",
        "actual_session_id",
        "block_types",
        "active_tool",
        "open_tools",
        "interrupted",
        "has_emitted_text",
        "_emitted_note",
        "_tool_inputs",
        "_tool_input_names",
        "agents_spawned",
        "last_turn_context",
        "_cc_tasks",
        "_pending_task_creates",
        "_bg_bash_commands",
        "_foreground_bash",
        "_in_settle",
        "ending_emitted",
        "_limit_notice",
        "_limit_resets_at",
        "_limit_window",
        "_refused_sign_in",
        "_hook_failure_logged",
    )

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.actual_session_id = session_id

        # Per-turn parsing state
        self.block_types: dict[int, dict] = {}
        self.active_tool: dict | None = None
        # The tool calls the model issued whose result has not come back
        # (``tool_use`` block ids until the ``user`` message carrying their
        # ``tool_result``): the turn's life while it streams nothing
        # (core/events/turn_life.py reads it through the session loops).
        self.open_tools: set[str] = set()
        # The session asked the CLI to interrupt this turn (stop-and-send, a
        # graceful abort): its "[ede_diagnostic]" error result is that
        # interrupt landing, not an engine error.
        self.interrupted: bool = False
        self.has_emitted_text: bool = False
        # A narration block was re-sent as note text this turn: the text
        # around it gets its paragraph break (every reader that joins TEXT),
        # while has_emitted_text stays the answer's.
        self._emitted_note: bool = False
        self._tool_inputs: dict[int, list[str]] = {}
        self._tool_input_names: dict[int, str] = {}
        self.last_turn_context: int = 0

        # Spawn count — logging only. Authoritative subagent state (spawn /
        # finish gating) lives in the per-session SubagentRegistry.
        self.agents_spawned: int = 0

        # Newer Claude Code harnesses replaced TodoWrite with the
        # TaskCreate/TaskUpdate tool family. TaskUpdate only carries deltas,
        # so the full checklist is reconstructed HERE and emitted as the same
        # `todo_update` snapshots TodoWrite produces — the pump / TodoPanel /
        # remote path stay unchanged. Task ids are CLI-assigned and appear
        # only in the TaskCreate RESULT, so a create is staged by tool_use_id
        # until its result lands (_handle_user). SESSION-scoped: survives
        # turn resets (the checklist spans turns).
        self._cc_tasks: dict[str, dict] = {}            # task_id -> {content, status}
        self._pending_task_creates: dict[str, str] = {}  # tool_use_id -> subject

        # run_in_background Bash commands staged by tool_use_id at
        # content_block_stop, consumed by task_started{local_bash} so the
        # bg_command_spawn event carries the REAL command (the dashboard pill
        # expands to it) alongside the model-written description. Entries are
        # popped on spawn; stragglers (rejected commands) clear with the turn.
        self._bg_bash_commands: dict[str, str] = {}
        # Main-agent shell tasks the CLI announced in the foreground (task id
        # → their tool_use_id and description): one moved to the background
        # later (``task_updated`` with ``is_backgrounded``) is registered then.
        self._foreground_bash: dict[str, tuple[str, str]] = {}

        # True after reset_for_settle(): the model's final message is out, so
        # a bg-command completion observed from here on was never seen by the
        # model → mark_done(surfaced=False) (drives the task producer's
        # review-turn decision).
        self._in_settle: bool = False
        # A typed turn ending (a decline or a usage limit) is emitted once;
        # the engine's own error result that follows it is not repeated.
        self.ending_emitted: bool = False
        # The engine's limit notice (its synthetic assistant message), and
        # the reset instant and the reached window of the last rejected
        # rate-limit event.
        self._limit_notice: str = ""
        self._limit_resets_at: str = ""
        self._limit_window: str = ""
        # The vendor refused the turn's sign-in (its message's ``error``).
        self._refused_sign_in: bool = False
        # A failed hook command is logged once per start (``_note_hook_frame``).
        self._hook_failure_logged = False

    def reset_for_new_turn(self) -> None:
        """Full reset for a brand-new turn.

        Clears parsing state and the spawn counter. (The session's
        SubagentRegistry is reset separately by the caller — see
        session_state.reset_subagent_registry.)
        """
        self.block_types.clear()
        self.active_tool = None
        self.open_tools.clear()
        self.has_emitted_text = False
        self._emitted_note = False
        self._tool_inputs.clear()
        self._tool_input_names.clear()
        self.last_turn_context = 0
        self.agents_spawned = 0
        # _cc_tasks deliberately survives (session-scoped checklist); only the
        # in-flight create staging is per-turn.
        self._pending_task_creates.clear()
        self._bg_bash_commands.clear()
        self._foreground_bash.clear()
        self._in_settle = False

    # -----------------------------------------------------------------
    # Main entry point
    # -----------------------------------------------------------------

    def feed(self, data: dict) -> list[ClaudeStreamChunk]:
        """Parse one raw NDJSON event into zero or more chunks.

        No I/O, no state external to this class (except the cross-turn
        counters).
        """
        if not isinstance(data, dict):
            return []

        msg_type = data.get("type", "")

        if "session_id" in data:
            self.actual_session_id = data["session_id"]

        if msg_type == "system":
            return self._handle_system(data)
        if msg_type == "control_request":
            return self._handle_control_request(data)
        if msg_type == "control_response":
            return []
        if msg_type == "assistant":
            self._note_limit_notice(data)
            self._note_narration(data)
            return self._tool_answers(data)
        if msg_type == "user":
            return [*self._tool_answers(data), *self._handle_user(data)]
        if msg_type == "stream_event":
            return self._handle_stream_event(data)
        if msg_type == "result":
            return self._handle_result(data)
        if msg_type == "rate_limit_event":
            # The account's own 5-hour / weekly window state, read by the CLI
            # from the response headers. Not chat content: the consumers hand
            # it to services.engines.subscription_windows and drop it.
            info = data.get("rate_limit_info")
            if isinstance(info, dict):
                if info.get("status") == "rejected":
                    self._limit_resets_at = _rejected_resets_at(info)
                    self._limit_window = _reached_window(info)
                return [ClaudeStreamChunk(event_type="rate_limit", event_data=info)]
            return []

        kind = _kind_name(msg_type)
        if kind not in _NEUTRAL_TYPES and kind not in _PLATFORM_LINES and self._first_sight(kind):
            # A renamed content line would lose answers here: a warning.
            logger.warning("[%s] dropped a stream line of unknown type %r",
                           self.session_id[:8], kind)
        return []

    def _first_sight(self, kind: str) -> bool:
        """Whether this session meets an unknown ``kind`` for the first time
        (a system subtype's kind is ``system/<subtype>``)."""
        key = (self.session_id, kind)
        if key in _unknown_logged:
            return False
        if len(_unknown_logged) >= _UNKNOWN_LOGGED_CAP:
            _unknown_logged.clear()
        _unknown_logged.add(key)
        return True

    # -----------------------------------------------------------------
    # Per-event handlers
    # -----------------------------------------------------------------

    def _handle_system(self, data: dict) -> list[ClaudeStreamChunk]:
        """System events: init, task_started/_progress/_notification (subagents
        + dynamic workflows), the pass-through subtypes; any other is dropped
        and logged once per session."""
        subtype = data.get("subtype", "")
        if subtype in _HOOK_FRAME_SUBTYPES:
            self._note_hook_frame(data)
            return []

        if subtype == "init":
            # A start's hooks ran before this frame: the next start logs anew.
            self._hook_failure_logged = False
            # MCP init — log but don't yield
            mcp_servers = data.get("mcp_servers", [])
            connected = [s["name"] for s in mcp_servers if s.get("status") == "connected"]
            failed = [s["name"] for s in mcp_servers if s.get("status") == "failed"]
            if connected or failed:
                logger.info(
                    "[%s] MCP init — "
                    "connected=%s, failed=%s",
                    self.session_id[:8], connected, failed
                )
            return []

        if subtype in _SILENT_SYSTEM_SUBTYPES:
            return []

        if subtype == "background_tasks_changed":
            # 2.1.243+: a full pending-set snapshot on every membership
            # change. Reconcile-only (heals a LOST completion frame) and
            # suppressed from chat blocks — task_started/task_updated stay
            # the spawn/complete signals.
            from core.session.session_state import reconcile_background_snapshot
            reconcile_background_snapshot(self.session_id, data)
            return []

        if subtype == "thinking_tokens":
            # Adaptive-effort models (Opus 4.7+) don't stream thinking CONTENT
            # — the CLI sends this per-chunk token-estimate ping instead (one
            # per thinking chunk; ~hundreds per long turn). Surface it as a
            # LIVE-ONLY thinking progress event so the dashboard can show
            # "Thinking… ~N tokens" between the (empty) thinking block's
            # start/end. The pump never persists phase=progress — left as a
            # passthrough system event, these once flooded a chat with 693
            # junk rows and blew the chat-history row cap.
            est = data.get("estimated_tokens", 0)
            if not isinstance(est, (int, float)) or est <= 0:
                return []
            return [ClaudeStreamChunk(
                event_type="thinking",
                event_data={"phase": "progress", "estimated_tokens": int(est)},
                session_id=self.actual_session_id,
            )]

        if subtype == "task_started":
            return self._handle_task_started(data)
        if subtype == "task_progress":
            return self._handle_task_progress(data)
        if subtype == "task_notification":
            return self._handle_task_notification(data)
        if subtype == "task_updated":
            # A workflow tool can close via task_updated{patch.status=completed}
            # instead of a task_notification — treat it as the workflow end.
            tuid = data.get("tool_use_id", "")
            patch = data.get("patch") or {}
            reg = get_subagent_registry(self.session_id)
            if tuid in reg.workflow_tuids and patch.get("status") == "completed":
                reg.workflow_tuids.discard(tuid)
                return [ClaudeStreamChunk(
                    event_type="workflow_ended",
                    event_data={"tool_use_id": tuid},
                    session_id=self.actual_session_id,
                )]
            # A foreground command the CLI moved to the background (its
            # timeout passed, a steer took the turn): registered now, and a
            # patch that also ends it falls through to the end below.
            moved = self._foreground_bash.pop(data.get("task_id", ""), None) \
                if patch.get("is_backgrounded") is True else None
            started = self._handle_task_started({
                "task_type": "local_bash", "task_id": data.get("task_id", ""),
                "tool_use_id": moved[0], "description": moved[1],
                "is_backgrounded": True,
            }) if moved is not None else []
            # A backgrounded shell command finished. This is the PRIMARY (and,
            # absent any completion hook, the only out-of-stdout) signal for
            # local_bash — matched by task_id (shell id), cleared on the
            # dashboard by the bound tool_use_id.
            status = patch.get("status", "")
            if status in TERMINAL_STATUSES:
                bgreg = get_bg_command_registry(self.session_id)
                if bgreg.mark_done(data.get("task_id", ""),
                                   surfaced=not self._in_settle):
                    return [*started, ClaudeStreamChunk(
                        event_type="bg_command_end",
                        event_data={
                            "tool_use_id": bgreg.tuid_for(data.get("task_id", "")),
                            "status": status,
                        },
                        session_id=self.actual_session_id,
                    )]
            return started

        if subtype == "informational" and data.get("level") == "warning":
            # The engine's own warning (a transcript it cannot save, a
            # compaction that gave up, its safety check ending): its tag once
            # per session, never its text.
            tag = _kind_name(str(data.get("tag") or ""))
            if self._first_sight(f"system/informational/{tag}"):
                logger.warning("[%s] Claude Code warned: level=warning tag=%r",
                               self.session_id[:8], tag)
            return []
        if subtype not in _PASS_THROUGH_SUBTYPES:
            name = _kind_name(subtype)
            if self._first_sight(f"system/{name}"):
                logger.info("[%s] dropped a system frame of unknown subtype %r",
                            self.session_id[:8], name)
            return []
        if subtype == "compact_boundary":
            # The summary took the start's data with it, by the platform's
            # session id (the CLI's may differ): where the engine reports it,
            # so every reader of the stream, a call's included, gets it.
            from core.session import start_context
            start_context.compacted(self.session_id)
        return [ClaudeStreamChunk(
            event_type="system",
            event_data={"subtype": subtype, **data},
            session_id=self.actual_session_id,
        )]

    def _note_hook_frame(self, data: dict) -> None:
        """Log a hook command that failed, by its name and exit code: once per
        start (the ten parts fail together), and never its output, which can
        hold the start's data."""
        if data.get("subtype") != "hook_response" or self._hook_failure_logged:
            return
        if data.get("outcome") in (None, "success") and not data.get("exit_code"):
            return
        self._hook_failure_logged = True
        logger.warning("[%s] the engine's hook %s failed (exit %s, %s)", self.session_id[:8],
                       data.get("hook_name") or data.get("hook_event") or "?",
                       data.get("exit_code"), data.get("outcome") or "no outcome")

    def _handle_task_started(self, data: dict) -> list[ClaudeStreamChunk]:
        """Register a subagent spawn / a background command / start a
        dynamic workflow.

        ``local_agent`` enters the subagent registry (it gets a SubagentStop
        hook). ``local_bash`` enters the background-command registry, never
        the subagent gate (it has no SubagentStop and would hang the wait),
        and only when it is the main agent's own background command
        (``_main_background``). ``local_workflow`` is a dynamic workflow; its
        internal agents live in ``task_progress`` and never reach the gate.
        """
        task_type = data.get("task_type", "")
        tool_use_id = data.get("tool_use_id", "")
        reg = get_subagent_registry(self.session_id)

        if task_type == "local_workflow":
            reg.workflow_tuids.add(tool_use_id)
            return [ClaudeStreamChunk(
                event_type="workflow_started",
                event_data={
                    "tool_use_id": tool_use_id,
                    "workflow_name": data.get("workflow_name", "") or data.get("description", ""),
                },
                session_id=self.actual_session_id,
            )]

        if task_type == "local_agent":
            task_id = data.get("task_id", "")
            # Nudge label: description (the Task tool's own summary) plus the
            # agentId the model already holds as its SendMessage handle.
            desc = shorten_label(data.get("description", ""))
            label = f'"{desc}" [{task_id}]' if desc else task_id
            reg.register_spawn(task_id, tool_use_id, label=label,
                               description=data.get("description", ""),
                               background=bool(data.get("is_backgrounded")))
        elif task_type == "local_bash" and not _main_background(data):
            # A sub-agent's command (``owned_by_subagent`` /
            # ``parent_task_id``: the sub-agent reads its end and says so in
            # its report) or a foreground one past a few seconds
            # (``is_backgrounded`` false: its own tool card shows it) is no
            # background command of the main agent. A foreground task the CLI
            # moves to the background later is registered at that patch.
            if data.get("is_backgrounded") is False and not _subagent_owned(data):
                self._foreground_bash[data.get("task_id", "")] = (
                    tool_use_id, data.get("description", ""))
            self._bg_bash_commands.pop(tool_use_id, None)
            return []
        elif task_type == "local_bash":
            # Backgrounded shell command: bind its shell id (task_id) to the
            # spawning Bash tool_use_id (gates the completion wait — task producer
            # + settle wait on this registry) AND emit the badge/inline block.
            # Emitted HERE, not at the Bash tool_use, so a REJECTED command —
            # which never starts and so never fires task_started — never strands a
            # badge. The pill's collapsed line is the description; it expands to
            # the real command (staged at the Bash tool_use's content_block_stop
            # — see _bg_bash_commands). Completion arrives via task_updated.
            task_id = data.get("task_id", "")
            desc = data.get("description", "")
            command = self._bg_bash_commands.pop(tool_use_id, "")
            # Nudge label: the shell id FIRST — it's the handle the model saw
            # in its Bash result ("running in background with ID: bXXX") and
            # what BashOutput/KillShell take — plus the command for recognition.
            text = shorten_label(command or desc)
            label = f"{task_id} — {text}" if text else task_id
            get_bg_command_registry(self.session_id).register_spawn(
                task_id, tool_use_id, label=label, description=desc or command,
            )
            # An empty command miss is fine: the dashboard pill falls back to
            # the paired Bash tool card's input (pairBgCommandBlocks).
            return [ClaudeStreamChunk(
                event_type="bg_command_start",
                event_data={
                    "tool_use_id": tool_use_id,
                    "command": command,
                    "description": desc,
                },
                session_id=self.actual_session_id,
            )]
        # unknown task_type: not gated, no dashboard event.
        return []

    def _handle_task_progress(self, data: dict) -> list[ClaudeStreamChunk]:
        """Forward a dynamic-workflow phase/agent tree; drop plain heartbeats."""
        wp = data.get("workflow_progress")
        if wp is None:
            return []  # non-workflow progress ping — noise
        return [ClaudeStreamChunk(
            event_type="workflow_progress",
            event_data={
                "tool_use_id": data.get("tool_use_id", ""),
                "workflow_progress": _truncate_workflow_previews(wp),
            },
            session_id=self.actual_session_id,
        )]

    def _handle_task_notification(self, data: dict) -> list[ClaudeStreamChunk]:
        """Stdout completion signal — workflow end, or a backup for the
        idle-safe SubagentStop hook (deduped via the registry)."""
        tool_use_id = data.get("tool_use_id", "")
        task_id = data.get("task_id", "")
        reg = get_subagent_registry(self.session_id)

        if tool_use_id and tool_use_id in reg.workflow_tuids:
            reg.workflow_tuids.discard(tool_use_id)
            return [ClaudeStreamChunk(
                event_type="workflow_ended",
                event_data={"tool_use_id": tool_use_id},
                session_id=self.actual_session_id,
            )]

        # Backup completion for a backgrounded shell command (the primary signal
        # is task_updated above; this is the stdout backup, deduped via the
        # registry). Checked before the subagent path — a bg-bash id is never in
        # the subagent registry, so this only keeps the emitted event type right.
        bgreg = get_bg_command_registry(self.session_id)
        if task_id and bgreg.mark_done(task_id, surfaced=not self._in_settle):
            return [ClaudeStreamChunk(
                event_type="bg_command_end",
                event_data={"tool_use_id": bgreg.tuid_for(task_id), "status": "completed"},
                session_id=self.actual_session_id,
            )]

        # Backup for SubagentStop. Only fires the WS completion on the
        # newly-done transition (buffer=False ignores untracked local_bash ids).
        if task_id and reg.mark_done(task_id):
            return [ClaudeStreamChunk(
                event_type="subagent_end",
                event_data={"tool_use_id": tool_use_id or reg.tuid_for(task_id),
                            "agent_id": task_id},
                session_id=self.actual_session_id,
            )]
        return []

    def _handle_control_request(self, data: dict) -> list[ClaudeStreamChunk]:
        """control_request from CLI stdout — typically can_use_tool (native permissions)."""
        request = data.get("request", {})
        req_subtype = request.get("subtype", "")
        if req_subtype == "can_use_tool":
            return [ClaudeStreamChunk(
                event_type="permission_prompt",
                event_data={
                    "request_id": data.get("request_id", ""),
                    "tool_name": request.get("tool_name", ""),
                    "tool_input": request.get("input", {}),
                    "tool_use_id": request.get("tool_use_id", ""),
                    "description": request.get("description", ""),
                },
                session_id=self.actual_session_id,
            )]
        logger.info(
            "[%s] unhandled control_request subtype=%s",
            self.session_id[:8], req_subtype
        )
        return []

    def _handle_stream_event(self, data: dict) -> list[ClaudeStreamChunk]:
        """stream_event: content_block_start/delta/stop, message_start/delta/stop."""
        event = data.get("event", {})
        event_type = event.get("type", "")

        if event_type == "content_block_start":
            return self._handle_content_block_start(event)
        if event_type == "content_block_delta":
            return self._handle_content_block_delta(event)
        if event_type == "content_block_stop":
            return self._handle_content_block_stop(event)
        if event_type == "message_start":
            return self._handle_message_start(event)
        if event_type == "message_delta":
            return self._handle_message_delta(event)

        # message_stop, etc. — no yield
        return []

    def _handle_message_delta(self, event: dict) -> list[ClaudeStreamChunk]:
        """A safety-classifier decline ends the turn; everything else in
        message_delta stays silent.

        The classifier can decline a request (``stop_reason: "refusal"``, HTTP
        200). Claude Code then goes on by itself ("continuing once with that
        noted"), so the decline is a typed ending: the turn's owner ends the
        process when it sees it, and the chat, the run and the delegator get
        one reason instead of a silently empty reply.
        """
        delta = event.get("delta", {}) or {}
        if delta.get("stop_reason") != "refusal":
            return []
        details = delta.get("stop_details") or event.get("stop_details") or {}
        return self._ending_chunks(turn_ending.TurnEnding(
            reason=turn_ending.DECLINED, detail=str(details.get("category") or ""),
        ))

    def _note_limit_notice(self, data: dict) -> None:
        """Claude Code answers a usage limit with a synthetic assistant message
        (model ``<synthetic>``, ``error: "rate_limit"``) and then an error
        result; the message's text is the notice the ending carries. The
        vendor's brief throttle says ``rate_limit`` too and is no limit of the
        account: its frame has no field for it (the transcript's row has
        ``apiErrorIsTransient``), so its own sentence is read."""
        data_message = data.get("message")
        message = data_message if isinstance(data_message, dict) else {}
        text = "".join(
            b.get("text", "") for b in (message.get("content") or [])
            if isinstance(b, dict) and b.get("type") == "text"
        ).strip()
        if (data.get("error") == "rate_limit" and not turn_ending.is_brief_throttle_text(text)) or (
                message.get("model") == "<synthetic>" and turn_ending.is_limit_text(text)):
            self._limit_notice = text or self._limit_notice
        if data.get("error") == SIGN_IN_REFUSED and not data.get("parent_tool_use_id"):
            self._refused_sign_in = True

    def _note_narration(self, data: dict) -> None:
        """A narration block: the server's summary of the prose the model
        wrote between tool calls, sent as a thinking block (CLI 2.1.280+
        lists it in ``narration_block_indexes``, wrapper-level beside the
        message). The index counts in the frame's own content, and with
        partial messages each frame carries the one block that just ended,
        before its ``content_block_stop``: so a frame listing 0 marks the
        open thinking block, which its stop re-sends as a progress note. A
        sub-agent's frames and an empty block are left as thinking."""
        indexes = data.get("narration_block_indexes")
        if not isinstance(indexes, list) or 0 not in indexes or data.get("parent_tool_use_id"):
            return
        message = data.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        block = content[0] if isinstance(content, list) and content else None
        text = block.get("thinking") if isinstance(block, dict) and block.get("type") == "thinking" else None
        if not isinstance(text, str) or not text.strip():
            return
        for entry in self.block_types.values():
            if entry.get("type") == "thinking" and entry.get("open") and "narration" not in entry:
                entry["narration"] = text
                return
        logger.debug("[%s] a narration frame with no open thinking block", self.session_id[:8])

    def _ending_chunks(self, ending: turn_ending.TurnEnding) -> list[ClaudeStreamChunk]:
        """The turn's typed ending, once: an open tool block is closed first
        (its call never ran)."""
        if self.ending_emitted:
            return []
        self.ending_emitted = True
        self.open_tools.clear()
        chunks: list[ClaudeStreamChunk] = []
        if self.active_tool:
            chunks.append(ClaudeStreamChunk(
                event_type="tool_end",
                event_data={"tool_id": self.active_tool["tool_id"], "name": self.active_tool["name"]},
                session_id=self.actual_session_id,
            ))
            self.active_tool = None
        chunks.append(ClaudeStreamChunk(
            event_type="turn_ending",
            event_data=ending.as_dict(),
            text=ending.line(),
            session_id=self.actual_session_id,
            is_error=True,
        ))
        return chunks

    def _handle_content_block_start(self, event: dict) -> list[ClaudeStreamChunk]:
        chunks: list[ClaudeStreamChunk] = []

        # If a tool was active but its stop event was lost, close it now
        if self.active_tool:
            chunks.append(ClaudeStreamChunk(
                event_type="tool_end",
                event_data={"tool_id": self.active_tool["tool_id"], "name": self.active_tool["name"]},
                session_id=self.actual_session_id,
            ))
            self.active_tool = None

        cb = event.get("content_block", {})
        idx = event.get("index", 0)
        cb_type = cb.get("type", "")
        self.block_types[idx] = {
            "type": cb_type,
            "name": cb.get("name", ""),
            "tool_id": cb.get("id", ""),
        }

        if cb_type == "text":
            if self.has_emitted_text or self._emitted_note:
                chunks.append(ClaudeStreamChunk(text="\n\n", session_id=self.actual_session_id))
        elif cb_type == "thinking":
            self.block_types[idx]["open"] = True
            chunks.append(ClaudeStreamChunk(
                event_type="thinking",
                event_data={"phase": "start"},
                session_id=self.actual_session_id,
            ))
        elif cb_type == "tool_use":
            said = self.block_types.get(idx - 1) if idx > 0 else None
            if said is not None and said.get("type") == "text" and said.get("said"):
                # The text right before this call in the same message is a
                # progress note: the mark tells the pump and the page. Blocks
                # of one message start in index order, so ``idx - 1`` is
                # this message's; a call that opens its message follows no
                # text of it.
                chunks.append(ClaudeStreamChunk(text="", event_data=dict(NOTE_MARK),
                                                session_id=self.actual_session_id))
            tool_name = cb.get("name", "")
            self.active_tool = {"name": tool_name, "tool_id": cb.get("id", "")}
            if cb.get("id"):
                self.open_tools.add(cb["id"])
            chunks.append(ClaudeStreamChunk(
                event_type="tool_start",
                event_data={"name": tool_name, "tool_id": cb.get("id", "")},
                session_id=self.actual_session_id,
            ))
            self._tool_inputs[idx] = []
            self._tool_input_names[idx] = tool_name

        return chunks

    def _handle_content_block_delta(self, event: dict) -> list[ClaudeStreamChunk]:
        delta = event.get("delta", {})
        delta_type = delta.get("type", "")

        if delta_type == "text_delta":
            text = delta.get("text", "")
            if not text:
                return []
            self.has_emitted_text = True
            block = self.block_types.get(event.get("index", 0))
            if block is not None and text.strip():
                block["said"] = True
            return [ClaudeStreamChunk(text=text, session_id=self.actual_session_id)]

        if delta_type == "thinking_delta":
            text = delta.get("thinking", "")
            if text:
                return [ClaudeStreamChunk(
                    event_type="thinking",
                    event_data={"text": text},
                    session_id=self.actual_session_id,
                )]
            return []

        if delta_type == "input_json_delta":
            delta_idx = event.get("index", 0)
            if delta_idx in self._tool_inputs:
                partial = delta.get("partial_json", "")
                if partial:
                    self._tool_inputs[delta_idx].append(partial)
            return []

        return []

    def _handle_content_block_stop(self, event: dict) -> list[ClaudeStreamChunk]:
        idx = event.get("index", 0)
        block_info = self.block_types.get(idx, {})
        chunks: list[ClaudeStreamChunk] = []

        if block_info.get("type") == "thinking":
            block_info.pop("open", None)
            narration = block_info.pop("narration", None)
            if narration:
                # The block was a note: its end says so (the pump and the
                # page drop the thinking they drew) and its words follow as
                # note text, which every reader of the agent's words reads,
                # a paragraph apart from the text before it.
                # has_emitted_text stays: the result's text fallback is the
                # answer's.
                lead = "\n\n" if self.has_emitted_text or self._emitted_note else ""
                self._emitted_note = True
                return [
                    ClaudeStreamChunk(event_type="thinking", event_data={"phase": "end", "note": True},
                                      session_id=self.actual_session_id),
                    ClaudeStreamChunk(text=lead + narration, event_data={"note": True},
                                      session_id=self.actual_session_id),
                ]
            chunks.append(ClaudeStreamChunk(
                event_type="thinking",
                event_data={"phase": "end"},
                session_id=self.actual_session_id,
            ))
            return chunks

        if block_info.get("type") != "tool_use" or idx not in self._tool_inputs:
            return chunks

        t_name = self._tool_input_names.get(idx, "")
        try:
            t_input = json.loads("".join(self._tool_inputs[idx]))
        except (json.JSONDecodeError, ValueError):
            t_input = {}

        if t_name in ("Task", "Agent"):
            self.agents_spawned += 1
            is_bg = bool(t_input.get("run_in_background", False))
            desc = t_input.get("description", "?")
            # tool_use_id is the dashboard's correlation key — the registry
            # binds it to the CLI task_id at `task_started`, and SUBAGENT_END
            # carries it back so the right widget clears on finish.
            tool_use_id = block_info.get("tool_id", "")
            logger.info(
                "[%s] subagent #%s spawned: "
                "%s (%s)",
                self.session_id[:8], self.agents_spawned, desc, 'bg' if is_bg else 'fg'
            )
            chunks.append(ClaudeStreamChunk(
                event_type="task_spawn",
                event_data={
                    "description": desc,
                    "subagent_type": t_input.get("subagent_type", ""),
                    "run_in_background": is_bg,
                    "tool_use_id": tool_use_id,
                    # Full Agent tool input (prompt, model, isolation, …) —
                    # the dashboard's subagent pill expands to it. Rides the
                    # event into the persisted turn block + live state, so
                    # history and reconnect render the same detail.
                    "tool_input": t_input,
                },
                session_id=self.actual_session_id,
            ))
        elif t_name == "mcp__delegation-mcp__delegate":
            # The delegate badge is emitted by the PROXY when the task is actually
            # created (the delegation spawn path → inject_pump_event delegate_spawn),
            # so a rejected delegation never strands a badge and spawn↔result
            # correlate by a stable task_id. Suppress the inline tool card here.
            pass
        elif t_name == "EnterPlanMode":
            chunks.append(ClaudeStreamChunk(
                event_type="plan_mode",
                event_data={"action": "enter"},
                session_id=self.actual_session_id,
            ))
        elif t_name == "ExitPlanMode":
            logger.info(
                "[%s] ExitPlanMode "
                "has_plan=%s",
                self.session_id[:8], 'plan' in t_input if t_input else False
            )
            chunks.append(ClaudeStreamChunk(
                event_type="plan_mode",
                event_data={"action": "exit", "tool_input": t_input},
                session_id=self.actual_session_id,
            ))
        elif t_name not in _SKIP_INLINE_TOOLS:
            chunks.append(ClaudeStreamChunk(
                event_type="tool_info",
                event_data={
                    "name": t_name,
                    "summary": _extract_tool_summary(t_name, t_input),
                    "tool_input": t_input,
                },
                session_id=self.actual_session_id,
            ))

        # NOTE: a backgrounded Bash's badge/inline block is emitted at
        # `task_started{local_bash}` (see _handle_task_started), NOT here — so a
        # permission-REJECTED command (which never starts → no task_started)
        # never strands a badge. Its normal tool card is still emitted above.
        # Stage the command by tool_use_id so that spawn event can carry it
        # (task_started itself only brings the model-written description).
        if t_name == "Bash" and t_input.get("run_in_background"):
            tuid = block_info.get("tool_id", "")
            if tuid:
                self._bg_bash_commands[tuid] = str(t_input.get("command") or "")

        # Task-tool checklist maintenance (the TodoWrite successor — see
        # __init__). Runs IN ADDITION to the tool_info card above.
        if t_name == "TaskCreate":
            tool_use_id = block_info.get("tool_id", "")
            subject = str(t_input.get("subject") or "").strip()
            if tool_use_id and subject:
                # The CLI-assigned id only appears in the tool RESULT —
                # stage the subject; _handle_user inserts the item.
                self._pending_task_creates[tool_use_id] = subject
        elif t_name == "TaskUpdate":
            update_chunk = self._apply_task_update(t_input)
            if update_chunk:
                chunks.append(update_chunk)

        self._tool_inputs.pop(idx, None)
        self._tool_input_names.pop(idx, None)
        return chunks

    def _apply_task_update(self, t_input: dict) -> ClaudeStreamChunk | None:
        """Apply a TaskUpdate input to the session checklist.

        TaskUpdate carries the task id directly ({taskId, status?, subject?}),
        so no result parsing is needed. `deleted` removes the item; an update
        for an id we never saw (created before a proxy restart) inserts a
        placeholder so the status still shows.
        """
        tid = str(t_input.get("taskId") or "").strip()
        if not tid:
            return None
        status = str(t_input.get("status") or "").strip()
        subject = str(t_input.get("subject") or "").strip()
        if status == "deleted":
            self._cc_tasks.pop(tid, None)
        else:
            item = self._cc_tasks.setdefault(
                tid, {"content": f"Task #{tid}", "status": "pending"},
            )
            if subject:
                item["content"] = subject
            if status in ("pending", "in_progress", "completed"):
                item["status"] = status
        return self._todo_snapshot_chunk()

    def _todo_snapshot_chunk(self) -> ClaudeStreamChunk:
        """Full-checklist snapshot in the TodoWrite `todos` shape (replace
        semantics — same contract the pump and TodoPanel already speak)."""
        items = list(self._cc_tasks.items())
        # Numeric creation order; non-numeric ids keep insertion order (stable sort).
        items.sort(key=lambda kv: (0, int(kv[0])) if kv[0].isdigit() else (1, 0))
        todos = [
            {"content": item["content"], "status": item["status"]}
            for _, item in items
        ]
        return ClaudeStreamChunk(
            event_type="todo_update",
            # persist_block: the TaskCreate/TaskUpdate family (unlike native TodoWrite)
            # has no tool-path block the panel can rehydrate from on an idle reload, so
            # ask the pump to persist a TodoWrite-shaped snapshot (same mechanism as
            # Codex update_plan). panel_only: the TaskCreate/TaskUpdate calls already
            # render their own inline cards, so the synthesized snapshot is restore-only
            # — the frontend suppresses it inline (no duplicate checklist card).
            event_data={"todos": todos, "persist_block": True, "panel_only": True},
            session_id=self.actual_session_id,
        )

    def _tool_answers(self, data: dict) -> list[ClaudeStreamChunk]:
        """The MCP calls this line answers, the main agent's or a sub-agent's
        (``tool_fees.claude_answers``): what a call costs is decided by its
        own answer, never by the ``tool_end`` that comes when the next block
        starts."""
        return [ClaudeStreamChunk(event_type="tool_answer", event_data=answer, session_id=self.actual_session_id)
                for answer in tool_fees.claude_answers(self.session_id, data)]

    def _handle_user(self, data: dict) -> list[ClaudeStreamChunk]:
        """Tool results ride back as `user` messages: each closes its tool
        call (``open_tools``). The only thing mined besides is the
        CLI-assigned task id a TaskCreate result carries
        ("Task #N created successfully: …") — the tool INPUT has no id, so
        the checklist item can only be inserted once the result lands."""
        content = (data.get("message") or {}).get("content")
        if not isinstance(content, list):
            return []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                self.open_tools.discard(block.get("tool_use_id", ""))
        if not self._pending_task_creates:
            return []
        inserted = False
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            subject = self._pending_task_creates.get(block.get("tool_use_id", ""))
            if not subject:
                continue
            m = _TASK_CREATED_RE.search(_tool_result_text(block))
            if not m:
                continue
            self._pending_task_creates.pop(block.get("tool_use_id", ""), None)
            self._cc_tasks[m.group(1)] = {"content": subject, "status": "pending"}
            inserted = True
        return [self._todo_snapshot_chunk()] if inserted else []

    def _handle_message_start(self, event: dict) -> list[ClaudeStreamChunk]:
        """A new API turn starting — capture per-turn context for the gauge.

        Subagent completion is driven by the SubagentStop hook (see the
        SubagentRegistry), not inferred from the next message_start.
        """
        ctx = _extract_turn_context(event)
        if ctx > 0:
            self.last_turn_context = ctx
        return []

    def _handle_result(self, data: dict) -> list[ClaudeStreamChunk]:
        """CLI result event — close active tool, emit text+error+metadata."""
        chunks: list[ClaudeStreamChunk] = []

        # Close any tool block that didn't get a stop event
        if self.active_tool:
            chunks.append(ClaudeStreamChunk(
                event_type="tool_end",
                event_data={"tool_id": self.active_tool["tool_id"], "name": self.active_tool["name"]},
                session_id=self.actual_session_id,
            ))
            self.active_tool = None
        self.open_tools.clear()

        result_text = data.get("result", "")
        is_error = bool(data.get("is_error", False))

        # Emit result text / error BEFORE metadata so dashboard ordering is right
        error_text = result_text
        if not error_text and is_error:
            errors_list = data.get("errors", [])
            if errors_list:
                error_text = "; ".join(str(e) for e in errors_list)
        if is_error and self.ending_emitted:
            pass  # the typed ending already said it
        elif is_error and self.interrupted and error_text.lstrip().startswith("[ede_diagnostic]"):
            pass  # the interrupt this turn was asked for ended it
        elif is_error and (self._limit_notice or turn_ending.is_limit_text(error_text)):
            chunks.extend(self._ending_chunks(turn_ending.TurnEnding(
                reason=turn_ending.LIMIT,
                resets_at=self._limit_resets_at,
                detail=(self._limit_notice or error_text).strip(),
                window=self._limit_window,
            )))
        elif error_text and is_error:
            # The engine's own error result (a dropped connection, a bad
            # request): the process answered and stays, the ending says so.
            chunks.extend(self._ending_chunks(turn_ending.TurnEnding(
                reason=turn_ending.ERROR, detail=error_text.strip(), sign_in=self._refused_sign_in,
            )))
        elif (result_text and not self.has_emitted_text
                and result_text != RESUME_HANDSHAKE_RESULT):
            # Result text wasn't streamed via stream_events. The resume
            # handshake sentinel is never emitted: it is CLI plumbing, not an
            # answer — emitting it would both display junk and count as
            # content against the foreign-result gate.
            chunks.append(ClaudeStreamChunk(
                text=result_text,
                session_id=self.actual_session_id,
            ))

        # Metadata
        context_max = _extract_context_window(data)
        self._warn_context_window_drift(data)
        meta: dict = {
            "cost_usd": data.get("total_cost_usd") or 0.0,
            "duration_ms": data.get("duration_ms", 0),
        }
        if self.last_turn_context > 0 and context_max > 0:
            meta["context_used"] = self.last_turn_context
            meta["context_max"] = context_max
        result_usage = data.get("usage", {}) or {}
        meta["cache_read"] = result_usage.get("cache_read_input_tokens", 0)
        meta["cache_write"] = result_usage.get("cache_creation_input_tokens", 0)
        meta["input_tokens"] = result_usage.get("input_tokens", 0)
        meta["output_tokens"] = result_usage.get("output_tokens", 0)
        chunks.append(ClaudeStreamChunk(
            event_type="metadata",
            event_data=meta,
            session_id=self.actual_session_id,
        ))

        return chunks

    def _warn_context_window_drift(self, data: dict) -> None:
        """Warn once per session when the CLI's reported context window
        disagrees with the model registry.

        A CLI build that predates a model reports its generic default
        contextWindow for it, so the gauge — and the CLI's own auto-compact —
        run against the wrong window. The registry never overrides the gauge
        (the live CLI is the truth for what the process actually enforces);
        this is the tripwire that makes a stale CLI on the execution target
        visible in the proxy log.
        """
        sid = self.actual_session_id or ""
        if not sid or sid in _ctx_window_warned:
            return
        import config as app_config
        for model_id, usage in (data.get("modelUsage") or {}).items():
            if not isinstance(usage, dict):
                continue
            entry = app_config.MODEL_REGISTRY.get(model_id)
            reported = usage.get("contextWindow", 0)
            if entry and reported and reported != entry.get("context_window"):
                if len(_ctx_window_warned) > 4096:
                    _ctx_window_warned.clear()
                _ctx_window_warned.add(sid)
                logger.warning(
                    "Session %s: CLI reports context window %s for %s "
                    "(registry: %s) — the execution target's CLI likely "
                    "predates this model",
                    sid, reported, model_id, entry.get("context_window"),
                )
                return

    def reset_for_settle(self) -> None:
        """Reset per-turn parsing state on settle entry (after result).

        Clears block_types, active_tool, has_emitted_text, and the tool-input
        buffers. Preserves the spawn counter (agents_spawned) and the
        session-scoped task checklist (_cc_tasks).
        """
        self.block_types.clear()
        self.active_tool = None
        self.open_tools.clear()
        self.has_emitted_text = False
        self._emitted_note = False
        self._tool_inputs.clear()
        self._tool_input_names.clear()
        self._pending_task_creates.clear()
        self._in_settle = True

    def reset_for_foreign_skip(self) -> None:
        """Reset per-turn parsing state after a skipped foreign result.

        A resume-settlement mini-turn may have set has_emitted_text (or left
        half-open blocks); without this reset the DRIVEN turn's result-text
        fallback in _handle_result would be suppressed and the real answer
        silently dropped. Same clears as reset_for_settle but the turn has
        NOT entered settle — _in_settle stays off so background completions
        that land next still surface with their normal semantics.
        """
        self.block_types.clear()
        self.active_tool = None
        self.open_tools.clear()
        self.has_emitted_text = False
        self._emitted_note = False
        self._tool_inputs.clear()
        self._tool_input_names.clear()
        self._pending_task_creates.clear()
