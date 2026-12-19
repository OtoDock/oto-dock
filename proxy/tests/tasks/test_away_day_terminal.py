"""A run that drives its own terminal whose machine comes back without it
is left for the continue pass (``interactive._run_interactive_task``,
``machine_sessions.terminals_lost``): the chat's record names the run, which
the pass reopens with the machine's words. A terminal that ended any other
way fails its run as before."""

from __future__ import annotations

import asyncio

import pytest

from core.remote import satellite_link
from core.session import interactive_session
from services.remote import machine_sessions
from services.scheduler import interactive
from services.scheduler.task_run import LeftForReopen


class _Terminal:
    """A terminal that ended before its turn did."""

    def __init__(self):
        self.alive, self.had_viewer, self.on_turn_complete = False, False, None


@pytest.fixture
def terminal(monkeypatch):
    isess = _Terminal()
    monkeypatch.setattr(interactive_session, "get", lambda sid: isess if sid == "sid-t" else None)
    monkeypatch.setattr(interactive, "TURN_POLL_S", 0.01)
    return isess


@pytest.mark.asyncio
async def test_a_run_whose_terminal_its_machine_lost_is_left_for_the_pass(terminal, monkeypatch):
    recorded: list[dict] = []

    async def _lost(chat_id, session_id, machine_id, facts=None, *, run_id=""):
        recorded.append({"chat": chat_id, "run_id": run_id})
        return True
    monkeypatch.setattr(machine_sessions, "machine_lost_session", _lost)
    waiting = asyncio.ensure_future(
        interactive._run_interactive_task("sid-t", "c-t", "go", True, run_id="run-t"))
    await asyncio.sleep(0)
    assert interactive.driving_run("sid-t") == "run-t"
    # The terminal's close took its registry entry before the record is written.
    monkeypatch.setattr(interactive_session, "get", lambda sid: None)
    await machine_sessions.terminals_lost("m-1", [satellite_link.LostTerminal(
        "sid-t", "c-t", None, terminal)])
    with pytest.raises(LeftForReopen):
        await waiting
    assert recorded == [{"chat": "c-t", "run_id": "run-t"}]
    assert interactive.driving_run("sid-t") == ""


@pytest.mark.asyncio
async def test_a_run_whose_terminal_ended_otherwise_fails_as_before(terminal):
    with pytest.raises(interactive._InteractiveSessionDied):
        await interactive._run_interactive_task("sid-t", "c-t", "go", True, run_id="run-t")
