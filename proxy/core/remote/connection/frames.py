"""The frames a machine sends, one handler each, found by name through ``_FRAME_HANDLERS``: acks,
status and heartbeats, session and terminal events, transcript lines, turn ends, file
changes and paged manifests, install progress and step output, tunnel requests, local
sessions."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

from core import placement
from core.background import spawn
from core.remote import machine_memory, tunnel_state
from core.remote.connection.commands import SatelliteCommandsMixin
from core.remote.connection.machine_socket import SatelliteConnection, _iso_now
from core.remote.connection.machines import _note_memory, clock_measure, note_clock
from core.remote.sync import landing

logger = logging.getLogger("otodock.satellite")


@dataclass
class _ManifestJoin:
    """The pages of one paged manifest reply joined so far: the entries,
    their serialized size, and the index the next page must carry."""
    entries: list = field(default_factory=list)
    size: int = 0
    next_page: int = 0


#: Why a machine says it ended a turn itself: its memory guard ended the
#: engine (0.5.177), it dropped a Codex daemon that did not take the
#: interrupt this side asked for, or the engine's process exited in the turn.
TURN_END_REASONS = frozenset({"memory", "interrupted", "exited"})


#: Why a machine says a session's engine is gone with no turn reading it
#: (``session_ended``): the process exited, or its memory guard ended it.
ENGINE_GONE_REASONS = frozenset({"memory", "exited"})


#: The most of an exited engine's last line the turn's reader is handed.
_LAST_LINE_MAX = 300


def turn_end_of(msg: dict) -> dict:
    """What a machine's ``turn_ended`` frame says of the end, as the turn's
    reader takes it: a reason this side knows and, for an engine that
    exited, its exit code (a whole number) and the last line it said (one
    bounded line). Nothing else of the frame."""
    reason = msg.get("reason")
    if not isinstance(reason, str) or reason not in TURN_END_REASONS:
        return {}
    out: dict = {"reason": reason}
    if reason == "exited":
        code, line = msg.get("exit_code"), msg.get("last_line")
        if isinstance(code, int) and not isinstance(code, bool):
            out["exit_code"] = code
        if isinstance(line, str) and line.strip():
            out["last_line"] = " ".join(line.split())[:_LAST_LINE_MAX]
    return out


def _note_turn_seq(conn: SatelliteConnection, session_id: str, event: object) -> None:
    """The program numbers a turn's events (``_seq``, one turn by its command
    id). A number that skips is a frame lost on the program's side, at a
    drop or across one (a held session's last number goes with its queue to
    the new connection): logged, to size how often it happens. Nothing else
    reads it."""
    if not isinstance(event, dict):
        return
    seq, command_id = event.get("_seq"), event.get("_command_id")
    if isinstance(seq, bool) or not isinstance(seq, int) or not isinstance(command_id, str):
        return
    last = conn.turn_seqs.get(session_id)
    conn.turn_seqs[session_id] = (command_id, seq)
    if last is not None and last[0] == command_id and seq > last[1] + 1:
        logger.warning("Satellite %s session %s: %d event(s) of a turn missing",
                       placement.log_id(conn.machine_id), session_id[:8], seq - last[1] - 1)


class SatelliteFramesMixin(SatelliteCommandsMixin):
    """The frames a machine sends, dispatched by name."""

    # A satellite answers ``request_manifest`` in pages when asked. The
    # joined reply is bounded to this many entries and this much serialized
    # text (a page is about 2 MiB, a frame at most the socket's cap).
    _MANIFEST_MAX_ENTRIES = 500_000

    _MANIFEST_MAX_BYTES = 256 * 1024 * 1024

    def _on_manifest_frame(self, machine_id: str, msg: dict) -> None:
        """One ``file_manifest`` frame, only from the machine the command
        went to. A reply's frames carry ``page`` 0, 1, 2 and so on, ``more``
        on all but the last: they are joined in that order and the last
        resolves the wait. A frame with no page, a page out of order (one
        lost on the way, or repeated), a page whose files are no list and a
        joined reply past the entry or size ceiling fail the wait, so no caller
        mistakes a partial manifest for a whole one."""
        command_id = msg.get("command_id", "")
        entry = self._pending_acks.get(command_id)
        if not entry:
            self._manifest_pages.pop(command_id, None)
            return
        mid, future = entry[0], entry[1]
        if mid != machine_id or future.done():
            return
        files = msg.get("files")
        page = msg.get("page")
        more = bool(msg.get("more"))
        def _fail(why: str) -> None:
            self._manifest_pages.pop(command_id, None)
            future.set_exception(RuntimeError(f"manifest from {placement.log_id(machine_id)} {why}"))

        if not isinstance(files, list):
            # Never read as a list of none: that would read as every file of
            # the agent gone on the machine.
            _fail("sent a page with no list of files")
            return

        join = self._manifest_pages.setdefault(command_id, _ManifestJoin())
        if not isinstance(page, int) or isinstance(page, bool) or page != join.next_page:
            _fail(f"sent page {page!r} where page {join.next_page} was due")
            return
        join.next_page += 1
        join.entries.extend(files)
        join.size += len(json.dumps(files, separators=(",", ":")))
        if len(join.entries) > self._MANIFEST_MAX_ENTRIES:
            _fail(f"exceeds {self._MANIFEST_MAX_ENTRIES} entries")
            return
        if join.size > self._MANIFEST_MAX_BYTES:
            _fail(f"exceeds {self._MANIFEST_MAX_BYTES} bytes")
            return
        if more:
            return
        self._manifest_pages.pop(command_id, None)
        future.set_result({**msg, "files": join.entries})

    # One method per frame type the satellite sends; a type not named here
    # is ignored.
    _FRAME_HANDLERS: dict[str, str] = {
        "ack": "_frame_ack",
        "update_received": "_frame_update_received",
        "pause": "_frame_pause",
        "cli_status": "_frame_cli_status",
        "heartbeat": "_frame_heartbeat",
        "session_event": "_frame_session_event",
        "pty_output": "_frame_pty_output",
        "pty_exit": "_frame_pty_exit",
        "pty_alive": "_frame_pty_alive",
        "sessions_alive": "_frame_sessions_alive",
        "transcript_lines": "_frame_transcript_lines",
        "pty_inject_result": "_frame_pty_inject_result",
        "session_started": "_frame_session_started",
        "session_ended": "_frame_session_ended",
        "session_aborted": "_frame_session_aborted",
        "turn_ended": "_frame_turn_ended",
        "memory_stop": "_frame_memory_stop",
        "codex_thread_id": "_frame_codex_thread_id",
        "file_changed": "_frame_file_changed",
        "file_manifest": "_frame_file_manifest",
        "file_content": "_frame_file_content",
        "mcp_install_progress": "_frame_mcp_install_progress",
        "step_output": "_frame_step_output",
        "tool_out": "_frame_tool_out",
        "tool_exit": "_frame_tool_exit",
        "app_server_output": "_frame_app_server",
        "app_server_exit": "_frame_app_server",
        "http_request": "_frame_http_request",
        "http_request_chunk": "_frame_http_request_chunk",
        "http_abort": "_frame_http_abort",
        "local_session_open": "_frame_local_session_open",
        "local_session_list": "_frame_local_session_list",
        "local_session_detached": "_frame_local_session_detached",
    }

    async def handle_message(self, machine_id: str, msg: dict) -> None:
        """Route an incoming message from a satellite."""
        msg_type = msg.get("type", "")
        # A type that is not a string is ignored before the lookup (an
        # unhashable one would raise there).
        if not isinstance(msg_type, str):
            return
        handler = self._FRAME_HANDLERS.get(msg_type)
        if handler is not None:
            await getattr(self, handler)(machine_id, msg)

    async def _frame_ack(self, machine_id: str, msg: dict) -> None:
        command_id = msg.get("command_id", "")
        entry = self._pending_acks.get(command_id)
        # Only the machine a command went to answers it.
        if entry and entry[0] == machine_id:
            future = entry[1]
            if not future.done():
                if isinstance(future, landing.PushAck):
                    future.received = landing.receipt()
                future.set_result(msg)
        elif entry is None and command_id:
            # A push or a delete the platform gave up on may still answer.
            from core.remote.sync import push
            push.late_answer(self, machine_id, msg)

    async def _frame_update_received(self, machine_id: str, msg: dict) -> None:
        # A satellite read an online "Update now" push (0.5.140; the
        # auth-time push reads its acknowledgement on its own socket).
        fut = self._update_acks.pop(machine_id, None)
        if fut is not None and not fut.done():
            fut.set_result(str(msg.get("target_version") or ""))

    async def _frame_pause(self, machine_id: str, msg: dict) -> None:
        # Deliberate pause (tray Pause). Persist so the sustained-outage
        # evaluator skips this machine (no false admin alert). The
        # satellite closes the WS right after this; the next successful
        # auth (tray Resume / reboot) clears the flag — through the same
        # lane, so the two writes keep their order.
        self._request_persist(machine_id, "paused", True)

    async def _frame_cli_status(self, machine_id: str, msg: dict) -> None:
        # Per-CLI {version, path} from the satellite's pin reconcile
        # (0.5.107+), sent after every reconcile pass. Data only — pin
        # mismatch is judged against config.PINNED_* by consumers, never
        # asserted by the satellite. Merged into capabilities for the
        # machines API; auth REPLACES capabilities wholesale on reconnect
        # and the reconcile re-reports seconds later, so this
        # self-refreshes every connect. Input is whitelisted + bounded:
        # an authenticated-but-compromised satellite must not park
        # arbitrary payloads in the capabilities column.
        conn = self._connections.get(machine_id)
        if conn:
            clis_raw = msg.get("clis")
            clis: dict = {}
            if isinstance(clis_raw, dict):
                # The whitelist is the registered engines' binaries
                # (``runtime.binary``) — the keys the satellite's pin
                # reconcile reports under.
                from core.session.session_manager import get_all_layers
                for name in sorted({
                    lay.capabilities.runtime.binary
                    for lay in get_all_layers().values()
                    if lay.capabilities.runtime.binary
                }):
                    entry = clis_raw.get(name)
                    if not isinstance(entry, dict):
                        continue
                    ver = entry.get("version")
                    path = entry.get("path")
                    clis[name] = {
                        "version": ver[:300] if isinstance(ver, str) else None,
                        "path": path[:300] if isinstance(path, str) else None,
                    }
            conn.capabilities["cli_status"] = clis
            # Persist a SNAPSHOT through the caps lane: json.dumps on
            # the worker thread must never iterate a dict the event loop
            # can still mutate, and the lane's newest-wins rule means a
            # register() snapshot and this re-report can never land out
            # of order (the old to_thread pair could).
            self._request_persist(machine_id, "caps", dict(conn.capabilities))

    async def _frame_heartbeat(self, machine_id: str, msg: dict) -> None:
        conn = self._connections.get(machine_id)
        if conn:
            conn.last_heartbeat = time.monotonic()
            conn.last_seen_iso = _iso_now()
            # The machine's clock, for the file-sync merge to order a divergence.
            offset = clock_measure(msg.get("timestamp"))
            if offset is not None:
                note_clock(conn, offset)
            # Record the latest per-agent STAT fingerprints. Seed the
            # synced baseline on FIRST sight (setdefault) WITHOUT a merge —
            # initial catch-up is reconnect-sync / session-start's job; the
            # periodic sweep only fires on SUBSEQUENT changes. After a proxy
            # restart the baseline re-seeds here, so there's no merge burst.
            _fps = msg.get("agent_fingerprints")
            if isinstance(_fps, dict):
                for _slug, _fp in _fps.items():
                    if isinstance(_slug, str) and isinstance(_fp, str):
                        conn.agent_fingerprints[_slug] = _fp
                        conn.synced_fingerprints.setdefault(_slug, _fp)
            # Store per-satellite load + live session count (the proxy
            # otherwise discards these). Authoritative for the admin display +
            # the soft capacity pre-check in RemoteExecutionLayer.start_session.
            _load = msg.get("load")
            if isinstance(_load, dict):
                conn.load = _load
            _note_memory(conn, msg.get("memory"), msg.get("memory_guard"))
            _active = msg.get("active_sessions")
            if isinstance(_active, int):
                conn.reported_sessions, conn.sessions_reported = _active, True
                if _active == 0:
                    self._links.idle(machine_id)
            # The local link (0.5.168): a changed port, a link down or back.
            # A snapshot through the caps lane, as for cli_status.
            if tunnel_state.apply(conn, msg):
                self._request_persist(machine_id, "caps", dict(conn.capabilities))
            self._retire_moved_port_sessions(machine_id)
            # ``online`` + ``last_seen`` → the persister, coalesced to one
            # write per machine per HEARTBEAT_PERSIST_INTERVAL_S (or at
            # once on a transition). NEVER a synchronous commit here: this
            # branch runs every 20 s per satellite on the event loop.
            self._maybe_persist_heartbeat(conn)
        # Respond with pong
        await self.send_fire_and_forget(machine_id, {"type": "pong"})

    async def _frame_session_event(self, machine_id: str, msg: dict) -> None:
        session_id = msg.get("session_id", "")
        conn = self._connections.get(machine_id)
        if conn:
            _note_turn_seq(conn, session_id, msg.get("event"))
            queue = conn.session_queues.get(session_id)
            if queue:
                try:
                    queue.put_nowait(msg.get("event", {}))
                except asyncio.QueueFull:
                    logger.warning(
                        "Satellite %s session %s queue full",
                        placement.log_id(machine_id), session_id[:8],
                    )
                    return
                if self._line_listener is not None:
                    self._line_listener(session_id)
            else:
                # Read by the satellite while the platform restarted: kept
                # for the adoption that takes the session back.
                self.hold_session_line(machine_id, session_id, msg.get("event", {}))

    async def _frame_pty_output(self, machine_id: str, msg: dict) -> None:
        # Interactive remote PTY: rendered bytes from
        # the satellite-hosted TUI → the RemotePtyProcess, which fans them out
        # to the dashboard viewer + scrollback. Routed by (machine_id,
        # session_id) — NOT the lossy session_event queue (a dropped byte
        # would corrupt the xterm). base64 keeps raw control bytes intact.
        import base64 as _b64

        from core.remote import remote_pty
        try:
            _data = _b64.b64decode(msg.get("data_b64", "") or "")
        except (ValueError, TypeError):
            _data = b""
        if _data:
            remote_pty.feed_output(machine_id, msg.get("session_id", ""), _data)

    async def _frame_pty_exit(self, machine_id: str, msg: dict) -> None:
        # The satellite-hosted interactive PTY process ended → fire the
        # InteractiveSession's on_exit (dashboard reverts to the rich view +
        # primes a resume).
        from core.remote import remote_pty
        remote_pty.feed_exit(
            machine_id, msg.get("session_id", ""), msg.get("code"),
            str(msg.get("open_token") or ""), reason=str(msg.get("reason") or ""),
        )

    async def _frame_pty_alive(self, machine_id: str, msg: dict) -> None:
        # Right after (re)auth the satellite reports the session ids
        # of its still-live interactive PTYs (empty on a fresh connect).
        # Reconcile against our grace-held handles — re-adopt the survivors,
        # exit the ones whose child died, and close the orphans nobody
        # claimed (kills the reverse-orphan, also covers a proxy restart).
        # Then the terminals' half of this sign-in's alive report.
        conn = self._connections.get(machine_id)
        if conn is not None and self._links.older_report(machine_id, conn, msg):
            return
        tokens = msg.get("open_tokens")
        await self._reconcile_ptys(
            machine_id, msg.get("session_ids", []) or [],
            tokens if isinstance(tokens, dict) else {},
        )
        if conn is not None:
            self._links.note_terminals(machine_id, conn, msg)

    async def _frame_sessions_alive(self, machine_id: str, msg: dict) -> None:
        # Headless twin of pty_alive: live CLI sessions + in-flight turn
        # state, and every other headless session the satellite holds
        # (``other_sessions``; None when the satellite could not build the
        # list, its ``partial``). The run-recovery callback (registered at startup) is
        # awaited first, so a restarted proxy re-adopts running turns
        # instead of failing them blind (Mode C), then the alive report's
        # hooks: one task per machine, under no lock (``satellite_link``).
        conn = self._connections.get(machine_id)
        if conn is not None and not self._links.older_report(machine_id, conn, msg):
            self._links.note_sessions(machine_id, conn, msg)

    async def _frame_transcript_lines(self, machine_id: str, msg: dict) -> None:
        # Interactive remote PTY: the satellite
        # tailed this session's transcript JSONL and forwarded new lines → the
        # InteractiveSession persists them to chat_messages via the SAME tailer
        # parser used for local sessions (no on-disk mirror). Routed by
        # session_id (the proxy's InteractiveSession id), not the machine.
        from core.session import interactive_session
        _isess = interactive_session.get(msg.get("session_id", "") or "")
        # Only the satellite that actually owns this interactive session may
        # feed its transcript — otherwise a compromised satellite could
        # inject forged chat lines into another machine's session by id.
        if _isess is not None and _isess.target == machine_id:
            # The lines up to ``offset`` are acked once persisted
            # (``ack_transcript_lines``).
            offset = msg.get("offset")
            _isess.feed_transcript_lines(
                msg.get("lines") or [],
                ack_offset=offset if isinstance(offset, int) and not isinstance(offset, bool) else None)
        elif _isess is None:
            # A terminal the platform holds no entry for yet: kept until this
            # sign-in's terminal report, for the claim that may take it back.
            self.hold_transcript_lines(machine_id, msg.get("session_id", "") or "", msg.get("lines") or [])
        elif _isess is not None:
            logger.warning(
                "Dropping transcript_lines for session %s from machine %s "
                "(owned by %s)",
                (msg.get("session_id") or "")[:8], placement.log_id(machine_id),
                (_isess.target or "")[:8],
            )

    async def ack_transcript_lines(self, machine_id: str, session_id: str, offset: int,
                                   open_token: str = "") -> None:
        """A terminal's transcript lines up to ``offset`` are persisted: the
        machine sends only the lines past it again at its next sign-in."""
        ack: dict = {"type": "transcript_ack", "session_id": session_id, "offset": offset}
        if open_token:
            ack["open_token"] = open_token
        await self.send_fire_and_forget(machine_id, ack)

    async def _frame_pty_inject_result(self, machine_id: str, msg: dict) -> None:
        # Server-prompt injection ACK/NACK from the satellite (the
        # delegation-delivery PTY rung for otodock-attached sessions). Same
        # owner check as transcript_lines — only the owning satellite may
        # resolve an in-flight injection.
        from core.session import interactive_session
        _isess = interactive_session.get(msg.get("session_id", "") or "")
        if _isess is not None and _isess.target == machine_id:
            _isess.handle_inject_result(
                str(msg.get("inject_id", "")),
                bool(msg.get("ok")),
                str(msg.get("reason", "") or ""),
            )
        elif _isess is not None:
            logger.warning(
                "Dropping pty_inject_result for session %s from machine %s "
                "(owned by %s)",
                (msg.get("session_id") or "")[:8], placement.log_id(machine_id),
                (_isess.target or "")[:8],
            )

    async def _frame_session_started(self, machine_id: str, msg: dict) -> None:
        session_id = msg.get("session_id", "")
        logger.info(
            "Satellite %s: session %s started (pid=%s, path=%s)",
            placement.log_id(machine_id), session_id[:8],
            msg.get("pid"), msg.get("execution_path"),
        )

    async def _frame_session_ended(self, machine_id: str, msg: dict) -> None:
        session_id = msg.get("session_id", "")
        gone = turn_end_of(msg)
        if gone.get("reason") in ENGINE_GONE_REASONS:
            # The engine ended by itself with no turn reading it on the
            # machine. No sentinel: the next turn would meet it.
            from core.session.session_manager import _get_remote_layer
            said = msg.get("incarnation")
            held = _get_remote_layer().note_engine_gone(
                machine_id, session_id, gone, said if isinstance(said, str) else "")
            logger.warning(
                "Satellite %s: the engine of session %s is gone (%s, exit=%s)%s",
                placement.log_id(machine_id), session_id[:8], gone["reason"], gone.get("exit_code"),
                "" if held else ", a session it does not hold here or an earlier one of the id")
            return
        conn = self._connections.get(machine_id)
        if conn:
            queue = conn.session_queues.get(session_id)
            if queue:
                queue.put_nowait(None)  # sentinel
        logger.info(
            "Satellite %s: session %s ended (exit=%s)",
            placement.log_id(machine_id), session_id[:8], msg.get("exit_code"),
        )

    async def _frame_session_aborted(self, machine_id: str, msg: dict) -> None:
        # Satellite confirms the abort is fully complete. Only a HARD
        # abort (which armed the ack via arm_abort_acked before sending)
        # drains here: its producer is being cancelled, so events the
        # dying CLI flushed during the kill window would otherwise leak
        # into the next (auto-resumed) turn. A GRACEFUL codex abort also
        # acks (the satellite always acks ``abort``), but its producer is
        # ALIVE and consuming the closing turn's tail — draining would
        # steal the terminal turn event and strand it, so skip. (A late
        # hard-abort ack past wait_abort_acked's timeout also skips; the
        # next turn's start-of-turn drain in send_message covers it.)
        session_id = msg.get("session_id", "")
        armed = (machine_id, session_id) in self._abort_acked_events
        drained = 0
        if armed:
            conn = self._connections.get(machine_id)
            if conn:
                queue = conn.session_queues.get(session_id)
                if queue:
                    while True:
                        try:
                            queue.get_nowait()
                            drained += 1
                        except asyncio.QueueEmpty:
                            break
        self._signal_abort_acked(machine_id, session_id)
        logger.info(
            "Satellite %s: session %s abort confirmed (%s)",
            placement.log_id(machine_id), session_id[:8],
            (f"drained {drained} stale events" if armed
             else "graceful — queue left to the live producer"),
        )

    async def _frame_memory_stop(self, machine_id: str, msg: dict) -> None:
        machine_memory.note_stop(machine_id, msg)

    async def _frame_turn_ended(self, machine_id: str, msg: dict) -> None:
        # Satellite finished the current turn (stdout read loop exited
        # normally or stop_turn command was processed). Inject a marker
        # so RemoteExecutionLayer.send_message can yield DONE and return.
        # ``command_id`` is echoed by the satellite so the layer can
        # filter out a turn_ended from a previous turn whose late
        # file-scan delivered after the proxy's drain timeout (otherwise
        # the stale marker would terminate the next turn prematurely).
        session_id = msg.get("session_id", "")
        conn = self._connections.get(machine_id)
        if conn:
            queue = conn.session_queues.get(session_id)
            if queue:
                try:
                    queue.put_nowait({
                        "type": "_turn_ended",
                        "command_id": msg.get("command_id", ""),
                        **turn_end_of(msg),
                    })
                except asyncio.QueueFull:
                    # Dropping the marker stalls the turn until the drain
                    # timeout — leave a trace so it isn't a silent hang.
                    logger.warning(
                        "turn_ended marker dropped (queue full) for "
                        "session=%s machine=%s", session_id, machine_id,
                    )

    async def _frame_codex_thread_id(self, machine_id: str, msg: dict) -> None:
        # The satellite reported the engine's RESUME HANDLE for a session
        # (the frame type is Codex's own wire vocabulary — frozen; the
        # marker it becomes on the session queue is the generic one every
        # engine's remote adapter records through
        # ``remote_turn.record_resume_handle`` and persists on its first
        # turn).
        session_id = msg.get("session_id", "")
        handle = msg.get("thread_id", "")
        if session_id and handle:
            conn = self._connections.get(machine_id)
            if conn:
                queue = conn.session_queues.get(session_id)
                if queue:
                    queue.put_nowait({
                        "type": "_resume_handle",
                        "handle": handle,
                    })

    async def _frame_file_changed(self, machine_id: str, msg: dict) -> None:
        # Apply the change to the platform's agent_dir so the dashboard
        # workspace listing reflects what the satellite agent did.
        # Large files (>1 MB) are sent without `content_b64` — the
        # satellite already wrote them; we issue a pull to fetch the body.
        # Admitted, bounded and shed in the mixin; never one task per
        # frame with nothing above it.
        self._dispatch_file_changed(machine_id, msg)

    async def _frame_file_manifest(self, machine_id: str, msg: dict) -> None:
        self._on_manifest_frame(machine_id, msg)

    async def _frame_file_content(self, machine_id: str, msg: dict) -> None:
        conn = self._connections.get(machine_id)
        if conn is not None:
            conn.last_transfer_at = time.monotonic()
        request_id = msg.get("request_id", "")
        st = self._pending_pulls.get(request_id)
        # Only the machine a pull went to answers it.
        if st is not None and st.machine_id == machine_id:
            self._on_pull_chunk(st, msg)

    async def _frame_mcp_install_progress(self, machine_id: str, msg: dict) -> None:
        # Satellite streaming install progress during a sync_mcps batch.
        # Delivered to any registered per-command callback (mcp_sync
        # keeps one keyed by command_id); remote_session_start turns them
        # into the dashboard's install_progress frames.
        command_id = msg.get("command_id", "")
        cb = self._install_progress_cbs.get(command_id)
        logger.info(
            "satellite mcp_install_progress RECEIVED: cmd=%s mcp=%s phase=%s pct=%s cb_match=%s registered_cmds=%d",
            command_id[:8], msg.get("mcp", "-"), msg.get("phase", "-"),
            msg.get("pct", "-"), "YES" if cb is not None else "NO",
            len(self._install_progress_cbs),
        )
        if cb is not None:
            try:
                r = cb(msg)
                if asyncio.iscoroutine(r):
                    await r
            except Exception:
                logger.exception("install progress cb raised")

    async def _frame_step_output(self, machine_id: str, msg: dict) -> None:
        # A running app step's output: to the callback
        # app_steps registered for the command; nothing else keeps it.
        cb = self._step_output_cbs.get(msg.get("command_id", ""))
        if cb is not None:
            try:
                r = cb(str(msg.get("text") or ""))
                if asyncio.iscoroutine(r):
                    await r
            except Exception:
                logger.exception("step output cb raised")

    async def _frame_tool_out(self, machine_id: str, msg: dict) -> None:
        # Direct LLM's tool processes on a compute machine (core/remote/tool_relay.py).
        from core.remote import tool_relay
        tool_relay.on_out(machine_id, msg)

    async def _frame_tool_exit(self, machine_id: str, msg: dict) -> None:
        from core.remote import tool_relay
        tool_relay.on_exit(machine_id, msg)

    async def _frame_app_server(self, machine_id: str, msg: dict) -> None:
        # An app server on a compute machine: its output and its exit, to the
        # process the supervisor holds for it.
        from services.apps import app_compute
        app_compute.on_frame(machine_id, msg)

    async def _frame_http_request(self, machine_id: str, msg: dict) -> None:
        # HTTP-over-WS tunnel: subprocess on satellite wants to call a
        # platform-internal endpoint. Dispatch via httpx loopback.
        from core.remote.satellite_http_tunnel import get_dispatcher
        await get_dispatcher().handle_request_frame(self, machine_id, msg)

    async def _frame_http_request_chunk(self, machine_id: str, msg: dict) -> None:
        # Continuation of a streamed request body for an open tunnel
        # stream. Synchronous queue put (no upstream call).
        from core.remote.satellite_http_tunnel import get_dispatcher
        get_dispatcher().handle_request_chunk(machine_id, msg)

    async def _frame_http_abort(self, machine_id: str, msg: dict) -> None:
        # 0.5.115+: the satellite's local client (hook script / MCP
        # client) went away mid-stream — close our upstream now instead
        # of holding it until the idle sweep.
        from core.remote.satellite_http_tunnel import get_dispatcher
        get_dispatcher().abort_stream(machine_id, str(msg.get("stream_id", "")))

    async def _frame_local_session_open(self, machine_id: str, msg: dict) -> None:
        # otodock-CLI: a satellite-initiated request to open an interactive
        # session (the user ran `otodock` on the machine). Identity is
        # re-derived from THIS machine's owner binding — never the frame.
        spawn(self._handle_local_session_open(machine_id, msg),
              name="handle_local_session_open", owner="satellite_connection")

    async def _frame_local_session_list(self, machine_id: str, msg: dict) -> None:
        # otodock-CLI --resume: list the owner's resumable chats for an agent.
        spawn(self._handle_local_session_list(machine_id, msg),
              name="handle_local_session_list", owner="satellite_connection")

    async def _frame_local_session_detached(self, machine_id: str, msg: dict) -> None:
        # The local `otodock` terminal disconnected — drop the idle-reaper
        # exemption (the PTY stays alive; the chat is dashboard-resumable).
        from core.session import otodock_session
        otodock_session.detach_local_session(msg.get("session_id", ""))
