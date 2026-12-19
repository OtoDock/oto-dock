"""A command the platform waits an answer for, across a drop of the link.

The platform's own ``send_command``, ``register`` and ``deregister`` (the real
connection manager) against the paired computer's own client
(``satellite/transport/ws_client.py``: ``_dispatch_frame``, ``RunOnce``, the
writer and its lanes), joined by two in-memory roads a test cuts. The
program's session manager is a stand-in that runs each start, message,
terminal's open and steer once and answers it as the real one does, through
the client's control lane. What a test says the program does, it does.

A cut can swallow a frame on its way: one the platform wrote that the
program never read, or one the program wrote that the platform never read
(the kernel took it, then the link died).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from core.remote import satellite_connection as sc

MACHINE = "m-link"


class _Program:
    """The program's session manager, as far as these commands reach: each
    one it ran, and its answer through the client. ``gate``, while set,
    holds the work before it answers."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, str]] = []
        self.gate: asyncio.Event | None = None

    async def _run(self, msg: dict, client, **answer) -> None:
        self.ran.append((msg["type"], msg.get("command_id", "")))
        if self.gate is not None:
            await self.gate.wait()
        await client.enqueue_send({"type": "ack", "command_id": msg["command_id"], "status": "ok", **answer})

    async def start_session(self, msg, client):
        await self._run(msg, client, session_id=msg.get("session_id", ""))

    async def send_message(self, msg, client):
        await self._run(msg, client)

    async def pty_open(self, msg, client):
        await self._run(msg, client, pid=4242)

    async def steer_turn(self, msg, client):
        await self._run(msg, client, steered=True)


class _Road:
    """One direction of one connection: frames read in order, until it closes.
    What was on it when it closed is never read."""

    def __init__(self, deliver) -> None:
        self.open = True
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task = asyncio.create_task(self._read(deliver))

    async def _read(self, deliver) -> None:
        while True:
            frame = await self._queue.get()
            await deliver(frame)

    def carry(self, frame: dict) -> None:
        self._queue.put_nowait(frame)

    async def close(self) -> None:
        self.open = False
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task


class _PlatformSocket:
    """The platform's side of one connection (``send_text``, ``close``)."""

    def __init__(self, link: Link, road: _Road) -> None:
        self.link, self.road = link, road

    async def send_text(self, text: str) -> None:
        if not self.road.open:
            raise RuntimeError("the socket is closed")
        frame = json.loads(text)
        self.link.written.append(frame)
        if self.link.swallow(self.link.lose_to_program, frame):
            return
        self.road.carry(frame)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.road.open = False


class _ProgramSocket:
    """The program's side of one connection (``send``, ``state``)."""

    def __init__(self, link: Link, road: _Road) -> None:
        self.link, self.road = link, road

    @property
    def state(self):
        return State.OPEN if self.road.open else State.CLOSED

    async def send(self, raw: str) -> None:
        if not self.road.open:
            raise ConnectionClosed(None, None)
        frame = json.loads(raw)
        if self.link.swallow(self.link.lose_to_platform, frame):
            return
        self.road.carry(frame)


class Link:
    """One paired program and the platform's manager, joined by roads.

    ``boot`` is the id of the program's process it signs in with
    (``runs_once``), "" for a program that does not say it."""

    def __init__(self, cm, boot: str = "boot-a") -> None:
        self.cm = cm
        self.program = _Program()
        self.boot = boot
        self.client = self._new_client()
        self.conn = None
        self.roads: tuple[_Road, _Road] | None = None
        self.writer: asyncio.Task | None = None
        self.lose_to_program: list[str] = []
        self.lose_to_platform: list[str] = []
        self.heard: list[dict] = []
        self.written: list[dict] = []

    def _new_client(self):
        from satellite.transport import ws_client
        return ws_client.SatelliteWSClient(SimpleNamespace(), self.program)

    @staticmethod
    def swallow(losing: list[str], frame: dict) -> bool:
        if frame.get("type") in losing:
            losing.remove(frame["type"])
            return True
        return False

    async def connect(self, *, writing: bool = True):
        """A sign-in. ``writing`` False: the program's writer starts later
        (``write``), as one still busy with what its lanes hold."""
        to_program = _Road(self._program_reads)
        to_platform = _Road(self._platform_reads)
        self.roads = (to_program, to_platform)
        self.client._ws = _ProgramSocket(self, to_platform)
        self.client._authenticated = True
        self.writer = None
        if writing:
            self.write()
        capabilities = {"runs_once": self.boot} if self.boot else {}
        self.conn = await self.cm.register(MACHINE, _PlatformSocket(self, to_program), capabilities,
                                           satellite_version="9.9.9")
        return self.conn

    def write(self) -> None:
        self.writer = asyncio.create_task(self.client._writer_loop())

    async def _program_reads(self, frame: dict) -> None:
        await self.client._dispatch_frame(frame.get("type"), frame)

    async def _platform_reads(self, frame: dict) -> None:
        self.heard.append(frame)
        await self.cm.handle_message(MACHINE, frame)

    async def cut(self) -> None:
        """The link dies on the program's side: its roads close and its
        connect loop ends the writer. The platform has not noticed yet."""
        if self.roads is not None:
            for road in self.roads:
                await road.close()
        if self.writer is not None:
            self.writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.writer
        self.client._ws = None
        self.client._authenticated = False

    async def cut_way_back(self) -> None:
        """Only the program's way back dies: it still reads, and what it
        writes stays on its lanes."""
        await self.roads[1].close()
        if self.writer is not None:
            self.writer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.writer
        self.client._ws = None

    async def drop(self) -> None:
        """The link dies and the platform's handler deregisters."""
        conn, self.conn = self.conn, None
        await self.cut()
        if conn is not None:
            await self.cm.deregister(MACHINE, expected=conn)

    def restart_program(self, boot: str) -> None:
        """The program restarts: a new process, its own id, no memory."""
        self.boot = boot
        self.client = self._new_client()

    def answers(self, command_id: str) -> list[dict]:
        return [f for f in self.heard if f.get("type") == "ack" and f.get("command_id") == command_id]


async def settle(rounds: int = 30) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def link(monkeypatch):
    from core.session import session_manager
    from services.engines import token_fanout
    from storage import remote_store
    manager = sc.SatelliteConnectionManager()
    monkeypatch.setattr(sc, "_connection_manager", manager)
    monkeypatch.setattr(sc, "_persist_write", lambda *a, **k: None)
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda mid: None)
    caught_up: list[str] = []

    async def _caught_up(machine_id):
        caught_up.append(machine_id)
    monkeypatch.setattr(token_fanout, "machine_signed_in", _caught_up)
    layer = SimpleNamespace(_sessions={}, _cm=manager, took_back=lambda session_id: None,
                            owns_session=lambda sid: False, moved_port_idle_sessions=lambda mid: [])
    monkeypatch.setattr(session_manager, "_remote_layer", layer)
    rig = Link(manager)
    rig.caught_up = caught_up
    await rig.connect()
    yield rig
    await rig.drop()
    for timer in list(manager._grace_timers.values()) + list(manager._pty_grace_timers.values()):
        timer.cancel()
    await manager.drain_persists()


def _send(link: Link, kind: str = "send_message", *, timeout: float = 5.0) -> asyncio.Task:
    frame = {"type": kind, "session_id": "s-1", "prompt": "summarise the report"}
    return asyncio.create_task(link.cm.send_command(MACHINE, frame, timeout=timeout))


def _sent_id(link: Link) -> str:
    """The id of the one command the test sent, as the platform wrote it."""
    [cid] = {f["command_id"] for f in link.written if f.get("type") in _KINDS}
    return cid


_KINDS = ("start_session", "send_message", "pty_open", "steer_turn", "codex_steer")


# -- the orders around one command --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_message_the_program_never_read_runs_once_at_the_return(link):
    link.lose_to_program.append("send_message")
    wait = _send(link)
    await settle()
    cid = _sent_id(link)
    await link.drop()
    assert not wait.done() and link.program.ran == []
    await link.connect()
    ack = await asyncio.wait_for(wait, 2)
    assert ack["status"] == "ok" and link.program.ran == [("send_message", cid)]
    assert link.caught_up == [MACHINE, MACHINE]


@pytest.mark.asyncio
async def test_a_message_whose_answer_was_lost_is_answered_again_and_runs_once(link):
    link.lose_to_platform.append("ack")
    wait = _send(link)
    await settle()
    cid = _sent_id(link)
    assert link.program.ran == [("send_message", cid)] and not wait.done()
    await link.drop()
    await link.connect()
    ack = await asyncio.wait_for(wait, 2)
    assert ack["command_id"] == cid and link.program.ran == [("send_message", cid)]


@pytest.mark.asyncio
async def test_an_answer_queued_at_the_drop_and_the_answer_again_end_one_wait(link):
    """The program ran the message while the link was down: its answer waits
    on the lane, the command comes again, and both answers reach the
    platform. The first ends the wait, the second finds none."""
    await link.cut_way_back()
    wait = _send(link)
    await settle()
    cid = _sent_id(link)
    assert link.program.ran == [("send_message", cid)] and not wait.done()
    await link.drop()
    await link.connect()
    await asyncio.wait_for(wait, 2)
    await settle()
    assert link.program.ran == [("send_message", cid)]
    assert len(link.answers(cid)) == 2 and cid not in link.cm._pending_acks


@pytest.mark.asyncio
async def test_a_message_still_running_at_the_return_is_not_run_twice(link):
    link.program.gate = asyncio.Event()
    wait = _send(link)
    await settle()
    cid = _sent_id(link)
    await link.drop()
    await link.connect()
    await settle()
    assert link.program.ran == [("send_message", cid)] and not wait.done()
    link.program.gate.set()
    ack = await asyncio.wait_for(wait, 2)
    assert ack["command_id"] == cid and link.program.ran == [("send_message", cid)]


@pytest.mark.asyncio
async def test_a_replaced_connection_sends_the_held_command_once(link):
    """A3: the program signed in again while the platform still held its old
    socket."""
    link.lose_to_program.append("send_message")
    wait = _send(link)
    await settle()
    cid = _sent_id(link)
    old = link.conn
    await link.cut()
    await link.connect()
    ack = await asyncio.wait_for(wait, 2)
    assert ack["command_id"] == cid and link.program.ran == [("send_message", cid)]
    await link.cm.deregister(MACHINE, expected=old)
    assert link.cm._connections.get(MACHINE) is link.conn


@pytest.mark.asyncio
async def test_a_restarted_program_runs_nothing_again_and_the_wait_fails_at_once(link):
    link.lose_to_program.append("send_message")
    wait = _send(link, timeout=30)
    await settle()
    await link.drop()
    link.restart_program("boot-b")
    await link.connect()
    from core.remote.connection.commands import CommandUnanswered
    with pytest.raises(CommandUnanswered, match="not connected"):     # written: the machine may hold it
        await asyncio.wait_for(wait, 2)
    assert link.program.ran == []


@pytest.mark.asyncio
async def test_a_program_that_does_not_run_an_id_once_fails_at_the_drop_as_before(link):
    await link.drop()
    link.restart_program("")
    await link.connect()
    link.lose_to_program.append("send_message")
    wait = _send(link)
    await settle()
    await link.drop()
    with pytest.raises(RuntimeError, match="disconnected"):
        await asyncio.wait_for(wait, 2)
    await link.connect()
    await settle()
    assert link.program.ran == []


@pytest.mark.asyncio
async def test_two_drops_deliver_the_command_once(link):
    link.lose_to_program.extend(["send_message", "send_message"])
    wait = _send(link)
    await settle()
    cid = _sent_id(link)
    await link.drop()
    await link.connect()
    await settle()
    await link.drop()
    await link.connect()
    ack = await asyncio.wait_for(wait, 2)
    assert ack["command_id"] == cid and link.program.ran == [("send_message", cid)]


@pytest.mark.asyncio
async def test_a_command_held_past_the_window_fails_as_a_machine_not_connected(link, monkeypatch):
    """It was written before the drop, so the machine may hold it: it fails
    as not connected, and as unanswered, never as a refusal."""
    from core.remote.connection.commands import CommandUnanswered
    monkeypatch.setattr(sc, "_GRACE_WINDOW_S", 0.05)
    link.lose_to_program.append("send_message")
    wait = _send(link, timeout=30)
    await settle()
    await link.drop()
    with pytest.raises(CommandUnanswered, match="not connected"):
        await asyncio.wait_for(wait, 2)
    await link.connect()
    await settle()
    assert link.program.ran == []


@pytest.mark.asyncio
async def test_a_second_drop_after_a_held_commands_window_fails_it_unanswered(link, monkeypatch):
    """Sent again within its window and lost again, then dropped once more
    after the window: it was written, so it fails as unanswered."""
    from core.remote.connection.commands import CommandUnanswered
    monkeypatch.setattr(sc, "_GRACE_WINDOW_S", 0.3)
    link.lose_to_program.extend(["send_message", "send_message"])
    wait = _send(link, timeout=30)
    await settle()
    await link.drop()
    await link.connect()                          # sent again within the window, lost again
    await settle()
    await asyncio.sleep(0.4)
    await link.drop()
    with pytest.raises(CommandUnanswered, match="not connected"):
        await asyncio.wait_for(wait, 3)
    await link.connect()
    await settle()


@pytest.mark.asyncio
async def test_a_held_wait_that_reaches_its_window_fails_unanswered(link, monkeypatch):
    """A held command's own wait reaches the window before the window's end
    fails it: written, unanswered."""
    import time

    from core.remote.connection.commands import CommandUnanswered, HeldCommand
    monkeypatch.setattr(sc, "_GRACE_WINDOW_S", 0.05)
    future = asyncio.get_running_loop().create_future()
    held = HeldCommand({"type": "send_message"}, "boot-a", 30.0, time.monotonic() + 30.0)
    held.first_drop_at = time.monotonic() - 1.0
    link.cm._pending_acks["cmd-held"] = (MACHINE, future, None)
    try:
        with pytest.raises(CommandUnanswered, match="not connected"):
            await asyncio.wait_for(link.cm._held_ack(MACHINE, "cmd-held", future, held), 2)
    finally:
        link.cm._pending_acks.pop("cmd-held", None)


@pytest.mark.asyncio
async def test_a_written_command_whose_answer_never_came_is_unanswered(link):
    """The frame went out and its wait ran out: the machine may hold it."""
    from core.remote.connection.commands import CommandUnanswered
    link.program.gate = asyncio.Event()           # the program takes it and answers late
    try:
        with pytest.raises(CommandUnanswered, match="timeout"):
            await asyncio.wait_for(_send(link, timeout=0.3), 3)
    finally:
        link.program.gate.set()


@pytest.mark.asyncio
async def test_a_command_with_no_link_before_its_write_is_refused(link):
    """No connection when it is sent: nothing was written, a plain refusal."""
    from core.remote.connection.commands import CommandUnanswered
    await link.drop()
    with pytest.raises(RuntimeError, match="not connected") as caught:
        await asyncio.wait_for(_send(link), 2)
    assert not isinstance(caught.value, CommandUnanswered)


@pytest.mark.asyncio
async def test_the_wait_moves_to_each_send_again(link):
    """A message sent again late in its first wait gets its own timeout from
    the send again: past the first send's own end the wait still runs, and a
    slow answer ends it."""
    import time
    link.lose_to_program.append("send_message")
    link.program.gate = asyncio.Event()
    started = time.monotonic()
    wait = _send(link, timeout=3.0)
    await settle()
    await link.drop()
    await asyncio.sleep(1.5)
    await link.connect()
    for _ in range(200):
        if link.program.ran:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(max(0.0, started + 3.3 - time.monotonic()))   # past the first send's own wait
    assert link.program.ran and not wait.done()
    link.program.gate.set()
    ack = await asyncio.wait_for(wait, 5)
    assert ack["status"] == "ok"


@pytest.mark.asyncio
async def test_a_stop_while_the_command_is_held_sends_nothing_again(link):
    link.lose_to_program.append("send_message")
    wait = _send(link)
    await settle()
    await link.drop()
    wait.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await wait
    await link.connect()
    await settle()
    assert link.program.ran == [] and [f.get("type") for f in link.written].count("send_message") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["start_session", "steer_turn", "codex_steer"])
async def test_a_start_and_a_steer_are_held_too(link, kind):
    link.lose_to_platform.append("ack")
    wait = _send(link, kind)
    await settle()
    cid = _sent_id(link)
    await link.drop()
    await link.connect()
    ack = await asyncio.wait_for(wait, 2)
    assert ack["command_id"] == cid and [c for _k, c in link.program.ran] == [cid]


@pytest.mark.asyncio
async def test_the_repeated_answer_goes_before_what_the_lane_holds(link):
    """The turn's own frames queued behind the first answer while the link was
    down, and still on the lane when the command comes again: the answer sent
    again reaches the platform before them."""
    link.lose_to_platform.append("ack")
    wait = _send(link)
    await settle()
    cid = _sent_id(link)
    await link.drop()
    for n in range(3):
        await link.client.enqueue_send({"type": "session_event", "session_id": "s-1", "_seq": n})
    heard_before = len(link.heard)
    await link.connect(writing=False)
    await settle()
    link.write()
    await asyncio.wait_for(wait, 2)
    await settle()
    after = [f.get("type") for f in link.heard[heard_before:]]
    assert after[:2] == ["ack", "session_event"] and link.answers(cid)


# -- a terminal's open --------------------------------------------------------------------------


async def _open(link: Link) -> asyncio.Task:
    from core.remote import remote_pty
    return asyncio.create_task(remote_pty.spawn_remote_pty(
        machine_id=MACHINE, session_id="t-1", agent_slug="agent", execution_path="claude-code-cli",
        config_payload={}, rows=24, cols=80, on_output=lambda data: None, on_exit=lambda code: None,
        timeout=5))


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [False, True], ids=["never arrived", "arrived and listed"])
async def test_a_terminals_open_held_at_a_drop_gets_its_answer_after_the_report(link, listed, monkeypatch):
    """The report the program sends at its sign-in comes before it reads the
    open sent again: it neither ends the terminal, nor closes it as an
    orphan, nor counts its open turn among the lost."""
    from core.remote import remote_pty
    from core.session import interactive_session
    lost: list = []
    monkeypatch.setattr(link.cm._links, "terminals_lost", lambda mid, gone: lost.extend(gone))
    session = SimpleNamespace(chat_id="c-t1", turn_open=True, escape_kept=False, target=MACHINE,
                              notify_status=lambda state: None)
    monkeypatch.setattr(interactive_session, "get", lambda sid: session if sid == "t-1" else None)
    if listed:
        link.lose_to_platform.append("ack")
    else:
        link.lose_to_program.append("pty_open")
    opening = await _open(link)
    await settle()
    await link.drop()
    link.lose_to_program.append("pty_open")      # the report goes before the open sent again
    await link.connect()
    await link.cm._reconcile_ptys(MACHINE, ["t-1"] if listed else [])
    await settle()
    assert not opening.done() and ("pty_close" not in [f.get("type") for f in link.written]) and lost == []
    handle = remote_pty._remote_ptys.get((MACHINE, "t-1"))
    assert handle is not None and handle.opening and not handle._exit_fired
    await link.drop()
    await link.connect()
    rp = await asyncio.wait_for(opening, 2)
    assert rp.pid == 4242 and not rp.opening and len(link.program.ran) == 1
    remote_pty._remote_ptys.pop((MACHINE, "t-1"), None)



@pytest.mark.asyncio
async def test_a_cancelled_terminals_open_leaves_no_handle(link):
    """The person closed the chat while the open was held: no handle is
    left for the next report to take back with nobody reading it."""
    from core.remote import remote_pty
    link.lose_to_program.append("pty_open")
    opening = await _open(link)
    await settle()
    await link.drop()
    assert (MACHINE, "t-1") in remote_pty._remote_ptys
    opening.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await opening
    assert (MACHINE, "t-1") not in remote_pty._remote_ptys

# -- B7: a start whose computer does not come back ------------------------------------------------


@pytest.mark.asyncio
async def test_a_start_whose_machine_froze_after_the_manifest_ends_with_the_machines_card(link, monkeypatch):
    """The start went out and the computer never came back: the start ends
    at the window as a machine that is not connected, and the warm-up shows
    the computer's card, the person's message named as not sent."""
    from unittest.mock import AsyncMock

    import ws.dashboard  # noqa: F401  (the tail's modules load through it)
    from core.session import warmup_registry
    from ws import dashboard_warmup_tail as tail
    from ws.dashboard_chat_text import MACHINE_GONE_NOT_SENT
    monkeypatch.setattr(sc, "_GRACE_WINDOW_S", 0.05)
    link.lose_to_program.append("start_session")
    start = _send(link, "start_session", timeout=60)
    await settle()
    await link.drop()
    with pytest.raises(RuntimeError) as failed:
        await asyncio.wait_for(start, 2)
    emitted: list[dict] = []
    monkeypatch.setattr(warmup_registry, "emit", AsyncMock(side_effect=lambda cid, frame: emitted.append(frame)))
    w = SimpleNamespace(wcid="c-1", w_pinned=MACHINE, w_place="",
                        msg={"type": "warmup", "text": "summarise the report"})
    await tail.WarmupTail._tail_failed(None, w, tail._TailRun(), "spawn", failed.value)
    assert emitted == [{"type": "warmup_failed", "chat_id": "c-1", "error": MACHINE_GONE_NOT_SENT,
                        "reason": "target_unavailable"}]


# -- a turn's numbered events --------------------------------------------------------------------


async def _events(link: Link, *seqs: int, session: str = "s-1") -> None:
    for seq in seqs:
        await link.client.enqueue_send({"type": "session_event", "session_id": session,
                                        "event": {"type": "assistant", "_command_id": "c-1", "_seq": seq}})
    await settle()


@pytest.mark.asyncio
async def test_a_turns_event_missing_across_a_return_is_logged(link, caplog):
    """Logged only, to size how often a frame is lost on the program's side.
    A session held across a drop keeps its last number with its queue, so a
    jump across the return is logged; one not taken back starts again."""
    caplog.set_level("WARNING", logger="otodock.satellite")
    link.cm.create_session_queue(MACHINE, "s-1", "claude-code-cli")
    await _events(link, 1, 2, 3)
    assert "missing" not in caplog.text
    await _events(link, 5)
    assert "1 event(s) of a turn missing" in caplog.text
    await _events(link, 7, session="s-2")
    caplog.clear()
    await link.drop()
    await link.connect()
    await _events(link, 9)
    assert "s-1: 3 event(s) of a turn missing" in caplog.text
    caplog.clear()
    await _events(link, 12, session="s-2")
    assert "missing" not in caplog.text
