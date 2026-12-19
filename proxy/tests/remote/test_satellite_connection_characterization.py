"""Characterization of the satellite connection manager
(``core/remote/satellite_connection.py``): the frame types it dispatches, what it
does with a machine's frames (the queue items, the acks resolved, the writes it
asks to persist, the callbacks it calls, the frames it sends back), its commands
and their acks, and what it answers of a machine's capacity, each compared with a
golden file.

A real manager and its writer run against a fake machine at the far end of
the socket (``_Machine``: a websocket that records what it is sent and answers
a command as the test says). A module split moves the manager's methods into
mixins of their own and the answers stay the same. Only other modules are
patched: the machine store's writes, the remote layer, the sign-in's tools
run, the link and terminal registries. A later change of an answer records
its golden again, with its reason in the commit.
"""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import re

import pytest

from auth.path_policy import SecurityContext
from core import background, placement
from core.placement import PlacementCapabilities
from core.remote import remote_pty, satellite_link
from core.remote.satellite_connection import SatelliteConnectionManager
from core.session import interactive_registry, session_manager, session_state
from services.remote import tools_ahead
from storage import remote_store
from tests.fixtures.characterization.golden_master import check_golden

MACHINE = "sat-char-1"
OTHER = "sat-other-1"
REPORT = "report-1"
CAPS = {"os": "linux", "installed_clis": ["claude"], "engines": ["claude-code-cli", "codex-cli"],
        "tunnel_ok": True}
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class _Ids:
    """Replaces a random command id by its order of appearance."""

    def __init__(self) -> None:
        self.ids: dict[str, str] = {}

    def __call__(self, value):
        if isinstance(value, dict):
            return {k: self(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        if isinstance(value, str):
            return _UUID.sub(lambda m: self.ids.setdefault(m.group(0), f"<cmd{len(self.ids) + 1}>"), value)
        return value


class _Socket:
    def __init__(self, machine: _Machine) -> None:
        self.machine = machine
        self.closed: list | None = None

    async def send_text(self, text: str) -> None:
        if self.closed is not None:
            raise RuntimeError("the socket is closed")
        self.machine.took(json.loads(text))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = [code, reason]


class _Machine:
    """A satellite at the far end of the socket: every frame the writer sends
    is recorded, and ``answer(frame)`` (a reply or None) goes back through
    the manager's ``handle_message``, as the receive loop hands one over."""

    def __init__(self, world: _World, machine_id: str = MACHINE, capabilities: dict | None = None,
                 answer=None) -> None:
        self.world, self.machine_id = world, machine_id
        self.capabilities = dict(CAPS if capabilities is None else capabilities)
        self.answer = answer
        self.sent: list[dict] = []
        self.answering: set[asyncio.Future] = set()
        self.ws: _Socket | None = None
        self.conn = None

    async def connect(self, **kw):
        self.ws = _Socket(self)
        self.conn = await self.world.cm.register(
            self.machine_id, self.ws, dict(self.capabilities), satellite_version="9.9.9",
            report_id=REPORT, **kw)
        return self.conn

    def took(self, frame: dict) -> None:
        self.sent.append(frame)
        reply = self.answer(frame) if self.answer is not None else None
        if reply is not None:
            task = asyncio.ensure_future(self.say(reply))
            self.answering.add(task)
            task.add_done_callback(self.answering.discard)

    async def say(self, msg: dict) -> None:
        await self.world.cm.handle_message(self.machine_id, msg)

    def taken(self) -> list:
        sent, self.sent = self.sent, []
        return self.world.ids(sent)


class _Layer:
    """The remote layer as the manager reads it: no session held, no port
    moved, and the engines it was told are gone."""

    def __init__(self) -> None:
        self.gone: list = []

    def owns_session(self, session_id: str) -> bool:
        return False

    def moved_port_idle_sessions(self, machine_id: str) -> list:
        return []

    async def sync_all_agents_on_reconnect(self, machine_id: str) -> None:
        return None

    def note_engine_gone(self, machine_id, session_id, gone, incarnation) -> bool:
        self.gone.append([machine_id, session_id, gone, incarnation])
        return session_id == "s-held"

    def took_back(self, session_id: str) -> None:
        return None


class _Terminal:
    """An interactive session the platform holds for a terminal on a machine."""

    def __init__(self, target: str) -> None:
        self.target = target
        self.chat_id = ""
        self.turn_open = False
        self.escape_kept = False
        self.fed: list = []
        self.statuses: list = []

    def feed_transcript_lines(self, lines, ack_offset=None) -> None:
        self.fed.append({"lines": list(lines), "ack_offset": ack_offset})

    def notify_status(self, state: str) -> None:
        self.statuses.append(state)

    def cold_flush_back(self) -> None:
        return None

    def escape_back(self) -> None:
        return None


class _World:
    """One test's manager, with the stores and registries it reaches faked."""

    def __init__(self, monkeypatch) -> None:
        self.mp = monkeypatch
        self.cm = SatelliteConnectionManager()
        self.ids = _Ids()
        self.writes: list = []
        self.layer = _Layer()
        self.terminals: dict[str, _Terminal] = {}
        monkeypatch.setattr(session_manager, "_remote_layer", self.layer)
        monkeypatch.setattr(remote_store, "get_remote_machine", lambda machine_id: None)
        monkeypatch.setattr(remote_store, "update_machine_status", self._status)
        monkeypatch.setattr(remote_store, "update_machine_capabilities",
                            lambda machine_id, caps: self.writes.append(["caps", machine_id, json.loads(json.dumps(caps))]))
        monkeypatch.setattr(remote_store, "set_paused",
                            lambda machine_id, paused: self.writes.append(["paused", machine_id, paused]))
        monkeypatch.setattr(remote_store, "record_update_result",
                            lambda machine_id, **kw: self.writes.append(["update_result", machine_id, kw]))
        monkeypatch.setattr(remote_store, "set_pending_update",
                            lambda machine_id, pending: self.writes.append(["pending_update", machine_id, pending]))

        async def _no_tools_run(machine_id: str) -> None:
            return None

        monkeypatch.setattr(tools_ahead, "after_signin", _no_tools_run)
        for name, empty in (("_alive_hooks", list), ("_terminal_claims", list), ("_terminals_lost_hooks", list),
                            ("_idle_hooks", list), ("_reported", set), ("_adopting", dict)):
            monkeypatch.setattr(satellite_link, name, empty())
        for name, empty in (("_remote_ptys", dict), ("_away", set), ("_reported_opens", dict)):
            monkeypatch.setattr(remote_pty, name, empty())

    def _status(self, machine_id, status, last_seen=None) -> None:
        self.writes.append(["status", machine_id, status, "<iso>" if last_seen else last_seen])

    def terminal(self, session_id: str, target: str = MACHINE) -> _Terminal:
        term = self.terminals[session_id] = _Terminal(target)
        self.mp.setitem(interactive_registry._sessions, session_id, term)
        return term

    async def settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0)
        await self.cm.drain_persists()
        for _ in range(20):
            await asyncio.sleep(0)

    def written(self) -> list:
        writes, self.writes = self.writes, []
        return writes

    async def close(self) -> None:
        remote_pty._remote_ptys.clear()
        for machine_id in list(self.cm.get_connected_machines()):
            conn = self.cm.get_connection(machine_id)
            for session_id in list(conn.session_queues):
                self.cm.remove_session_queue(machine_id, session_id)
            await self.cm.deregister(machine_id)
        await self.cm.drain_persists()
        loop = asyncio.get_running_loop()
        tasks = [t for t in background.running() if t.get_loop() is loop and t is not asyncio.current_task()]
        if tasks:
            await asyncio.wait(tasks, timeout=2.0)


@pytest.fixture
def world(monkeypatch):
    return _World(monkeypatch)


async def _connected(world: _World, **kw) -> _Machine:
    machine = _Machine(world, **kw)
    await machine.connect()
    await world.settle()
    machine.taken()
    world.written()
    return machine


def _queued(queue: asyncio.Queue) -> list:
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


# ---------------------------------------------------------------------------
# The frame table
# ---------------------------------------------------------------------------

def test_the_frame_types_the_platform_handles():
    """The types are the contract with every satellite in the field; which method handles one is
    not, only that it is there and awaits."""
    handlers = SatelliteConnectionManager._FRAME_HANDLERS
    for frame_type, name in handlers.items():
        assert inspect.iscoroutinefunction(getattr(SatelliteConnectionManager, name, None)), (frame_type, name)
    check_golden("satellite-connection/frame-types", sorted(handlers))


# ---------------------------------------------------------------------------
# A sign-in and a drop
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sign_in_and_drop_with_a_session_held(world):
    heard: list = []
    world.cm.set_link_callback(heard.append)
    machine = _Machine(world, capabilities={**CAPS, "active_sessions": 1, "local_tunnel_port": 40100})
    try:
        conn = await machine.connect(name="Studio")
        await world.settle()

        def answers() -> dict:
            return {
                "connected": world.cm.is_connected(MACHINE),
                "machines": world.cm.get_connected_machines(),
                "attached": world.cm.is_session_stream_attached(MACHINE, "s-1"),
                "in_grace": world.cm.is_session_in_grace(MACHINE, "s-1"),
                "dropped_recently": world.cm.machine_dropped_recently(MACHINE),
                "name": world.cm.satellite_name(MACHINE),
                "version": world.cm.satellite_version(MACHINE),
                "os": world.cm.satellite_os(MACHINE),
                "engines": sorted(world.cm.satellite_engines(MACHINE)),
                "tunnel": [world.cm.tunnel_ok(MACHINE), world.cm.tunnel_port(MACHINE)],
                "link_callback": heard[:],
            }

        signed_in = {"sent": machine.taken(), "persisted": world.written(), **answers()}
        queue = world.cm.create_session_queue(MACHINE, "s-1", "claude-code-cli")
        held = {"maxsize": queue.maxsize, **answers()}
        await world.cm.deregister(MACHINE, expected=conn)
        await world.settle()
        dropped = {"sent": machine.taken(), "persisted": world.written(), **answers()}
        await world.cm.deregister(MACHINE, expected=conn)
        stale = {"persisted": world.written(), "link_callback": heard[:]}
        again = await machine.connect()
        await world.settle()
        back = {"same_queue": again.session_queues.get("s-1") is queue, "persisted": world.written(),
                **answers()}
        check_golden("satellite-connection/sign-in-and-drop", {
            "signed_in": signed_in, "session_queue": held, "dropped": dropped,
            "stale_drop": stale, "signed_in_again": back})
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# A machine's frames
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_heartbeat_frames(world):
    machine = await _connected(world)
    try:
        conn = machine.conn

        def view() -> dict:
            return json.loads(json.dumps({
                "clock_offset_known": conn.clock_offset is not None,
                "agent_fingerprints": conn.agent_fingerprints, "synced_fingerprints": conn.synced_fingerprints,
                "load": conn.load, "reported_sessions": conn.reported_sessions,
                "sessions_reported": conn.sessions_reported, "memory": conn.memory,
                "tunnel": [conn.tunnel_ok, conn.capabilities.get("local_tunnel_port")],
            }))

        frames = [
            ("a full heartbeat", {"type": "heartbeat", "timestamp": "2024-01-01T00:00:00",
                                  "agent_fingerprints": {"alpha": "fp-1"}, "load": {"cpu_pct": 12.5, "mem_pct": 40.0},
                                  "active_sessions": 2, "local_tunnel_port": 40100,
                                  "memory": {"total_bytes": 8 << 30, "available_bytes": 2 << 30, "known": True}}),
            ("the next one", {"type": "heartbeat", "timestamp": "not a time",
                              "agent_fingerprints": {"alpha": "fp-2", "beta": "fp-b", "gamma": 3},
                              "load": "high", "active_sessions": 0, "tunnel_ok": False,
                              "memory": {"known": False}}),
            ("a bare one", {"type": "heartbeat"}),
        ]
        steps = []
        for name, frame in frames:
            await machine.say(frame)
            await world.settle()
            steps.append({"step": name, "sent": machine.taken(), "persisted": world.written(), **view()})
        await world.cm.handle_message("sat-away-1", {"type": "heartbeat", "active_sessions": 4})
        await world.settle()
        steps.append({"step": "from a machine not connected", "sent": machine.taken(), "persisted": world.written()})
        check_golden("satellite-connection/heartbeat", steps)
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_cli_status_and_pause_frames(world):
    machine = await _connected(world)
    try:
        frames = [
            ("the engines' binaries reported", {"type": "cli_status", "clis": {
                "claude": {"version": "2.1.300", "path": "/usr/bin/claude"},
                "codex": {"version": 5, "path": "/opt/" + "x" * 400},
                "gemini": {"version": "1", "path": "/usr/bin/gemini"},
                "evil": "not a dict"}}),
            ("no table", {"type": "cli_status", "clis": ["claude"]}),
            ("a pause", {"type": "pause"}),
        ]
        steps = []
        for name, frame in frames:
            await machine.say(frame)
            await world.settle()
            steps.append({"step": name, "cli_status": machine.conn.capabilities.get("cli_status"),
                          "sent": machine.taken(), "persisted": world.written()})
        await world.cm.handle_message("sat-away-1", frames[0][1])
        await world.settle()
        steps.append({"step": "from a machine not connected", "persisted": world.written()})
        check_golden("satellite-connection/cli-status", steps)
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_session_event_frames(world):
    machine = await _connected(world)
    lines: list = []
    world.cm.set_line_listener(lines.append)
    here = SecurityContext(role="manager", username="alice", agent="char-agent", is_admin_agent=False,
                           placement=PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id=MACHINE))
    there = dataclasses.replace(here, placement=dataclasses.replace(here.placement, machine_id=OTHER))
    session_state.set_session_security("s-kept", here)
    session_state.set_session_security("s-elsewhere", there)
    try:
        queue = world.cm.create_session_queue(MACHINE, "s-1", "claude-code-cli", maxsize=1)
        frames = [
            {"type": "session_event", "session_id": "s-1", "event": {"type": "assistant", "n": 1}},
            {"type": "session_event", "session_id": "s-1", "event": {"type": "assistant", "n": 2}},
            {"type": "session_event", "session_id": "s-kept", "event": {"type": "assistant", "n": 3}},
            {"type": "session_event", "session_id": "s-kept"},
            {"type": "session_event", "session_id": "s-elsewhere", "event": {"type": "assistant", "n": 4}},
            {"type": "session_event", "session_id": "s-unknown", "event": {"type": "assistant", "n": 5}},
        ]
        for frame in frames:
            await machine.say(frame)
        await world.settle()
        check_golden("satellite-connection/session-event", {
            "queue": _queued(queue),
            "line_listener": lines,
            "held": {sid: world.cm.take_held_lines(MACHINE, sid) for sid in ("s-kept", "s-elsewhere", "s-unknown")},
            "held_again": world.cm.take_held_lines(MACHINE, "s-kept"),
            "sent": machine.taken(), "persisted": world.written(),
        })
    finally:
        for sid in ("s-kept", "s-elsewhere"):
            session_state.cleanup_session_permission_state(sid)
        await world.close()


@pytest.mark.asyncio
async def test_turn_ended_frames(world):
    machine = await _connected(world)
    try:
        queue = world.cm.create_session_queue(MACHINE, "s-1", "claude-code-cli", maxsize=50)
        frames = [
            {"type": "turn_ended", "session_id": "s-1", "command_id": "c-1"},
            {"type": "turn_ended", "session_id": "s-1", "command_id": "c-2", "reason": "interrupted",
             "exit_code": 1, "last_line": "kept out"},
            {"type": "turn_ended", "session_id": "s-1", "command_id": "c-3", "reason": "exited", "exit_code": 3,
             "last_line": "  Error:\n   the   engine\tstopped  "},
            {"type": "turn_ended", "session_id": "s-1", "reason": "exited", "exit_code": True,
             "last_line": "y" * 400},
            {"type": "turn_ended", "session_id": "s-1", "command_id": "c-5", "reason": "exited",
             "exit_code": "3", "last_line": "   "},
            {"type": "turn_ended", "session_id": "s-1", "command_id": "c-6", "reason": "memory"},
            {"type": "turn_ended", "session_id": "s-1", "command_id": "c-7", "reason": "tired"},
            {"type": "turn_ended", "session_id": "s-1", "command_id": "c-8", "reason": 7},
            {"type": "turn_ended", "session_id": "s-other", "command_id": "c-9"},
        ]
        for frame in frames:
            await machine.say(frame)
        await world.settle()
        check_golden("satellite-connection/turn-ended", {
            "queue": _queued(queue), "sent": machine.taken(), "persisted": world.written()})
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_session_ended_frames(world):
    machine = await _connected(world)
    try:
        queue = world.cm.create_session_queue(MACHINE, "s-1", "claude-code-cli", maxsize=50)
        frames = [
            {"type": "session_ended", "session_id": "s-1", "exit_code": 0},
            {"type": "session_ended", "session_id": "s-1", "reason": "interrupted"},
            {"type": "session_ended", "session_id": "s-1", "reason": "exited", "exit_code": 137,
             "last_line": " killed ", "incarnation": "inc-2"},
            {"type": "session_ended", "session_id": "s-held", "reason": "memory", "incarnation": 4},
            {"type": "session_ended", "session_id": "s-other"},
        ]
        for frame in frames:
            await machine.say(frame)
        await world.settle()
        check_golden("satellite-connection/session-ended", {
            "queue": _queued(queue), "engines_gone": world.layer.gone,
            "sent": machine.taken(), "persisted": world.written()})
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_session_aborted_frames(world):
    machine = await _connected(world)
    try:
        out = {}
        for armed in (False, True):
            queue = world.cm.create_session_queue(MACHINE, "s-1", "claude-code-cli", maxsize=50)
            for n in range(3):
                queue.put_nowait({"type": "assistant", "n": n})
            if armed:
                world.cm.arm_abort_acked(MACHINE, "s-1")
            await machine.say({"type": "session_aborted", "session_id": "s-1"})
            await world.settle()
            out["armed" if armed else "not armed"] = {
                "left_in_queue": _queued(queue),
                "ack_waited": await world.cm.wait_abort_acked(MACHINE, "s-1", timeout=0.5),
                "ack_waited_again": await world.cm.wait_abort_acked(MACHINE, "s-1", timeout=0.01),
                "sent": machine.taken(), "persisted": world.written(),
            }
            world.cm.remove_session_queue(MACHINE, "s-1")
        world.cm.arm_abort_acked(MACHINE, "s-2")
        await machine.say({"type": "session_aborted", "session_id": "s-2"})
        out["armed with no queue"] = {"ack_waited": await world.cm.wait_abort_acked(MACHINE, "s-2", timeout=0.5)}
        check_golden("satellite-connection/session-aborted", out)
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_pty_alive_frames_and_the_lines_held_for_a_terminal(world):
    """The terminal report of a sign-in: a terminal the platform holds no
    entry for is offered to the terminal claims, its held transcript lines
    reach the one a claim took back, and the rest are closed as orphans."""
    machine = await _connected(world)
    asked: list = []
    reports: list = []
    adopted: list = []

    async def claim(machine_id, ids):
        # Takes "t-claimed" back as a claim does: its entry and its handle.
        asked.append([machine_id, sorted(ids)])
        world.terminal("t-claimed")
        remote_pty.adopt_remote_pty(machine_id=machine_id, session_id="t-claimed", rows=24, cols=80,
                                    on_output=lambda data: None)
        return {"t-claimed"}

    async def hook(report):
        reports.append({"machine_id": report.machine_id, "headless": sorted(report.headless),
                        "terminals": sorted(report.terminals), "complete": report.complete,
                        "sessions": list(report.sessions), "other_sessions": report.other_sessions,
                        "report_id": report.report_id, "current": report.is_current()})

    async def sessions_alive(machine_id, sessions, others):
        adopted.append([machine_id, sessions, others])

    satellite_link.add_terminal_claim(claim, name="char")
    satellite_link.add_alive_report_hook(hook, name="char")
    world.cm.set_sessions_alive_callback(sessions_alive)
    try:
        for sid, lines in (("t-claimed", ["line one", "line two", 5]), ("t-orphan", ["orphan's line"])):
            await machine.say({"type": "transcript_lines", "session_id": sid, "lines": lines, "offset": 9})
        await machine.say({"type": "pty_alive", "report_id": REPORT,
                           "session_ids": ["t-orphan", "t-claimed", 5],
                           "open_tokens": {"t-orphan": "tok-1", "t-claimed": "tok-2", "t-gone": "tok-3"}})
        await world.settle()
        terminals = {
            "claims_asked": asked,
            "fed": world.terminals["t-claimed"].fed,
            "statuses": world.terminals["t-claimed"].statuses,
            "held_by_the_platform": sorted(remote_pty.machine_pty_session_ids(MACHINE)),
            "adopted_open": remote_pty._remote_ptys[(MACHINE, "t-claimed")].open_token,
            "sent": machine.taken(),
            "report_before_sessions": reports[:],
        }
        await machine.say({"type": "sessions_alive", "report_id": REPORT, "sessions": [{"session_id": "h-1"}],
                           "other_sessions": [{"session_id": "h-2"}, "junk"]})
        await world.settle()
        headless = {"adoption_callback": adopted, "reports": reports[:], "sent": machine.taken()}
        await machine.say({"type": "pty_alive", "report_id": "report-older", "session_ids": ["t-late"]})
        await machine.say({"type": "sessions_alive", "report_id": "report-older", "sessions": []})
        await world.settle()
        older = {"claims_asked": asked[1:], "adoption_callback": adopted[1:], "reports": reports[1:],
                 "sent": machine.taken()}
        check_golden("satellite-connection/pty-alive", {
            "terminals": terminals, "sessions": headless, "an older report's frames": older,
            "persisted": world.written()})
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_transcript_lines_frames(world):
    machine = await _connected(world)
    try:
        mine = world.terminal("t-mine")
        theirs = world.terminal("t-theirs", target=OTHER)
        frames = [
            {"type": "transcript_lines", "session_id": "t-mine", "lines": ["a", "b"], "offset": 120},
            {"type": "transcript_lines", "session_id": "t-mine", "lines": ["c"], "offset": True},
            {"type": "transcript_lines", "session_id": "t-mine", "lines": None},
            {"type": "transcript_lines", "session_id": "t-theirs", "lines": ["forged"], "offset": 1},
        ]
        for frame in frames:
            await machine.say(frame)
        await world.cm.ack_transcript_lines(MACHINE, "t-mine", 120)
        await world.cm.ack_transcript_lines(MACHINE, "t-mine", 121, open_token="tok-9")
        await world.settle()
        check_golden("satellite-connection/transcript-lines", {
            "fed_to_the_owner": mine.fed, "fed_to_another_machines": theirs.fed,
            "sent": machine.taken(), "persisted": world.written()})
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_mcp_install_progress_frames(world):
    machine = await _connected(world)
    heard: list = []

    def plain(msg):
        heard.append(["plain", msg])

    async def awaited(msg):
        heard.append(["awaited", msg])

    def broken(msg):
        heard.append(["broken", msg])
        raise ValueError("the listener failed")

    try:
        world.cm.register_install_progress("cmd-plain", plain)
        world.cm.register_install_progress("cmd-awaited", awaited)
        world.cm.register_install_progress("cmd-broken", broken)
        frames = [
            {"type": "mcp_install_progress", "command_id": "cmd-plain", "mcp": "files", "phase": "download", "pct": 10},
            {"type": "mcp_install_progress", "command_id": "cmd-awaited", "mcp": "files", "phase": "venv"},
            {"type": "mcp_install_progress", "command_id": "cmd-broken", "phase": "done"},
            {"type": "mcp_install_progress", "command_id": "cmd-unknown", "phase": "done"},
            {"type": "mcp_install_progress", "phase": "no command"},
        ]
        for frame in frames:
            await machine.say(frame)
        world.cm.unregister_install_progress("cmd-plain")
        world.cm.unregister_install_progress("cmd-never")
        await machine.say(frames[0])
        await world.settle()
        check_golden("satellite-connection/mcp-install-progress", {
            "heard": heard, "sent": machine.taken(), "persisted": world.written()})
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_frames_of_no_known_type_are_ignored(world):
    machine = await _connected(world)
    try:
        conn = machine.conn
        before = json.dumps(conn.capabilities, sort_keys=True)
        out = []
        for frame in ({"type": "nope"}, {"type": "Heartbeat"}, {"type": "_frame_ack"}, {"type": 5},
                      {"type": ["heartbeat"]}, {"type": None}, {}):
            try:
                await machine.say(frame)
                raised = None
            except Exception as e:  # noqa: BLE001  # the answer recorded is whether one raises
                raised = f"{type(e).__name__}: {e}"
            out.append({"frame": frame, "raised": raised})
        await world.settle()
        check_golden("satellite-connection/unknown-frames", {
            "frames": out, "sent": machine.taken(), "persisted": world.written(),
            "capabilities_unchanged": json.dumps(conn.capabilities, sort_keys=True) == before})
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# Commands and their acks
# ---------------------------------------------------------------------------

def _answer(frame: dict) -> dict | None:
    cid = frame.get("command_id")
    kind = frame.get("type")
    if kind == "probe_ok":
        return {"type": "ack", "command_id": cid, "status": "ok", "alive": True}
    if kind == "probe_err":
        return {"type": "ack", "command_id": cid, "status": "error", "error": "disk full"}
    if kind == "probe_err_bare":
        return {"type": "ack", "command_id": cid, "status": "error"}
    if kind == "probe_mem":
        return {"type": "ack", "command_id": cid, "status": "error", "reason": "machine_memory",
                "error": "This computer has 300 MB free; the session waits."}
    if kind == "probe_mem_bare":
        return {"type": "ack", "command_id": cid, "status": "error", "reason": "machine_memory"}
    if kind == "probe_away":
        return {"type": "ack", "command_id": cid, "status": "error", "reason": "unmounted",
                "error": "The agent's folder on this computer is on a disk that is not connected. "
                         "Connect the disk and try again."}
    return None


async def _outcome(awaitable) -> dict:
    try:
        return {"result": await awaitable}
    except Exception as e:  # noqa: BLE001  # the answer recorded is the error a caller meets
        return {"error": [type(e).__name__, str(e)]}


@pytest.mark.asyncio
async def test_send_command_and_its_ack(world):
    machine = await _connected(world, answer=_answer)
    try:
        cm = world.cm
        cases = []
        for name, msg, kw in (
            ("acked", {"type": "probe_ok", "session_id": "s-1"}, {"command_id": "cmd-ok"}),
            ("acked, an id of its own", {"type": "probe_ok"}, {}),
            ("nacked", {"type": "probe_err"}, {"command_id": "cmd-err"}),
            ("nacked with no error", {"type": "probe_err_bare"}, {"command_id": "cmd-err-bare"}),
            ("refused for the machine's memory", {"type": "probe_mem"}, {"command_id": "cmd-mem"}),
            ("refused for memory, no sentence", {"type": "probe_mem_bare"}, {"command_id": "cmd-mem-bare"}),
            ("refused for a disk that is not connected", {"type": "probe_away"}, {"command_id": "cmd-away"}),
            ("never answered", {"type": "probe_silent"}, {"command_id": "cmd-silent", "timeout": 0.05}),
        ):
            outcome = await _outcome(cm.send_command(MACHINE, msg, **kw))
            await world.settle()
            cases.append({"case": name, **world.ids(outcome), "the_machine_read": machine.taken(),
                          "the_frame_after": world.ids(msg)})
        task = asyncio.ensure_future(_outcome(cm.send_command(MACHINE, {"type": "probe_silent"},
                                                              command_id="cmd-other", timeout=0.2)))
        await world.settle()
        await cm.handle_message(OTHER, {"type": "ack", "command_id": "cmd-other", "status": "ok"})
        cases.append({"case": "acked by another machine", **await task, "the_machine_read": machine.taken()})
        cases.append({"case": "a machine not connected",
                      **await _outcome(cm.send_command("sat-away-1", {"type": "probe_ok"}))})
        await cm.handle_message(MACHINE, {"type": "ack", "command_id": "cmd-ok", "status": "ok"})
        cases.append({"case": "a late ack of a finished command", "sent": machine.taken()})
        check_golden("satellite-connection/send-command", {"cases": cases, "persisted": world.written()})
    finally:
        await world.close()


@pytest.mark.parametrize(("folder", "words"), [
    ("", "The agent's folder on studio-pc is on a disk that is not connected. Connect the disk and try again."),
    ("workspace/archive",
     "The folder archive on studio-pc is on a disk that is not connected. Connect the disk and try again."),
], ids=["the agent's folder", "an inner folder"])
@pytest.mark.asyncio
async def test_a_start_refused_for_a_disk_names_the_folder_and_the_computer(world, folder, words):
    """What the person reads names the computer and the folder the computer
    named, never "this computer", whatever the program's own words."""
    from core.remote.connection.commands import CommandRefused

    def answer(frame):
        return {"type": "ack", "command_id": frame.get("command_id"), "status": "error", "reason": "unmounted",
                "folder": folder, "error": "The agent's folder is on a disk that is not connected."}

    machine = await _connected(world, answer=answer)
    machine.conn.name = "studio-pc"
    try:
        with pytest.raises(CommandRefused) as refused:
            await world.cm.send_command(MACHINE, {"type": "start_session"}, command_id="cmd-start")
        assert str(refused.value) == words and "this computer" not in str(refused.value)
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_a_start_the_computer_refused_for_its_silent_exit_names_the_computer(world):
    """OtoDock's exit there took no connection, also after its heal: the
    person reads the computer's sentence, never the program's own words."""
    from core.remote.connection.commands import CommandRefused

    def answer(frame):
        return {"type": "ack", "command_id": frame.get("command_id"), "status": "error", "reason": "exit_silent",
                "error": "OtoDock's credential exit on this computer does not answer"}

    machine = await _connected(world, answer=answer)
    machine.conn.name = "studio-pc"
    try:
        with pytest.raises(CommandRefused) as refused:
            await world.cm.send_command(MACHINE, {"type": "start_session"}, command_id="cmd-start")
        assert str(refused.value) == ("The satellite on studio-pc did not answer, so the agent could not run. "
                                      "Try again in a few minutes.")
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_send_command_waits_failed_when_the_machine_goes(world):
    machine = await _connected(world)
    try:
        cm = world.cm
        out = {}
        waiting = asyncio.ensure_future(_outcome(cm.send_command(MACHINE, {"type": "probe_silent"},
                                                                 command_id="cmd-drop", timeout=5.0)))
        await world.settle()
        old_ws = machine.ws
        await machine.connect()
        out["replaced by a new connection"] = {**await waiting, "old_socket_closed": old_ws.closed}
        waiting = asyncio.ensure_future(_outcome(cm.send_command(MACHINE, {"type": "probe_silent"},
                                                                 command_id="cmd-drop-2", timeout=5.0)))
        await world.settle()
        await cm.deregister(MACHINE)
        out["dropped"] = await waiting
        out["the_machine_read"] = machine.taken()
        await world.settle()
        out["persisted"] = world.written()
        check_golden("satellite-connection/send-command-dropped", out)
    finally:
        await world.close()


@pytest.mark.asyncio
async def test_begin_command_and_its_ack(world):
    machine = await _connected(world, answer=_answer)
    try:
        cm = world.cm
        out = {}
        command_id, future = await cm.begin_command(MACHINE, {"type": "probe_err"})
        out["nacked: the ack unjudged"] = {"command_id": world.ids(command_id),
                                           **world.ids(await _outcome(asyncio.wait_for(future, 1.0)))}
        command_id, future = await cm.begin_command(MACHINE, {"type": "probe_ok"})
        out["acked"] = {"command_id": world.ids(command_id),
                        **world.ids(await _outcome(asyncio.wait_for(future, 1.0)))}
        command_id, future = await cm.begin_command(MACHINE, {"type": "probe_silent"})
        await world.settle()
        cm.forget_command(command_id)
        await cm.handle_message(MACHINE, {"type": "ack", "command_id": command_id, "status": "ok"})
        out["forgotten, then acked late"] = {"cancelled": future.cancelled()}
        cm.forget_command("cmd-never")
        command_id, future = await cm.begin_command(MACHINE, {"type": "probe_silent"})
        await world.settle()
        await cm.deregister(MACHINE)
        out["the machine dropped"] = world.ids(await _outcome(future))
        out["a machine not connected"] = await _outcome(cm.begin_command(MACHINE, {"type": "probe_ok"}))
        out["the_machine_read"] = machine.taken()
        check_golden("satellite-connection/begin-command", out)
    finally:
        await world.close()


# ---------------------------------------------------------------------------
# A machine's capacity
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_capacity_and_concurrency_stats(world):
    memory = {"total_bytes": 16 << 30, "available_bytes": 600 << 20, "swap_free_bytes": 0, "capped": True}
    machines = [
        ("cap-rec-1", {"os": "linux", "recommended_max_sessions": 2, "active_sessions": 2}, {"name": "Studio"}),
        ("cap-mem-1", {"os": "linux", "recommended_max_sessions": 1, "active_sessions": 5, "memory": memory,
                       "memory_guard": True}, {}),
        ("cap-none-1", {"os": "darwin"}, {}),
        ("cap-cmp-1", {"os": "linux", "memory": memory, "active_sessions": 0}, {"compute": True}),
    ]
    try:
        for machine_id, caps, kw in machines:
            await _Machine(world, machine_id, caps).connect(**kw)
        await world.settle()
        cm = world.cm
        ids = [m[0] for m in machines] + ["sat-away-1"]
        steps = []

        def step(name) -> None:
            steps.append({"step": name, "at_capacity": {mid: cm.machine_at_capacity(mid) for mid in ids},
                          "stats": cm.concurrency_stats()})

        step("signed in")
        await cm.handle_message("cap-rec-1", {"type": "heartbeat", "active_sessions": 1,
                                              "load": {"cpu_pct": 55.5, "mem_pct": 61.0}})
        await cm.handle_message("cap-none-1", {"type": "heartbeat", "active_sessions": 3})
        step("heartbeats")
        cm.note_max_sessions("cap-rec-1", 1)
        cm.note_max_sessions("cap-mem-1", 3)
        cm.note_max_sessions("sat-away-1", 1)
        step("the admin's ceilings")
        cm.note_max_sessions("cap-rec-1", None)
        cm.debit_reported_session("cap-rec-1")
        cm.debit_reported_session("cap-rec-1")
        cm.debit_reported_session("cap-cmp-1")
        step("the ceiling taken off, two closes debited")
        check_golden("satellite-connection/capacity", steps)
    finally:
        await world.close()
