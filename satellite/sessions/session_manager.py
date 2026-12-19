"""Session manager for satellite daemon.

Dispatches platform commands to the ENGINE a session runs — the ``ENGINES``
table (``satellite/engines.py``) maps each ``execution_path`` to its session
classes and facts; an id the table lacks fails closed on every path. Manages
the session registry and lifecycle.
"""

import asyncio
import functools
import logging
import os  # noqa: F401
import platform
import shutil
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

from .. import config
from ..config import kill_process_tree
from ..engines import BY_CREDENTIAL_KIND, DEFAULT_REPLAYS, ENGINES, engine_for
from ..host.host_probe import (
    _detect_display,
    _detect_os_user_and_home,
    _detect_user_dirs,
    _interactive_pty_supported,
    _machine_resources,
    _recommended_max_sessions,
)
from ..transport import file_sync, sync_mounts
from . import alive_report, close_hold, credential_exit, session_homes
from .app_server import AppServers
from .cli_session import CLISession
from .codex_session import CodexSession
from .mcp_install_support import (
    _scan_installed_mcps,
    sweep_staged,
    verify_installed,  # noqa: F401
)

if TYPE_CHECKING:
    from ..config import SatelliteConfig
    from ..transport.ws_client import SatelliteWSClient
from .file_channel import (  # noqa: F401
    _manifest_pages,
)
from .host_paths import (  # noqa: F401
    _check_satellite_host_policy,
    _claude_runtime_root,
    _under_engine_home,
    _validate_satellite_host_path,
)
from .mcp_sync import (  # noqa: F401
    MCP_CATEGORIES,
    _source_build_of,
)
from .session_resume import SessionResumeMixin

logger = logging.getLogger("satellite")


def _credential_exit_state() -> dict:
    from . import credential_exit
    return credential_exit.state()


def _sounds_of(session, msg: dict) -> dict:
    """The recordings a send names (``sounds``, the platform's paths) as the
    turn's argument: a Codex session's turn alone takes it, and a send
    without any passes none."""
    sounds = msg.get("sounds")
    if not isinstance(session, CodexSession) or not isinstance(sounds, list):
        return {}
    named = [s for s in sounds if isinstance(s, str) and s]
    return {"sounds": named} if named else {}


class SessionManager(SessionResumeMixin):
    """Routes commands to CLI or Codex sessions."""

    def __init__(self, config: "SatelliteConfig"):
        self.config = config
        # Compute mode (``SatelliteConfig.compute``): beside the platform the
        # folders are the platform's own, read through shared mounts and
        # never made or swept (``shares_folders``); on another host
        # (``own_copy``) they are this machine's copy, made and swept as a
        # paired machine's.
        self.compute = bool(getattr(config, "compute", False))
        self.shares_folders = self.compute and not bool(getattr(config, "own_copy", False))
        # One ``sync_mcps`` frame at a time (``_ends_sync``).
        self._sync_frames = asyncio.Lock()
        self.sessions: dict[str, CLISession | CodexSession] = {}
        # Interactive PTY sessions — a separate lifecycle
        # from the -p `sessions` above (no send_message/stop_turn; driven by
        # pty_input/pty_resize/pty_close from the proxy). session_id -> PtySession.
        self.pty_sessions: dict = {}
        # otodock-CLI: local control-socket clients (`otodock` terminals on this
        # machine) awaiting/attached to a PTY session, keyed by session_id. Duck-typed
        # (local_socket._LocalConn) to avoid an import cycle. Wired to the PTY's
        # output/exit tee + input/resize once both exist (either ordering).
        self._otodock_conns: dict = {}
        # Set by __main__.py after LocalTunnelServer.start(). Reported in
        # capabilities so the platform can rewrite PROXY_URL to
        # http://127.0.0.1:<port> for satellite subprocesses.
        self.local_tunnel_port: int = 0
        # App steps (0.5.122): the scripts running
        # right now, by delivery id — killed when the link drops. The
        # private scratch tree is wiped at start.
        self._steps: dict[str, asyncio.subprocess.Process] = {}
        self.app_servers = AppServers(self.config)
        from .step_runner import wipe_steps_root
        wipe_steps_root()
        # The file pulls producing right now, by request id (0.5.137): the
        # proxy's file_pull_cancel stops one, a dropped link stops them all
        # (the proxy failed them, and their chunks must not reach the next
        # connection).
        self._pulls: dict[str, asyncio.Task] = {}
        # Direct LLM's tool processes on a compute machine: the three frames
        # the platform sends for them, taken by the relay.
        from .tool_relay import ToolRelay
        self.tool_relay = ToolRelay(config)
        self.tool_open, self.tool_in, self.tool_close = (
            self.tool_relay.open, self.tool_relay.take_in, self.tool_relay.close)
        # Proxy-restart re-attach (Mode C): per-CLI-session retention of the
        # CURRENT turn's forwarded events, replayable to a restarted proxy.
        # turn_state carries {command_id, active, seq, start_seq}; the buffer
        # holds the seq/command-tagged event dicts (deque caps memory — a
        # dropped head is reported as `truncated` on replay). forward_paused
        # parks the live forwarder while a replay is enqueued so the wire
        # order is strictly [begin][replay][live]: the replay's event, set
        # (and dropped) when the replay ends or the session closes.
        self.turn_buffers: dict[str, deque] = {}
        self.turn_state: dict[str, dict] = {}
        self.forward_paused: dict[str, asyncio.Event] = {}
        # The engines whose live sessions the connect report lists in
        # ``sessions`` (the platform replays their turns): what the platform
        # named at the sign-in (``auth_result.replays_turns_of``), the table's
        # default under a platform that named none.
        self.replays_turns_of: frozenset[str] = DEFAULT_REPLAYS

    def _live_session_count(self, exclude: str = "") -> int:
        """Live agent sessions on this satellite: headless (-p/codex) + interactive
        PTY (which also holds native-CLI/otodock sessions). ``_otodock_conns`` is a
        relay-attachment map (not a session) so it is NOT counted. ``exclude`` drops
        a session_id being re-opened so a re-adopt never false-rejects."""
        n = len(self.sessions) + len(self.pty_sessions)
        if exclude and (exclude in self.sessions or exclude in self.pty_sessions):
            n -= 1
        return n

    def _check_capacity(self, session_id: str = "") -> None:
        """The last check of a start the platform already admitted, for BOTH
        proxy-commanded and satellite-initiated spawns. An id this machine
        already holds always passes (a replacing start after a platform
        restart). A machine whose memory guard runs refuses while its own
        reading is under its reserve (the platform shows the sentence);
        elsewhere the count caps it, and a compute machine has none."""
        if session_id and (session_id in self.sessions or session_id in self.pty_sessions):
            return
        from . import memory_guard
        if memory_guard.running():
            refusal = memory_guard.start_refusal()
            if refusal:
                raise memory_guard.MachineMemoryRefused(refusal)
            return
        if self.compute:
            return
        cap = _recommended_max_sessions()
        live = self._live_session_count(exclude=session_id)
        if live >= cap:
            raise RuntimeError(f"machine at capacity ({live}/{cap} active sessions)")

    def memory_units(self) -> list:
        """The process trees this satellite runs for the platform, for its
        memory guard: copies of the tables, taken in one call from the guard's
        thread (a table that changes meanwhile raises, and the guard reads it at
        its next pass)."""
        from .memory_guard import Unit
        units = [Unit(s.pid, sid, "session", engine_for(s.execution_path).binary)
                 for sid, s in list(self.sessions.items()) if getattr(s, "pid", None)]
        units += [Unit(s.pid, sid, "terminal", engine_for(s.execution_path).binary)
                  for sid, s in list(self.pty_sessions.items()) if getattr(s, "pid", None)]
        units += [Unit(srv.proc.pid, "", "app") for srv in list(self.app_servers.servers.values()) if srv.proc]
        units += [Unit(pid, sid, "tool") for pid, sid in self.tool_relay.pids()]
        units += [Unit(proc.pid, "", "step") for proc in list(self._steps.values())]
        return units

    def mark_ended_for_memory(self, session_id: str) -> None:
        """The memory guard ends this session: its turn's end says so."""
        held = self.sessions.get(session_id) or self.pty_sessions.get(session_id)
        if held is not None:
            held.ended_for_memory = True

    def detect_capabilities(self) -> dict:
        """Detect installed CLIs, MCPs, and system info."""
        os_user, home_dir = _detect_os_user_and_home()
        user_dirs = _detect_user_dirs(home_dir)
        caps = {
            "os": config.HOST.name,
            "arch": platform.machine(),
            # Absolute path to the satellite's agents root. The proxy uses
            # this to set sandbox-equivalent path env vars (IMAGE_SAVE_DIR,
            # credential_dir vars) on remote sessions and to strip the
            # prefix when MCPs send absolute paths back via /v1/hooks/*.
            "agents_dir": str(self.config.agents_dir.resolve()),
            # The machine's own OtoDock root and its MCP folder, forward-slash
            # form: the proxy's placement refuses them to every remote
            # session (a satellite that reports none is derived from the home).
            "otodock_dir": str(config.otodock_dir().resolve()).replace("\\", "/"),
            "mcps_dir": str(self.config.mcps_dir.resolve()).replace("\\", "/"),
            # The home and the OtoDock root as the OS names them (a link or
            # a Windows short name left unresolved): a session may spell the
            # state through them, and the proxy refuses both spellings.
            "home_dir_unresolved": str(Path.home()).replace("\\", "/"),
            "otodock_dir_unresolved": str(config.otodock_dir()).replace("\\", "/"),
            # Local tunnel server port (HTTP-over-WS). The platform reads
            # this and uses it as PROXY_URL when injecting env for new
            # subprocesses on this machine. 0 = tunnel not started (e.g.
            # tests).
            "local_tunnel_port": self.local_tunnel_port,
            # The credential exit on this machine (``exit_port``, ``exit_ok``;
            # none when it runs no exit): the platform gives a session on
            # this machine placeholders only while the exit answers.
            **_credential_exit_state(),
            # OS user identity + home dir + well-known folders.
            # Drives the path-policy framework's home-directory admission
            # rules and populates the agent prompt's # Execution
            # Environment block with shortcut paths. Forward-slash form
            # on all platforms (including Windows) for consistent prefix
            # matching across the wire.
            "os_user": os_user,
            "home_dir": home_dir,
            "user_dirs": user_dirs,
            # Device-local MCP gate: whether this
            # machine has an interactive GUI session. The proxy reads
            # display.has_display to filter requires_display device MCPs
            # (computer / browser control) off headless satellites.
            "display": _detect_display(),
            # The Claude Code CLI's per-user runtime root on THIS machine
            # (scratchpad, background-task outputs live under
            # <root>/<cwd-slug>/<session-id>/). Reported concretely so the
            # proxy's path policy can admit a session's OWN runtime tree
            # without structural guessing (uid is unknown proxy-side).
            # gettempdir() follows the same env the spawned CLI inherits
            # (env curation never touches TMPDIR/TEMP). Forward-slash form.
            "claude_runtime_root": _claude_runtime_root(),
        }

        # Probe through the same pin-verified resolution spawns use — the
        # configured hint alone can point at a binary spawns no longer pick.
        # Sync variant only: this runs on the event loop during auth.
        from ..host.cli_versions import resolve_spawn_bin
        installed_clis = []
        for engine in ENGINES.values():
            if shutil.which(resolve_spawn_bin(engine.binary, self.config.bin_hint(engine.binary))):
                installed_clis.append(engine.installed_name)
        caps["installed_clis"] = installed_clis
        # The engines this build's CODE can dispatch (the table's wire ids) —
        # the proxy sends a start for an engine only to a satellite that has
        # said it runs it. Binary presence is a separate fact
        # (``installed_clis`` above): the pin reconcile may install a pinned
        # binary after this probe, so a spawn is never gated on it.
        caps["engines"] = sorted(ENGINES)
        caps["installed_mcps"] = _scan_installed_mcps(self.config.mcps_dir)
        # Interactive PTY: the proxy lets Claude run its
        # native TUI on this satellite (streamed over the WS) only when this is
        # advertised. Unix uses pty_relay (pty.openpty); Windows uses winpty_relay
        # (ConPTY via pywinpty) — advertised only when the pywinpty wheel is
        # actually importable so a Windows box that missed the dep falls back to
        # headless -p instead of opening a PTY that can't spawn.
        caps["interactive_pty"] = _interactive_pty_supported()
        # Its stand-ins say when the engine has a tool's list (the
        # interceptor's ``listed`` report): the platform may hold a
        # terminal's first message for them.
        caps["tools_listed"] = True
        # A terminal's start hook asks for the start's riding part
        # (``start_context_parts`` in the start payload): the platform
        # sends it to the terminal of a satellite that says so, and puts it in
        # the text of one that does not.
        caps["start_context_hook"] = True
        # The platform may ask a Claude session's output between turns for
        # the life of the process (``stream_between_turns`` on ``stop_turn``),
        # and steer into a turn the engine started by itself while it runs.
        caps["between_turns_stream"] = True
        # A session gets a home of its own in its scope's engine folder when
        # the start asks (``sessions/session_homes.py``): the platform then
        # picks its account alone. The folders named (a platform reads Claude
        # Code's alone from ``session_homes`` without them).
        caps["session_homes"], caps["session_home_dirs"] = True, list(session_homes.ENGINE_DIRS)
        # The four flags below name what this satellite runs. A platform
        # before 2.0 read each flag, with the version, before it used the
        # feature. A later one reads none of them: no satellite below its
        # floor (0.5.171) connects.
        # App steps: this satellite handles
        # ``step_run`` and streams ``step_output``.
        caps["steps"] = True
        # The credential gateway (0.5.132): this satellite holds a session's
        # vendor MCP tokens in memory and adds them on the way out.
        caps["mcp_gateway"] = True
        # Paced transfers (0.5.137): file pulls ride a bounded bulk lane
        # after control and PTY, are purged on a drop, and stop on
        # ``file_pull_cancel``.
        caps["paced_transfers"] = True
        # The session move (0.5.156): a chat's engine session files go on and
        # off this machine through ``session_move``, the one door into an
        # engine home.
        caps["session_move"] = True
        # Per-satellite budget: raw resources + this host's own
        # physical-safety session ceiling. The proxy displays these and may apply
        # a lower admin override (remote_machines.max_sessions) on top.
        cpus, mem_bytes = _machine_resources()
        caps["cpu_count"] = cpus
        caps["mem_total_bytes"] = mem_bytes
        caps["recommended_max_sessions"] = _recommended_max_sessions()
        # The sessions held at the sign-in (0.5.171): the platform pushes an
        # update to a machine with none, and waits for one with some.
        caps["active_sessions"] = self._live_session_count()

        return caps

    def _agent_dir_for(self, agent_slug: str) -> Path:
        """The agent's folder for a start: made under this machine's agents
        folder, or, in compute mode, the platform's own, which must already
        be there (a compute machine creates nothing in the platform's
        folder: an unknown slug is refused)."""
        agent_dir = self.config.agents_dir / agent_slug
        if self.shares_folders:
            if not agent_dir.is_dir():
                raise ValueError(f"no agent folder for {agent_slug!r} on the platform")
            return agent_dir
        agent_dir.mkdir(parents=True, exist_ok=True)
        return agent_dir

    async def _refuse_if_away(self, agent_slug: str, payload: dict) -> None:
        """A start makes the agent folder, its engine folder and its working
        folder: refused (``sync_mounts.StartRefused``) while the disk of one
        of them is away, asked in a thread before anything is made
        (``sync_mounts.away_now``), so nothing is made in an empty mount
        point. A compute machine beside the platform makes nothing in the
        platform's folders: nothing is asked there."""
        if self.shares_folders:
            return
        agent_dir = self.config.agents_dir / agent_slug
        rels = {str(payload.get(key) or "") if isinstance(payload, dict) else ""
                for key in ("claude_dir_relative", "codex_dir_relative", "cwd_relative")}
        for rel in sorted(rels):
            folder = await asyncio.to_thread(sync_mounts.away_now, agent_dir, rel)
            if folder is not None:
                logger.info("a start of %s refused: %s is on a disk that is not connected", agent_slug,
                            folder or "its folder")
                raise sync_mounts.StartRefused(folder)

    def _refuse_other_kind(self, payload: dict) -> None:
        """A start whose payload is not this machine's kind: a compute
        machine takes a compute payload (the description it renders) and a
        paired machine a paired one. The other way round would write a
        session's files into the platform's folder and spawn its engine
        with no sandbox, or render nothing on a machine that has no
        sandbox: refused before anything is made."""
        from . import sandbox_host
        if self.compute != sandbox_host.is_compute(payload):
            raise ValueError("this machine is a compute machine and takes compute sessions alone"
                             if self.compute else
                             "this machine is a paired computer and takes no compute session")

    def cleanup_orphans(self) -> None:
        """Kill orphan process trees + GC stale install scratch dirs from a
        previous satellite run.

        Scans for PID files and tree-kills any still-running processes.
        Tree-kill covers ``cmd.exe`` → ``node.exe`` on Windows and
        MCP/child forks on Unix. Then sweeps leftover MCP install scratch
        directories so they don't accumulate. A compute machine's folders
        beside the platform are the platform's: nothing of this is its own
        to sweep.
        """
        if self.shares_folders:
            return
        pid_dir = self.config.agents_dir / ".satellite-pids"
        if pid_dir.is_dir():
            for pid_file in pid_dir.glob("*.pid"):
                try:
                    pid = int(pid_file.read_text().strip())
                    kill_process_tree(pid, timeout=3.0)
                    logger.info("Killed orphan process tree: pid=%s", pid)
                except (ValueError, ProcessLookupError, PermissionError):
                    pass
                finally:
                    pid_file.unlink(missing_ok=True)

        # The scratch a stopped install left in each category folder
        # (``sweep_staged``): what ``_force_remove_or_quarantine`` and the
        # ``sync_mcps`` swap leave for the start to clear.
        mcps_dir = self.config.mcps_dir
        if mcps_dir.is_dir():
            for category_dir in mcps_dir.iterdir():
                if category_dir.is_dir():
                    sweep_staged(category_dir)

    # -----------------------------------------------------------------
    # Command handlers
    # -----------------------------------------------------------------

    async def start_session(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Start a headless session of the engine ``execution_path`` names."""
        session_id = msg["session_id"]
        execution_path = msg["execution_path"]
        config_payload = msg["config"]
        command_id = msg["command_id"]
        agent_slug = msg["agent_slug"]

        try:
            engine = engine_for(execution_path)   # fail-closed: an unknown id is an ack error
            # Same slug gate as file_push/file_pull — the slug becomes a
            # path component of the whole config-tree write below.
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

            # A start for a session id we still track live means the platform
            # lost its handle (e.g. proxy restart mid-turn) and is replacing
            # the process — close the old one first or it lingers satellite-
            # parented forever. Must happen BEFORE the new spawn: close()
            # flushes the old CLI's transcript for --resume, and its
            # session_files.wipe() would otherwise clobber the replacement's
            # freshly materialized secret files (same session id).
            stale = self.sessions.pop(session_id, None)
            if stale is not None:
                logger.warning(
                    "start_session: session %s already live "
                    "(pid=%s) — closing stale process before respawn",
                    session_id, stale.pid
                )
                try:
                    await stale.close()
                except Exception:
                    logger.exception("Failed to close stale session %s", session_id)

            session = engine.headless_cls()(session_id, agent_dir, config_payload, self.config)
            session.incarnation = alive_report.next_incarnation()
            # A session that watches its process (Claude Code's, whose engine
            # does not come back by itself) says when it is gone.
            session.on_exit = functools.partial(self._engine_gone, session, ws)
            try:
                await session.start()
            except Exception:
                await close_hold.close_now(session_id, session, "its start raised")
                raise

            self.sessions[session_id] = session

            ack = {"type": "ack", "command_id": command_id, "status": "ok", "incarnation": session.incarnation}
            if getattr(session, "resume_refused", False) is True:
                # The engine refused the session the platform asked to
                # resume (a Codex thread): the platform reseeds the chat
                # from its history before the first turn (0.5.156).
                ack["resume_refused"] = True
            await ws.enqueue_send(ack)
            await ws.enqueue_send({
                "type": "session_started",
                "session_id": session_id,
                "command_id": command_id,
                "pid": session.pid,
                "execution_path": execution_path,
            })

            # An engine whose session captures its RESUME HANDLE at start (the
            # Codex app-server's thread id, from the thread/start response —
            # not per turn) reports it now so the proxy persists it for a
            # resume after a proxy restart. The frame type is the vocabulary
            # of the engine that first needed one — FROZEN wire; the proxy
            # reads it as the generic resume handle.
            handle = getattr(session, "thread_id", None)
            if handle:
                await ws.enqueue_send({
                    "type": "codex_thread_id",
                    "session_id": session_id,
                    "thread_id": handle,
                })

        except Exception as e:
            logger.exception("Failed to start session %s", session_id)
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "error",
                "error": str(e),
                **({"reason": e.reason} if getattr(e, "reason", "") else {}),
                **({"folder": e.folder} if isinstance(e, sync_mounts.StartRefused) else {}),
            })

    async def send_message(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Forward user message to session, stream events, scan files, signal turn_ended."""
        session_id = msg["session_id"]
        command_id = msg["command_id"]
        session = self.sessions.get(session_id)

        if not session:
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "error",
                "error": "Session not found",
            })
            return

        engine = ENGINES[session.execution_path]
        # An engine whose session cannot revive its own dead process (the
        # persistent Claude CLI: a crash or a prior abort) fails the send as
        # an ACK error so the proxy's cli_dead path fires and the dashboard
        # auto-resumes a fresh session — a session_event error is NOT mapped
        # to cli_dead and would leave the session hung. An engine whose
        # session re-warms in place (the Codex daemon: thread/resume on the
        # next turn) is never gated here.
        if not engine.revives_dead_process and not session.is_alive:
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "error",
                "error": "CLI process not running",
            })
            return

        await ws.enqueue_send({"type": "ack", "command_id": command_id, "status": "ok"})
        # An end the guard made between turns is not this turn's: a Codex
        # session re-warms its engine in place and this turn may well answer.
        session.ended_for_memory = False

        # Mode C retention (engines whose in-flight turn a restarted proxy can
        # re-adopt): a fresh per-turn buffer, and every event tagged with the
        # command it streamed under — so a replaced process's dying flush
        # racing into the NEXT turn's queue can't terminate that turn (the
        # proxy drops mismatched result/error events) — plus a per-session
        # seq so a replay overlap dedupes. An engine without turn replay
        # ships its events untagged: its persistent forwarder crosses turns
        # by design (background sub-agent supervision on the proxy).
        state = buffer = None
        if engine.turn_replay:
            state = self.turn_state.setdefault(session_id, {"seq": 0})
            state.update({"command_id": command_id, "active": True,
                          "start_seq": state["seq"] + 1,
                          "execution_path": session.execution_path})
            buffer = deque(maxlen=2000)
            self.turn_buffers[session_id] = buffer

        async def _forward(event: dict) -> None:
            # Only the turn's own events are kept: an engine whose forwarder
            # outlives the turn (Codex, a background sub-agent's events)
            # forwards the rest plain, with no wait on a replay's pause.
            if engine.turn_replay and state is not None and state.get("active"):
                event["_command_id"] = command_id
                state["seq"] += 1
                event["_seq"] = state["seq"]
                buffer.append(event)
                await self._wait_forward_unpaused(session_id)
            await ws.enqueue_send({
                "type": "session_event",
                "session_id": session_id,
                "execution_path": session.execution_path,
                "event": event,
            })

        try:
            # One entry point for every engine's session: drive the turn and
            # hand each raw event to ``_forward`` (the CLI session pumps its
            # stdout until stop_turn / EOF; the Codex session installs it as
            # its persistent forwarder and waits for the main thread's
            # completion — the satellite stays a dumb pipe either way).
            await session.run_turn(
                msg["message"],
                inject_time=msg.get("inject_time", False),
                forward=_forward,
                # The start's data as Claude Code's own message (a satellite
                # that reports start_context_hook; the proxy sends it to no
                # other engine).
                **({"start_context": msg["start_context"]} if msg.get("start_context") else {}),
                **_sounds_of(session, msg),
            )

        except Exception as e:
            logger.exception("Error streaming session %s", session_id)
            await ws.enqueue_send({
                "type": "session_event",
                "session_id": session_id,
                "execution_path": session.execution_path,
                "event": {"type": "error", "message": str(e),
                          "_command_id": command_id},
            })

        # Close the retention buffer: a `_turn_sentinel` marks the buffered
        # turn as FINISHED, so a proxy that restarts after this point replays
        # to a clean turn close instead of waiting on a live stream.
        state = self.turn_state.get(session_id)
        buffer = self.turn_buffers.get(session_id)
        if state is not None and state.get("command_id") == command_id:
            state["active"] = False
            if buffer is not None:
                state["seq"] += 1
                buffer.append({"type": "_turn_sentinel",
                               "command_id": command_id,
                               "_seq": state["seq"]})

        # Signal end-of-turn so the proxy can yield DONE and release the turn.
        # Echo ``command_id`` so the proxy can correlate this marker with the
        # originating send_message. This MUST precede the file-change scan
        # below: on a large workspace the scan takes far longer than the
        # proxy's post-stop drain budget, so a marker sent after it arrives
        # once the turn already concluded — it then sits in the queue as a
        # stale leftover, and once an autonomous turn (e.g. a background-
        # agent nudge) interleaves, the marker accounting goes permanently
        # one turn behind: every response persists one prompt late and the
        # final turn's response is lost (live repro 2026-07-21, delegated
        # worker chat). The proxy's RemoteExecutionLayer filters on this id.
        # The memory guard ended the engine in this turn: the platform says so,
        # once. Else what the session says of an end it made itself
        # (``take_turn_end``: a daemon dropped for an interrupt it did not take).
        ended_for_memory = getattr(session, "ended_for_memory", False)
        session.ended_for_memory = False
        take = getattr(session, "take_turn_end", None)
        own_end = take() if take is not None else {}
        await ws.enqueue_send({
            "type": "turn_ended",
            "session_id": session_id,
            "command_id": command_id,
            **({"reason": "memory"} if ended_for_memory else own_end),
        })

        # Scan for file changes after the marker: file_changed frames are
        # applied by the proxy independently of turn state (they carry
        # agent_slug so the write routes into the right per-agent dir with
        # no session lookup), so delivering them after DONE only defers the
        # sync by the scan duration — exactly what already happened whenever
        # the scan overran the old drain window. The scan moves nothing: each
        # change is claimed on the loop as it is queued, so a turn cut while
        # the scan runs leaves every change to the next one.
        try:
            changes = await asyncio.to_thread(session.detect_file_changes)
            await file_sync.report_changes(ws, changes, session_id=session_id,
                                           agent_slug=session.agent_slug)
        except Exception:
            logger.exception("Error detecting file changes for %s", session_id)

        # A session with a post-turn stdout drainer (the Claude CLI): if the
        # proxy flagged a still-pending backgrounded command on its stop_turn,
        # keep draining + forwarding stdout post-turn so the command's
        # completion frame (emitted idle, after the turn) reaches the proxy's
        # bg-command monitor. No-op unless drain_bg was requested; the next
        # send_message cancels it. (A persistent-forwarder engine has none.)
        if hasattr(session, "start_bg_drain"):
            async def _fwd_bg(ev):
                # Tagged with THIS (finished) turn's command id: the proxy's
                # stale filter only drops mismatched result/error events, so
                # the drain's task_updated completion frames still reach the
                # bg-command registry even mid-next-turn.
                ev["_command_id"] = command_id
                await ws.enqueue_send({
                    "type": "session_event",
                    "session_id": session_id,
                    "execution_path": session.execution_path,
                    "event": ev,
                })
            session.start_bg_drain(_fwd_bg)

    async def stop_turn(self, msg: dict) -> None:
        """Proxy is asking the current send_message loop to exit (turn over).
        ``drain_bg`` (set when background work is still pending) arms the
        session's post-turn stdout drainer once this turn's loop exits, for
        ``drain_bg_s`` seconds (the proxy's background-work ceiling).
        ``stream_between_turns`` (a platform that reads every line between
        turns, ``between_turns_stream`` in the capabilities) keeps it running
        with no time bound."""
        session_id = msg.get("session_id", "")
        session = self.sessions.get(session_id)
        if isinstance(session, CLISession):
            session.request_stop_turn(drain_bg=msg.get("drain_bg", False),
                                      drain_bg_s=msg.get("drain_bg_s"),
                                      stream=bool(msg.get("stream_between_turns", False)))
        elif session and hasattr(session, "request_stop_turn"):
            session.request_stop_turn(drain_bg=msg.get("drain_bg", False))

    async def control_response(self, msg: dict) -> None:
        """Forward a permission answer to the CLI's control channel: the
        decision in the CLI's shape under ``response`` (a 1.8.0 proxy), the
        ``approved`` boolean for an older one."""
        session_id = msg.get("session_id", "")
        session = self.sessions.get(session_id)
        if not session:
            return
        if not hasattr(session, "send_permission_response"):
            return
        request_id = msg.get("request_id", "")
        approved = bool(msg.get("approved", False))
        response = msg.get("response")
        await session.send_permission_response(
            request_id, approved, response=response if isinstance(response, dict) else None,
        )

    async def interrupt_turn(self, msg: dict) -> None:
        """Soft-stop the current turn: write ``control_request {interrupt}``
        into the CLI's stdin — the same frame the platform's local layer uses.

        The CLI closes the turn with a normal result event that flows back
        through the running read loop, so the subprocess and its MCP sidecars
        SURVIVE for the next prompt (no re-warm, on every OS — a stdin frame
        has no signal/console semantics). No ack frame: the proxy watches the
        turn close itself and escalates to the hard ``abort`` if it doesn't
        (dead process, dropped frame).
        """
        session_id = msg.get("session_id", "")
        session = self.sessions.get(session_id)
        if session is None or not hasattr(session, "send_control_request"):
            return
        proc = getattr(session, "proc", None)
        if proc is None or proc.returncode is not None:
            logger.warning(
                "interrupt_turn: CLI process not running for %s — proxy "
                "watchdog will escalate to abort", session_id,
            )
            return
        try:
            await session.send_control_request("interrupt")
            logger.info("interrupt_turn: sent graceful interrupt to %s", session_id)
        except (OSError, RuntimeError) as e:
            logger.warning(
                "interrupt_turn: control write failed for %s: %s", session_id, e,
            )

    async def abort(self, msg: dict, ws: "SatelliteWSClient | None" = None) -> None:
        """Abort a running session, then ack.

        The ack tells the platform the graceful kill (SIGINT → flush →
        tree-kill) is fully complete, so it can drain any events the dying CLI
        flushed during the abort window before auto-resuming — without it those
        stale events (e.g. a buffered image) leak into the next turn, and the
        next message can race the still-dying process.
        """
        session_id = msg.get("session_id", "")
        session = self.sessions.get(session_id)
        if session:
            await session.abort()
        if ws is not None:
            await ws.enqueue_send({"type": "session_aborted", "session_id": session_id})

    async def _engine_gone(self, session, ws: "SatelliteWSClient", code: int | None) -> None:
        """A session's engine ended with no turn reading it: the platform is
        told (``session_ended`` with the reason), so it sends that session no
        message and frees its place. The session stays held here until the
        platform's close, which cleans up after it. A session closed or
        replaced meanwhile tells nothing: that end was the platform's."""
        if self.sessions.get(session.session_id) is not session:
            return
        await ws.enqueue_send({
            "type": "session_ended", "session_id": session.session_id, "incarnation": session.incarnation,
            "reason": "memory" if getattr(session, "ended_for_memory", False) is True else "exited",
            **({"exit_code": code} if isinstance(code, int) else {}),
        })

    async def close_session(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Clean shutdown of a session."""
        session_id = msg.get("session_id", "")
        command_id = msg.get("command_id", "")
        held = self.sessions.get(session_id)
        wanted = msg.get("incarnation")
        if held is not None and wanted and getattr(held, "incarnation", "") != wanted:
            # Aimed at an earlier object of this id (decided on a report that
            # predates a later start): the live one stays.
            await ws.enqueue_send({"type": "ack", "command_id": command_id, "status": "ok"})
            return
        session = self.sessions.pop(session_id, None)
        # A proxy-commanded close is deliberate — drop the turn retention.
        self.turn_buffers.pop(session_id, None)
        self.turn_state.pop(session_id, None)
        self._release_forward(session_id)

        if session:
            async with close_hold.closing(session_id):
                await session.close()
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "ok",
            })
            await ws.enqueue_send({
                "type": "session_ended",
                "session_id": session_id,
                "exit_code": 0,
            })
        else:
            await ws.enqueue_send({
                "type": "ack",
                "command_id": command_id,
                "status": "ok",
            })

    async def control_request(self, msg: dict) -> None:
        """Forward control request (model/mode change) to CLI via stdin."""
        session_id = msg.get("session_id", "")
        session = self.sessions.get(session_id)
        if not session:
            return
        if not hasattr(session, "send_control_request"):
            return  # a session class without a control channel ignores the frame
        subtype = msg.get("subtype", "")
        kwargs = msg.get("kwargs", {})
        await session.send_control_request(subtype, **kwargs)

    async def credentials_update(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Rotation fan-out: rewrite a scope config dir's CLI credential file
        with a freshly rotated OAuth token (the platform's token fan-out —
        these files are excluded from the generic file sync, this push is
        their only delivery channel). The live CLIs pick the rewrite up on
        their own: Claude via its ``.credentials.json`` mtime-watch /
        401-recovery, Codex via its guarded ``auth.json`` reload. No process
        is touched.
        """
        command_id = msg.get("command_id", "")
        agent_slug = msg.get("agent_slug", "")
        dir_relative = str(msg.get("dir_relative", ""))
        kind = msg.get("kind", "")
        content = msg.get("content")
        error_msg = note = ""
        try:
            # The target is constrained to exactly what the platform writes at
            # session start: an engine's scope config dir inside the agent
            # tree — the kind names the engine's row, the row names the dir
            # suffix and the file.
            from ..host import auth_paths
            engine = BY_CREDENTIAL_KIND.get(kind)
            parts = dir_relative.replace("\\", "/").split("/")
            if (
                not agent_slug or "/" in agent_slug or "\\" in agent_slug
                or agent_slug in (".", "..")
                or not isinstance(content, dict)
                or engine is None
                # RELATIVE only: an absolute dir_relative would win the join
                # (`agents_dir / slug / "/x"` IS "/x") and relocate the
                # credential write anywhere — reject leading separators and
                # drive-qualified forms alongside traversal.
                or Path(dir_relative).is_absolute()
                or parts[0] == "" or ":" in parts[0]
                or not auth_paths.is_authorized_relative_path("/".join(parts))
                or not session_homes.sign_in_dir(parts, engine.config_dir)
            ):
                raise ValueError(f"invalid credentials_update target: "
                                 f"{agent_slug!r}/{dir_relative!r} kind={kind!r}")
            if not self.shares_folders and await asyncio.to_thread(
                    sync_mounts.away_now, self.config.agents_dir / agent_slug, "/".join(parts)) is not None:
                raise ValueError(sync_mounts.FOLDER_AWAY)
            filename = engine.credential_filename
            # A home takes a sign-in only while its session runs here, not closing.
            target_dir = (session_homes.write_sign_in_beneath(
                self.config.agents_dir, agent_slug, "/".join(parts), filename, content, engine.config_dir)
                if not session_homes.is_home_dir(parts, engine.config_dir)
                or close_hold.runs_unclosed(parts[-1], self.sessions, self.pty_sessions) else None)
            if target_dir is None:
                note = "session gone, not written"
            # A session that re-warms its own dead process (Codex) writes the
            # file again from its start config: that copy follows the
            # rotation too, or a revive would put the spawn's token back.
            for session in self.sessions.values():
                home = (getattr(session, "_engine_dir", None)
                        or getattr(session, f"_{engine.config_dir.lstrip('.')}_dir", None))
                session_config = getattr(session, "config", None)
                if (target_dir is not None and home is not None and isinstance(session_config, dict)
                        and Path(home) == target_dir):
                    session_config[engine.credential_payload_key] = dict(content)
            logger.info("credentials_update: %s %s/%s/%s", note or "rewrote",
                        agent_slug, dir_relative, filename)
        except Exception as e:  # noqa: BLE001  # the ack carries any failure back to the platform
            log = logger.warning if isinstance(e, session_homes.FolderAtSignIn) else logger.exception
            log("credentials_update failed: %s", e)
            error_msg = str(e)
        await ws.enqueue_send({
            "type": "ack",
            "command_id": command_id,
            "status": "error" if error_msg else "ok",
            **({"error": error_msg} if error_msg else {}),
            **({"note": note} if note and not error_msg else {}),
        })

    # -----------------------------------------------------------------
    # Codex and steer commands
    # -----------------------------------------------------------------

    async def codex_compact(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Manual Codex thread compaction RPC (proxy
        ``RemoteExecutionLayer.compact`` → ``CodexSession.compact``). Always
        acks — ``{ok, post_tokens|reason}`` — so the proxy never waits out the
        timeout on a refusal."""
        command_id = msg.get("command_id", "")
        session_id = msg.get("session_id", "")
        session = self.sessions.get(session_id)
        compact = getattr(session, "compact", None)
        result = None
        reason = ""
        if compact is None:
            reason = ("session not found" if session is None
                      else "not a codex app-server session")
        else:
            try:
                result = await compact()
                if result is None:
                    reason = "compaction refused (turn active?) or failed"
            except Exception as e:
                logger.exception("codex_compact failed for %s", session_id[:8])
                reason = str(e)
        ack = {
            "type": "ack", "command_id": command_id, "status": "ok",
            "ok": result is not None,
            "post_tokens": (result or {}).get("post_tokens"),
        }
        if result is None:
            ack["reason"] = reason
        await ws.enqueue_send(ack)

    async def steer_turn(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Mid-turn steering RPC (proxy ``RemoteExecutionLayer.steer`` → the
        session's ``steer``: ``CodexSession`` since 0.5.98 under the
        ``codex_steer`` frame, ``CLISession`` since 0.5.128 under
        ``steer_turn``; both frames land here). ``steered`` is STRICT — True
        only when the engine took the text: the proxy's caller queues the
        message otherwise, so a false positive would lose user input."""
        command_id = msg.get("command_id", "")
        session_id = msg.get("session_id", "")
        text = msg.get("text", "") or ""
        session = self.sessions.get(session_id)
        steer = getattr(session, "steer", None)
        steered = False
        if steer is not None and text:
            try:
                steered = bool(await steer(text))
            except Exception:
                logger.exception("steer_turn failed for %s", session_id[:8])
                steered = False
        await ws.enqueue_send({
            "type": "ack", "command_id": command_id, "status": "ok",
            "steered": steered,
        })

    async def codex_bg_terminals(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """Background-terminal list RPC (proxy bg-command drain →
        ``CodexSession.list_background_terminals``). Always acks —
        ``{ok, terminals|reason}`` — so the proxy never waits out the timeout.
        ``ok`` False means NO list was obtained; the proxy resolves nothing
        (fail-closed), so a soft failure here must never claim an empty list."""
        command_id = msg.get("command_id", "")
        session_id = msg.get("session_id", "")
        session = self.sessions.get(session_id)
        lister = getattr(session, "list_background_terminals", None)
        terminals = None
        reason = ""
        if lister is None:
            reason = ("session not found" if session is None
                      else "not a codex app-server session")
        else:
            try:
                terminals = await lister()
                if terminals is None:
                    reason = "list failed (daemon busy/dead?)"
            except Exception as e:
                logger.exception("codex_bg_terminals failed for %s", session_id[:8])
                reason = str(e)
                terminals = None
        ack = {
            "type": "ack", "command_id": command_id, "status": "ok",
            "ok": terminals is not None,
            "terminals": terminals,
        }
        if terminals is None:
            ack["reason"] = reason
        await ws.enqueue_send(ack)

    # ------------------------------------------------------------------
    # App servers and app steps
    # ------------------------------------------------------------------

    async def app_server_start(self, msg: dict, ws: "SatelliteWSClient") -> None:
        await self.app_servers.start(msg, ws)

    async def app_server_stop(self, msg: dict, ws: "SatelliteWSClient") -> None:
        await self.app_servers.stop(msg, ws)

    async def app_server_sweep(self, msg: dict, ws: "SatelliteWSClient") -> None:
        await self.app_servers.sweep(msg, ws)

    async def step_run(self, msg: dict, ws: "SatelliteWSClient") -> None:
        """An app step (0.5.122): the script and the
        payload land in the private steps directory, the hash is checked,
        the interpreter the script names runs in the synced folder the
        proxy chose, the output streams as ``step_output`` frames and the
        ack carries the verdict. ``step_runner`` does the work."""
        from . import step_runner
        if self.config.compute:
            await step_runner.run_compute_step(msg, ws, self.config, self.local_tunnel_port, self._steps)
            return
        await step_runner.run_step(msg, ws, self.config.agents_dir, self.local_tunnel_port,
                                   self._steps)

    def kill_steps(self, reason: str) -> int:
        """Every running step killed (the link dropped): the proxy marks the
        delivery dead on its side, and a script must not keep running for a
        platform that can no longer hear it."""
        from . import step_runner
        return step_runner.kill_running(self._steps, reason)

