"""Satellite WS-drop reconnect-grace + queue re-adoption.

On a transient WS drop the in-flight session event queues are HELD in a
per-machine grace area (not terminated); a reconnect re-adopts the SAME queue
objects so the turn continues; only a grace-window timeout terminates them with
a durable ⚠-incomplete marker. A close/abort during grace drops the held
session so a reconnect won't resume an abandoned turn.
"""

import asyncio
import types
from unittest.mock import AsyncMock, MagicMock

import pytest


def _fake_conn(session_queues, exec_paths=None):
    """A minimal stand-in for SatelliteConnection (deregister only touches
    session_queues / session_execution_paths / turn_seqs / writer_task)."""
    return types.SimpleNamespace(
        session_queues=session_queues,
        session_execution_paths=exec_paths or {},
        turn_seqs={},
        writer_task=None,
    )


@pytest.mark.asyncio
async def test_deregister_holds_sessions_in_grace_not_terminated():
    from core.remote.satellite_connection import SatelliteConnectionManager

    cm = SatelliteConnectionManager()
    q = asyncio.Queue(maxsize=10)
    cm._connections["m"] = _fake_conn({"s": q}, {"s": "codex-cli"})

    await cm.deregister("m")

    # Held in grace, NOT terminated (no error/None injected on the drop edge).
    assert cm.is_session_in_grace("m", "s")
    assert cm.is_session_stream_attached("m", "s")  # reap sees "reconnecting"
    assert cm._grace_sessions["m"]["s"][0] is q       # SAME queue object
    assert cm._grace_sessions["m"]["s"][1] == "codex-cli"
    assert q.empty()
    assert "m" in cm._grace_timers and not cm._grace_timers["m"].done()

    cm._grace_timers["m"].cancel()


@pytest.mark.asyncio
async def test_register_readopts_held_session_and_events_flow():
    from core.remote.satellite_connection import SatelliteConnectionManager

    cm = SatelliteConnectionManager()
    cm.send_command = AsyncMock()  # silence the reconnect _kick_verify task
    q = asyncio.Queue(maxsize=10)
    cm._connections["m"] = _fake_conn({"s": q}, {"s": "codex-cli"})
    await cm.deregister("m")
    assert cm.is_session_in_grace("m", "s")

    conn = await cm.register("m", MagicMock(), {})
    try:
        # The SAME queue object is restored into the new connection, so the
        # producer's info.event_queue reference stays valid.
        assert conn.session_queues["s"] is q
        assert conn.session_execution_paths["s"] == "codex-cli"
        # Grace cleared + timer cancelled.
        assert "m" not in cm._grace_sessions
        assert "m" not in cm._grace_timers
        # A post-reconnect session_event now flows to the preserved queue.
        await cm.handle_message("m", {
            "type": "session_event", "session_id": "s",
            "event": {"hello": 1},
        })
        queued = q.get_nowait()
        assert queued == {"hello": 1}
    finally:
        if conn.writer_task:
            conn.writer_task.cancel()


@pytest.mark.asyncio
async def test_the_windows_end_keeps_the_held_sessions_waiting():
    """The reconnect window ends only the waiting (2.0): the queues stay held
    for the machine's return, nothing is put on them, and a reconnect still
    re-adopts them. Ending them with the lost marker is a separate step (a
    machine removed)."""
    from core.remote import satellite_connection as sc
    from core.remote.satellite_connection import SatelliteConnectionManager

    cm = SatelliteConnectionManager()
    q = asyncio.Queue(maxsize=10)
    cm._connections["m"] = _fake_conn({"s": q}, {"s": "codex-cli"})

    orig = sc._GRACE_WINDOW_S
    sc._GRACE_WINDOW_S = 0.01  # fire the timer fast
    try:
        await cm.deregister("m")
        await asyncio.sleep(0.06)
    finally:
        sc._GRACE_WINDOW_S = orig

    assert q.empty()
    assert "m" in cm._grace_sessions and "m" not in cm._grace_timers
    assert cm.is_session_in_grace("m", "s")
    assert cm.is_session_stream_attached("m", "s")
    cm._last_drop_at["m"] -= 1000.0
    assert not cm.machine_dropped_recently("m")   # away past the window, honestly
    assert cm.end_held_sessions("m") == 1
    err = q.get_nowait()
    assert err["type"] == "error" and err.get("durable_marker") is True
    assert q.get_nowait() is None
    assert not cm.is_session_in_grace("m", "s")


@pytest.mark.asyncio
async def test_drop_grace_session_on_abort_removes_and_does_not_terminate():
    from core.remote.satellite_connection import SatelliteConnectionManager

    cm = SatelliteConnectionManager()
    q = asyncio.Queue(maxsize=10)
    cm._connections["m"] = _fake_conn({"s": q}, {"s": "claude-code-cli"})
    await cm.deregister("m")
    assert cm.is_session_in_grace("m", "s")

    cm.drop_grace_session("m", "s")  # the abort / close-during-grace path

    assert not cm.is_session_in_grace("m", "s")
    assert "m" not in cm._grace_sessions
    assert "m" not in cm._grace_timers          # timer cancelled + popped
    assert q.empty()                            # dropped, NOT terminated


@pytest.mark.asyncio
async def test_remove_session_queue_drops_grace():
    """close_session → remove_session_queue must also clear a grace-held copy."""
    from core.remote.satellite_connection import SatelliteConnectionManager

    cm = SatelliteConnectionManager()
    q = asyncio.Queue(maxsize=10)
    cm._connections["m"] = _fake_conn({"s": q}, {"s": "codex-cli"})
    await cm.deregister("m")
    assert cm.is_session_in_grace("m", "s")

    cm.remove_session_queue("m", "s")

    assert not cm.is_session_in_grace("m", "s")
    assert "m" not in cm._grace_timers


class TestPumpDurableMarker:
    """Every ERROR that ends a turn is PERSISTED by the pump as the chat's
    ``turn_ended`` system row (the card a reload shows), not just forwarded
    live, so a refresh after a lost turn shows its reason instead of a
    silent truncation. The pump's `_run` BREAKS on ERROR, so the row is saved
    on that path (it relies on the `finally`'s _save_turn_blocks). The remote
    adapter maps the grace expiry's `durable_marker` to the ``lost`` ending
    before the pump sees it."""

    @staticmethod
    def _mk_pump(chat_id, session_id, saved, monkeypatch):
        import asyncio as _aio

        from core.events import stream_pump as sp
        monkeypatch.setattr(sp.task_store, "add_chat_message",
                            lambda *a, **k: saved.append((a, k)))
        # The turn's rows go through the batch: one (args, kwargs) per row,
        # in the shape add_chat_message was called with.
        monkeypatch.setattr(
            sp.task_store, "add_chat_messages_batch",
            lambda chat_id, rows: saved.extend(
                ((chat_id, role, content), {"event_type": et, "event_data": ed})
                for role, content, et, ed in rows))
        monkeypatch.setattr(sp.task_store, "get_last_chat_message_id",
                            lambda cid: len(saved))
        eq: _aio.Queue = _aio.Queue()

        async def _idle_producer():
            await _aio.sleep(3600)

        prod = _aio.create_task(_idle_producer())
        return sp, eq, sp.ChatStreamPump(chat_id, session_id, prod, eq, None)

    @staticmethod
    def _ended_rows(saved) -> list[dict]:
        import json as _json
        out = []
        for a, k in saved:
            if len(a) >= 2 and a[1] == "event" and k.get("event_type") == "system":
                block = _json.loads(k.get("event_data") or "{}")
                if block.get("subtype") == "turn_ended":
                    out.append(block)
        return out

    @pytest.mark.asyncio
    async def test_a_plain_error_is_persisted_as_the_error_ending(self, monkeypatch):
        saved: list = []
        sp, eq, pump = self._mk_pump("chat-y", "sess-y", saved, monkeypatch)
        await eq.put(sp.CommonEvent(type=sp.ERROR,
                                    data={"message": "Remote session timeout"}))
        await pump._run()
        [block] = self._ended_rows(saved)
        assert block["reason"] == "error" and block["detail"] == "Remote session timeout"
        assert [a for a, k in saved if len(a) >= 3 and a[1] == "assistant"] == []

    @pytest.mark.asyncio
    async def test_a_typed_ending_is_persisted_once_and_forwarded_typed(self, monkeypatch):
        """A turn the engine stopped (a decline, a usage limit) persists its
        card row (a reload shows it on both engines) and forwards the typed
        reason; the runner and the delegator read it off the pump."""
        from core.events import turn_ending
        saved: list = []
        sp, eq, pump = self._mk_pump("chat-z", "sess-z", saved, monkeypatch)
        frames: list = []

        async def forward(item):
            frames.append(item)

        monkeypatch.setattr(pump, "_forward", forward)
        ending = turn_ending.TurnEnding(reason=turn_ending.LIMIT,
                                        resets_at="2026-10-01T15:00:00+00:00")
        await eq.put(sp.CommonEvent(type=sp.ERROR, data={
            "message": ending.line(), "ending": ending.as_dict()}))
        await pump._run()
        [block] = self._ended_rows(saved)
        assert block["reason"] == "limit" and block["message"] == ending.line()
        err = [f for f in frames if f.get("pump_type") == sp.wire.PUMP_ERROR]
        assert err == [{"pump_type": sp.wire.PUMP_ERROR, "message": ending.line(),
                        "reason": "limit", "resets_at": "2026-10-01T15:00:00+00:00"}]
        assert pump.last_ending == ending
        assert "say" not in err[0], "a limit has no line of its own for a caller"

    @pytest.mark.asyncio
    async def test_an_engine_the_memory_guard_stopped_carries_what_a_caller_hears(self, monkeypatch):
        """The machine's memory guard ended the engine: the chat reads the
        card, and the frame also carries the one sentence a caller on the
        phone hears, which names nothing of the platform."""
        from core.events import turn_ending
        saved: list = []
        sp, eq, pump = self._mk_pump("chat-m", "sess-m", saved, monkeypatch)
        frames: list = []

        async def forward(item):
            frames.append(item)

        monkeypatch.setattr(pump, "_forward", forward)
        ending = turn_ending.TurnEnding(reason=turn_ending.EXITED, detail=turn_ending.MEMORY)
        await eq.put(sp.CommonEvent(type=sp.ERROR, data={
            "message": ending.line(), "ending": ending.as_dict()}))
        await pump._run()
        [err] = [f for f in frames if f.get("pump_type") == sp.wire.PUMP_ERROR]
        assert err["message"] == ending.line() and err["reason"] == "exited"
        assert err["say"] == "Sorry, I had to stop for a moment. Could you say that again?"
        for word in ("memory", "engine", "machine", "compute", "OtoDock"):
            assert word not in err["say"]


class TestWaitSessionReconnect:
    """A turn start waits for a session whose machine is in its reconnect
    grace instead of reading it as dead (the dead path would drop the live
    session's record and state); a session not held answers at once."""

    @staticmethod
    def _held(*, cli_dead: bool = False):
        from core.remote import remote_execution as re_mod
        from core.remote.satellite_connection import SatelliteConnectionManager
        cm = SatelliteConnectionManager()
        layer = re_mod.RemoteExecutionLayer(cm)
        info = re_mod.RemoteSessionInfo(
            session_id="s", machine_id="m", agent_name="agent-x",
            execution_path="claude-code-cli", event_queue=asyncio.Queue())
        info.cli_dead = cli_dead
        layer._sessions["s"] = info
        cm._connections["m"] = _fake_conn({"s": info.event_queue})
        return cm, layer

    @staticmethod
    def _reconnect_after(cm, delay: float):
        async def _back():
            await asyncio.sleep(delay)
            # What register() does for the held sessions.
            held = cm._grace_sessions.pop("m")
            cm._grace_timers.pop("m").cancel()
            cm._connections["m"] = _fake_conn({sid: q for sid, (q, _p) in held.items()})
        return asyncio.ensure_future(_back())

    @pytest.mark.asyncio
    async def test_a_machine_back_inside_the_wait_leaves_the_session_alive(self):
        cm, layer = self._held()
        await cm.deregister("m")
        assert not await layer.is_session_alive("s")
        self._reconnect_after(cm, 0.3)

        assert await layer.wait_session_reconnect("s", timeout=5) is True
        assert await layer.is_session_alive("s")

    @pytest.mark.asyncio
    async def test_a_machine_still_away_at_the_timeout_reads_dead(self):
        cm, layer = self._held()
        await cm.deregister("m")
        loop = asyncio.get_running_loop()
        t0 = loop.time()

        assert await layer.wait_session_reconnect("s", timeout=0.4) is False
        assert 0.35 <= loop.time() - t0 < 2
        cm._grace_timers["m"].cancel()

    @pytest.mark.asyncio
    async def test_a_session_not_held_answers_at_once(self):
        from core.remote import remote_execution as re_mod
        from core.remote.satellite_connection import SatelliteConnectionManager
        layer = re_mod.RemoteExecutionLayer(SatelliteConnectionManager())
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        # No record at all, and a machine gone past its grace.
        assert await layer.wait_session_reconnect("nobody", timeout=5) is False
        layer._sessions["s"] = re_mod.RemoteSessionInfo(
            session_id="s", machine_id="m", agent_name="agent-x",
            execution_path="claude-code-cli", event_queue=asyncio.Queue())
        assert await layer.wait_session_reconnect("s", timeout=5) is False
        assert loop.time() - t0 < 0.2

    @pytest.mark.asyncio
    async def test_a_process_that_died_stays_dead_after_the_reconnect(self):
        cm, layer = self._held(cli_dead=True)
        await cm.deregister("m")
        self._reconnect_after(cm, 0.1)

        assert await layer.wait_session_reconnect("s", timeout=5) is False


def test_the_session_records_on_one_machine():
    from core.remote import remote_execution as re_mod
    from core.remote.satellite_connection import SatelliteConnectionManager
    layer = re_mod.RemoteExecutionLayer(SatelliteConnectionManager())
    for sid, machine in (("a", "m-1"), ("b", "m-2"), ("c", "m-1")):
        layer._sessions[sid] = re_mod.RemoteSessionInfo(
            session_id=sid, machine_id=machine, agent_name="agent-x",
            execution_path="claude-code-cli", event_queue=asyncio.Queue())
    assert layer.session_ids_on("m-1") == ["a", "c"]
    assert layer.session_ids_on("m-3") == []


# -- after a restart of the platform -------------------------------------------------------------


def _iso(seconds_ago: float) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _restarted(monkeypatch, machines, *, down_for: float | None = 60.0):
    """A platform that started again ``down_for`` seconds after its down mark
    (None: a day down, a restore, or a database with no marks), with these
    machine rows."""
    from datetime import datetime, timedelta, timezone

    from core.remote.satellite_connection import SatelliteConnectionManager
    from services.infra import platform_marks
    from storage import remote_store
    down = None if down_for is None else datetime.now(timezone.utc) - timedelta(seconds=down_for)
    monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot(stamped=True, down_since=down))
    monkeypatch.setattr(remote_store, "get_all_remote_machines", lambda: machines)
    return SatelliteConnectionManager()


@pytest.mark.asyncio
async def test_a_machine_connected_when_the_platform_last_lived_is_waited_for(monkeypatch):
    """A send in the window after a restart waits for a machine heard from up
    to the platform's down mark, as within one process's life."""
    cm = _restarted(monkeypatch, [{"id": "m", "last_seen": _iso(30), "paused": False}])
    assert not cm.machine_dropped_recently("m")
    await cm._seed_drops_at_start()
    assert cm.machine_dropped_recently("m")


@pytest.mark.asyncio
async def test_a_machine_away_before_the_platform_stopped_is_away(monkeypatch):
    cm = _restarted(monkeypatch, [{"id": "m", "last_seen": _iso(3600), "paused": False},
                                  {"id": "never", "last_seen": None, "paused": False}])
    await cm._seed_drops_at_start()
    assert not cm.machine_dropped_recently("m") and not cm.machine_dropped_recently("never")


@pytest.mark.asyncio
async def test_a_paused_machine_is_not_waited_for(monkeypatch):
    cm = _restarted(monkeypatch, [{"id": "m", "last_seen": _iso(30), "paused": True}])
    await cm._seed_drops_at_start()
    assert not cm.machine_dropped_recently("m")


@pytest.mark.asyncio
async def test_no_machine_is_waited_for_after_a_long_downtime(monkeypatch):
    cm = _restarted(monkeypatch, [{"id": "m", "last_seen": _iso(30), "paused": False}], down_for=None)
    await cm._seed_drops_at_start()
    assert not cm.machine_dropped_recently("m")


@pytest.mark.asyncio
async def test_a_machine_that_signs_in_before_the_seed_is_not_seeded(monkeypatch):
    """The seed reads the store off the loop: a machine that signed in or
    dropped meanwhile keeps what its own link said."""
    cm = _restarted(monkeypatch, [{"id": "m", "last_seen": _iso(30), "paused": False},
                                  {"id": "d", "last_seen": _iso(30), "paused": False}])
    cm._connections["m"] = _fake_conn({})
    cm._last_drop_at["d"] = -1e9
    await cm._seed_drops_at_start()
    assert "m" not in cm._last_drop_at and cm._last_drop_at["d"] == -1e9


@pytest.mark.asyncio
async def test_the_monitor_seeds_before_its_first_look(monkeypatch):
    cm = _restarted(monkeypatch, [{"id": "m", "last_seen": _iso(30), "paused": False}])
    monitor = asyncio.ensure_future(cm.heartbeat_monitor())
    await asyncio.sleep(0.2)
    monitor.cancel()
    await asyncio.gather(monitor, return_exceptions=True)
    assert cm.machine_dropped_recently("m")


# -- the computer's return -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_taken_back_at_its_computers_return_gets_its_whole_silence(monkeypatch):
    """Nothing of a turn can be read while its computer is away, so the turn's
    silence counts from the return: a turn whose engine wrote nothing while the
    computer slept is not ended at the next look as silent for the whole time
    away. A session the platform does not hold here is passed over."""
    import time

    from core.remote.remote_execution import RemoteExecutionLayer
    from core.remote.satellite_connection import SatelliteConnectionManager
    from core.session import session_manager
    cm = SatelliteConnectionManager()
    cm.send_command = AsyncMock()
    layer = RemoteExecutionLayer(cm)
    monkeypatch.setattr(session_manager, "_remote_layer", layer)
    away = time.monotonic() - 10_000.0
    info = types.SimpleNamespace(last_event_at=away, last_activity=away)
    layer._sessions["s"] = info
    cm._connections["m"] = _fake_conn({"s": asyncio.Queue(), "other": asyncio.Queue()})
    await cm.deregister("m")
    back = time.monotonic()
    conn = await cm.register("m", MagicMock(), {})
    try:
        assert info.last_event_at >= back and info.last_activity >= back
    finally:
        if conn.writer_task:
            conn.writer_task.cancel()


# -- a person's Stop or answer while the computer is away for a moment ----------------------------


async def _dropped(cm, machine_id="m"):
    cm._connections[machine_id] = _fake_conn({})
    await cm.deregister(machine_id)


async def _back(cm, machine_id="m"):
    """The machine signs in again; what its new socket was sent, in order."""
    import json
    ws = AsyncMock()
    conn = await cm.register(machine_id, ws, {})
    await asyncio.sleep(0.05)
    conn.writer_task.cancel()
    return [json.loads(call.args[0]) for call in ws.send_text.await_args_list]


@pytest.mark.asyncio
async def test_an_answer_given_while_the_computer_is_away_reaches_it_at_its_return():
    """The person answers the agent's question while the laptop's network is
    gone for a few seconds: the answer reaches the laptop when it is back, so
    the agent does not wait for it for ever."""
    from core.remote.satellite_connection import SatelliteConnectionManager
    cm = SatelliteConnectionManager()
    await _dropped(cm)
    answer = {"type": "control_response", "session_id": "s", "request_id": "r", "approved": True}
    await cm.send_fire_and_forget("m", answer)
    sent = await _back(cm)
    assert sent[0] == answer and sent.count(answer) == 1


@pytest.mark.asyncio
async def test_a_stop_given_while_the_computer_is_away_reaches_it_at_its_return():
    """A Stop, hard or soft, given while the machine is away for a moment stops
    the turn there at its return, once, in the order it was given."""
    from core.remote.satellite_connection import SatelliteConnectionManager
    cm = SatelliteConnectionManager()
    await _dropped(cm)
    soft = {"type": "interrupt_turn", "session_id": "s"}
    hard = {"type": "abort", "session_id": "s"}
    await cm.send_fire_and_forget("m", soft)
    await cm.send_fire_and_forget("m", hard)
    sent = await _back(cm)
    assert sent[:2] == [soft, hard]
    assert await _back(cm) == []          # once: a second sign-in sends nothing again


@pytest.mark.asyncio
async def test_what_waits_for_a_computer_goes_before_the_sign_ins_other_frames(monkeypatch):
    from core.remote.satellite_connection import SatelliteConnectionManager
    from services.engines import token_fanout
    cm = SatelliteConnectionManager()

    async def catch_up(machine_id):
        await cm.send_fire_and_forget(machine_id, {"type": "credentials_update", "session_id": "s"})

    monkeypatch.setattr(token_fanout, "machine_signed_in", catch_up)
    await _dropped(cm)
    await cm.send_fire_and_forget("m", {"type": "abort", "session_id": "s"})
    sent = await _back(cm)
    assert [f["type"] for f in sent][:2] == ["abort", "credentials_update"]


@pytest.mark.asyncio
async def test_a_stop_for_a_computer_away_past_its_window_is_not_sent():
    """Past the window a Stop is not kept, and one kept is dropped when the
    machine comes back too late or the window ends while it is away."""
    from core.remote.satellite_connection import SatelliteConnectionManager
    cm = SatelliteConnectionManager()
    await _dropped(cm)
    cm._last_drop_at["m"] -= 1000.0
    await cm.send_fire_and_forget("m", {"type": "abort", "session_id": "s"})
    assert await _back(cm) == []
    await _dropped(cm)
    await cm.send_fire_and_forget("m", {"type": "abort", "session_id": "s"})
    cm._last_drop_at["m"] -= 1000.0
    cm.drop_kept_past_window()
    assert "m" not in cm._kept_frames
    await _dropped(cm, "n")
    await cm.send_fire_and_forget("n", {"type": "abort", "session_id": "s"})
    cm._last_drop_at["n"] -= 1000.0
    assert await _back(cm, "n") == []


@pytest.mark.asyncio
async def test_only_a_persons_stop_and_answer_wait():
    """Terminal keys, a turn's end and every other frame sent while the machine
    is away are dropped as before."""
    from core.remote.satellite_connection import SatelliteConnectionManager
    cm = SatelliteConnectionManager()
    await _dropped(cm)
    for kind in ("pty_input", "stop_turn", "pty_close", "transcript_ack"):
        await cm.send_fire_and_forget("m", {"type": kind, "session_id": "s"})
    assert await _back(cm) == []
