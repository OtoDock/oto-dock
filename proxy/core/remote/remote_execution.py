"""RemoteExecutionLayer — routes CLI and Codex sessions to satellite daemons.

This layer implements the ExecutionLayer ABC by delegating subprocess management
to a connected satellite daemon over WebSocket. Raw events from the satellite
are translated to CommonEvent using the same translators as local sessions.

The layer is composed from sibling mixins, one per concern:
``remote_session_start`` (capacity, provisioning, sync, spawn),
``remote_start_payload`` (the satellite's start payload), ``remote_turn``
(send, stream, settle, stop), ``remote_abort`` (soft interrupt, watchdog,
hard kill), ``remote_resume`` (adopt, resume, liveness),
``remote_bg_commands`` (between-turns queue reads) and
``remote_workspace_sync``. ``remote_session_info`` holds the per-session
record and ``remote_reaper`` the idle reaper. This module keeps the control
surface (close, permissions, model and mode changes, steer, compact, the
liveness and lock accessors) and re-exports the names importers and tests
take from here.

The layer is a PLACEMENT, not an engine: a session here still runs one of
the registered engines on the satellite, and everything engine-specific —
the payload keys, the translators, the frames, the resume probe — is that
engine's ``RemoteEngineAdapter`` (``core/layers/<x>/remote.py``), reached
through ``_adapter(info)``. Nothing in this package names an engine.
"""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from core import file_commit, placement
from core.background import spawn
from core.execution_layer import SOUND_ENGINE, ExecutionLayer, LayerCapabilities
from core.permission_modes import AUTO_REVIEW_MODE, PLAN_MODE
from core.remote.satellite_connection import SatelliteConnectionManager
from core.remote.tunnel_state import session_port_moved
from core.session import session_closing
from core.session.session_state import (
    clear_starting,
    forget_closed,
    forget_parts,
    get_session_mode,
    get_session_security,
    mark_closing,
    recorded_session_mode,
    resolve_permission,
    set_session_mode,
)

logger = logging.getLogger("remote-layer")


def get_remote_layer():
    """Accessor for other modules that need the RemoteExecutionLayer
    singleton without triggering a circular import. Delegates to
    session_manager's lazy initializer.
    """
    from core.session.session_manager import _get_remote_layer
    return _get_remote_layer()


from core.remote.remote_abort import RemoteAbortMixin
from core.remote.remote_bg_commands import RemoteBgCommandsMixin
from core.remote.remote_reaper import (  # noqa: F401
    _idle_session_has_pending_work,
    reap_idle_remote_sessions,
)
from core.remote.remote_resume import RemoteResumeMixin
from core.remote.remote_session_info import RemoteSessionInfo
from core.remote.remote_session_start import (  # noqa: F401
    RemoteSessionStartMixin,
    _machine_sync_role,
)
from core.remote.remote_start_payload import RemoteStartPayloadMixin
from core.remote.remote_turn import RemoteTurnMixin
from core.remote.remote_workspace_sync import (  # noqa: F401
    _DEFER_PULL_MIN_BYTES,
    RemoteWorkspaceSyncMixin,
    _partition_deferred_pulls,
)


class RemoteExecutionLayer(
    RemoteSessionStartMixin,
    RemoteStartPayloadMixin,
    RemoteTurnMixin,
    RemoteAbortMixin,
    RemoteResumeMixin,
    RemoteBgCommandsMixin,
    RemoteWorkspaceSyncMixin,
    ExecutionLayer,
):
    """Routes sessions to satellite daemons via WebSocket.

    Every engine with a remote adapter (``runtime.supports_remote_execution``)
    runs here; Direct LLM is always handled locally and never routes through
    this layer.
    """

    def __init__(self, connection_manager: SatelliteConnectionManager):
        self._cm = connection_manager
        self._sessions: dict[str, RemoteSessionInfo] = {}
        connection_manager.set_line_listener(self._line_arrived)
        # Session ids a start is spawning now: a connect report naming one
        # (the satellite's previous process of that id) leaves it to the start.
        self._spawning: set[str] = set()
        # Background deferred-pull tasks: held so create_task'd coroutines
        # aren't GC'd mid-flight; each removes itself on completion.
        self._deferred_sync_tasks: set[asyncio.Task] = set()

    @staticmethod
    def _adapter(info: RemoteSessionInfo):
        """The remote adapter of the engine ``info``'s session runs — every
        per-engine question about a session goes through it."""
        from core.session.session_manager import get_layer_by_path
        adapter = get_layer_by_path(info.execution_path).remote_adapter()
        if adapter is None:
            raise RuntimeError(f"{info.execution_path} has no remote adapter")
        return adapter

    def is_spawning(self, session_id: str) -> bool:
        return session_id in self._spawning

    async def _insert_session(self, info: RemoteSessionInfo, *, token_minted_at: int = 0) -> None:
        """Hold ``info`` as its session's record. A record already held under
        the id (a re-warm of a live session, a session adopted while this
        start ran) has its engine state ended first: its router reads a queue
        nothing feeds any more. Its process ends, so its token's floor is
        renewed to the new start's mint (``token_minted_at``). A live
        terminal of the id declines it (``SessionHeld``)."""
        prior = self._sessions.get(info.session_id)
        if prior is not None and prior is not info:
            try:
                await self._adapter(prior).close_state(prior)
            except Exception:
                logger.exception("Insert of %s: the replaced record's state did not close",
                                 info.session_id[:8])
        if session_closing.terminal_holds(info.session_id):
            # One live record per id: a terminal of the id registered while
            # this start ran. The look is the last step before the write; the
            # start's undo ends its process and its queue.
            try:
                await self._adapter(info).close_state(info)
            except Exception:
                logger.exception("Insert of %s: the declined record's state did not close",
                                 info.session_id[:8])
            from core.session.dead_session import SessionHeld
            raise SessionHeld(info.session_id)
        self._sessions[info.session_id] = info
        if prior is not None and prior is not info:
            from core.session import session_state
            session_state.renew_life(info.session_id, info.mode, token_minted_at)
        if prior is not None and prior is not info and prior.machine_id != info.machine_id:
            # The program ends a stale object of the id at its own new start.
            # On another machine no record names the process any more.
            spawn(self.close_unadopted(prior.machine_id, info.session_id, prior.incarnation),
                  name="close_replaced", owner="remote_execution")

    # --- ExecutionLayer interface: control surface ---

    async def close_unadopted(self, machine_id: str, session_id: str,
                              incarnation: str = "") -> None:
        """End a process a satellite reported after a restart that the
        platform does not take back (closed on purpose, or placed on another
        machine), or that a start or an insert left with no record. Only the
        satellite's process: nothing of the session's state here is touched,
        since it may belong to the session on its own machine.
        ``incarnation`` (the report's, or the start's ack's) makes the
        satellite close only that object, never one a later start put under
        the id."""
        frame = {"type": "close_session", "session_id": session_id}
        if incarnation:
            frame["incarnation"] = incarnation
        try:
            await self._cm.send_command(machine_id, frame, timeout=15.0)
        except Exception as e:  # noqa: BLE001  # closing an unadopted process on a satellite that may be gone
            logger.warning("Remote close of unadopted %s failed: %s", session_id[:8], e)

    async def close_session(self, session_id: str) -> None:
        info = self._sessions.pop(session_id, None)
        if not info:
            return
        # A start of this id waits for the lines below. One that went on
        # beside them (a close past its bound), or was in flight before, owns
        # what is kept by the id: each step asks (``session_closing``).
        with session_closing.closing(session_id):
            await self._close_popped(session_id, info)

    async def _close_popped(self, session_id: str, info: RemoteSessionInfo) -> None:
        """The close of a record already taken out of the registry. Whatever
        fails on the way, the seat and the slot go back, and a close its
        caller cut forgets what is kept by the id as its own end would: the
        machine's next report never takes the session back."""
        ctx = get_session_security(session_id)   # the outputs' place, read while it is the session's
        try:
            await self._close_steps(session_id, info, ctx)
        except BaseException:
            forget_parts(session_id, info, ctx)
            raise
        finally:
            session_closing.release_held(session_id, info)

    async def _close_steps(self, session_id: str, info: RemoteSessionInfo, ctx) -> None:
        if session_closing.alone(session_id, info):
            await self.release_prompt_before_close(session_id, info)
        mark_closing(session_id)
        clear_starting(session_id)
        info.alive = False
        # The engine's per-session state goes first — BEFORE the event queue
        # is removed (a Codex router is that queue's sole consumer), so nothing
        # is left waiting on an orphaned queue and every still-pending
        # background sub-agent and terminal is resolved.
        await self._adapter(info).close_state(info)
        await self._end_process(session_id, info)
        # Keep the cached heartbeat count roughly honest between heartbeats —
        # the capacity pre-check + eviction loop read it (see
        # debit_reported_session).
        self._cm.debit_reported_session(info.machine_id)
        later = self._sessions.get(session_id)
        if not session_closing.queue_is_a_starts(session_id) and (
                later is None or later.machine_id != info.machine_id):
            self._cm.remove_session_queue(info.machine_id, session_id)
        # The context's removal is on disk before the close goes on: a crash
        # after the close never lets this machine's report take it back.
        await forget_closed(session_id, info, ctx)
        if info.prompt_file:
            # The compute session's own prompt file: another session of the
            # folder keeps its own. Removed beneath its root, never by path.
            with contextlib.suppress(OSError):
                await file_commit.run_in("session-homes", self._drop_prompt_file, session_id, info)
        from core.sandbox.session_config_dir import close_session_home
        await file_commit.run_in("session-homes", close_session_home, session_id)
        await session_closing.end_strangers(session_id, info)

    @staticmethod
    def _drop_prompt_file(session_id: str, info: RemoteSessionInfo) -> None:
        from core.layers.cli.spawn import remove_prompt_file
        if session_closing.free(session_id, info):
            remove_prompt_file(info.prompt_file)

    async def _end_process(self, session_id: str, info: RemoteSessionInfo) -> None:
        """The close frame of a record: it names the object the machine
        started, so a later start's under the id is never ended by it. A record
        that names none closes by the id, and only while no later record or
        start of the id may be what the machine holds."""
        frame = {"type": "close_session", "session_id": session_id}
        if info.incarnation:
            frame["incarnation"] = info.incarnation
        elif session_id in self._sessions or session_closing.start_in_flight(session_id):
            return
        try:
            await self._cm.send_command(info.machine_id, frame, timeout=15.0)
        except Exception as e:  # noqa: BLE001  # the satellite close must not skip the slot release below
            logger.warning("Remote close failed: %s", e)

    async def respond_permission(
        self, session_id: str, request_id: str, approved: bool,
    ) -> None:
        """Answer a permission prompt.

        Hook-based permissions (default): the hook script on the satellite
        is blocking on an HTTP call to the proxy; resolve_permission unblocks
        it locally — no satellite round-trip needed.

        Native CLI permissions (use_native_permissions=True): the CLI
        emitted a ``control_request.can_use_tool`` on its stdout and is
        waiting for a ``control_response`` on stdin. We forward it through
        the satellite.
        """
        # Hook-based path always works (harmless if no hook is waiting).
        resolve_permission(request_id, approved)

        # Native-permission path: forward control_response to satellite stdin.
        info = self._sessions.get(session_id)
        if info and info.use_native_permissions:
            await self._cm.send_fire_and_forget(info.machine_id, {
                "type": "control_response",
                "session_id": session_id,
                "request_id": request_id,
                "approved": approved,
            })

    async def answer_engine_prompt(
        self, session_id: str, request_id: str, approved: bool, tool_input: dict,
    ) -> None:
        """The satellite writes the answer into the CLI's stdin as given:
        ``response`` carries it in the shape the CLI parses. An allow that
        moves the CLI to another mode (a plan's exit) is what the engine
        runs from then on (``info.mode``)."""
        info = self._sessions.get(session_id)
        if info is None:
            return
        from core.session.engine_prompts import answer_frame, mode_the_answer_sets
        moves_to = mode_the_answer_sets(request_id) if approved else ""
        await self._cm.send_fire_and_forget(info.machine_id, {
            "type": "control_response",
            "session_id": session_id,
            "request_id": request_id,
            "approved": approved,
            "response": answer_frame(request_id, approved, tool_input)["response"],
        })
        if moves_to:
            info.mode = moves_to

    async def change_model(self, session_id: str, model: str) -> None:
        """The model change reaches the satellite in the engine's shape
        (``RemoteEngineAdapter.control_request``): Claude's stdin control
        frame, Codex's per-turn override on the next ``turn/start``."""
        info = self._sessions.get(session_id)
        if not info:
            return
        info.model = model
        await self._adapter(info).control_request(
            info, self._cm, "set_model", model=model,
        )

    async def change_mode(self, session_id: str, mode: str) -> None:
        """The proxy-side gate verdict follows the new mode at once
        (``set_session_mode``). The engine's own mode reaches the satellite
        in the engine's shape (Claude's stdin control frame; Codex's sandbox
        mode, which its satellite twin re-derives approvalPolicy from and
        rebuilds the per-turn sandboxPolicy with) at once, unless a reply runs
        on an engine that cannot take it then (``takes_mode_during_reply``),
        or on an engine in Plan (sent it, or entered by its own tool) or whose
        mode is not known (a session taken back): an engine leaves Plan only
        with the plan's own answer or at its next reply, so a refused plan's
        edits stay out of the reply that refused it. Held, it is sent at the
        next reply's start (``sync_engine_mode``)."""
        info = self._sessions.get(session_id)
        if not info:
            return
        set_session_mode(session_id, mode)
        adapter = self._adapter(info)
        if info.turn_active and (not adapter.takes_mode_during_reply
                                 or info.mode in ("", PLAN_MODE)):
            logger.info("Remote session %s: mode %s held for the next reply (the engine runs %s)",
                        session_id[:8], mode, info.mode or "an unknown mode")
            return
        info.mode = mode
        logger.info("Remote session %s: mode %s sent to the engine", session_id[:8], mode)
        await adapter.control_request(info, self._cm, "set_permission_mode", mode=mode)

    async def sync_engine_mode(self, info: RemoteSessionInfo) -> None:
        """At a reply's start: the engine is sent the session's recorded mode
        when it runs another (a pick held during a reply, a refused plan, a
        session taken back after a restart). Every start records its mode, so
        a task's or a call's reply finds the mode it started in and is sent
        nothing; a session that records none is left as it started."""
        recorded = recorded_session_mode(info.session_id)
        if not recorded or recorded == info.mode:
            return
        logger.info("Remote session %s: mode %s sent at the reply's start (the engine ran %s)",
                    info.session_id[:8], recorded, info.mode or "an unknown mode")
        info.mode = recorded
        await self._adapter(info).control_request(info, self._cm, "set_permission_mode", mode=recorded)

    async def reenter_review(self, session_id: str) -> bool:
        """The engine's review re-entered on the satellite while the session
        is still in Auto; the platform's mode and the session record are not
        written (a person's change made meanwhile stands)."""
        info = self._sessions.get(session_id)
        if not info or get_session_mode(session_id) != AUTO_REVIEW_MODE:
            return False
        return await self._adapter(info).reenter_review(info, self._cm)

    async def send_control_request(
        self, session_id: str, subtype: str, **kwargs,
    ) -> dict:
        """A queued control request flushed after a streaming turn. The two
        subtypes the dashboard queues go through ``change_model`` /
        ``change_mode`` so the session record (and the proxy-side mode the
        plan card and the gate read) stay in step; anything else is the
        engine's to forward or ignore."""
        info = self._sessions.get(session_id)
        if not info:
            return {}
        if subtype == "set_model":
            await self.change_model(session_id, kwargs.get("model", ""))
        elif subtype == "set_permission_mode":
            await self.change_mode(session_id, kwargs.get("mode", ""))
        else:
            await self._adapter(info).control_request(info, self._cm, subtype, **kwargs)
        return {}

    @property
    def capabilities(self) -> LayerCapabilities:
        """The PLACEMENT's descriptor, not an engine's: remote is where a
        session runs, the engine is still claude-code-cli or codex-cli on the
        satellite. Every flat flag reads True ("the placement forbids
        nothing"); the typed groups are defaults. Shared code that has a
        session in hand asks ``capabilities_for(session_id)`` and gets the
        engine's real descriptor — never these flags for an engine's facts."""
        return LayerCapabilities(
            name="remote",
            display_name="Remote Execution",
            supports_resume=True,
            supports_permissions=True,
            supports_plan_mode=True,
            supports_todos=True,
            supports_subagents=True,
            supports_control_commands=True,
            supports_mcps=True,
        )

    def capabilities_for(self, session_id: str) -> LayerCapabilities:
        """The descriptor of the engine ``session_id`` runs on its satellite:
        a headless session's from its record, a remote INTERACTIVE session's
        (no record — it lives in ``interactive_session``) from that registry;
        the placement descriptor for a session this layer does not hold."""
        from core.session.session_manager import capabilities_for_path
        info = self._sessions.get(session_id)
        if info is not None:
            return capabilities_for_path(info.execution_path)
        from core.session import interactive_session
        isess = interactive_session.get(session_id) if session_id else None
        if isess is not None:
            return capabilities_for_path(isess.execution_path)
        return self.capabilities

    def owns_session(self, session_id: str) -> bool:
        return session_id in self._sessions

    def record_of(self, session_id: str) -> object | None:
        return self._sessions.get(session_id)

    def canonical_tool_name(self, session_id: str, native: str) -> str:
        """The engine behind the session answers (a placement has no tool
        names of its own); identity for a session this layer does not hold."""
        caps = self.capabilities_for(session_id)
        if caps is self.capabilities:
            return native
        from core.session.session_manager import get_layer_by_path
        return get_layer_by_path(caps.name).canonical_tool_name(session_id, native)

    def local_session_ids(self) -> list[str]:
        """Remote sessions are the satellite's processes, not ours — but the
        session RECORDS are held here, and every caller that asks "which
        sessions does this layer know about" means those records (liveness
        gates, the token-confinement check, the lane wedge sweep)."""
        return list(self._sessions)

    def machine_of_session(self, session_id: str) -> str:
        """The machine a held session is on, ``""`` for an id this layer does
        not hold: one key read, safe from a worker thread."""
        info = self._sessions.get(session_id)
        return getattr(info, "machine_id", "") or "" if info is not None else ""

    def session_ids_on(self, machine_id: str) -> list[str]:
        """The session records this layer holds on one machine."""
        return [sid for sid, info in self._sessions.items() if info.machine_id == machine_id]

    async def get_session(self, session_id: str):
        return self._sessions.get(session_id)

    async def is_session_alive(self, session_id: str) -> bool:
        return self.holds_alive(session_id)

    def holds_alive(self, session_id: str) -> bool:
        """``is_session_alive`` without an await, for admission's check of a
        start on a paired machine (``core/concurrency_paired.live``)."""
        info = self._sessions.get(session_id)
        if not info:
            return False
        # cli_dead → the persistent CLI subprocess crashed/was aborted but the
        # entry isn't reaped yet; report not-alive so callers don't reuse it.
        # A session started on a local link port its machine no longer serves
        # cannot reach the platform: not alive either (its next message
        # resumes it on the live port).
        return (
            info.alive
            and not info.cli_dead
            and self._cm.is_connected(info.machine_id)
            and not session_port_moved(info, self._cm)
        )

    def moved_port_idle_sessions(self, machine_id: str) -> list[str]:
        """The idle sessions on a machine started on a local link port it no
        longer serves (``tunnel_state``). A session mid-turn finishes first."""
        return [
            sid for sid, info in self._sessions.items()
            if info.machine_id == machine_id and info.alive and not info.turn_active
            and session_port_moved(info, self._cm)
        ]

    async def retire_moved_port_sessions(self, machine_id: str) -> None:
        """Close them, as the capacity eviction does: each resumes with its
        context at its next message, on the live port."""
        for sid in self.moved_port_idle_sessions(machine_id):
            info = self._sessions.get(sid)
            if info is None or info.turn_active:
                continue
            logger.info(
                "Remote session %s: started on %s's old local link port %d; "
                "closed, it resumes at its next message",
                sid[:8], placement.log_id(machine_id), info.tunnel_port,
            )
            await self.close_session(sid)

    @asynccontextmanager
    async def session_lock(self, session_id: str):
        info = self._sessions.get(session_id)
        if info:
            async with info.lock:
                yield
        else:
            yield

    async def steer(self, session_id: str, text: str) -> bool:
        """Mid-turn steering for a REMOTE headless session — the engine's
        satellite frame (``RemoteEngineAdapter.steer``: Codex's
        ``codex_steer``, Claude's ``steer_turn``). False takes the caller's
        queue fallback; the accept is strict (exactly-once)."""
        info = self._sessions.get(session_id)
        if not info or not text:
            return False
        from core.session.start_context import fence_turn
        return await self._adapter(info).steer(info, self._cm, fence_turn(text))

    def hears_recording(self, session_id: str, files: list[dict]) -> bool:
        """The engine's own answer for a REMOTE headless session
        (``RemoteEngineAdapter.hears_recording``); a session this layer does
        not hold hears nothing."""
        info = self._sessions.get(session_id)
        if not info or not files:
            return False
        return self._adapter(info).hears_recording(info, files)

    async def sound_refusal(self, session_id: str) -> str:
        """The engine's own answer for a REMOTE headless session
        (``RemoteEngineAdapter.sound_refusal``); a session this layer does
        not hold takes no sound."""
        info = self._sessions.get(session_id)
        if not info:
            return SOUND_ENGINE
        return await self._adapter(info).sound_refusal(info)

    async def compact(self, session_id: str) -> dict | None:
        """Manual context compaction for a REMOTE headless session — the
        engine's satellite frame, when it has one (``RemoteEngineAdapter.compact``)."""
        info = self._sessions.get(session_id)
        if not info:
            return None
        return await self._adapter(info).compact(info, self._cm)


# The MCP config-rewriting functions live in remote_mcp_rewrite.py; the payload
# builders in remote_start_payload.py call them by bare name, and they are
# re-exported here so tests that import them from core.remote.remote_execution
# keep working. Tests that MONKEYPATCH the internally-called ones
# (_resolve_satellite_mcp_path_info / _rewrite_stdio_paths / _rewrite_env_for_remote)
# must patch core.remote.remote_mcp_rewrite instead.
from core.remote.remote_mcp_rewrite import (  # noqa: F401
    _REMOTE_MCP_STARTUP_FLOOR,
    _REMOTE_MCP_STARTUP_OVERRIDES,
    _resolve_satellite_mcp_path_info,
    _rewrite_env_for_remote,
    _rewrite_mcp_json_for_remote,
    _rewrite_mcp_toml_for_remote,
    _rewrite_stdio_paths,
    _strip_toml_mcp_sections,
)
