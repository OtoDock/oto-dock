"""Whose a fee is when no send opened a pump for it: a background sub-agent's
call answered between two turns, a turn Claude Code starts by itself, a turn
taken back after a restart. Each road runs as the platform runs it, and the
usage rows are read back."""

from __future__ import annotations

from typing import NamedTuple

import pytest

from core.events import chat_writer, tool_fees, wake_capture
from core.events.common_events import DONE, CommonEvent
from core.layers.cli.layer import cli_chunk_to_events
from core.layers.cli.translator import ClaudeCLIEventTranslator
from core.session import background_frames, session_state
from core.session.session_state import _subagent_registries, get_subagent_registry
from services.engines import subscription_pool as sp
from services.scheduler import run_readopt
from storage import database as task_store
from storage.agents import agent_store
from storage.chat import meeting_status
from storage.pg import get_conn
from tests.session import _claude_frames as cf
from tests.session.test_tool_fees_pump import (  # noqa: F401  # an autouse fixture
    TOOL,
    Claude,
    ended,
    make_pump,
    priced,
)
from tests.tasks._run_rows import set_status

SHARED, COLLAB = "tf-shared", "tf-collab"
ALICE = "local:tf-alice"
SID = "s-owner"


class Case(NamedTuple):
    chat_id: str
    owner: str               # the chat row's
    agent: str
    client_type: str
    payer: str | None        # the seat's binding, None: never bound
    whose: tuple[str, str, str]   # the row's user_sub, scope and source_type
    run: dict | None = None
    newer: dict | None = None     # a later run of the chat, on another session
    stored_alone: bool = False    # the binding is not in the pool's memory


SHARED_CHAT = f"agent::{SHARED}"
CASES = {
    "a person on a Shared-only agent": Case(
        "c-sh", SHARED_CHAT, SHARED, "dashboard", ALICE, (ALICE, "user", "chat")),
    "their seat after a restart": Case(
        "c-sh-st", SHARED_CHAT, SHARED, "dashboard", ALICE, (ALICE, "user", "chat"), stored_alone=True),
    "nobody's account on a Shared-only agent": Case(
        "c-sh-no", SHARED_CHAT, SHARED, "dashboard", "", (SHARED_CHAT, "agent", "chat")),
    "a person's own chat": Case(
        "c-own", ALICE, COLLAB, "dashboard", ALICE, (ALICE, "user", "chat")),
    "a person's own chat on no seat": Case(
        "c-own-ns", ALICE, COLLAB, "dashboard", None, (ALICE, "user", "chat")),
    "their own task on a Shared-only agent, the agent pays": Case(
        "task-r-sh", ALICE, SHARED, "task", "", (ALICE, "agent", "task"), {"scope": "user"}),
    "their own task elsewhere": Case(
        "task-r-own", ALICE, COLLAB, "task", ALICE, (ALICE, "user", "task"), {"scope": "user"}),
    "the agent's task": Case(
        "task-r-ag", f"task::{COLLAB}", COLLAB, "task", "", (f"task::{COLLAB}", "agent", "task"), {"scope": "agent"}),
    "a lane's own run, its person pays": Case(
        "c-lane", ALICE, COLLAB, "task", ALICE, (ALICE, "user", "task"),
        {"scope": "agent", "task_type": "delegate", "spender_sub": ALICE}),
    "a lane's earlier round, a newer one the agent pays": Case(
        "c-lane-2", ALICE, COLLAB, "task", ALICE, (ALICE, "user", "task"),
        {"scope": "user", "task_type": "delegate", "spender_sub": ALICE},
        {"scope": "agent", "task_type": "delegate", "spender_sub": ""}),
    "a lane's earlier round the agent pays, a newer one its person pays": Case(
        "c-lane-3", ALICE, COLLAB, "task", "", (ALICE, "agent", "task"),
        {"scope": "agent", "task_type": "delegate", "spender_sub": ""},
        {"scope": "user", "task_type": "delegate", "spender_sub": ALICE}),
    "a lane whose run names no session and whose seat nobody knows": Case(
        "c-lane-4", ALICE, COLLAB, "task", None, (ALICE, "user", "task"),
        {"scope": "user", "task_type": "delegate", "spender_sub": ALICE, "session_id": ""}),
    "a task whose run row is gone": Case(
        "task-r-gone", f"task::{COLLAB}", COLLAB, "task", "", (f"task::{COLLAB}", "agent", "task")),
    "a phone call": Case(
        "c-phone", "phone", COLLAB, "phone", "", ("phone", "agent", "phone")),
}


@pytest.fixture(autouse=True)
def _world(temp_db):
    agent_store.create_agent(SHARED, "Shared", default_scope="agent", collaborative=False)
    agent_store.create_agent(COLLAB, "Collab", default_scope="user", collaborative=True)
    task_store.upsert_user(ALICE, "alice@tf.test", "Alice", "member")
    task_store.add_user_agent(ALICE, SHARED, "editor", ALICE)
    task_store.add_user_agent(ALICE, COLLAB, "editor", ALICE)
    yield
    session_state._sessions.pop(SID, None)
    _subagent_registries.pop(SID, None)
    wake_capture.forget_session(SID)
    with sp._session_maps_lock:
        sp._session_subscriptions.clear()
        sp._session_binding_ctx.clear()
        sp._session_scope_keys.clear()


def _run_of(chat_id: str) -> str:
    """A task chat's id names its run, a worker's chat has an id of its own."""
    return chat_id.removeprefix("task-") if chat_id.startswith("task-") else f"run-of-{chat_id}"


def _set_up(case: Case) -> None:
    task_store.create_chat(case.chat_id, case.owner, case.agent, source_type=(
        case.client_type if case.client_type in ("task", "phone") else "chat"))
    task_store.update_chat(case.chat_id, session_id=SID)
    for n, run in enumerate(r for r in (case.run, case.newer) if r is not None):
        run_id = _run_of(case.chat_id) if n == 0 else f"{_run_of(case.chat_id)}-newer"
        task_store.create_run(run_id, f"dyn-{run_id}", case.agent, "manual", None, "go",
                              run.get("task_type", "scheduled"), run["scope"], ALICE,
                              spender_sub=run.get("spender_sub"))
        task_store.update_run(run_id, chat_id=case.chat_id, started_at=f"2026-01-0{n + 1}T00:00:00+00:00",
                              session_id=run.get("session_id", SID if n == 0 else "s-another"))
    session_state._sessions[SID] = {"created": True, "message_count": 0, "client_type": case.client_type}
    get_subagent_registry(SID).chat_id = case.chat_id
    if case.payer is not None:
        sp.bind_session(SID, "sub-1", layer="claude-code-cli", user_sub=case.payer)
    if case.stored_alone:
        with sp._session_maps_lock:
            sp._session_binding_ctx.clear()
            sp._session_subscriptions.clear()


def _rows(chat_id: str) -> list[tuple[str, float, tuple[str, str, str]]]:
    """(provider, cost, whose) of each usage row of the chat."""
    with get_conn() as conn:
        return [(r["provider"], float(r["cost_usd"]), (r["user_sub"], r["scope"], r["source_type"]))
                for r in conn.execute(
                    "SELECT provider, cost_usd, user_sub, scope, source_type FROM usage_records "
                    "WHERE source_id=%s ORDER BY id", (chat_id,)).fetchall()]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CASES)
async def test_a_fee_between_turns_is_whose_the_sessions_turns_are(name):
    case = CASES[name]
    _set_up(case)
    for line in (cf.called("s1", TOOL, {"kind": "fine"}, parent="toolu_agent"),
                 cf.answer("s1", "Made.", parent="toolu_agent")):
        background_frames.resolve_background_frame(SID, line)
    assert await chat_writer.drain(case.chat_id, timeout=5)
    assert _rows(case.chat_id) == [("walk", 2.0, case.whose)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "ended", "expected"), [
    ("user", False, "user"), ("agent", False, "agent"), ("agent", True, "user")])
async def test_a_meeting_participants_fee_is_the_meetings(scope, ended, expected):
    """The meeting's while it runs, the chat's own after it."""
    task_store.create_chat("c-meet", ALICE, COLLAB)
    task_store.create_meeting("m-1", "t", COLLAB, COLLAB, "moderated", 10, "c-meet", None, None, scope, ALICE)
    if ended:
        task_store.update_meeting("m-1", status=meeting_status.CONCLUDED)
    session_state._sessions[SID] = {"created": True, "message_count": 0, "client_type": "meeting"}
    get_subagent_registry(SID).chat_id = "c-meet"
    for line in (cf.called("s1", TOOL, {"kind": "fine"}, parent="toolu_agent"),
                 cf.answer("s1", "Made.", parent="toolu_agent")):
        background_frames.resolve_background_frame(SID, line)
    assert await chat_writer.drain("c-meet", timeout=5)
    assert _rows("c-meet") == [("walk", 2.0, (ALICE, expected, "meeting"))]


async def _capture(*lines) -> bool:
    """A turn the engine starts by itself, read as the idle drain reads it."""
    frames = [{"type": "system", "subtype": "init", "session_id": cf.SID, "tools": [], "mcp_servers": []},
              *lines, cf.result()]
    left = iter(frames[1:])

    async def read(_timeout):
        return next(left, None)
    return await wake_capture.capture_wake_turn(SID, frames[0], read, source="test")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CASES)
async def test_a_captured_wakes_rows_are_whose_the_sessions_turns_are(name):
    """The model's row and the fee of a call of the wake, one of each."""
    case = CASES[name]
    _set_up(case)
    assert await _capture(*cf.step("t1", TOOL, {"kind": "fine"}), cf.answer("t1", "Made."),
                          *cf.step("t2", TOOL, {"kind": "fine"}), cf.answer("t2", "Refused.", failed=True))
    assert await chat_writer.drain(case.chat_id, timeout=5)
    rows = _rows(case.chat_id)
    assert [(p, c) for p, c, _whose in rows if p == "walk"] == [("walk", 2.0)]
    assert len(rows) == 2 and {whose for _p, _c, whose in rows} == {case.whose}


@pytest.mark.asyncio
async def test_a_wake_whose_owner_is_not_read_is_its_payers(monkeypatch, caplog):
    """The turn is recorded all the same: the known payer's, else the agent's."""
    def down(*_a):
        raise RuntimeError("store down")
    monkeypatch.setattr("core.events.pump_rows.usage_scope", down)
    case = CASES["a person on a Shared-only agent"]
    _set_up(case)
    assert await _capture(*cf.step("t1", TOOL, {"kind": "fine"}), cf.answer("t1", "Made."))
    assert await chat_writer.drain(case.chat_id, timeout=5)
    assert {whose for _p, _c, whose in _rows(case.chat_id)} == {case.whose}
    assert "was not read" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [n for n, c in CASES.items() if c.client_type == "dashboard"])
async def test_the_same_call_in_a_turn_is_the_same_persons(name):
    """The pump the dashboard builds, beside the table above."""
    from core.session.visibility import is_shared_only
    case = CASES[name]
    _set_up(case)
    c = Claude(make_pump(case.chat_id, session_id=SID, scope="agent" if is_shared_only(case.agent) else "user"))
    await c.feed(*cf.step("t1", TOOL, {"kind": "fine"}), cf.answer("t1", "Made."))
    await ended(c.pump)
    assert [row for row in _rows(case.chat_id) if row[0] == "walk"] == [("walk", 2.0, case.whose)]


class _AdoptingLayer:
    """A remote layer whose machine still holds the turn: its replay is the
    turn's own lines, through the engine's translator."""

    def __init__(self, *lines):
        self.lines = lines

    async def adopt_session(self, *, session_id, **_kw):
        translator = ClaudeCLIEventTranslator(session_id)
        for line in self.lines:
            for chunk in translator.feed(line):
                for event in cli_chunk_to_events(chunk):
                    yield event
        yield CommonEvent(type=DONE, data={})


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "as_wake"), [
    ("a person's own chat", False), ("their own task on a Shared-only agent, the agent pays", False),
    ("the agent's task", False), ("a person on a Shared-only agent", False),
    ("nobody's account on a Shared-only agent", False),
    ("a lane's earlier round the agent pays, a newer one its person pays", True)])
async def test_a_turn_taken_back_after_a_restart_counts_its_calls(name, as_wake, monkeypatch):
    """One call answered before the restart and one after: the replay of the
    whole turn counts each once, and a call that failed costs nothing. A
    lane's wake taken back with no run of its own is the round's, by the
    session's kind."""
    case = CASES[name]
    _set_up(case)
    run_id = _run_of(case.chat_id) if case.run is not None and not as_wake else None
    if run_id:
        set_status(run_id, status="running")
    before = [*cf.step("t1", TOOL, {"kind": "fine"}), cf.answer("t1", "Made.")]
    tool_fees.claude_answers(SID, before[2])
    tool_fees.claude_answers(SID, before[-1])
    tool_fees._books.clear()   # another process
    layer = _AdoptingLayer(*before, *cf.step("t2", TOOL, {}), cf.answer("t2", "Made."),
                           *cf.step("t3", TOOL, {}), cf.answer("t3", "Refused.", failed=True), cf.result())
    monkeypatch.setattr("core.session.session_manager._get_remote_layer", lambda: layer)
    await run_readopt._recover_session_turn(
        "machine-1", SID, {"command_id": "cmd-1"}, run_id=run_id, chat_id=case.chat_id, agent=case.agent,
        state=("", 0), cut=None, client_type=case.client_type)
    assert await chat_writer.drain(case.chat_id, timeout=5)
    rows = _rows(case.chat_id)
    assert [c for p, c, _whose in rows if p == "walk"] == [3.0]
    expected = (*case.whose[:2], "chat") if as_wake else case.whose     # a pump with no run is a chat's
    assert {whose for _p, _c, whose in rows} == {expected}
    assert task_store.get_chat(case.chat_id)["total_cost"] == pytest.approx(3.0)
