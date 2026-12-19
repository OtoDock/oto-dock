"""Tests for ``core/remote/upload_inflight`` — the background upload-push
registry and the bounded turn-start barrier (dashboard upload latency fix).

``/v1/upload`` returns as soon as the platform write lands and backgrounds the
satellite push; ``RemoteExecutionLayer.send_message`` barriers on the agent's
in-flight pushes before dispatching the prompt. These tests pin the registry
semantics (per-agent scoping, snapshot-at-call-time, bounded cap) and the
send_message ordering guarantee.
"""

from __future__ import annotations

import asyncio

import pytest

from core.remote import upload_inflight
from tests._session_state import set_state


@pytest.fixture(autouse=True)
def reset_registry():
    upload_inflight._inflight.clear()
    upload_inflight._bound_for.clear()
    yield
    upload_inflight._inflight.clear()
    upload_inflight._bound_for.clear()


# ---------------------------------------------------------------------------
# Registry semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wait_settled_returns_immediately_with_nothing_in_flight():
    """The common case — no uploads in flight — must not wait at all.
    This is also the LOCAL-session guarantee: local sessions never track
    pushes, so a barrier for their agent is always an instant no-op."""
    assert await upload_inflight.wait_settled("agent-x") is True
    assert upload_inflight.pending_count("agent-x") == 0


@pytest.mark.asyncio
async def test_barrier_waits_until_push_lands():
    gate = asyncio.Event()
    landed = asyncio.Event()

    async def push():
        await gate.wait()
        landed.set()

    upload_inflight.track("agent-x", push())
    assert upload_inflight.pending_count("agent-x") == 1

    async def release():
        await asyncio.sleep(0.05)
        gate.set()

    releaser = asyncio.create_task(release())
    ok = await upload_inflight.wait_settled("agent-x", timeout=5.0)
    await releaser
    assert ok is True
    # The barrier only returned after the push actually completed.
    assert landed.is_set()
    # Registry self-cleans (done callback discards + drops the empty key).
    await asyncio.sleep(0)
    assert upload_inflight.pending_count("agent-x") == 0
    assert "agent-x" not in upload_inflight._inflight


@pytest.mark.asyncio
async def test_barrier_cap_proceeds_while_push_continues():
    """A wedged push must not hang the turn: the barrier gives up at the cap
    and returns False, while the push task itself keeps running."""
    gate = asyncio.Event()

    async def stuck_push():
        await gate.wait()

    task = upload_inflight.track("agent-x", stuck_push())
    ok = await upload_inflight.wait_settled("agent-x", timeout=0.1)
    assert ok is False
    assert not task.done()  # push continues in the background
    gate.set()
    await task


@pytest.mark.asyncio
async def test_barrier_is_scoped_per_agent():
    """A turn for agent A never waits on agent B's uploads."""
    gate = asyncio.Event()

    async def stuck_push():
        await gate.wait()

    task = upload_inflight.track("agent-other", stuck_push())
    ok = await upload_inflight.wait_settled("agent-x", timeout=5.0)
    assert ok is True  # returned instantly despite agent-other's stuck push
    gate.set()
    await task


@pytest.mark.asyncio
async def test_barrier_snapshots_at_call_time():
    """A push tracked AFTER the barrier starts waiting is not awaited — a
    steady stream of uploads can't extend a turn's wait unboundedly."""
    first_gate = asyncio.Event()
    second_gate = asyncio.Event()
    second_task: list[asyncio.Task] = []

    async def first():
        await first_gate.wait()

    async def second():
        await second_gate.wait()

    upload_inflight.track("agent-x", first())

    async def track_second_then_finish_first():
        await asyncio.sleep(0.05)
        second_task.append(upload_inflight.track("agent-x", second()))
        first_gate.set()

    helper = asyncio.create_task(track_second_then_finish_first())
    ok = await upload_inflight.wait_settled("agent-x", timeout=5.0)
    await helper
    assert ok is True  # settled once FIRST landed, despite SECOND in flight
    assert upload_inflight.pending_count("agent-x") == 1
    second_gate.set()
    await second_task[0]


# ---------------------------------------------------------------------------
# send_message barrier — prompt dispatch waits for the push
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_message_dispatches_only_after_push_lands(monkeypatch):
    """The end-to-end ordering guarantee: with an upload push in flight for
    the session's agent, ``RemoteExecutionLayer.send_message`` must not send
    the prompt to the satellite until the push has completed."""
    from unittest.mock import AsyncMock, MagicMock

    from core.remote import remote_execution as re_mod

    order: list[str] = []
    push_gate = asyncio.Event()

    cm = MagicMock()
    cm.wait_abort_acked = AsyncMock(return_value=True)

    async def record_send(machine_id, payload, command_id=None):
        order.append("send_command")

    cm.send_command = AsyncMock(side_effect=record_send)

    layer = re_mod.RemoteExecutionLayer(cm)
    info = re_mod.RemoteSessionInfo(
        session_id="sess-1",
        machine_id="m-1",
        agent_name="agent-x",
        execution_path="claude-code-cli",
        event_queue=asyncio.Queue(),
    )
    layer._sessions["sess-1"] = info

    async def empty_stream(info, cm):
        return
        yield  # pragma: no cover — makes this an async generator

    # The turn streams through the session's ENGINE adapter (a singleton per
    # layer) — script that instance's stream for this test.
    from core.session.session_manager import get_layer_by_path
    monkeypatch.setattr(
        get_layer_by_path("claude-code-cli").remote_adapter(), "stream_turn", empty_stream,
    )

    async def push():
        await push_gate.wait()
        order.append("push_landed")

    upload_inflight.track("agent-x", push())

    async def release():
        await asyncio.sleep(0.05)
        push_gate.set()

    releaser = asyncio.create_task(release())
    events = [e async for e in layer.send_message("sess-1", "read the file")]
    await releaser

    assert order == ["push_landed", "send_command"]
    assert events == []  # empty stream — no error events


@pytest.mark.asyncio
async def test_a_push_bound_for_other_machines_does_not_hold_a_turn():
    """A Collabora save's fan-out names the machines it marked (the set grows
    while later saves fold into it): a turn on another machine of the agent
    does not wait for it, one on a named machine does, and a push with no
    set (an upload) holds every machine as before."""
    gate = asyncio.Event()

    async def push():
        await gate.wait()

    bound = {"m-stalled"}
    upload_inflight.track("agent-x", push(), machines=bound)
    assert await upload_inflight.wait_settled("agent-x", machine_id="m-healthy", timeout=0.05) is True
    assert await upload_inflight.wait_settled("agent-x", machine_id="m-stalled", timeout=0.05) is False
    bound.add("m-healthy")
    assert await upload_inflight.wait_settled("agent-x", machine_id="m-healthy", timeout=0.05) is False
    upload_inflight.track("agent-y", push())
    assert await upload_inflight.wait_settled("agent-y", machine_id="m-any", timeout=0.05) is False
    gate.set()
    assert await upload_inflight.wait_settled("agent-x", machine_id="m-stalled", timeout=1) is True
    assert await upload_inflight.wait_settled("agent-y", timeout=1) is True
    await asyncio.sleep(0)
    assert not upload_inflight._bound_for


# ---------------------------------------------------------------------------
# What a person reads when a bound is reached
# ---------------------------------------------------------------------------


async def _goes_on(monkeypatch, *, connected=("m-1",), machine=None):
    """``turn_goes_on_without_files`` over a fake manager and machine row."""
    from types import SimpleNamespace

    from core.remote import satellite_connection as sc
    from storage import remote_store
    monkeypatch.setattr(sc, "get_connection_manager",
                        lambda: SimpleNamespace(is_connected=lambda mid: mid in connected))
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda mid: machine)


@pytest.mark.asyncio
@pytest.mark.parametrize(("machine", "place"), [({"name": "Theodora laptop"}, "Theodora laptop"),
                                                (None, "its machine")],
                         ids=["named", "no name known"])
async def test_a_turn_that_goes_on_without_its_files_tells_the_agent_and_the_chat(temp_db, monkeypatch, machine, place):
    """One line each: a row a reload shows, sent to the chat's open tabs, and at
    the head of what the agent reads. The line names the machine where it can."""
    import json

    from storage import database as task_store
    from ws import wire_events as wire
    chat_id = "chat-late"
    task_store.create_chat(chat_id, "user-admin", "test-agent", "default")
    task_store.update_chat(chat_id, session_id="s-late")
    frames: list = []
    set_state(monkeypatch, "broadcast_chat_frame", lambda cid, frame: frames.append((cid, frame)))
    await _goes_on(monkeypatch, machine=machine)
    text = await upload_inflight.turn_goes_on_without_files("s-late", "m-1", "test-agent", "the message")
    assert text == f"{upload_inflight.FILES_LATE_PROMPT}\n\nthe message"
    rows = task_store.get_chat_messages(chat_id)
    block = json.loads(rows[-1]["event_data"])
    assert block["subtype"] == wire.SUBTYPE_FILES_LATE
    assert block["message"] == (f"The agent started before all the files reached {place}. "
                                "They are still on their way, so it may not see them yet.")
    assert frames == [(chat_id, {**block, "chat_id": chat_id})]


@pytest.mark.asyncio
async def test_the_same_writer_tells_the_chat_a_recording_went_as_a_file(temp_db, monkeypatch):
    """The one writer of a message's file notices takes the sound notice too:
    its sentence as given (no machine named), a row and the same block live."""
    import json

    from core.layers.codex.remote import SOUND_TOO_LONG
    from storage import database as task_store, remote_store
    from ws import wire_events as wire
    task_store.create_chat("chat-sound", "user-admin", "test-agent", "default")
    task_store.update_chat("chat-sound", session_id="s-sound")
    frames: list = []
    set_state(monkeypatch, "broadcast_chat_frame", lambda cid, frame: frames.append((cid, frame)))
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda mid: (_ for _ in ()).throw(AssertionError("no machine is read")))
    await upload_inflight.tell_chat("s-sound", wire.SUBTYPE_SOUND_AS_FILE, SOUND_TOO_LONG)
    block = json.loads(task_store.get_chat_messages("chat-sound")[-1]["event_data"])
    assert block == {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_SOUND_AS_FILE,
                     "message": SOUND_TOO_LONG}
    assert frames == [("chat-sound", {**block, "chat_id": "chat-sound"})]
    assert wire.SUBTYPE_SOUND_AS_FILE in wire.SYSTEM_SUBTYPES


def test_the_agents_line_holds_for_a_missing_file_and_an_older_copy():
    line = upload_inflight.FILES_LATE_PROMPT
    assert "missing" in line and "older copy" in line and "Check it" in line


@pytest.mark.asyncio
async def test_a_machine_that_has_gone_gets_no_line(temp_db, monkeypatch):
    """No turn starts there, and the chat says that itself."""
    from core.remote import machine_push_lane
    from storage import database as task_store
    task_store.create_chat("chat-gone", "user-admin", "test-agent", "default")
    task_store.update_chat("chat-gone", session_id="s-gone")
    released: list = []
    monkeypatch.setattr(machine_push_lane, "release_turns", lambda *a: released.append(a))
    await _goes_on(monkeypatch, connected=())
    assert await upload_inflight.turn_goes_on_without_files("s-gone", "m-gone", "test-agent", "m") == "m"
    assert task_store.get_chat_messages("chat-gone") == [] and released == []


@pytest.mark.asyncio
async def test_a_session_with_no_chat_of_its_own_still_tells_the_agent(temp_db, monkeypatch):
    """A meeting participant: the prompt's line with no row anywhere."""
    from core.remote import machine_push_lane
    released: list = []
    monkeypatch.setattr(machine_push_lane, "release_turns", lambda *a: released.append(a))
    await _goes_on(monkeypatch)
    text = await upload_inflight.turn_goes_on_without_files("s-meeting", "m-1", "test-agent", "your turn")
    assert text == f"{upload_inflight.FILES_LATE_PROMPT}\n\nyour turn"
    assert released == [("m-1", "test-agent")]
