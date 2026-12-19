"""What each door answers that puts a socket back on a live session.

Seven doors find a chat's session running and tell the page it is ready: the
exact frame, the slot they ask for, what they do when it is refused, and
whether the session's time zone follows the person.
``dashboard_bind.adopt_live_session`` asks, answers and refuses for all.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace

import pytest

from core.session import interactive_session, session_state
from tests import _session_doors as doors

SID = "sid-adopt"


class Scene:
    def __init__(self, monkeypatch, *, admit=True, mode="", view_only=False, target="local"):
        import config
        from core.session import session_manager
        from ws import dashboard, dashboard_warmup
        self.mp = monkeypatch
        self.world = doors.install(monkeypatch, slots_admit=admit)
        self.row = doors.chat_row(session_id=SID, mode="plan", target=target)
        self.cid = self.row["id"]
        self.conn = doors.socket(self.world, chat_id=self.cid, session_id=None)
        self.conn._view_only = view_only
        self.zones: list[str] = []
        self.turn_open = True
        session_state._session_modes.pop(SID, None)
        if mode:
            session_state.set_session_mode(SID, mode)
        monkeypatch.setattr("ws.dashboard_chat_resume.get_user_tz", lambda sub: "Europe/Athens")
        monkeypatch.setattr("ws.dashboard_chat_resume.set_session_user_tz", lambda sid, tz: self.zones.append(tz))
        monkeypatch.setattr(session_manager, "no_compute_for", lambda *a, **k: False)
        monkeypatch.setattr(dashboard_warmup, "layer_for_chat", lambda *a, **k: self.world.layer)
        monkeypatch.setattr(dashboard, "_role_and_layer", lambda *a, **k: ("manager", self.world.layer))
        monkeypatch.setattr(config, "get_cli_model", lambda *a, **k: "the agent's model")
        monkeypatch.setattr(type(self.conn), "_target_mismatch_fields", lambda self, cid: {"mismatch": "fields"})

    def terminal(self):
        t = doors.Terminal(self.cid, SID, target=doors.MACHINE)
        t.turn_open = self.turn_open
        self.mp.setitem(interactive_session._sessions, SID, t)
        return t

    def pump(self):
        from core.events import stream_pump
        p = SimpleNamespace(is_done=False, session_id=SID, chat_id=self.cid, source_type="chat", message_queue=[])
        self.mp.setitem(stream_pump._active_pumps, self.cid, p)
        return p

    def plan(self):
        from ws import dashboard_warmup
        return dashboard_warmup._WarmupPlan(
            agent=doors.AGENT, msg={}, requested_model="", requested_exec_mode="", requested_theme="",
            warmup_role="manager", effective_exec_path="claude-code-cli", permission_mode="ask", cid=self.cid,
            pw_task=None)

    def ready(self) -> dict:
        return doors.frame(self.conn, "warmup_ready")


async def warm_terminal(s: Scene):
    s.terminal()
    return await s.conn._warm_existing_chat(s.plan())


async def warm_headless(s: Scene):
    s.world.put(SID, doors.RUNS)
    return await s.conn._warm_existing_chat(s.plan())


async def visit_pump(s: Scene):
    await s.conn._resume_attach(s.cid, s.row, s.pump())


async def visit_terminal(s: Scene):
    s.terminal()
    return await s.conn._resume_session(s.row, SID)


async def visit_headless(s: Scene):
    s.world.put(SID, doors.RUNS)
    return await s.conn._resume_session(s.row, SID)


async def send_pump(s: Scene):
    """A message on a socket that lost its chat, whose turn runs."""
    s.pump()
    s.conn.chat_id = None
    s.conn._handle_claimed_chat = doors.areached
    s.conn._prepare_turn_input = doors.areached
    await s.conn._handle_chat({"text": "hi", "chat_id": s.cid})


async def send_terminal(s: Scene):
    """A message on a chat whose terminal runs under an id the socket lost."""
    s.terminal()

    async def _type(*_a, **_kw):
        return None
    s.conn._type_into_terminal = _type
    return await s.conn._deliver_chat_to_live_interactive({"text": "hi"})


DOORS = {f.__name__: f for f in (
    warm_terminal, warm_headless, visit_pump, visit_terminal, visit_headless, send_pump, send_terminal)}


def _go(door: str, s: Scene):
    async def scenario():
        with contextlib.suppress(doors.Reached):
            return await DOORS[door](s)
        return "went on"
    return asyncio.run(scenario())


@pytest.fixture(autouse=True)
def _no_mode_left():
    yield
    session_state._session_modes.pop(SID, None)


# -- the frame ------------------------------------------------------------------------------------

#: The frame but its chat and its mode: every field the page reads, at every
#: door. It takes an absent one as its empty value, so a frame without the
#: banner's fields clears a banner that is still true.
_BASE = {"type": "warmup_ready", "session_id": SID, "model": "test-model", "execution_path": "claude-code-cli",
         "mismatch": "fields"}
_HEADLESS = {**_BASE, "interactive": False}
_TERMINAL = {**_BASE, "interactive": True, "turn_open": True}

FRAMES = {door: _TERMINAL if "terminal" in door else _HEADLESS for door in DOORS}
#: A running turn's: a run's or a wake's session records a mode no person picks.
UNDER_A_PUMP = {"visit_pump", "send_pump"}
#: What follows the frame.
AFTER = {"visit_pump": ["queue_snapshot"], "visit_terminal": ["queue_snapshot"], "visit_headless": ["queue_snapshot"]}
#: What the door answered its caller.
ANSWER = {"warm_terminal": "inline", "warm_headless": "inline", "visit_pump": None, "visit_terminal": True,
          "visit_headless": True, "send_pump": "went on", "send_terminal": "typed"}


@pytest.mark.parametrize("turn_open", [True, False])
@pytest.mark.parametrize("door", DOORS)
def test_the_frame_a_door_sends(monkeypatch, door, turn_open):
    s = Scene(monkeypatch, mode="dontAsk")
    s.turn_open = turn_open
    assert _go(door, s) == ANSWER[door]
    want = {**FRAMES[door], "chat_id": s.cid, "mode": "plan" if door in UNDER_A_PUMP else "dontAsk"}
    if "turn_open" in want:
        want["turn_open"] = turn_open
    assert s.ready() == want and doors.types(s.conn) == ["warmup_ready", *AFTER.get(door, [])]
    assert s.conn.session_id == SID and s.conn.chat_id == s.cid


@pytest.mark.parametrize("door", DOORS)
def test_the_mode_of_a_session_that_recorded_none(monkeypatch, door):
    """It is the chat's own."""
    s = Scene(monkeypatch)
    _go(door, s)
    assert s.row["permission_mode"] == "plan" and s.ready()["mode"] == "plan"


# -- the slot ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("view_only", [False, True])
@pytest.mark.parametrize("door", DOORS)
def test_the_slot_a_door_asks_for(monkeypatch, door, view_only):
    """A terminal's on its own machine with no engine named, any other on the
    chat's. The owner is named by a connection that drives, and no cap counts."""
    s = Scene(monkeypatch, view_only=view_only, target="machine-of-the-chat")
    _go(door, s)
    ((sid, kw),) = s.world.slots.asked
    owner = {"user_sub": None if view_only else doors.OWNER, "per_user_cap": False}
    where = ({"target": doors.MACHINE} if "terminal" in door
             else {"target": "machine-of-the-chat", "execution_path": "claude-code-cli"})
    assert sid == SID and kw == {**where, **owner}


#: What a refused slot leads to: the sentence, or the attach all the same.
REFUSED = {
    "warm_terminal": ("inline", "No room."), "warm_headless": ("skip", "No room."),
    "visit_pump": (None, "No room."), "visit_headless": (True, "No room."),
    "send_pump": (None, "No room."),
    "visit_terminal": (True, ""), "send_terminal": ("typed", ""),
}


@pytest.mark.parametrize("door", DOORS)
def test_a_slot_that_is_refused(monkeypatch, door):
    """A visit and a send attach to a live terminal with no slot. The rest
    say so and adopt nothing."""
    s = Scene(monkeypatch, admit=False)
    _answers(door, s, *REFUSED[door])


@pytest.mark.parametrize("door", ["visit_terminal", "send_terminal"])
def test_a_terminal_that_may_not_be_taken_without_a_slot(monkeypatch, door):
    """One value says which: the sentence, and the send is answered, never
    sent on to a warm-up beside the terminal."""
    from ws import dashboard_bind
    monkeypatch.setattr(dashboard_bind, "TERMINAL_WITHOUT_ROOM", dashboard_bind.REFUSE)
    s = Scene(monkeypatch, admit=False)
    _answers(door, s, REFUSED[door][0], "No room.")


def _answers(door, s, answer, said):
    assert _go(door, s) == answer
    if said:
        assert s.conn.sent == [{"type": "error", "message": said}] and s.conn.session_id is None
        assert s.conn.promised_pump_chat is None and s.zones == []
    else:
        assert s.ready()["session_id"] == SID and s.conn.session_id == SID


# -- what goes with it -----------------------------------------------------------------------------------

@pytest.mark.parametrize("view_only", [False, True])
@pytest.mark.parametrize("door", DOORS)
def test_the_sessions_time_zone(monkeypatch, door, view_only):
    """The person's, at a visit that drives. The warm-up and a send leave the
    session's as it is."""
    s = Scene(monkeypatch, view_only=view_only)
    _go(door, s)
    assert s.zones == (["Europe/Athens"] if door.startswith("visit") and not view_only else [])


@pytest.mark.parametrize("door", DOORS)
def test_the_promise_of_the_turns_stream(monkeypatch, door):
    s = Scene(monkeypatch)
    _go(door, s)
    assert s.conn.promised_pump_chat == (s.cid if door == "visit_pump" else None)
    assert bool(s.conn._resume_cards) is (door == "visit_pump")


@pytest.mark.parametrize("door", ["visit_terminal", "visit_headless"])
def test_the_engines_own_prompts_follow_a_visit(monkeypatch, door):
    s = Scene(monkeypatch)
    asked = []

    async def _prompts():
        asked.append(doors.types(s.conn)[-1])
    s.conn._send_engine_prompts = _prompts
    _go(door, s)
    assert asked == ["queue_snapshot"]


@pytest.mark.parametrize("door", DOORS)
def test_a_chat_with_no_model_and_no_engine_of_its_own(monkeypatch, door):
    """The agent's, at every door."""
    from storage import database as task_store
    s = Scene(monkeypatch)
    monkeypatch.setattr("ws.dashboard_bind.resolve_execution_path", lambda agent, path="": path or "the agent's")
    task_store.update_chat(s.cid, model="", execution_path="")
    s.row = task_store.get_chat(s.cid)
    _go(door, s)
    assert s.ready()["model"] == "the agent's model" and s.ready()["execution_path"] == "the agent's"


def test_the_page_is_told_of_a_turn_that_ended_while_the_frame_was_read(monkeypatch):
    s = Scene(monkeypatch)
    t = s.terminal()
    monkeypatch.setattr(type(s.conn), "_target_mismatch_fields",
                        lambda self, cid: setattr(t, "turn_open", False) or {})
    s.terminal = lambda: t
    _go("visit_terminal", s)
    assert s.ready()["turn_open"] is False


def test_a_row_whose_id_names_another_chats_terminal_is_not_attached_to_it(monkeypatch):
    """A warm-up and a visit attach to a terminal of this chat alone."""
    for door in ("warm_terminal", "visit_terminal"):
        with monkeypatch.context() as mp:
            s = Scene(mp)
            t = s.terminal()
            t.chat_id = "another-chat"
            s.terminal = lambda t=t: t
            _go(door, s)
            assert "warmup_ready" not in doors.types(s.conn) and s.conn.session_id != SID
