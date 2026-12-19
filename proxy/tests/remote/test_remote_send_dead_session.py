"""Regression: a satellite that no longer has the session must route the
send into the dashboard's auto-resume path, not brick the chat.

Bug: a transient satellite WS drop/reconnect killed and dropped in-flight
sessions, but the proxy kept a stale, connected-looking ``RemoteSessionInfo``
— so ``is_session_process_dead`` read False and let the next user message
through to ``send_message``. The satellite answered the send with an ACK
error ``"Session not found"`` (session gone from its registry), which the
proxy surfaced verbatim as
``"Satellite command error: Session not found"`` WITHOUT setting
``info.cli_dead``. Every resend repeated it: the chat was permanently bricked
with no auto-resume.

The dead-subprocess sibling error ``"CLI process not running"`` was already
mapped to ``cli_dead`` (→ auto-resume from the on-disk transcript). The fix
maps the missing-session error the same way; these tests pin both, plus a
guard that an UNRELATED send error (e.g. a command timeout) does NOT falsely
flag the session dead — that would rotate a recoverable session to a fresh
spawn on a mere network hiccup.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.events.common_events import DONE, ERROR
from core.remote import remote_execution as re_mod


def _layer_with_live_session(send_error: Exception | None,
                             execution_path: str = "claude-code-cli"):
    """A RemoteExecutionLayer whose one CLI session's satellite send raises
    ``send_error`` (or succeeds when None). Mirrors the harness in
    test_upload_inflight.test_send_message_dispatches_only_after_push_lands.
    """
    cm = MagicMock()
    cm.wait_abort_acked = AsyncMock(return_value=True)
    if send_error is not None:
        cm.send_command = AsyncMock(side_effect=send_error)
    else:
        cm.send_command = AsyncMock()

    layer = re_mod.RemoteExecutionLayer(cm)
    info = re_mod.RemoteSessionInfo(
        session_id="sess-1",
        machine_id="m-1",
        agent_name="agent-x",
        execution_path=execution_path,
        event_queue=asyncio.Queue(),
    )
    layer._sessions["sess-1"] = info
    return layer, info


async def _drive(layer):
    return [e async for e in layer.send_message("sess-1", "did you finish?")]


@pytest.mark.asyncio
async def test_session_not_found_flags_cli_dead_for_autoresume():
    """The fix: the satellite's 'Session not found' ACK error sets cli_dead,
    so the next turn's is_session_process_dead reports dead → auto-resume."""
    layer, info = _layer_with_live_session(
        RuntimeError("Satellite command error: Session not found")
    )

    events = await _drive(layer)

    assert info.cli_dead is True
    types = [e.type for e in events]
    assert types == [ERROR, DONE]
    from core.events import turn_ending
    ending = turn_ending.from_dict(events[0].data["ending"])
    assert ending.reason == turn_ending.LOST and "Session not found" in ending.detail


@pytest.mark.asyncio
async def test_cli_process_not_running_still_flags_cli_dead():
    """The pre-existing dead-subprocess mapping must keep working."""
    layer, info = _layer_with_live_session(
        RuntimeError("Satellite command error: CLI process not running")
    )

    events = await _drive(layer)

    assert info.cli_dead is True
    assert [e.type for e in events] == [ERROR, DONE]


def _ending_of(events):
    from core.events import turn_ending
    return turn_ending.from_dict(events[0].data["ending"])


@pytest.mark.asyncio
async def test_a_dead_process_after_the_proxys_own_kill_is_the_stopped_ending():
    """The proxy's abort ended the CLI (a Stop, its watchdog) and a message
    reaches it afterwards (a review turn, a queued message): the machine was
    never lost. The 2026-10-13 finding read it as 'machine lost' and the
    delegating agent was told to wait for the machine."""
    from core.events import turn_ending
    layer, info = _layer_with_live_session(
        RuntimeError("Satellite command error: CLI process not running")
    )
    info.proxy_killed = True

    events = await _drive(layer)

    assert [e.type for e in events] == [ERROR, DONE]
    ending = _ending_of(events)
    assert ending.reason == turn_ending.STOPPED and "CLI process not running" in ending.detail
    assert info.cli_dead is True
    assert info.proxy_killed is False  # the next turn's own clock


@pytest.mark.asyncio
async def test_a_missing_session_after_the_proxys_own_kill_stays_lost():
    """The satellite's abort keeps the session object: a missing one means a
    reconnect dropped it, never our kill."""
    from core.events import turn_ending
    layer, info = _layer_with_live_session(
        RuntimeError("Satellite command error: Session not found")
    )
    info.proxy_killed = True

    events = await _drive(layer)

    assert _ending_of(events).reason == turn_ending.LOST
    assert info.cli_dead is True


@pytest.mark.asyncio
async def test_a_codex_daemon_never_reads_as_stopped(monkeypatch):
    """A Codex abort soft-interrupts a daemon that stays warm: the kill flag
    stays set on a live process, so a later dead-process error is not its
    doing."""
    from core.events import turn_ending
    layer, info = _layer_with_live_session(
        RuntimeError("Satellite command error: CLI process not running"),
        execution_path="codex-cli",
    )
    info.proxy_killed = True
    # The send fails before the turn streams: the adapter's per-turn state
    # (a router this harness never started) is not needed.
    monkeypatch.setattr(type(layer._adapter(info)), "begin_turn", AsyncMock(return_value=None))

    events = await _drive(layer)

    assert _ending_of(events).reason == turn_ending.LOST


@pytest.mark.asyncio
async def test_unrelated_command_error_does_not_flag_cli_dead():
    """A transient/unrelated send failure must NOT flag the session dead —
    else a network hiccup rotates a recoverable session to a fresh spawn."""
    layer, info = _layer_with_live_session(
        RuntimeError("Satellite m-1 command timeout (30s)")
    )

    events = await _drive(layer)

    assert info.cli_dead is False
    assert [e.type for e in events] == [ERROR, DONE]


class _Watch:
    """A pump's two answers to the layer's mark (``handed``, ``refused``);
    ``back`` is the stop having put its records back."""

    def __init__(self) -> None:
        self.sent = self.back = False

    def handed(self) -> bool:
        if self.back:
            return False
        self.sent = True
        return True

    def refused(self) -> None:
        self.sent = False


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    "Satellite command error: Session not found",
    "Satellite command error: CLI process not running",
    "Satellite m-1 is not connected",
    None,
], ids=["no-session", "no-process", "no-link", "taken"])
async def test_a_send_the_computer_refused_is_not_sent(error):
    """The layer marks the prompt handed right before it writes the frame,
    and a frame the computer refused (no session, no process, no link)
    leaves it unsent: what the turn carried goes back."""
    from core.execution_layer import watching_prompt
    layer, _info = _layer_with_live_session(RuntimeError(error) if error else None)
    watch = _Watch()
    with watching_prompt(watch):
        await _drive_until_sent(layer)
    assert layer._cm.send_command.await_count == 1
    assert watch.sent is (error is None)


async def _drive_until_sent(layer):
    """The turn up to its send: a taken frame is followed by the turn's
    stream, which this harness does not run."""
    stream = layer.send_message("sess-1", "did you finish?").__aiter__()
    try:
        await asyncio.wait_for(stream.__anext__(), 0.5)
    except (StopAsyncIteration, asyncio.TimeoutError):
        pass
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_a_turn_whose_records_went_back_before_its_frame_writes_nothing():
    """The stop puts back an unsent pump's records while its send still
    waits (here for an abort's ack): the mark comes after every wait, so
    the layer writes no frame and the records are never both sent and
    stored."""
    from core.execution_layer import watching_prompt
    layer, _info = _layer_with_live_session(None)
    watch = _Watch()

    async def _ack(*a, **k):
        if not watch.sent:
            watch.back = True                     # the stop's flush, while the send waits
        return True
    layer._cm.wait_abort_acked = AsyncMock(side_effect=_ack)
    with watching_prompt(watch):
        await _drive_until_sent(layer)
    assert watch.back and not watch.sent
    assert layer._cm.send_command.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["Satellite m-1 command timeout (30s)", "Satellite m-1 not connected"],
                         ids=["timed out", "held past its window"])
async def test_a_frame_written_and_not_answered_stays_sent(why):
    """The frame went out and its answer never came: the computer may hold
    the prompt, so it is not a refusal. The turn ends before it answered,
    and its result goes back as a second copy (the pump's end)."""
    from core.execution_layer import watching_prompt
    from core.remote.connection.commands import CommandUnanswered
    layer, _info = _layer_with_live_session(CommandUnanswered(why))
    watch = _Watch()
    with watching_prompt(watch):
        await _drive_until_sent(layer)
    assert layer._cm.send_command.await_count == 1 and watch.sent is True
