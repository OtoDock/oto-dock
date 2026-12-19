"""Persist an interactive CLI session's transcript JSONL into chat_messages.

Interactive sessions don't flow through the pump, so nothing writes their turns
to the DB. The terminal's own tails (the output debounce, the reaper's sweep,
the close) find the Claude transcript JSONL in the session's engine folder and
append new **user/assistant text, thinking and tool events** to
``chat_messages`` for dashboard visibility; the ``Stop`` hook's
``transcript_path`` is never opened. (Resume itself uses the CLI's own
``--resume`` off the same JSONL, so it does not depend on this.)

An assistant text written right before a tool call (its message stopped on
``tool_use``) and a narration block (``_is_narration``) persist as progress
notes: the assistant row with the pump's ``event_data`` (``NOTE_ROW``), so a
terminal chat's history draws them as a standard chat's does.

Tool events persist as the SAME ``role="event"`` rows the headless pump writes
(``stream_pump._save_turn_blocks``) so the dashboard's existing cards re-render
an interactive chat with no frontend changes: ``tool_use``/``tool_result``
pairs → one ``tool`` block (input summary via the CLI layer's
``_extract_tool_summary``; result truncated + summarized per the PostToolUse
hook's policy — see ``transcript_tool_events``), ``thinking`` blocks →
``thinking`` rows, ``Task``/``Agent`` spawns → ``task_spawn`` rows (fg result
attached), ``EnterPlanMode``/``ExitPlanMode`` → ``plan_mode`` rows,
``AskUserQuestion`` → ``question`` rows (and, while unanswered, a turn-close
fold — see ``_process_lines``), and the delegation MCP's ``delegate``
is skipped (the delegation endpoint persists its own ``delegate_spawn`` row).
A ``tool_use`` and its ``tool_result`` ride separate transcript lines — often
separate tail batches — so blocks wait in a per-session ``ToolEventBuffer`` and
persist when the result lands (transcript order is preserved: a result always
precedes the turn's next assistant message). A pending block whose result never
arrives (abort/kill) is dropped, matching the pump. Slash-command noise is
filtered: ``isMeta`` lines, ``<command-name>``/``<local-command-stdout>``
wrapper messages and raw ``## Context Usage`` reports never persist as user
text (the dashboard's ``transcriptCleanup.ts`` hides pre-existing rows).

It also feeds the per-session ``SubagentRegistry`` straight from the transcript —
a ``Task``/``Agent`` ``tool_use`` → ``register_spawn``; the matching
``tool_result`` → ``mark_done`` — because interactive emits no stream-json
``task_started``. Interactive never runs the headless turn loop, so
``reset_subagent_registry`` is never called under it; the registry simply
accumulates from the transcript.

The tailer is also the ONLY writer of ``usage_records`` for interactive
sessions (the pump records headless turns; interactive has no pump): every
assistant transcript line carries ``message.usage`` + ``message.model``, so
each fold batch keeps every newly reported API message as one model call and
writes one usage row per model via ``transcript_tool_events.record_batch_usage``
(each call priced on its own) — attributed to
the serving subscription (``source_key``) so the pool's least-consumed routing
finally sees interactive burn. Dedupe rule: one API message = one line PER
CONTENT BLOCK, same ``message.id``, identical usage repeated on each — so
usage is claimed once per message id.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import posixpath
import re
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from core.session.history_seed import strip_seed_prefix
from core.session.session_state import SubagentRegistry, get_subagent_registry
from core.session.transcript_tool_events import (
    NOTE_ROW,
    TailLocks,
    ToolEventBuffer,
    attach_result,
    consume_sent_prompt,
    extract_result_text,
    persist_event,
    record_batch_usage,
    truncate_result,
)
from storage.chat.chat_titles import (
    COMMAND_TAG_START_RE,
    COMMAND_TAGS,
    remove_tag_blocks,
    title_from_prompt,
    without_start_context,
)
from ws import wire_events as wire

if TYPE_CHECKING:
    from config import RequestTokens

logger = logging.getLogger("otodock.transcript_tailer")


# The batch's ``last_signal`` words that leave a turn open (both engines'
# tailers report the same): a prompt opened one, or a tool call is under way.
SIGNAL_PROMPT = "user"
SIGNAL_TOOL_USE = "tool_use"
# The API's stop reason of a message that ended on a tool call.
_STOP_ON_TOOL = "tool_use"


def line_time(obj: dict) -> float | None:
    """A transcript line's own time (its ISO ``timestamp``, the clock of the
    host the CLI runs on), or None for a line without one."""
    raw = obj.get("timestamp")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def leaves_turn_open(last_signal: str | None) -> bool:
    """Whether a batch's ``last_signal`` leaves a turn open."""
    return last_signal in (SIGNAL_PROMPT, SIGNAL_TOOL_USE)

# session_id → number of transcript lines already processed. The Claude JSONL
# grows by appends within a session — except the file-history-snapshot line
# the CLI inserts BEFORE a prompt it already appended, which a cursor that
# consumed the prompt in between re-reads (the satellite's byte offset polls
# every 0.8 s and hits it); the per-line uuid claims below absorb that, so a
# line offset stays a sufficient, cheap cursor.
_offsets: dict[str, int] = {}
# session_id → wall-clock at attach (set by seek_past_existing). The replay
# guard for RESUME REWARMS: `claude --resume <old> --session-id <new>` writes a
# NEW transcript file that REPLAYS the prior conversation as copied lines — the
# attach-time seek ran before that file existed (cursor 0), so without this the
# first tail re-persisted the whole history as duplicates (text, tool rows, and
# usage: a phantom multi-dollar usage row per re-warm). Copied lines keep their
# ORIGINAL timestamps, so any line stamped before the attach is a replay.
# Local-path only: satellite-forwarded lines (tail_lines) ride the satellite's
# own seek and a remote clock this bound must not judge.
_attach_ts: dict[str, float] = {}
# Allowance for CLI-vs-proxy stamp jitter (same machine; a copied line is
# stamped in the PREVIOUS session, strictly before this attach).
_ATTACH_TS_SKEW_S = 1.0
# session_id → tool_use/tool_result pairing + dedupe state (see ToolEventBuffer).
# In-memory like the cursor: the local path always seeks before it tails, and the
# satellite path owns once-only delivery, so neither re-reads persisted lines.
_tool_events: dict[str, ToolEventBuffer] = {}
# session_id → how far a person's ``/model`` has come: ``_PICKED`` from its
# command record, ``_TURNED`` from the next prompt on. The first answer of that
# turn names the model picked (the batch's ``model_chosen``). An answer before
# the next prompt is a request still in flight, and Claude Code's own fallback
# (Fable to Opus on a refusal) writes no command record, so neither is a pick.
_model_picks: dict[str, str] = {}
_PICKED, _TURNED = "picked", "turned"
_MODEL_COMMAND = "<command-name>/model</command-name>"
_SYNTHETIC_MODEL = "<synthetic>"
# Serializes cursor+read+persist per session — overlapping tail triggers (debounce
# / sweep / close / the queue's fresh tail) run in separate threads and would otherwise both
# read the cursor before either advances it, persisting the same slice twice.
_tail_locks = TailLocks()


def forget(session_id: str) -> None:
    """Drop the cursor + pairing state (called on interactive-session close).
    Still-pending tool blocks are dropped with it — an aborted/killed call has
    no result and the pump doesn't persist those headless either."""
    _offsets.pop(session_id, None)
    _tool_events.pop(session_id, None)
    _attach_ts.pop(session_id, None)
    _model_picks.pop(session_id, None)
    _tail_locks.forget(session_id)


def seek_past_existing(session_id: str, chat_id: str = "") -> int:
    """Initialize the tail cursor at the transcript's CURRENT end.

    Called at interactive ATTACH, before the CLI starts. Resuming an existing
    chat interactively reuses the same on-disk transcript the headless turns
    already wrote (their user lines even carry the injected ``[Current time:]``
    header), and a re-toggle reuses the previous stint's file — so everything
    in the file at attach time is already persisted (by the pump or by earlier
    tails). Without this seek the first tail reads from line 0 and re-inserts
    the whole prior conversation into ``chat_messages`` as duplicates. Mirrors
    the satellite forwarder, which seeks past pre-existing history on its side.
    ``chat_id`` is unused — signature parity with ``codex_rollout_tailer`` so
    ``interactive_session`` can call either tailer flavor-agnostically.
    """
    path = resolve_transcript_path(session_id)
    n = 0
    if path:
        try:
            opened = _open_transcript(path)
            if opened is not None:
                with os.fdopen(opened[0], "rb") as fh:
                    n = sum(1 for _ in _records(fh))
        except Exception:
            logger.exception("seek_past_existing failed for %s", session_id[:8])
            n = 0
    _offsets[session_id] = n
    _tool_events[session_id] = ToolEventBuffer()
    # Arm the resume-replay guard (see _attach_ts): lines stamped before this
    # moment are copies of an earlier session's history, not new turn content.
    _attach_ts[session_id] = time.time()
    if n:
        logger.info(
            "interactive %s: transcript seek past %d pre-existing line(s)",
            session_id[:8], n,
        )
    return n


# How many entries the ``projects`` folder may list before a search raises.
_PROJECTS_MAX_ENTRIES = 10_000


def transcript_files(claude_dir: str, session_id: str, agent: str = "") -> list[str]:
    """Every ``<claude_dir>/projects/<project>/<session_id>.jsonl``: the
    CLI names the project folder after the working folder it sees, so each
    one is looked in. Only a regular file in a real folder, reached beneath
    the agent's real folder (``core.agent_folder``) with no link at any part
    below it, is answered; the path is ``claude_dir`` as given, joined. An
    engine folder in no agent's folder, a link at ``projects`` or above it
    up to the agent's folder, and a missing folder answer
    ``[]``; a ``projects`` folder past ``_PROJECTS_MAX_ENTRIES`` entries
    and any other failure to read the folder raise, so a caller can tell
    "none" from "could not tell". Blocking: off the event loop."""
    from core.agent_folder import beneath_agent
    from services.infra import safe_fs
    if not claude_dir or not session_id:
        return []
    try:
        root, rel = beneath_agent(claude_dir, agent)
    except (safe_fs.SafeFsError, ValueError):
        return []
    name = f"{session_id}.jsonl"
    found: list[str] = []
    try:
        for step in safe_fs.walk_beneath(root, posixpath.join(rel, "projects"),
                                         max_entries=_PROJECTS_MAX_ENTRIES):
            for project in step.dirs:
                try:
                    st = safe_fs.lstat_beneath(step.dirfd, f"{project}/{name}")
                except (FileNotFoundError, NotADirectoryError, safe_fs.SafeFsError):
                    continue
                if stat.S_ISREG(st.st_mode):
                    found.append(os.path.join(claude_dir, "projects", project, name))
            break
    except safe_fs.TooManyEntries:
        raise
    except (FileNotFoundError, NotADirectoryError, safe_fs.SafeFsError):
        return []
    return found


def find_transcript(claude_dir: str, session_id: str, agent: str = "") -> str | None:
    """The first of :func:`transcript_files`, or None."""
    files = transcript_files(claude_dir, session_id, agent)
    return files[0] if files else None


def resolve_transcript_path(session_id: str) -> str | None:
    """Find the Claude session JSONL on disk WITHOUT the Stop hook, in the
    session's host ``.claude`` (:func:`find_transcript`). This is the robust
    path — the native TUI does not reliably fire the ``Stop`` hook, so we
    discover + tail the transcript ourselves on close + periodically rather
    than depend on it."""
    from core.session.session_state import get_session_claude_dir
    claude_dir = get_session_claude_dir(session_id)
    if not claude_dir:
        return None
    try:
        return find_transcript(claude_dir, session_id)
    except OSError:
        logger.warning("transcript of %s: its engine folder could not be read",
                       session_id[:8], exc_info=True)
        return None


# One transcript record is one JSON line the CLI writes. A longer one is read
# past and never held, so a tail holds one record at a time while it reads.
_RECORD_MAX_BYTES = 64 * 1024 * 1024
_SKIP_CHUNK = 1024 * 1024


def _open_transcript(path: str, agent: str = "") -> tuple[int, os.stat_result] | None:
    """``(fd, stat)`` of the transcript at ``path``: a regular file reached
    beneath the agent's real folder (``core.agent_folder``) with no link at
    any part below it, a pipe or a device refused at once, never waited on.
    None when it is missing, in no agent's folder or refused; any other
    failure raises. The caller closes the descriptor."""
    from core.agent_folder import beneath_agent
    from services.infra import safe_fs
    if not path:
        return None
    try:
        return safe_fs.open_regular_for_read(*beneath_agent(path, agent))
    except FileNotFoundError:
        return None
    except safe_fs.SafeFsError as exc:
        logger.warning("transcript %s not read: %s", path, type(exc).__name__)
        return None


def _records(fh):
    """Each newline-ended record of a binary file, in order: its bytes, or
    None for one longer than ``_RECORD_MAX_BYTES`` (read past, never held).
    A last record with no newline yet is the CLI's write in progress: it is
    not yielded, so the next tail reads it whole."""
    cap = _RECORD_MAX_BYTES
    while True:
        rec = fh.readline(cap + 1)
        if rec.endswith(b"\n"):
            yield rec
            continue
        if len(rec) <= cap:
            return
        while True:
            more = fh.readline(_SKIP_CHUNK)
            if not more:
                return
            if more.endswith(b"\n"):
                break
        yield None


def resolve_and_tail(session_id: str, chat_id: str) -> dict:
    """Discover the transcript path (no Stop-hook dependency) and tail it.

    Called on interactive-session close (so a killed/reaped/toggled-off chat
    persists its conversation to ``chat_messages``) and periodically by the idle
    reaper sweep (so a proxy crash can't lose the turns)."""
    path = resolve_transcript_path(session_id)
    if not path:
        return {"persisted": 0, "reason": "no_transcript"}
    return tail_transcript(session_id, chat_id, path)


def _title_from_prompt(text: str) -> str:
    """The default title of an interactive chat from its first user row:
    the chat can't title at send time (the prompt rides the PTY, not the
    pump's ``_persist_first_prompt``), so the tailer backfills it from the
    transcript on the first read. "" when the row holds nothing a person
    wrote, so the chat stays untitled for the next real prompt (callers skip
    the empty title)."""
    return title_from_prompt(text)


def _extract_text(content) -> str:
    """Concatenate the text of a message's content (str or block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


# A narration block (the server's summary of the prose the model wrote
# between tool calls, sent as a thinking block) is tagged inside its
# signature: base64 of a protobuf whose field 2 holds a field 1 holding the
# block kind as field 8. Claude Code reads it this very way to fill the
# stream's ``narration_block_indexes`` (its ``atob``, a walk that answers no
# on a message that does not parse whole, the last occurrence of a field
# winning), so the transcript says what the stream said. Real signatures run
# about 1,000 to 1,400 characters; the cap bounds the walk under the lock.
_SIGNATURE_MAX_CHARS = 16 * 1024
_SIGNATURE_KIND_PATH = (2, 1, 8)
_NARRATION_KIND = b"narration"
_ATOB_SPACE_RE = re.compile(r"[\t\n\f\r ]")
_ATOB_ALPHABET_RE = re.compile(r"[A-Za-z0-9+/]*")


def _atob(text: str) -> bytes | None:
    """``atob`` (the forgiving base64 decode), or None where it throws."""
    s = _ATOB_SPACE_RE.sub("", text)
    if len(s) % 4 == 0:
        s = s[:-2] if s.endswith("==") else s[:-1] if s.endswith("=") else s
    if len(s) % 4 == 1 or not _ATOB_ALPHABET_RE.fullmatch(s):
        return None
    try:
        return base64.b64decode(s + "=" * (-len(s) % 4), validate=True)
    except ValueError:
        return None


def _varint(buf: memoryview, i: int) -> tuple[int, int] | None:
    """A protobuf varint at ``i`` (ten bytes at most): (value, next index)."""
    value = 0
    for n in range(10):
        if i >= len(buf):
            return None
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << (7 * n)
        if not byte & 0x80:
            return value, i
    return None


def _proto_field(buf: memoryview, number: int) -> memoryview | None:
    """The last length-delimited value of field ``number`` in one protobuf
    message, or None when the message does not parse whole."""
    found = None
    i = 0
    while i < len(buf):
        key = _varint(buf, i)
        if key is None:
            return None
        tag, i = key
        wire_type = tag & 7
        if wire_type == 0:
            value = _varint(buf, i)
            if value is None:
                return None
            i = value[1]
        elif wire_type == 2:
            length = _varint(buf, i)
            if length is None or length[0] > len(buf) - length[1]:
                return None
            size, i = length
            if tag >> 3 == number:
                found = buf[i:i + size]
            i += size
        elif wire_type in (1, 5):
            i += 8 if wire_type == 1 else 4
            if i > len(buf):
                return None
        else:
            return None
    return found


def _is_narration(block: dict) -> bool:
    """A thinking block whose signature names it a narration block."""
    sig = block.get("signature")
    if not isinstance(sig, str) or not sig or len(sig) > _SIGNATURE_MAX_CHARS:
        return False
    raw = _atob(sig)
    if raw is None:
        return False
    part: memoryview | None = memoryview(raw)
    for number in _SIGNATURE_KIND_PATH:
        part = _proto_field(part, number) if part is not None else None
    return part is not None and part.tobytes() == _NARRATION_KIND


def _tool_result_blocks(content) -> list[dict]:
    """The tool_result blocks of a user message's content (empty for prompts)."""
    if not isinstance(content, list):
        return []
    return [
        b for b in content
        if isinstance(b, dict) and b.get("type") == "tool_result"
    ]


def _strip_command_noise(text: str) -> str | None:
    """Filter slash-command noise from a user message before it persists.

    Claude Code writes local command invocations and their output into the
    transcript as user messages wrapped in ``chat_titles.COMMAND_TAGS``, and
    ``/context`` reports as a raw ``## Context Usage`` markdown dump. Twin of
    the dashboard's transcriptCleanup.ts matcher (which hides pre-existing rows
    render-side): recognized only when the message STARTS with a wrapper tag
    or is a structural context report — pasted markdown mid-message never
    matches. The blocks go through the linear ``remove_tag_blocks``: every
    terminal user row passes here.

    Returns the text to persist, or ``None`` when nothing user-authored
    remains (pure command record / context report) and the row is skipped."""
    trimmed = (text or "").strip()
    if COMMAND_TAG_START_RE.match(trimmed):
        remainder = remove_tag_blocks(trimmed, COMMAND_TAGS).strip()
        return remainder or None
    if trimmed.startswith("## Context Usage") and "**Tokens:**" in trimmed:
        return None
    return text


# Harness-injected user-role lines: background bash / subagent completions
# arrive in the transcript as user messages wrapping a <task-notification>
# block. Real typed prompts carry origin.kind == "human"; plain lines from
# some entrypoints carry no origin at all — hence a DENY-list on kind (an
# allow-list would drop legit origin-less prompts).
_SYNTHETIC_ORIGIN_KINDS = frozenset({"task-notification"})


def _is_harness_injected_user_line(obj: dict, text: str) -> bool:
    """True for a user row the harness injected (never typed by the user).

    Primary discriminator: the top-level ``origin.kind`` stamp. The content
    match is defense in depth for entrypoints that omit ``origin`` — the
    message must START with the tag AND carry the closing tag, so a user
    pasting a fragment to discuss it is never dropped (a full verbatim paste
    as the entire message is the accepted rare cost, same trade-off as the
    command-noise filter)."""
    origin = obj.get("origin")
    if isinstance(origin, dict) and origin.get("kind") in _SYNTHETIC_ORIGIN_KINDS:
        return True
    stripped = (text or "").lstrip()
    return (
        stripped.startswith("<task-notification>")
        and "</task-notification>" in stripped
    )


def author_sub_for(session_id: str) -> str:
    """The user to credit for a user row this tailer persists.

    Interactive (PTY) turns are typed straight into the CLI, so they never pass
    the ``-p`` send path that stamps ``chat_messages.author_sub``. On a
    Shared-only agent the chat row is owned by the synthetic ``agent::<slug>``,
    so without this every interactive prompt lands unattributed. The session's
    controller IS the author: input from anyone else is refused
    (``InteractiveSession.may_drive``), and a take-over replaces the session, so
    the owner can never drift from who actually typed.

    Returns "" for headless sessions (not in the interactive registry) — their
    rows are already stamped at send time.
    """
    from core.session import interactive_session  # lazy: it imports the tailers
    sess = interactive_session.get(session_id)
    return sess.user_sub if sess is not None else ""


def _on_tool_use(buf: ToolEventBuffer, reg, task_store, chat_id: str,
                 block: dict, open_questions: set[str]) -> int:
    """Dispatch one assistant ``tool_use`` block; returns rows persisted now.

    Mirrors the pump's block mapping (``_skips_tool_persist`` + dedicated
    events): Task/Agent → pending ``task_spawn``; plan-mode + question tools →
    immediate rows (their results are never attached headless); the delegation
    MCP is skipped (the delegation endpoint writes its own ``delegate_spawn``
    row); everything else → a pending ``tool`` block awaiting its result.

    ``AskUserQuestion`` and ``ExitPlanMode`` additionally register in
    ``open_questions`` (batch state): the TUI blocks the turn on their
    dialogs (the question cards; the plan approval), so an id still
    unanswered at batch end folds the batch to a turn CLOSE (see
    ``_process_lines``). The CLI journals the dialog's ``tool_use`` line
    while the native dialog is open in most runs and only with the answer in
    others (2.1.263) — the live state is parked from the permission hook
    either way (``InteractiveSession.park_on_native_dialog``); the
    ``tool_result`` on answer / approve / reject unparks."""
    name = block.get("name", "")
    tuid = block.get("id", "")
    block_input = block.get("input")
    tool_input = block_input if isinstance(block_input, dict) else {}

    if name == "mcp__delegation-mcp__delegate":
        if tuid:
            buf.claim(tuid)
        return 0

    if name in ("Task", "Agent"):
        # Subagent spawn — gate turn-end on its completion (the tool_result,
        # seen on a later batch, marks done) + persist the pump-shaped
        # task_spawn row once that result lands (fg report attached there).
        if not tuid:
            return 0
        reg.register_spawn(tuid, tuid)
        buf.open(tuid, {
            "type": wire.TASK_SPAWN,
            "description": tool_input.get("description", "?"),
            "subagent_type": tool_input.get("subagent_type", ""),
            "run_in_background": bool(tool_input.get("run_in_background", False)),
            "tool_use_id": tuid,
            "tool_input": tool_input,
        })
        return 0

    if tuid and not buf.claim(tuid):
        return 0  # duplicate id (overlapping tails) — already handled

    if name in ("EnterPlanMode", "ExitPlanMode"):
        evt: dict = {"type": wire.PLAN_MODE,
                     "action": "enter" if name == "EnterPlanMode" else "exit"}
        if name == "ExitPlanMode":
            evt["tool_input"] = tool_input
            # The plan approval parks the TUI exactly like a question:
            # the turn stays open on the dialog until the human answers.
            if tuid:
                open_questions.add(tuid)
        persist_event(task_store, chat_id, evt)
        return 1

    if name == "AskUserQuestion":
        if tuid:
            open_questions.add(tuid)
        persist_event(task_store, chat_id, {
            "type": wire.QUESTION, "tool_name": name, "tool_input": tool_input,
        })
        return 1

    from core.layers.cli.helpers import _extract_tool_summary
    tool_block = {
        "type": wire.PERSISTED_TOOL, "name": name, "tool_id": tuid or name,
        "summary": _extract_tool_summary(name, tool_input),
        "active": False, "tool_input": tool_input,
    }
    if not tuid:
        # No id to pair the result with — persist input-only rather than lose it.
        persist_event(task_store, chat_id, tool_block)
        return 1
    buf.pending[tuid] = tool_block
    return 0


def holds_a_prompt(path: str, agent: str = "") -> bool:
    """Whether the transcript at ``path`` holds a user record (a session
    that can resume), read record by record beneath the agent's real folder
    and stopping at the first. False when it is missing, in no agent's folder
    or refused (a link, a pipe); a disk fault raises. Blocking: off the
    event loop."""
    opened = _open_transcript(path, agent)
    if opened is None:
        return False
    with os.fdopen(opened[0], "rb") as fh:
        for rec in _records(fh):
            if rec is not None and (b'"type":"user"' in rec or b'"type": "user"' in rec):
                return True
    return False


def tail_transcript(session_id: str, chat_id: str, transcript_path: str) -> dict:
    """Process transcript lines added since the last tail (LOCAL file path).

    Opens the transcript beneath the agent's real folder (:func:`_open_transcript`),
    reads its records from the per-session record cursor and hands the new
    ones to :func:`_process_lines`. Idempotent across calls via the cursor.
    """
    try:
        opened = _open_transcript(transcript_path)
    except OSError:
        logger.exception("tail_transcript read failed for session %s", session_id[:8])
        return {"persisted": 0, "reason": "read_error"}
    if opened is None:
        return {"persisted": 0, "reason": "no_file"}

    with os.fdopen(opened[0], "rb") as fh, _tail_locks.acquire(session_id):
        start = _offsets.get(session_id, 0)
        processed = start
        new_lines: list[str] = []
        over = 0
        try:
            for idx, rec in enumerate(_records(fh)):
                if idx < start:
                    continue
                processed = idx + 1
                if rec is None:
                    over += 1
                    continue
                new_lines.append(rec.decode("utf-8", errors="replace"))
        except Exception:
            logger.exception("tail_transcript read failed for session %s", session_id[:8])
            return {"persisted": 0, "reason": "read_error"}
        if over:
            logger.warning("transcript of %s: %d record(s) over %d bytes not read",
                           session_id[:8], over, _RECORD_MAX_BYTES)

        _offsets[session_id] = processed
        result = _process_lines(session_id, chat_id, new_lines,
                                min_line_ts=_attach_ts.get(session_id))
    result["from_line"] = start
    result["to_line"] = processed
    return result


def tail_lines(session_id: str, chat_id: str, lines: list[str]) -> dict:
    """Persist transcript lines FORWARDED from a remote satellite.

    Same parse/persist as the local file tailer, but the JSONL lines arrive over
    the WS (``transcript_lines`` frame) instead of a local file the proxy can
    read. The SATELLITE owns the once-only guarantee (it forwards each line once,
    tracked by a byte offset, and seeks past pre-existing history on ``--resume``),
    so there is no proxy-side line cursor here — :func:`_process_lines` persists
    every text block it is handed."""
    if not chat_id or not lines:
        return {"persisted": 0, "reason": "empty"}
    return _process_lines(session_id, chat_id, lines)


@dataclass
class _LineBatch:
    """One batch of transcript lines: what the parse loop reads and the
    counters it fills, handed to the per-line-kind functions and to the
    batch's end. The context first (the session, the chat, the registry
    the spawns drive, the buffer the pairing waits in, the store)."""
    session_id: str
    chat_id: str
    reg: SubagentRegistry
    buf: ToolEventBuffer
    task_store: Any
    persisted: int = 0
    message_rows: int = 0
    # Early-title counters (interactive_session accumulates them across
    # batches and fires the LLM title upgrade mid-turn at char/tool
    # thresholds — the interactive twin of the pump's early triggers).
    # Incremented ONLY at actual persist sites, after every resume/replay/
    # dedup guard, so pre-existing history never counts.
    assistant_chars: int = 0
    tool_rows: int = 0  # persisted "tool"/"task_spawn" event rows (result-paired)
    first_user_text: str | None = None  # the first row that titles: the chat-title backfill (below)
    # Turn-end signal for the interactive completion watcher: an assistant
    # message with stop_reason=="end_turn" is the turn
    # boundary (vs "tool_use" = more tools coming). Track the LAST assistant
    # message seen this batch; interactive_session gates the actual completion on
    # bg-registry-empty + min-turn-time + fire-once, so this is just the signal.
    last_stop_reason: str | None = None
    last_assistant_text: str = ""
    # The LAST turn-relevant record in the batch — a batch can straddle a turn
    # boundary (e.g. [assistant end_turn, user new-prompt] within one debounce
    # window), where ``turn_complete`` alone would read "idle" while a new turn
    # is actually opening. Consumers deriving turn-open state must use THIS,
    # not ``turn_complete``. Values: "user" (a prompt opened a turn),
    # "tool_use" (mid-turn), "end_turn" (turn closed), None (nothing
    # turn-relevant in the batch — tool_result-only lines don't count).
    last_signal: str | None = None
    # A line a person typed came in this batch (a prompt, a slash command). A
    # turn the engine starts by itself (a notification it answers) has none.
    prompted: bool = False
    # The model a person picked in this batch (``_model_picks``), or "".
    model_chosen: str = ""
    # The typed ending of an API-error row (a limit, an error), and whether
    # the engine opened its own limit menu on it (``_api_error_line``).
    ending: Any = None
    limit_menu: bool = False
    # The journal time of the line that set ``last_signal`` (the CLI host's
    # clock): a terminal parked on a dialog ignores a reopen from before it.
    last_signal_at: float | None = None
    # AskUserQuestion / ExitPlanMode ids asked this batch and not yet
    # answered. The harness BLOCKS the turn on the dialog (no further
    # assistant lines until the tool_result), so an id still open at batch
    # end means the CLI is parked on the question cards or the plan
    # approval — the batch folds to a turn close below, the interactive twin
    # of headless's turn ending after the question / plan-review card.
    open_questions: set[str] = field(default_factory=set)
    # compact_boundary seen this batch (see the system-line handler below).
    # compact_trigger carries compactMetadata.trigger ("manual" | "auto") so
    # interactive_session can close a stale-open turn on a MANUAL /compact —
    # manual compaction only completes with the CLI idle at the prompt.
    compacted: bool = False
    compact_trigger: str = ""
    # The API messages newly reported this batch, one model call each, keyed
    # by model (a session can switch models mid-life via /model). Flushed once
    # at batch end: transcript_tool_events.record_batch_usage prices each.
    usage_by_model: dict[str, list[RequestTokens]] = field(default_factory=dict)
    # The answers of priced tool calls this batch paired, for the fee each may
    # owe: counted on the event loop (``InteractiveTurnMixin._count_paid_calls``).
    paid_answers: list[dict] = field(default_factory=list)


def _process_lines(session_id: str, chat_id: str, lines, *,
                   min_line_ts: float | None = None) -> dict:
    """Parse transcript JSONL lines → persist user/assistant text to
    ``chat_messages``, drive the SubagentRegistry from Task spawns/results,
    backfill the chat title, and report the turn-end signal.

    Shared by :func:`tail_transcript` (local file, cursor-sliced) and
    :func:`tail_lines` (remote forwarded). Persists EVERY text block in ``lines``
    — once-only is the caller's responsibility (the file line-cursor or the
    satellite's byte offset) — EXCEPT lines stamped before ``min_line_ts``
    (the attach time): a resume re-warm's new transcript REPLAYS the prior
    conversation as copied lines carrying their original timestamps, and the
    attach-time seek can't skip a file that didn't exist yet (see
    ``_attach_ts``). Only the local file path passes the bound; the satellite
    path passes ``None`` (its own seek owns replay exclusion, and a remote
    clock must not be judged against proxy wall-time)."""
    from storage import database as task_store  # late import: DB hub
    reg = get_subagent_registry(session_id)
    buf = _tool_events.setdefault(session_id, ToolEventBuffer())

    b = _LineBatch(session_id=session_id, chat_id=chat_id, reg=reg, buf=buf,
                   task_store=task_store)
    for raw in lines:
        raw = (raw or "").strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue

        kind = obj.get("type")
        if obj.get("isSidechain"):
            # Subagent-internal lines. Current CLIs write them into separate
            # subagents/*.jsonl files this tailer never opens; the guard keeps
            # a format regression from bleeding subagent turns into the chat.
            continue
        if obj.get("isCompactSummary") or obj.get("isVisibleInTranscriptOnly"):
            # The post-compaction reseed ("This session is being continued…"):
            # a SYNTHETIC user line the CLI writes after compacting. Persisting
            # it dumped the whole summary into chat history as a fake prompt
            # AND folded last_signal="user" — a phantom turn nothing closes
            # (the "still working forever after /compact" symptom).
            continue
        if kind == "system" and obj.get("subtype") == "compact_boundary":
            _compact_boundary_line(b, obj)
            continue
        if min_line_ts is not None:
            # Resume-replay guard (see docstring): a line stamped before the
            # attach is a COPY of an earlier session's history — already
            # persisted (and usage-recorded) when it originally happened.
            # Lines without a timestamp (mode/meta records) pass through; real
            # turn-content lines always carry one.
            line_ts = line_time(obj)
            if line_ts is not None and line_ts < min_line_ts - _ATTACH_TS_SKEW_S:
                continue
        msg = obj.get("message") or {}
        content = msg.get("content")

        if kind == "user":
            _user_line(b, obj, content)
        elif kind == "assistant" and isinstance(content, list):
            _assistant_line(b, obj, msg, content)
        if obj.get("isApiErrorMessage"):
            _api_error_line(b, obj, content)
    return _finish_batch(b)


def _api_error_line(b: _LineBatch, obj: dict, content) -> None:
    """A CLI-synthesized API-error row (its own marker, never model prose,
    which routinely discusses rate limits; after the replay guard, so a
    re-attach replay of an old error acts on nothing): the engine's turn ended
    on it, so the row's signal is the turn's end, never a ``tool_use`` (its
    ``stop_sequence``), and the batch carries its typed ending
    (``translator.api_error_ending``), which the session folds. An error that
    is no limit keeps the overload's brief nudge here. The row still persists
    as assistant text above: the person sees the engine's words."""
    from core.events import turn_ending
    from core.layers.cli.translator import api_error_ending, limit_menu_opens
    b.ending = api_error_ending(obj)
    b.limit_menu = b.ending.reason == turn_ending.LIMIT and limit_menu_opens(obj)
    b.last_signal = "end_turn"
    b.last_signal_at = line_time(obj)
    if b.ending.reason != turn_ending.LIMIT:
        try:
            from services.engines.subscription_pool import nudge_from_cli_error
            nudge_from_cli_error(b.session_id, _extract_text(content))
        except Exception:
            logger.exception("tailer overload nudge failed for %s", b.session_id[:8])


def _compact_boundary_line(b: _LineBatch, obj: dict) -> None:
    """A ``compact_boundary`` system line (before the replay guard: an old
    boundary a re-warm copies is persisted as it always was)."""
    # Compaction finished. Surface it in the rich history and flag the
    # batch so interactive_session can run turn-end effects when the
    # session is idle (manual /compact) — an auto-compact mid-turn
    # keeps its open turn and the real end_turn closes it normally.
    meta = obj.get("compactMetadata") or {}
    trigger = meta.get("trigger") or ""
    pre = meta.get("preTokens")
    post = meta.get("postTokens")
    detail = ""
    if isinstance(pre, int) and isinstance(post, int) and pre > post:
        detail = f" ({pre - post:,} tokens freed)"
    # Same subtype the live headless compact path appends — SystemEvent
    # renders the amber "Context compressed" separator for both.
    persist_event(b.task_store, b.chat_id, {
        "type": wire.SYSTEM,
        "subtype": wire.SUBTYPE_CONTEXT_COMPRESSED,
        "message": f"Conversation compacted{detail}",
        "trigger": trigger,
    })
    b.persisted += 1
    b.compacted = True
    b.compact_trigger = trigger


def _user_tool_results(b: _LineBatch, results: list[dict], at: float | None) -> None:
    """A user line's tool results: the registry marked, each result paired
    with its pending block and persisted at the result's position. The
    answer to the dialog that parked the turn (a question, a plan approval)
    reopens it at the line's time ``at``; no other result moves the turn."""
    answered = False
    for rb in results:
        tuid = rb.get("tool_use_id", "")
        if not tuid:
            continue
        if tuid in b.open_questions or tuid in b.buf.dialogs:
            # An error answer is Esc on the dialog: the interrupt marker
            # that follows it ends the turn.
            answered = answered or not rb.get("is_error")
        b.open_questions.discard(tuid)  # question answered in-batch
        b.buf.dialogs.discard(tuid)
        b.reg.mark_done(tuid, buffer=False)
        blk = b.buf.close(tuid)
        if blk is None:
            continue  # pre-buffer call or deliberately skipped
        text = extract_result_text(rb.get("content"))
        if blk["type"] == "task_spawn":
            # A denied spawn (permission-rejected — the result is
            # the error) never started; headless persists no row
            # for it (task_started never fires), so neither do we.
            if rb.get("is_error"):
                continue
            # fg subagent report — bg results are just the
            # "launched" ack, which the pump skips too.
            if not blk.get("run_in_background") and text:
                blk["tool_result"] = truncate_result(text)
        else:
            attach_result(blk, text,
                          is_error=bool(rb.get("is_error")))
            # The Claude terminal's ONE post_tool source is this
            # tailer (the forwarder stands down under
            # OTO_INTERACTIVE) — session_events.
            from core.session import session_events
            session_events.post_tool(
                b.session_id, blk.get("name") or "", tool_use_id=tuid,
                tool_input=blk.get("tool_input") or {},
                is_error=bool(rb.get("is_error")), source="tailer",
            )
            _note_paid_answer(b, blk, tuid, text, bool(rb.get("is_error")))
        persist_event(b.task_store, b.chat_id, blk)
        b.persisted += 1
        b.tool_rows += 1  # blocks in the buffer are tool/task_spawn
    if answered and not (b.open_questions or b.buf.dialogs):
        # The person answered and no other dialog of the turn still shows:
        # the model answers the result, the turn runs again.
        b.last_signal = SIGNAL_TOOL_USE
        b.last_signal_at = at


def _note_paid_answer(b: _LineBatch, blk: dict, tuid: str, text: str, is_error: bool) -> None:
    """A tool call's answer, kept for its fee when its manifest prices the
    tool: the count's book lives on the event loop, which this thread is not.
    A helper agent's lines never reach here (skipped above)."""
    from core.events import tool_fees
    name = str(blk.get("name") or "")
    if tool_fees.paid_tool(name):
        b.paid_answers.append({"tool_id": tuid, "name": name, "tool_input": blk.get("tool_input") or {},
                               "is_error": is_error, "answer": text})


def _user_line(b: _LineBatch, obj: dict, content) -> None:
    """A ``user`` line: the tool results it carries, else the prompt."""
    results = _tool_result_blocks(content)
    if results:
        # Tool outputs, not user input — drive the registry and pair
        # each result with its pending block (persisted here, at the
        # result's transcript position).
        _user_tool_results(b, results, line_time(obj))
        return
    if obj.get("isMeta"):
        return  # local-command caveat / CLI meta — never user text
    # Only the real prompt belongs in chat_messages: the platform's start
    # block (a first message carries one where no other door did) and any
    # restored-history digest the reseed prepended to the cold prompt go,
    # before the title and the row read it.
    text = strip_seed_prefix(without_start_context(_extract_text(content)))
    if _is_harness_injected_user_line(obj, text):
        return  # bg task-notification — harness, not the user
    if text.strip().startswith("[Request interrupted by user"):
        # ESC / dashboard Stop landed mid-turn: the CLI writes this
        # marker instead of a result event ("… by user]" text-phase,
        # "… by user for tool use]" tool-phase; content is a plain
        # string or one text block depending on entrypoint). It is
        # turn STATE, not a prompt — close the turn and keep the
        # marker out of chat history. Pending fg spawns died with
        # the turn (mirror the new-prompt un-pend below).
        for tuid, blk in list(b.buf.pending.items()):
            if (blk.get("type") == "task_spawn"
                    and not blk.get("run_in_background")):
                b.buf.pending.pop(tuid, None)
                b.reg.mark_done(tuid, buffer=False)
        _drop_dialogs(b)
        b.last_signal = "end_turn"
        b.last_signal_at = line_time(obj)
        return
    if text.strip():
        b.prompted = True
        cleaned = _strip_command_noise(text)
        if cleaned is None:
            if _MODEL_COMMAND in text:
                _model_picks[b.session_id] = _PICKED
            return  # slash-command record — local output, not a prompt
        # Claimed by line uuid like assistant text: the CLI inserts
        # its file-history-snapshot line BEFORE the prompt it just
        # appended, so a byte-offset tail (the satellite's, polling
        # every 0.8 s) can read the shifted prompt line a second
        # time and the row landed twice.
        luid = obj.get("uuid")
        if luid and not b.buf.claim(f"user:{luid}"):
            return
        # A fg subagent can't span a user turn — a new REAL prompt
        # means any still-pending fg spawn was interrupted without a
        # result line. Un-pend it (drop the block, complete the
        # registry entry) so the bg_pending gates can't wedge the
        # session; the pump doesn't persist aborted spawns either.
        for tuid, blk in list(b.buf.pending.items()):
            if (blk.get("type") == "task_spawn"
                    and not blk.get("run_in_background")):
                b.buf.pending.pop(tuid, None)
                b.reg.mark_done(tuid, buffer=False)
        _drop_dialogs(b)
        b.last_signal = "user"
        b.last_signal_at = line_time(obj)
        if _model_picks.get(b.session_id) == _PICKED:
            _model_picks[b.session_id] = _TURNED
        # The batch's first user row that titles anything: a photo alone
        # (marks and the attachments block) leaves the title to the next.
        if b.first_user_text is None and _title_from_prompt(cleaned):
            b.first_user_text = cleaned
        if consume_sent_prompt(b.chat_id, cleaned):
            # A prompt whose row exists (the dashboard's own send, a
            # prompt the platform typed), matched by its typed key: skip
            # the journaled copy, keep the turn signal and the title.
            return
        b.task_store.add_chat_message(
            b.chat_id, "user", cleaned,
            author_sub=author_sub_for(b.session_id), sync_search=False,
        )
        b.persisted += 1
        b.message_rows += 1


def _drop_dialogs(b: _LineBatch) -> None:
    """A dialog never outlives its turn: a new prompt or the interrupt
    marker ends whatever question was still open."""
    b.open_questions.clear()
    b.buf.dialogs.clear()


def _assistant_line(b: _LineBatch, obj: dict, msg: dict, content: list) -> None:
    """An ``assistant`` line: its usage once per message id, its text,
    thinking and tool_use blocks, its stop reason as the turn signal."""
    # Usage accounting: the CLI writes one transcript line PER CONTENT
    # BLOCK of an API message, each repeating the SAME message.id with
    # IDENTICAL usage (verified on real transcripts) — so claim by
    # message id and count once, whether the blocks land in one batch
    # or straddle two. Synthetic lines (API-error rows) carry no id
    # and are skipped.
    usage = msg.get("usage")
    msg_id = msg.get("id")
    model = msg.get("model") or ""
    if (msg_id and model and model != _SYNTHETIC_MODEL
            and _model_picks.get(b.session_id) == _TURNED):
        _model_picks.pop(b.session_id, None)
        b.model_chosen = str(model)
    if (isinstance(usage, dict) and msg_id
            and b.buf.claim(f"usage:{msg_id}")):
        from config import RequestTokens
        b.usage_by_model.setdefault(msg.get("model") or "", []).append(RequestTokens(
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
            cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0)))
    msg_text_parts: list[str] = []
    # The CLI writes a message's lines once the message has ended, each with
    # its stop reason: a text of a message that stopped on a tool call is the
    # words right before that call, a progress note (the translator's note
    # mark, ``_handle_content_block_start``). Any other text stays the answer.
    note = msg.get("stop_reason") == _STOP_ON_TOOL
    for bi, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text", "")
            if text.strip():
                # Claimed by line uuid + block index, exactly like
                # thinking below: the CLI can re-write a line and a
                # concurrent-tail race can re-deliver one — text was
                # the only unclaimed block type, so the SAME assistant
                # text persisted twice (37 consecutive duplicate rows
                # in one interactive chat; tool/thinking/usage were
                # already claim-protected).
                luid = obj.get("uuid") or ""
                if luid and not b.buf.claim(f"text:{luid}:{bi}"):
                    continue
                b.task_store.add_chat_message(b.chat_id, "assistant", text,
                                              event_data=NOTE_ROW if note else "",
                                              sync_search=False)
                b.persisted += 1
                b.message_rows += 1
                b.assistant_chars += len(text)
                msg_text_parts.append(text)
        elif btype == "thinking":
            # Headless parity: the pump persists a thinking block per
            # phase with its text; adaptive-effort models emit empty
            # thinking (signature only) — nothing to persist then.
            # Claimed by line uuid + block index so a concurrent-tail
            # race can't double-persist (thinking has no tool id).
            t = block.get("thinking", "")
            if t.strip():
                luid = obj.get("uuid") or ""
                if luid and not b.buf.claim(f"think:{luid}:{bi}"):
                    continue
                if _is_narration(block):
                    # The translator re-sends a narration block as note
                    # text and the pump keeps no thinking row for it. Its
                    # words stay out of the batch's last message, which
                    # is the answer's.
                    b.task_store.add_chat_message(b.chat_id, "assistant", t,
                                                  event_data=NOTE_ROW, sync_search=False)
                    b.message_rows += 1
                    b.assistant_chars += len(t)
                else:
                    persist_event(b.task_store, b.chat_id,
                                  {"type": wire.THINKING, "content": t})
                b.persisted += 1
        elif btype == "tool_use":
            b.persisted += _on_tool_use(b.buf, b.reg, b.task_store, b.chat_id,
                                      block, b.open_questions)
    # Track the last assistant message's turn-boundary signal.
    sr = msg.get("stop_reason")
    if sr:
        b.last_stop_reason = sr
        b.last_assistant_text = "".join(msg_text_parts)
        b.last_signal = "end_turn" if sr == "end_turn" else "tool_use"
        b.last_signal_at = line_time(obj)
        if sr == "end_turn" and not obj.get("isApiErrorMessage"):
            # The batch's last turn end decides: a turn that ended clean
            # after an API error's row in the same batch clears its ending.
            b.ending = None
            b.limit_menu = False


def _finish_batch(b: _LineBatch) -> dict:
    """The batch's end: the question fold, the search rebuild, the title
    backfill, the usage flush, the log line and the result."""
    # Question fold: an AskUserQuestion or ExitPlanMode still unanswered at
    # batch end means the harness is blocked on the dialog — close the turn
    # (headless parity: the -p pump's turn ends right after the question /
    # plan-review card) so the live dot clears and the "needs your input"
    # ping can fire. The answer's Enter triggers the submit tails and the
    # continuing assistant lines reopen.
    # Never overrides a REAL later signal: "user" (question dismissed, new
    # prompt) and "end_turn" (ESC interrupt marker / real end) win — those
    # paths must not read as question-parked.
    question_pending = bool(b.open_questions) and b.last_signal in ("tool_use", None)
    if question_pending:
        b.last_signal = "end_turn"
    # The ids still open carry over to recognise their answer in a later
    # batch; the fold above reads this batch's alone.
    b.buf.dialogs |= b.open_questions

    # The message rows skipped the per-row search rebuild: one per batch.
    if b.message_rows and b.chat_id:
        b.task_store.rebuild_chat_search(b.chat_id)

    # Backfill the chat title from the first user prompt — interactive chats
    # can't title at send-time (the prompt rides the PTY). Only when still
    # untitled, so we never overwrite an existing title and it's idempotent
    # across batches (a later batch finds the title already set). The write
    # is conditional itself: a rename landing between the read and the write
    # wins. The read stays for the broadcast's owner and agent.
    title_set = False
    if b.first_user_text and b.chat_id:
        try:
            rec = b.task_store.get_chat(b.chat_id)
            if rec and not (rec.get("title") or "").strip():
                new_title = _title_from_prompt(b.first_user_text)
                if new_title and b.task_store.set_chat_title_if_unset(b.chat_id, new_title):
                    title_set = True
                    # Push to the user's dashboards so the sidebar updates now
                    # (vs waiting for a navigation refetch). Best-effort.
                    try:
                        from services.notifications import notification_manager
                        notification_manager.broadcast_chat_title(
                            rec.get("user_sub", ""), b.chat_id, new_title,
                            agent=rec.get("agent") or "",
                        )
                    except Exception:  # noqa: BLE001  # the title fan-out must not fail a title already saved
                        pass
        except Exception:
            logger.exception("transcript title backfill failed for %s", b.session_id[:8])

    usage_rows = 0
    if b.usage_by_model and b.chat_id:
        usage_rows = record_batch_usage(b.session_id, b.chat_id, b.usage_by_model,
                                        b.task_store)

    if b.persisted:
        logger.info(
            "interactive %s: persisted %d transcript message(s) to chat %s%s",
            b.session_id[:8], b.persisted, b.chat_id, " (titled)" if title_set else "",
        )
    return {
        "persisted": b.persisted,
        "title_set": title_set,
        # Interactive completion signal (consumed by interactive_session).
        # A turn that ended short is no completion: its ending acts instead.
        "turn_complete": b.last_stop_reason == "end_turn" and b.ending is None,
        "last_message": b.last_assistant_text,
        "last_signal": b.last_signal,
        "last_signal_at": b.last_signal_at,
        # Turn parked on an unanswered AskUserQuestion (folded to end_turn
        # above) — the session words the end-of-turn ping as a question.
        "question_pending": question_pending,
        # A compact_boundary landed in this batch — interactive_session runs
        # turn-end effects when the session is idle, and a MANUAL trigger
        # additionally closes a stale-open turn (see _post_batch_effects).
        "compacted": b.compacted,
        "compact_trigger": b.compact_trigger,
        # usage_records rows written for this batch (0 = no new usage lines).
        "usage_rows": usage_rows,
        # Early-title counters (see the init comment above).
        "assistant_chars": b.assistant_chars,
        "tool_rows": b.tool_rows,
        # A person's line came in this batch, only when one did.
        **({"prompted": True} if b.prompted else {}),
        # The model a person picked inside the terminal, only when one was.
        **({"model_chosen": b.model_chosen} if b.model_chosen else {}),
        # The priced calls this batch answered (``_note_paid_answer``).
        **({"paid_answers": b.paid_answers} if b.paid_answers else {}),
        # A turn that ended short: its typed ending, and whether the engine
        # opened its own limit menu.
        **({"ending": b.ending.as_dict(), "limit_menu": b.limit_menu} if b.ending is not None else {}),
    }


