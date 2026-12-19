"""Interactive remote-PTY satellite-reconnect grace.

A satellite↔proxy WS blip must NOT tear down a live remote interactive terminal.
On a drop the proxy holds the machine's ``RemotePtyProcess`` handles (kept in
place in ``core.remote.remote_pty``'s registry) + starts a per-machine grace timer
instead of killing them; the satellite's post-auth ``pty_alive`` reconciles them
on reconnect (re-adopt survivors, exit the dead, close orphans), and
``_expire_pty_grace`` tears them down only if the window lapses.

Runnable two ways: under pytest (when the proxy is NOT live), or standalone via
``python tests/session/test_pty_reconnect_grace.py`` (no pytest/conftest → no DB pool, so
it is safe while the proxy is live).
"""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from tests._terminal import close_all


def _fake_rp(machine_id, session_id, on_exit):
    """A real RemotePtyProcess (registers itself in remote_pty._remote_ptys) with
    recorder callbacks and no live WS — exactly what the reconcile path drives."""
    from core.remote import remote_pty
    return remote_pty.RemotePtyProcess(
        machine_id=machine_id, session_id=session_id, rows=24, cols=80,
        on_output=lambda d: None, on_exit=on_exit, scrollback_limit=1000,
    )


class _FakeSess:
    def __init__(self):
        self.statuses = []
        self.backs = 0

    def notify_status(self, state):
        self.statuses.append(state)

    def cold_flush_back(self):
        self.backs += 1

    def escape_back(self):
        self.escapes_back = getattr(self, "escapes_back", 0) + 1


@pytest.mark.asyncio
async def test_reconcile_classifies_and_acts():
    """reconcile_machine_ptys splits held vs satellite-live into re-adopt / exit /
    orphan, fires on_exit for the dead, and keeps the survivors registered."""
    from core.remote import remote_pty

    exits = []
    _fake_rp("m", "s_alive", on_exit=lambda c: exits.append("s_alive"))
    _fake_rp("m", "s_dead", on_exit=lambda c: exits.append("s_dead"))
    try:
        # Satellite still runs s_alive + an orphan s_orphan; s_dead is gone.
        readopted, exited, orphans = remote_pty.reconcile_machine_ptys(
            "m", ["s_alive", "s_orphan"])
        assert readopted == ["s_alive"]
        assert exited == ["s_dead"]
        assert orphans == ["s_orphan"]
        assert exits == ["s_dead"]                              # dead → on_exit
        assert ("m", "s_dead") not in remote_pty._remote_ptys   # popped
        assert ("m", "s_alive") in remote_pty._remote_ptys      # re-adopted (kept)
    finally:
        remote_pty._remote_ptys.pop(("m", "s_alive"), None)
        remote_pty._remote_ptys.pop(("m", "s_dead"), None)


@pytest.mark.asyncio
async def test_an_exit_of_an_earlier_open_never_ends_the_pty_started_again(monkeypatch):
    """The machine reports an exit after its own teardown and keeps its
    terminals by session id: every open carries a token, the exit names it,
    and the exit of the PTY closed under an id never reaches the one started
    again under that id. A handle taken back (no token) takes the id's exit."""
    from core.remote import remote_pty

    monkeypatch.setattr(remote_pty.RemotePtyProcess, "_send_ff", lambda self, msg: None)
    exits = []
    old = remote_pty.RemotePtyProcess(
        machine_id="mr", session_id="s1", rows=24, cols=80, on_output=lambda d: None,
        on_exit=lambda c: exits.append(("old", c)), scrollback_limit=1000, open_token="tok-old")
    old.close()
    new = remote_pty.RemotePtyProcess(
        machine_id="mr", session_id="s1", rows=24, cols=80, on_output=lambda d: None,
        on_exit=lambda c: exits.append(("new", c)), scrollback_limit=1000, open_token="tok-new")
    try:
        remote_pty.feed_exit("mr", "s1", 0, "tok-old")      # the closed PTY's exit, late
        assert exits == [("old", None)] and not new.closed
        remote_pty.feed_exit("mr", "s1", 3, "tok-new")      # the new PTY's own exit
        assert exits == [("old", None), ("new", 3)] and new.closed
        assert ("mr", "s1") not in remote_pty._remote_ptys
        taken = remote_pty.adopt_remote_pty(machine_id="mr", session_id="s2", rows=24, cols=80,
                                            on_output=lambda d: None, on_exit=lambda c: exits.append(("taken", c)))
        assert taken.open_token == ""
        remote_pty.feed_exit("mr", "s2", 0, "tok-any")      # a taken-back PTY has no token of its own
        assert exits[-1] == ("taken", 0)
        ended = remote_pty.RemotePtyProcess(
            machine_id="mr", session_id="s3", rows=24, cols=80, on_output=lambda d: None,
            on_exit=lambda c: exits.append(("memory", c, ended.exit_reason)), scrollback_limit=1000,
            open_token="tok-3")
        remote_pty.feed_exit("mr", "s3", -9, "tok-3", reason="memory")   # the guard ended its engine
        assert exits[-1] == ("memory", -9, "memory")
    finally:
        remote_pty._remote_ptys.pop(("mr", "s1"), None)
        remote_pty._remote_ptys.pop(("mr", "s2"), None)


@pytest.mark.asyncio
async def test_the_open_and_the_close_name_the_token(monkeypatch):
    from core.remote import remote_pty, satellite_connection
    sent = []

    class _CM:
        async def send_command(self, machine_id, msg, timeout):
            sent.append(msg)
            return {"pid": 7, "open_token": msg["open_token"]}

        async def send_fire_and_forget(self, machine_id, msg):
            sent.append(msg)
    monkeypatch.setattr(satellite_connection, "get_connection_manager", _CM)
    try:
        rp = await remote_pty.spawn_remote_pty(
            machine_id="mt", session_id="s1", agent_slug="a", execution_path="claude-code-cli",
            config_payload={}, rows=24, cols=80, on_output=lambda d: None)
        assert len(rp.open_token) == 16 and sent[0]["open_token"] == rp.open_token
        rp.close()
        await asyncio.sleep(0)
        assert sent[-1] == {"type": "pty_close", "session_id": "s1", "open_token": rp.open_token}
    finally:
        remote_pty._remote_ptys.pop(("mt", "s1"), None)


@pytest.mark.asyncio
async def test_machine_pty_queries():
    from core.remote import remote_pty

    assert not remote_pty.has_machine_ptys("mq")
    _fake_rp("mq", "s1", on_exit=lambda c: None)
    try:
        assert remote_pty.has_machine_ptys("mq")
        assert remote_pty.machine_pty_session_ids("mq") == {"s1"}
    finally:
        remote_pty._remote_ptys.pop(("mq", "s1"), None)


@pytest.mark.asyncio
async def test_reconcile_ptys_readopts_and_cancels_timer():
    """A reconnect with the session still alive: re-adopt (keep the handle),
    cancel the grace timer, notify the viewer "reconnected", reap no orphan."""
    from core.remote import remote_pty
    from core.remote.satellite_connection import SatelliteConnectionManager
    from core.session import interactive_session

    cm = SatelliteConnectionManager()
    cm.send_fire_and_forget = AsyncMock()
    _fake_rp("m3", "s3", on_exit=lambda c: None)

    async def _never():
        await asyncio.sleep(3600)

    cm._pty_grace_timers["m3"] = asyncio.create_task(_never())
    fake = _FakeSess()
    interactive_session._sessions["s3"] = fake
    try:
        await cm._reconcile_ptys("m3", ["s3"])
        assert not cm.is_pty_in_grace("m3")                 # timer cancelled+popped
        assert ("m3", "s3") in remote_pty._remote_ptys      # re-adopted (kept)
        assert fake.statuses == ["reconnected"]
        cm.send_fire_and_forget.assert_not_awaited()        # no orphan close
    finally:
        interactive_session._sessions.pop("s3", None)
        remote_pty._remote_ptys.pop(("m3", "s3"), None)


@pytest.mark.asyncio
async def test_reconcile_ptys_exits_dead_and_closes_orphan():
    """A reconnect where our held session died (gone from pty_alive) AND the
    satellite still runs one we no longer track: exit the dead, pty_close the
    orphan (kills the reverse-orphan / covers a proxy restart)."""
    from core.remote import remote_pty
    from core.remote.satellite_connection import SatelliteConnectionManager

    cm = SatelliteConnectionManager()
    cm.send_fire_and_forget = AsyncMock()
    exits = []
    _fake_rp("m4", "s_dead", on_exit=exits.append)
    try:
        await cm._reconcile_ptys("m4", ["s_orphan"])
        assert exits == [None]                                   # s_dead exited
        assert ("m4", "s_dead") not in remote_pty._remote_ptys
        cm.send_fire_and_forget.assert_awaited_once_with(
            "m4", {"type": "pty_close", "session_id": "s_orphan"})
    finally:
        remote_pty._remote_ptys.pop(("m4", "s_dead"), None)


@pytest.mark.asyncio
async def test_a_terminal_taken_back_is_not_idle_for_its_time_away():
    """A terminal its computer's report takes back counts as heard from at the
    return: the idle reaper does not close it for the time the computer was
    away, when nobody could use it."""
    import time

    from core.remote import remote_pty
    from core.remote.satellite_connection import SatelliteConnectionManager
    from core.session import interactive_session

    cm = SatelliteConnectionManager()
    cm.send_fire_and_forget = AsyncMock()
    _fake_rp("m6", "s6", on_exit=lambda c: None)
    fake = _FakeSess()
    fake.last_activity = time.monotonic() - 10_000.0
    interactive_session._sessions["s6"] = fake
    back = time.monotonic()
    try:
        await cm._reconcile_ptys("m6", ["s6"])
        assert fake.last_activity >= back
        assert fake.backs == 1      # its cold-submit watch judges again from the return
    finally:
        interactive_session._sessions.pop("s6", None)
        remote_pty._remote_ptys.pop(("m6", "s6"), None)


class _Machine:
    """The connection manager as the cold-submit watch reads it: whether the
    terminal's machine is in its window, and when it was last heard from."""

    def __init__(self):
        import time
        self.away = False
        self.heard = time.monotonic()

    def is_pty_in_grace(self, machine_id):
        return self.away

    def get_connection(self, machine_id):
        import types
        return types.SimpleNamespace(last_heartbeat=self.heard, last_transfer_at=0.0, last_frame_at=0.0)


class _Linked(_Machine):
    """``_Machine`` for a registered terminal: what the watch reads is the
    fake's, the rest a real manager's."""

    def __init__(self):
        from core.remote.satellite_connection import SatelliteConnectionManager
        super().__init__()
        self._real = SatelliteConnectionManager()

    def __getattr__(self, name):
        return getattr(self._real, name)


def _cold(monkeypatch):
    """A terminal on a machine whose first prompt's Enter went out a moment
    ago and that no line confirmed yet."""
    import types

    from core.remote import satellite_connection
    from core.session.interactive_session import InteractiveSession
    machine = _Machine()
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: machine)
    s = InteractiveSession.__new__(InteractiveSession)
    s.session_id, s.target = "s-cold", "m-cold"
    s.pty = types.SimpleNamespace(closed=False)
    s._closed = s._closing = s._turn_open = False
    s._loop = asyncio.get_running_loop()
    s._cold_flush_pending = b"summarise the report"
    s._arm_cold_flush_watch()       # as the Enter does; each test looks by itself
    s._cold_flush_watcher.cancel()
    s.typed, s.rows = [], []
    s._emit_to_pty = lambda data, deferred_submit=False: s.typed.append(data)
    s._persist_undelivered_input = s.rows.append
    return s, machine


@pytest.mark.asyncio
async def test_the_cold_watch_types_nothing_again_while_its_computer_is_silent(monkeypatch):
    """Nothing came from the terminal's machine since the Enter's line was due
    (it froze with its socket open, before the Enter or a moment after it, the
    Enter's redraw already sent): the watch types nothing, counts no try and
    writes no undelivered row, and looks again later. Once the machine is heard
    from after that, it looks once more, then judges as before."""
    from core.session import interactive_input
    s, machine = _cold(monkeypatch)
    due = s._cold_flush_enter_at + interactive_input._SUBMIT_TAILS_S[-1]
    for heard in (s._cold_flush_enter_at - 1.0, s._cold_flush_enter_at + 0.3, due - 0.1):
        machine.heard = heard
        for _ in range(4):
            s._check_cold_flush()
            assert not s.typed and not s.rows and s._cold_flush_attempts == 0
            assert s._cold_flush_watcher is not None
        s._cold_flush_watcher.cancel()
    machine.heard = due + 0.1
    s._check_cold_flush()       # heard again: the line it still owes may be on its way
    assert not s.typed and s._cold_flush_stood_down and s._cold_flush_watcher is not None
    s._cold_flush_watcher.cancel()
    s._check_cold_flush()
    assert s.typed == [b"summarise the report"] and s._cold_flush_attempts == 1
    s._clear_cold_flush()


@pytest.mark.asyncio
async def test_the_cold_watch_waits_for_the_line_of_its_own_last_enter(monkeypatch):
    """The first Enter was swallowed and the watch typed the prompt again: that
    Enter's line is waited for as the first one's was, so a machine that froze
    right after it gets no third copy and its chat no undelivered row."""
    from core.session import interactive_input
    s, machine = _cold(monkeypatch)
    s._cold_flush_enter_at -= 6.0   # the first Enter, six seconds ago
    s._cold_flush_heard_after -= 6.0
    first = s._cold_flush_enter_at
    machine.heard = first + interactive_input._SUBMIT_TAILS_S[-1] + 0.5
    s._check_cold_flush()
    assert len(s.typed) == 1
    s._arm_cold_flush_watch()       # the retry's Enter, now
    s._cold_flush_watcher.cancel()
    machine.heard = time.monotonic() + 0.3
    for _ in range(3):
        s._check_cold_flush()
        assert len(s.typed) == 1 and not s.rows and s._cold_flush_attempts == 1
    # A hook stamped after the first Enter still proves the prompt ran.
    assert s._cold_flush_enter_at == first
    s._clear_cold_flush()


@pytest.mark.asyncio
async def test_the_cold_watch_types_nothing_while_its_computer_is_away(monkeypatch):
    """The machine dropped: nothing typed reaches it and no false row is
    written. The watch waits for the terminal's re-adoption, with no tick
    while the machine is away."""
    s, machine = _cold(monkeypatch)
    machine.away = True
    s._check_cold_flush()
    assert not s.typed and not s.rows and s._cold_flush_attempts == 0
    assert s._cold_flush_watcher is None


@pytest.mark.asyncio
async def test_the_cold_watch_tries_again_once_its_terminal_is_taken_back(monkeypatch):
    """The Enter was lost in the drop: the re-adoption arms the watch as an Enter
    does, and a frame of the new link that came before the line was due again
    proves nothing. One after that, and it types the prompt again."""
    from core.session import interactive_input
    s, machine = _cold(monkeypatch)
    machine.away = True
    s._check_cold_flush()
    machine.away = False
    s.cold_flush_back()
    assert s._cold_flush_watcher is not None and s._cold_flush_ask is not None
    s._cold_flush_watcher.cancel()
    machine.heard = time.monotonic() + 0.1
    s._check_cold_flush()
    assert not s.typed
    s.cold_flush_back()
    s._cold_flush_watcher.cancel()
    machine.heard = time.monotonic() + interactive_input._SUBMIT_TAILS_S[-1] + 0.1
    s._check_cold_flush()
    assert s.typed == [b"summarise the report"]
    s._clear_cold_flush()


@pytest.mark.asyncio
async def test_the_cold_watch_types_nothing_until_a_frame_of_the_new_link_came(monkeypatch):
    """Taken back, the terminal's lines sent again open its turn when it ran.
    The watch types nothing until a frame of the new link came, so on a slow
    link those lines are read before it types."""
    s, machine = _cold(monkeypatch)
    machine.away = True
    s._check_cold_flush()
    machine.away = False
    machine.heard = s._cold_flush_enter_at
    s.cold_flush_back()
    s._cold_flush_watcher.cancel()
    s._check_cold_flush()
    assert not s.typed and not s.rows and s._cold_flush_watcher is not None
    s._clear_cold_flush()


async def _sent(monkeypatch, sid, retry_s=0.05):
    """A terminal on a machine, registered as a start does on a stand-in PTY,
    whose first prompt's Enter went out and that no line confirmed. Its watch
    looks ``retry_s`` after the Enter. Returns the session, its machine and
    the undelivered rows its chat gets."""
    from core import concurrency
    from core.remote import satellite_connection
    from core.session import (
        interactive_input,
        interactive_output,
        interactive_session,
        transcript_tool_events as tte,
    )
    from tests._terminal import register
    concurrency.init()
    monkeypatch.setattr(interactive_session, "_lock", None)
    monkeypatch.setattr(concurrency, "_live_available_mb", lambda: 32768)
    monkeypatch.setattr(interactive_input, "_SUBMIT_SETTLE_S", 0.02)
    monkeypatch.setattr(interactive_output, "_SUBMIT_SETTLE_S", 0.02)
    monkeypatch.setattr(interactive_input, "_COLD_RETRY_S", retry_s)
    monkeypatch.setattr(interactive_input, "_SUBMIT_TAILS_S", (retry_s * 0.3, retry_s * 0.8))
    machine = _Linked()
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: machine)
    rows = []
    monkeypatch.setattr(tte, "persist_event", lambda store, chat_id, block: rows.append(block))
    s = await register(session_id=sid, chat_id=f"chat-{sid}", agent_name="agent", target="m-cold")
    s.write_input(b"summarise the quarterly report for the board\r")
    s._mark_ready()
    for _ in range(100):
        if s._cold_flush_enter_at:
            break
        await asyncio.sleep(0.01)
    assert s._cold_flush_enter_at and s._cold_flush_pending
    return s, machine, rows


async def _stood_down(monkeypatch, sid, how="away"):
    """``_sent``, then the watch stood down for its machine before a line
    confirmed the prompt: the machine dropped, or nothing came from it since
    the Enter (frozen with its socket open)."""
    s, machine, rows = await _sent(monkeypatch, sid)
    machine.away = how == "away"
    await asyncio.sleep(0.15)
    assert s._cold_flush_pending and s._cold_flush_attempts == 0 and not rows
    return s, machine, rows


async def _settled(rows):
    for _ in range(50):
        await asyncio.sleep(0.01)
    return [r for r in rows if r.get("subtype") == "undelivered_input"]


@pytest.mark.asyncio
async def test_a_turn_that_comes_back_whole_is_not_typed_again(monkeypatch):
    """The link dropped a moment after the Enter and came back once the turn had
    ended, past the time its Stop hook keeps trying: its lines come in one
    batch that only closes a turn. The prompt ran, so it is not typed again."""
    s, machine, rows = await _sent(monkeypatch, "s-whole")
    try:
        typed: list[bytes] = []
        real = s.pty.write
        s.pty.write = lambda data: (typed.append(bytes(data)), real(data))[1]
        machine.away = True
        await asyncio.sleep(0.15)
        machine.away = False
        s.cold_flush_back()
        s._fold_tail_result({"last_signal": "end_turn", "turn_complete": True, "prompted": True})
        machine.heard = time.monotonic() + 1.0
        assert not await _settled(rows) and not typed
        assert not s._cold_flush_pending and s._cold_flush_watcher is None
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_first_prompt_whose_terminal_does_not_come_back_is_said_undelivered(monkeypatch):
    """The machine came back without the terminal (its program restarted) and
    its report ended it: the prompt the watch stood down for gets its row."""
    s, _machine, rows = await _stood_down(monkeypatch, "s-gone")
    try:
        s.pty._end(None)
        said = await _settled(rows)
        assert len(said) == 1 and "quarterly report" in said[0]["message"]
        assert not s.alive
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["away", "silent"])
async def test_a_persons_close_after_the_stand_down_says_the_prompt_undelivered(monkeypatch, how):
    from core.session import interactive_session
    s, _machine, rows = await _stood_down(monkeypatch, f"s-person-{how}", how)
    try:
        await interactive_session.close_session(s.session_id)
        said = await _settled(rows)
        assert len(said) == 1 and "quarterly report" in said[0]["message"]
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_removed_machine_says_the_prompt_undelivered(monkeypatch):
    """A compute machine removed while away: its terminals close with it."""
    import types

    from core.remote import remote_pty
    from core.session import session_manager
    from services.remote import compute_bootstrap
    s, machine, rows = await _stood_down(monkeypatch, "s-removed")
    monkeypatch.setattr(remote_pty, "machine_pty_session_ids", lambda m: {s.session_id} if m == "m-cold" else set())
    monkeypatch.setattr(session_manager, "_get_remote_layer",
                        lambda: types.SimpleNamespace(session_ids_on=lambda m: []))
    machine.get_connection = lambda m: None
    try:
        await compute_bootstrap.unlink("m-cold")
        said = await _settled(rows)
        assert len(said) == 1 and "quarterly report" in said[0]["message"]
        assert not s.alive
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_terminal_closed_while_its_watch_runs_writes_no_row(monkeypatch):
    """A close while the watch still runs writes none: right after the Enter,
    once the terminal was taken back, and once its machine was heard again and
    the watch typed the prompt again."""
    import time

    from core.session import interactive_session
    s, _machine, rows = await _sent(monkeypatch, "s-running", retry_s=5.0)
    try:
        assert s._cold_flush_watcher is not None
        await interactive_session.close_session(s.session_id)
        assert not await _settled(rows)
    finally:
        await close_all(reason="test-teardown")
    s, machine, rows = await _stood_down(monkeypatch, "s-back")
    try:
        machine.away = False
        monkeypatch.setattr("core.session.interactive_input._COLD_RETRY_S", 5.0)
        s.cold_flush_back()
        assert s._cold_flush_watcher is not None
        await interactive_session.close_session(s.session_id)
        assert not await _settled(rows)
    finally:
        await close_all(reason="test-teardown")
    s, machine, rows = await _stood_down(monkeypatch, "s-heard", "silent")
    try:
        machine.heard = time.monotonic()
        for _ in range(100):                    # the look that hears it again
            if not s._cold_flush_silent:
                break
            await asyncio.sleep(0.005)
        monkeypatch.setattr("core.session.interactive_input._COLD_RETRY_S", 5.0)
        await asyncio.sleep(0.1)
        assert s._cold_flush_attempts == 1 and s._cold_flush_pending
        await interactive_session.close_session(s.session_id)
        assert not await _settled(rows)
    finally:
        await close_all(reason="test-teardown")


# The watch by the clock: a first prompt on a machine that swallows it, falls
# silent or freezes, with the real waits and a time the test moves by itself.

_FIRST = b"summarise the quarterly report for the board"


class _Clock:
    """``time.monotonic`` in the test's hands, and the event loop's timers with
    it: ``to`` moves it from one timer to the next, each run before the next."""

    def __init__(self, monkeypatch):
        self.now = time.monotonic()
        self._timers: list[asyncio.TimerHandle] = []
        loop = asyncio.get_running_loop()
        real = loop.call_later

        def call_later(delay, callback, *args, **kwargs):
            timer = real(delay, callback, *args, **kwargs)
            self._timers.append(timer)
            return timer
        monkeypatch.setattr(loop, "call_later", call_later)
        monkeypatch.setattr(time, "monotonic", lambda: self.now)

    async def to(self, at):
        while True:
            for _ in range(6):
                await asyncio.sleep(0)
            self._timers = [h for h in self._timers if not h.cancelled() and h.when() > self.now]
            if self.now >= at:
                return
            self.now = min([at, *(h.when() for h in self._timers)])


class _Engine:
    """The program in a terminal and the machine it runs on. It loses the first
    ``swallow`` Enters with their text, writes a turn's line ``line_s`` after
    the Enter that ran it, and sends a heartbeat every 20 s from ``beat`` on.
    Everything it prints is a frame of its machine. Times are seconds since the
    first prompt's first Enter."""

    def __init__(self, s, machine, clock, *, swallow=0, line_s=0.8, beat=None):
        self.s, self.machine, self.clock = s, machine, clock
        self.swallow, self.line_s = swallow, line_s
        self.box, self.ran, self.typed, self.asked = b"", [], [], []
        self.frozen, self._held = False, []
        self.start = clock.now
        self.loop = asyncio.get_running_loop()
        machine.send_fire_and_forget = self._frame_for_it
        s.pty.write = self._write
        if beat is not None:
            self.loop.call_later(beat, self._beat)

    def at(self):
        return round(self.clock.now - self.start, 1)

    async def to(self, at):
        await self.clock.to(self.start + at)

    async def said(self):
        """The chat's rows, once the threads that write them are through."""
        await asyncio.to_thread(time.sleep, 0.1)
        return self.rows

    def copies(self):
        """When the first prompt was typed into the terminal again."""
        return [at for at, data in self.typed if data == _FIRST and at > 0]

    def freeze(self):
        self.frozen = True

    def wake(self):
        self.frozen = False
        self.frame()
        held, self._held = self._held, []
        for step in held:
            step()

    def frame(self):
        self.machine.heard = self.clock.now

    def _does(self, step):
        self._held.append(step) if self.frozen else step()

    def _beat(self):
        self._does(self.frame)
        self.loop.call_later(20.0, self._beat)

    async def _frame_for_it(self, machine_id, msg):
        assert (machine_id, msg) == ("m-cold", {"type": "check_session_process", "session_id": self.s.session_id})
        self.asked.append(self.at())
        self.loop.call_later(0.05, self._does, self.frame)

    def _write(self, data):
        self.typed.append((self.at(), bytes(data)))
        self.loop.call_soon(self._does, lambda: self._read(bytes(data)))

    def _read(self, data):
        if data != b"\r":
            self.box += data
        elif self.swallow:
            self.swallow, self.box = self.swallow - 1, b""
        elif self.box.strip():
            self.ran.append(self.box)
            self.box = b""
            self._works()
        self.frame()
        self.s._fanout_output(b"\x1b[0m")

    def _works(self):
        self.loop.call_later(self.line_s, self._line)

    def _line(self):
        if self.frozen:                         # it still has to write it once it runs again
            self._held.append(self._works)
            return
        self.frame()
        self.s._fold_tail_result({"last_signal": "user", "prompted": True})


async def _on_the_clock(monkeypatch, sid, *, windows=False, **engine):
    """A registered terminal whose first prompt's first Enter just went out."""
    from core import concurrency
    from core.remote import satellite_connection
    from core.session import (
        interactive_queue,
        interactive_session,
        transcript_tool_events as tte,
    )
    from tests._terminal import register
    concurrency.init()
    monkeypatch.setattr(interactive_session, "_lock", None)
    monkeypatch.setattr(concurrency, "_live_available_mb", lambda: 32768)
    monkeypatch.setattr(interactive_queue, "MIN_TURN_S", 0.0)
    machine = _Linked()
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: machine)
    clock = _Clock(monkeypatch)
    s = await register(session_id=sid, chat_id=f"chat-{sid}", agent_name="agent", target="m-cold")
    s.remote_os = "windows" if windows else "linux"
    s.write_input(_FIRST + b"\r")
    e = _Engine(s, machine, clock, **engine)
    s._mark_ready()
    while not s._cold_flush_enter_at:
        await clock.to(clock.now + 0.1)
    e.start = s._cold_flush_enter_at
    e.rows = []
    monkeypatch.setattr(tte, "persist_event", lambda store, chat_id, block: e.rows.append(block["subtype"]))
    return s, machine, e


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
async def test_a_quiet_computer_is_asked_and_judged_at_the_first_look(monkeypatch, windows):
    """The terminal swallows every Enter and its computer sends heartbeats alone,
    one of them just before the line was due: the watch asks it for a frame when
    each line is due, so no try waits for the next heartbeat."""
    s, _machine, e = await _on_the_clock(monkeypatch, f"c-quiet-{windows}", windows=windows, swallow=99, beat=4.6)
    try:
        await e.to(40)
        first, second = e.copies()
        assert 4.9 <= first <= 5.2 and 10.5 <= second <= 11.2
        assert len(e.asked) == 3 and 4.0 <= e.asked[0] <= 4.1
        # The third look gave up: the card, at about 17 s, and no Enter after it.
        assert await e.said() == ["undelivered_input"] and not s._cold_flush_pending
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_swallowed_first_prompt_goes_in_before_what_the_person_does_next(monkeypatch):
    """A quiet computer swallowed the first prompt, and the person starts a draft
    or sends another message eight seconds in: the first is in by then, so the
    draft stays the person's own and both messages run."""
    s, _machine, e = await _on_the_clock(monkeypatch, "c-draft", swallow=1, beat=18.0)
    try:
        await e.to(8)
        for key in b"wait, first":
            s.deliver_dashboard_input(bytes([key]), sender_sub="")
        await e.to(40)
        assert e.ran == [_FIRST] and e.box == b"wait, first"
    finally:
        await close_all(reason="test-teardown")
    s, _machine, e = await _on_the_clock(monkeypatch, "c-second", swallow=1, beat=18.0)
    try:
        await e.to(8)
        s.deliver_dashboard_input(b"\x1b[200~and the invoice\x1b[201~\r", composer=True, sender_sub="")
        await e.to(40)
        assert len(e.ran) == 2 and e.ran[0] == _FIRST and b"and the invoice" in e.ran[1]
        assert not await e.said()
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_swallowed_first_prompt_goes_in_before_a_prompt_of_the_platform(monkeypatch):
    """A stored wake or a lane's result queued after the first look finds the
    first prompt running on a quiet computer, and waits for its turn."""
    s, _machine, e = await _on_the_clock(monkeypatch, "c-queue", swallow=1, beat=18.0)
    try:
        await e.to(5.5)
        s.queue_prompt("[a lane's result]", source="delegate")
        await e.to(40)
        assert e.ran == [_FIRST]
        s._fold_tail_result({"last_signal": "end_turn", "turn_complete": True})
        await e.to(60)
        assert len(e.ran) == 2 and b"a lane's result" in e.ran[1]
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_computer_that_wakes_with_its_link_up_runs_the_first_prompt_once(monkeypatch, caplog):
    """It froze a moment after the Enter and runs again before either side dropped
    the link. Its first frame comes before the turn's line: whenever it wakes
    between two looks, nothing is typed again. The wait is logged once."""
    caplog.set_level("INFO", logger="otodock.interactive")
    for n in range(20):
        caplog.clear()
        _s, _machine, e = await _on_the_clock(monkeypatch, f"c-wake-{n}", line_s=1.5)
        try:
            await e.to(0.3)
            e.freeze()
            await e.to(20 + n * 0.25)
            e.wake()
            await e.to(45)
            assert e.ran == [_FIRST] and not e.copies() and not await e.said(), n
            assert sum("waiting for it, nothing typed" in r.getMessage() for r in caplog.records) == 1
        finally:
            await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_first_prompt_lost_in_a_frozen_computer_goes_in_once_it_runs_again(monkeypatch):
    """The wait ends: the second look that hears the computer types the prompt."""
    _s, _machine, e = await _on_the_clock(monkeypatch, "c-lost", swallow=1)
    try:
        await e.to(0.3)
        e.freeze()
        await e.to(22)
        assert not e.copies()
        e.wake()
        await e.to(45)
        (typed,) = e.copies()
        assert 25 <= typed <= 32.5 and e.ran == [_FIRST] and not await e.said()
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_computer_that_freezes_right_after_its_return_gets_no_second_copy(monkeypatch):
    """The link dropped a moment after the Enter and came back a second later, and
    the computer froze before the turn's line went out: the return never
    shortens the wait for that line."""
    s, machine, e = await _on_the_clock(monkeypatch, "c-back", line_s=2.0)
    try:
        await e.to(0.2)
        machine.away = True
        await e.to(1.0)
        machine.away = False
        s.cold_flush_back()
        await e.to(1.2)
        e.frame()                               # the rest of the sign-in's report
        await e.to(1.4)
        e.freeze()
        await e.to(30)
        assert not e.copies() and not await e.said()
        e.wake()
        await e.to(50)
        assert e.ran == [_FIRST] and not e.copies() and not await e.said()
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_machine_frozen_a_moment_after_the_enter_leaves_no_row(monkeypatch):
    """The machine sent the Enter's redraw, froze before its turn's first line,
    was read away and came back: the prompt is typed once, the line it writes
    then opens its turn and the chat gets no undelivered row."""
    s, machine, e = await _on_the_clock(monkeypatch, "c-froze")
    try:
        await e.to(0.3)
        e.freeze()
        await e.to(30)                          # six looks of the watch
        machine.away = True
        await e.to(80)
        assert s._cold_flush_pending and s._cold_flush_attempts == 0 and not e.copies()
        machine.away = False
        e.wake()
        s.cold_flush_back()
        await e.to(100)
        assert e.ran == [_FIRST] and not e.copies() and not await e.said()
    finally:
        await close_all(reason="test-teardown")


_OWN_TURN = [
    {"type": "user", "uuid": "u-own", "origin": {"kind": "task-notification"}, "message": {
        "role": "user", "content": "<task-notification>\n<status>killed</status>\n</task-notification>"}},
    {"type": "assistant", "uuid": "a-own", "message": {
        "id": "msg_own", "role": "assistant", "model": "claude-opus-5-5", "stop_reason": "end_turn",
        "content": [{"type": "text", "text": "The background build was stopped."}]}},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("whose", ["the engine's", "the person's"])
async def test_only_a_batch_with_a_persons_line_confirms_the_first_prompt(monkeypatch, temp_db, whose):
    """A resumed conversation whose engine answers its own notification brings an
    end with no prompt: the first prompt, swallowed, is typed again. The whole
    turn of the prompt itself confirms it."""
    import json

    from core.session import transcript_tailer
    lines = [dict(line) for line in _OWN_TURN]
    if whose == "the person's":
        lines[0] = {"type": "user", "uuid": "u-person", "message": {"role": "user", "content": _FIRST.decode()}}
    await asyncio.to_thread(temp_db.create_chat, "chat-own", "user-admin", "agent")
    batch = await asyncio.to_thread(transcript_tailer.tail_lines, f"t-{whose}", "chat-own", [json.dumps(x) for x in lines])
    assert batch["last_signal"] == "end_turn"
    s, _machine, e = await _on_the_clock(monkeypatch, f"c-{whose[4:7]}", swallow=1, beat=18.0)
    try:
        await e.to(1.5)
        s._fold_tail_result(batch)
        await e.to(20)
        assert len(e.copies()) == (1 if whose == "the engine's" else 0)
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_computer_with_no_connection_is_not_asked():
    """The question goes to a connected machine alone: nothing is kept for its
    return, and the answer, which names no command, does nothing here."""
    from core.remote.satellite_connection import SatelliteConnectionManager
    cm = SatelliteConnectionManager()
    ask = {"type": "check_session_process", "session_id": "s1"}
    await cm.send_fire_and_forget("m-none", ask)
    assert not cm._kept_frames
    waiting = asyncio.get_running_loop().create_future()
    cm._pending_acks["cmd-1"] = ("m1", waiting, None)
    await cm.handle_message("m1", {"type": "ack", "command_id": "", "status": "ok", "alive": False})
    assert not waiting.done() and set(cm._pending_acks) == {"cmd-1"}


@pytest.mark.asyncio
async def test_a_deleted_chat_gets_no_row_at_its_terminals_end(monkeypatch):
    from core.session import interactive_session
    s, _machine, rows = await _stood_down(monkeypatch, "s-deleted")
    try:
        await interactive_session.close_session(s.session_id, reason="chat_deleted")
        assert not await _settled(rows)
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_close_after_a_hook_proved_the_turn_writes_no_row(monkeypatch):
    """A hook of the turn fired after the Enter, and no look read it yet: the
    prompt ran, so the terminal's end writes no undelivered row."""
    from core.session import interactive_session, session_state
    s, _machine, rows = await _stood_down(monkeypatch, "s-hooked")
    try:
        monkeypatch.setattr(session_state, "get_hook_activity", lambda sid: time.monotonic())
        await interactive_session.close_session(s.session_id)
        assert not await _settled(rows)
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_terminal_whose_lines_opened_its_turn_writes_no_row_at_its_close(monkeypatch):
    """Taken back, the lines sent again open the turn the prompt started: a
    close then writes none."""
    from core.session import interactive_session
    s, machine, rows = await _stood_down(monkeypatch, "s-opened")
    try:
        machine.away = False
        s.cold_flush_back()
        s._set_turn_open(True)
        await interactive_session.close_session(s.session_id)
        assert not await _settled(rows)
    finally:
        await close_all(reason="test-teardown")

# -- a Stop given while the terminal's machine is away -------------------------------------------


async def _in_turn(monkeypatch, sid):
    """A terminal on a machine, registered as a start does on a stand-in PTY,
    with its turn open. Returns the session, its machine, and what it typed."""
    from core import concurrency
    from core.remote import satellite_connection
    from core.session import interactive_input, interactive_session
    from tests._terminal import register
    concurrency.init()
    monkeypatch.setattr(interactive_session, "_lock", None)
    monkeypatch.setattr(concurrency, "_live_available_mb", lambda: 32768)
    monkeypatch.setattr(interactive_input, "_COLD_RETRY_S", 0.05)
    monkeypatch.setattr(interactive_input, "_DROPPED_TURN_S", 0.05)
    monkeypatch.setattr(interactive_input, "_DROPPED_TURN_QUIET_S", 0.0)
    machine = _Linked()
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: machine)
    s = await register(session_id=sid, chat_id=f"chat-{sid}", agent_name="agent", target="m-cold")
    s._mark_ready()
    await asyncio.sleep(0.02)
    s._set_turn_open(True)
    typed: list[bytes] = []
    real = s.pty.write
    s.pty.write = lambda data: (typed.append(bytes(data)), real(data))[1]
    return s, machine, typed


def _escapes(typed: list[bytes]) -> int:
    return sum(chunk.count(b"\x1b") for chunk in typed)


def _back(machine, s) -> None:
    """The machine came back and the terminal was taken back: it is heard
    from after the return."""
    machine.away = False
    machine.heard = time.monotonic() + 3600
    s.escape_back()


@pytest.mark.asyncio
async def test_a_stop_while_the_terminals_computer_is_away_types_nothing_and_is_owed(monkeypatch):
    s, machine, typed = await _in_turn(monkeypatch, "e-owed")
    try:
        machine.away = True
        assert s.interrupt_turn() is False
        assert s.escape_kept and _escapes(typed) == 0 and s._dropped_turn_check is None
        assert s._prompt_gates_blocked() == "escape_kept"
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_an_owed_stop_is_typed_once_at_the_return_while_its_turn_is_open(monkeypatch):
    s, machine, typed = await _in_turn(monkeypatch, "e-back")
    try:
        machine.away = True
        s.interrupt_turn()
        machine.away = False
        machine.heard = time.monotonic() - 60        # back, and nothing came on the new link yet
        s.escape_back()
        await asyncio.sleep(0.15)
        assert _escapes(typed) == 0 and s.escape_kept
        machine.heard = time.monotonic() + 3600
        await asyncio.sleep(0.12)
        assert _escapes(typed) == 1 and not s.escape_kept
        _back(machine, s)                            # a second return types nothing
        await asyncio.sleep(0.15)
        assert _escapes(typed) == 1
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_an_owed_stop_is_forgotten_when_its_turn_closed_before_the_return(monkeypatch):
    """The lines sent again close the turn the Stop was for, and another one
    opens: nothing is typed into the new one."""
    s, machine, typed = await _in_turn(monkeypatch, "e-closed")
    try:
        machine.away = True
        s.interrupt_turn()
        s._set_turn_open(False)
        s._set_turn_open(True)
        _back(machine, s)
        await asyncio.sleep(0.2)
        assert _escapes(typed) == 0 and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_an_owed_stop_waits_while_the_terminals_lines_still_come(monkeypatch):
    s, machine, typed = await _in_turn(monkeypatch, "e-lines")
    try:
        machine.away = True
        s.interrupt_turn()
        _back(machine, s)
        await asyncio.sleep(0.02)
        s._lines_at = time.monotonic()               # a line sent again after the return
        await asyncio.sleep(0.05)
        assert _escapes(typed) == 0 and s.escape_kept    # the first look waits one more
        assert await _until(lambda: _escapes(typed) == 1)
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_an_owed_stop_is_typed_while_the_turns_lines_keep_coming(monkeypatch):
    """A busy turn writes a line in every retry: the judge looks once more at
    most, then the Escape goes while the lines still come."""
    s, machine, typed = await _in_turn(monkeypatch, "e-busy")
    try:
        machine.away = True
        s.interrupt_turn()
        _back(machine, s)
        for _ in range(40):
            await asyncio.sleep(0.01)
            s._lines_at = time.monotonic()
            if _escapes(typed):
                break
        assert _escapes(typed) == 1 and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


async def _until(check, rounds: int = 100) -> bool:
    for _ in range(rounds):
        if check():
            return True
        await asyncio.sleep(0.01)
    return check()


async def _typed_before_the_drop(monkeypatch, sid):
    """A Stop typed on a live link, its machine gone before the dropped-turn
    look: the Escape is kept as unproven, nothing closed."""
    s, machine, typed = await _in_turn(monkeypatch, sid)
    cards: list = []
    monkeypatch.setattr(s, "_note_dropped_turn", lambda: cards.append(1))
    machine.heard = time.monotonic() + 3600
    assert s.interrupt_turn() is True and _escapes(typed) == 1
    machine.away = True
    await asyncio.sleep(0.12)
    assert s.escape_kept and cards == [] and s.turn_open
    return s, machine, typed, cards


@pytest.mark.asyncio
async def test_a_stop_typed_with_output_just_before_the_drop_is_kept_unproven(monkeypatch):
    """The terminal wrote in the moments before its machine went away: the
    dropped-turn look asks the machine first, so the Escape is kept, not
    left behind as an answered look."""
    from core.session import interactive_input
    s, machine, typed = await _in_turn(monkeypatch, "e-not-quiet")
    monkeypatch.setattr(interactive_input, "_DROPPED_TURN_QUIET_S", 60.0)
    try:
        machine.heard = time.monotonic() + 3600
        assert s.interrupt_turn() is True
        machine.away = True
        await asyncio.sleep(0.12)
        assert s._escape_kept == "unproven" and s.turn_open
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_stop_typed_before_the_drop_is_not_typed_again_into_a_dropped_turn(monkeypatch):
    """Quiet at the return, with no hook since: the engine dropped the turn
    at the first Escape. The card comes, and no second Escape clears the
    text the engine put back in its input box."""
    s, machine, typed, cards = await _typed_before_the_drop(monkeypatch, "e-unproven-quiet")
    try:
        _back(machine, s)
        assert await _until(lambda: not s.turn_open)
        assert _escapes(typed) == 1 and cards == [1] and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_stop_typed_before_the_drop_is_typed_again_while_its_turn_still_runs(monkeypatch):
    from core.session import session_state
    s, machine, typed, cards = await _typed_before_the_drop(monkeypatch, "e-unproven-runs")
    try:
        monkeypatch.setattr(session_state, "get_hook_activity", lambda sid: time.monotonic())
        _back(machine, s)
        assert await _until(lambda: _escapes(typed) == 2)
        assert cards == [] and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_stop_typed_before_the_drop_is_typed_again_while_its_terminal_still_writes(monkeypatch):
    """The terminal writes after the return and no hook came: the turn runs,
    so the Escape is typed once more and no card says it was dropped."""
    from core.session import interactive_input
    s, machine, typed, cards = await _typed_before_the_drop(monkeypatch, "e-unproven-writes")
    monkeypatch.setattr(interactive_input, "_DROPPED_TURN_QUIET_S", 0.5)
    try:
        s._last_io_at = time.monotonic() - 60
        _back(machine, s)
        s._last_io_at = time.monotonic()             # output after the return
        assert await _until(lambda: _escapes(typed) == 2)
        await asyncio.sleep(0.2)
        assert cards == [] and s.turn_open and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["after the look", "before the look"])
async def test_a_stop_while_away_after_one_typed_before_the_drop_stays_unproven(monkeypatch, order):
    """A Stop typed a moment before the drop, then a second one while the
    computer is away (from another page, where the turn still reads open):
    the Escape typed is not judged yet, so the kept one stays unproven,
    whichever came first, the second Stop or the dropped-turn look."""
    sid = f"e-twice-{order.split()[0]}"
    if order == "after the look":
        s, machine, typed, cards = await _typed_before_the_drop(monkeypatch, sid)
        assert s.interrupt_turn() is False
    else:
        s, machine, typed = await _in_turn(monkeypatch, sid)
        cards = []
        monkeypatch.setattr(s, "_note_dropped_turn", lambda: cards.append(1))
        machine.heard = time.monotonic() + 3600
        assert s.interrupt_turn() is True
        machine.away = True
        assert s.interrupt_turn() is False
        await asyncio.sleep(0.12)
    try:
        assert s._escape_kept == "unproven" and s.turn_open
        _back(machine, s)
        assert await _until(lambda: not s.turn_open)
        assert _escapes(typed) == 1 and cards == [1] and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_message_after_the_stop_waits_behind_it_and_runs_after(monkeypatch):
    """What a person sends from the chat's input box after the Stop waits
    behind the Escape and runs once the stopped turn closed. Keys typed in
    the terminal itself still forget the Escape."""
    from core.session import interactive_queue
    s, machine, typed = await _in_turn(monkeypatch, "e-message")
    try:
        machine.away = True
        s.interrupt_turn()
        assert s.deliver_dashboard_input(b"do the second part instead\r", composer=True) is True
        assert s.escape_kept and len(s._prompt_queue) == 1
        assert b"second part" not in b"".join(typed)
        _back(machine, s)
        assert await _until(lambda: _escapes(typed) == 1)
        assert b"second part" not in b"".join(typed)
        s._set_turn_open(False)
        monkeypatch.setattr(interactive_queue, "_INJECT_QUIET_S", 0.0)
        s.created_at = 0.0
        await s._try_drain_prompt_queue()
        assert await _until(lambda: b"second part" in b"".join(typed))
        joined = b"".join(typed)
        assert joined.index(b"\x1b") < joined.index(b"second part")
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["behind a stop", "a short one", "behind a question", "a deleted chat"])
async def test_a_message_held_behind_a_stop_gets_its_row_when_its_terminal_ends(monkeypatch, held):
    """The computer came back without the terminal while a message from the
    chat's input box waited behind the kept Stop, or an answer waited behind
    a parked question: nothing sends it by itself, and the chat gets the row
    of a message that did not reach the agent, with its text, short or long.
    A deleted chat gets none."""
    from core.remote import remote_pty
    from core.session import (
        interactive_session,
        session_delivery,
        transcript_tool_events as tte,
    )
    s, machine, typed = await _in_turn(monkeypatch, f"e-held-{held.split()[-1]}")
    handle = _fake_rp("m-cold", s.session_id, on_exit=s._on_pty_exit)
    monkeypatch.setattr(machine._real._links, "terminals_lost", lambda mid, gone: None)
    rows: list = []
    monkeypatch.setattr(tte, "persist_event", lambda store, chat_id, block: rows.append(block))
    handed: list = []

    async def _ladder(chat_id, text, **kwargs):
        handed.append(text)
        return session_delivery.DeliveryOutcome("none", chat_id=chat_id)
    monkeypatch.setattr(session_delivery, "deliver_prompt", _ladder)
    text = "ok" if held == "a short one" else "do the second part of the report instead, and stop there"
    try:
        if held == "behind a question":
            s._question_parked = True
        else:
            machine.away = True
            s.interrupt_turn()
        sent = b"\x1b[200~" + text.encode() + b"\x1b[201~\r"
        assert s.deliver_dashboard_input(sent, composer=True) is True
        assert len(s._prompt_queue) == 1
        if held == "a deleted chat":
            await interactive_session.close_session(s.session_id, reason="chat_deleted")
        else:
            machine.away = False
            await machine._real._reconcile_ptys("m-cold", [])
        assert await _until(lambda: s._closed)
        got = [r["message"] for r in await _settled(rows)]
        assert got == ([] if held == "a deleted chat" else [text])
        assert handed == [] and text.encode() not in b"".join(typed)
    finally:
        remote_pty._remote_ptys.pop(("m-cold", s.session_id), None)
        del handle
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_live_stop_clears_the_owed_one(monkeypatch):
    s, machine, typed = await _in_turn(monkeypatch, "e-live")
    try:
        machine.away = True
        s.interrupt_turn()
        _back(machine, s)
        assert s.interrupt_turn() is True
        await asyncio.sleep(0.2)
        assert _escapes(typed) == 1 and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_persons_keys_after_the_stop_forget_it(monkeypatch):
    s, machine, typed = await _in_turn(monkeypatch, "e-keys")
    try:
        machine.away = True
        s.interrupt_turn()
        _back(machine, s)
        s.write_input(b"go on with the second part")
        await asyncio.sleep(0.2)
        assert _escapes(typed) == 0 and not s.escape_kept
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_the_platform_types_nothing_of_its_own_while_a_stop_is_owed(monkeypatch):
    s, machine, _typed = await _in_turn(monkeypatch, "e-gate")
    try:
        machine.away = True
        s.interrupt_turn()
        assert s._prompt_gates_blocked() == "escape_kept"
        assert s._prompt_gates_blocked(steering=True) == "escape_kept"
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["away", "silent"])
async def test_no_dropped_turn_card_while_the_computer_is_away_or_silent(monkeypatch, how):
    """The Stop went out a moment before the drop, or the machine froze: the
    dropped-turn look cannot prove the turn was dropped. Away, the Escape is
    kept unproven; silent since it, the look comes again."""
    s, machine, typed = await _in_turn(monkeypatch, f"e-card-{how}")
    cards = []
    monkeypatch.setattr(s, "_note_dropped_turn", lambda: cards.append(1))
    try:
        machine.heard = time.monotonic() - 60
        assert s.interrupt_turn() is True and _escapes(typed) == 1
        machine.away = how == "away"
        await asyncio.sleep(0.2)
        assert cards == [] and s.turn_open
        assert s.escape_kept is (how == "away")
        assert s._escape_kept == ("unproven" if how == "away" else "")
        if how == "silent":
            assert s._dropped_turn_check is not None
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["the report", "the sweep", "a close"])
async def test_a_terminal_that_ends_with_a_stop_owed_is_stopped_and_not_continued(monkeypatch, end):
    """The machine came back without the terminal, or the day's sweep ended
    it, or the person closed it: its turn ends as stopped, and the pass gets
    no record that would continue it."""
    from core.events import turn_ending
    from core.remote import remote_pty
    from core.session import interactive_session
    s, machine, _typed = await _in_turn(monkeypatch, f"e-end-{end.split()[-1]}")
    handle = _fake_rp("m-cold", s.session_id, on_exit=s._on_pty_exit)
    lost: list = []
    monkeypatch.setattr(machine._real._links, "terminals_lost", lambda mid, gone: lost.extend(gone))
    try:
        machine.away = True
        s.interrupt_turn()
        if end == "the report":
            machine.away = False
            await machine._real._reconcile_ptys("m-cold", [])
        elif end == "the sweep":
            remote_pty._away.add("m-cold")
            assert remote_pty.end_away("m-cold")
        else:
            await interactive_session.close_session(s.session_id)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if not s.alive and not s._closing:
                break
        assert not s.alive and lost == []
        assert s.last_ending is not None and s.last_ending.reason == turn_ending.STOPPED
    finally:
        remote_pty._away.discard("m-cold")
        remote_pty._remote_ptys.pop(("m-cold", s.session_id), None)
        del handle
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_stop_before_a_turn_is_open_owes_nothing(monkeypatch):
    s, machine, typed = await _in_turn(monkeypatch, "e-none")
    try:
        s._set_turn_open(False)
        machine.away = True
        assert s.interrupt_turn() is False
        assert not s.escape_kept and _escapes(typed) == 0
    finally:
        await close_all(reason="test-teardown")

@pytest.mark.asyncio
async def test_expire_pty_grace_terminates():
    """When the window lapses with no reconnect, the held PTYs wait for the
    machine (2.0): nothing is torn down, the viewer keeps its banner, the
    reaper spares them, and the machine's report decides them at its return."""
    from core.remote import remote_pty, satellite_connection as sc
    from core.remote.satellite_connection import SatelliteConnectionManager

    cm = SatelliteConnectionManager()
    exits = []
    _fake_rp("m5", "s5", on_exit=exits.append)
    orig = sc._GRACE_WINDOW_S
    sc._GRACE_WINDOW_S = 0.01
    try:
        cm._pty_grace_timers["m5"] = asyncio.create_task(cm._expire_pty_grace("m5"))
        assert cm.is_pty_in_grace("m5")
        await asyncio.sleep(0.06)
        assert exits == []                                   # nothing torn down
        assert cm.is_pty_in_grace("m5")                      # it waits for the machine
        assert "m5" not in cm._pty_grace_timers and remote_pty.is_machine_away("m5")
        assert ("m5", "s5") in remote_pty._remote_ptys
    finally:
        sc._GRACE_WINDOW_S = orig
        remote_pty._away.clear()
        remote_pty._remote_ptys.pop(("m5", "s5"), None)


if __name__ == "__main__":
    # Standalone runner (no pytest/conftest → no DB pool; safe while proxy live).
    import os
    import sys
    import traceback
    # tests/<area>/<file>.py -> proxy/ is 3 levels up.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    _tests = [
        test_reconcile_classifies_and_acts,
        test_machine_pty_queries,
        test_reconcile_ptys_readopts_and_cancels_timer,
        test_reconcile_ptys_exits_dead_and_closes_orphan,
        test_expire_pty_grace_terminates,
    ]
    _fails = 0
    for _t in _tests:
        try:
            asyncio.run(_t())
            print(f"PASS {_t.__name__}")
        except Exception:  # noqa: BLE001  # the script runner reports each failure and runs the rest
            _fails += 1
            traceback.print_exc()
            print(f"FAIL {_t.__name__}")
    print(f"\n{len(_tests) - _fails}/{len(_tests)} passed")
    sys.exit(1 if _fails else 0)


# -- what a terminal is sent while its computer is away ---------------------------------------------


def _typed_text(typed: list[bytes]) -> str:
    return b"".join(typed).decode("utf-8", errors="replace")


async def _held(monkeypatch, sid: str):
    """A terminal in a turn whose computer is away, with a lane's result
    queued for it: nothing of it is typed yet."""
    from core.session import interactive_queue
    s, machine, typed = await _in_turn(monkeypatch, sid)
    monkeypatch.setattr(interactive_queue, "_INJECT_QUIET_S", 0.0)
    s.created_at = 0.0
    machine.away = True
    assert s.queue_prompt("RESULT-FOR-THE-AGENT", "delegate_result", steer=True) is not None
    await asyncio.sleep(0.12)
    return s, machine, typed


@pytest.mark.asyncio
async def test_the_platform_types_nothing_while_its_computer_is_away(monkeypatch):
    s, machine, typed = await _held(monkeypatch, "h-away")
    try:
        assert s.waits_for_machine
        assert s._prompt_gates_blocked() == "machine_away"
        assert s._prompt_gates_blocked(steering=True) == "machine_away"
        assert s._prompt_gates_blocked(for_satellite=True) == "machine_away"
        assert "RESULT-FOR-THE-AGENT" not in _typed_text(typed)
        _back(machine, s)
        await asyncio.sleep(0.25)
        assert not s.waits_for_machine
        assert _typed_text(typed).count("RESULT-FOR-THE-AGENT") == 1
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_held_prompt_waits_at_the_return_until_a_frame_of_the_new_link_came(monkeypatch):
    s, machine, typed = await _held(monkeypatch, "h-frame")
    try:
        machine.away = False
        machine.heard = time.monotonic() - 60        # back, and nothing came on the new link yet
        s.escape_back()
        await asyncio.sleep(0.2)
        assert s.waits_for_machine and "RESULT-FOR-THE-AGENT" not in _typed_text(typed)
        machine.heard = time.monotonic() + 3600
        await asyncio.sleep(0.25)
        assert _typed_text(typed).count("RESULT-FOR-THE-AGENT") == 1
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_turn_closed_by_the_lines_sent_again_still_lets_the_held_items_go(monkeypatch):
    s, machine, typed = await _held(monkeypatch, "h-closed")
    try:
        machine.away = False
        machine.heard = time.monotonic() - 60
        s.escape_back()
        s._set_turn_open(False)                      # the lines sent again close the turn
        machine.heard = time.monotonic() + 3600
        await asyncio.sleep(0.3)
        assert not s.waits_for_machine
        assert _typed_text(typed).count("RESULT-FOR-THE-AGENT") == 1
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_key_during_the_return_does_not_end_the_look(monkeypatch):
    s, machine, typed = await _held(monkeypatch, "h-key")
    try:
        machine.away = False
        machine.heard = time.monotonic() - 60
        s.escape_back()
        s.write_input(b"x")                          # the person's key goes straight through
        machine.heard = time.monotonic() + 3600
        await asyncio.sleep(0.3)
        # The look passed; the draft in the input box holds the drain, as
        # any draft does, until the person's Enter.
        assert not s.waits_for_machine
        assert s._prompt_gates_blocked(steering=True) == "composer_dirty"
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_look_whose_callback_raises_lets_the_held_items_go(monkeypatch):
    s, machine, typed = await _held(monkeypatch, "h-raise")

    def _broken():
        raise RuntimeError("a look that fails")
    try:
        monkeypatch.setattr(s, "_judge_escape", _broken)
        _back(machine, s)
        await asyncio.sleep(0.3)
        assert not s.waits_for_machine
        assert "RESULT-FOR-THE-AGENT" in _typed_text(typed)
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_question_parked_while_away_holds_what_follows_after_the_return(monkeypatch):
    s, machine, typed = await _held(monkeypatch, "h-question")
    try:
        s._question_parked = True                    # the lines sent again park a question
        _back(machine, s)
        await asyncio.sleep(0.3)
        assert not s.waits_for_machine and s._prompt_gates_blocked(steering=True) == "question_parked"
        assert "RESULT-FOR-THE-AGENT" not in _typed_text(typed)
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_a_stop_while_prompts_are_held_types_the_escape_first(monkeypatch):
    s, machine, typed = await _held(monkeypatch, "h-stop")
    try:
        assert s.interrupt_turn() is False and s.escape_kept
        _back(machine, s)
        await asyncio.sleep(0.3)
        text = _typed_text(typed)
        assert "\x1b" in text and "RESULT-FOR-THE-AGENT" in text
        assert text.index("\x1b") < text.index("RESULT-FOR-THE-AGENT")
    finally:
        await close_all(reason="test-teardown")


@pytest.mark.asyncio
async def test_the_return_hands_the_stored_wakes_and_arms_the_chats_queue(monkeypatch):
    from core.events import input_queue
    from services.scheduler import delivery
    handed: list[str] = []
    armed: list[str] = []

    async def _hand(isess, **kw):
        handed.append(isess.chat_id)
        return 0
    monkeypatch.setattr(delivery, "hand_stored_wakes_to", _hand)
    monkeypatch.setattr(input_queue, "arm", armed.append)
    s, machine, typed = await _held(monkeypatch, "h-wakes")
    try:
        before = len(handed)                         # the terminal's own start hands them too
        _back(machine, s)
        await asyncio.sleep(0.3)
        assert handed[before:] == [s.chat_id] and armed == [s.chat_id]
    finally:
        await close_all(reason="test-teardown")
