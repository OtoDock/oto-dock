"""What each door that puts a socket on a chat does to the socket's fields.

The socket stands on chat A with every field set: a session, a layer, a
terminal's viewer, a promised attach, what a resume snapshotted, picks that
wait for a session, a plan, and control requests that wait for the end of a
turn. Written down per door: what each field holds once the socket is on
chat B, on A again, or on none.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace

import pytest

from tests import _session_doors as doors
from ws import dashboard_bind


class Layer:
    """A chat's layer, which holds no session."""

    def __init__(self, of: str):
        self.name = f"the layer of {of}"

    async def is_session_alive(self, _sid):
        return False

    async def wait_session_reconnect(self, _sid, **_kw):
        return False

    def is_session_grace_held(self, _sid):
        return False


class Scene:
    def __init__(self, monkeypatch, *, made_for: str = "A"):
        import config
        from core.session import session_manager
        from ws import dashboard, dashboard_warmup
        self.mp = monkeypatch
        self.world = doors.install(monkeypatch)
        self.rows = {"A": doors.chat_row(session_id="sid-a"),
                     "B": doors.chat_row(agent=doors.AGENT + "-b", session_id="sid-b")}
        self.ids = {v["id"]: k for k, v in self.rows.items()}
        conn = self.conn = doors.socket(self.world, chat_id=self.cid("A"), session_id="sid-a", layer=Layer("A"))
        conn.user_agents = [doors.AGENT, doors.AGENT + "-b"]
        conn.agent_roles = dict.fromkeys(conn.user_agents, "manager")
        conn._pty_viewer_sid = "sid-a"
        conn.promised_pump_chat = self.cid("A")
        conn._resume_live = {self.cid("A"): ("rows", "live")}
        conn._resume_cards = SimpleNamespace(of="A")
        conn.deferred_model, conn.deferred_mode = "model-picked", "plan"
        conn.deferred_for = self.cid(made_for) if made_for else ""
        conn.chat_plan_filename, conn.implementing_plan = "plan-a.md", "plan-a.md"
        conn.pending_control_requests = [dashboard_bind.ControlRequest(
            self.cid("A"), "sid-a", "set_model", {"model": "model-a"})]
        conn._view_only = True

        async def _text(text):
            conn.sent.append({"type": "chat_history"})
            return True
        conn._send_text = _text

        def _layer(_sub, agent, chat, **_kw):
            return "manager", Layer(self.ids[chat["id"]])
        monkeypatch.setattr(dashboard, "_role_and_layer", _layer)
        monkeypatch.setattr(session_manager, "no_compute_for", lambda *a, **k: False)
        monkeypatch.setattr(config, "get_cli_model", lambda *a, **k: "test-model")
        monkeypatch.setattr(dashboard_warmup, "layer_for_chat",
                            lambda agent, chat, **k: _layer("", agent, chat)[1])

    def cid(self, which: str) -> str:
        return self.rows[which]["id"]

    def plan(self, which: str):
        from ws import dashboard_warmup
        return dashboard_warmup._WarmupPlan(
            agent=self.rows[which]["agent"] if which else doors.AGENT, msg={}, requested_model="", requested_exec_mode="",
            requested_theme="", warmup_role="manager", effective_exec_path="claude-code-cli", permission_mode="ask",
            cid=self.cid(which) if which else None, pw_task=None)

    def after(self) -> dict[str, str]:
        c = self.conn

        def of(chat_id):
            return self.ids.get(chat_id, "new" if chat_id else "none")
        return {
            "chat": of(c.chat_id),
            "agent": {doors.AGENT: "A", doors.AGENT + "-b": "B"}.get(c.agent_name, c.agent_name),
            "session": {"sid-a": "A", "sid-b": "B"}.get(c.session_id, c.session_id or "none"),
            "layer": getattr(c.layer, "name", "none").replace("the layer of ", ""),
            "viewer": "gone" if c.detached else "A",
            "promise": of(c.promised_pump_chat),
            "resume": f"{'rows' if c._resume_live else '-'} {'cards' if c._resume_cards else '-'}",
            "picks": f"{c.deferred_model or '-'} {c.deferred_mode or '-'}",
            "plan": c.chat_plan_filename or "-",
            "implementing": c.implementing_plan or "-",
            "requests": str(len(c.pending_control_requests)),
            "view only": str(c._view_only),
        }


# -- the doors ------------------------------------------------------------------------------------

async def resume(s: Scene, to: str):
    await s.conn._handle_resume_chat({"chat_id": s.cid(to)})


async def resume_warming(s: Scene, to: str):
    """A resume that finds the chat's warm-up running."""
    from core.session import warmup_registry

    async def _attach(_cid, _send):
        return None
    s.mp.setattr(warmup_registry, "get", lambda cid: SimpleNamespace(event_history=[]))
    s.mp.setattr(warmup_registry, "attach_listener", _attach)
    await s.conn._handle_resume_chat({"chat_id": s.cid(to)})


async def resume_call(s: Scene, to: str):
    """A resume of a chat a call drives."""
    from services.phone import call_chats
    from ws import dashboard_chat_support
    s.mp.setitem(dashboard_chat_support._chat_owner_cache, s.cid(to), (doors.OWNER, s.rows[to]["agent"], "phone", ""))
    call_chats.hold(s.cid(to), "sid-call")
    try:
        await s.conn._handle_resume_chat({"chat_id": s.cid(to)})
    finally:
        call_chats.release(s.cid(to), "sid-call")


async def onto(s: Scene, to: str):
    """A message that waits behind a hand-over."""
    await dashboard_bind.onto_chat(s.conn, s.rows[to])


async def warm(s: Scene, to: str):
    await s.conn._warm_existing_chat(s.plan(to))


async def warm_denied(s: Scene, to: str):
    from ws import dashboard
    s.mp.setattr(dashboard, "_rewarm_chat_allowed", lambda *a, **k: False)
    await s.conn._warm_existing_chat(s.plan(to))


async def warm_new(s: Scene, _to: str):
    await s.conn._warm_existing_chat(s.plan(""))


async def mint(s: Scene, _to: str):
    """The new chat's row, after ``warm_new``."""
    from ws import dashboard_chat_move

    async def _placed(*_a, **_kw):
        return ("", "", "")
    s.mp.setattr(dashboard_chat_move, "place_new_chat", _placed)
    p = s.plan("")
    await s.conn._warm_existing_chat(p)
    await s.conn._warm_mint_chat(p)


async def leave(s: Scene, _to: str):
    await s.conn._on_leave_chat({})


async def send(s: Scene, to: str):
    """A message on a socket that lost its chat (a new socket after a drop)."""
    async def _stop(*_a, **_kw):
        raise doors.Reached
    s.conn.chat_id = None
    s.conn._handle_claimed_chat = _stop
    await s.conn._handle_chat({"text": "hi", "chat_id": s.cid(to)})


async def deleted(s: Scene, _to: str):
    """The chat is deleted under its turn's view."""
    from core.events import input_queue, stream_pump
    cid = s.conn.chat_id
    pump = SimpleNamespace(is_done=False, source_type="chat", chat_id=cid, session_id="sid-a", message_queue=[])
    s.mp.setitem(stream_pump._active_pumps, cid, pump)

    async def _streamed(_pump):
        s.mp.setattr(input_queue, "deleting", lambda c: c == cid)
        return {}
    s.conn._stream_via_pump = _streamed
    s.conn._take_artifact_leftover = s.conn._cancel_artifacts = lambda *a, **k: None
    await s.conn._enter_pump_loop()


DOORS = {f.__name__: f for f in (
    resume, resume_warming, resume_call, onto, warm, warm_denied, warm_new, mint, leave, send, deleted)}


def _go(door: str, s: Scene, to: str) -> dict[str, str]:
    async def scenario():
        with contextlib.suppress(doors.Reached):
            await DOORS[door](s, to)
    asyncio.run(scenario())
    return s.after()


# -- what each door leaves -----------------------------------------------------------------------------
#
# A field a door is not listed with holds what it held before. One place
# writes them all (``ws/dashboard_bind.py``).

#: What belonged to the chat left goes: its terminal's viewer, the promise,
#: the snapshot of a resume, the plan, the requests that waited.
_LEFT = {"viewer": "gone", "promise": "none", "resume": "- -", "plan": "-", "implementing": "-", "requests": "0"}
#: A resume clears these before its gate, whatever the gate says.
_RESETS = {"viewer": "gone", "promise": "none", "resume": "- -"}
_ON_B = {"chat": "B", "agent": "B", "session": "none", "layer": "B", "picks": "- -", **_LEFT}
_OFF = {"chat": "none", "session": "none", **_LEFT}

BOUND: dict[tuple[str, str], dict[str, str]] = {
    ("resume", "B"): {**_ON_B, "view only": "False"},
    ("resume", "A"): {"session": "none", **_RESETS, "view only": "False"},
    ("resume_warming", "B"): {**_ON_B, "view only": "False"},
    ("resume_warming", "A"): {"session": "none", **_RESETS, "view only": "False"},
    # A call drives the chat: on the same chat the socket keeps its session.
    ("resume_call", "B"): _ON_B,
    ("resume_call", "A"): _RESETS,
    ("onto", "B"): _ON_B,
    ("onto", "A"): {"session": "none"},
    ("warm", "B"): _ON_B,
    ("warm", "A"): {},
    ("warm_denied", "B"): _OFF,
    ("warm_denied", "A"): _OFF,
    # A new chat: the layer stays A's until the start names its own.
    ("warm_new", "B"): _OFF,
    ("mint", "B"): {"chat": "new", "session": "none", **_LEFT, "picks": "- -"},
    ("leave", "B"): {**_OFF, "view only": "False"},
    # A socket that lost its chat: nothing of before stays but what is this chat's.
    ("send", "B"): _ON_B,
    ("send", "A"): {"session": "none", **_LEFT, "requests": "1"},
    ("deleted", "B"): _OFF,
}

STOOD = {"chat": "A", "agent": "A", "session": "A", "layer": "A", "viewer": "A", "promise": "A",
         "resume": "rows cards", "picks": "model-picked plan", "plan": "plan-a.md", "implementing": "plan-a.md",
         "requests": "1", "view only": "True"}


@pytest.mark.parametrize(("door", "to"), BOUND)
def test_what_a_door_leaves_on_the_socket(monkeypatch, door, to):
    s = Scene(monkeypatch)
    assert s.after() == STOOD
    assert _go(door, s, to) == {**STOOD, **BOUND[door, to]}


def test_every_door_is_in_the_table():
    assert {door for door, _to in BOUND} == set(DOORS)


# -- a pick that waits for a session --------------------------------------------------------------------------

_PICKED = "model-picked plan"


@pytest.mark.parametrize(("door", "made_for", "left"), [
    # Bound to B: a pick made for B waits for its next start. One made for
    # another chat, or on the new-chat page, goes.
    *((door, made_for, _PICKED if made_for == "B" else "- -")
      for door in ("resume", "resume_call", "resume_warming", "onto", "warm", "send") for made_for in ("A", "B", "")),
    # The mint takes the new-chat page's alone, as it is now.
    ("mint", "", "- -"), ("mint", "A", "- -"), ("mint", "B", "- -"),
    ("warm_new", "", _PICKED), ("leave", "", _PICKED),
])
def test_a_pick_that_waits_for_a_session(monkeypatch, door, made_for, left):
    s = Scene(monkeypatch, made_for=made_for)
    assert _go(door, s, "B")["picks"] == left


# -- the plan a chat's turns write -------------------------------------------------------------------------------

@pytest.mark.parametrize("on", ["", "plan-a.md"])
def test_the_plan_of_the_chat_a_resume_shows(monkeypatch, on):
    """The chat's own newest, whatever the socket held of another."""
    from storage.chat import db_chat_plans
    s = Scene(monkeypatch)
    s.conn.chat_plan_filename = on
    db_chat_plans.add_chat_plan(s.cid("B"), "plan-b.md", "what will be done")
    assert _go("resume", s, "B")["plan"] == "plan-b.md"


# -- a request to the engine that waits for the end of a turn ---------------------------------------------------

class Engine(Layer):
    """A layer whose session takes control requests and writes them down."""

    def __init__(self):
        super().__init__("B")
        self.given, self.lock = [], asyncio.Lock()

    def capabilities_for(self, _sid):
        return SimpleNamespace(control_commands=["set_permission_mode", "set_model"],
                               supports_control_commands=True, name="engine")

    def session_lock(self, _sid):
        return self.lock

    async def send_control_request(self, sid, subtype, **kw):
        self.given.append((sid, subtype, kw))


def _waiting(s: Scene, which: str, model: str):
    return dashboard_bind.ControlRequest(s.cid(which), f"sid-{which.lower()}", "set_model", {"model": model})


def test_a_request_made_on_one_chat_is_never_given_to_anothers_session(monkeypatch):
    """At the end of a turn the socket's own chat's go out. Another chat's
    model is owed to that chat's session."""
    s = Scene(monkeypatch)

    async def scenario():
        s.conn.layer = Engine()
        s.conn.chat_id, s.conn.session_id = s.cid("B"), "sid-b"
        s.conn.pending_control_requests.append(_waiting(s, "B", "model-b"))
        await s.conn._flush_pending_control_requests()
        return s.conn.layer.given
    assert asyncio.run(scenario()) == [("sid-b", "set_model", {"model": "model-b"})]
    assert s.conn.pending_control_requests == []
    assert dashboard_bind.take_owed_engine_model("sid-a") == "model-a"


@pytest.mark.parametrize(("left_for", "kept", "owed"), [("A", "A", ""), ("B", "", "m"), ("", "", "m")])
def test_the_requests_of_a_chat_the_socket_leaves(monkeypatch, left_for, kept, owed):
    """A switch of chat (``left_for``), a Stop and a socket's end (none):
    what waited for the end of the turn is owed to its session, the last
    pick winning."""
    s = Scene(monkeypatch)
    s.conn.pending_control_requests.append(dashboard_bind.ControlRequest(
        s.cid("A"), "sid-a", "set_model", {"model": "m"}))
    dashboard_bind.leave_requests(s.conn, s.cid(left_for) if left_for else None)
    assert [r.subtype for r in s.conn.pending_control_requests] == (
        ["set_model", "set_model"] if kept else [])
    assert dashboard_bind.take_owed_engine_model("sid-a") == owed


def test_a_request_names_the_chat_it_was_made_on(monkeypatch):
    s = Scene(monkeypatch)
    s.conn.pending_control_requests.clear()
    dashboard_bind.queue_request(s.conn, "set_model", model="m")
    assert s.conn.pending_control_requests == [dashboard_bind.ControlRequest(
        s.cid("A"), "sid-a", "set_model", {"model": "m"})]
    assert dashboard_bind.take_requests(s.conn, s.cid("B")) == []
    assert len(dashboard_bind.take_requests(s.conn, s.cid("A"))) == 1 and s.conn.pending_control_requests == []


@pytest.mark.parametrize("missing", ["session", "layer"])
def test_with_no_session_the_requests_are_dropped(monkeypatch, missing):
    s = Scene(monkeypatch)
    if missing == "session":
        s.conn.session_id = None
    else:
        s.conn.layer = None
    asyncio.run(s.conn._flush_pending_control_requests())
    assert s.conn.pending_control_requests == []


@pytest.mark.parametrize("frame", [{"type": "resume_chat"}, {"type": "leave_chat"}, {"type": "warmup"}])
def test_leaving_a_turn_owes_the_model_that_waited_for_its_end(monkeypatch, frame):
    """To the session of the chat left, which takes it at its next turn."""
    s = Scene(monkeypatch)
    left = []

    async def _holds():
        return True

    async def scenario():
        s.conn._session_still_holds = _holds
        result: dict = {}
        ended = await s.conn._stream_client_message(
            SimpleNamespace(result=lambda: json.dumps({**frame, "chat_id": s.cid("B")})),
            SimpleNamespace(detach=left.append, chat_id=s.cid("A"), session_id="sid-a"), "viewer", None, result)
        return ended, result
    ended, result = asyncio.run(scenario())
    assert ended and result["detached"] and result["resume_msg"]["type"] == frame["type"]
    assert left == ["viewer"] and s.conn.pending_control_requests == []
    assert dashboard_bind.take_owed_engine_model("sid-a") == "model-a"


# -- what a bind never reads back --------------------------------------------------------------------------------

@pytest.mark.parametrize("to", ["B", "A"])
def test_a_warm_up_of_this_socket_that_ends_during_a_hand_over_keeps_its_layer(monkeypatch, to):
    """The layer is read off the loop, and a warm-up of this socket's own may
    adopt its session meanwhile: the layer is its."""
    from ws import dashboard
    s = Scene(monkeypatch)
    adopted = Layer("the warm-up")
    real = dashboard_bind.run_db

    async def _run_db(fn, *a, **kw):
        got = await real(fn, *a, **kw)
        if fn is dashboard._role_and_layer:
            s.conn.session_id, s.conn.layer = "sid-adopted", adopted
        return got
    monkeypatch.setattr(dashboard_bind, "run_db", _run_db)
    asyncio.run(dashboard_bind.onto_chat(s.conn, s.rows[to]))
    assert (s.conn.session_id, s.conn.layer) == ("sid-adopted", adopted)


def test_a_resume_that_is_refused_moves_nobody(monkeypatch):
    """The resets before the gate stay: the promise, the snapshot, the viewer."""
    s = Scene(monkeypatch)
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda *a, **k: False)
    assert _go("resume", s, "B") == {**STOOD, **_RESETS}
    assert doors.types(s.conn) == ["error"]


def test_an_owed_model_gives_way_to_a_later_choice_on_the_row(monkeypatch):
    """The engine takes an owed model at the next send only while the chat's
    row still names it."""
    given = []

    class _Layer:
        def capabilities_for(self, _sid):
            return SimpleNamespace(control_commands=["set_model"], supports_control_commands=True)

        async def change_model(self, sid, model):
            given.append((sid, model))

    rows = {"c-1": {"model": "model-b"}, "c-2": {"model": "model-a"}}

    async def _run_db(fn, chat_id, *a, **k):
        return rows.get(chat_id)
    monkeypatch.setattr(dashboard_bind, "run_db", _run_db)
    dashboard_bind.owe_engine_model("sid-1", "model-a")
    asyncio.run(dashboard_bind.apply_owed_model(_Layer(), "sid-1", "c-1"))
    dashboard_bind.owe_engine_model("sid-2", "model-a")
    asyncio.run(dashboard_bind.apply_owed_model(_Layer(), "sid-2", "c-2"))
    assert given == [("sid-2", "model-a")]
    assert dashboard_bind.take_owed_engine_model("sid-1") == ""
