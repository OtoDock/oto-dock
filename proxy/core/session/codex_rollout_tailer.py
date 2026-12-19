"""Persist an interactive Codex CLI session's rollout JSONL into chat_messages.

The Codex twin of :mod:`core.session.transcript_tailer` (which is Claude-JSONL-specific).
Interactive sessions don't flow through the pump, so
nothing writes their turns to the DB. The machine that runs the terminal forwards
the Codex **rollout** JSONL's new lines (``tail_lines``), and this module appends
their user/assistant text to ``chat_messages`` for dashboard visibility and captures
the thread id into ``chats.codex_thread_id`` so the existing ``codex resume <id>``
path can continue the chat after a kill/reopen.

Rollout format (``$CODEX_HOME/sessions/<Y>/<M>/<D>/rollout-<ts>-<uuid>.jsonl``): each
line is ``{timestamp, type, payload}``. We read:
  - ``session_meta`` (line 0) → ``payload.id`` is the thread id; ``payload.cwd`` /
    ``originator`` / ``thread_source`` discriminate the right rollout.
  - ``response_item`` with ``payload.type == "message"`` → a turn message:
    ``payload.role`` (user|assistant|developer) + ``payload.content[]`` blocks of
    ``{type: input_text|output_text, text}``.
We KEEP user + assistant text (an assistant message whose ``phase`` is
``commentary``, the preamble before a step, as a progress note: the pump's
assistant row with ``NOTE_ROW``) and SKIP: the ``developer`` perms message, the
synthetic first ``user`` message (the AGENTS.md / ``<environment_context>`` /
``<INSTRUCTIONS>`` injection), and everything that isn't a message (reasoning,
tool calls, events).

Tool + reasoning rollout items ALSO persist, as the same ``role="event"`` rows the
headless pump writes (mirroring ``transcript_tailer`` — see
``transcript_tool_events`` for the shared shape/policy): ``function_call`` /
``custom_tool_call`` and their ``*_output`` twins pair through a per-session
``ToolEventBuffer`` (keyed on ``call_id``; a call whose output never lands is
dropped, like an aborted headless tool) into one ``tool`` block each —
``exec_command`` renders as ``Bash`` and ``update_plan`` as a ``TodoWrite``
checklist snapshot, the headless display names; ``tool_search_call`` /
``web_search_call`` map to ``ToolSearch`` / ``web_search``; the delegation MCP's
``delegate`` is skipped (the delegation endpoint persists its own
``delegate_spawn`` row); ``reasoning`` summaries persist as ``thinking`` rows;
``request_user_input`` persists an immediate ``question`` row (its answer output
is never attached) and, while unanswered at batch end, folds the batch to a
turn close with ``question_pending=True`` — the Claude ``AskUserQuestion``
parity (see ``transcript_tailer``).

Like the Claude tailer, this is also the ONLY ``usage_records`` writer for
interactive Codex sessions: each ``event_msg``/``token_count`` event is one
model call's report, read into its request by the session's
``core.layers.codex.usage.CodexReports`` (a repeated report is no new call),
kept per model (the last ``turn_context`` before the line names it) and
flushed through the shared ``transcript_tool_events.record_batch_usage``,
which prices each call on its own.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from core.session.history_seed import strip_seed_prefix
from core.session.transcript_tailer import author_sub_for, line_time
from core.session.transcript_tool_events import (
    NOTE_ROW,
    ToolEventBuffer,
    attach_result,
    consume_sent_prompt,
    persist_event,
    record_batch_usage,
)
from storage.chat.chat_titles import title_from_prompt, without_start_context
from ws import wire_events as wire

if TYPE_CHECKING:
    from config import RequestTokens
    from core.layers.codex.usage import CodexReports

logger = logging.getLogger("otodock.codex_rollout_tailer")


def _record_rate_limits(session_id: str, snapshot: dict, timestamp) -> None:
    """A ``token_count`` line's ``rate_limits``: the account's window state,
    for the pool (synchronous: the tailer runs in a thread)."""
    from core.layers.codex.usage import record_snapshot
    try:
        record_snapshot(
            session_id, snapshot, timestamp if isinstance(timestamp, str) else None)
    except Exception:  # noqa: BLE001  # a window sample spans the pool and the store: the tail goes on
        logger.debug("rollout tailer: window record failed", exc_info=True)

# session_id → tool call/output pairing + dedupe state (see ToolEventBuffer).
_tool_events: dict[str, ToolEventBuffer] = {}
# session_ids whose thread id has already been written to chats.codex_thread_id.
_thread_saved: set[str] = set()
# session_id → the model named by the last `turn_context` line seen — the
# usage-row model (token_count events carry no model). Falls back to the chat
# row's model in record_batch_usage when no turn_context arrived yet.
_usage_models: dict[str, str] = {}
# session_id → its thread's usage reports read so far (``CodexReports``):
# a report that repeats the previous one is no new call.
_usage_reports: dict[str, CodexReports] = {}
# session_id → the (model, collaboration mode) of the last MAIN turn: a main
# turn on another model in the same mode is a person's pick (``/model``), the
# batch's ``model_chosen``. Each mode carries its own model, so a mode toggle
# is no pick; the session's first turn is the model it started on, never one.
_turn_models: dict[str, tuple[str, str]] = {}

def seek_past_existing(session_id: str, chat_id: str = "") -> int:
    """The engine's tailer interface at a terminal's attach: the session's
    pairing state, and no cursor. Codex's rollout reaches the platform as
    the lines its machine forwards (``tail_lines``), and the machine seeks
    past the history itself."""
    _tool_events[session_id] = ToolEventBuffer()
    return 0


def forget(session_id: str) -> None:
    """Drop all per-session state (called on interactive-session close).
    Still-pending tool blocks drop with it — a call whose output never arrived
    isn't persisted headless either."""
    _thread_saved.discard(session_id)
    _tool_events.pop(session_id, None)
    _usage_models.pop(session_id, None)
    _usage_reports.pop(session_id, None)
    _turn_models.pop(session_id, None)


# What a search of a home's rollouts answers.
FOUND, MISSING, UNDECIDED = "found", "missing", "undecided"
# A thread id names a file: Codex's ids are UUIDs.
_THREAD_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
# How many entries a search reads before it answers UNDECIDED.
_FIND_MAX_ENTRIES = 100_000
# A rollout sits three folders below ``sessions`` (YYYY/MM/DD): deeper
# folders are not entered.
_FIND_MAX_DEPTH = 8
# A ``session_meta`` record is under 2 KiB; a longer first record reads as
# unknown.
_META_MAX_BYTES = 64 * 1024


def find_rollout(codex_home: str, thread_id: str, agent: str = "") -> tuple[str, str | None]:
    """Where the rollout of ``thread_id`` is under a Codex home:
    ``(FOUND, path)``, ``(MISSING, None)`` or ``(UNDECIDED, None)``.

    The search walks ``<home>/sessions`` beneath the agent's real folder
    (``core.agent_folder``), entering no link below it and the newest dated
    folders first (Codex files a rollout under ``YYYY/MM/DD``), and stops at
    the first ``rollout-*-<thread>.jsonl`` that is a regular file; no folder
    more than ``_FIND_MAX_DEPTH`` below ``sessions`` is entered. The path
    is ``codex_home`` as given, joined. A home in no agent's folder, a link
    at ``sessions`` or above it, a missing folder or an id that cannot name
    a file is MISSING. A search past ``_FIND_MAX_ENTRIES`` entries, in all
    or in one folder, or one that met a folder it could not read, is
    UNDECIDED: a caller never takes it for a missing thread. ``agent`` is
    the agent whose folder holds the home, when the caller knows it: the
    owner then needs no listing of the agents folder to find it. Blocking:
    off the event loop."""
    import fnmatch

    from core.agent_folder import beneath_agent
    from services.infra import safe_fs
    if not codex_home or not _THREAD_RE.fullmatch(thread_id or ""):
        return MISSING, None
    try:
        root, rel = beneath_agent(codex_home, agent)
    except (safe_fs.SafeFsError, ValueError):
        return MISSING, None
    pattern = f"rollout-*-{thread_id}.jsonl"
    unread: list[OSError] = []
    seen = 0
    base = posixpath.join(rel, "sessions")
    try:
        for step in safe_fs.walk_beneath(root, base, onerror=unread.append, max_entries=_FIND_MAX_ENTRIES):
            if step.rel.count("/") - base.count("/") >= _FIND_MAX_DEPTH:
                del step.dirs[:]
            step.dirs.reverse()
            for name in step.files:
                if fnmatch.fnmatchcase(name, pattern):
                    return FOUND, os.path.join(codex_home, step.rel[len(rel):].lstrip("/"), name)
            seen += len(step.dirs) + len(step.files) + len(step.symlinks) + len(step.other)
            if seen > _FIND_MAX_ENTRIES:
                logger.warning("rollout of thread %s: the search passed %d entries in %s",
                               thread_id[:8], _FIND_MAX_ENTRIES, codex_home)
                return UNDECIDED, None
    except safe_fs.TooManyEntries:
        logger.warning("rollout of thread %s: a folder of %s holds more than %d entries",
                       thread_id[:8], codex_home, _FIND_MAX_ENTRIES)
        return UNDECIDED, None
    except (FileNotFoundError, NotADirectoryError, safe_fs.SafeFsError):
        return MISSING, None
    except OSError:
        logger.warning("rollout of thread %s: %s could not be searched", thread_id[:8], codex_home,
                       exc_info=True)
        return UNDECIDED, None
    if unread:
        logger.warning("rollout of thread %s: %d folder(s) of %s could not be read",
                       thread_id[:8], len(unread), codex_home)
        return UNDECIDED, None
    return MISSING, None


def read_session_meta(path: str, agent: str = "") -> dict | None:
    """The first record's ``session_meta`` payload of a rollout, or None.
    The file is read beneath the agent's real folder (``core.agent_folder``)
    with no link at any part below it (a pipe is refused at once), at most
    ``_META_MAX_BYTES``. Blocking."""
    from core.agent_folder import beneath_agent
    from services.infra import safe_fs
    try:
        fd, _st = safe_fs.open_regular_for_read(*beneath_agent(path, agent))
    except (OSError, ValueError):
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            first = fh.readline(_META_MAX_BYTES + 1)
    except OSError:
        return None
    if len(first) > _META_MAX_BYTES:
        return None
    try:
        obj = json.loads(first.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("type") != "session_meta":
        return None
    payload = obj.get("payload")
    return payload if isinstance(payload, dict) else {}


def resolve_and_tail(session_id: str, chat_id: str) -> dict:
    """The engine's tailer interface at a close and in the idle sweep:
    nothing to read here. Codex's rollout reaches the platform as the lines
    its machine forwards (``tail_lines``)."""
    return {"persisted": 0, "reason": "no_rollout"}


_COMMENTARY = "commentary"

_SYNTHETIC_USER_PREFIXES = ("# AGENTS.md instructions", "<user_instructions>",
                            "<turn_aborted>")


def _is_synthetic_user(text: str) -> bool:
    """True for Codex's injected user-role messages (the AGENTS.md instructions /
    environment-context / user-instructions blocks) — not real user turns."""
    s = (text or "").lstrip()
    if s.startswith(_SYNTHETIC_USER_PREFIXES):
        return True
    return "<environment_context>" in s


def _extract_text(content) -> str:
    """Concatenate the text of a Codex message's content (str or block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict)
            and b.get("type") in ("input_text", "output_text", "text")
        )
    return ""


def _title_from_prompt(text: str) -> str:
    """The default title of a Codex terminal chat from its first user row
    (``storage/chat/chat_titles.title_from_prompt``); "" when the row holds
    nothing a person wrote, so the chat stays untitled for the next real
    prompt (callers skip the empty title)."""
    return title_from_prompt(text)


def _turn_context_pick(b: _RolloutBatch, payload: dict) -> None:
    """A main turn's ``turn_context`` (its ``turn_id`` is its root's, or it
    names none): its model and mode become the session's last, and a model
    other than the last one in the same mode is a pick."""
    root = payload.get("root_turn_id")
    if root and root != payload.get("turn_id"):
        return
    model = str(payload.get("model") or "")
    mode = str((payload.get("collaboration_mode") or {}).get("mode") or "")
    last = _turn_models.get(b.session_id)
    _turn_models[b.session_id] = (model, mode)
    if last is not None and last[1] == mode and last[0] != model:
        b.model_chosen = model


def tail_lines(session_id: str, chat_id: str, lines: list[str]) -> dict:
    """Persist rollout lines FORWARDED from a remote satellite.

    The Codex twin of :func:`transcript_tailer.tail_lines`: the rollout JSONL lines
    arrive over the WS (``transcript_lines`` frame) from the satellite's
    ``CodexPtySession`` instead of a local file. The SATELLITE owns the once-only
    guarantee (a byte offset + a seek past pre-existing history on ``resume``), so
    there is no proxy-side line cursor here — :func:`_process_rollout_lines` persists
    every message it is handed."""
    if not chat_id or not lines:
        return {"persisted": 0, "reason": "empty"}
    return _process_rollout_lines(session_id, chat_id, lines)


# Rollout tool names → the headless display names the dashboard already renders
# (the codex translator maps commandExecution→Bash / webSearch→web_search).
_PLAN_STATUSES = frozenset({"pending", "in_progress", "completed"})

_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)


def _plan_todos(args: dict) -> list[dict]:
    """``update_plan`` arguments → the TodoWrite ``todos`` shape the checklist
    panel rehydrates from (statuses normalized; unknown → pending)."""
    todos = []
    for step in args.get("plan") or []:
        if not isinstance(step, dict):
            continue
        raw = step.get("status", "")
        status = {"inProgress": "in_progress"}.get(raw, raw)
        todos.append({
            "content": step.get("step", ""),
            "status": status if status in _PLAN_STATUSES else "pending",
        })
    return todos


def _patch_summary(patch: str) -> str:
    """apply_patch input → changed-file summary, mirroring the headless
    fileChange summary (first 3 basenames + overflow count)."""
    names = [m.group(1).strip().replace("\\", "/").rsplit("/", 1)[-1]
             for m in _PATCH_FILE_RE.finditer(patch or "")]
    suffix = f" +{len(names) - 3}" if len(names) > 3 else ""
    return ", ".join(names[:3]) + suffix


def _patch_paths(patch) -> list[str]:
    """apply_patch input → the files it changes, as the headless translator's
    ``_codex_paths`` (a fileChange's per-file ``path``: Add / Update / Delete,
    a move keyed by its source)."""
    if not isinstance(patch, str):
        return []
    return list(dict.fromkeys(
        p for p in (m.group(1).strip() for m in _PATCH_FILE_RE.finditer(patch)) if p))


# Multi-agent v2 tool surface (codex 0.144 — what an "ultra" turn calls to
# orchestrate its sub-agents). Rendered as regular tool cards with a
# task/message summary; the sub-agents themselves run on their own threads
# (their rollouts are thread_source=="subagent" — never tailed).
_MULTI_AGENT_TOOLS = frozenset({
    "spawn_agent", "wait_agent", "send_message",
    "interrupt_agent", "followup_task", "list_agents",
})

_CODE_MODE_EXEC_RE = re.compile(r"tools\.exec_command\(\s*(\{.*?\})\s*\)", re.S)


def _code_mode_bash(raw: str) -> str | None:
    """The single shell command inside a code-mode ``exec`` script, or None.

    Codex 0.144's code mode wraps shell commands as JS scripts calling
    ``tools.exec_command({...})`` under a custom tool named ``exec``. When the
    script is essentially ONE exec_command call, render it as the Bash card
    the headless translator emits for commandExecution items (display
    parity); a script composing multiple tool calls keeps the honest generic
    "exec" card with the script as its input."""
    if raw.count("tools.") != 1:
        return None
    m = _CODE_MODE_EXEC_RE.search(raw)
    if not m:
        return None
    try:
        args = json.loads(m.group(1))
    except (json.JSONDecodeError, ValueError):
        return None
    cmd = args.get("cmd")
    return cmd if isinstance(cmd, str) and cmd else None


def _persist_block(task_store, chat_id: str, block: dict) -> int:
    """Persist one event block. Returns rows written (1)."""
    persist_event(task_store, chat_id, block)
    return 1


def _on_rollout_tool_call(buf: ToolEventBuffer, task_store, chat_id: str,
                          payload: dict,
                          open_questions: set[str]) -> int:
    """One ``function_call`` / ``custom_tool_call`` item. Most open a pending
    ``tool`` block that persists when the matching ``*_output`` lands;
    ``update_plan`` persists a TodoWrite checklist snapshot immediately (its
    output is dropped, like the pump's synthesized block) and the delegation
    MCP is skipped entirely (its ``delegate_spawn`` row comes from the
    delegation endpoint).

    ``request_user_input`` (the AskUserQuestion analogue, exposed to the TUI
    via our ``default_mode_request_user_input`` feature flag) additionally
    registers in ``open_questions`` (batch state): the TUI blocks on its
    bottom-pane picker, so a call still unanswered at batch end folds the
    batch to a turn CLOSE (see ``_process_rollout_lines``) — mirroring the
    Claude tailer's ``AskUserQuestion`` handling."""
    from core.layers.codex import tool_names
    from core.layers.codex.codex_approvals import platform_line
    name = payload.get("name", "")
    call_id = payload.get("call_id") or payload.get("id") or ""

    if payload.get("type") == "custom_tool_call":
        raw = payload.get("input") or ""
        args: dict = {"input": raw}
        if name == "apply_patch":
            summary = _patch_summary(raw)
        else:
            # The code-mode ``exec`` custom tool is a shell only when its
            # input parses as one; the platform name is the table's.
            cmd = _code_mode_bash(raw) if name == "exec" else None
            if cmd:
                cmd = platform_line(cmd)
                name = tool_names.canonical(name)
                summary = cmd[:100] + "..." if len(cmd) > 100 else cmd
            else:
                summary = raw[:100] + "..." if len(raw) > 100 else raw
    else:
        try:
            args = json.loads(payload.get("arguments") or "{}")
        except (json.JSONDecodeError, ValueError):
            args = {}
        if not isinstance(args, dict):
            args = {}
        if name == "delegate":
            if call_id:
                buf.claim(call_id)
            return 0
        if name == "request_user_input":
            # Question card, persisted immediately — the answer output is
            # never attached (the model's next message reflects it), matching
            # the Claude question row.
            if call_id:
                if not buf.claim(call_id):
                    return 0
                open_questions.add(call_id)
            return _persist_block(task_store, chat_id, {
                "type": wire.QUESTION, "tool_name": name,
                "tool_input": args, "tool_id": call_id,
            })
        if name == "update_plan":
            if call_id and not buf.claim(call_id):
                return 0
            return _persist_block(task_store, chat_id, {
                "type": wire.PERSISTED_TOOL, "name": tool_names.canonical(name), "tool_id": call_id,
                "tool_input": {"todos": _plan_todos(args)},
            })
        if name == "exec_command":
            # Shown as the model wrote it, when the record holds the
            # permission gate's wrapper (``platform_line``).
            cmd = platform_line(str(args.get("cmd") or ""))
            if isinstance(args.get("cmd"), str) and cmd != args["cmd"]:
                args = {**args, "cmd": cmd}
            name = tool_names.canonical(name)
            summary = cmd[:100] + "..." if len(cmd) > 100 else cmd
        elif name in _MULTI_AGENT_TOOLS:
            # Multi-agent v2 (ultra / proactive orchestration): keep the wire
            # tool name on the card (honest — this is Codex's own machinery,
            # not the platform's delegate feature) and summarize with the
            # task/message the orchestrator provided (the generic key probe
            # below knows none of these arg names).
            summary = str(args.get("task_name") or args.get("message") or "")
            summary = summary[:100] + "..." if len(summary) > 100 else summary
        else:
            from core.layers.cli.helpers import _extract_tool_summary
            summary = _extract_tool_summary(name, args)

    block = {"type": wire.PERSISTED_TOOL, "name": name, "tool_id": call_id or name,
             "summary": summary, "active": False, "tool_input": args}
    if not call_id:
        # No id to pair the output with — persist input-only rather than lose it.
        return _persist_block(task_store, chat_id, block)
    if buf.claim(call_id):
        buf.pending[call_id] = block
    return 0


def _on_rollout_tool_output(buf: ToolEventBuffer, task_store, chat_id: str,
                            call_id: str, output,
                            session_id: str = "") -> int:
    """Pair a ``*_output`` item with its pending block and persist the pair.
    Also the Codex terminal's ONE ``post_tool`` source (session_events):
    the forwarder stands down under ``OTO_INTERACTIVE``."""
    blk = buf.close(call_id) if call_id else None
    if blk is None:
        return 0  # pre-buffer call, or a deliberately skipped tool's output
    if not isinstance(output, str):
        try:
            output = json.dumps(output)
        except (TypeError, ValueError):
            output = str(output)
    attach_result(blk, output)
    if session_id:
        from core.session import session_events
        blk_input = blk.get("tool_input")
        tool_input = blk_input if isinstance(blk_input, dict) else {}
        if blk.get("name") == "apply_patch":
            # The patch's files only in the record (the persisted row keeps
            # the raw input): the checks' changed set reads written paths.
            paths = _patch_paths(tool_input.get("input"))
            if paths:
                tool_input = {**tool_input, "_codex_paths": paths}
        session_events.post_tool(
            session_id, blk.get("name") or "", tool_use_id=call_id,
            tool_input=tool_input, is_error=bool(blk.get("is_error")), source="tailer",
        )
    return _persist_block(task_store, chat_id, blk)


#: The tool response items ``_rollout_tool_item`` reads (a call or its
#: output, a tool search, a web search).
_TOOL_ITEM_KINDS = frozenset({"function_call", "custom_tool_call", "function_call_output",
                              "custom_tool_call_output", "tool_search_call",
                              "tool_search_output", "web_search_call"})


@dataclass
class _RolloutBatch:
    """One batch of rollout lines: what the parse loop reads and the
    counters it fills, handed to the per-item functions and to the batch's
    end. The context first (the session, the chat, the store, the buffer
    the pairing waits in)."""
    session_id: str
    chat_id: str
    task_store: Any
    buf: ToolEventBuffer
    # The model a person picked in this batch (``_turn_models``), or "".
    model_chosen: str = ""
    persisted: int = 0
    message_rows: int = 0
    # Early-title counters (interactive_session accumulates them across
    # batches and fires the LLM title upgrade mid-turn at char/tool
    # thresholds). Incremented ONLY at actual persist sites;
    # question/thinking/system rows are excluded (tool rows only).
    assistant_chars: int = 0
    tool_rows: int = 0
    first_user_text: str | None = None
    # Turn-end signal for the interactive completion watcher: Codex writes one
    # ``event_msg``/``task_complete`` per turn (with the
    # final text in ``last_agent_message``). interactive_session gates the actual
    # completion on min-turn-time + fire-once, so this is just the signal.
    saw_task_complete: bool = False
    last_agent_message: str = ""
    # The LAST turn-relevant record in the batch — a batch can straddle a turn
    # boundary ([task_complete, user new-prompt] in one forward), where
    # ``turn_complete`` alone would read "idle" while a new turn is opening.
    # Vocabulary shared with transcript_tailer: "user" (a prompt opened a
    # turn), "tool_use" (agent output mid-turn, no completion yet),
    # "end_turn" (task_complete), None (nothing turn-relevant).
    last_signal: str | None = None
    # The rollout line behind ``last_signal``: its own time (transcript_tailer).
    last_signal_at: float | None = None
    # A prompt came in this batch (twin of transcript_tailer's).
    prompted: bool = False
    # request_user_input call_ids fired this batch and not yet answered. The
    # TUI blocks on the bottom-pane picker (no further items until the
    # function_call_output), so an id still open at batch end means the CLI
    # is parked on the question — the batch folds to a turn close below,
    # mirroring the Claude tailer's AskUserQuestion fold.
    open_questions: set[str] = field(default_factory=set)
    # compacted rollout item seen this batch (see the handler below).
    compacted: bool = False
    # The typed ending a failed turn's ``task_complete`` carried.
    ending: Any = None
    # The model calls newly reported this batch, per the model the last
    # ``turn_context`` before each named. Flushed once at batch end.
    requests: dict[str, list[RequestTokens]] = field(default_factory=dict)


def _process_rollout_lines(session_id: str, chat_id: str, lines) -> dict:
    """Parse Codex rollout JSONL lines → persist user/assistant text + tool/
    thinking event rows to ``chat_messages``, capture the thread id into
    ``chats.codex_thread_id``, backfill the chat title, and report the per-turn
    ``task_complete`` signal.

    The lines are those :func:`tail_lines` is handed (the machine already
    seeked past existing history). Persists EVERY block it is handed — once-only
    is the machine's byte offset's, and a line sent again is claimed below.

    Usage accounting: each ``event_msg``/``token_count`` event is one model
    call's report, ``info.last_token_usage`` that call's tokens. A line is
    claimed once (overlapping deliveries), then read by the session's
    ``CodexReports``: a report that repeats the previous one is no new call,
    and the split (cached tokens inside the input, cache writes a part of the
    uncached rest) is the headless reader's. The batch keeps each call under
    its line's model and flushes one ``usage_records`` row per model via
    ``record_batch_usage``, which prices every call on its own."""
    from storage import database as task_store
    b = _RolloutBatch(session_id=session_id, chat_id=chat_id, task_store=task_store,
                      buf=_tool_events.setdefault(session_id, ToolEventBuffer()))
    for raw in lines:
        raw = (raw or "").strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue

        otype = obj.get("type")
        payload = obj.get("payload") or {}

        if otype == "session_meta":
            tid = payload.get("id") or ""
            if tid and session_id not in _thread_saved:
                try:
                    task_store.update_chat(chat_id, codex_thread_id=tid)
                except Exception:
                    logger.exception(
                        "codex tail %s: thread-id persist failed", session_id[:8]
                    )
                _thread_saved.add(session_id)
            continue

        if otype == "turn_context":
            # Names the model serving this turn — the usage rows' model field
            # (token_count events don't carry one).
            if payload.get("model"):
                _usage_models[session_id] = str(payload["model"])
                _turn_context_pick(b, payload)
            continue

        if otype == "event_msg":
            _rollout_event_msg(b, obj, payload)
            continue

        if otype == "compacted":
            # Context compaction finished (codex-rs RolloutItem::Compacted).
            # Claude twin lives in transcript_tailer (compact_boundary):
            # surface a history row + flag the batch so an IDLE session runs
            # turn-end effects; a mid-turn auto-compact keeps its open turn.
            persist_event(task_store, chat_id, {
                "type": wire.SYSTEM,
                "subtype": wire.SUBTYPE_CONTEXT_COMPRESSED,
                "message": "Conversation compacted",
            })
            b.persisted += 1
            b.compacted = True
            continue

        if otype != "response_item":
            continue
        ptype = payload.get("type")
        if ptype in _TOOL_ITEM_KINDS:
            _rollout_tool_item(b, obj, payload, ptype)
            continue
        if ptype == "reasoning":
            _rollout_reasoning(b, payload)
            continue
        if ptype != "message":
            continue
        _rollout_message(b, obj, payload)
    return _finish_rollout_batch(b)


def _rollout_event_msg(b: _RolloutBatch, obj: dict, payload: dict) -> None:
    """An ``event_msg`` line: the usage and window sample of a
    ``token_count``, a stream error's throttle, the turn's completion or
    its abort; any other kind is nothing to the chat."""
    if payload.get("type") == "token_count":
        info = payload.get("info") or {}
        last = info.get("last_token_usage") or {}
        total = info.get("total_token_usage") or {}
        # Claim per event line: no id, so key on the envelope timestamp and
        # the running total, identical on a re-delivery of the line. A report
        # Codex itself sent again has a time of its own: CodexReports reads it.
        key = (f"usage:{obj.get('timestamp', '')}"
               f":{total.get('total_tokens', 0)}")
        fresh = b.buf.claim(key)
        if last and fresh:
            from core.layers.codex.usage import CodexReports
            reports = _usage_reports.setdefault(b.session_id, CodexReports())
            request = reports.take(
                total=total.get("total_tokens"),
                input_tokens=int(last.get("input_tokens") or 0),
                cached=int(last.get("cached_input_tokens") or 0),
                cache_write=int(last.get("cache_write_input_tokens") or 0),
                output=int(last.get("output_tokens") or 0))
            if request is not None:
                b.requests.setdefault(_usage_models.get(b.session_id, ""), []).append(request)
        if fresh and isinstance(payload.get("rate_limits"), dict):
            # The account's window state rides next to the counts; the
            # envelope timestamp dates the observation, so a replayed
            # line never reads as a fresh one.
            _record_rate_limits(b.session_id, payload["rate_limits"],
                                obj.get("timestamp"))
        return
    if payload.get("type") in ("error", "stream_error"):
        # CLI-reported stream/API error (its own marker, never model prose;
        # a ``stream_error`` is its retry notice): no ending, a transient
        # overload's brief nudge only. A turn's real failure, a limit among
        # them, rides its ``task_complete`` below.
        try:
            from services.engines.subscription_pool import nudge_from_cli_error
            nudge_from_cli_error(b.session_id, str(payload.get("message") or ""))
        except Exception:
            logger.exception(
                "codex tail %s: overload nudge failed", b.session_id[:8])
        return
    if payload.get("type") == "task_complete":
        # Per-turn completion marker — the agent finished this turn, or its
        # error ended it (the typed ending the session folds, Claude's twin
        # is transcript_tailer's API-error row). The batch's last turn end
        # decides: a clean one after a failed one in the same batch clears it.
        from core.layers.codex.translator import task_complete_ending
        b.ending = task_complete_ending(payload)
        b.saw_task_complete = True
        b.last_signal = "end_turn"
        b.last_signal_at = line_time(obj)
        lam = payload.get("last_agent_message")
        if lam:
            b.last_agent_message = lam
        return
    if payload.get("type") == "turn_aborted":
        # ESC / dashboard Stop: the turn ended by interruption — no
        # task_complete follows. Close the turn WITHOUT the completion
        # signal (the user stopped it themselves; no finished ping).
        b.last_signal = "end_turn"
        b.last_signal_at = line_time(obj)
        return


def _rollout_tool_item(b: _RolloutBatch, obj: dict, payload: dict, ptype: str) -> None:
    """A tool ``response_item``: a call or its output paired through the
    buffer, a tool search and its answer, a web search's one row."""
    if ptype in ("function_call", "custom_tool_call"):
        rows = _on_rollout_tool_call(b.buf, b.task_store, b.chat_id,
                                     payload,
                                     b.open_questions)
        b.persisted += rows
        # A persisted row here is a tool card (update_plan snapshot /
        # id-less input-only) — EXCEPT the question row.
        if payload.get("name") != "request_user_input":
            b.tool_rows += rows
        if payload.get("name") == "request_user_input":
            # Turn-relevant: codex tool calls otherwise don't move the
            # signal, but the question fold below keys on "tool_use"
            # (Claude parity — its question tool_use sets the same).
            b.last_signal = "tool_use"
            b.last_signal_at = line_time(obj)
        return
    if ptype in ("function_call_output", "custom_tool_call_output"):
        b.open_questions.discard(payload.get("call_id") or "")
        rows = _on_rollout_tool_output(
            b.buf, b.task_store, b.chat_id, payload.get("call_id") or "",
            payload.get("output"), session_id=b.session_id)
        b.persisted += rows
        b.tool_rows += rows
        return
    if ptype == "tool_search_call":
        arguments = payload.get("arguments")
        args = arguments if isinstance(arguments, dict) else {}
        call_id = payload.get("call_id") or payload.get("id") or ""
        if call_id and b.buf.claim(call_id):
            from core.layers.codex import tool_names
            b.buf.pending[call_id] = {
                "type": wire.PERSISTED_TOOL, "name": tool_names.canonical(ptype), "tool_id": call_id,
                "summary": args.get("query", ""), "active": False,
                "tool_input": args,
            }
        return
    if ptype == "tool_search_output":
        rows = _on_rollout_tool_output(
            b.buf, b.task_store, b.chat_id, payload.get("call_id") or "",
            json.dumps(payload.get("tools") or []),
            session_id=b.session_id)
        b.persisted += rows
        b.tool_rows += rows
        return
    if ptype == "web_search_call":
        # Server-side tool — no output item pairs with it; the results ride
        # the model's context. One completed row at the call's position.
        wid = payload.get("call_id") or payload.get("id") or ""
        action = payload.get("action")
        query = (action.get("query") or "") if isinstance(action, dict) else ""
        if wid and not b.buf.claim(wid):
            return
        from core.layers.codex import tool_names
        rows = _persist_block(b.task_store, b.chat_id, {
            "type": wire.PERSISTED_TOOL, "name": tool_names.canonical(ptype), "tool_id": wid or tool_names.canonical(ptype),
            "summary": query, "active": False,
            "tool_input": {"query": query} if query else None,
        })
        b.persisted += rows
        b.tool_rows += rows
        return


def _rollout_reasoning(b: _RolloutBatch, payload: dict) -> None:
    """A ``reasoning`` item: its readable summary as one thinking row."""
    # Headless parity: the summary text is what streams as THINKING
    # (raw chains arrive encrypted — nothing readable to persist then).
    texts = [s.get("text", "") for s in payload.get("summary") or []
             if isinstance(s, dict)]
    texts += [c.get("text", "") for c in payload.get("content") or []
              if isinstance(c, dict)
              and c.get("type") in ("reasoning_text", "text")]
    content_text = "\n\n".join(t for t in texts if t and t.strip())
    if not content_text.strip():
        return
    rid = payload.get("id") or ""
    if rid and not b.buf.claim(rid):
        return
    b.persisted += _persist_block(b.task_store, b.chat_id, {
        "type": wire.THINKING, "content": content_text,
    })


def _rollout_message(b: _RolloutBatch, obj: dict, payload: dict) -> None:
    """A ``message`` item: the role filter, the seed and synthetic strips,
    the turn signal, the sent-prompt skip, the row."""
    role = payload.get("role")
    if role not in ("user", "assistant"):
        return  # developer (perms) + any other synthetic role
    text = _extract_text(payload.get("content"))
    if role == "user":
        # Only the real prompt belongs in chat_messages: the platform's start
        # block (a headless first message carries one where the start hook
        # did not answer) and any restored-history digest the reseed
        # prepended to the cold prompt go.
        text = strip_seed_prefix(without_start_context(text))
    if not text.strip():
        return
    if role == "user" and _is_synthetic_user(text):
        return  # AGENTS.md / environment-context injection

    # The batch's first user row that titles anything: a photo alone (the
    # attachments block) leaves the title to the next.
    if role == "user" and b.first_user_text is None and _title_from_prompt(text):
        b.first_user_text = text

    # Turn-relevant: the batch's latest turn state.
    b.prompted = b.prompted or role == "user"
    b.last_signal = "user" if role == "user" else "tool_use"
    b.last_signal_at = line_time(obj)

    # Claimed by the line's time, role and text (the twin of the Claude
    # tailer's line uuid): a machine sends a line again at a sign-in when its
    # ack was lost.
    stamp = obj.get("timestamp")
    if stamp and not b.buf.claim(
            f"msg:{stamp}:{role}:{hashlib.sha256(text.encode('utf-8', 'replace')).hexdigest()}"):
        return

    # A prompt whose row exists (the dashboard's own send, a prompt the
    # platform typed), matched by its typed key: skip the journaled copy,
    # keep the turn signal and the title (twin of the Claude tailer's
    # consume; see transcript_tool_events).
    if role == "user" and consume_sent_prompt(b.chat_id, text):
        return

    # A commentary message is the preamble before a step: a progress note,
    # the row the pump writes for it (the translator's ``_COMMENTARY``). The
    # rollout carries the phase the message completed with.
    note = role == "assistant" and payload.get("phase") == _COMMENTARY
    b.task_store.add_chat_message(
        b.chat_id, role, text,
        event_data=NOTE_ROW if note else "",
        # Attribution is a property of the HUMAN turn (twin of the Claude
        # tailer's author_sub stamp); assistant rows carry none.
        author_sub=(author_sub_for(b.session_id) if role == "user" else ""),
        sync_search=False,
    )
    b.persisted += 1
    b.message_rows += 1
    if role == "assistant":
        b.assistant_chars += len(text)


def _finish_rollout_batch(b: _RolloutBatch) -> dict:
    """The batch's end: the question fold, the search rebuild, the title
    backfill, the usage flush, the log line and the result."""
    # Question fold: a request_user_input still unanswered at batch end means
    # the TUI is blocked on the picker — close the turn (headless parity: the
    # pump's turn would end right after the question card) so the live dot
    # clears and the "needs your input" ping can fire. Never overrides a REAL
    # later signal: "user" (new prompt) and "end_turn" (turn_aborted from ESC
    # / real completion) win — those paths must not read as question-parked.
    question_pending = bool(b.open_questions) and b.last_signal in ("tool_use", None)
    if question_pending:
        b.last_signal = "end_turn"

    # The message rows skipped the per-row search rebuild: one per batch.
    if b.message_rows and b.chat_id:
        b.task_store.rebuild_chat_search(b.chat_id)

    title_set = _maybe_backfill_title(b.session_id, b.chat_id, b.first_user_text)

    usage_rows = 0
    if b.requests and b.chat_id:
        usage_rows = record_batch_usage(b.session_id, b.chat_id, b.requests, b.task_store)

    if b.persisted:
        logger.info(
            "interactive codex %s: persisted %d rollout message(s) to chat %s%s",
            b.session_id[:8], b.persisted, b.chat_id, " (titled)" if title_set else "",
        )
    return {
        "persisted": b.persisted,
        "title_set": title_set,
        # Interactive completion signal (consumed by interactive_session).
        # A turn that ended short is no completion: its ending acts instead.
        "turn_complete": b.saw_task_complete and b.ending is None,
        "last_message": b.last_agent_message,
        "last_signal": b.last_signal,
        "last_signal_at": b.last_signal_at,
        # Turn parked on an unanswered request_user_input (folded to end_turn
        # above) — interactive_session rewords the ping + gates injection.
        "question_pending": question_pending,
        # A compacted rollout item landed in this batch (see handler above).
        "compacted": b.compacted,
        # usage_records rows written for this batch (0 = no new usage events).
        "usage_rows": usage_rows,
        # Early-title counters (see the init comment above).
        "assistant_chars": b.assistant_chars,
        "tool_rows": b.tool_rows,
        # A person's line came in this batch, only when one did.
        **({"prompted": True} if b.prompted else {}),
        # The model a person picked inside the terminal, only when one was.
        **({"model_chosen": b.model_chosen} if b.model_chosen else {}),
        # A turn that ended short: its typed ending.
        **({"ending": b.ending.as_dict()} if b.ending is not None else {}),
    }


def _maybe_backfill_title(session_id: str, chat_id: str, first_user_text: str | None) -> bool:
    """Backfill the chat title from the first user prompt — interactive chats can't
    title at send-time (the prompt rides argv/PTY). Only when still untitled, so we
    never overwrite an existing title and it's idempotent across tails. The write
    is conditional itself (a rename landing between the read and the write wins);
    the read stays for the broadcast's owner and agent."""
    if not first_user_text or not chat_id:
        return False
    from storage import database as task_store
    try:
        rec = task_store.get_chat(chat_id)
        if rec and not (rec.get("title") or "").strip():
            new_title = _title_from_prompt(first_user_text)
            if not new_title or not task_store.set_chat_title_if_unset(chat_id, new_title):
                return False
            try:
                from services.notifications import notification_manager
                notification_manager.broadcast_chat_title(
                    rec.get("user_sub", ""), chat_id, new_title,
                    agent=rec.get("agent") or "",
                )
            except Exception:  # noqa: BLE001  # the title fan-out must not fail a title already saved
                pass
            return True
    except Exception:
        logger.exception("codex tail title backfill failed for %s", session_id[:8])
    return False
