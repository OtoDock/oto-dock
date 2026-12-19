"""A session's terminal on this machine: open, input, resize, inject, the transcript ack,
close and a dead terminal's cleanup, and the local ``otodock`` connection attached to it."""

import base64
import logging
from typing import TYPE_CHECKING

from ..background import spawn
from ..engines import engine_for
from ..transport import sync_mounts
from . import close_hold, credential_exit
from .file_channel import FileChannelMixin

if TYPE_CHECKING:
    from ..transport.ws_client import SatelliteWSClient

logger = logging.getLogger("satellite")


class TerminalsMixin(FileChannelMixin):
    """A session's terminal on this computer and the local connection attached to it."""

    async def pty_open(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Spawn an interactive TUI under a PTY (the remote analogue of
        start_session for the -p path). Acks with the satellite pid so the
        proxy's RemotePtyProcess can log parity."""
        session_id = msg["session_id"]
        command_id = msg["command_id"]
        agent_slug = msg["agent_slug"]
        config_payload = msg["config"]
        # Every proxy that drives a PTY names the engine (the key shipped with
        # the frame's first release); an unknown id — or none — is an ack
        # error, never a default engine.
        execution_path = msg.get("execution_path", "")
        rows = int(msg.get("rows", 24))
        cols = int(msg.get("cols", 80))
        # The platform's token for this open (0.5.171): the ack and the
        # exit name it, so a late exit of an earlier PTY under this id
        # never reaches the platform's handle of this one.
        open_token = str(msg.get("open_token") or "")

        try:
            engine = engine_for(execution_path)   # fail-closed, like start_session
            # Same slug gate as start_session — the slug is a path component.
            from ..host import auth_paths
            if not auth_paths.is_safe_slug(agent_slug):
                raise ValueError(f"unsafe agent_slug: {agent_slug!r}")
            auth_paths.check_start_folders(config_payload)
            await self._refuse_if_away(agent_slug, config_payload)
            agent_dir = self._agent_dir_for(agent_slug)
            self._refuse_other_kind(config_payload)
            self._check_capacity(session_id)  # physical-safety cap → ack error below
            await close_hold.settled(session_id)
            await credential_exit.refuse_if_silent(config_payload)
            # A PTY still held under the id (the platform's close of it was
            # lost, or raced this open): ended first, as start_session ends a
            # stale headless process, and marked replaced so its own close
            # leaves the files this open lands.
            stale = self.pty_sessions.pop(session_id, None)
            if stale is not None:
                logger.warning("pty_open: session %s already live (pid=%s); closing it first",
                               session_id, getattr(stale, "pid", None))
                stale.superseded = True
                try:
                    await stale.close()
                except Exception:
                    logger.exception("Failed to close the replaced PTY %s", session_id)
            # The engine's TUI session (Codex: the Ratatui TUI + its rollout
            # JSONL; Claude: the Ink TUI + <id>.jsonl). Both share
            # BasePtySession (spawn + transcript forwarding); only the config
            # tree / argv / rollout-locate differ.
            session = engine.pty_cls()(
                session_id, agent_dir, config_payload, self.config, ws,
                rows=rows, cols=cols,
            )
            session.open_token = open_token
            # When the child exits on its own, drop it from pty_sessions
            # so a later pty_alive reconcile is accurate (no dead-session re-adopt).
            session._on_dead = lambda sid=session_id, tok=open_token, s=session: self._on_pty_dead(sid, tok, s)
            try:
                await session.start()
            except Exception:
                await close_hold.close_now(session_id, session, "its start raised")
                raise
            self.pty_sessions[session_id] = session
            # otodock-CLI: if a local terminal is already waiting for this
            # session (the common ordering — start_session awaits the pty_open ack
            # before the proxy sends local_session_opened, so the conn attaches
            # right after; this also covers the reverse race), wire its relay now.
            conn = self._otodock_conns.get(session_id)
            if conn is not None:
                self._wire_local_conn(session, conn)
            ack = {"type": "ack", "command_id": command_id, "status": "ok", "pid": session.pid}
            if open_token:
                ack["open_token"] = open_token
            await ws.enqueue_send(ack)
        except Exception as e:
            logger.exception("Failed to open PTY session %s", session_id)
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "error",
                "error": str(e),
                **({"reason": e.reason} if getattr(e, "reason", "") else {}),
                **({"folder": e.folder} if isinstance(e, sync_mounts.StartRefused) else {}),
            })

    async def pty_input(self, msg: dict) -> None:
        session = self.pty_sessions.get(msg.get("session_id", ""))
        if session is not None:
            try:
                session.write(base64.b64decode(msg.get("data_b64", "") or ""))
            except (ValueError, OSError):
                logger.debug("pty_input decode/write failed", exc_info=True)

    async def pty_resize(self, msg: dict) -> None:
        session = self.pty_sessions.get(msg.get("session_id", ""))
        if session is not None:
            session.resize(int(msg.get("rows", 24)), int(msg.get("cols", 80)))

    async def pty_inject(self, msg: dict, ws) -> None:
        """Server-prompt injection into an otodock-attached CLI's stdin (the
        proxy's delegation-delivery PTY rung). Unknown session → NACK so the
        proxy falls back instead of waiting out its result timeout."""
        sid = msg.get("session_id", "")
        inject_id = str(msg.get("inject_id", ""))
        session = self.pty_sessions.get(sid)
        if session is None:
            await ws.enqueue_send({
                "type": "pty_inject_result",
                "session_id": sid,
                "inject_id": inject_id,
                "ok": False,
                "reason": "session_gone",
            })
            return
        await session.inject_prompt(
            str(msg.get("text", "")), inject_id, str(msg.get("source", "")),
        )

    async def transcript_ack(self, msg: dict) -> None:
        """The platform took a terminal's transcript lines up to ``offset``."""
        session = self.pty_sessions.get(msg.get("session_id", ""))
        offset = msg.get("offset")
        token = str(msg.get("open_token") or "")
        if (session is None or isinstance(offset, bool) or not isinstance(offset, int)
                or (token and getattr(session, "open_token", "") != token)):
            return
        session.note_transcript_ack(offset)

    async def pty_close(self, msg: dict) -> None:
        sid = msg.get("session_id", "")
        token = str(msg.get("open_token") or "")
        held = self.pty_sessions.get(sid)
        if held is not None and token and getattr(held, "open_token", "") != token:
            # A close aimed at an earlier PTY under this id: the live one stays.
            logger.info("pty_close: %s names another open of this id; the live PTY stays", sid)
            return
        session = self.pty_sessions.pop(sid, None)
        conn = self._otodock_conns.pop(sid, None)
        if session is not None:
            async with close_hold.closing(sid):
                await session.close()
            logger.info("PTY session closed: %s", sid)
        if conn is not None:
            # Proxy-driven close (e.g. take-over) → tell the local terminal
            # to exit. Idempotent with the _on_exit feed if the child also died.
            conn.feed_exit(None)

    # --- otodock-CLI local control-socket relay ------------------------------
    def _on_pty_dead(self, session_id: str, open_token: str = "", dead=None) -> None:
        """Child PTY exited on its own — drop bookkeeping. The local terminal was
        already notified via the PTY's `_on_exit` → `conn.feed_exit` tee (which
        fires before this), so we just clear the maps. Only the entry of that
        open: a PTY started again under the id since keeps its place. The
        platform sends no close for an exited terminal, so the one that was
        held here runs its own (another close that took it first owns it)."""
        held = self.pty_sessions.get(session_id)
        if held is not None and open_token and getattr(held, "open_token", "") != open_token:
            return
        self.pty_sessions.pop(session_id, None)
        self._otodock_conns.pop(session_id, None)
        if held is not None and held is dead:
            spawn(close_hold.close_now(session_id, held, "its engine ended"), name="pty_dead_close",
                  owner="session_manager")

    def _wire_local_conn(self, session, conn, force_repaint: bool = False) -> None:
        """Cross-wire a local `otodock` terminal to a live PTY session: the conn's
        input/resize drive the PTY, and the PTY's output/exit tee to the conn.

        Replays the PTY's current scrollback to the new conn so the terminal sees
        the current screen (an ATTACH-to-live terminal sees the running session;
        the fresh-spawn flow catches up on bytes emitted between spawn and wire).
        The replay is QUERY-SANITIZED (``terminal_queries.strip_queries``): the
        ring holds every stale terminal query the TUI ever emitted (Ink sends a
        ``CSI 6n`` per render frame), and a real terminal auto-answers each one
        it parses — a raw replay fires that whole backlog into the PTY as input,
        the TUI re-renders and emits fresh queries, and the loop self-sustains
        (the dual-attach "growing garbage" storm). Live tee bytes stay RAW — the
        attached terminal is the controlling one and must answer live queries.
        ``force_repaint`` (attach-to-live only) then nudges the winsize so an
        alt-screen TUI redraws cleanly even when the new terminal's size equals the
        PTY's current size — skipped on a fresh spawn (the TUI renders fresh
        anyway, and a nudge mid-startup is pointless). Both the relay attach + the
        scrollback replay run SYNCHRONOUSLY (no awaits between), so a live-tee frame
        can't interleave and duplicate the replayed scrollback."""
        from .._vendored.terminal_queries import strip_clipboard_writes, strip_queries

        conn.bind_session(session)
        session.attach_local_relay(conn.feed_output, conn.feed_exit)
        pty = getattr(session, "pty", None)
        if pty is not None:
            # Replay boundary: queries would be auto-answered; a buffered
            # OSC 52 copy would overwrite the attaching terminal's system
            # clipboard. Both are replay-only strips (live output passes).
            sb = strip_clipboard_writes(strip_queries(pty.scrollback()))
            if sb:
                conn.feed_output(sb)
        if force_repaint:
            try:
                session.force_repaint()
            except OSError:
                logger.debug("otodock force_repaint failed", exc_info=True)
        logger.info(
            "otodock local terminal attached to PTY session %s", session.session_id
        )

    def attach_local_conn(self, session_id: str, conn, attach: bool = False) -> None:
        """Register a local terminal for ``session_id`` (called once the proxy has
        confirmed the session). Wires immediately if the PTY already exists, else
        ``pty_open`` wires it when the PTY spawns.

        ``attach`` (dual-control attach-to-live) is informational — the PTY's
        presence is what decides wiring; the proxy/_handle_conn already guarantee
        an ATTACH only arrives when ``pty_sessions[session_id]`` exists.

        otodock-vs-otodock take-over: if ANOTHER terminal already holds this
        session, evict it FIRST (tell its client + close its conn) but do NOT
        detach the relay — we immediately re-attach it to the new ``conn`` below.
        The evicted conn's own EOF cleanup is conn-identity-suppressed
        (``detach_local_conn`` returns False for it), so it can't tear down the new
        controller."""
        old = self._otodock_conns.get(session_id)
        if old is not None and old is not conn:
            from ..terminal.otodock_proto import SUPERSEDE_EXIT_CODE
            old.feed_exit(SUPERSEDE_EXIT_CODE, "taken over by another terminal")
            spawn(old.close(), name="close_replaced_conn", owner="local_terminal")
        self._otodock_conns[session_id] = conn
        session = self.pty_sessions.get(session_id)
        if session is not None:
            self._wire_local_conn(session, conn, force_repaint=attach)

    def detach_local_conn(self, session_id: str, conn=None) -> bool:
        """The local terminal disconnected — stop teeing to it. The PTY + proxy
        mirror keep running (the chat stays dashboard-resumable; the session
        continues as an orphan).

        CONN-IDENTITY (dual-control): returns True iff ``conn`` is still the
        live conn for this session and we actually detached it (so the caller
        notifies the proxy via ``local_session_detached``). Returns False when
        ``conn`` was already SUPERSEDED (a newer otodock terminal attached, or the
        dashboard kicked it) — then we must NOT detach the new controller's relay
        nor clear its ``otodock_attached``. ``conn=None`` keeps the legacy
        unconditional behavior (no live caller relies on it)."""
        cur = self._otodock_conns.get(session_id)
        if conn is not None and cur is not conn:
            return False
        self._otodock_conns.pop(session_id, None)
        session = self.pty_sessions.get(session_id)
        if session is not None:
            session.detach_local_relay()
        return True

    async def evict_local_conn(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Dual-control: the proxy (a dashboard take-over) asked us to detach
        the local `otodock` terminal from a session WITHOUT killing the PTY. Detach
        the relay, tell the client to exit (with the reason → it prints "taken over
        by …"), and CONFIRM back to the proxy (``local_session_detached``) so it
        flips ``otodock_attached`` off → the dashboard takes control. We pop the
        conn here, so the client's own EOF cleanup is conn-identity-suppressed (no
        double confirm). The PTY + proxy mirror keep running."""
        session_id = msg.get("session_id", "")
        reason = msg.get("reason", "") or "taken over by the dashboard"
        conn = self._otodock_conns.pop(session_id, None)
        session = self.pty_sessions.get(session_id)
        if session is not None:
            session.detach_local_relay()
        if conn is not None:
            from ..terminal.otodock_proto import SUPERSEDE_EXIT_CODE
            conn.feed_exit(SUPERSEDE_EXIT_CODE, reason)
        # Confirm even if conn/session were already gone, so the proxy never gets
        # stuck with otodock_attached=True (→ dashboard gated out forever).
        await ws.send_local_detached(session_id)
