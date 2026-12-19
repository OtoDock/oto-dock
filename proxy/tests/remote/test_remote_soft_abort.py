"""Remote abort parity — graceful-first for both engines.

Local abort went graceful-first (control_request{interrupt}, process + MCPs
survive) while the remote path still hard-killed the satellite CLI subprocess
and set ``cli_dead`` — so the next prompt paid a full re-warm (the observed
>10s think delay on a Windows satellite). The remote layer now mirrors the
local seam: ``interrupt_turn`` frame for claude-code-cli with a live turn,
watchdog escalation to the hard abort otherwise.

Codex followed on 2026-07-09: the satellite's codex twin was ALWAYS soft
(``turn/interrupt``, warm daemon) but the proxy still returned False —
cancelling the producer and re-injecting cancelled context, a semantic gap
vs the local graceful codex abort. The proxy now returns True (same wire
frame, ``abort``), keeps the producer consuming the closing turn's tail,
and arms the same watchdog. The ``session_aborted`` ack drain is gated on
an ARMED hard abort so it can't steal the tail from the live producer
(covered in test_satellite_abort_ack_drain.py).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.layers.cli.remote import ClaudeRemoteState
from core.layers.cli.settle import SettleController
from core.layers.cli.translator import ClaudeCLIEventTranslator
from core.remote import remote_abort
from core.remote.remote_execution import RemoteExecutionLayer, RemoteSessionInfo


def _make_info(
    session_id: str = "sess-1",
    machine_id: str = "m-1",
    execution_path: str = "claude-code-cli",
    turn_active: bool = True,
) -> RemoteSessionInfo:
    translator = ClaudeCLIEventTranslator(session_id)
    info = RemoteSessionInfo(
        session_id=session_id,
        machine_id=machine_id,
        agent_name="agent-1",
        execution_path=execution_path,
        event_queue=asyncio.Queue(),
    )
    info.cli_translator = translator
    info.cli_settle = SettleController(session_id, 0, translator)
    info.turn_active = turn_active
    info.current_send_command_id = "cmd-1"
    return info


def _make_layer() -> RemoteExecutionLayer:
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    layer._cm = MagicMock()
    layer._cm.send_fire_and_forget = AsyncMock()
    layer._cm.drop_grace_session = MagicMock()
    layer._cm.arm_abort_acked = MagicMock()
    layer._sessions = {}
    return layer


def _sent_frame_types(layer) -> list[str]:
    return [
        c.args[1].get("type")
        for c in layer._cm.send_fire_and_forget.call_args_list
    ]


@pytest.mark.asyncio
async def test_soft_abort_graceful_for_cli():
    layer = _make_layer()
    info = _make_info()
    layer._sessions[info.session_id] = info

    result = await layer.abort(info.session_id)

    assert result is True
    assert _sent_frame_types(layer) == ["interrupt_turn"]
    assert info.cli_dead is False           # process survives — no re-warm
    layer._cm.arm_abort_acked.assert_not_called()
    layer._cm.drop_grace_session.assert_not_called()
    # Let the armed watchdog observe the closed turn and stand down.
    info.turn_active = False
    await asyncio.sleep(0.3)


@pytest.mark.asyncio
async def test_codex_abort_graceful():
    """Codex mirrors the local graceful abort: same ``abort`` wire frame
    (the deployed satellites' interrupt_turn handler is CLI-only), but the
    proxy returns True — producer stays alive for the terminal turn event,
    no cancelled-context injection, and no ack-drain armed."""
    layer = _make_layer()
    info = _make_info(execution_path="codex-cli")
    layer._sessions[info.session_id] = info

    result = await layer.abort(info.session_id)

    assert result is True
    assert _sent_frame_types(layer) == ["abort"]
    assert info.cli_dead is False           # daemon stays warm
    # No armed ack → the satellite's unconditional session_aborted ack must
    # NOT drain the queue out from under the live producer.
    layer._cm.arm_abort_acked.assert_not_called()
    layer._cm.drop_grace_session.assert_not_called()
    # Let the armed watchdog observe the closed turn and stand down.
    info.turn_active = False
    await asyncio.sleep(0.3)


@pytest.mark.asyncio
async def test_a_codex_hard_abort_keeps_the_daemon():
    layer = _make_layer()
    info = _make_info(execution_path="codex-cli", turn_active=False)
    layer._sessions[info.session_id] = info

    result = await layer.abort(info.session_id)

    assert result is False
    assert _sent_frame_types(layer) == ["abort"]
    # The codex daemon soft-interrupts its turn and stays alive even on the
    # hard path — only claude-code-cli flags the process dead.
    assert info.cli_dead is False
    layer._cm.arm_abort_acked.assert_called_once()


@pytest.mark.asyncio
async def test_soft_abort_requires_live_turn():
    layer = _make_layer()
    info = _make_info(turn_active=False)
    layer._sessions[info.session_id] = info

    result = await layer.abort(info.session_id)

    assert result is False
    assert _sent_frame_types(layer) == ["abort"]
    assert info.cli_dead is True


def _claude_turn_state(info: RemoteSessionInfo, *, settle_after_result: int) -> ClaudeRemoteState:
    translator = ClaudeCLIEventTranslator(info.session_id)
    state = ClaudeRemoteState(
        translator=translator,
        settle=SettleController(info.session_id, settle_after_result, translator),
    )
    info.engine_state = state
    return state


@pytest.mark.asyncio
async def test_a_stop_during_settle_takes_the_hard_path_at_once():
    """The task turn's result was read and the stream only waits for
    background work: the soft frame would find nothing to interrupt (the
    2026-10-13 finding: a 30 s detour, then the watchdog's kill flushed the
    commands as done and the producer nudged a dead CLI). The abort kills
    at once, so the caller cancels the producer."""
    layer = _make_layer()
    info = _make_info()
    layer._sessions[info.session_id] = info
    state = _claude_turn_state(info, settle_after_result=30)
    state.result_seen = True
    state.settle.enter_settle()

    result = await layer.abort(info.session_id)

    assert result is False
    assert _sent_frame_types(layer) == ["abort"]
    assert info.proxy_killed is True and info.cli_dead is True
    layer._cm.arm_abort_acked.assert_called_once()


@pytest.mark.asyncio
async def test_a_result_read_but_not_settling_keeps_the_graceful_path():
    """An interactive turn keeps the stream open for the stop_turn drain
    after its result (and a steer's turn may follow it): that is not a
    settle, so a Stop there stays graceful."""
    layer = _make_layer()
    info = _make_info()
    layer._sessions[info.session_id] = info
    state = _claude_turn_state(info, settle_after_result=0)
    state.result_seen = True

    result = await layer.abort(info.session_id)

    assert result is True
    assert _sent_frame_types(layer) == ["interrupt_turn"]
    assert info.proxy_killed is False and info.cli_dead is False
    assert state.translator.interrupted is True
    info.turn_active = False
    await asyncio.sleep(0.3)


@pytest.mark.asyncio
async def test_watchdog_escalates_when_turn_never_closes(monkeypatch):
    monkeypatch.setattr(remote_abort, "_REMOTE_INTERRUPT_WATCHDOG_S", 0.3)
    layer = _make_layer()
    info = _make_info()
    layer._sessions[info.session_id] = info

    flags: list = []
    fake_db = MagicMock()
    fake_db.get_chat_by_session = MagicMock(
        return_value={"id": "chat-1", "last_turn_aborted": True},
    )
    fake_db.update_chat = MagicMock(
        side_effect=lambda cid, **kw: flags.append(kw),
    )
    monkeypatch.setattr("storage.database.get_chat_by_session",
                        fake_db.get_chat_by_session)
    monkeypatch.setattr("storage.database.update_chat", fake_db.update_chat)

    assert await layer.abort(info.session_id) is True
    # Turn never closes → the watchdog fires the hard abort.
    await asyncio.sleep(1.0)
    assert _sent_frame_types(layer) == ["interrupt_turn", "abort"]
    assert info.cli_dead is True
    # The ws site stamped graceful=True optimistically — flipped back.
    assert flags == [{"last_abort_graceful": False}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("files_synced", "escalates"), [(False, True), (True, False)])
async def test_the_watchdog_waits_by_where_the_session_runs(monkeypatch, files_synced, escalates):
    """A compute machine beside the platform takes the platform's own short
    bound; a machine with its own copy of the files keeps the network's."""
    monkeypatch.setattr(remote_abort, "_BESIDE_INTERRUPT_WATCHDOG_S", 0.3)
    monkeypatch.setattr(remote_abort, "_REMOTE_INTERRUPT_WATCHDOG_S", 30.0)
    monkeypatch.setattr("storage.database.get_chat_by_session", MagicMock(return_value=None))
    layer = _make_layer()
    info = _make_info()
    info.compute, info.files_synced = True, files_synced
    layer._sessions[info.session_id] = info
    assert await layer.abort(info.session_id) is True
    await asyncio.sleep(1.0)
    assert (_sent_frame_types(layer) == ["interrupt_turn", "abort"]) is escalates
    info.turn_active = False  # let a waiting watchdog stand down


@pytest.mark.asyncio
async def test_codex_watchdog_escalates_when_turn_never_closes(monkeypatch):
    """Codex escalation: a second ``abort`` frame rides the hard path (arm +
    grace-drop + ack drain), the daemon still isn't flagged dead, and the
    optimistic graceful flag is flipped back so the next turn re-injects the
    cancelled context."""
    monkeypatch.setattr(remote_abort, "_REMOTE_INTERRUPT_WATCHDOG_S", 0.3)
    layer = _make_layer()
    info = _make_info(execution_path="codex-cli")
    layer._sessions[info.session_id] = info

    flags: list = []
    fake_db = MagicMock()
    fake_db.get_chat_by_session = MagicMock(
        return_value={"id": "chat-1", "last_turn_aborted": True},
    )
    fake_db.update_chat = MagicMock(
        side_effect=lambda cid, **kw: flags.append(kw),
    )
    monkeypatch.setattr("storage.database.get_chat_by_session",
                        fake_db.get_chat_by_session)
    monkeypatch.setattr("storage.database.update_chat", fake_db.update_chat)

    assert await layer.abort(info.session_id) is True
    await asyncio.sleep(1.0)
    assert _sent_frame_types(layer) == ["abort", "abort"]
    assert info.cli_dead is False
    layer._cm.arm_abort_acked.assert_called_once()
    assert flags == [{"last_abort_graceful": False}]


@pytest.mark.asyncio
async def test_watchdog_stands_down_when_turn_closes(monkeypatch):
    monkeypatch.setattr(remote_abort, "_REMOTE_INTERRUPT_WATCHDOG_S", 0.3)
    layer = _make_layer()
    info = _make_info()
    layer._sessions[info.session_id] = info

    assert await layer.abort(info.session_id) is True
    info.turn_active = False  # the CLI closed the turn gracefully
    await asyncio.sleep(0.6)
    assert _sent_frame_types(layer) == ["interrupt_turn"]
    assert info.cli_dead is False


@pytest.mark.asyncio
async def test_watchdog_pins_to_the_interrupted_turn(monkeypatch):
    """A successor turn (new command id) must never be killed by a stale
    watchdog even if it is active at the deadline."""
    monkeypatch.setattr(remote_abort, "_REMOTE_INTERRUPT_WATCHDOG_S", 0.3)
    layer = _make_layer()
    info = _make_info()
    layer._sessions[info.session_id] = info

    assert await layer.abort(info.session_id) is True
    info.current_send_command_id = "cmd-2"  # next turn started
    await asyncio.sleep(0.6)
    assert _sent_frame_types(layer) == ["interrupt_turn"]
    assert info.cli_dead is False


# ---------------------------------------------------------------------------
# interrupt_for_queued — stop-and-send: the graceful arm ONLY, send-then-
# resolve, no watchdog, no hard fallback.
# ---------------------------------------------------------------------------

def _released(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(
        remote_abort, "resolve_session_permissions",
        lambda sid, approved: calls.append((sid, approved)),
    )
    return calls


@pytest.mark.asyncio
async def test_interrupt_for_queued_fires_graceful_only(monkeypatch):
    layer = _make_layer()
    layer._cm.is_connected = MagicMock(return_value=True)
    info = _make_info()
    layer._sessions[info.session_id] = info
    released = _released(monkeypatch)

    assert await layer.interrupt_for_queued(info.session_id) is True
    assert _sent_frame_types(layer) == ["interrupt_turn"]
    # Send-THEN-resolve: permissions denied only after a successful send.
    assert released == [(info.session_id, False)]
    # No hard-abort machinery touched, process bookkeeping untouched.
    assert info.cli_dead is False
    layer._cm.arm_abort_acked.assert_not_called()
    layer._cm.drop_grace_session.assert_not_called()


@pytest.mark.asyncio
async def test_interrupt_for_queued_marks_the_turns_translator(monkeypatch):
    # The turn the interrupt closes may end in the CLI's "[ede_diagnostic]"
    # error result: the translator reads it as the interrupt landing.
    layer = _make_layer()
    layer._cm.is_connected = MagicMock(return_value=True)
    info = _make_info()
    layer._sessions[info.session_id] = info
    _released(monkeypatch)
    await layer._adapter(info).begin_turn(info, 0)
    assert info.engine_state.translator.interrupted is False
    assert await layer.interrupt_for_queued(info.session_id) is True
    assert info.engine_state.translator.interrupted is True


async def _result_after_the_interrupt(layer, info, result: dict):
    """The next turn's result through the adapter's stream."""
    await layer._adapter(info).begin_turn(info, 0)
    info.event_queue.put_nowait(result)
    info.event_queue.put_nowait({"type": "_turn_ended", "command_id": info.current_send_command_id})
    return [e async for e in layer._adapter(info).stream_turn(info, layer._cm)]


@pytest.mark.asyncio
async def test_an_interrupt_arms_the_thinking_watch_and_its_error_result_is_repaired(monkeypatch):
    """The CLI keeps an unsigned thinking block after an interrupt in
    mid-thinking and every later turn fails on its signature: the watch the
    interrupt arms reads that error on the machine as on the platform, ends
    the process (the next send resumes it) and arms the cut-turn line."""
    from core.layers.cli import remote as cli_remote
    layer = _make_layer()
    layer._cm.is_connected = MagicMock(return_value=True)
    info = _make_info()
    layer._sessions[info.session_id] = info
    _released(monkeypatch)
    await layer._adapter(info).begin_turn(info, 0)
    assert info.post_interrupt_watch is False
    assert await layer.interrupt_for_queued(info.session_id) is True
    assert info.post_interrupt_watch is True
    from core.session import session_manager
    hard = AsyncMock(return_value=False)
    monkeypatch.setattr(layer, "_hard_abort", hard)
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    armed: list = []

    async def _arm(session_id):
        armed.append(session_id)
    monkeypatch.setattr(cli_remote, "_arm_cancelled_context", _arm)
    # A clean result stands the watch down.
    await _result_after_the_interrupt(layer, info, {"type": "result", "subtype": "success", "result": "fine"})
    assert info.post_interrupt_watch is False and hard.await_count == 0
    # Armed again, the signature error is the wedge.
    layer._adapter(info).note_interrupt(info)
    await _result_after_the_interrupt(layer, info, {
        "type": "result", "subtype": "error", "is_error": True,
        "result": "API Error: 400 messages.1.content.0: thinking block has an invalid signature"})
    await asyncio.sleep(0.05)
    assert info.post_interrupt_watch is False
    hard.assert_awaited_once_with(info.session_id)
    assert armed == [info.session_id]
    # Another error is not the wedge.
    layer._adapter(info).note_interrupt(info)
    await _result_after_the_interrupt(layer, info, {
        "type": "result", "subtype": "error", "is_error": True, "result": "rate limit"})
    await asyncio.sleep(0.05)
    assert info.post_interrupt_watch is True and hard.await_count == 1


@pytest.mark.asyncio
async def test_interrupt_for_queued_gates_return_false(monkeypatch):
    released_total: list = []
    monkeypatch.setattr(
        remote_abort, "resolve_session_permissions",
        lambda sid, approved: released_total.append(sid),
    )

    # No live turn.
    layer = _make_layer()
    layer._cm.is_connected = MagicMock(return_value=True)
    info = _make_info(turn_active=False)
    layer._sessions[info.session_id] = info
    assert await layer.interrupt_for_queued(info.session_id) is False

    # Codex sessions take steer, never this path.
    layer2 = _make_layer()
    layer2._cm.is_connected = MagicMock(return_value=True)
    info2 = _make_info(session_id="sess-2", execution_path="codex-cli")
    layer2._sessions[info2.session_id] = info2
    assert await layer2.interrupt_for_queued(info2.session_id) is False

    # Disconnected machine — send_fire_and_forget would silently no-op, so
    # the gate must refuse rather than claim an interrupt landed.
    layer4 = _make_layer()
    layer4._cm.is_connected = MagicMock(return_value=False)
    info4 = _make_info(session_id="sess-4")
    layer4._sessions[info4.session_id] = info4
    assert await layer4.interrupt_for_queued(info4.session_id) is False

    # Unknown session.
    assert await layer4.interrupt_for_queued("no-such") is False

    for lyr in (layer, layer2, layer4):
        assert _sent_frame_types(lyr) == []
    # No blind denials on any refused path.
    assert released_total == []


@pytest.mark.asyncio
async def test_interrupt_for_queued_send_failure_never_denies_blind(monkeypatch):
    layer = _make_layer()
    layer._cm.is_connected = MagicMock(return_value=True)
    layer._cm.send_fire_and_forget = AsyncMock(side_effect=RuntimeError("ws died"))
    info = _make_info()
    layer._sessions[info.session_id] = info
    released = _released(monkeypatch)

    assert await layer.interrupt_for_queued(info.session_id) is False
    # A failed send must NOT un-park the turn by denying its permission.
    assert released == []


# -- a close with a card open ------------------------------------------------

def _closing_layer(monkeypatch, order: list):
    from core.session import session_state
    layer = _make_layer()
    layer._cm.is_connected = MagicMock(return_value=True)
    layer._cm.send_fire_and_forget = AsyncMock(
        side_effect=lambda _m, frame: order.append(frame["type"]))
    layer._cm.send_command = AsyncMock(side_effect=lambda _m, frame, **_k: order.append(frame["type"]))
    layer._cm.debit_reported_session = MagicMock()
    layer._cm.remove_session_queue = MagicMock()
    monkeypatch.setattr(session_state, "security_index_written", AsyncMock())
    real = remote_abort.resolve_session_permissions

    def _deny(sid, approved=False):
        order.append("deny")
        return real(sid, approved=approved)
    monkeypatch.setattr(remote_abort, "resolve_session_permissions", _deny)
    return layer


@pytest.mark.asyncio
@pytest.mark.parametrize(("path", "want"), [
    ("claude-code-cli", ["interrupt_turn", "deny", "close_session"]),
    ("codex-cli", ["deny", "close_session"]),
])
async def test_a_close_with_a_card_open_denies_it_and_interrupts_first(monkeypatch, path, want):
    """The platform's own sessions denied the open request and interrupted
    before closing: a close no longer waits for the satellite's 10 s."""
    from core.session import session_state
    order: list = []
    layer = _closing_layer(monkeypatch, order)
    info = _make_info(execution_path=path, turn_active=False)
    layer._sessions[info.session_id] = info
    wait = session_state.open_permission_wait("rid-close-card", info.session_id)
    await layer.close_session(info.session_id)
    assert order[:len(want)] == want
    assert wait.is_set()


@pytest.mark.asyncio
async def test_a_close_while_the_platform_stops_keeps_the_card(monkeypatch):
    from core import drain
    from core.session import session_state
    order: list = []
    layer = _closing_layer(monkeypatch, order)
    monkeypatch.setattr(drain, "stopping", lambda: True)
    info = _make_info(turn_active=False)
    layer._sessions[info.session_id] = info
    session_state.open_permission_wait("rid-close-stop", info.session_id)
    await layer.close_session(info.session_id)
    assert "interrupt_turn" not in order
    assert "deny" not in order[:order.index("close_session")]


@pytest.mark.asyncio
async def test_a_close_drops_a_keys_mark_on_the_session(monkeypatch):
    """A new life of the id is nobody's key turn: the mark goes at the close."""
    from core.session import key_rows
    layer = _closing_layer(monkeypatch, [])
    info = _make_info(turn_active=False)
    layer._sessions[info.session_id] = info
    key_rows.mark_session(info.session_id)
    await layer.close_session(info.session_id)
    assert not key_rows.drives("", info.session_id)


@pytest.mark.asyncio
async def test_a_new_life_of_an_id_drops_an_old_mark(monkeypatch):
    """A dead session's record goes with no close (``prepare_resume``) and
    the next start reuses its id: that start drops a key's old mark, so the
    new life is nobody's key turn. A re-warm of a session the layer still
    holds is the same life and keeps it."""
    from core.remote import remote_execution, remote_session_start
    from core.session import key_rows

    async def _impl(self, session_id, config, registered):
        return None
    monkeypatch.setattr(remote_session_start.RemoteSessionStartMixin, "_start_session_impl", _impl)
    layer = remote_execution.RemoteExecutionLayer(MagicMock())
    key_rows.mark_session("s-new-life")
    key_rows.mark_session("s-held")
    try:
        await layer.start_session("s-new-life", MagicMock())
        assert not key_rows.marked("s-new-life")
        monkeypatch.setattr(remote_session_start, "session_is_held", lambda sid: True)
        await layer.start_session("s-held", MagicMock())
        assert key_rows.marked("s-held")
    finally:
        key_rows.forget_session("s-new-life")
        key_rows.forget_session("s-held")
