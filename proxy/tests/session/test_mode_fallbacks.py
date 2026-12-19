"""The mode a door takes for a session that recorded none.

``get_session_mode`` answers ``auto`` for such a session (the gate's answer for
a task's or a call's), so no fallback stands behind it. Where a person's chat is
shown or written it is the mode that was recorded, else the row's, else Ask. The
frames of the doors that put a socket back on a session are
``test_adopt_live_session.py``. Here are the doors that act on the mode.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.events import stream_pump
from core.session import session_state
from tests import _engines, _session_doors as doors
from ws import dashboard_chat_support as support

SID = "sid-modes"


class Engine:
    """A live session's layer whose engine takes a mode."""

    def __init__(self):
        self.told: list[tuple[str, str]] = []

    def capabilities_for(self, _sid):
        return SimpleNamespace(control_commands=["set_permission_mode"], supports_control_commands=True,
                               permission_modes=["ask", "plan", "auto", "dontAsk", "autoReview", "acceptEdits"],
                               name="engine")

    def owns_session(self, sid):
        return sid == SID

    def record_of(self, sid):
        return self if sid == SID else None

    async def is_session_alive(self, _sid):
        return True

    async def change_mode(self, sid, mode):
        self.told.append((sid, mode))


@pytest.fixture
def record():
    """Record a session's mode, "" for none."""
    def _record(mode: str) -> None:
        session_state._session_modes.pop(SID, None)
        if mode:
            session_state.set_session_mode(SID, mode)
    yield _record
    session_state._session_modes.pop(SID, None)


def test_the_two_reads(record):
    record("")
    assert (session_state.get_session_mode(SID), session_state.recorded_session_mode(SID)) == ("auto", "")
    record("plan")
    assert (session_state.get_session_mode(SID), session_state.recorded_session_mode(SID)) == ("plan", "plan")


# -- a pick --------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("recorded", "answered"), [("plan", True), ("", True), ("ask", False)])
def test_leaving_plan_answers_the_waiting_plan(monkeypatch, record, recorded, answered):
    """The row says Plan and the person picks Ask: a session that recorded
    none runs in the row's mode."""
    world = doors.install(monkeypatch)
    row = doors.chat_row(session_id=SID, mode="plan")
    record(recorded)
    got = []
    monkeypatch.setattr(support, "resolve_permission", lambda rid, ok: got.append((rid, ok)))
    monkeypatch.setitem(stream_pump._pending_permissions, SID,
                        {"request_id": "r1", "event_type": "plan_review"})

    engine = Engine()
    _engines.hold(monkeypatch, "claude-code-cli", engine)

    async def scenario():
        conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=engine)

        async def _no(*_a, **_kw):
            return False
        conn._run_keeps_its_mode = conn._mode_pick_for_another = _no
        await conn._handle_mode_change({"mode": "ask", "chat_id": row["id"]})
        return conn
    conn = asyncio.run(scenario())
    assert got == ([("r1", True)] if answered else [])
    assert session_state.recorded_session_mode(SID) == "ask" and conn.layer.told == [(SID, "ask")]
    stream_pump._pending_permissions.pop(SID, None)


# -- a pre-warm that becomes a chat's session ---------------------------------------------------------------

@pytest.mark.parametrize(("recorded", "mode", "given"), [
    ("ask", "ask", False), ("ask", "plan", True),
    # One that recorded none is given the chat's mode, Ask too: the gate would
    # judge it as ``auto``. No fallback stands behind this read.
    ("", "ask", True), ("", "plan", True), ("", "auto", True),
])
def test_a_reused_session_is_given_the_chats_mode(monkeypatch, record, recorded, mode, given):
    world = doors.install(monkeypatch)
    record(recorded)
    engine = Engine()
    conn = doors.socket(world, chat_id="c", session_id=SID, layer=engine)
    asyncio.run(conn._give_reused_session_the_chats_mode(engine, SID, mode))
    assert engine.told == ([(SID, mode)] if given else [])
    assert session_state.get_session_mode(SID) == mode


# -- the warm-up's own end -----------------------------------------------------------------------------------

@pytest.mark.parametrize(("recorded", "says", "row"), [
    ("plan", "plan", "plan"), ("ask", "ask", "ask"), ("", "ask", "ask")])
def test_the_mode_a_warm_up_ends_with(monkeypatch, record, recorded, says, row):
    """The page is told the session's mode and the row takes it. With none
    recorded (a live terminal the start found under the id) it is the
    row's."""
    from core.session import warmup_registry
    from storage import database as task_store
    from ws import dashboard_warmup_tail as tail
    world = doors.install(monkeypatch)
    chat = doors.chat_row(session_id=SID, mode="ask")
    record(recorded)
    emitted = []

    async def _emit(_cid, frame):
        emitted.append(frame)
    monkeypatch.setattr(warmup_registry, "emit", _emit)

    async def scenario():
        conn = doors.socket(world, chat_id=chat["id"], session_id=None)
        conn._register_notify_queue = lambda **kw: None
        w = tail._TailArgs(
            wcid=chat["id"], w_agent=doors.AGENT, w_layer=world.layer, w_pinned="local", w_thread="",
            w_role="manager", w_target_model="m", w_exec_mode="", w_theme="", msg={}, permission_mode="ask",
            chat_model="m", effective_exec_path="claude-code-cli", old_session_id=SID, pw_task=None,
            heartbeat_stop=asyncio.Event(), hb_task=asyncio.create_task(asyncio.sleep(0)))
        run = tail._TailRun(res=SimpleNamespace(
            session_id=SID, layer=world.layer, execution_target="local", fallback_reason=None, interactive=False))
        await conn._tail_adopt(w, run)
        return conn
    conn = asyncio.run(scenario())
    assert emitted[-1]["type"] == "warmup_ready" and emitted[-1]["mode"] == says
    assert task_store.get_chat(chat["id"])["permission_mode"] == row and conn.session_id == SID


# -- every read ------------------------------------------------------------------------------------------------

def test_the_dashboard_reads_the_recorded_mode():
    """The gate's read (``auto`` for a session that recorded none) is nowhere
    in the dashboard: a page shows, and a pick compares, what was recorded."""
    from pathlib import Path

    import ws
    found = [p.name for p in sorted(Path(ws.__file__).parent.glob("*.py"))
             for line in p.read_text().splitlines()
             if "get_session_mode" in line and not line.strip().startswith(("#", "``")) and "``" not in line]
    assert found == []


@pytest.mark.parametrize(("recorded", "row", "shown"), [
    ("plan", "ask", "plan"), ("auto", "ask", "auto"), ("", "plan", "plan"), ("", "", "ask"), ("", None, "ask")])
def test_the_mode_a_page_is_told(record, recorded, row, shown):
    from ws.dashboard_bind import shown_mode
    record(recorded)
    assert shown_mode(SID, {"permission_mode": row}) == shown and shown_mode(SID, {}) == (recorded or "ask")
