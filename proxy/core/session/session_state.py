"""Shared module-level state and accessor functions for the CLI session system.

This file is THE HUB: the session index, the security contexts and the
modes that read them live here, and the rest of the per-session state (the
sub-agents, the pump bridge, liveness, the hook's marks, the engines'
folders, the security codec) lives in ``core/session/state/`` and is
re-exported here. Other core/ modules import from here; at import this file
takes only config, its pieces, ``file_commit``, ``permission_modes``,
``session_closing``, ``location_bridge`` and the stdlib.
"""

import asyncio
import contextlib
import dataclasses
import json
import logging
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import config
from core import file_commit
from core.permission_modes import PLAN_MODE, terminal_mode
from core.session import session_closing, session_kind
from core.session.state.engine_dirs import (  # noqa: F401
    _save_pending_result,
    _session_claude_dirs,
    get_pending_result,
    get_session_claude_dir,
    set_session_claude_dir,
)
from core.session.state.hook_state import (  # noqa: F401
    PROMPT_WAIT_S,
    _live_words,
    _meeting_session_info,
    _permission_decisions,
    _permission_emitters,
    _permission_events,
    _permission_request_sessions,
    _pre_plan_modes,
    _prompt_watch,
    _review_paused,
    _review_reentries,
    _session_hook_activity,
    _session_judged_calls,
    _session_permission_requests,
    _session_terminal_ask,
    _session_tool_allows,
    cleanup_meeting_session_info,
    clear_meeting_turn_routed,
    clear_terminal_asks,
    end_terminal_ask,
    get_hook_activity,
    get_meeting_session_info,
    get_permission_queue,
    get_permission_request_session,
    has_pending_prompt,
    is_session_tool_allowed,
    mark_meeting_turn_routed,
    meeting_session_of,
    note_live_word,
    note_meeting_turn_text,
    note_review_reentry,
    note_terminal_ask,
    open_permission_wait,
    pause_review,
    pre_plan_mode,
    prompt_answered,
    prompt_waits,
    record_hook_activity,
    remember_session_tool_allow,
    remembers_tool_allows,
    resolve_permission,
    resolve_session_permissions,
    review_paused,
    set_meeting_session_info,
    terminal_ask_newest,
    terminal_ask_since,
    terminal_may_ask,
    took_no_answer,
    wait_for_permission,
    watch_prompt,
)
from core.session.state.liveness import (  # noqa: F401
    _SWEEP_EVERY_S,
    CLOSING_WINDOW_S,
    READOPT_MARK_TTL_S,
    _session_token_floor,
    _starting,
    cached_idle_timeout,
    clear_headless_live,
    clear_starting,
    is_starting,
    mark_closing,
    mark_headless_live,
    mark_starting,
    reset_liveness_for_tests,
    session_is_held,
    session_is_live,
)
from core.session.state.pump_bridge import (  # noqa: F401
    SystemPrompt,
    _chat_streaming_state,
    _dashboard_notify_queues,
    _push_to_chat,
    broadcast_chat_frame,
    clear_bg_command,
    clear_ended_bg_commands,
    clear_session_liveness,
    inject_pump_event,
    mark_bg_agents_completed,
    mark_command_done,
    mark_delegate_completed,
    mark_subagent_done,
    push_pump_event,
    queue_pump_prompt,
    reconcile_background_snapshot,
    resolve_bg_command,
    resolve_bg_command_frame,
    resolve_bg_subagent,
    set_pump_callbacks,
)
from core.session.state.security_codec import (
    _deserialize_security_ctx,
    _serialize_security_ctx,
)
from core.session.state.subagents import (  # noqa: F401
    SubagentRegistry,
    _subagent_registries,
    get_subagent_registry,
    peek_subagent_registry,
    reset_subagent_registry,
)

logger = logging.getLogger("otodock")

# ---------------------------------------------------------------------------
# Module-level state variables
# ---------------------------------------------------------------------------

# In-memory session tracking: {session_id: metadata}
# Persisted to sessions/index.json for crash recovery
_sessions: dict[str, dict] = {}
_SESSION_INDEX = config.SESSIONS_DIR / "index.json"
# index.json is append-only (entries are never removed during normal use), so it
# grows unbounded over a long-lived install. This dict is lightweight TRACKING
# metadata (message_count / last_active / tz / agent) — NOT the resume mechanism
# (that's the on-disk .claude/.codex session files), so dropping a stale entry is
# safe: a session reused after the cutoff just re-registers. We prune entries
# whose last activity is older than this TTL (chosen to match the retention
# default for session-file aging, so an index entry never outlives its content).
_SESSION_INDEX_TTL_DAYS = 180
# Task ("is_task") sessions are reaped far more aggressively than the 180-day
# index TTL: their entry is normally popped the instant the run finishes (in
# scheduler._run_task's finally). This is the defense-in-depth backstop for
# entries that leaked anyway — a pre-launch failure or a process restart
# mid-run — so the TTL need only exceed the longest plausible single run.
_TASK_SESSION_REAP_TTL_SECONDS = 6 * 3600  # 6h

# Per-session locks: prevent concurrent processes on the same session.
# Without this, a client retry can spawn a second Claude process on a session
# that already has one running.
_session_locks: dict[str, asyncio.Lock] = {}

# Permission gate state (for hook-based permission system)
_session_modes: dict[str, str] = {}  # session_id -> permission_mode (core/permission_modes)
# A session a wake that named nobody started on a chat whose session may act
# for someone else -> the person who created that wake (``note_built_for``).
_built_for: dict[str, str] = {}

# Per-session security context for path-based access control.
# Set when session is created. Used by hook_permission() to enforce file restrictions.
# PERSISTED to sessions/security_index.json: a remote session (and its
# background sub-agents) survives a proxy crash on the satellite, so without
# reloading its context the post-restart permission gate would see None and
# either fail OPEN (the old hole) or brick the surviving turn. The context
# carries NO secrets (role/username/agent/target-meta/device-grants —
# auth/path_policy.SecurityContext), so persisting it is not a credential leak.
# Cleared on session close, so a closed session's self-contained 24h JWT
# (auth/session_token.py — no server-side liveness check) replayed in its window
# finds no context and is denied.
_session_security: dict = {}  # session_id -> path_policy.SecurityContext
_session_security_ts: dict = {}  # session_id -> float (warmup epoch; for the load-time TTL prune)
# What the security index kept of a session's runtime state across a
# restart (its permission mode and token floor), read when its satellite
# re-adopts it: session_id -> (mode or "", floor or 0).
_reloaded_state: dict[str, tuple[str, int]] = {}
# A session's start arguments and record, hashes and flags only, persisted with
# its security context (``core/session/start_context.py`` owns the fields).
_session_start_args: dict[str, dict] = {}
_SECURITY_INDEX = config.SESSIONS_DIR / "security_index.json"
# Drop persisted contexts older than the session-JWT lifetime — one that old
# can't be replayed anyway, so this bounds the file across non-graceful crashes.
_SECURITY_TTL_S = 24 * 3600


# The location bridge (wait_for_location / resolve_location + its event/result
# maps) lives in location_bridge.py; re-exported so `from core.session.session_state
# import wait_for_location` (api/hooks) and `resolve_location` (ws/dashboard) work.
from core.session.location_bridge import (  # noqa: F401
    resolve_location,
    wait_for_location,
)

# Per-user IANA timezone (browser-detected). In-memory only; reseeded by the next
# `client_info` WS message after a restart. Session-scoped TZ lives on
# _sessions[sid]["user_tz"] and persists to sessions/index.json via _save_sessions().
_user_tz: dict[str, str] = {}  # user_sub → IANA tz name


# ---------------------------------------------------------------------------
# Session lock helpers
# ---------------------------------------------------------------------------


def _get_session_lock(session_id: str) -> asyncio.Lock:
    """Get or create a lock for a specific session."""
    if session_id not in _session_locks:
        _session_locks[session_id] = asyncio.Lock()
    return _session_locks[session_id]


# ---------------------------------------------------------------------------
# Session persistence (load / save)
# ---------------------------------------------------------------------------


def prune_dead_sessions(now: datetime | None = None) -> int:
    """Drop tracking entries for sessions inactive longer than the TTL so
    ``index.json`` can't grow unbounded. Returns the number removed.

    Only entries with a parseable ``last_active`` older than the cutoff are
    removed — a created-but-never-messaged stub (no ``last_active``) is left
    alone (it's tiny and indistinguishable from a brand-new registration).
    Safe to call any time: ``_sessions`` is tracking metadata, not the resume
    mechanism, so a later reuse just re-registers the entry.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=_SESSION_INDEX_TTL_DAYS)
    removed = 0
    for sid in list(_sessions.keys()):
        last_active = _sessions[sid].get("last_active")
        if not last_active:
            continue
        try:
            seen = datetime.fromisoformat(last_active)
        except (ValueError, TypeError):
            continue  # unparseable timestamp — leave it rather than guess
        if seen < cutoff:
            del _sessions[sid]
            removed += 1
    return removed


def reap_task_sessions(now: datetime | None = None) -> int:
    """Drop leaked ``is_task`` session-index entries (defense-in-depth).

    Task sessions are normally removed the moment their run finishes
    (``scheduler._run_task``'s finally). This catches the ones that leaked — a
    pre-launch failure, or a process restart mid-run — so the index can't grow
    unbounded with stale task entries (the leak that previously poisoned the
    recency lookups and bloated ``index.json``). Only ``is_task`` entries older
    than ``_TASK_SESSION_REAP_TTL_SECONDS`` (or with no/unparseable timestamp —
    legacy stubs) are removed, so a genuinely long-running task is never reaped
    out from under itself. Returns the number removed.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=_TASK_SESSION_REAP_TTL_SECONDS)
    removed = 0
    for sid in list(_sessions.keys()):
        meta = _sessions[sid]
        if not meta.get("is_task"):
            continue
        last_active = meta.get("last_active")
        if last_active:
            # Unparseable timestamp → treat as stale (fall through to reap).
            with contextlib.suppress(ValueError, TypeError):
                if datetime.fromisoformat(last_active) >= cutoff:
                    continue  # still recent — may be running; keep
        del _sessions[sid]
        removed += 1
    if removed:
        _save_sessions()
    return removed


async def reap_idle_task_sessions(interval_seconds: int = 300) -> None:
    """Periodic backstop loop for ``reap_task_sessions`` (the boot's job ``task-session-reaper``).

    Runs the sweep immediately on start (clears any backlog left by older code
    that never reaped task sessions), then every ``interval_seconds``.
    """
    while True:
        try:
            n = reap_task_sessions()
            if n:
                logger.info("Session index: reaped %s stale task session(s)", n)
        except Exception:
            logger.exception("reap_idle_task_sessions sweep failed")
        await asyncio.sleep(interval_seconds)


def _load_sessions() -> None:
    """Load session index from disk, pruning long-dead entries on the way in."""
    global _sessions
    if _SESSION_INDEX.exists():
        try:
            _sessions = json.loads(_SESSION_INDEX.read_text())
        except (json.JSONDecodeError, OSError):
            _sessions = {}
            return
        removed = prune_dead_sessions()
        if removed:
            logger.info("Session index: pruned %s entries inactive >%sd", removed, _SESSION_INDEX_TTL_DAYS)
            _save_sessions()


def _encode_sessions() -> str:
    return json.dumps(_sessions, separators=(",", ":"))


# The session index, written behind ``_sessions``: at most one write per
# ``config.SESSION_INDEX_FLUSH_S``, fsynced (``file_commit.StateFile``).
_index_writer = file_commit.StateFile(
    "session-index", lambda: _SESSION_INDEX, _encode_sessions, fsync=True,
    delay=lambda: max(0.0, config.SESSION_INDEX_FLUSH_S),
)


def _save_sessions() -> None:
    """Persist the session index (written behind; see ``file_commit.StateFile``)."""
    _index_writer.mark_dirty()


def flush_session_index() -> None:
    """Write any pending change of every state file now, synchronously: the
    session index, the security index and the others ``file_commit`` holds
    (graceful shutdown: the write must not depend on a free executor thread)."""
    file_commit.flush_all()


def mark_recover_pending(session_id: str) -> None:
    """The graceful shutdown left this session's turn running on its
    satellite: after the restart the turn is replayed into the chat whether
    it is still running or finished meanwhile (``run_recovery``)."""
    if session_id:
        entry = _sessions.setdefault(session_id, {"created": True, "message_count": 0})
        entry["recover_pending"] = True
        # A mark its machine never reports ages out with the entry.
        entry.setdefault("last_active", datetime.now(timezone.utc).isoformat())
        _save_sessions()


def keep_background(session_id: str, jobs: list[dict]) -> None:
    """The graceful shutdown left this session open with background work
    running (``bg_command_state.kept_jobs``): its take-back after the
    restart registers it again (``take_background``)."""
    if session_id and jobs:
        entry = _sessions.setdefault(session_id, {"created": True, "message_count": 0})
        entry["background_kept"] = jobs
        entry.setdefault("last_active", datetime.now(timezone.utc).isoformat())
        _save_sessions()


def take_background(session_id: str) -> list[dict]:
    """The background work the shutdown kept for this session; the mark
    goes with the read. A take-back of the same id onto a new process finds
    none: the mark is taken by the first."""
    entry = _sessions.get(session_id)
    jobs = entry.pop("background_kept", None) if entry else None
    if jobs is None:
        return []
    _save_sessions()
    return [j for j in jobs if isinstance(j, dict)]


def note_terminal_background(session_id: str, reported: bool) -> None:
    """A terminal's Stop listed background work (``reported``), or no longer
    does: kept in the session index with its time, so a terminal taken back
    after a restart keeps its report and its clock
    (``terminal_background_age``)."""
    entry = _sessions.get(session_id)
    if reported:
        entry = entry if entry is not None else _sessions.setdefault(
            session_id, {"created": True, "message_count": 0})
        entry["terminal_background_at"] = time.time()
        _save_sessions()
    elif entry is not None and entry.pop("terminal_background_at", None) is not None:
        _save_sessions()


def terminal_background_age(session_id: str) -> float | None:
    """How long ago a terminal's last Stop listed background work, by the
    session index (``note_terminal_background``); None when it did not."""
    at = (_sessions.get(session_id) or {}).get("terminal_background_at")
    return max(0.0, time.time() - at) if isinstance(at, (int, float)) else None


def take_recover_pending(session_id: str) -> bool:
    """Whether the shutdown marked the session for its turn's replay; the mark
    goes with the read."""
    entry = _sessions.get(session_id)
    if not entry or not entry.pop("recover_pending", False):
        return False
    _save_sessions()
    return True


# Load on import
_load_sessions()


# ---------------------------------------------------------------------------
# Session creation / existence
# ---------------------------------------------------------------------------


def create_session() -> str:
    """Create a new session UUID and register it."""
    sid = str(uuid.uuid4())
    _sessions[sid] = {"created": True, "message_count": 0}
    _save_sessions()
    return sid


def session_exists(session_id: str) -> bool:
    """Check if a session has been used before."""
    return session_id in _sessions and _sessions[session_id].get("message_count", 0) > 0


# ---------------------------------------------------------------------------
# Session use recording / client type
# ---------------------------------------------------------------------------


def _record_session_use(session_id: str, client_type: str = "", agent: str = "") -> None:
    """Record that a session was used, optionally storing its client_type and
    agent."""
    if session_id not in _sessions:
        _sessions[session_id] = {"created": True, "message_count": 0}
    _sessions[session_id]["message_count"] = _sessions[session_id].get("message_count", 0) + 1
    _sessions[session_id]["last_active"] = datetime.now(timezone.utc).isoformat()
    if client_type:
        _sessions[session_id]["client_type"] = client_type
    if agent:
        _sessions[session_id]["agent"] = agent
    _save_sessions()


def get_session_client_type(session_id: str) -> str:
    """Get the client_type stored for a session (e.g. 'dashboard', 'phone')."""
    return _sessions.get(session_id, {}).get("client_type", "")


# ---------------------------------------------------------------------------
# Per-user / per-session timezone (browser-detected via client_info WS message)
# ---------------------------------------------------------------------------


def set_user_tz(user_sub: str, tz: str) -> None:
    """Record the user's browser-detected IANA timezone."""
    if user_sub and tz:
        _user_tz[user_sub] = tz


def get_user_tz(user_sub: str) -> str | None:
    """Get the most recently reported IANA timezone for a user, or None."""
    return _user_tz.get(user_sub) if user_sub else None


def set_session_user_tz(session_id: str, tz: str) -> None:
    """Snapshot the user's TZ onto a specific session (persisted to disk)."""
    if not session_id or not tz:
        return
    if session_id not in _sessions:
        _sessions[session_id] = {"created": True, "message_count": 0}
    elif _sessions[session_id].get("user_tz") == tz:
        return
    _sessions[session_id]["user_tz"] = tz
    _save_sessions()


def get_session_user_tz(session_id: str) -> str | None:
    """Get the IANA timezone stored on a session, or None."""
    if not session_id:
        return None
    return _sessions.get(session_id, {}).get("user_tz")


# ---------------------------------------------------------------------------
# Permission mode / security context / plan files
# ---------------------------------------------------------------------------


def recorded_session_mode(session_id: str) -> str:
    """The permission mode recorded for a session, "" when none is: a
    reloaded session its machine reported, in the moment before its
    re-adoption restores it, already answers in the mode the security index
    kept for it. A meeting participant reads its host chat's session here,
    where "" means the host is gone (never ``auto``)."""
    mode = _session_modes.get(session_id)
    if mode is None:
        mode = _reloaded_state.get(session_id, ("", 0))[0]
    return mode or ""


def note_built_for(session_id: str, person: str) -> None:
    """A wake that named nobody, created by ``person``, started ``session_id``:
    the session's context names no person, and it runs at that person's
    role or below (``chat_rebuild.carries_wake`` reads it). Kept in the
    session's entry of the security index, so a restart keeps it, and void
    when the id starts a new life (``register_session_state``)."""
    if session_id and person:
        _built_for[session_id] = person
        _save_session_security()  # kept in the session's own entry of the index


def built_for(session_id: str) -> str:
    """The person whose own wake started ``session_id`` (``note_built_for``),
    "" when none."""
    return _built_for.get(session_id, "")


def runs_for_nobody(session_id: str, chat_id: str, *, lane: bool = False) -> bool:
    """A session built the unattended way on a chat people open: its
    recorded mode (every start records its config's, ``register_session_state``)
    is a word no person picks. Nobody drives it: a person's message,
    keystroke or attachment never reaches it. A run's chat keeps its own
    rule, steered by role: a task run's (its id's shape) and a delegated
    lane's (``lane``: the chat's origin is ``delegated``, whatever its id)."""
    from core.permission_modes import STORED_ONLY_MODES
    from core.session import session_kind
    if lane or session_kind.is_task_chat_id(chat_id):
        return False
    return recorded_session_mode(session_id) in STORED_ONLY_MODES


def get_session_mode(session_id: str) -> str:
    """Get the permission mode for a session: its recorded mode, else
    ``auto`` (a task or phone session never records one)."""
    return recorded_session_mode(session_id) or "auto"


def set_session_mode(session_id: str, mode: str) -> None:
    """Set the permission mode for a session.

    Used by dashboard, pump, execution layers, hooks, and session API.
    Replaces direct _session_modes[sid] = mode writes. A CHANGE of a session
    with a security context is persisted with it (the index), so a session
    its satellite keeps across a restart comes back in its own mode.
    """
    prev = _session_modes.get(session_id)
    _session_modes[session_id] = mode
    if prev != mode:
        _review_paused.discard(session_id)
        if mode == PLAN_MODE and prev and prev != PLAN_MODE:
            _pre_plan_modes[session_id] = prev
    if prev is not None and prev != mode and session_id in _session_security:
        _save_session_security()


def _encode_session_security() -> str:
    """The security index's whole file from memory, each entry encoded on its
    own: one the encoder refuses is skipped with a warning, the others are
    still written."""
    now = time.time()
    entries = []
    for sid, ctx in list(_session_security.items()):
        # A reloaded session not re-adopted yet keeps what the index held.
        kept_mode, kept_floor = _reloaded_state.get(sid, ("", 0))
        try:
            entry = json.dumps({
                **_serialize_security_ctx(ctx),
                "_saved_at": _session_security_ts.get(sid, now),
                "_mode": _session_modes.get(sid, kept_mode),
                "_floor": _session_token_floor.get(sid, kept_floor),
                **({"_start": _session_start_args[sid]} if sid in _session_start_args else {}),
                **({"_built_for": _built_for[sid]} if sid in _built_for else {}),
            }, separators=(",", ":"))
        except (TypeError, ValueError) as e:
            # One entry that cannot be written must not lose the others.
            logger.warning("Session security index: skipped session %s (%s)", sid[:8], e)
            continue
        entries.append(f"{json.dumps(sid)}:{entry}")
    return "{" + ",".join(entries) + "}"


# The security index: rewritten whole on every start and close, encoded at
# the change and written at once on its own thread, not fsynced.
_security_writer = file_commit.StateFile(
    "security-index", lambda: _SECURITY_INDEX, _encode_session_security, fsync=False,
)
# How long a close waits for its removal to reach the disk before it goes on.
SECURITY_WRITE_WAIT_S = 30.0


def _save_session_security() -> None:
    """Persist the session security index for crash recovery. The snapshot is
    taken now and the write leaves the loop at once. A close's removal must
    be on disk when the close returns (it keeps a replayed session token dead
    across a crash): a close of a session that can live on a machine awaits
    :func:`security_index_written`. A write failure never breaks a warmup or
    a close: it only logs."""
    _security_writer.mark_dirty()


async def security_index_written() -> bool:
    """Wait, without holding the loop, until every change of the security
    index made before this call is on disk (at most ``SECURITY_WRITE_WAIT_S``).
    False when the write failed or the wait ran out (logged): the memory
    already refuses a closed session's token, and the removal lands when the
    disk answers."""
    return await _security_writer.written(SECURITY_WRITE_WAIT_S)


def compute_machines_placed(keep: Callable[[str], bool] | None = None) -> set[str]:
    """The compute machines the held session contexts are placed on (the
    boot reads it after ``load_session_security``: a proxy restart left
    those sessions running there), of the sessions ``keep`` answers for."""
    from core import placement
    out: set[str] = set()
    for sid, ctx in list(_session_security.items()):
        if keep is not None and not keep(sid):
            continue
        pl = getattr(ctx, "placement", None)
        if pl is not None and pl.kind == placement.KIND_COMPUTE and pl.machine_id:
            out.add(str(pl.machine_id))
    return out


def load_session_security() -> None:
    """Reload the persisted security index into memory on startup. Called
    from the app lifespan (after imports settle — it constructs SecurityContext).
    Drops entries older than the session-JWT TTL and rewrites the pruned file."""
    if not _SECURITY_INDEX.exists():
        return
    try:
        raw = json.loads(_SECURITY_INDEX.read_text())
    except (json.JSONDecodeError, OSError) as e:
        logger.error("Failed to load session security index: %s", e)
        return
    now = time.time()
    loaded = 0
    started: list[str] = []
    for sid, d in (raw or {}).items():
        try:
            saved_at = float(d.get("_saved_at", 0) or 0)
            if now - saved_at > _SECURITY_TTL_S:
                continue  # stale crash orphan — its JWT would be expired
            if d.get("principal") == "external":
                # A phone call never survives a proxy restart; keeping the
                # context would only re-validate a token that should be dead.
                continue
            _session_security[sid] = _deserialize_security_ctx(d)
            _session_security_ts[sid] = saved_at or now
            _reloaded_state[sid] = (str(d.get("_mode") or ""), int(d.get("_floor") or 0))
            if isinstance(d.get("_built_for"), str) and d["_built_for"]:
                _built_for[sid] = d["_built_for"]
            if isinstance(d.get("_start"), dict):
                _session_start_args[sid] = d["_start"]
                started.append(sid)
            loaded += 1
        except (AttributeError, TypeError, ValueError):
            logger.warning("Skipping unreadable security index entry %s", sid[:8])
    from core.session import start_context
    start_context.restore(started)
    if loaded:
        logger.info("Reloaded %d session security context(s) from disk", loaded)
        _save_session_security()  # drop the pruned/unreadable entries from disk


def set_session_security(session_id: str, ctx) -> None:
    """Store the security context for a session (path-based access control).

    Persisted so the permission gate stays ENFORCING for a session that
    survives a proxy crash; re-persisted on every (re)warmup, cleared on close.

    Stamps ``cli_session_id`` here — the ONE registration choke point every
    builder funnels through — so the Claude runtime-tree carve
    (``path_policy_v2``) is scoped to this session without threading the id
    through each SecurityContext constructor. Only a UUID-shaped key stamps
    (the warmup accepts client-supplied ids — junk fails closed to no carve);
    a context that already carries an id is left untouched.
    """
    if not getattr(ctx, "cli_session_id", ""):
        # Junk ids fail the UUID parse and fall closed to no carve; TypeError
        # also covers duck-typed test contexts without the field.
        with contextlib.suppress(ValueError, AttributeError, TypeError):
            uuid.UUID(session_id)
            ctx = dataclasses.replace(ctx, cli_session_id=session_id.lower())
    with _builds_lock:
        builds = _builds.get(session_id)
        built = builds.waiting if builds is not None else None
        if builds is not None and built is not None:
            builds.running, builds.waiting = built, None
    if built is not None:
        with contextlib.suppress(TypeError):
            ctx = dataclasses.replace(ctx, agent_accounts=built.accounts)
    _session_security[session_id] = ctx
    _session_security_ts[session_id] = time.time()
    _save_session_security()
    _check_build(session_id)


def get_session_security(session_id: str):
    """Get the security context for a session, or None if not set."""
    return _session_security.get(session_id)


def may_take_back(session_id: str) -> bool:
    """Whether what a machine still runs under ``session_id`` is taken back:
    nothing here has the id, and its context is there (a close forgets it).
    Asked after every wait, with none between it and the insert."""
    return get_session_security(session_id) is not None and session_closing.untaken(session_id)


def built_role(session_id: str) -> str:
    """The role ``session_id`` was built with (its registered context's), ""
    with no context: what a prompt kept for a session of no person runs at."""
    ctx = _session_security.get(session_id) if session_id else None
    role = getattr(ctx, "role", "") if ctx is not None else ""
    return role if isinstance(role, str) else ""


@dataclasses.dataclass(frozen=True)
class _Build:
    """One build of a session's tools: the agent, the agent's own accounts it
    took (``(tool, lender's sub, label)``), and with ``read_at``
    (``time.monotonic()`` before it read its identity, limits and rows) the
    rows of every account it took, in both scopes (``(agent, tool, owner's
    sub, label, a person's own row)``)."""
    agent: str
    accounts: tuple
    read_at: float | None = None
    reads: tuple = ()


@dataclasses.dataclass
class _Builds:
    """The builds of one session id: the one its registered session stands
    on, and one noted since that waits for the next start under the id (a
    continued round builds before it rides the warm session or closes it)."""
    running: _Build | None = None
    waiting: _Build | None = None


# The builds per session id. A build is noted as waiting
# (``note_built_agent_accounts``); the registration makes it the running one
# and folds its accounts into the session's context, which the index keeps
# across a restart (``set_session_security``). The running one goes with the
# session's state (``forget_started``); a waiting one goes with the config no
# start takes (``drop_waiting_build``) or with the whole state
# (``cleanup_session_permission_state``). Nothing else reads or writes it.
_builds: dict[str, _Builds] = {}
_builds_lock = threading.Lock()
# When an account row's GitHub reach last changed (``note_reach_changed``),
# by ``(agent, tool, owner's sub, label, a person's own row)``: a build that
# read a row before its latest change is stale. In memory: after a restart
# every session builds again.
_reach_changes: dict[tuple[str, str, str, str, bool], float] = {}
# When an agent's team account last changed (``note_setup_changed``): a build
# of the agent that read whose accounts its chats use before then is stale.
_setup_changes: dict[str, float] = {}
_lenders_left: dict[str, float] = {}  # by sub: when they stopped lending (``note_lender_left``)
_stale_handed: set[str] = set()
_stale_build_hooks: list[Callable[[str, str, tuple], None]] = []


def note_built_agent_accounts(session_id: str, agent: str, accounts: tuple, *,
                              read_at: float | None = None, reads: tuple = ()) -> None:
    """Record a build of ``session_id`` as the one waiting for its next
    start: which of the agent's own accounts it took (``accounts``: ``(tool,
    lender's sub, label)`` triples, empty when it took none), and with
    ``read_at`` (``time.monotonic()`` before the build read its identity, its
    limits and its rows) the rows of every account it took (``reads``). A
    session already registered under the id keeps the build it stands on,
    and is checked against this one now; any other is checked as it
    registers (``_check_build``). Any thread."""
    with _builds_lock:
        _builds.setdefault(session_id, _Builds()).waiting = _Build(
            agent, tuple(accounts), read_at, tuple(reads) if read_at is not None else ())
        _stale_handed.discard(session_id)
    if session_id in _session_security:
        _check_build(session_id)


def drop_waiting_build(session_id: str) -> None:
    """Forget the build that waits for a start of ``session_id`` that will
    not come (its config given back unstarted,
    ``config_builder.release_config_seat``). The session that runs under the
    id keeps its own. Any thread."""
    with _builds_lock:
        builds = _builds.get(session_id)
        if builds is not None:
            builds.waiting = None
            if builds.running is None:
                del _builds[session_id]


def note_reach_changed(agent: str, mcp_name: str, owner_sub: str, label: str, *, personal: bool) -> None:
    """A row's reach changed now (``personal``: a person's own row for the
    agent, else the agent's own). Any thread."""
    with _builds_lock:
        _reach_changes[(agent, mcp_name, owner_sub, label, personal)] = time.monotonic()


def note_setup_changed(agent: str) -> None:
    """Whose accounts the agent's chats use changed now: its team account
    went on or off, or its floor moved. Any thread."""
    with _builds_lock:
        _setup_changes[agent] = time.monotonic()


def note_lender_left(sub: str) -> None:
    """``sub`` lends nothing to agents from now (no seat). Any thread."""
    with _builds_lock:
        _lenders_left[sub] = time.monotonic()


def add_stale_build_hook(hook: Callable[[str, str, tuple], None]) -> None:
    """``hook(session_id, agent, rows)`` runs for a session registered on a build that read ``rows`` before
    their latest change, or with no rows on one that took an account before its lender stopped lending."""
    if hook not in _stale_build_hooks:
        _stale_build_hooks.append(hook)


def _stale_rows(build: _Build | None) -> tuple:
    """The rows ``build`` read before their latest change. Under the lock."""
    if build is None or build.read_at is None:
        return ()
    read_at = build.read_at
    return tuple(row for row in build.reads if _reach_changes.get(row, float("-inf")) >= read_at)


def _newest(session_id: str) -> _Build | None:
    """The build a start of ``session_id`` stands on: the one waiting for
    it, else the one its registration took. Under the lock."""
    builds = _builds.get(session_id)
    return None if builds is None else builds.waiting or builds.running


def built_before_change(session_id: str) -> bool:
    """Whether a row ``session_id``'s newest build read changed its reach
    since (``note_reach_changed``), or its agent's team account changed since
    the build began to read (``note_setup_changed``): a chat's start on that
    build is refused (``refuse_stale``). Any thread."""
    with _builds_lock:
        build = _newest(session_id)
        return bool(_stale_rows(build)) or (
            build is not None and build.read_at is not None
            and _setup_changes.get(build.agent, float("-inf")) >= build.read_at)


def runs_built_before_change(session_id: str) -> bool:
    """Whether the session that runs under ``session_id`` stands on a build
    that read a row before its latest change. A build that waits does not
    answer for it: a continued round builds its own config under the lane's
    id before it asks whether to ride the warm session
    (``lanes.close_reason``). Any thread."""
    with _builds_lock:
        builds = _builds.get(session_id)
        return bool(_stale_rows(builds.running if builds is not None else None))


class StaleBuild(RuntimeError):
    """A chat's session start refused: its build read an account row whose
    GitHub reach changed since (``built_before_change``)."""


#: What a person reads when their chat's start was refused so.
STALE_START = "What this agent may do changed while this chat was starting. Send your message again."


def starts_stale(session_id: str, client_type: str) -> bool:
    """Whether the start of ``session_id`` as ``client_type`` is refused: a
    chat's session (the dashboard's kind: a new chat, a fresh session of an
    old chat, a pre-warm, a chat's terminal) whose newest build read a row
    whose reach changed since (``built_before_change``). A task's, a call's
    and a meeting's starting session is running work, which keeps the old
    list to its end. The one condition every start's look asks. Any
    thread."""
    return client_type == session_kind.DASHBOARD.name and built_before_change(session_id)


def refuse_stale(session_id: str, client_type: str) -> None:
    """Refuse the start of ``session_id`` as ``client_type`` when
    ``starts_stale``: a live session of the id is handed to the hooks
    (closed, its chat told), and the start raises before it registers or
    keeps anything. The layers ask it before the registration and right
    before the session's record is kept. Any thread."""
    if starts_stale(session_id, client_type):
        _check_build(session_id)
        raise StaleBuild(STALE_START)


def _check_build(session_id: str) -> None:
    """Hand ``session_id`` to the hooks when its newest build read a row before that row's latest change (once
    per build), or took an account before its lender stopped lending (``note_lender_left``). Any thread."""
    with _builds_lock:
        build = None if session_id in _stale_handed else _newest(session_id)
        stale, lent = _stale_rows(build), build is not None and any(
            _lenders_left.get(t[1], -1.0) >= (build.read_at or 0) for t in build.accounts)
        if stale:
            _stale_handed.add(session_id)
    for hook in list(_stale_build_hooks) if stale or lent else ():
        hook(session_id, getattr(build, "agent", ""), stale)


def sessions_built_on(agent: str, mcp_name: str, accounts: set[tuple[str, str]]) -> list[str]:
    """The sessions of ``agent`` whose tools were built on one of
    ``accounts`` (``(lender's sub, label)`` pairs of its own set of
    ``mcp_name``): a running session by the accounts its context names (a
    context the index kept across a restart included), and a build that
    waits for its start by its own. On the loop."""
    with _builds_lock:
        waiting = {sid: b.waiting for sid, b in _builds.items() if b.waiting is not None}

    def on(owner: str, built: tuple) -> bool:
        return owner == agent and any(t[0] == mcp_name and (t[1], t[2]) in accounts for t in built)
    out = []
    for sid in set(_session_security) | set(waiting):
        ctx, build = _session_security.get(sid), waiting.get(sid)
        if (ctx is not None and on(getattr(ctx, "agent", ""), getattr(ctx, "agent_accounts", ()) or ())) \
                or (build is not None and on(build.agent, build.accounts)):
            out.append(sid)
    return sorted(out)


def placed_on(session_id: str, chat_id: str = "") -> str | None:
    """The machine a session runs on by its OWN record, never its chat's pin:
    ``""`` for the proxy, a machine id, or None when nothing records it. The
    security index first; then the chat's open turn, whose row names the
    session's machine and outlives the index's 24-hour prune. A pin agrees
    with it by ``placement.runs_on``. Synchronous (the open turn is a store
    read)."""
    if not session_id:
        return None
    ctx = _session_security.get(session_id)
    pl = getattr(ctx, "placement", None) if ctx is not None else None
    if pl is not None and not pl.is_remote:
        return ""
    # A machine's kind with no id (a meeting participant's, a row since gone)
    # names no machine: it says nothing, and never reads as the proxy.
    machine = getattr(pl, "machine_id", "") or ""
    if machine:
        return machine
    if chat_id:
        from storage.chat import open_turns
        row = open_turns.get_open(chat_id) or {}
        if row.get("session_id") == session_id and row.get("machine_id"):
            return str(row["machine_id"])
    return None


@dataclasses.dataclass(frozen=True)
class SessionFacts:
    """What a cut turn's record is made of: the session's person (their
    username), its client kind, its mode and the role it keeps when it was
    built below its person's (``cap``, "" for none). A close forgets all
    four, so they are read while the session is still held."""

    username: str = ""
    kind: str = ""
    mode: str = ""
    cap: str = ""


def session_facts(session_id: str) -> SessionFacts:
    """The session's facts as this process holds them now (memory only)."""
    ctx = get_session_security(session_id)
    return SessionFacts(username=getattr(ctx, "username", "") or "",
                        kind=get_session_client_type(session_id),
                        mode=recorded_session_mode(session_id),
                        cap=getattr(ctx, "role_cap", "") or "")


def register_session_state(session_id: str, permission_mode: str, security_context,
                           *, token_minted_at: int = 0) -> None:
    """Register a session's permission mode + security context.

    Every layer calls this BEFORE it spawns the session's process: the
    session JWT minted into that process's env derives its external claim
    from the registered context (``auth/session_token.py``), and the
    permission hook fails closed without one. A layer whose spawn fails
    calls :func:`cleanup_session_permission_state` so a replayed token never
    finds a live context for a session that never ran.

    ``token_minted_at`` is the ``iat`` of a token the builder minted before
    this registration (the config's, a wake's); a builder that mints
    nothing passes 0 and the registration instant is the floor, since every
    layer mint runs after it. The floor is set only for a session id nothing
    holds yet (:func:`session_is_held`): a re-warm of a live session keeps
    the running process's token valid.
    """
    start = session_closing.current_start(session_id)
    replaced = _registration_of(session_id) if start is not None else None
    if not _same_person(_session_security.get(session_id), security_context):
        # An Allow covers its tool for the person who gave it: a resumed
        # conversation that runs as another remembers none.
        _session_tool_allows.pop(session_id, None)
    if not session_is_held(session_id):
        _session_token_floor[session_id] = int(token_minted_at or time.time())
        # The word a terminal of this life starts in (a re-warm of a live
        # session keeps the running terminal's).
        _live_words[session_id] = terminal_mode(permission_mode)
        # A new life of the id: a replay mark of an earlier one is void, so
        # is the background work the stop kept for it, and so is the person
        # whose wake built it (a kept process re-adopted after a restart goes
        # through ``restore_session_state``, which keeps them).
        _built_for.pop(session_id, None)
        entry = _sessions.get(session_id)
        if entry is not None and any([entry.pop("recover_pending", False),
                                      entry.pop("background_kept", None)]):
            _save_sessions()
    _session_modes[session_id] = permission_mode
    _reloaded_state.pop(session_id, None)
    life = session_closing.new_life(session_id)
    if start is not None and replaced is not None:
        session_closing.registered(start, replaced["life"], life=life, replaced=replaced)
    if security_context is not None:
        set_session_security(session_id, security_context)  # persists mode + floor


def _registration_of(session_id: str) -> dict:
    """What a registration of ``session_id`` replaces."""
    allows = _session_tool_allows.get(session_id)
    return {"life": session_closing.life_of(session_id), "context": _session_security.get(session_id),
            "mode": _session_modes.get(session_id), "floor": _session_token_floor.get(session_id),
            "word": _live_words.get(session_id), "allows": set(allows) if allows is not None else None,
            "built_for": _built_for.get(session_id)}


def put_back_registration(start: session_closing.Start) -> None:
    """A start that registered and failed beside a record of the id: what its
    registration replaced is that record's again, while nobody registered
    after it. The secrets it put in their place too, while they are its own."""
    sid, was = start.session_id, start.replaced
    if was is None or start.life is None or session_closing.life_of(sid) is not start.life:
        # A later start registered over this one: what this one replaced is
        # that start's to put back.
        session_closing.hand_on(start)
        session_closing.put_back_life(sid, start)
        return
    tables: tuple[tuple[dict, str], ...] = (
        (_session_security, "context"), (_session_modes, "mode"), (_session_token_floor, "floor"),
        (_live_words, "word"), (_session_tool_allows, "allows"), (_built_for, "built_for"))
    for table, key in tables:
        if was[key] is None:
            table.pop(sid, None)
        else:
            table[sid] = was[key]
    secrets = was.get("secrets")
    if secrets is not None:
        from core.credentials import mcp_broker
        before, mine = secrets
        if mcp_broker.installed(sid) is mine:
            mcp_broker.reinstall(sid, before)
    session_closing.put_back_life(sid, start)
    if sid in _session_security or was["context"] is None:
        _save_session_security()


def _same_person(before, now) -> bool:
    """Two contexts act for one person (or both for the agent itself). With
    one of them unknown nothing proves it."""
    if before is None or now is None:
        return False
    return all(getattr(before, f, "") == getattr(now, f, "")
               for f in ("username", "external_channel", "external_id"))


def renew_life(session_id: str, permission_mode: str, token_minted_at: int = 0) -> None:
    """The process a start replaced has ended: its floor, its live word and
    whom it was built for were kept while it ran (``register_session_state``
    over a held id), and are the new life's from here."""
    _session_token_floor[session_id] = int(token_minted_at or time.time())
    _live_words[session_id] = terminal_mode(permission_mode or _session_modes.get(session_id, ""))
    _built_for.pop(session_id, None)
    if session_id in _session_security:
        _save_session_security()


def security_context_expired(session_id: str) -> bool:
    """Whether the session's context is older than the session-token TTL:
    the token its process carries has expired with it."""
    ts = _session_security_ts.get(session_id)
    return ts is not None and time.time() - ts > _SECURITY_TTL_S


def reloaded_state(session_id: str) -> tuple[str, int]:
    """The permission mode and token floor the security index kept for a
    session across a restart: ("", 0) when it kept none (an entry written
    before they were persisted, or no entry)."""
    return _reloaded_state.get(session_id, ("", 0))


def live_state(session_id: str) -> tuple[str, int]:
    """The permission mode and token floor this process holds for a session
    now: ("", 0) when it holds none. A session taken back in the same process
    (its record dropped when its machine came back after an expired grace)
    keeps these."""
    return _session_modes.get(session_id, ""), _session_token_floor.get(session_id, 0)


def drop_reloaded_contexts_of(username: str) -> list[str]:
    """Forget the person's reloaded contexts nothing holds yet: sessions the
    index kept across a restart whose machine has not reported them. A
    sign-out of the person (a sign out everywhere, a lowered platform role) reaches
    only held sessions through the closer; without this, such a session
    came back with its old token when the machine reported. A missing
    context is the record that it was closed: the re-adoption then ends the
    process on its machine. Returns the ids dropped."""
    if not username:
        return []
    dropped = [
        sid for sid, ctx in list(_session_security.items())
        if sid in _reloaded_state
        and getattr(ctx, "username", "") == username
        and not session_is_held(sid)
    ]
    for sid in dropped:
        cleanup_session_permission_state(sid)
    return dropped


def kept_unheld(agent: str) -> list[str]:
    """The sessions of a person's chats on ``agent`` that the index keeps
    placed on a machine and that nothing holds: their computer is away, or
    has not reported since a restart. Any thread."""
    return [
        sid for sid, ctx in list(_session_security.items())
        if getattr(ctx, "agent", "") == agent and getattr(ctx, "username", "")
        and not getattr(ctx, "is_external", False)
        and getattr(getattr(ctx, "placement", None), "is_remote", False)
        and get_session_client_type(sid) in (session_kind.DASHBOARD.name, "")
        and not session_is_held(sid)
    ]


def restore_session_state(session_id: str, permission_mode: str, token_floor: int) -> None:
    """A session its satellite kept across a restart, re-adopted: its mode as
    it was and the floor of the token its process carries (0 = no floor, as
    for an index written before floors were persisted). Called right before
    the registry insert: unlike :func:`register_session_state` it never sets
    the floor to "now", which would refuse the running process's own token.
    The context is the reloaded one; its load-time stamp is kept, so a
    restart never extends the index's prune window."""
    _session_modes[session_id] = permission_mode
    session_closing.new_life(session_id)
    if token_floor:
        _session_token_floor[session_id] = int(token_floor)
    else:
        _session_token_floor.pop(session_id, None)
    _reloaded_state.pop(session_id, None)
    if session_id in _session_security:
        _save_session_security()


def session_token_refusal(payload: dict) -> str:
    """Why a session token's session refuses it: ``"not live"`` when nothing
    holds or marks its id, ``"stale"`` when the id is held and the token was
    minted before the current life's floor; ``""`` when it is accepted. The
    comparison is skipped for a token without ``iat``, a session without a
    floor, and a session that is only closing, or only awaited from its
    machine, except a reloaded session in its re-adoption window: its token is
    compared with the floor the security index kept for its running process.
    A start in flight that registered is compared as a held session is: its
    floor is its own, and the new process's token is never older."""
    sid = payload.get("sid") or ""
    if not isinstance(sid, str) or not session_is_live(sid):
        return "not live"
    iat = payload.get("iat")
    if not isinstance(iat, int):
        return ""
    floor = _session_token_floor.get(sid)
    if floor is None:
        kept = _reloaded_state.get(sid, ("", 0))[1]
        return "stale" if kept and iat < kept else ""
    if iat >= floor or not (session_is_held(sid) or session_closing.start_in_flight(sid)):
        return ""
    return "stale"


def refresh_target_allow_full_fs(machine_id: str, allow_full_fs: bool) -> int:
    """Live-update cached ``allow_full_fs`` on every warm session targeting
    ``machine_id``. Returns the count updated.

    ``SecurityContext`` is frozen and baked at warmup, so a dashboard toggle
    of ``remote_machines.allow_full_fs`` would otherwise not take effect until
    the session re-warms. The satellite's own policy cache refreshes live via
    the ``policy_update`` WS message, but the PROXY-side gate (the primary one
    for Read/Write/Edit/Bash/MCP) reads this cached context. Swapping in an
    updated context makes the NEXT tool call on a live session honor the new
    policy — no re-warm needed. Disabling already fails safe via the
    satellite re-check; this closes the enabling case.
    """
    import dataclasses
    updated = 0
    for sid, ctx in list(_session_security.items()):
        if ctx.placement.machine_id != machine_id or not ctx.placement.offers_device_tools:
            continue
        if bool(ctx.placement.allow_full_fs) == bool(allow_full_fs):
            continue
        try:
            _session_security[sid] = dataclasses.replace(
                ctx, placement=dataclasses.replace(
                    ctx.placement, allow_full_fs=bool(allow_full_fs)),
            )
            updated += 1
        except Exception:
            logger.exception(
                "refresh_target_allow_full_fs failed for session %s", sid[:8],
            )
    if updated:
        _save_session_security()  # keep the persisted copy in sync with the toggle
    return updated


def refresh_target_device_grants(machine_id: str, device_grants: set) -> int:
    """Live-update cached ``target_device_grants`` on every warm session
    targeting ``machine_id``. Returns the count updated.

    Mirrors ``refresh_target_allow_full_fs``: ``SecurityContext`` is frozen and
    baked at warmup, so a dashboard toggle of ``remote_machines.device_grants``
    would otherwise not take effect until re-warm. The MCP is ALREADY attached
    for the session (the build-time gate ran at warmup), so a mid-session GRANT
    can't retroactively attach it; but a mid-session REVOKE swaps the context so
    the per-tool device-control gate (the auto-approve hook) stops honoring the
    capability on the next call. Only dashboard-chat sessions carry
    ``target_machine_id`` (task/meeting/phone contexts don't), so this matches
    ``allow_full_fs``'s live-refresh reach.
    """
    import dataclasses
    grants = set(device_grants or set())
    updated = 0
    for sid, ctx in list(_session_security.items()):
        if ctx.placement.machine_id != machine_id or not ctx.placement.offers_device_tools:
            continue
        if set(ctx.placement.device_grants) == grants:
            continue
        try:
            _session_security[sid] = dataclasses.replace(
                ctx, placement=dataclasses.replace(
                    ctx.placement, device_grants=set(grants)),
            )
            updated += 1
        except Exception:
            logger.exception(
                "refresh_target_device_grants failed for session %s", sid[:8],
            )
    if updated:
        _save_session_security()  # keep the persisted copy in sync with the toggle
    return updated


def is_meeting_session(session_id: str) -> bool:
    """Whether the session was started for a meeting (the orchestrator marks
    its record). Still true once its meeting mapping is gone."""
    return bool(_sessions.get(session_id, {}).get("is_meeting"))


def set_start_args(session_id: str, args: dict | None) -> None:
    """Record the arguments of a session's riding part (None drops them); written
    to the index with the next save of its security context, or now when it has one."""
    if args is None:
        _session_start_args.pop(session_id, None)
    else:
        _session_start_args[session_id] = args
    if session_id in _session_security:
        _save_session_security()


def get_start_args(session_id: str) -> dict | None:
    return _session_start_args.get(session_id)


def forget_gathered(session_id: str) -> None:
    """What a session's process gathered while it ran, forgotten at its close.
    Its waiting cards are released first (denied), so a close that races a
    prompt in flight strands neither its waiter nor its MCP pipe, and the
    badges it left are cleared (which takes both registries). The card a page
    would show again on its return to the id goes with them."""
    from core.events import pump_prompts
    resolve_session_permissions(session_id, approved=False)
    pump_prompts._pending_permissions.pop(session_id, None)
    clear_session_liveness(session_id, reason="session_closed")
    _built_for.pop(session_id, None)
    _session_terminal_ask.pop(session_id, None)
    _session_judged_calls.pop(session_id, None)
    _session_hook_activity.pop(session_id, None)
    _pre_plan_modes.pop(session_id, None)
    _review_paused.discard(session_id)
    _review_reentries.pop(session_id, None)
    _session_tool_allows.pop(session_id, None)
    _permission_emitters.pop(session_id, None)
    _meeting_session_info.pop(session_id, None)
    _subagent_registries.pop(session_id, None)
    # A dashboard's registration as the session's notification sink: a page
    # that runs a turn on the chat again registers under the id it adopts.
    _dashboard_notify_queues.pop(session_id, None)
    # The session's tool records and turn-end rounds (core/session/session_events).
    from core.session import key_rows, session_events
    session_events.cleanup_session(session_id)
    key_rows.forget_session(session_id)
    # The command check's slot for the session, and what its readings took.
    from core import check_pool
    check_pool.forget_session(session_id)
    # The session's tool jobs end with it (their program ends with it): out
    # of the index now, each ended with its line and its wake soon after.
    from services.tool_jobs import jobs as tool_jobs
    tool_jobs.session_forgotten(session_id)
    with contextlib.suppress(RuntimeError):  # no loop runs here
        asyncio.get_running_loop().call_soon(_end_docker_sessions, session_id)


def _end_docker_sessions(session_id: str) -> None:
    """The session's server sessions with the Docker tools end with it (the
    browser's pages close at once), unless another session of the id is there
    by now. Best-effort; never blocks teardown, never wakes a tool."""
    if not session_closing.alone(session_id):
        return
    with contextlib.suppress(Exception):
        from services.containers import door
        door.end_session(session_id)


def forget_started(session_id: str) -> bool:
    """The state a session's start registered: its context, its mode, its
    floor, its start's data, its secrets and the build it stood on (a build
    that waits is the next start's). True when the removed context named a
    machine (``forget_session`` waits for its removal on disk then)."""
    _session_modes.pop(session_id, None)
    _live_words.pop(session_id, None)
    removed = _session_security.pop(session_id, None)
    with _builds_lock:
        builds = _builds.get(session_id)
        if builds is not None:
            # A build that waits is the next start's.
            builds.running = None
            if builds.waiting is None:
                del _builds[session_id]
        _stale_handed.discard(session_id)
    _session_security_ts.pop(session_id, None)
    _session_token_floor.pop(session_id, None)
    _reloaded_state.pop(session_id, None)
    _session_start_args.pop(session_id, None)
    session_closing.forget_life(session_id)
    from core.session import start_context
    start_context.ended(session_id)
    if removed is not None:
        _save_session_security()  # drop from disk so a replayed JWT is denied
    _session_claude_dirs.pop(session_id, None)
    # Drop the session's brokered MCP secrets (in-memory only) so a
    # replayed capability token finds nothing after close. Late import keeps this
    # hub module free of core-package deps at load time.
    from core.credentials import mcp_broker
    mcp_broker.purge_session(session_id)
    placement = getattr(removed, "placement", None)
    return bool(placement is not None and placement.is_remote)


def cleanup_session_permission_state(session_id: str) -> bool:
    """Forget a session's state whole (``forget_gathered``, ``forget_started``,
    a build that waits). True when the removed context named a machine. A
    close calls ``forget_session``; a direct call is the one-door list's
    exception, with its reason."""
    forget_gathered(session_id)
    placed = forget_started(session_id)
    drop_waiting_build(session_id)
    return placed


def give_back_started(session_id: str, *, keep_slot: bool = False) -> None:
    """Everything a start registered under an id nobody owns any more: its
    state, its home, its seat and its slot (``session_closing.give_back``),
    and what a put-back left of a session closed meanwhile (its Allows,
    whom it was built for). No wait of the disk: the home goes behind the
    caller. ``keep_slot``: the caller holds the id's slot for a start under
    another id (``dead_session.retire``)."""
    from core import file_commit
    from core.concurrency import release_chat_slot
    from core.layers.codex import session_text
    from core.sandbox.session_config_dir import drop_unstarted_home
    from services.engines import pool_bindings, subscription_pool
    from services.mcp import tool_listing
    forget_gathered(session_id)
    forget_started(session_id)
    home = pool_bindings.bound_folder(session_id)
    if home:
        file_commit.behind(drop_unstarted_home, session_id, home, name="left_home_removal", key=session_id)
    subscription_pool.release_subscription(session_id)
    if not keep_slot:
        release_chat_slot(session_id)
    session_text.forget(session_id)
    tool_listing.drop_listed(session_id)


session_closing.on_give_back(give_back_started)


def forget_parts(session_id: str, record: object | None = None, ctx=None) -> bool:
    """A close's forgetting, each part while it is the closed session's
    (``session_closing``): what its process gathered, the files it pulled and
    its relocated outputs (``ctx`` names their place) included, then what its
    start registered. What is another's is left to it. True when the removed
    context named a machine."""
    if session_closing.alone(session_id, record):
        forget_files_gathered(session_id, ctx)
        forget_gathered(session_id)
    if session_closing.free(session_id, record):
        return forget_started(session_id)
    session_closing.leave_to_starts(session_id)
    return False


async def forget_closed(session_id: str, record: object | None = None, ctx=None) -> None:
    """``forget_parts``, its removal on disk before this returns when the
    context named a machine."""
    if forget_parts(session_id, record, ctx):
        await security_index_written()


async def reap(session_id: str, close: Callable[[str], Awaitable[object]]) -> None:
    """An idle reaper's close of one session whose record it took out: what
    the session kept by its id, its chat slot and its subscription seat go
    whatever ``close`` does, while nobody else owns them, and a close that
    raises is logged, never ending the reaper's batch. Nothing held the id
    between the record's removal and here, so a start that began in between
    keeps all of it, what ``close`` would end by the id included."""
    ctx = get_session_security(session_id)
    with session_closing.closing(session_id):
        placed = False
        try:
            if session_closing.free(session_id):
                await close(session_id)
        except Exception:  # one session's close must not leak its seat nor end the batch
            logger.exception("Reaping session %s: the close failed", session_id[:8])
        finally:
            try:
                placed = forget_parts(session_id, None, ctx)
            finally:
                session_closing.release_held(session_id)
        if placed:
            await security_index_written()


def forget_failed_start(start: session_closing.Start, *, held: bool) -> bool:
    """A start that registered and failed gives up its state, when nobody
    else owns it. Beside a record of the id (``held`` at its first line, or
    found now) what its registration replaced is that record's again; with
    another start in flight, it is left to that. True when the removed
    context named a machine, whose removal on disk a caller may wait for. No
    wait here: a cancel never awaits."""
    sid = start.session_id
    if not start.registered:
        return False
    if held or session_closing.records(sid):
        # A record of the id: one held when the start began, or one an earlier
        # start inserted while this one ran.
        put_back_registration(start)
        return False
    if not session_closing.free(sid, start=start):
        session_closing.leave_to_starts(sid)
        return False
    if session_closing.alone(sid):
        forget_gathered(sid)
    return forget_started(sid)


def forget_files_gathered(session_id: str, ctx) -> None:
    """The files a session's tools left for it alone: what it pulled from a
    machine, and the outputs kept per session (under its agent's workspace,
    by ``ctx``). Off the loop, and the next start of the id waits for both."""
    try:
        from core.remote import remote_file_flow
        remote_file_flow.cleanup_session(session_id)
    except Exception:  # noqa: BLE001  # a cache's purge must not stop a close
        logger.warning("the pulled files of %s were not purged", session_id[:8], exc_info=True)
    if ctx is None:
        return
    try:
        from services.mcp import mcp_output_relocation
        mcp_output_relocation.cleanup_session(session_id, ctx.agent, ctx.username)
    except Exception:  # noqa: BLE001  # an output folder's purge must not stop a close
        logger.warning("the relocated outputs of %s were not purged", session_id[:8], exc_info=True)


async def forget_session(session_id: str) -> None:
    """Forget a closed session (``cleanup_session_permission_state``). When
    its context named a machine, wait off the loop for its removal to reach
    the disk: after a crash, that machine's report must find no record. The
    wait follows the context, not the engine. A context that names no machine
    never waits. A Direct LLM session and an app button's tool manager are
    built on the compute machine's placement, so their forgets wait too,
    though no machine reports them."""
    if cleanup_session_permission_state(session_id):
        await security_index_written()


