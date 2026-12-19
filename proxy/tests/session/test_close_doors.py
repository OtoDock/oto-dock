"""How a chat's session ends, at every door that ends one.

Each door is run over what can be live on the chat: its terminal, a terminal
under another id, its headless session where its machine answers, reconnects or
is away, both at once, a session the proxy holds, or nothing at all. What is
written down per door is what it ended and what it left: the terminals closed
(and with which word), the close frame a machine got, and whether the
record of the session stayed.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace

import pytest

from core.session import interactive_session
from tests import _session_doors as doors
from tests._session_doors import AWAY, DIRECT, ENDED, GRACE, RUNS

SID, OTHER = "sid-close", "sid-close-other"


#: What is live on the chat: the terminals' ids, and where its headless session is.
SHAPES: dict[str, tuple[tuple[str, ...], str]] = {
    "nothing": ((), ""),
    "terminal": ((SID,), ""),
    "terminal under another id": ((OTHER,), ""),
    "two terminals": ((SID, OTHER), ""),
    "headless": ((), RUNS),
    "headless, ended": ((), ENDED),
    "headless, reconnecting": ((), GRACE),
    "headless, away": ((), AWAY),
    "in the proxy": ((), DIRECT),
    "terminal and headless": ((SID,), RUNS),
    "terminal under another id and headless": ((OTHER,), RUNS),
}


class Scene:
    """One chat, what is live on it, and what a door did to it."""

    def __init__(self, monkeypatch, shape: str, **row):
        self.mp, self.shape, self.serves = monkeypatch, shape, False
        self.world = doors.install(monkeypatch)
        terminals, place = SHAPES[shape]
        path = "direct-llm" if place == DIRECT else "claude-code-cli"
        self.row = doors.chat_row(session_id=SID, path=path, **row)
        self.cid = self.row["id"]
        self.terminals = {}
        for sid in terminals:
            self.terminals[sid] = doors.Terminal(self.cid, sid)
            monkeypatch.setitem(interactive_session._sessions, sid, self.terminals[sid])
        self.place = place
        if place:
            self.world.put(SID, place)
        self.layer = self.world.direct.layer if place == DIRECT else self.world.layer

    def socket(self, **kw):
        return doors.socket(self.world, **{"chat_id": self.cid, "session_id": SID, "layer": self.layer, **kw})

    def drops(self) -> None:
        """Its machine drops now: the link is gone and no grace holds it."""
        self.world.links.linked.clear()

    def said(self) -> str:
        out = [f"{'own' if sid == SID else 'other'} terminal: {t.closed}"
               for sid, t in self.terminals.items() if t.closed]
        frames = self.world.links.closes().count(SID)
        out += ["told its machine"] * frames
        if self.place and not self.world.holds(SID):
            out.append("record gone")
        if self.world.slots.released.count(SID):
            out.append("slot back")
        return ", ".join(out)


def _run(coro):
    return asyncio.run(coro)


# -- the doors -------------------------------------------------------------------------

async def closer(s: Scene):
    from core.session import chat_rebuild
    return await chat_rebuild.close_chat_session(s.row, reason="asked", require_idle=False, lock=False)


async def deletion(s: Scene):
    from services.agents import chat_removal
    await chat_removal._close_live(s.row)


async def deletion_whole(s: Scene):
    from services.agents import chat_removal
    return await chat_removal.remove_chat(s.row)


async def move(s: Scene):
    from services.remote import chat_move
    return await chat_move._close_live(s.row)


async def lane_round(s: Scene):
    """A follow-up that cannot ride the lane's live session."""
    from services.scheduler import lanes
    return await lanes._close_for_model_change(SID, "run-1", slot_target="local", retake=False)


async def judge(s: Scene):
    from core import background
    from services.checks.kinds import judge_kind
    made = []
    s.mp.setattr(background, "spawn", lambda coro, **kw: made.append(coro))
    judge_kind._close_judged(s.cid, SID)
    await made[0]


async def team_account(s: Scene):
    """A change that closes the session once its turn ends."""
    from services.remote import chat_reload
    await asyncio.wait_for(chat_reload._close_when_idle(s.cid, reason="team-account"), 5)


async def hold(s: Scene):
    """The rebuild's own hold (a mode pick on a terminal, a wake's recycle, a reload)."""
    from core.session import chat_rebuild
    async with chat_rebuild.closed(s.cid, reason="rebuild", by=doors.OWNER) as held:
        return held.was_live


async def mode_switch(s: Scene):
    from ws import dashboard_restart

    async def _none(*_a, **_kw):
        return None
    s.mp.setattr(dashboard_restart, "history_and_rewarm", _none)
    conn = s.socket()

    async def _chat(_cid, **_kw):
        return s.row
    conn._open_chat_by_id = _chat
    await conn._handle_switch_execution_mode({"execution_mode": "-p", "chat_id": s.cid})


async def implement_plan(s: Scene):
    conn = s.socket()

    async def _may(*_a, **_kw):
        return ""
    conn._deny_task_continue, conn._may_drive_terminal = _may, _yes
    conn._create_or_resume_session = doors.areached
    await conn._implement_plan_held("plan.md", "ask")


async def key_turn(s: Scene):
    """A key's message on a session that does not run as its person."""
    from fastapi import HTTPException

    from api.public import key_turns
    from core.config import spender
    from core.session import session_delivery

    async def _layer(_chat):
        return s.layer
    s.mp.setattr(session_delivery, "chat_layer", _layer)
    s.mp.setattr(spender, "serving_facts", lambda sid, sub: s.between())
    s.mp.setattr(spender, "session_serves", lambda *a: s.serves)
    s.mp.setattr(key_turns, "_holds_a_token_a_key_may_not_use", lambda *a: False)
    u = SimpleNamespace(sub=doors.OWNER, role="admin", api_key_runs_unasked=True)
    try:
        await key_turns._session_ready(u, s.row, "ask")
    except HTTPException as e:
        return f"refused {e.status_code}"


async def key_gives_back(s: Scene):
    from api.public import key_turns
    s.mp.setattr(key_turns, "_has_device_grants", lambda sid: True)
    await key_turns._give_back_the_device(s.cid, SID)


async def recycle(s: Scene):
    await s.socket()._recycle_session("the sender changed")


async def queued(s: Scene):
    """A queued message of a person the live session does not act for."""
    from core.events.input_queue import QueuedInput, TurnInput
    from core.session import visibility
    from ws import dashboard_chat_send
    conn = s.socket(chat_id=None, session_id=None)

    async def _may(*_a, **_kw):
        return ""

    async def _layer(_cid):
        return s.layer

    async def _facts(_sid):
        s.between()
        return object()
    conn._revalidate_session, conn._viewer_context = (lambda: True), (lambda: None)
    conn._deny_task_continue = conn._sender_refusal = _may
    conn._resolve_layer_for_chat_async, conn._serving_facts = _layer, _facts
    conn._session_serves_sender = lambda *a: False
    conn._push_batch_attachments = doors.areached
    s.mp.setattr(visibility, "can_access_chat", lambda *a, **k: True)
    s.mp.setattr(dashboard_chat_send._vis, "hands_over", lambda chat: True)
    for term in s.terminals.values():
        term.user_sub = "someone-else"
    return (await conn._deliver_queued(s.cid, [QueuedInput(
        queue_id="q1", chat_id=s.cid, author_sub=doors.OWNER, item=TurnInput("hi", chat_id=s.cid))]))[0]


async def mode_pick(s: Scene):
    """A pick on a session a wake built for nobody."""
    s.mp.setattr("core.session.session_state.runs_for_nobody", lambda *a, **k: True)
    conn = s.socket()
    await conn._mode_pick_for_another(SID, s.cid, "plan")


async def spoken(s: Scene):
    """A spoken turn on a session that acts for someone else."""
    from core.events import chat_steer
    from core.session import session_manager
    from ws import duplex_attach, headless_resume

    async def _not_theirs(_sid, _chat, _hand):
        s.between()
        return False

    async def _refuse(_bridge):
        raise doors.Reached
    s.mp.setattr(chat_steer, "serves", _not_theirs)
    s.mp.setattr(duplex_attach, "_refuse_away", _refuse)
    s.mp.setattr(headless_resume, "resume_dead_session_headless", doors.areached)
    s.mp.setattr(session_manager, "no_compute_for", lambda chat, **k: False)
    s.mp.setattr("core.session.session_state.runs_for_nobody", lambda *a, **k: False)
    st = duplex_attach._AttachState(chat_id=s.cid, session_id=SID, agent=doors.AGENT, layer=s.layer)
    await duplex_attach._ensure_live_session(
        SimpleNamespace(duplex_id="dx-1", chat_id=s.cid, sub=doors.OWNER), st)


async def take_over(s: Scene):
    from auth import providers
    for term in s.terminals.values():
        term.user_sub = "someone-else"
    s.mp.setattr(providers, "acting_role_of", lambda *a, **k: "manager")
    conn = s.socket()

    async def _may(*_a, **_kw):
        return ""
    conn._deny_task_continue = _may
    await conn._handle_pty_takeover({"chat_id": s.cid})


async def local_command(s: Scene):
    """The ``otodock`` command resuming a chat on its machine."""
    from core.config import config_builder
    from core.session import otodock_session, visibility
    from storage import database as task_store
    task_store.update_chat(s.cid, execution_target=doors.MACHINE)

    async def _owner(_machine):
        return {"pairing_scope": "admin"}, doors.OWNER, {"username": "admin"}

    async def _role(*_a):
        return "manager"
    s.mp.setattr(otodock_session, "_owner_for_machine", _owner)
    s.mp.setattr(otodock_session, "_owner_role_for_agent", _role)
    s.mp.setattr(otodock_session, "_model_for_path", lambda agent, path, model: model)
    s.mp.setattr(otodock_session, "_allows_otodock_tui", lambda path: True)
    s.mp.setattr(visibility, "chat_history_owner", lambda agent, sub: s.row["user_sub"])
    s.mp.setattr(config_builder, "build_agent_config", doors.areached)
    await otodock_session.open_local_session(doors.MACHINE, {"resume_chat_id": s.cid})


async def offboarded_session(s: Scene):
    from services.agents import offboarding_sessions as off
    await off._close_one(off.Live(SID, doors.AGENT, off.POOL, "editor", doors.OWNER, "admin"), "offboarded", True)


async def offboarded_terminal(s: Scene):
    from services.agents import offboarding_sessions as off
    await off._close_one(off.Live(SID, doors.AGENT, off.INTERACTIVE, "editor", doors.OWNER, "admin"), "offboarded", True)


async def route(s: Scene):
    from api.sessions import sessions

    async def _ok(*_a):
        return None
    s.mp.setattr(sessions, "verify_session_match_async", _ok)
    return (await sessions.close_session_endpoint(SID, authorization="x"))["status"]


DOORS = {f.__name__: f for f in (
    closer, deletion, deletion_whole, move, lane_round, judge, team_account, hold, mode_switch, implement_plan,
    key_turn, key_gives_back, recycle, queued, mode_pick, spoken, take_over, local_command,
    offboarded_session, offboarded_terminal, route)}


async def _yes(*_a, **_kw):
    return True


async def _ask(door, s: Scene):
    try:
        return await DOORS[door](s)
    except doors.Reached:
        return "went on"


def _scene(monkeypatch, shape, *, between=None):
    s = Scene(monkeypatch, shape)
    s.between = between or (lambda: None)
    return s


# -- what each door ends -----------------------------------------------------------------
#
# T the terminal under the row's id, O the one under another id, H the headless session, its
# machine told, h the headless session with its machine told nothing, G the headless session
# beside a terminal of its id, which keeps the slot, P the proxy's own, S what nobody holds any more.
# A shape a door is not listed with: nothing is ended.

_CLOSER = {"terminal": "T", "terminal under another id": "O", "two terminals": "TO", "headless": "H",
           "headless, ended": "H", "in the proxy": "P", "terminal and headless": "TH",
           "terminal under another id and headless": "OH"}
_AWAY_TOO = {"headless, reconnecting": "h", "headless, away": "h"}
_HEADLESS = {"headless": "H", "headless, ended": "H", "in the proxy": "P", "terminal and headless": "G",
             "terminal under another id and headless": "H"}
_BOTH = {**_CLOSER, **_AWAY_TOO}
_TERMINALS = {"terminal": "T", "terminal under another id": "O", "two terminals": "TO",
              "terminal and headless": "T", "terminal under another id and headless": "O"}

#: Each door: the word a terminal is closed with, what it ends, and its answer.
ENDS: dict[str, tuple[str, dict[str, str], object]] = {
    # The one closer and those that call it: the terminals, and the headless
    # session of a machine that answers.
    "closer": ("asked", _CLOSER, bool),
    "move": ("moved", _CLOSER, bool),
    "judge": ("judged", _CLOSER, None),
    "hold": ("rebuild", _CLOSER, bool),
    "mode_switch": ("mode-switch", _CLOSER, None),
    "team_account": ("team-account", _CLOSER, None),
    # An id alone: a person's terminal is never ended by a lane's round.
    "lane_round": ("", _HEADLESS, bool),
    # A session of an away machine goes too, and what a dead id still holds.
    "implement_plan": ("implement-plan", {**_CLOSER, **_AWAY_TOO, "nothing": "S"}, None),
    # A deletion takes everything, its machine there or not, and no queued
    # prompt outlives it.
    "deletion": ("chat_deleted (prompts dropped)", _BOTH, None),
    "deletion_whole": ("chat_deleted (prompts dropped)", _BOTH, True),
    # A session that acts for another person, or must not be ridden: a person's
    # terminal is left alone.
    "key_turn": ("", {"headless": "H", "in the proxy": "P"}, None),
    "key_gives_back": ("", {"headless": "H", "headless, ended": "H", "in the proxy": "P", **_AWAY_TOO}, None),
    "recycle": ("", {**_HEADLESS, **_AWAY_TOO}, None),
    "queued": ("", {"headless": "H", "in the proxy": "P"}, "went on"),
    "mode_pick": ("", {**_HEADLESS, **_AWAY_TOO}, None),
    "spoken": ("", {**_HEADLESS, **_AWAY_TOO}, "went on"),
    # Terminals alone.
    "take_over": ("taken_over", {"terminal": "T", "two terminals": "T", "terminal and headless": "T"}, None),
    # The terminals, and an idle headless session of a chat no terminal holds
    # (one record per id: the terminal runs it from here).
    "local_command": ("superseded", {**_TERMINALS, "headless": "H", "headless, ended": "H", "in the proxy": "P",
                                     **_AWAY_TOO}, "went on"),
    # By the session's id, whichever it is.
    "offboarded_session": ("", {**_HEADLESS, **_AWAY_TOO}, None),
    "offboarded_terminal": ("offboarded (prompts dropped)",
                            {**_HEADLESS, **_AWAY_TOO, "terminal": "T", "two terminals": "T",
                             "terminal and headless": "TH"}, None),
    # The route: whatever runs under the id, its machine there or not.
    "route": ("close route", {**_HEADLESS, **_AWAY_TOO, "terminal": "T", "two terminals": "T",
                              "terminal and headless": "TH"}, "closed"),
}

#: The answers that are not the door's usual one.
ANSWERS = {
    **{("route", shape): "not_found" for shape in ("nothing", "terminal under another id")},
    **{("key_turn", shape): "refused 409" for shape in SHAPES
       if " and headless" in shape or shape in _AWAY_TOO},
    **{("queued", shape): "deferred" for shape in SHAPES if "terminal" in shape or shape in _AWAY_TOO},
}


def _expected(door: str, shape: str) -> str:
    word, ends, _answer = ENDS[door]
    parts = {"T": f"own terminal: {word}", "O": f"other terminal: {word}",
             "H": "told its machine, record gone, slot back", "h": "record gone, slot back", "P": "record gone",
             "G": "told its machine, record gone", "S": "slot back"}
    return ", ".join(parts[c] for c in ends.get(shape, ""))


@pytest.mark.parametrize(("serves", "answer"), [(True, None), (False, "refused 409")])
@pytest.mark.parametrize("shape", ["headless, reconnecting", "headless, away"])
def test_a_keys_message_on_a_session_whose_machine_is_away(monkeypatch, shape, serves, answer):
    """One that runs as its person is left to the delivery, which waits for
    the machine. One that does not is never ridden when the machine is back."""
    from core.session import session_state
    s = _scene(monkeypatch, shape)
    session_state.set_session_mode(SID, "ask")
    s.mp.setattr(session_state, "get_session_client_type", lambda sid: "dashboard")
    s.serves = serves
    assert _run(_ask("key_turn", s)) == answer
    assert s.said() == ""
    session_state._session_modes.pop(SID, None)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("door", DOORS)
def test_what_a_door_ends(monkeypatch, door, shape):
    s = _scene(monkeypatch, shape)
    answer = _run(_ask(door, s))
    assert s.said() == _expected(door, shape)
    _word, ends, usual = ENDS[door]
    if usual is bool:
        assert answer is bool(ends.get(shape))
    else:
        assert answer == ANSWERS.get((door, shape), usual)


def test_every_door_is_in_the_table():
    assert set(ENDS) == set(DOORS)


# -- a machine that drops while the door reads whom the session acts for -------------------

@pytest.mark.parametrize(("door", "answer", "said"), [
    ("key_turn", "refused 409", ""), ("queued", "deferred", ""), ("spoken", "went on", "record gone, slot back")])
def test_a_machine_that_drops_while_the_door_reads_whom_the_session_acts_for(monkeypatch, door, answer, said):
    """The door asks again right before it acts. A message waits, or is
    refused, and the work left in the session is kept. A spoken turn cannot
    wait and lets it go."""
    s = _scene(monkeypatch, "headless")
    s.between = s.drops
    assert _run(_ask(door, s)) == answer
    assert s.said() == said


@pytest.mark.parametrize(("ends", "kept"), [("the terminal", True), ("the headless session", True), ("both", False)])
def test_a_close_that_waits_follows_what_was_live_when_it_was_asked(monkeypatch, ends, kept):
    """Its terminals as objects, and the session the row named. One started
    again under either id is a later one, and is never closed by it."""
    from core.session import chat_rebuild
    s = _scene(monkeypatch, "terminal under another id and headless")
    was = chat_rebuild.live_terminals(s.cid)
    assert was == (s.terminals[OTHER],) and chat_rebuild.live_terminals("") == ()
    if ends != "the headless session":
        s.terminals[OTHER].alive = False
        monkeypatch.setitem(interactive_session._sessions, OTHER, doors.Terminal(s.cid, OTHER))
    if ends != "the terminal":
        s.world.layer._sessions.pop(SID)
    assert chat_rebuild.still_live(s.row, SID, was) is kept
    assert chat_rebuild.still_live({**s.row, "session_id": "a-new-one"}, SID, was) is (ends == "the headless session")


@pytest.mark.parametrize(("shape", "ended"), [
    ("headless", False), ("headless, reconnecting", False), ("headless, away", False),
    ("terminal", False), ("terminal under another id and headless", False), ("nothing", True)])
def test_a_switchs_close_waits_until_what_it_found_has_ended(monkeypatch, shape, ended):
    """The close a team account's switch waits to make ends only with the
    session it found: one its machine still has, reconnecting or away, keeps
    the wait, and so does one nothing holds whose context names a machine
    that has not reported. A later start under the id, or another session
    of the chat with no terminal of then left, ends it."""
    from auth.path_policy import SecurityContext
    from core import placement
    from core.session import chat_rebuild, session_state
    from services.remote import setup_reload
    s = _scene(monkeypatch, shape)
    life = setup_reload._Life(SID, 7, chat_rebuild.live_terminals(s.cid))
    assert setup_reload._ended(s.row, life) is ended
    assert setup_reload._ended({**s.row, "session_id": "a-new-one"}, life) is (not life.terminals)
    if shape == "headless":
        monkeypatch.setattr(setup_reload, "_floor", lambda sid: 8)
        assert setup_reload._ended(s.row, life)
    if shape == "nothing":
        session_state.set_session_security(SID, SecurityContext(
            role="editor", username="", agent="a", is_admin_agent=False,
            placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, machine_id="m-away")))
        try:
            assert not setup_reload._ended(s.row, life)
        finally:
            session_state.cleanup_session_permission_state(SID)


# -- a turn that starts, and a door that must not close under it ----------------------------

def _turn_on(s: Scene) -> None:
    from core.events import stream_pump
    s.mp.setitem(stream_pump._active_pumps, s.cid, SimpleNamespace(
        is_done=False, session_id=SID, chat_id=s.cid, source_type="chat", message_queue=[]))


@pytest.mark.parametrize(("door", "answer"), [
    ("key_turn", "refused 409"), ("key_gives_back", None), ("queued", "deferred"), ("mode_pick", None),
    ("judge", None), ("hold", "busy")])
def test_a_turn_open_on_the_chat_keeps_its_session(monkeypatch, door, answer):
    from core.session import chat_rebuild
    s = _scene(monkeypatch, "headless")
    s.between = lambda: _turn_on(s)
    if door not in ("key_turn", "queued"):
        _turn_on(s)

    async def scenario():
        try:
            return await _ask(door, s)
        except chat_rebuild.ChatBusy:
            return "busy"

    assert _run(scenario()) == answer
    assert s.said() == ""


@pytest.mark.parametrize("door", ["closer", "move", "mode_switch", "implement_plan", "recycle", "deletion",
                                  "offboarded_session", "lane_round"])
def test_a_door_that_stops_a_turn_on_purpose_closes_under_it(monkeypatch, door):
    s = _scene(monkeypatch, "headless")
    _turn_on(s)
    _run(_ask(door, s))
    assert s.said() == "told its machine, record gone, slot back"


@pytest.mark.parametrize("shape", ["two terminals", "terminal and headless"])
@pytest.mark.parametrize("lock", [False, True])
def test_the_idle_check_is_read_before_each_close(monkeypatch, shape, lock):
    """A turn that opens while the first closes keeps the next, and the
    caller is told that one was closed."""
    from core.session import chat_rebuild
    s = _scene(monkeypatch, shape)
    for term in s.terminals.values():
        async def _close(*, reason="closed", term=term):
            term.alive, term.closed = False, reason
            interactive_session._sessions.pop(term.session_id, None)
            _turn_on(s)
        term.close = _close
    with pytest.raises(chat_rebuild.ChatBusy, match="after one of its sessions was closed"):
        _run(chat_rebuild.close_chat_session(s.row, reason="idle", require_idle=True, lock=lock))
    assert sorted(t.closed for t in s.terminals.values()) == (["", "idle"] if len(s.terminals) == 2 else ["idle"])
    assert s.world.holds(SID) is (shape != "two terminals")


def test_the_idle_check_is_read_again_once_the_layers_lock_is_had(monkeypatch):
    """A delivery's turn that opened while the close waited for it."""
    from core.session import chat_rebuild
    s = _scene(monkeypatch, "headless")

    async def scenario():
        async with s.world.layer.session_lock(SID):
            close = asyncio.create_task(chat_rebuild.close_chat_session(
                s.row, reason="x", require_idle=True, lock=True))
            for _ in range(20):
                await asyncio.sleep(0)
            _turn_on(s)
        with pytest.raises(chat_rebuild.ChatBusy):
            await close
    _run(scenario())
    assert s.said() == ""


def test_a_headless_close_that_fails_is_told_once_the_others_were_tried(monkeypatch):
    """The terminal's own id, after the row's."""
    from core.session import chat_rebuild
    s = _scene(monkeypatch, "terminal under another id and headless")
    s.world.put(OTHER, RUNS)
    real = s.world.layer.close_session

    async def _close(sid):
        if sid == SID:
            raise OSError("stuck")
        await real(sid)
    monkeypatch.setattr(s.world.layer, "close_session", _close)
    with pytest.raises(OSError):
        _run(chat_rebuild.close_chat_session(s.row, reason="x", require_idle=False, lock=False))
    assert s.terminals[OTHER].closed == "x" and not s.world.holds(OTHER) and s.world.holds(SID)


def test_a_close_under_the_layers_lock_waits_for_a_delivery(monkeypatch):
    s = _scene(monkeypatch, "headless")

    async def scenario():
        from core.session import chat_rebuild
        sending = asyncio.Event()
        order = []

        async def deliver():
            async with s.world.layer.session_lock(SID):
                order.append("sending")
                await sending.wait()
                order.append("sent")

        async def close():
            await chat_rebuild.close_chat_session(s.row, reason="x", require_idle=False, lock=True)
            order.append("closed")
        a = asyncio.create_task(deliver())
        await asyncio.sleep(0)
        b = asyncio.create_task(close())
        for _ in range(50):
            await asyncio.sleep(0)
        assert s.world.holds(SID)
        sending.set()
        await asyncio.gather(a, b)
        return order

    assert _run(scenario()) == ["sending", "sent", "closed"]


# -- the engine switch ------------------------------------------------------------------------

async def _switch(s: Scene, models=None):
    """The switch past its gates: the chat's process is gone, the new engine is
    allowed. ``models``: the read of the engine's models, a moment between the
    ask and the teardown."""
    from core.config import spender
    from services.engines import engine_resolution
    from services.remote import switch_leftovers
    from storage.agents import agent_store
    from storage.billing import subscription_store
    s.mp.setattr("core.session.visibility.drive_refusal", lambda *a, **k: "")
    s.mp.setattr(agent_store, "get_agent", lambda slug: {"name": slug, "execution_path": "claude-code-cli"})
    s.mp.setattr(agent_store, "_get_execution_paths", lambda rec: ["claude-code-cli", "codex-cli"])
    s.mp.setattr(spender, "can_run", lambda *a, **k: True)
    s.mp.setattr(subscription_store, "list_models", models or (lambda *a, **k: [{"model_id": "m", "enabled": True}]))
    s.mp.setattr(engine_resolution, "model_allowed_on", lambda *a, **k: True)
    s.mp.setattr(switch_leftovers, "record", lambda *a, **k: None)
    conn = s.socket()
    await conn._handle_switch_engine({"execution_path": "codex-cli", "model": "m"})
    return conn


@pytest.mark.parametrize(("shape", "switched", "said"), [
    ("nothing", True, "slot back"),
    ("headless, ended", True, "told its machine, record gone, slot back"),
    ("headless, away", True, "record gone, slot back"),
    ("headless", False, ""),
    ("headless, reconnecting", False, ""),
    ("terminal", False, ""),
])
def test_the_engine_switch_ends_what_a_dead_session_left(monkeypatch, shape, switched, said):
    """A live chat keeps its engine. A dead one's record goes, whatever its
    link, and its slot is given back when nobody holds the id any more."""
    from storage import database as task_store
    s = _scene(monkeypatch, shape)
    conn = _run(_switch(s))
    assert ("engine_switched" in doors.types(conn)) is switched
    assert s.said() == said
    row = task_store.get_chat(s.cid)
    assert (row["execution_path"] == "codex-cli") is switched and (row["session_id"] is None) is switched
    assert conn.session_id == (None if switched else SID)


def test_the_engine_switch_drops_the_cards_and_badges_of_the_old_session(monkeypatch):
    from core.events.stream_pump import _pending_permissions
    s = _scene(monkeypatch, "nothing")
    cleared = []
    s.mp.setattr("ws.dashboard_dispatch.clear_session_liveness",
                 lambda sid, *, reason="": cleared.append((sid, reason)))
    s.mp.setitem(_pending_permissions, SID, {"request_id": "r"})
    _run(_switch(s))
    assert cleared == [(SID, "engine_switch")] and SID not in _pending_permissions


@pytest.mark.parametrize("starter", ["claim", "pump"])
def test_a_starter_that_comes_during_the_switchs_teardown_wins(monkeypatch, starter):
    """Read again right before the row is written: the switch gives way to
    what read the old engine meanwhile."""
    from core.events import input_queue, stream_pump
    from core.session import chat_rebuild
    from storage import database as task_store
    s = _scene(monkeypatch, "nothing")

    async def meanwhile(chat, **kw):
        if starter == "claim":
            assert (await input_queue.loaded(s.cid)).try_claim() is not None
        else:
            s.mp.setitem(stream_pump._active_pumps, s.cid, SimpleNamespace(is_done=False, session_id=SID))
        return False

    s.mp.setattr(chat_rebuild, "close_chat_session", meanwhile)
    conn = _run(_switch(s))
    assert doors.frame(conn, "switch_engine_denied")["message"].startswith("The chat changed while switching")
    assert task_store.get_chat(s.cid)["session_id"] == SID


def test_a_starter_that_comes_before_the_switchs_teardown_keeps_its_session(monkeypatch):
    """It came while the switch read the engine's models: the hold, read once
    every check passed, sees its turn, so its session is not closed under it
    and the switch gives way."""
    from core.events import stream_pump
    from storage import database as task_store
    s = _scene(monkeypatch, "nothing")

    def models(*_a, **_kw):
        s.world.put(SID, RUNS)
        s.mp.setitem(stream_pump._active_pumps, s.cid,
                     SimpleNamespace(is_done=False, session_id=SID, _permission_active=None))
        return [{"model_id": "m", "enabled": True}]

    conn = _run(_switch(s, models))
    assert doors.frame(conn, "switch_engine_denied")["message"] == \
        "Finish or stop the current turn before switching engines."
    assert s.world.holds(SID) and s.world.links.closes() == []
    assert task_store.get_chat(s.cid)["execution_path"] == "claude-code-cli"


def test_a_starter_during_the_switchs_last_look_keeps_its_session(monkeypatch):
    """It came while the switch asked whether the chat's process lives, the
    hold's last await: the look right before the close sees it, and nothing
    is closed under its turn."""
    from core.events import input_queue
    from storage import database as task_store
    s = _scene(monkeypatch, "nothing")
    s.world.put(SID, RUNS)

    async def _alive(_chat):
        assert (await input_queue.loaded(s.cid)).try_claim("someone") is not None
        return False
    s.mp.setattr("ws.dashboard.chat_process_alive", _alive)
    conn = _run(_switch(s))
    assert doors.frame(conn, "switch_engine_denied")["message"] == "The chat changed while switching. Try again."
    assert s.world.holds(SID) and s.world.links.closes() == []
    assert task_store.get_chat(s.cid)["execution_path"] == "claude-code-cli"


def test_a_card_of_a_dead_session_neither_holds_the_switch_nor_outlives_it(monkeypatch):
    """Its wait ends as refused, so no card is left that cannot be answered."""
    from core.session import session_state
    s = _scene(monkeypatch, "nothing")

    async def scenario():
        session_state.open_permission_wait("req-switch", SID)
        wait = asyncio.create_task(session_state.wait_for_permission("req-switch", SID, timeout=30))
        assert session_state.has_pending_prompt(SID)
        conn = await _switch(s)
        return conn, await asyncio.wait_for(wait, 5)

    conn, approved = _run(scenario())
    assert "engine_switched" in doors.types(conn) and approved is False
    assert not session_state.has_pending_prompt(SID)


# -- the session routes -------------------------------------------------------------------------

def _route(s: Scene, call: str = "close_session_endpoint"):
    from api.sessions import sessions

    async def _ok(*_a):
        return None
    s.mp.setattr(sessions, "verify_session_match_async", _ok)
    return getattr(sessions, call)(SID, authorization="x")


@pytest.mark.parametrize("shape", SHAPES)
def test_the_close_route_deletes_no_chat_and_no_history(monkeypatch, shape):
    from storage import database as task_store
    s = _scene(monkeypatch, shape)
    task_store.add_chat_message(s.cid, "user", "hello")
    before = task_store.get_chat(s.cid)
    _run(_route(s))
    after = task_store.get_chat(s.cid)
    assert after["session_id"] == before["session_id"] == SID and not after["last_turn_aborted"]
    assert [m["content"] for m in task_store.get_chat_messages(s.cid)] == ["hello"]


@pytest.mark.parametrize("shape", ["headless", "headless, away"])
def test_a_turn_on_the_closed_session_ends_as_a_stop_ends_it(monkeypatch, shape):
    """The row says so first, what waited goes back to its authors, no check
    judges it, the producer ends, and only then the session goes."""
    from core.events import input_queue, stream_pump
    from core.session import session_events
    from storage import database as task_store
    s = _scene(monkeypatch, shape)
    returned, order = [], []
    s.mp.setattr(input_queue, "return_soon", lambda cid, reason: returned.append((cid, reason)))

    async def scenario():
        began = time.monotonic()

        async def produce():
            try:
                await asyncio.Event().wait()
            finally:
                order.append(("reply ends", bool(task_store.get_chat(s.cid)["last_turn_aborted"]),
                              session_events.stopped_since(SID, began), s.world.holds(SID)))

        pump = stream_pump.ChatStreamPump(s.cid, SID, asyncio.create_task(produce()), asyncio.Queue(), None)
        s.mp.setitem(stream_pump._active_pumps, s.cid, pump)
        await asyncio.sleep(0)
        answer = await _route(s)
        await asyncio.wait({pump.producer}, timeout=5)
        return answer, pump

    answer, pump = _run(scenario())
    assert answer["status"] == "closed" and pump.stopped and pump.producer.cancelled()
    assert order == [("reply ends", True, True, True)] and returned == [(s.cid, "stopped")]
    row = task_store.get_chat(s.cid)
    assert row["last_turn_aborted"] and not row["last_abort_graceful"]
    assert s.said() == ("told its machine, record gone, slot back" if shape == "headless" else "record gone, slot back")


def test_a_close_goes_on_when_the_one_who_asked_for_it_is_gone(monkeypatch):
    """The session's own process may be the one that asks, and ends by it."""
    from core import background
    s = _scene(monkeypatch, "headless")
    real = s.world.layer.close_session
    begun, go_on = asyncio.Event(), asyncio.Event()

    async def _slow(sid):
        begun.set()
        await go_on.wait()
        await real(sid)
    s.mp.setattr(s.world.layer, "close_session", _slow)

    async def scenario():
        request = asyncio.create_task(_route(s))
        await begun.wait()
        request.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await request
        assert s.said() == ""
        go_on.set()
        await asyncio.gather(*[t for t in background.running("sessions") if t.get_name() == "sessions:close"])

    _run(scenario())
    assert s.said() == "told its machine, record gone, slot back"


def test_a_pre_warm_closed_by_the_route_is_handed_to_no_warm_up(monkeypatch):
    """Claimed before the close begins: a warm-up during the close's waits
    finds no pre-warm to take."""
    from core.session import chat_rebuild, prewarm_session_registry as prewarm
    s = _scene(monkeypatch, "headless")
    s.mp.setitem(prewarm._entries, SID, SimpleNamespace(user_sub=doors.OWNER, agent=doors.AGENT))
    real, offered = chat_rebuild.close_chat_session, []

    async def _close(chat, **kw):
        offered.append(SID in prewarm._entries)
        return await real(chat, **kw)
    s.mp.setattr(chat_rebuild, "close_chat_session", _close)
    assert _run(_route(s))["status"] == "closed"
    assert offered == [False] and SID not in prewarm._entries


@pytest.mark.parametrize(("call", "word"), [("close_session_endpoint", "closed")])
def test_the_routes_end_a_session_the_proxy_holds(monkeypatch, call, word):
    """The whole close of the layer that holds it: its tools, its context,
    its seat and its slot."""
    from api.sessions import sessions
    from core.layers.direct import layer as direct_layer, session as direct_session
    from core.session import session_manager, session_state
    from services.engines import subscription_pool
    world = doors.install(monkeypatch)
    for name in ("owns_session", "close_session"):      # the real layer's, over its own table
        monkeypatch.setattr(world.direct.layer, name,
                            getattr(direct_layer.DirectLLMExecutionLayer, name).__get__(world.direct.layer))
    seats = []
    monkeypatch.setattr(subscription_pool, "release_subscription", seats.append)

    async def _ok(*_a):
        return None

    async def _tools(_sid):
        return None
    monkeypatch.setattr(sessions, "verify_session_match_async", _ok)
    monkeypatch.setattr(direct_session.mcp_pool, "close_session", _tools)
    monkeypatch.setitem(direct_session._direct_sessions, SID, SimpleNamespace(life=None, mcp_manager=None))
    monkeypatch.setitem(session_state._session_modes, SID, "ask")
    assert session_manager.live_session(SID) is not None
    assert _run(getattr(sessions, call)(SID, authorization="x"))["status"] == word
    assert SID not in direct_session._direct_sessions
    assert SID not in session_state._session_modes and seats == [SID] and world.slots.released == [SID]
    assert _run(getattr(sessions, call)(SID, authorization="x"))["status"] == "not_found"


# -- a deletion's second look ----------------------------------------------------------------------

def test_a_session_bound_while_the_chat_was_being_deleted_goes_with_it(monkeypatch):
    """A start that bound its session after the caller read the row."""
    from services.agents import chat_removal
    from storage import database as task_store
    s = _scene(monkeypatch, "headless")
    s.world.put("sid-late", RUNS)
    stale = dict(s.row)
    task_store.update_chat(s.cid, session_id="sid-late")
    _run(chat_removal.remove_chat(stale))
    assert s.world.links.closes() == [SID, "sid-late"]
    assert not s.world.holds("sid-late") and not s.world.holds(SID)


def test_a_terminal_that_will_not_close_is_tried_again_and_left(monkeypatch):
    from services.agents import chat_removal
    s = _scene(monkeypatch, "terminal")
    tries = []

    async def _close(*, reason="closed"):
        tries.append(reason)
        raise OSError("stuck")
    s.terminals[SID].close = _close
    _run(chat_removal._close_live(s.row))
    assert tries == ["chat_deleted"] * 4


def test_a_terminal_closed_by_its_id_is_closed_once(monkeypatch):
    """One that is ending is no live terminal of the chat and is still
    registered: it is closed, and not again at the next read."""
    from core.session import chat_rebuild
    s = _scene(monkeypatch, "terminal")
    t, closes = s.terminals[SID], []
    t.alive = False

    async def _close(*, reason="closed"):
        closes.append(reason)
    t.close = _close
    assert _run(chat_rebuild.close_chat_session(
        s.row, reason="taken_over", require_idle=False, lock=False, terminals_only=True, terminal_by_id=True))
    assert closes == ["taken_over"]


def test_what_nobody_holds_is_given_back(monkeypatch):
    """A pre-warm a pool dropped, a victim that ended by itself."""
    from core.session import session_manager, session_state
    from services.engines import subscription_pool
    world = doors.install(monkeypatch)
    seats = []
    monkeypatch.setattr(subscription_pool, "release_subscription", seats.append)
    with contextlib.suppress(KeyError):
        session_state._session_modes.pop(SID)
    monkeypatch.setitem(session_state._session_modes, SID, "ask")
    session_manager.release_unheld(SID)
    assert SID not in session_state._session_modes and seats == [SID] and world.slots.released == [SID]


# -- the one stop before a close -----------------------------------------------------------------

def _stopping_pump(monkeypatch, steps: list[str]):
    """A turn that runs on SID, its cards, its row's flags and its engine, each
    step written down in order."""
    from core.events import chat_writer
    from core.events.stream_pump import _active_pumps
    from core.session import session_manager, session_state
    from services.agents import offboarding_sessions

    class _Pump:
        chat_id, session_id, is_done = "chat-stop", SID, False

        def __init__(self):
            self._task = asyncio.get_running_loop().create_future()

    pump = _Pump()
    _active_pumps[pump.chat_id] = pump
    monkeypatch.setattr(session_state, "resolve_session_permissions",
                        lambda sid, approved=False: steps.append("cards denied"))

    async def _submit(_cid, _job, **_kw):
        steps.append("row says stopped")
    monkeypatch.setattr(chat_writer, "submit", _submit)

    def _stop(sid, *, queue_reason, by=""):
        steps.append(f"turn stopped, queue {queue_reason}, by {by}")
        pump._task.set_result(None)
    monkeypatch.setattr(offboarding_sessions, "stop_turn", _stop)

    class _Layer:
        async def abort(self, sid):
            steps.append("engine interrupted")
    monkeypatch.setattr(session_manager, "find_layer_for_session", lambda sid: _Layer())
    return pump


def test_the_close_route_stops_through_the_one_stop(monkeypatch):
    """The cards first, and again with the abort: one the engine raised while
    the row took the stop is denied too. Then the engine, then the close."""
    from api.sessions import sessions as sessions_api
    from core.events.stream_pump import _active_pumps
    from core.session import chat_rebuild, prewarm_session_registry, session_manager
    steps: list[str] = []

    async def scenario():
        pump = _stopping_pump(monkeypatch, steps)
        monkeypatch.setattr(session_manager, "live_session", lambda sid: object())

        async def _claim(sid):
            steps.append("pre-warm claimed")

        async def _close(chat, **kw):
            steps.append(f"closed ({kw['reason']})")
            return True
        monkeypatch.setattr(prewarm_session_registry, "claim", _claim)
        monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)
        try:
            assert await sessions_api._end(SID) is True
        finally:
            _active_pumps.pop(pump.chat_id, None)
    asyncio.run(scenario())
    assert steps == ["cards denied", "row says stopped", "cards denied", "turn stopped, queue stopped, by platform",
                     "engine interrupted", "pre-warm claimed", "closed (close route)"]
