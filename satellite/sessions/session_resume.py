"""A headless session across a platform restart: whether a session resumes, which ones
are alive, the turn a restarted platform re-adopts and the stream it resumes, with the
forwarding paused while it does, and whether a session's process still runs."""

import asyncio
import logging
from typing import TYPE_CHECKING

from .._vendored import layout
from ..engines import ENGINES
from .resume_probe import _probe_session_file
from .terminals import TerminalsMixin

if TYPE_CHECKING:
    from ..transport.ws_client import SatelliteWSClient

logger = logging.getLogger("satellite")


class SessionResumeMixin(TerminalsMixin):
    """Resume checks, the forward's pause, and the sessions a computer still runs."""

    async def check_session_resumable(
        self, msg: dict, ws: "SatelliteWSClient",
    ) -> None:
        """Read the CLI session JSONL on disk; reply whether ``--resume`` would work.

        After an abort the satellite's CLI subprocess exits but the
        ``.claude/projects/<hash>/<session_id>.jsonl`` file claude-code
        wrote during the turn remains on disk. The proxy's
        ``RemoteExecutionLayer.can_resume_session`` calls this RPC to
        decide between (a) issuing ``start_session(resume=True)`` so the
        new subprocess loads conversation history, and (b) creating a
        fresh session (which would drop chat memory entirely).

        ``resumable: true`` iff the JSONL exists AND contains at least one
        user message, the contract of
        ``proxy/core/layers/cli/layer.py::can_resume_session``. A ``false``
        carries ``reason`` (``missing``, ``empty``, ``unreadable``: a
        definite answer, the chat takes a fresh session). A read the
        machine could not finish (memory, I/O) is ``status: error``: the
        platform asks again instead of taking the fresh branch. The file
        is read line by line in a worker thread (``_probe_session_file``):
        a transcript of any size costs one line of memory and never holds
        the loop that serves every frame.
        """
        command_id = msg.get("command_id", "")
        session_id = msg.get("session_id", "")
        agent_slug = msg.get("agent_slug", "")
        username = msg.get("username", "")

        resumable, reason, lines = False, "missing", 0
        from ..host import auth_paths
        from . import session_move as _mv
        if not (auth_paths.is_safe_slug(agent_slug) and session_id
                and _mv.is_safe_username(session_id) and _mv.is_safe_username(username)):
            # Joined into a path below: a frame naming another place is
            # answered as a missing session, never looked up.
            if agent_slug or session_id:
                logger.warning("check_session_resumable refused an unsafe name (slug=%r)",
                               agent_slug[:64])
            agent_slug = session_id = ""
        if agent_slug and session_id:
            # Mirror the proxy-side path derivation: per-user agent dirs
            # win over the shared workspace .claude/ for sessions that ran
            # under a logged-in user.
            try:
                resumable, reason, lines = await asyncio.to_thread(
                    _probe_session_file, self.config.agents_dir / agent_slug,
                    f"{layout.scope_root(username)}/.claude", session_id,
                )
            except OSError as e:
                logger.warning(
                    "check_session_resumable could not read for %s: %s",
                    session_id[:8], e,
                )
                await ws.enqueue_send({
                    "type": "ack",
                    "command_id": command_id,
                    "status": "error",
                    "error": f"{type(e).__name__}: {e}",
                })
                return
        logger.info(
            "resume probe for %s: %s (%d lines read)",
            session_id[:8] if session_id else "?",
            "resumable" if resumable else reason, lines,
        )
        ack = {
            "type": "ack",
            "command_id": command_id,
            "status": "ok",
            "resumable": resumable,
        }
        if reason:
            ack["reason"] = reason
        await ws.enqueue_send(ack)

    async def _wait_forward_unpaused(self, session_id: str) -> None:
        """Park the live CLI forwarder while a replay is being enqueued so the
        wire order stays strictly [replay][live]. Events keep landing in the
        retention buffer meanwhile (append happens before this wait), so the
        replay snapshot covers them; the proxy dedupes any overlap by _seq.
        A second replay that starts as the first ends parks it again."""
        while (paused := self.forward_paused.get(session_id)) is not None:
            await paused.wait()

    def _release_forward(self, session_id: str) -> None:
        """End a replay's pause: the parked forwarders go on."""
        paused = self.forward_paused.pop(session_id, None)
        if paused is not None:
            paused.set()

    def headless_sessions_alive(self) -> list[dict]:
        """Live headless sessions of the engines whose turns a restarted proxy
        re-adopts (``turn_replay``), with their turn state — reported post-auth
        (mirrors pty_alive) so the proxy re-adopts in-flight turns instead of
        failing them blind. An engine without turn replay is not reported —
        its resume handle already covers next-turn continuity."""
        out = []
        for sid, session in self.sessions.items():
            if not self.replays_turns(session.execution_path):
                continue
            if not session.is_alive:
                continue
            state = self.turn_state.get(sid) or {}
            buffer = self.turn_buffers.get(sid)
            config = getattr(session, "config", None)
            config = config if isinstance(config, dict) else {}
            out.append({
                "session_id": sid,
                "execution_path": session.execution_path,
                "agent_slug": getattr(session, "agent_slug", ""),
                "turn_active": bool(state.get("active")),
                "incarnation": getattr(session, "incarnation", "") or "",
                "command_id": state.get("command_id", ""),
                "buffered_events": len(buffer) if buffer is not None else 0,
                "use_native_permissions": bool(config.get("use_native_permissions", False)),
                # What an adoption needs beside the turn (0.5.171): the
                # thread to resume, the model and the tools the session runs.
                "resume_handle": getattr(session, "resume_handle", "") or "",
                "model": config.get("model", "") or "",
                "mcp_servers": list(getattr(session, "mcp_server_names", None) or []),
            })
        return out

    def replays_turns(self, execution_path: str) -> bool:
        """Whether a live session of this engine is listed in ``sessions``:
        its turn is kept here and the platform signed in says it replays
        it. Everything else is in ``other_sessions``."""
        engine = ENGINES.get(execution_path)
        return bool(engine is not None and engine.turn_replay
                    and execution_path in self.replays_turns_of)

    async def resume_session_stream(
        self, msg: dict, ws: "SatelliteWSClient",
    ) -> None:
        """Replay the retained turn buffer to a re-adopting (restarted) proxy.

        The live forwarder is paused for the duration so the frames arrive
        strictly [begin][replay][live]; a buffered `_turn_sentinel` closes a
        finished-during-outage turn via a trailing turn_ended frame."""
        session_id = msg.get("session_id", "")
        state = self.turn_state.get(session_id) or {}
        buffer = self.turn_buffers.get(session_id)
        # The engine the session runs: the live session's, else what the turn
        # state recorded at turn start (a replay may outlive the session object).
        session = self.sessions.get(session_id)
        execution_path = (
            session.execution_path if session is not None
            else state.get("execution_path", "")
        )
        self.forward_paused.setdefault(session_id, asyncio.Event())
        try:
            events = list(buffer) if buffer is not None else []
            truncated = bool(
                events and state.get("start_seq")
                and events[0].get("_seq", 0) > state["start_seq"]
            )
            await ws.enqueue_send({
                "type": "session_event",
                "session_id": session_id,
                "execution_path": execution_path,
                "event": {"type": "_resume_replay_begin",
                          "truncated": truncated,
                          "count": len(events)},
            })
            ended_command = ""
            for i, ev in enumerate(events):
                if ev.get("type") == "_turn_sentinel":
                    ended_command = ev.get("command_id", "")
                    continue
                await ws.enqueue_send({
                    "type": "session_event",
                    "session_id": session_id,
                    "execution_path": execution_path,
                    "event": ev,
                })
                if i % 100 == 99:
                    # Let the writer drain — a 2000-event burst must not
                    # starve acks/heartbeats (control-first mitigates, but
                    # yield anyway).
                    await asyncio.sleep(0)
            if ended_command:
                await ws.enqueue_send({
                    "type": "turn_ended",
                    "session_id": session_id,
                    "command_id": ended_command,
                })
            logger.info(
                "Replayed %d buffered event(s) for session %s "
                "(truncated=%s, ended=%s)",
                len(events), session_id[:8], truncated, bool(ended_command),
            )
        finally:
            self._release_forward(session_id)

    async def check_session_process(
        self, msg: dict, ws: "SatelliteWSClient",
    ) -> None:
        """Liveness probe for a headless session's subprocess.

        The proxy's stall-reap consults this before killing a turn that has
        gone event-silent: a live CLI with a quiet stream is a network stall
        or a long quiet tool run, not a death (the Mode D incident). Absent
        session → alive=False (nothing to preserve)."""
        session = self.sessions.get(msg.get("session_id", ""))
        await ws.enqueue_send({
            "type": "ack",
            "command_id": msg.get("command_id", ""),
            "status": "ok",
            "alive": bool(session is not None and session.is_alive),
        })
