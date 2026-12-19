"""A remote Claude turn the engine stopped, and a turn its consumer leaves
early: the satellite's CLI and its per-turn reader never outlive the turn.

A typed ending (a decline, a usage limit) hard-aborts the session before the
ERROR is forwarded, since a declined Claude turn goes on by itself and the
consumer may stop at the ERROR; the session is flagged dead so its next start
resumes. A turn generator closed before ``turn_ended`` sends ``stop_turn``, so
the next send does not meet a second reader on the CLI's stdout.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.events import turn_ending
from core.events.common_events import DONE, ERROR
from core.layers.cli.remote import ClaudeRemoteState
from core.layers.cli.settle import SettleController
from core.layers.cli.translator import ClaudeCLIEventTranslator
from core.remote.remote_execution import RemoteExecutionLayer, RemoteSessionInfo

_REFUSAL = {"type": "stream_event", "event": {"type": "message_delta", "delta": {
    "stop_reason": "refusal", "stop_details": {"type": "refusal", "category": "cyber"}}}}

@pytest.fixture(autouse=True)
def _nothing_has_their_ids(monkeypatch):
    """The ids these tests take back: nothing here has them, their contexts are there."""
    from core.remote import remote_resume
    monkeypatch.setattr(remote_resume, "may_take_back", lambda sid: True)


def _layer_and_info(session_id: str = "sess-1"):
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    cm = MagicMock()
    cm.send_fire_and_forget = AsyncMock()
    cm.send_command = AsyncMock(return_value={})
    cm.wait_abort_acked = AsyncMock(return_value=True)
    cm.is_session_in_grace = MagicMock(return_value=False)
    layer._cm = cm
    info = RemoteSessionInfo(
        session_id=session_id, machine_id="m-1", agent_name="agent-1",
        execution_path="claude-code-cli", event_queue=asyncio.Queue(),
    )
    translator = ClaudeCLIEventTranslator(session_id)
    info.engine_state = ClaudeRemoteState(
        translator=translator, settle=SettleController(session_id, 0, translator))
    layer._sessions = {session_id: info}
    return layer, info


def _frames(cm, frame_type: str) -> list[dict]:
    return [c.args[1] for c in cm.send_fire_and_forget.await_args_list
            if c.args[1].get("type") == frame_type]


@pytest.mark.asyncio
async def test_a_typed_ending_aborts_the_session_before_it_is_forwarded(monkeypatch):
    layer, info = _layer_and_info()
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None

    monkeypatch.setattr(adapter, "begin_turn", begin_turn)

    async def send_command(_machine, frame, **_kw):
        # The satellite streams the turn once the message is sent (a frame
        # queued earlier would be drained as a previous turn's leftover).
        if frame.get("type") == "send_message":
            info.event_queue.put_nowait(_REFUSAL)
        return {}

    layer._cm.send_command = AsyncMock(side_effect=send_command)
    seen: list = []
    async for event in layer._send_turn("sess-1", "hello"):
        if event.type == ERROR:
            # The abort went out before the consumer saw the ending.
            assert _frames(layer._cm, "abort") and info.cli_dead
        seen.append(event)
    assert [e.type for e in seen] == [ERROR, DONE]
    assert turn_ending.from_dict(seen[0].data["ending"]).reason == turn_ending.DECLINED
    assert info.turn_active is False


@pytest.mark.asyncio
async def test_a_turn_left_early_sends_stop_turn():
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.event_queue.put_nowait({"type": "result", "subtype": "success", "is_error": True,
                                 "result": "Overloaded", "_command_id": "cmd-1"})
    stream = layer._adapter(info).stream_turn(info, layer._cm)
    while (await stream.__anext__()).type != ERROR:
        pass
    await stream.aclose()  # the consumer stops at the ERROR
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert _frames(layer._cm, "stop_turn")


@pytest.mark.asyncio
async def test_a_turn_closed_by_its_own_turn_ended_sends_no_extra_stop_turn():
    # The satellite closed the turn itself before any result (its process
    # went): the ``lost`` ending, and no stop_turn of this side's.
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.event_queue.put_nowait({"type": "_turn_ended", "command_id": "cmd-1"})
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [ERROR, DONE]
    assert turn_ending.from_dict(events[0].data["ending"]).reason == turn_ending.LOST
    await asyncio.sleep(0)
    assert _frames(layer._cm, "stop_turn") == []



@pytest.mark.asyncio
async def test_a_typed_ending_in_a_replayed_turn_aborts_the_session():
    """A turn re-adopted after a restart that the model's safety classifier
    declined: the CLI is ended as for a live turn, before the ERROR."""
    queue: asyncio.Queue = asyncio.Queue()
    cm = MagicMock()
    cm.create_session_queue = MagicMock(return_value=queue)
    cm.wait_abort_acked = AsyncMock(return_value=True)

    async def send(_machine, msg):
        if msg.get("type") == "resume_session_stream":
            queue.put_nowait({"type": "_resume_replay_begin", "truncated": False, "count": 1})
            queue.put_nowait(_REFUSAL)

    cm.send_fire_and_forget = AsyncMock(side_effect=send)
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    layer._cm = cm
    layer._sessions = {}
    layer._spawning = set()
    events = []
    async for e in layer.adopt_session(
        machine_id="m-1", session_id="s-1", agent_name="pa",
        execution_path="claude-code-cli", command_id="cmd-1",
    ):
        if e.type == ERROR:
            assert _frames(cm, "abort")
        events.append(e)
    assert [e.type for e in events][-2:] == [ERROR, DONE]
    assert layer._sessions["s-1"].cli_dead


@pytest.mark.asyncio
async def test_a_failed_connection_in_a_replayed_turn_ends_it_at_once(monkeypatch):
    """The replayed turn reads its events as a live one does
    (``computer_reach.read_event``)."""
    from storage import remote_store
    queue: asyncio.Queue = asyncio.Queue()
    cm = MagicMock()
    cm.create_session_queue = MagicMock(return_value=queue)
    cm.wait_abort_acked = AsyncMock(return_value=True)
    cm.is_compute = MagicMock(return_value=False)
    cm.tunnel_ok = MagicMock(return_value=False)
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda mid: {"name": "Office PC"})

    async def send(_machine, msg):
        if msg.get("type") == "resume_session_stream":
            queue.put_nowait({"type": "_resume_replay_begin", "truncated": False, "count": 2})
            for attempt in (1, 2):
                queue.put_nowait({"type": "system", "subtype": "api_retry", "attempt": attempt,
                                  "error_status": None, "error": "unknown"})

    cm.send_fire_and_forget = AsyncMock(side_effect=send)
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    layer._cm = cm
    layer._sessions = {}
    layer._spawning = set()
    events = [e async for e in layer.adopt_session(
        machine_id="m-1", session_id="s-1", agent_name="pa",
        execution_path="claude-code-cli", command_id="cmd-1",
    )]
    assert [e.type for e in events][-2:] == [ERROR, DONE]
    assert _ending_of([e for e in events if e.type == ERROR]).computer == "Office PC"
    assert _frames(cm, "abort") and layer._sessions["s-1"].cli_dead


@pytest.mark.asyncio
async def test_an_error_ending_in_a_replayed_turn_leaves_the_session():
    """Only a decline, a limit or a silence ends a replayed turn's CLI, as
    for a live turn: an error the satellite reports ends the turn alone."""
    queue: asyncio.Queue = asyncio.Queue()
    cm = MagicMock()
    cm.create_session_queue = MagicMock(return_value=queue)
    cm.wait_abort_acked = AsyncMock(return_value=True)
    cm.is_session_in_grace = MagicMock(return_value=False)

    async def send(_machine, msg):
        if msg.get("type") == "resume_session_stream":
            queue.put_nowait({"type": "_resume_replay_begin", "truncated": False, "count": 1})
            queue.put_nowait({"type": "error", "message": "the engine reported an error"})

    cm.send_fire_and_forget = AsyncMock(side_effect=send)
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    layer._cm = cm
    layer._sessions = {}
    layer._spawning = set()
    events = [e async for e in layer.adopt_session(
        machine_id="m-1", session_id="s-1", agent_name="pa",
        execution_path="claude-code-cli", command_id="cmd-1",
    )]
    assert [e.type for e in events][-2:] == [ERROR, DONE]
    assert _ending_of([e for e in events if e.type == ERROR]).reason == turn_ending.ERROR
    assert not _frames(cm, "abort")


# ---------------------------------------------------------------------------
# The abnormal endings of a remote turn: the stream or the process lost, the
# satellite's error, silence past the ceiling.
# ---------------------------------------------------------------------------

def _ending_of(events):
    return turn_ending.from_dict(events[0].data["ending"])


@pytest.mark.asyncio
async def test_the_satellites_session_end_is_a_lost_ending():
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.event_queue.put_nowait(None)
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [ERROR, DONE]
    assert _ending_of(events).reason == turn_ending.LOST
    # The next send resumes the session instead of meeting the dead CLI.
    assert info.cli_dead and not await layer.is_session_alive("sess-1")


@pytest.mark.asyncio
async def test_a_turn_ended_before_any_result_is_a_lost_ending():
    """The satellite closes a turn whenever its reader returns, an end of
    output included: what ran may not be on disk, so it is not graceful."""
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.event_queue.put_nowait({"type": "_turn_ended", "command_id": "cmd-1"})
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [ERROR, DONE]
    ending = _ending_of(events)
    assert ending.reason == turn_ending.LOST and ending.graceful is False
    assert ending.abort_stamps() == {"last_turn_aborted": True, "last_abort_graceful": False}
    assert info.cli_dead


@pytest.mark.asyncio
async def test_the_session_end_after_the_proxys_own_kill_is_a_plain_done():
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.proxy_killed = True
    info.event_queue.put_nowait(None)
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [DONE]
    assert not info.cli_dead


@pytest.mark.asyncio
async def test_a_machines_turn_end_passes_a_known_reason_and_nothing_else_of_the_frame():
    """The frame is a machine's: the turn's reader gets the command id and a
    reason this side knows, never another key or word."""
    from core.remote import satellite_connection as sc
    mgr = sc.SatelliteConnectionManager()
    queue: asyncio.Queue = asyncio.Queue()
    mgr._connections["m-1"] = SimpleNamespace(session_queues={"s-1": queue})
    for reason in ("memory", "interrupted", "made up", None, 7):
        await mgr._frame_turn_ended("m-1", {"session_id": "s-1", "command_id": "c-1",
                                            "reason": reason, "extra": {"x": 1},
                                            "exit_code": 3, "last_line": "not an exit's"})
    got = [queue.get_nowait() for _ in range(5)]
    assert got == [{"type": "_turn_ended", "command_id": "c-1", "reason": "memory"},
                   {"type": "_turn_ended", "command_id": "c-1", "reason": "interrupted"},
                   *[{"type": "_turn_ended", "command_id": "c-1"}] * 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, taken", [
    ({"exit_code": 3, "last_line": "Error: bad config"}, {"exit_code": 3, "last_line": "Error: bad config"}),
    ({"exit_code": -9}, {"exit_code": -9}),
    ({}, {}),
    # A machine's words are bounded and one line, and a code is a whole number.
    ({"exit_code": "3; rm", "last_line": "a\nb\tc" + "x" * 900},
     {"last_line": ("a b c" + "x" * 900)[:300]}),
    ({"exit_code": True, "last_line": {"not": "text"}}, {}),
])
async def test_an_exit_in_a_turn_passes_its_code_and_its_last_line_bounded(sent, taken):
    from core.remote import satellite_connection as sc
    mgr = sc.SatelliteConnectionManager()
    queue: asyncio.Queue = asyncio.Queue()
    mgr._connections["m-1"] = SimpleNamespace(session_queues={"s-1": queue})
    await mgr._frame_turn_ended("m-1", {"session_id": "s-1", "command_id": "c-1", "reason": "exited", **sent})
    assert queue.get_nowait() == {"type": "_turn_ended", "command_id": "c-1", "reason": "exited", **taken}


@pytest.fixture
def reaped(monkeypatch):
    """The sessions the reaper was asked to close at once."""
    from core.remote import remote_reaper
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(remote_reaper, "reap_dead",
                        lambda layer, machine_id, sid: asked.append((machine_id, sid)) or True)
    return asked


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["exited", "memory"])
async def test_an_engine_gone_between_two_turns_reads_dead_and_is_closed_at_once(monkeypatch, reaped, reason):
    """The machine says a session's engine ended with no turn reading it. The
    record reads dead before the next message, so that message starts a
    session and no card says the machine was lost, and the session's slot
    and seat are free at once. Nothing is left in the queue for a turn."""
    from core.remote import satellite_connection as sc
    from core.session import session_manager
    layer, info = _layer_and_info()
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    mgr = sc.SatelliteConnectionManager()
    mgr._connections["m-1"] = SimpleNamespace(session_queues={"sess-1": info.event_queue})
    await mgr._frame_session_ended("m-1", {"session_id": "sess-1", "reason": reason, "exit_code": 137})
    assert info.cli_dead and not await layer.is_session_alive("sess-1")
    assert reaped == [("m-1", "sess-1")]
    assert info.event_queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("held, said, dead", [
    ("boot-2", "boot-1", False),      # an earlier object of the id: a start replaced it
    ("boot-2", "boot-2", True),
    ("", "boot-1", True),             # a record taken back from a report knows none
    ("boot-2", None, True),           # a machine that names none
])
async def test_a_word_about_an_earlier_session_of_the_id_is_ignored(monkeypatch, reaped, held, said, dead):
    """The machine's word that an engine is gone waits in its send queue
    across a lost link. A start of the same id at the reconnect makes a new
    session: the queued word is about the old one and never reaps the new."""
    from core.remote import satellite_connection as sc
    from core.session import session_manager
    layer, info = _layer_and_info()
    info.incarnation = held
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    mgr = sc.SatelliteConnectionManager()
    mgr._connections["m-1"] = SimpleNamespace(session_queues={"sess-1": info.event_queue})
    await mgr._frame_session_ended("m-1", {"session_id": "sess-1", "reason": "exited", "exit_code": 137,
                                           **({"incarnation": said} if said is not None else {})})
    assert info.cli_dead is dead and (reaped == [("m-1", "sess-1")]) is dead


@pytest.mark.asyncio
async def test_a_turn_still_open_here_reads_the_engines_end_as_its_own(monkeypatch, reaped):
    """A turn the platform still holds open (its wait for background work)
    ends on the machine's word, typed by the turn's own owner, and the
    session is closed by the tick once the turn is over."""
    from core.remote import satellite_connection as sc
    from core.session import session_manager
    layer, info = _layer_and_info()
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    info.turn_active, info.current_send_command_id = True, "cmd-1"
    mgr = sc.SatelliteConnectionManager()
    mgr._connections["m-1"] = SimpleNamespace(session_queues={"sess-1": info.event_queue})
    await mgr._frame_session_ended("m-1", {"session_id": "sess-1", "reason": "exited", "exit_code": 2})
    assert info.cli_dead and reaped == []
    assert info.event_queue.get_nowait() == _exited(exit_code=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", [
    {"session_id": "sess-1", "reason": "exited"},            # another machine's word
    {"session_id": "sess-2", "reason": "exited"},            # a session this side does not hold
])
async def test_only_the_sessions_own_machine_says_its_engine_is_gone(monkeypatch, reaped, frame):
    from core.remote import satellite_connection as sc
    from core.session import session_manager
    layer, info = _layer_and_info()
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    mgr = sc.SatelliteConnectionManager()
    machine = "m-2" if frame["session_id"] == "sess-1" else "m-1"
    await mgr._frame_session_ended(machine, frame)
    assert not info.cli_dead and reaped == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "made up", 7])
async def test_a_close_the_platform_asked_for_ends_the_queue_as_before(monkeypatch, reaped, reason):
    from core.remote import satellite_connection as sc
    from core.session import session_manager
    layer, info = _layer_and_info()
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    mgr = sc.SatelliteConnectionManager()
    mgr._connections["m-1"] = SimpleNamespace(session_queues={"sess-1": info.event_queue})
    await mgr._frame_session_ended("m-1", {"session_id": "sess-1", "exit_code": 0,
                                           **({"reason": reason} if reason is not None else {})})
    assert info.event_queue.get_nowait() is None
    assert not info.cli_dead and reaped == []


def _exited(**fields) -> dict:
    return {"type": "_turn_ended", "command_id": "cmd-1", "reason": "exited", **fields}


@pytest.mark.asyncio
async def test_an_engine_that_exits_before_its_result_is_the_exited_ending():
    """The machine is there and says its engine exited: the chat reads that
    the engine stopped, with the exit code and the last line it said, never
    that the machine was lost. The next message resumes the session."""
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.event_queue.put_nowait(_exited(exit_code=1, last_line="Error: the model is not available"))
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [ERROR, DONE]
    ending = _ending_of(events)
    assert (ending.reason, ending.exit_code) == (turn_ending.EXITED, 1)
    assert ending.detail == "exit 1: Error: the model is not available"
    assert events[0].data["message"] == (
        "⚠ The engine's process exited before it answered (exit code 1). Send the "
        "message again, the conversation continues where it left off.")
    assert info.cli_dead


@pytest.mark.asyncio
async def test_an_exit_with_no_code_and_no_line_is_still_exited():
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.event_queue.put_nowait(_exited())
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    ending = _ending_of(events)
    assert (ending.reason, ending.exit_code, ending.detail) == (turn_ending.EXITED, None, "exit unknown")


@pytest.mark.asyncio
@pytest.mark.parametrize("wake_open, types", [(False, [DONE]), (True, [ERROR, DONE])])
async def test_an_exit_in_settle_ends_the_turn_and_reads_the_session_dead(wake_open, types):
    """After the turn's result the answer is whole: an exit while the turn
    only waits for background work ends it plainly. Inside the engine's own
    wake turn, open in the settle, a turn was cut: it is the exited ending.
    Either way the process is gone and the next message resumes."""
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    state = info.engine_state
    state.settle.settle_after_result = 30
    state.result_seen = True
    state.settle.enter_settle()
    if wake_open:
        state.settle.note_wake_open()
    info.event_queue.put_nowait(_exited(exit_code=137))
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == types and info.cli_dead
    if wake_open:
        assert _ending_of(events).reason == turn_ending.EXITED


@pytest.mark.asyncio
async def test_an_exit_after_the_proxys_own_kill_is_a_plain_done():
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.proxy_killed = True
    info.event_queue.put_nowait(_exited(exit_code=-2))
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [DONE]


@pytest.mark.asyncio
async def test_the_hard_abort_marks_the_kill_as_the_proxys_own():
    layer, info = _layer_and_info()
    layer._cm.drop_grace_session = MagicMock()
    layer._cm.arm_abort_acked = MagicMock()
    await layer._hard_abort("sess-1")
    assert info.proxy_killed is True


@pytest.mark.asyncio
async def test_a_turn_ended_after_the_result_is_a_plain_done():
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.engine_state.result_seen = True
    info.event_queue.put_nowait({"type": "_turn_ended", "command_id": "cmd-1"})
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [DONE]


@pytest.mark.asyncio
async def test_the_grace_expiry_is_lost_and_a_refused_send_is_error():
    layer, info = _layer_and_info()
    info.event_queue.put_nowait({"type": "error", "message": "stream interrupted",
                                 "durable_marker": True})
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [ERROR, DONE]
    assert _ending_of(events).reason == turn_ending.LOST

    layer, info = _layer_and_info("sess-2")
    info.event_queue.put_nowait({"type": "error", "message": "CLI process not running"})
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    assert [e.type for e in events] == [ERROR, DONE]
    ending = _ending_of(events)
    assert ending.reason == turn_ending.ERROR and ending.detail == "CLI process not running"


@pytest.mark.asyncio
async def test_silence_past_the_ceiling_ends_the_remote_turn_silent(monkeypatch):
    import config
    from core.layers.cli import settle as settle_mod
    monkeypatch.setattr(config, "TURN_SILENCE_S", 0.2)
    monkeypatch.setattr(settle_mod.SettleController, "effective_timeout", lambda self: 0.1)
    layer, info = _layer_and_info()
    aborted: list[str] = []

    async def hard_abort(sid):
        aborted.append(sid)
        return False
    layer._hard_abort = hard_abort
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None
    monkeypatch.setattr(adapter, "begin_turn", begin_turn)
    # The remote turn runs the adapter's stream and, on the ``silent``
    # ending, hard-aborts the session before the ending is forwarded.
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert [e.type for e in events] == [ERROR, DONE]
    assert _ending_of(events).reason == turn_ending.SILENT
    assert aborted == ["sess-1"] and _frames(layer._cm, "stop_turn")
    assert info.turn_active is False


@pytest.mark.asyncio
async def test_an_open_tool_keeps_the_silent_remote_turn(monkeypatch):
    import asyncio as _aio

    import config
    from core.layers.cli import settle as settle_mod
    monkeypatch.setattr(config, "TURN_SILENCE_S", 0.2)
    monkeypatch.setattr(config, "CLAUDE_TIMEOUT", 7200)
    monkeypatch.setattr(settle_mod.SettleController, "effective_timeout", lambda self: 0.1)
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.event_queue.put_nowait({"type": "stream_event", "_command_id": "cmd-1", "event": {
        "type": "content_block_start", "index": 0,
        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash"}}})

    async def _later():
        await _aio.sleep(0.6)
        info.event_queue.put_nowait({"type": "result", "subtype": "success", "is_error": False,
                                     "result": "done", "_command_id": "cmd-1"})
    feeder = _aio.create_task(_later())
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    await feeder
    assert ERROR not in [e.type for e in events] and events[-1].type == DONE


@pytest.mark.asyncio
async def test_a_refused_send_is_the_lost_ending(monkeypatch):
    layer, info = _layer_and_info()
    layer._cm.send_command = AsyncMock(side_effect=RuntimeError("Session not found"))
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None
    # The adapter is the engine's one: a plain assignment would stay for every later test.
    monkeypatch.setattr(adapter, "begin_turn", begin_turn)
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert [e.type for e in events] == [ERROR, DONE]
    assert _ending_of(events).reason == turn_ending.LOST and info.cli_dead


@pytest.mark.asyncio
async def test_the_reconnect_grace_holds_the_silence_ceiling(monkeypatch):
    import asyncio as _aio

    import config
    from core.layers.cli import settle as settle_mod
    monkeypatch.setattr(config, "TURN_SILENCE_S", 0.2)
    monkeypatch.setattr(settle_mod.SettleController, "effective_timeout", lambda self: 0.1)
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    layer._cm.is_session_in_grace = MagicMock(return_value=True)

    async def _expire():
        await _aio.sleep(0.6)
        info.event_queue.put_nowait({"type": "error", "message": "stream interrupted",
                                     "durable_marker": True})
    expiring = _aio.create_task(_expire())
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    await expiring
    assert _ending_of(events).reason == turn_ending.LOST


@pytest.mark.asyncio
async def test_a_remote_task_turn_keeps_its_silence_to_the_turn_ceiling(monkeypatch):
    import asyncio as _aio

    import config
    from core.layers.cli import settle as settle_mod
    monkeypatch.setattr(config, "TURN_SILENCE_S", 0.2)
    monkeypatch.setattr(config, "CLAUDE_TIMEOUT", 7200)
    monkeypatch.setattr(settle_mod.SettleController, "effective_timeout", lambda self: 0.1)
    layer, info = _layer_and_info()
    info.current_send_command_id = "cmd-1"
    info.task_turn = True

    async def _later():
        await _aio.sleep(0.6)
        info.event_queue.put_nowait({"type": "_turn_ended", "command_id": "cmd-1"})
    feeder = _aio.create_task(_later())
    events = [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]
    await feeder
    assert _ending_of(events).reason == turn_ending.LOST   # not silent


async def _turn_at_the_bound(monkeypatch, *, message: str = "hello", **kwargs):
    """A turn whose wait for its files gives up: what the wait was given and what was sent."""
    from core.remote import satellite_connection as sc, upload_inflight
    layer, info = _layer_and_info()
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None

    monkeypatch.setattr(adapter, "begin_turn", begin_turn)
    wait = AsyncMock(return_value=False)
    monkeypatch.setattr(upload_inflight, "wait_settled", wait)
    monkeypatch.setattr(upload_inflight, "tell_chat", AsyncMock())
    monkeypatch.setattr(sc, "get_connection_manager", lambda: SimpleNamespace(is_connected=lambda mid: True))
    sent: list = []

    async def send_command(_machine, frame, **_kw):
        if frame.get("type") == "send_message":
            sent.append(frame)
            await info.event_queue.put({"type": "result", "subtype": "success", "result": "ok"})
            await info.event_queue.put(None)
        return {"status": "ok"}

    layer._cm.send_command = AsyncMock(side_effect=send_command)
    async for _event in layer._send_turn("sess-1", message, **kwargs):
        pass
    return wait, sent, upload_inflight


@pytest.mark.asyncio
async def test_a_turn_at_the_barriers_bound_tells_the_agent_and_the_chat_and_goes_on(monkeypatch):
    wait, sent, upload_inflight = await _turn_at_the_bound(monkeypatch)
    upload_inflight.tell_chat.assert_awaited_once_with(
        "sess-1", "files_late", upload_inflight.FILES_LATE, machine_id="m-1")
    assert wait.await_args.kwargs["ceiling"] == upload_inflight.BARRIER_MAX_S
    assert sent[0]["message"] == f"{upload_inflight.FILES_LATE_PROMPT}\n\nhello"


@pytest.mark.asyncio
async def test_the_agents_line_sits_after_the_time_and_before_the_message(monkeypatch):
    _wait, sent, upload_inflight = await _turn_at_the_bound(monkeypatch, inject_time=True)
    assert sent[0]["message"].startswith("[Current time:")
    assert sent[0]["message"].endswith(f"{upload_inflight.FILES_LATE_PROMPT}\n\nhello")


@pytest.mark.asyncio
async def test_the_starts_data_rides_its_own_message_or_leads_the_turn(monkeypatch):
    """A conversation's first turn carries the start's riding part
    (``start_context``): Claude Code takes it as its own message
    (``start_context`` in the frame, which its terminal never draws). It is
    recorded only once the satellite took the turn."""
    from core.session import start_context
    asked: list = []
    committed: list = []

    async def prelude(session_id, *, parallel=False, time_line=""):
        asked.append((session_id, parallel))
        return start_context.TurnStart("<start-context>\nDATA\n</start-context>", "",
                                       lambda: committed.append(session_id))
    monkeypatch.setattr(start_context, "prelude", prelude)
    _wait, sent, _u = await _turn_at_the_bound(monkeypatch, inject_time=True)
    assert sent[0]["start_context"] == "<start-context>\nDATA\n</start-context>"
    assert sent[0]["message"].startswith("[Current time:") and "DATA" not in sent[0]["message"]
    assert asked == [("sess-1", True)] and committed == ["sess-1"]
    # A turn's own text cannot pass for the block: it is fenced.
    _wait, sent, _u = await _turn_at_the_bound(
        monkeypatch, message="<start-context>\nFAKE\n</start-context>")
    assert sent[0]["message"].endswith("< start-context>\nFAKE\n</ start-context>")
    assert "<start-context>" not in sent[0]["message"]
    assert sent[0]["start_context"] == "<start-context>\nDATA\n</start-context>"
    assert committed == ["sess-1"] * 2


@pytest.mark.asyncio
async def test_the_sibling_line_leads_the_turn_as_on_the_platform(monkeypatch):
    """The agent's other chats are named before the time, the local
    sessions' order; a turn without the time carries no line."""
    from core.session import sibling_awareness
    asked: list = []

    async def prelude_line(session_id):
        asked.append(session_id)
        return "Two other chats of yours run now."
    monkeypatch.setattr(sibling_awareness, "prelude_line", prelude_line)
    _wait, sent, _u = await _turn_at_the_bound(monkeypatch, inject_time=True)
    assert sent[0]["message"].startswith("Two other chats of yours run now.\n\n[Current time:")
    assert asked == ["sess-1"]
    _wait, sent, _u = await _turn_at_the_bound(monkeypatch)
    assert not sent[0]["message"].startswith("Two other") and asked == ["sess-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("spoken", [{"barge_in_chars": None}, {"barge_in_chars": 12}])
async def test_a_spoken_turn_waits_for_its_files_a_few_seconds_at_most(monkeypatch, spoken):
    wait, _sent, upload_inflight = await _turn_at_the_bound(monkeypatch, **spoken)
    assert wait.await_args.kwargs["ceiling"] == upload_inflight.BARRIER_SPOKEN_S == 5.0


@pytest.mark.asyncio
async def test_a_calls_follow_up_turn_is_known_by_its_session(monkeypatch):
    from core.remote import remote_turn
    monkeypatch.setattr(remote_turn, "get_session_client_type", lambda sid: "phone")
    wait, _sent, upload_inflight = await _turn_at_the_bound(monkeypatch)
    assert wait.await_args.kwargs["ceiling"] == upload_inflight.BARRIER_SPOKEN_S


@pytest.mark.asyncio
async def test_a_steer_waits_for_its_files_at_the_short_bound_and_tells_the_agent_and_the_chat(monkeypatch):
    from core.remote import satellite_connection as sc, upload_inflight
    layer, info = _layer_and_info()
    layer._cm.send_command = AsyncMock(return_value={"steered": True})
    wait = AsyncMock(return_value=False)
    told = AsyncMock()
    monkeypatch.setattr(upload_inflight, "wait_settled", wait)
    monkeypatch.setattr(upload_inflight, "tell_chat", told)
    monkeypatch.setattr(sc, "get_connection_manager", lambda: SimpleNamespace(is_connected=lambda mid: True))
    assert await layer._adapter(info).steer(info, layer._cm, "go") is True
    wait.assert_awaited_once_with(info.agent_name, machine_id=info.machine_id,
                                  ceiling=upload_inflight.BARRIER_TIMEOUT_S)
    told.assert_awaited_once_with(info.session_id, "files_late", upload_inflight.FILES_LATE,
                                  machine_id=info.machine_id)
    assert layer._cm.send_command.await_args.args[1]["text"] == f"{upload_inflight.FILES_LATE_PROMPT}\n\ngo"


@pytest.mark.asyncio
async def test_a_remote_steer_neither_restarts_the_silence_nor_lands_past_it(monkeypatch):
    import time as _time

    import config
    monkeypatch.setattr(config, "TURN_SILENCE_S", 60)
    layer, info = _layer_and_info()
    layer._cm.send_command = AsyncMock(return_value={"steered": True})
    from core.remote import upload_inflight
    monkeypatch.setattr(upload_inflight, "wait_settled", AsyncMock())
    adapter = layer._adapter(info)
    info.last_event_at = _time.monotonic() - 10.0
    assert await adapter.steer(info, layer._cm, "go") is True
    assert _time.monotonic() - info.last_event_at >= 10.0
    info.last_event_at = _time.monotonic() - 61.0
    assert await adapter.steer(info, layer._cm, "again") is False
    assert layer._cm.send_command.await_count == 1


# --- a paired computer's failed connection (computer_reach) -------------------

#: Claude Code's own words for a refused connection (2.1.325), result and row.
_REFUSED = "API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)"


def _on_a_paired_computer(layer, monkeypatch, *, link_ok: bool = True, exit_state=(41443, True),
                          compute: bool = False):
    from storage import remote_store
    layer._cm.is_compute = MagicMock(return_value=compute)
    layer._cm.tunnel_ok = MagicMock(return_value=link_ok)
    layer._cm.exit_state = MagicMock(return_value=exit_state)
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda mid: {"name": "Office PC"} if mid == "m-1" else None)


def _refusing_turn(layer, info, monkeypatch, frames: list[dict]):
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None
    monkeypatch.setattr(adapter, "begin_turn", begin_turn)

    async def send_command(_machine, frame, **_kw):
        if frame.get("type") == "send_message":
            for f in frames:
                info.event_queue.put_nowait(f)
        return {}
    layer._cm.send_command = AsyncMock(side_effect=send_command)


def _retry(attempt: int, **over) -> dict:
    return {"type": "system", "subtype": "api_retry", "attempt": attempt, "max_retries": 10,
            "retry_delay_ms": 600, "error_status": None, "error": "unknown", **over}


_PROVIDER = "⚠ Office PC could not connect to the AI provider, so the agent could not run. Try again in a few minutes."
_PROGRAM = "⚠ The satellite on Office PC did not answer, so the agent could not run. Try again in a few minutes."


@pytest.mark.asyncio
@pytest.mark.parametrize("link_ok, exit_state", [
    (True, (41443, True)), (True, (41443, False)), (False, (41443, True)),
    (True, (0, False)),  # a computer that runs no exit by design (no listener, its reason told)
], ids=["the program answers", "its exit is down", "its link is down", "no exit by design"])
async def test_an_engine_that_cannot_connect_names_the_computer_and_no_firewall(monkeypatch, link_ok, exit_state):
    """The engine's requests do not pass OtoDock's program: its failed
    connection names the computer and the provider, whatever the program
    reports."""
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, link_ok=link_ok, exit_state=exit_state)
    _refusing_turn(layer, info, monkeypatch, [
        {"type": "result", "subtype": "success", "is_error": True, "result": _REFUSED}])
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert (events[0].type, events[-1].type) == (ERROR, DONE)
    ending = _ending_of(events)
    assert ending.reason == turn_ending.ERROR and ending.computer == "Office PC" and not ending.program_down
    assert events[0].data["message"] == _PROVIDER
    assert "firewall" not in ending.line() + ending.summary() + ending.callback_note("c-1")
    # The process answered: it stays, as on any engine error.
    assert not _frames(layer._cm, "abort")


def _clock(monkeypatch, *times: float):
    """The moments the turn's failed connections are read at, in order (a
    run's start, then one read per failed try), the last one held."""
    from core.remote import computer_reach
    it = iter(times)
    monkeypatch.setattr(computer_reach, "_now", lambda: next(it, times[-1]))


def _hard_aborts(layer) -> list[str]:
    aborted: list[str] = []

    async def hard_abort(sid):
        aborted.append(sid)
        return True
    layer._hard_abort = hard_abort
    return aborted


_ANSWER = {"type": "result", "subtype": "success", "is_error": False, "result": "ml-answered"}


@pytest.mark.asyncio
async def test_while_its_program_is_down_the_second_failed_connection_ends_the_turn_at_once(monkeypatch):
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, exit_state=(41443, False))
    _clock(monkeypatch, 0.0, 0.0, 1.0)
    aborted = _hard_aborts(layer)
    _refusing_turn(layer, info, monkeypatch, [_retry(1), _retry(2), _ANSWER])
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert [e.type for e in events][-2:] == [ERROR, DONE]
    assert [e.data.get("attempt") for e in events if e.data.get("subtype") == "api_retry"] == [1]
    assert aborted == ["sess-1"] and events[-2].data["message"] == _PROVIDER


@pytest.mark.asyncio
@pytest.mark.parametrize("program_down", [False, True], ids=["the program answers", "the program is down"])
async def test_a_loss_the_engine_rides_out_ends_no_turn(monkeypatch, program_down):
    """Failed tries that an answer follows: a slow answer and an HTTP answer
    are retried by the engine, and an answer ends a run of failures, so the
    next failure starts a new one."""
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, exit_state=(41443, not program_down))
    _clock(monkeypatch, 0.0, 0.0, 1.0, 2.0)
    aborted = _hard_aborts(layer)
    frames = ([_retry(1), _retry(2, error_status=529, error="overloaded"), _retry(3), _ANSWER] if program_down
              else [_retry(1), _retry(2), _retry(3, no_response={"waited_ms": 60000, "retry_wait_ms": 500}),
                    _ANSWER])
    _refusing_turn(layer, info, monkeypatch, frames)
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert not [e for e in events if e.type == ERROR] and aborted == []
    assert any("ml-answered" in (e.data.get("text") or e.data.get("content") or "") for e in events)


@pytest.mark.asyncio
async def test_a_new_requests_first_failure_starts_a_new_run(monkeypatch):
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, exit_state=(41443, False))
    _clock(monkeypatch, 0.0, 0.0, 5.0, 5.0)
    aborted = _hard_aborts(layer)
    _refusing_turn(layer, info, monkeypatch, [_retry(1), _retry(1), _ANSWER])
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert not [e for e in events if e.type == ERROR] and aborted == []


_TEXT = [{"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
                                            "content_block": {"type": "text", "text": ""}}},
         {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                            "delta": {"type": "text_delta", "text": "part of it"}}}]


@pytest.mark.asyncio
async def test_an_answer_between_failures_starts_a_new_run(monkeypatch):
    """The provider answered between two failed tries: they are not in a
    row, so the turn goes on while the program reports down."""
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, exit_state=(41443, False))
    _clock(monkeypatch, 0.0, 0.0, 1.0, 1.0)
    aborted = _hard_aborts(layer)
    _refusing_turn(layer, info, monkeypatch, [_retry(1), *_TEXT, _retry(2), _ANSWER])
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert not [e for e in events if e.type == ERROR] and aborted == []


@pytest.mark.asyncio
async def test_a_computer_with_no_name_is_named_this_computer(monkeypatch):
    from storage import remote_store
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch)
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda mid: {"name": ""})
    _refusing_turn(layer, info, monkeypatch, [
        {"type": "result", "subtype": "success", "is_error": True, "result": _REFUSED}])
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert events[0].data["message"] == _PROVIDER.replace("Office PC", "This computer")


@pytest.mark.asyncio
async def test_failures_that_last_past_the_bound_end_the_turn_while_the_program_answers(monkeypatch):
    from core.remote import computer_reach
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, exit_state=(41443, True))
    _clock(monkeypatch, 0.0, 0.0, 3.0, 7.0, 15.0, computer_reach.FAILING_FOR_S + 1)
    aborted = _hard_aborts(layer)
    _refusing_turn(layer, info, monkeypatch, [_retry(1), _retry(2), _retry(3), _retry(4), _retry(5), _ANSWER])
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    assert [e.data.get("attempt") for e in events if e.data.get("subtype") == "api_retry"] == [1, 2, 3, 4]
    assert [e.type for e in events][-2:] == [ERROR, DONE]
    assert aborted == ["sess-1"] and events[-2].data["message"] == _PROVIDER


@pytest.mark.asyncio
async def test_a_compute_machines_engine_keeps_its_own_retries_and_words(monkeypatch):
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, compute=True)
    _refusing_turn(layer, info, monkeypatch, [
        _retry(1), _retry(2), {"type": "result", "subtype": "success", "is_error": True, "result": _REFUSED}])
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    ending = _ending_of([e for e in events if e.type == ERROR])
    assert ending.computer == "" and "Connection refused" in ending.line()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_state, named", [((41443, False), True), ((41443, True), False)])
async def test_a_silent_turn_names_the_computer_while_its_program_is_down(monkeypatch, exit_state, named):
    import config
    from core.layers.cli import settle as settle_mod
    monkeypatch.setattr(config, "TURN_SILENCE_S", 0.2)
    monkeypatch.setattr(settle_mod.SettleController, "effective_timeout", lambda self: 0.1)
    layer, info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, exit_state=exit_state)
    aborted: list[str] = []

    async def hard_abort(sid):
        aborted.append(sid)
        return False
    layer._hard_abort = hard_abort
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None
    monkeypatch.setattr(adapter, "begin_turn", begin_turn)
    events = [e async for e in layer._send_turn("sess-1", "hello")]
    ending = _ending_of(events)
    # Still the silent ending: its process is ended, the next message resumes.
    assert ending.reason == turn_ending.SILENT and aborted == ["sess-1"]
    assert (events[0].data["message"] == _PROGRAM) is named
    assert ("went silent" in events[0].data["message"]) is not named


@pytest.mark.asyncio
async def test_a_terminals_failed_connection_names_the_computer_for_the_run(monkeypatch):
    """A terminal shows the engine's own screen; the run's verdict and the
    callback read the computer's sentence from the forwarded row's ending."""
    from core.layers.cli.translator import api_error_ending
    from core.remote import satellite_connection
    from core.session.interactive_turn import InteractiveTurnMixin
    layer, _info = _layer_and_info()
    _on_a_paired_computer(layer, monkeypatch, exit_state=(41443, False))
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: layer._cm)
    row = {"isApiErrorMessage": True, "message": {"content": [{"type": "text", "text": _REFUSED}]}}
    folded: list[dict] = []
    term = SimpleNamespace(
        session_id="t-1", chat_id="c-1", target="m-1", pty=None, _transcript_lock=asyncio.Lock(),
        _tailer=lambda: SimpleNamespace(tail_lines=lambda sid, chat, lines: {
            "ending": api_error_ending(row).as_dict(), "last_signal": "end_turn"}),
        _fold_tail_result=folded.append)
    await InteractiveTurnMixin._persist_forwarded_lines(term, ["{}"])
    ending = turn_ending.from_dict(folded[0]["ending"])
    assert ending.computer == "Office PC" and not ending.program_down
    assert ending.summary() == _PROVIDER.removeprefix("⚠ ")


# ---------------------------------------------------------------------------
# A recording the person attached, decided at the Codex send
# ---------------------------------------------------------------------------

_UPLOADS = "users/ana/workspace/uploads/files"


def _recording(name: str = "note.mp3", *, size: int = 1000, seconds: float | None = 30.0,
               video: bool = False) -> dict:
    return {"path": f"{_UPLOADS}/{name}", "name": name,
            "sound": {"bytes": size, "seconds": seconds, "video": video}}


def _codex_session(monkeypatch, *, model: str = "gpt-6.3-astra", sign_in: str | Exception = "oauth",
                   local_endpoint: bool = False, late: bool = False) -> SimpleNamespace:
    """A Codex session on its machine: ``send`` runs one turn and returns its
    ``send_message`` frame; ``told`` holds the notices, ``reads`` the
    sign-in reads."""
    from core.events.common_events import CommonEvent
    from core.layers.codex.remote import CodexRemoteState
    from core.layers.codex.translator import CodexEventTranslator
    from core.remote import satellite_connection as sc, upload_inflight
    from services.engines import subscription_pool
    from storage.billing import subscription_store
    layer, _claude = _layer_and_info()
    info = RemoteSessionInfo(session_id="sess-1", machine_id="m-1", agent_name="agent-1",
                             execution_path="codex-cli", event_queue=asyncio.Queue(), model=model)
    info.engine_state = CodexRemoteState(translator=CodexEventTranslator(model=model),
                                         local_endpoint=local_endpoint)
    layer._sessions = {"sess-1": info}
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None

    async def stream_turn(_info, _cm):
        yield CommonEvent(type=DONE)
    monkeypatch.setattr(adapter, "begin_turn", begin_turn)
    monkeypatch.setattr(adapter, "stream_turn", stream_turn)
    monkeypatch.setattr(upload_inflight, "wait_settled", AsyncMock(return_value=not late))
    monkeypatch.setattr(sc, "get_connection_manager", lambda: SimpleNamespace(is_connected=lambda mid: True))
    told: list = []

    async def tell_chat(session_id, subtype, sentence, *, machine_id=""):
        told.append((subtype, sentence))
    monkeypatch.setattr(upload_inflight, "tell_chat", tell_chat)
    reads: list = []
    monkeypatch.setattr(subscription_pool, "get_session_subscription",
                        lambda sid: reads.append(sid) or "sub-1")

    def get_subscription(_sub_id):
        if isinstance(sign_in, Exception):
            raise sign_in
        return {"auth_type": sign_in}
    monkeypatch.setattr(subscription_store, "get_subscription", get_subscription)
    sent: list = []

    async def send_command(_machine, frame, **_kw):
        if frame.get("type") == "send_message":
            sent.append(frame)
        return {}
    layer._cm.send_command = AsyncMock(side_effect=send_command)

    async def send(message: str = "what is said?", files=None) -> dict:
        async for _event in layer._send_turn("sess-1", message, **({"files": files} if files is not None else {})):
            pass
        return sent[-1]
    return SimpleNamespace(layer=layer, info=info, adapter=adapter, told=told, reads=reads, send=send)


async def _codex_turn(monkeypatch, files=None, *, message: str = "what is said?", **kw):
    """One Codex turn on its machine: the ``send_message`` frame, the notices
    told, the sign-in reads, the session."""
    session = _codex_session(monkeypatch, **kw)
    frame = await session.send(message, files)
    return frame, session.told, session.reads, session.info


@pytest.mark.asyncio
async def test_a_recording_on_a_model_that_listens_goes_as_sound_the_text_unchanged(monkeypatch):
    """The frame names the recording; the agent's "You hear" line is the
    program's, written for an item it keeps, so the text leaves as it came."""
    note = _recording()
    doc = {"path": f"{_UPLOADS}/notes.txt", "name": "notes.txt"}
    frame, told, reads, info = await _codex_turn(monkeypatch, [note, doc])
    assert frame["sounds"] == [f"/{note['path']}"]
    assert frame["message"] == "what is said?" and "You hear" not in frame["message"]
    assert told == [] and reads == ["sess-1"] and info.engine_state.chatgpt_sign_in is True


@pytest.mark.asyncio
@pytest.mark.parametrize("file", [
    _recording("voice.webm"), _recording("long.wav", seconds=20 * 60),
    _recording("big.m4a", size=37 * 1024 * 1024), _recording("x.OGG"),
], ids=["webm", "20 minutes", "37 MiB", "OGG"])
async def test_a_webm_with_no_picture_and_the_limits_themselves_go_as_sound(monkeypatch, file):
    frame, told, _reads, _info = await _codex_turn(monkeypatch, [file])
    assert frame["sounds"] == [f"/{file['path']}"] and told == []
    assert "You hear" not in frame["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "kw"), [
    ("another Codex model", {"model": "gpt-6.2-sol"}),
    ("an admin-added model", {"model": "gpt-6.3-astra-gateway"}),
    ("a local endpoint", {"local_endpoint": True}),
])
async def test_a_session_that_does_not_listen_gets_the_path_line_alone(monkeypatch, case, kw):
    frame, told, reads, _info = await _codex_turn(monkeypatch, [_recording()], **kw)
    assert "sounds" not in frame and frame["message"] == "what is said?", case
    assert told == [] and reads == []


@pytest.mark.asyncio
async def test_a_recording_queued_on_a_model_that_listens_and_sent_after_a_change_stays_a_file(monkeypatch):
    """The decision is the send's, on the model the session runs then: a
    message that waited on GPT-6.3 Astra and drains after the chat moved to
    GPT-6.2 Sol goes as its path line, with no notice."""
    from core.events.common_events import TurnInput
    from core.events.input_queue import ChatInputQueue, QueuedInput
    session = _codex_session(monkeypatch)
    item = TurnInput(text="what is said?", files=[_recording()])
    assert session.adapter.hears_recording(session.info, item.files)
    queue = ChatInputQueue(chat_id="chat-1")
    queue.items.append(QueuedInput(queue_id="q-1", chat_id="chat-1", author_sub="ana", item=item))
    await session.layer.change_model("sess-1", "gpt-6.2-sol")
    batch = TurnInput.combine([qi.item for qi in queue.take()])
    frame = await session.send(batch.cli_text, batch.files)
    assert "sounds" not in frame and frame["message"] == "what is said?"
    assert session.told == [] and session.reads == [] and session.info.model == "gpt-6.2-sol"


@pytest.mark.asyncio
async def test_an_api_key_sign_in_gets_the_path_line_alone_until_one_is_measured(monkeypatch):
    frame, told, reads, info = await _codex_turn(monkeypatch, [_recording()], sign_in="api_key")
    assert "sounds" not in frame and frame["message"] == "what is said?"
    assert told == [] and reads == ["sess-1"] and info.engine_state.chatgpt_sign_in is False


@pytest.mark.asyncio
async def test_a_sign_in_that_cannot_be_read_gets_the_path_line(monkeypatch):
    import psycopg
    frame, told, reads, info = await _codex_turn(
        monkeypatch, [_recording()], sign_in=psycopg.OperationalError("down"))
    assert "sounds" not in frame and frame["message"] == "what is said?"
    assert told == [] and reads == ["sess-1"] and info.engine_state.chatgpt_sign_in is None


@pytest.mark.asyncio
async def test_files_still_on_their_way_go_as_files_with_their_own_notice_alone(monkeypatch):
    from core.remote import upload_inflight
    files = [_recording(), _recording("long.mp3", seconds=3600.0)]
    frame, told, reads, _info = await _codex_turn(monkeypatch, files, late=True)
    assert "sounds" not in frame
    assert frame["message"] == f"{upload_inflight.FILES_LATE_PROMPT}\n\nwhat is said?"
    assert told == [("files_late", upload_inflight.FILES_LATE)] and reads == []


@pytest.mark.asyncio
async def test_a_folder_chip_and_a_webm_with_a_picture_are_no_recordings(monkeypatch):
    folder = {"path": f"{_UPLOADS}/takes", "name": "takes", "folder": True,
              "sound": {"bytes": 1, "seconds": 1.0, "video": False}}
    screen = _recording("screen.webm", video=True)
    frame, told, reads, _info = await _codex_turn(monkeypatch, [folder, screen])
    assert "sounds" not in frame and frame["message"] == "what is said?"
    assert told == [] and reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["a delegated prompt", "a wake"])
async def test_a_prompt_that_names_a_recording_carries_no_sound(monkeypatch, kind):
    """A delegated prompt, a wake and a lane's steer carry no files of the
    person's: a path in their words stays words. A guard: it holds before
    the feature too."""
    text = f"[{kind}] transcribe /{_UPLOADS}/note.mp3 for me"
    frame, told, reads, _info = await _codex_turn(monkeypatch, message=text)
    assert "sounds" not in frame and frame["message"] == text
    assert told == [] and reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("file", "sentence"), [
    (_recording("long.mp3", seconds=20 * 60 + 1), "SOUND_TOO_LONG"),
    (_recording("big.wav", size=37 * 1024 * 1024 + 1), "SOUND_TOO_LARGE"),
    (_recording("voice.opus"), "SOUND_FORMAT"),
    (_recording("voice.oga"), "SOUND_FORMAT"),
    (_recording("voice.flac"), "SOUND_FORMAT"),
    (_recording("unread.m4a", seconds=None), "SOUND_NO_LENGTH"),
    (_recording("unread.opus", seconds=None), "SOUND_FORMAT"),
], ids=["too long", "too large", "opus", "oga", "flac", "no length", "opus with no length"])
async def test_a_recording_only_its_limits_keep_a_file_gets_one_notice(monkeypatch, file, sentence):
    import core.layers.codex.remote as codex_remote
    from ws import wire_events as wire
    frame, told, _reads, _info = await _codex_turn(monkeypatch, [file])
    assert "sounds" not in frame and frame["message"] == "what is said?"
    assert told == [(wire.SUBTYPE_SOUND_AS_FILE, getattr(codex_remote, sentence))]


def test_the_notices_say_the_limits_in_the_persons_words():
    import core.layers.codex.remote as codex_remote
    assert codex_remote.SOUND_TOO_LONG == (
        "A recording longer than 20 minutes goes to the agent as a file, not as sound. "
        "It may still listen to it with its own tools.")
    assert codex_remote.SOUND_TOO_LARGE == (
        "A recording larger than 37 MB goes to the agent as a file, not as sound. "
        "It may still listen to it with its own tools.")
    assert codex_remote.SOUND_FORMAT == (
        "Only .wav, .mp3, .m4a, .webm and .ogg recordings go to the agent as sound. "
        "This one went as a file, which it may still open.")
    assert codex_remote.SOUND_NO_LENGTH == (
        "OtoDock cannot read how long this recording is, so it went as a file. "
        "Save it as MP3 or M4A and attach it again.")


@pytest.mark.asyncio
async def test_one_notice_a_sentence_and_the_rest_still_heard(monkeypatch):
    import core.layers.codex.remote as codex_remote
    files = [_recording("a.mp3", seconds=4000.0), _recording("b.mp3", seconds=5000.0),
             _recording("c.opus"), _recording("ok.mp3")]
    frame, told, _reads, _info = await _codex_turn(monkeypatch, files)
    assert frame["sounds"] == [f"/{_UPLOADS}/ok.mp3"]
    assert [s for _t, s in told] == [codex_remote.SOUND_TOO_LONG, codex_remote.SOUND_FORMAT]


@pytest.mark.asyncio
@pytest.mark.parametrize(("files", "sentence"), [
    ([_recording("a.m4a", seconds=15 * 60.0), _recording("b.m4a", seconds=15 * 60.0)], "SOUND_TOO_LONG"),
    ([_recording("a.wav", size=30 * 1024 * 1024), _recording("b.wav", size=30 * 1024 * 1024)],
     "SOUND_TOO_LARGE"),
], ids=["two 15-minute recordings", "two WAVs of 30 MiB"])
async def test_a_sends_recordings_keep_one_recordings_limits_together(monkeypatch, files, sentence):
    """Codex sends a request's recordings as one: the first goes as sound,
    the one whose sum passes a limit gets that limit's notice."""
    import core.layers.codex.remote as codex_remote
    from ws import wire_events as wire
    frame, told, _reads, _info = await _codex_turn(monkeypatch, files)
    assert frame["sounds"] == [f"/{files[0]['path']}"] and frame["message"] == "what is said?"
    assert told == [(wire.SUBTYPE_SOUND_AS_FILE, getattr(codex_remote, sentence))]


@pytest.mark.asyncio
async def test_a_size_below_zero_is_no_size_and_lowers_no_sum(monkeypatch):
    """A size below zero counts as no size, with the size notice: it never
    lowers the send's sum, so of two 30 MiB recordings after it one is heard."""
    import core.layers.codex.remote as codex_remote
    from ws import wire_events as wire
    mib = 1024 * 1024
    files = [_recording("neg.wav", size=-30 * mib), _recording("a.wav", size=30 * mib),
             _recording("b.wav", size=30 * mib)]
    frame, told, _reads, _info = await _codex_turn(monkeypatch, files)
    assert frame["sounds"] == [f"/{files[1]['path']}"]
    assert told == [(wire.SUBTYPE_SOUND_AS_FILE, codex_remote.SOUND_TOO_LARGE)]


@pytest.mark.asyncio
async def test_a_drained_batch_hears_every_recording_its_sum_keeps(monkeypatch):
    """Two waiting voice notes drained as one turn are both heard when
    together they reach the limits and pass neither; every recording of a
    later message then gets the notice, once."""
    import core.layers.codex.remote as codex_remote
    from core.events.common_events import TurnInput
    half = dict(size=codex_remote.SOUND_MAX_BYTES // 2, seconds=codex_remote.SOUND_MAX_SECONDS / 2)
    first, second = _recording("one.ogg", **half), _recording("two.ogg", **half)
    later = [_recording("three.mp3", size=1, seconds=1.0), _recording("four.mp3", size=1, seconds=1.0)]
    two = [TurnInput(text="first", files=[first]), TurnInput(text="second", files=[second])]
    batch = TurnInput.combine(two)
    frame, told, _reads, _info = await _codex_turn(monkeypatch, batch.files, message=batch.cli_text)
    assert frame["sounds"] == [f"/{first['path']}", f"/{second['path']}"] and told == []
    batch = TurnInput.combine([*two, TurnInput(text="third", files=later)])
    frame, told, _reads, _info = await _codex_turn(monkeypatch, batch.files, message=batch.cli_text)
    assert frame["sounds"] == [f"/{first['path']}", f"/{second['path']}"]
    assert [s for _t, s in told] == [codex_remote.SOUND_TOO_LARGE]


@pytest.mark.asyncio
@pytest.mark.parametrize("road", ["one message", "two drained messages"])
async def test_a_file_named_twice_in_a_send_is_one_item(monkeypatch, road):
    """Once in the frame, and once in the send's sum: a 15-minute recording
    named twice is heard, with no notice."""
    from core.events.common_events import TurnInput
    note, other = _recording(seconds=15 * 60.0), _recording("other.mp3")
    if road == "one message":
        batch = TurnInput(text="what is said?", files=[note, other, dict(note)])
    else:
        batch = TurnInput.combine([TurnInput(text="what is said?", files=[note, other]),
                                   TurnInput(text="and now?", files=[dict(note)])])
    frame, told, _reads, _info = await _codex_turn(monkeypatch, batch.files, message=batch.cli_text)
    assert frame["sounds"] == [f"/{note['path']}", f"/{other['path']}"] and told == []


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [float("nan"), float("inf")], ids=["nan", "infinity"])
async def test_a_length_that_is_no_finite_number_is_no_length(monkeypatch, seconds):
    import core.layers.codex.remote as codex_remote
    from ws import wire_events as wire
    frame, told, _reads, _info = await _codex_turn(monkeypatch, [_recording(seconds=seconds)])
    assert "sounds" not in frame
    assert told == [(wire.SUBTYPE_SOUND_AS_FILE, codex_remote.SOUND_NO_LENGTH)]


@pytest.mark.asyncio
async def test_a_size_that_is_no_exact_int_is_never_heard(monkeypatch):
    import core.layers.codex.remote as codex_remote
    from ws import wire_events as wire
    frame, told, _reads, _info = await _codex_turn(monkeypatch, [_recording(size=True)])
    assert "sounds" not in frame
    assert told == [(wire.SUBTYPE_SOUND_AS_FILE, codex_remote.SOUND_TOO_LARGE)]


@pytest.mark.asyncio
async def test_a_session_taken_back_on_a_local_endpoint_reads_its_account_once(monkeypatch):
    """After a restart the start's account is the store's alone: the first
    send with a recording reads it, and the flag spares every later send
    that read."""
    session = _codex_session(monkeypatch, sign_in="local_endpoint")
    session.adapter.adopt_state(session.info, session.layer._cm)
    try:
        for _ in range(2):
            frame = await session.send(files=[_recording()])
            assert "sounds" not in frame and session.told == []
        assert session.reads == ["sess-1"] and session.info.engine_state.local_endpoint is True
        assert session.adapter.hears_recording(session.info, [_recording()]) is False
    finally:
        await session.adapter.close_state(session.info)


@pytest.mark.asyncio
async def test_a_claude_turn_never_carries_sounds_and_a_plain_frame_keeps_its_shape(monkeypatch):
    """A guard: it holds before the feature too."""
    from core.remote import satellite_connection as sc, upload_inflight
    layer, info = _layer_and_info()
    info.model = "gpt-6.3-astra"
    adapter = layer._adapter(info)

    async def begin_turn(_info, _settle):
        return None
    monkeypatch.setattr(adapter, "begin_turn", begin_turn)
    monkeypatch.setattr(upload_inflight, "wait_settled", AsyncMock(return_value=True))
    monkeypatch.setattr(sc, "get_connection_manager", lambda: SimpleNamespace(is_connected=lambda mid: True))
    sent: list = []

    async def send_command(_machine, frame, **_kw):
        if frame.get("type") == "send_message":
            sent.append(frame)
            await info.event_queue.put({"type": "result", "subtype": "success", "result": "ok"})
            await info.event_queue.put(None)
        return {"status": "ok"}
    layer._cm.send_command = AsyncMock(side_effect=send_command)
    async for _event in layer._send_turn("sess-1", "hi", files=[_recording()]):
        pass
    assert set(sent[0]) == {"type", "session_id", "message", "execution_path", "inject_time"}
    assert sent[0]["message"] == "hi"
    frame, *_ = await _codex_turn(monkeypatch, [])
    assert set(frame) == {"type", "session_id", "message", "execution_path", "inject_time"}


@pytest.mark.asyncio
async def test_a_codex_start_on_a_local_endpoint_is_known_to_its_send():
    from core.execution_layer import AgentConfig
    from core.layers.codex.remote import CodexRemoteState
    layer, _claude = _layer_and_info()
    for env, local in (({"_CODEX_ENDPOINT_URL": "http://box:11434/v1"}, True), ({}, False)):
        info = RemoteSessionInfo(session_id="sess-1", machine_id="m-1", agent_name="agent-1",
                                 execution_path="codex-cli", event_queue=asyncio.Queue(),
                                 model="gpt-6.3-astra")
        adapter = layer._adapter(info)
        adapter.init_session(info, AgentConfig(agent_name="agent-1", model="gpt-6.3-astra",
                                               extra_env=env), layer._cm)
        try:
            state = info.engine_state
            assert isinstance(state, CodexRemoteState) and state.local_endpoint is local
            assert adapter.hears_recording(info, [_recording()]) is not local
        finally:
            await adapter.close_state(info)


# ---------------------------------------------------------------------------
# One verdict for "this session may send sound now": the send and the hook
# ---------------------------------------------------------------------------

def _unreadable():
    import psycopg
    return psycopg.OperationalError("down")


@pytest.mark.asyncio
@pytest.mark.parametrize(("kw", "refusal", "read"), [
    ({"model": "gpt-6.2-sol"}, "model", False),
    ({"local_endpoint": True}, "endpoint", False),
    ({"sign_in": "local_endpoint"}, "endpoint", True),
    ({"sign_in": "api_key"}, "account", True),
    ({"sign_in": _unreadable()}, "account", True),
    ({}, "", True),
], ids=["another model", "a local endpoint", "a local endpoint the read learns",
        "an API key on GPT-6.3 Astra", "an account that cannot be read", "a ChatGPT sign-in"])
async def test_the_verdict_says_why_a_session_sends_no_sound(monkeypatch, kw, refusal, read):
    """The layer's door the listen hook asks names the reason; the model and
    the endpoint are known without reading the account."""
    session = _codex_session(monkeypatch, **kw)
    assert await session.layer.sound_refusal("sess-1") == refusal
    assert session.reads == (["sess-1"] if read else [])


@pytest.mark.asyncio
async def test_the_verdict_reads_the_account_at_each_ask(monkeypatch):
    """A change of account between two asks is seen at the second: the
    verdict never answers from the sign-in the last send read."""
    from storage.billing import subscription_store
    session = _codex_session(monkeypatch)
    assert await session.layer.sound_refusal("sess-1") == ""
    assert session.info.engine_state.chatgpt_sign_in is True
    monkeypatch.setattr(subscription_store, "get_subscription", lambda _sub: {"auth_type": "api_key"})
    assert await session.layer.sound_refusal("sess-1") == "account"
    assert session.reads == ["sess-1", "sess-1"]


@pytest.mark.asyncio
async def test_a_failed_read_of_the_account_leaves_the_saved_sign_in_as_it_was(monkeypatch):
    """A hook's ask whose read fails is a no and learns nothing: a message
    with a recording still waits for the next reply, whose send reads
    again."""
    import psycopg

    from storage.billing import subscription_store
    session = _codex_session(monkeypatch)
    assert await session.layer.sound_refusal("sess-1") == ""

    def down(_sub):
        raise psycopg.OperationalError("down")
    monkeypatch.setattr(subscription_store, "get_subscription", down)
    assert await session.layer.sound_refusal("sess-1") == "account"
    assert session.info.engine_state.chatgpt_sign_in is True
    assert session.adapter.hears_recording(session.info, [_recording()]) is True


@pytest.mark.asyncio
async def test_the_send_of_a_recording_asks_the_one_verdict(monkeypatch):
    """A refusal of the verdict keeps a person's recording a file, on a
    session whose model, endpoint and account would all let it go."""
    session = _codex_session(monkeypatch)
    asked: list = []

    async def refused(info):
        asked.append(info.session_id)
        return "account"
    monkeypatch.setattr(session.adapter, "sound_refusal", refused)
    frame = await session.send(files=[_recording()])
    assert "sounds" not in frame and asked == ["sess-1"] and session.told == []


@pytest.mark.asyncio
async def test_an_engine_that_takes_no_sound_and_a_session_nobody_holds_say_so():
    from core.execution_layer import SOUND_ENGINE, ExecutionLayer
    layer, _claude = _layer_and_info()
    assert await layer.sound_refusal("sess-1") == SOUND_ENGINE
    assert await layer.sound_refusal("nobody") == SOUND_ENGINE
    assert await ExecutionLayer.sound_refusal(layer, "sess-1") == SOUND_ENGINE


# ---------------------------------------------------------------------------
# The conversation's sound, by both roads (``core/session/sound_count``)
# ---------------------------------------------------------------------------

@pytest.fixture
def counted(monkeypatch):
    """A count of its own for each test, every session at zero."""
    from collections import OrderedDict

    from core.session import sound_count
    monkeypatch.setattr(sound_count, "_held", OrderedDict())
    return sound_count


@pytest.mark.asyncio
async def test_the_recordings_a_send_names_count_toward_the_conversations_sound(monkeypatch, counted):
    """Only what goes as sound counts: not a document, not a recording its
    limits keep a file, not a send on an account that sends none. A
    person's recording goes whatever the count holds."""
    session = _codex_session(monkeypatch)
    doc = {"path": f"{_UPLOADS}/notes.txt", "name": "notes.txt"}
    frame = await session.send(files=[_recording(seconds=30.0), doc, _recording("long.mp3", seconds=3600.0)])
    assert frame["sounds"] == [f"/{_UPLOADS}/note.mp3"] and counted.held("sess-1") == 30.0
    await session.send(files=[_recording("two.m4a", seconds=15.5)])
    assert counted.held("sess-1") == 45.5
    await session.send(files=[doc])
    assert counted.held("sess-1") == 45.5
    counted.add("sess-1", 900.0)
    frame = await session.send(files=[_recording("four.mp3")])
    assert frame["sounds"] == [f"/{_UPLOADS}/four.mp3"] and counted.held("sess-1") == 975.5
    keyed = _codex_session(monkeypatch, sign_in="api_key")
    await keyed.send(files=[_recording("three.mp3")])
    assert counted.held("sess-1") == 975.5


async def _forget_earlier_sound(monkeypatch, road: str) -> None:
    """One road by which the platform learns that the conversation of
    ``sess-1`` holds none of its earlier turns."""
    import core.layers.codex.remote as codex_remote
    from core.layers.codex.translator import CodexEventTranslator
    from core.session import start_context
    from storage import database as task_store
    if road == "the engine's compaction":
        CodexEventTranslator(session_id="sess-1")._on_item_completed({"type": "contextCompaction", "id": "c-1"})
    elif road == "a new thread at a revive":
        monkeypatch.setattr(task_store, "get_chat_by_session", lambda _sid: None)
        await codex_remote._reseed_after_revive("sess-1")
    elif road == "a compaction a terminal or a Claude turn reports":
        start_context.compacted("sess-1")
    else:
        start_context.reset("sess-1")


_IN_A_REPLY = ["the engine's compaction", "a new thread at a revive", "a compaction a terminal or a Claude turn reports"]


@pytest.mark.asyncio
@pytest.mark.parametrize("road", [*_IN_A_REPLY, "a new conversation or the dashboard's compaction"])
async def test_a_compaction_and_a_new_thread_clear_the_conversations_sound(monkeypatch, counted, road):
    """Where the platform already learns that the conversation holds none of
    its earlier turns, it holds none of their sound: an earlier send's
    recording and a tool's clip, under a reply whose own send named none."""
    counted.add("sess-1", 600.0)
    assert counted.charge("sess-1", 60.0) == 240.0
    counted.add("sess-1", 0.0)
    counted.add("sess-2", 60.0)
    await _forget_earlier_sound(monkeypatch, road)
    assert counted.held("sess-1") == 0.0 and counted.held("sess-2") == 60.0
    assert counted.charge("sess-1", 60.0) == 840.0


@pytest.mark.asyncio
@pytest.mark.parametrize("road", _IN_A_REPLY)
async def test_a_compaction_inside_a_reply_keeps_what_that_replys_send_named(monkeypatch, counted, road):
    """Sends of ten and four minutes and a tool's clip in the second's
    reply, which then compacts or opens a new thread: the conversation still
    holds the second recording alone. A new conversation keeps nothing."""
    session = _codex_session(monkeypatch)
    await session.send(files=[_recording("one.mp3", seconds=600.0)])
    await session.send(files=[_recording("two.mp3", seconds=240.0)])
    assert counted.charge("sess-1", 60.0) == 0.0
    await _forget_earlier_sound(monkeypatch, road)
    assert counted.held("sess-1") == 240.0 and counted.charge("sess-1", 60.0) == 600.0
    await _forget_earlier_sound(monkeypatch, "a new conversation or the dashboard's compaction")
    assert counted.held("sess-1") == 0.0


def test_a_length_that_is_no_finite_number_counts_nothing(counted):
    """No caller adds one; were one added, the count would stay a number
    and the limit would still hold."""
    counted.add("sess-1", 870.0)
    for seconds in (float("nan"), float("inf"), float("-inf"), -30.0, 0.0):
        counted.add("sess-1", seconds)
    assert counted.held("sess-1") == 870.0
    assert counted.charge("sess-1", 31.0) is None and counted.charge("sess-1", 30.0) == 0.0


def test_parallel_charges_never_pass_the_limit(counted):
    """Forty clips of a minute at once, from many threads: fifteen are
    granted, each left a different remainder, and the count is the limit.
    It proves the sums and the remainders under parallel callers, not the
    lock: a charge seldom yields its thread between its read and its write,
    so this row passes without the lock too. The lock's own row is next."""
    from concurrent.futures import ThreadPoolExecutor
    counted.add("sess-1", 0.5)
    with ThreadPoolExecutor(max_workers=16) as pool:
        lefts = list(pool.map(lambda _i: counted.charge("sess-1", 59.9), range(40)))
    granted = sorted(left for left in lefts if left is not None)
    assert len(granted) == 15 and counted.held("sess-1") == pytest.approx(0.5 + 15 * 59.9)
    assert granted == sorted(set(granted)) and granted[0] == 1.0
    assert counted.charge("sess-1", 1.5) is None and counted.held("sess-1") == pytest.approx(899.0)
    assert counted.charge("sess-1", 1.0) == 0.0 and counted.charge("sess-1", 0.001) is None


def test_the_lock_keeps_a_charge_whole_when_threads_interleave(counted, monkeypatch):
    """Each charge is held up between its read of the count and its write,
    so that threads interleave there: with the lock, fifteen clips of a
    minute are granted and the count is the limit; without it, threads read
    the same sum and pass the limit together (this row fails)."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    put = counted._put

    def slow_put(*args):
        time.sleep(0.002)
        put(*args)
    monkeypatch.setattr(counted, "_put", slow_put)
    with ThreadPoolExecutor(max_workers=16) as pool:
        lefts = list(pool.map(lambda _i: counted.charge("sess-1", 60.0), range(40)))
    assert sorted(left for left in lefts if left is not None) == [60.0 * n for n in range(15)]
    assert counted.held("sess-1") == 900.0


def test_the_count_keeps_4096_conversations_and_drops_the_one_touched_longest_ago(counted):
    """A conversation untouched while 4,096 others counted sound starts
    again at zero; one touched meanwhile keeps its count."""
    assert counted._CAP == 4096
    counted.add("first", 840.0)
    counted.add("kept", 60.0)
    for n in range(4094):
        counted.add(f"other-{n}", 1.0)
    assert counted.held("first") == 840.0 and counted.charge("kept", 1.0) == 839.0
    counted.add("one-more", 1.0)
    assert counted.held("first") == 0.0 and counted.held("kept") == 61.0
    assert len(counted._held) == 4096


# ---------------------------------------------------------------------------
# The listen hook on a Codex session (``api/hooks/listen.py``)
# ---------------------------------------------------------------------------

def _listening(monkeypatch, tmp_path, **kw) -> SimpleNamespace:
    """A Codex session the remote layer holds, the person's clip in its
    workspace and the binding checked: ``ask(seconds)`` is the hook's answer."""
    import config
    from api.hooks import listen
    from auth.path_policy import SecurityContext
    from core.session import session_manager, session_state
    agents = tmp_path / "agents"
    clip = agents / "agent-1" / "users" / "ana" / "workspace" / "clip.mp3"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"ID3 sound")
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents.resolve())
    session = _codex_session(monkeypatch, **kw)
    monkeypatch.setattr(session_manager, "_remote_layer", session.layer)
    monkeypatch.setitem(session_state._session_security, "sess-1", SecurityContext(
        role="editor", username="ana", agent="agent-1", is_admin_agent=False, session_scope="user"))
    monkeypatch.setattr(listen, "verify_session_match_async", AsyncMock())

    async def ask(seconds: float = 60.0, path: str = "agent-1/users/ana/workspace/clip.mp3") -> dict:
        return await listen.answer({"session_id": "sess-1", "path": path, "seconds": seconds}, "Bearer x")
    session.ask, session.listen = ask, listen
    return session


@pytest.mark.asyncio
async def test_the_hook_says_yes_with_the_seconds_left_and_the_engines_line(monkeypatch, tmp_path, counted):
    from core.layers.codex.capabilities import _CODEX_CAPABILITIES
    session = _listening(monkeypatch, tmp_path)
    assert await session.ask(60) == {
        "hear": True, "seconds_left": 840.0, "forward": _CODEX_CAPABILITIES.behaviour.tool_sound_forward}
    assert (await session.ask(12.5))["seconds_left"] == 827.5
    assert session.reads == ["sess-1", "sess-1"] and counted.held("sess-1") == 72.5


@pytest.mark.asyncio
@pytest.mark.parametrize(("kw", "sentence"), [
    ({"sign_in": "api_key"}, "ACCOUNT"),
    ({"local_endpoint": True}, "ENDPOINT"),
    ({"sign_in": "local_endpoint"}, "ENDPOINT"),
    ({"model": "gpt-6.2-sol"}, "MODEL"),
], ids=["an API key on GPT-6.3 Astra", "a local endpoint", "a local endpoint the read learns", "another model"])
async def test_the_hook_says_no_where_the_verdict_does(monkeypatch, tmp_path, counted, kw, sentence):
    """An API key on GPT-6.3 Astra is the one case only the hook stops:
    Codex itself would send the sound there."""
    session = _listening(monkeypatch, tmp_path, **kw)
    assert await session.ask() == {"hear": False, "sentence": getattr(session.listen, sentence)}
    assert counted.held("sess-1") == 0.0


@pytest.mark.asyncio
async def test_the_hook_counts_both_roads_until_a_compaction(monkeypatch, tmp_path, counted):
    """A person's ten-minute recording and five clips of a minute fill the
    conversation's 900 seconds; the next clip is a no until the engine's
    compaction, inside the reply to a message with no recording, empties the
    conversation of its sound."""
    from core.layers.codex.translator import CodexEventTranslator
    session = _listening(monkeypatch, tmp_path)
    frame = await session.send(files=[_recording(seconds=600.0)])
    assert frame["sounds"] == [f"/{_UPLOADS}/note.mp3"]
    lefts = [(await session.ask(60))["seconds_left"] for _ in range(5)]
    assert lefts == [240.0, 180.0, 120.0, 60.0, 0.0]
    assert await session.ask(0.5) == {"hear": False, "sentence": session.listen.FULL}
    assert counted.held("sess-1") == 900.0
    await session.send("and now?")
    CodexEventTranslator(session_id="sess-1")._on_item_completed({"type": "contextCompaction", "id": "c-1"})
    assert (await session.ask(60))["seconds_left"] == 840.0


@pytest.mark.asyncio
async def test_parallel_asks_of_one_script_never_pass_900_seconds(monkeypatch, tmp_path, counted):
    """Twenty clips of a minute asked at once, as one script's calls arrive:
    fifteen yeses, each with its own remainder, and five noes. It proves the
    charge comes after every await of an ask, as one step on the loop."""
    session = _listening(monkeypatch, tmp_path)
    answers = await asyncio.gather(*(session.ask(60) for _ in range(20)))
    yes = sorted(a["seconds_left"] for a in answers if a["hear"] is True)
    assert yes == [60.0 * n for n in range(15)]
    assert [a for a in answers if a["hear"] is not True] == [{"hear": False, "sentence": session.listen.FULL}] * 5
    assert counted.held("sess-1") == 900.0


@pytest.mark.asyncio
async def test_the_hook_says_no_for_a_place_after_the_verdict(monkeypatch, tmp_path, counted):
    session = _listening(monkeypatch, tmp_path)
    folder = tmp_path / "agents" / "agent-1" / "users" / "ana" / ".codex"
    folder.mkdir(parents=True)
    (folder / "rollout.wav").write_bytes(b"RIFF")
    assert await session.ask(path="agent-1/users/ana/.codex/rollout.wav") == {
        "hear": False, "sentence": session.listen.ENGINE_FOLDER}
    assert await session.ask(path="agent-1/users/bo/workspace/x.mp3") == {
        "hear": False, "sentence": session.listen.UNREAD}
    assert await session.ask(path="agent-1/users/ana/workspace") == {
        "hear": False, "sentence": session.listen.NO_FILE}
    assert counted.held("sess-1") == 0.0
