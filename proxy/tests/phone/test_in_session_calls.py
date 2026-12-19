"""Outbound calls that run inside the caller's chat: the grant and the
eligibility (``services/phone/in_session_calls.py``), the relay's body and
its poll refusal, and the attach on ``/ws/phone`` that runs the call as one
long-lived pump on the chat's session (``ws/phone_attach.py``)."""

from __future__ import annotations

import asyncio

import pytest

from core.events.common_events import (
    DONE,
    ERROR,
    PRODUCER_DONE,
    QUEUE_TURN,
    CommonEvent,
)
from services.phone import call_control, in_session_calls, phone_config
from tests.conftest import live_session_token
from tests.phone.test_phone_relay import (  # noqa: F401
    AGENT,
    _FakeResponse,
    _post,
    _route,
    _user,
    fake_daemon,
    relay_app,
)
from tests.phone.test_ws_phone_turns import _run_handler, phone_ws_env  # noqa: F401
from ws import phone_attach

SID = "6f1c2d3e-4b5a-4c6d-8e9f-0a1b2c3d4e5f"
CHAT = "chat-in-session"


@pytest.fixture(autouse=True)
def _clean_registries():
    in_session_calls.reset()
    phone_attach.reset()
    yield
    in_session_calls.reset()
    phone_attach.reset()


@pytest.fixture
def daemon_in_session(monkeypatch):
    """A connected daemon that advertises in-session calls."""
    marker = object()
    phone_config.set_management_capabilities(marker, {"in_session_calls": True, "call_control": True})
    yield marker
    phone_config.clear_management_capabilities(marker)


# ---------------------------------------------------------------------------
# the grant
# ---------------------------------------------------------------------------

def test_a_grant_is_one_per_chat_claimed_by_its_agent_and_session():
    g = in_session_calls.mint(session_id=SID, chat_id=CHAT, agent="a", user_sub="u")
    with pytest.raises(ValueError, match="already running"):
        in_session_calls.mint(session_id=SID, chat_id=CHAT, agent="a", user_sub="u")
    assert in_session_calls.claim(g, agent="b", session_id=SID) is None
    assert in_session_calls.claim(g, agent="a", session_id="other") is None
    assert in_session_calls.claim("nope", agent="a", session_id=SID) is None
    rec = in_session_calls.claim(g, agent="a", session_id=SID)
    assert rec is not None and rec.chat_id == CHAT and rec.claimed
    assert in_session_calls.claim(g, agent="a", session_id=SID) is rec     # a reconnect
    in_session_calls.release(g)
    assert in_session_calls.live_for_chat(CHAT) is None
    assert in_session_calls.claim(g, agent="a", session_id=SID) is None


def test_an_unclaimed_grant_expires(monkeypatch):
    g = in_session_calls.mint(session_id=SID, chat_id=CHAT, agent="a", user_sub="u")
    rec = in_session_calls._grants[g]
    rec.created -= in_session_calls.GRANT_TTL_S + 1
    assert in_session_calls.claim(g, agent="a", session_id=SID) is None
    assert in_session_calls.live_for_chat(CHAT) is None
    # A claimed grant lives until released.
    g2 = in_session_calls.mint(session_id=SID, chat_id=CHAT, agent="a", user_sub="u")
    in_session_calls.claim(g2, agent="a", session_id=SID)
    in_session_calls._grants[g2].created -= in_session_calls.GRANT_TTL_S + 1
    assert in_session_calls.claim(g2, agent="a", session_id=SID) is not None


# ---------------------------------------------------------------------------
# the eligibility
# ---------------------------------------------------------------------------

def _chat(chat_id, owner, *, session_id, agent=AGENT, source_type="chat"):
    from storage import database as task_store
    task_store.create_chat(chat_id, owner, agent, "auto", model="m",
                           execution_path="direct-llm", source_type=source_type)
    task_store.update_chat(chat_id, session_id=session_id)


def _user_route(tied):
    return {"id": "r-x", "direction": "outbound", "agent": AGENT, "enabled": True,
            "identity_mode": "user", "identity_user_sub": tied}


def _eligible(**kw):
    return asyncio.run(in_session_calls.eligible_chat(**kw))


def test_eligibility_needs_the_tied_users_own_dashboard_chat(temp_db, daemon_in_session, monkeypatch):
    tied = _user("tied-e", "editor")
    _chat(CHAT, tied, session_id=SID)
    base = dict(sid=SID, agent=AGENT, user_sub=tied, route=_user_route(tied))
    assert _eligible(**base) == (CHAT, "")
    assert _eligible(**{**base, "route": {**_user_route(tied), "identity_mode": "caller"}})[0] == ""
    assert _eligible(**{**base, "route": _user_route("someone-else")})[0] == ""
    assert _eligible(**{**base, "user_sub": ""})[0] == ""
    assert _eligible(**{**base, "sid": "unknown-sid"})[0] == ""
    other = _user("other-e", "editor")
    _chat("chat-other", other, session_id="sid-other")
    assert _eligible(**{**base, "sid": "sid-other"})[1] == "not the caller's own chat"
    _chat("chat-task", tied, session_id="sid-task", source_type="task")
    assert "task" in _eligible(**{**base, "sid": "sid-task"})[1]
    _chat("chat-agent-y", tied, session_id="sid-y", agent="agent-y")
    assert _eligible(**{**base, "sid": "sid-y"})[1] == "another agent's chat"


def test_a_call_placed_from_a_persons_chat_after_its_call_runs_inside_it(temp_db, daemon_in_session):
    """A chat an earlier call wrote for the tied person is theirs once that
    call has ended: a call placed from it runs inside it, as from any chat of
    theirs. While a call holds it, and for the agent's conversation, it does not."""
    from core.session.visibility import PHONE_CHAT_OWNER
    from services.phone import call_chats
    tied = _user("tied-after", "editor")
    _chat(CHAT, tied, session_id=SID, source_type="phone")
    base = dict(sid=SID, agent=AGENT, user_sub=tied, route=_user_route(tied))
    assert _eligible(**base) == (CHAT, "")
    call_chats.hold(CHAT, "sid-earlier-call")
    try:
        assert _eligible(**base) == ("", "a phone chat")
    finally:
        call_chats.release(CHAT, "sid-earlier-call")
    _chat("chat-conv", PHONE_CHAT_OWNER, session_id="sid-conv", source_type="phone")
    assert _eligible(**{**base, "sid": "sid-conv"}) == ("", "a phone chat")


def test_eligibility_needs_a_daemon_that_runs_calls_in_chats(temp_db):
    tied = _user("tied-d", "editor")
    _chat(CHAT, tied, session_id=SID)
    chat_id, why = _eligible(sid=SID, agent=AGENT, user_sub=tied, route=_user_route(tied))
    assert chat_id == "" and "daemon" in why


def test_eligibility_refuses_a_terminal_a_spoken_conversation_and_a_busy_chat(
        temp_db, daemon_in_session, monkeypatch):
    tied = _user("tied-b", "editor")
    _chat(CHAT, tied, session_id=SID)
    base = dict(sid=SID, agent=AGENT, user_sub=tied, route=_user_route(tied))
    from core.session import interactive_session
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid, **kw: object())
    assert "terminal" in _eligible(**base)[1]
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid, **kw: None)
    assert "spoken" in _eligible(**base, spoken_conversation_live=lambda cid: object())[1]
    assert _eligible(**base, spoken_conversation_live=lambda cid: None) == (CHAT, "")
    in_session_calls.mint(session_id=SID, chat_id=CHAT, agent=AGENT, user_sub=tied)
    assert _eligible(**base)[1] == in_session_calls.BUSY_LINE


# ---------------------------------------------------------------------------
# the relay
# ---------------------------------------------------------------------------

def _tie_route_to(client_sub):
    from storage.phone import phone_route_store
    phone_route_store.update_route(
        "r-x", {"identity_mode": "user", "identity_user_sub": client_sub})


def test_an_eligible_call_rides_the_grant_and_its_poll_is_refused(
        relay_app, fake_daemon, daemon_in_session):  # noqa: F811
    from api.phone import phone_relay
    tied = _user("tied-r", "editor")
    _tie_route_to(tied)
    _chat(CHAT, tied, session_id="sid-1")
    fake_daemon.response = _FakeResponse(
        status_code=202, content=b'{"call_id": "c-9", "status": "dialing", "in_session": true}')
    r = _post(relay_app, tied)
    assert r.status_code == 202, r.text
    body = fake_daemon.calls[0]["json"]
    assert body["in_session"]["session_id"] == "sid-1"
    grant = body["in_session"]["grant"]
    assert in_session_calls.claim(grant, agent=AGENT, session_id="sid-1") is not None
    assert in_session_calls.is_in_session_call("c-9")
    token = live_session_token("sid-1", AGENT, tied)
    w = relay_app.get("/v1/phone/calls/c-9/wait", headers={"Authorization": f"Bearer {token}"})
    assert w.status_code == 409 and "end your turn" in w.json()["detail"]
    # A second call while the first holds the chat is refused before the caps.
    windows_before = sum(len(dq) for dq in phone_relay._call_windows.values())
    r2 = _post(relay_app, tied)
    assert r2.status_code == 409
    assert sum(len(dq) for dq in phone_relay._call_windows.values()) == windows_before


def test_a_daemon_that_ignores_the_field_keeps_the_call_outside(
        relay_app, fake_daemon, daemon_in_session):  # noqa: F811
    tied = _user("tied-o", "editor")
    _tie_route_to(tied)
    _chat(CHAT, tied, session_id="sid-1")
    fake_daemon.response = _FakeResponse(
        status_code=202, content=b'{"call_id": "c-8", "status": "dialing"}')
    assert _post(relay_app, tied).status_code == 202
    assert "in_session" in fake_daemon.calls[0]["json"]
    assert in_session_calls.live_for_chat(CHAT) is None          # the grant went
    assert not in_session_calls.is_in_session_call("c-8")
    token = live_session_token("sid-1", AGENT, tied)
    fake_daemon.response = _FakeResponse(status_code=200, content=b'{"event": "timeout"}')
    w = relay_app.get("/v1/phone/calls/c-8/wait", headers={"Authorization": f"Bearer {token}"})
    assert w.status_code == 200


def test_a_refused_origination_releases_the_grant(relay_app, fake_daemon, daemon_in_session):  # noqa: F811
    tied = _user("tied-f", "editor")
    _tie_route_to(tied)
    _chat(CHAT, tied, session_id="sid-1")
    fake_daemon.response = _FakeResponse(status_code=429, content=b'{"error": "busy"}')
    assert _post(relay_app, tied).status_code == 429
    assert in_session_calls.live_for_chat(CHAT) is None


def test_an_ineligible_call_runs_as_before(relay_app, fake_daemon, daemon_in_session):  # noqa: F811
    ed = _user("ed-plain", "editor")                 # a caller-identity route
    _chat(CHAT, ed, session_id="sid-1")
    fake_daemon.response = _FakeResponse(
        status_code=202, content=b'{"call_id": "c-7", "status": "dialing"}')
    assert _post(relay_app, ed).status_code == 202
    assert "in_session" not in fake_daemon.calls[0]["json"]


# ---------------------------------------------------------------------------
# the attach
# ---------------------------------------------------------------------------

class FakeCallPump:
    """The pump the attach creates: user rows from ``queue_turn`` events,
    ``is_done`` at each turn boundary, ``all_done`` when the producer ends."""

    instances: list = []

    def __init__(self, *, chat_id, session_id, producer, event_queue, perm_queue,
                 scope, source_type):
        self.chat_id, self.session_id = chat_id, session_id
        self.source_type = source_type
        self.steers: list = []
        self.producer = producer
        self.event_queue = event_queue
        self.rows: list[str] = []
        self.wake_person = ""
        self.queue_closed = True
        self.closed_queue = False
        self._ws_queue: asyncio.Queue | None = None
        self._task: asyncio.Task | None = None
        self._done = False
        FakeCallPump.instances.append(self)

    @property
    def is_done(self):
        return self._done

    def attach(self):
        self._ws_queue = asyncio.Queue()
        return self._ws_queue

    def detach(self, q):
        pass

    def record_steer(self, qi) -> bool:
        """The steer's record in stream order: ``steered`` comes out where it
        went in."""
        if self._done:
            return False
        self.steers.append(qi)
        self.event_queue.put_nowait(CommonEvent("steered", {"queue_id": qi.queue_id}))
        return True

    def leaves_steers_unread(self) -> bool:
        return False

    def close_queue(self):
        self.closed_queue = True

    def start(self):
        async def _pump():
            from core.events.stream_pump import _active_pumps
            try:
                while True:
                    ev = await self.event_queue.get()
                    if ev.type == QUEUE_TURN:
                        self.rows.append(ev.data["text"])
                        ev.data["accepted"].set_result([len(self.rows)])
                    elif ev.type == DONE:
                        self._ws_queue.put_nowait({"pump_type": "is_done"})
                    elif ev.type == ERROR:
                        self._ws_queue.put_nowait({"pump_type": "error", "message": ev.data.get("message", "")})
                        return
                    elif ev.type == PRODUCER_DONE:
                        self._ws_queue.put_nowait({"pump_type": "all_done"})
                        return
                    else:
                        self._ws_queue.put_nowait({"pump_type": "ws_event",
                                                   "event": {"type": ev.type, **ev.data}})
            finally:
                self._done = True
                if _active_pumps.get(self.chat_id) is self:
                    del _active_pumps[self.chat_id]
        self._task = asyncio.create_task(_pump())
        return self._task


@pytest.fixture
def attach_env(phone_ws_env, monkeypatch):  # noqa: F811
    """The phone socket env plus the attach's collaborators faked: the chat
    row, the role, the layer, the pump and the context text."""
    ws, layer = phone_ws_env
    layer.closed = []

    async def _close(sid):
        layer.closed.append(sid)
    layer.close_session = _close
    layer.alive = True

    async def _alive(sid):
        return layer.alive
    layer.is_session_alive = _alive

    from core.events import chat_writer, pump_queue, stream_pump
    FakeCallPump.instances = []
    stream_pump._active_pumps.clear()
    monkeypatch.setattr(stream_pump, "ChatStreamPump", FakeCallPump)
    # The chat's durable note (the attach ended under the call) and the
    # proxy's close of the daemon's socket, both observable.
    layer.notes = []
    def _note(cid, text, person=""):
        return layer.notes.append((cid, text, person)) or True
    monkeypatch.setattr(stream_pump, "store_chat_wake", _note)
    monkeypatch.setattr(pump_queue, "store_chat_wake", _note)
    monkeypatch.setattr(chat_writer, "submit", lambda cid, job, label="": job())
    ws.closed = []

    async def _close_ws(code=1000, reason=""):
        ws.closed.append(code)
        ws.disconnect()
    ws.close = _close_ws
    layer.chat = {"id": CHAT, "session_id": SID, "execution_path": "direct-llm",
                  "agent": "unified", "user_sub": "u1"}
    monkeypatch.setattr(phone_attach.task_store, "get_chat", lambda cid: dict(layer.chat, id=cid))
    import auth.providers as providers
    monkeypatch.setattr(providers, "acting_role_of", lambda sub, agent: "editor")
    # The chat's layer is read as every chat door reads it (the role and
    # ``layer_for_chat``, never a patched resolver): the stand-in holds the
    # chat's session on the platform's own place unless a test moves it
    # (``layer.place``), and a reconnect it waits for comes back only when
    # a test says so (``layer.reconnects``).
    import ws.dashboard as ws_dashboard
    from core.session import session_manager, visibility
    from services.remote import remote_status
    from storage.agents import agent_store
    from ws import dashboard_session_rules

    def _editor(sub, agent, fallback_user=None):
        return "editor"
    monkeypatch.setattr(ws_dashboard, "acting_role_of", _editor)
    monkeypatch.setattr(dashboard_session_rules, "acting_role_of", _editor)
    monkeypatch.setattr(agent_store, "get_agent", lambda name: {"name": name, "execution_path": "claude-code-cli"})
    monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **kw: ("local", None))
    monkeypatch.setattr(remote_status, "serving_compute_machine", lambda *a, **kw: None)
    layer.place = ""
    monkeypatch.setattr(session_manager, "live_session", lambda sid: session_manager.LiveSession(
        layer, layer.place) if sid == SID else None)
    layer.reconnects = False

    async def _wait_reconnect(sid, **kw):
        if layer.reconnects:
            layer.alive = True
        return layer.reconnects
    layer.wait_session_reconnect = _wait_reconnect
    monkeypatch.setattr(visibility, "is_shared_only", lambda agent: False)
    monkeypatch.setattr(phone_attach, "_context_text", lambda rid, can_transfer=True: "CTX")
    # Whether the call's person may open the chat, read at each utterance.
    from core.events import chat_steer
    layer.may_open = {"u1"}
    monkeypatch.setattr(chat_steer, "_may_open", lambda sub, chat: sub in layer.may_open)
    grant = in_session_calls.mint(session_id=SID, chat_id=CHAT, agent="unified",
                                  user_sub="u1", phone_number="+30210")
    return ws, layer, grant


def _attach_warmup(grant, **extra):
    return {"type": "warmup", "model": "unified", "llm_mode": "direct",
            "attach_session_id": SID, "attach_grant": grant, "call_control": True,
            "caller_phone": "+30210", **extra}


async def _pump_finished():
    for _ in range(50):
        if FakeCallPump.instances and FakeCallPump.instances[-1].is_done:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the call's pump did not finish")


def test_an_in_session_call_runs_as_one_pump_on_the_chats_session(attach_env):
    ws, layer, grant = attach_env

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        ready = await ws.wait_for_frame(lambda f: f["type"] in ("warmup_ready", "error"))
        assert ready["type"] == "warmup_ready" and ready["data"]["session_id"] == SID
        assert layer.started == [] and layer.admissions == []       # no build, no slot
        binding = call_control.binding_for(SID)
        assert binding is not None and binding.ask_back is False
        # The pipeline adopting the pre-warm client warms up again: same answer.
        ws.push(_attach_warmup(grant))
        await asyncio.sleep(0.05)
        assert sum(1 for f in ws.sent if f["type"] == "warmup_ready") == 2

        # The opening: a system turn, no user row, the context on the first prompt.
        ws.push({"type": "chat", "prompt": "Task: book. The person answered.",
                 "turn": 1, "system": True})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        pump = FakeCallPump.instances[-1]
        assert pump.rows == [] and pump.wake_person == "u1"
        assert pump.source_type == "phone"
        assert layer.prompts[0].startswith("<system-reminder>\nCTX") and "Task: book" in layer.prompts[0]
        texts = [f for f in ws.sent if f["type"] == "text" and f["turn"] == 1]
        assert texts and "reply-to:" in texts[0]["data"]["content"]

        # The person's words: a prefixed row and the same line to the engine.
        ws.push({"type": "chat", "prompt": "hello, who is this?", "turn": 2})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 2)
        assert pump.rows == ["Phone (+30210): hello, who is this?"]
        assert layer.prompts[1] == "Phone (+30210): hello, who is this?"
        assert len(FakeCallPump.instances) == 1                       # still the one pump

        # The resume note, then the daemon closes: the note runs, the pump ends.
        ws.push({"type": "chat", "prompt": "[The call ended]", "turn": 3,
                 "system": True, "resume": True})
        ws.push({"type": "close"})
        await handler
        await _pump_finished()
        assert layer.prompts[2] == "[The call ended]"
        assert len(layer.prompts) == 3                               # no note of our own
        assert pump.closed_queue
    asyncio.run(run())
    assert layer.closed == []                                        # the chat keeps its session
    assert call_control.binding_for(SID) is None
    assert in_session_calls.live_for_chat(CHAT) is None
    assert phone_attach.live_for_chat(CHAT) is None


def test_a_socket_that_ends_without_the_note_tells_the_chat_itself(attach_env):
    ws, layer, grant = attach_env

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "opening", "turn": 1, "system": True})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        ws.disconnect()
        await handler
        await _pump_finished()
    asyncio.run(run())
    assert len(layer.prompts) == 2 and "phone call ended" in layer.prompts[1]
    assert FakeCallPump.instances[-1].rows == []                     # the note is no user row
    assert layer.closed == [] and phone_attach.live_for_chat(CHAT) is None


def test_a_chat_whose_session_is_not_running_refuses_the_attach(attach_env):
    ws, layer, grant = attach_env
    layer.alive = False

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        frame = await ws.wait_for_frame(lambda f: f["type"] in ("warmup_ready", "error"))
        assert frame["type"] == "error" and "not running" in frame["data"]["message"]
        ws.disconnect()
        await handler
    asyncio.run(run())
    assert in_session_calls.live_for_chat(CHAT) is None
    assert call_control.binding_for(SID) is None


def _on_compute(monkeypatch, layer, *, linked=True):
    """The chat runs on compute machine c-1: the stand-in holds its session
    there, the engine's own layer in the proxy holds nothing. Returns the
    machine's link, which a test may drop and bring back."""
    from types import SimpleNamespace

    from core.remote import satellite_connection
    link = {"up": linked}
    cm = SimpleNamespace(is_compute=lambda mid: link["up"] and mid == "c-1",
                         is_connected=lambda mid: link["up"] and mid == "c-1",
                         exit_state=lambda mid: (0, False))
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: cm)
    from core.session import session_manager
    monkeypatch.setattr(session_manager, "live_session", lambda sid: session_manager.LiveSession(
        layer, "c-1", linked=link["up"], grace=not link["up"]) if sid == SID else None)
    # The session's own record names the compute machine it was placed on:
    # what tells a reconnecting compute machine from a paired computer.
    from core import placement
    from core.session import session_state
    placed = placement.from_machine(placement.KIND_COMPUTE, {"id": "c-1", "pairing_scope": "compute"})
    monkeypatch.setattr(session_state, "get_session_security",
                        lambda sid: SimpleNamespace(placement=placed) if sid == SID else None)
    layer.place = "c-1"
    layer.chat.update(execution_path="claude-code-cli", execution_target="local")
    return link


def _on_machine(monkeypatch, layer, mid, *, scope="admin", owner=""):
    """The chat is pinned to a paired machine that holds its session; the
    agent itself targets the platform."""
    from core.session import session_manager
    from storage import remote_store
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda m: {
        "id": m, "pairing_scope": scope, "registered_by": owner} if m == mid else None)
    monkeypatch.setattr(session_manager, "_get_remote_layer", lambda: layer)
    layer.place = mid
    layer.chat.update(execution_path="claude-code-cli", execution_target=mid)


def _a_call_runs(ws, grant):
    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        ready = await ws.wait_for_frame(lambda f: f["type"] in ("warmup_ready", "error"))
        assert ready["type"] == "warmup_ready", ready
        ws.push({"type": "chat", "prompt": "hello there", "turn": 1})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        texts = [f for f in ws.sent if f["type"] == "text" and f["turn"] == 1]
        assert texts and "Phone (+30210): hello there" in texts[0]["data"]["content"]
        ws.push({"type": "chat", "prompt": "bye", "turn": 2, "system": True, "resume": True})
        ws.push({"type": "close"})
        await handler
        await _pump_finished()
    asyncio.run(run())


def _the_attach_is_refused(ws, grant) -> str:
    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        frame = await ws.wait_for_frame(lambda f: f["type"] in ("warmup_ready", "error"))
        ws.disconnect()
        await handler
        return frame
    frame = asyncio.run(run())
    assert frame["type"] == "error"
    assert in_session_calls.live_for_chat(CHAT) is None
    return frame["data"]["message"]


def test_a_chat_that_moved_to_another_session_refuses_the_attach(attach_env):
    """The grant names the session it was minted for: a chat whose row now
    names another one is never attached, whatever holds either session."""
    ws, layer, grant = attach_env
    layer.chat["session_id"] = "another-session"
    assert "moved to another session" in _the_attach_is_refused(ws, grant)
    assert layer.prompts == []


def test_a_call_runs_in_a_chat_the_compute_machine_runs(attach_env, monkeypatch):
    """The session the compute machine holds is the call's: the engine's own
    layer in the proxy holds nothing and is never asked to run the turn."""
    ws, layer, grant = attach_env
    _on_compute(monkeypatch, layer)
    _a_call_runs(ws, grant)
    assert layer.prompts[0].endswith("Phone (+30210): hello there")
    assert layer.closed == []


def test_a_call_runs_in_a_chat_pinned_to_a_paired_computer(attach_env, monkeypatch):
    """The chat's pin decides, not the agent's target (the platform here)."""
    ws, layer, grant = attach_env
    _on_machine(monkeypatch, layer, "m-1")
    _a_call_runs(ws, grant)


def test_a_call_waits_for_the_compute_machine_to_reconnect(attach_env, monkeypatch):
    """A reading taken while the machine is away is the platform's own: the
    holder is waited for, and once the machine is back the chat's layer is
    read again and the call runs on it."""
    ws, layer, grant = attach_env
    link = _on_compute(monkeypatch, layer, linked=False)
    layer.alive, layer.reconnects = False, True
    orig = layer.wait_session_reconnect

    async def _back(sid, **kw):
        link["up"] = True
        return await orig(sid, **kw)
    layer.wait_session_reconnect = _back
    _a_call_runs(ws, grant)


def test_a_machine_that_stays_away_answers_the_dead_line(attach_env, monkeypatch):
    ws, layer, grant = attach_env
    _on_compute(monkeypatch, layer, linked=False)
    layer.alive = False
    assert "not running" in _the_attach_is_refused(ws, grant)


def test_a_call_into_a_chat_on_another_persons_computer_is_refused(attach_env, monkeypatch):
    """The placement lock, as for typing and voice: the grant's checks
    passed, the chat's session runs on another person's own computer."""
    ws, layer, grant = attach_env
    _on_machine(monkeypatch, layer, "m-2", scope="user", owner="u2")
    assert "computer" in _the_attach_is_refused(ws, grant)
    assert layer.prompts == []


def test_a_user_paired_machine_the_admin_switched_off_answers_the_dead_line(attach_env, monkeypatch):
    """The resolver's guard runs on the chat's pin: the caller's own machine,
    with user-paired machines turned off by the admin."""
    ws, layer, grant = attach_env
    _on_machine(monkeypatch, layer, "m-3", scope="user", owner="u1")
    monkeypatch.setattr(phone_attach.task_store, "get_platform_setting",
                        lambda key, *a, **kw: "0" if key == "allow_user_paired_machines" else None)
    assert "not running" in _the_attach_is_refused(ws, grant)


def test_a_chat_with_no_live_session_and_no_compute_machine_answers_the_dead_line(attach_env, monkeypatch):
    """The platform runs no session itself: a chat of the platform's place
    whose session nothing holds, with no compute machine connected, has no
    layer to read. The call is refused with the dead line and starts nothing."""
    from core.session import session_manager
    ws, layer, grant = attach_env
    monkeypatch.setattr(session_manager, "live_session", lambda sid: None)
    layer.chat.update(execution_path="claude-code-cli", execution_target="local")
    assert "not running" in _the_attach_is_refused(ws, grant)
    assert layer.prompts == [] and layer.started == []


def test_an_unknown_grant_refuses_the_attach(attach_env):
    ws, layer, grant = attach_env

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup("not-a-grant"))
        frame = await ws.wait_for_frame(lambda f: f["type"] in ("warmup_ready", "error"))
        assert frame["type"] == "error" and "grant" in frame["data"]["message"]
        ws.disconnect()
        await handler
    asyncio.run(run())


async def _a_call_whose_turn_runs(ws, grant, layer, *, steers=False):
    """The attach up, its first words' engine turn running (held open)."""
    handler = await _run_handler(ws)
    ws.push(_attach_warmup(grant))
    await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
    layer.supports_steer = steers
    layer.gate = asyncio.Event()
    ws.push({"type": "chat", "prompt": "book a table", "turn": 1})
    await ws.wait_for_frame(lambda f: f["type"] == "text" and f.get("turn") == 1)
    return handler


async def _hang_up(ws, handler):
    ws.push({"type": "chat", "prompt": "bye", "turn": 99, "system": True, "resume": True})
    ws.push({"type": "close"})
    await handler
    await _pump_finished()


def _texts(ws, turn):
    return "".join(f["data"]["content"] for f in ws.sent if f["type"] == "text" and f.get("turn") == turn)


def _dones(ws, turn):
    return [f for f in ws.sent if f["type"] == "done" and f.get("turn") == turn]


async def _until(check, tries=200):
    for _ in range(tries):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the call never got there")


def test_a_talk_over_never_stops_the_agent(attach_env):
    """A talk-over on a call in a person's chat cuts only the voice: no
    engine abort, no cancel; the turn runs to its end, and the words after
    it carry the note of what was heard."""
    ws, layer, grant = attach_env

    async def run():
        handler = await _a_call_whose_turn_runs(ws, grant, layer)
        ws.push({"type": "abort", "turn": 1})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        assert layer.cancelled == [] and layer.aborted == []
        layer.gate.set()
        await _until(lambda: layer.prompts and phone_attach.live_for_chat(CHAT).turn_task is None)
        layer.gate = None
        ws.push({"type": "chat", "prompt": "sorry, go on", "turn": 2})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 2)
        assert layer.prompts[-1] == ("[The user interrupted your previous spoken reply — they did not hear "
                                     "the rest.]\n\nPhone (+30210): sorry, go on")
        assert FakeCallPump.instances[-1].rows[-1] == "Phone (+30210): sorry, go on"
        assert len(FakeCallPump.instances) == 1 and layer.cancelled == []
        await _hang_up(ws, handler)
    asyncio.run(run())
    assert layer.closed == []


def test_a_talk_over_ends_the_cut_reply_for_the_phone_service(attach_env):
    """The cut turn's ``done`` goes out at once and once: its tail and its
    engine turn's end send nothing more; a stale turn id gets nothing."""
    ws, layer, grant = attach_env

    async def run():
        handler = await _a_call_whose_turn_runs(ws, grant, layer)
        ws.push({"type": "abort", "turn": 7})
        await asyncio.sleep(0.05)
        assert _dones(ws, 7) == [] and _dones(ws, 1) == []
        ws.push({"type": "abort", "turn": 1})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        layer.gate.set()
        await _until(lambda: phone_attach.live_for_chat(CHAT).turn_task is None)
        await asyncio.sleep(0.05)
        assert len(_dones(ws, 1)) == 1 and "tail" not in _texts(ws, 1)
        await _hang_up(ws, handler)
    asyncio.run(run())


def test_a_call_steers_its_own_turn(attach_env):
    """The person's words go into the call's running engine turn with the
    call's line prefix: the note in what the engine reads, the prefixed
    words in the row, the label switched at the ``steered`` frame, the call
    tools naming the new turn, and the reply's rest spoken under it."""
    ws, layer, grant = attach_env

    async def run():
        handler = await _a_call_whose_turn_runs(ws, grant, layer, steers=True)
        ws.push({"type": "abort", "turn": 1})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        ws.push({"type": "chat", "prompt": "for four people", "turn": 2, "barge_in_chars": 9})
        await _until(lambda: layer.steered)
        assert layer.steered == [(SID, "[The user interrupted your previous spoken reply; they heard only the "
                                       "first 9 characters — they did not hear the rest.]\n\n"
                                       "Phone (+30210): for four people")]
        pump = FakeCallPump.instances[-1]
        assert [qi.item.text for qi in pump.steers] == ["Phone (+30210): for four people"]
        await _until(lambda: call_control.binding_for(SID) is not None
                     and layer.turns_named and layer.turns_named[-1] == 2)
        layer.gate.set()
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 2)
        assert "tail" in _texts(ws, 2) and "tail" not in _texts(ws, 1)
        assert len(_dones(ws, 1)) == 1 and len(_dones(ws, 2)) == 1
        assert len(layer.prompts) == 1                         # no engine turn of its own
        await _hang_up(ws, handler)
    asyncio.run(run())


@pytest.mark.parametrize("frame", [{"system": True}, {"system": True, "resume": True}])
def test_a_note_of_the_phone_service_never_steers_in_a_chat(attach_env, frame):
    """S5: the service's own notes keep the call's queue: no row that reads
    as the person's words, no steer."""
    ws, layer, grant = attach_env

    async def run():
        handler = await _a_call_whose_turn_runs(ws, grant, layer, steers=True)
        ws.push({"type": "chat", "prompt": "[a note]", "turn": 2, **frame})
        await asyncio.sleep(0.05)
        assert layer.steered == [] and FakeCallPump.instances[-1].steers == []
        layer.gate.set()
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 2)
        assert layer.prompts[-1] == "[a note]"
        if not frame.get("resume"):
            await _hang_up(ws, handler)
        else:
            ws.push({"type": "close"})
            await handler
            await _pump_finished()
    asyncio.run(run())


def test_a_call_for_a_removed_person_is_refused_at_each_utterance(attach_env):
    """S2 in a person's chat: the person read again for each thing said;
    removed, each utterance hears the line's sentence and reaches nothing."""
    ws, layer, grant = attach_env
    from core.events import chat_steer

    async def run():
        handler = await _a_call_whose_turn_runs(ws, grant, layer, steers=True)
        layer.gate.set()
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        layer.may_open.clear()
        for turn in (2, 3):
            ws.push({"type": "chat", "prompt": f"words {turn}", "turn": turn})
            refused = await ws.wait_for_frame(lambda f, t=turn: f["type"] == "error" and f.get("turn") == t)
            assert refused["data"]["say"] == chat_steer.LINE_GONE
        assert len(layer.prompts) == 1 and layer.steered == []
        assert FakeCallPump.instances[-1].rows == ["Phone (+30210): book a table"]
        await _hang_up(ws, handler)
    asyncio.run(run())


def test_a_door_that_cannot_answer_refuses_in_a_chat(attach_env, monkeypatch):
    """S2: the door raises for a later utterance (a store read that failed).
    The caller hears the turn's error, as on a call of its own, and nothing
    reaches the agent: no steer, and no turn of their own on the call's
    queue."""
    ws, layer, grant = attach_env
    from core.events import chat_steer

    async def _broken_door(chat_id, hand):
        raise RuntimeError("the store could not be read")

    async def run():
        handler = await _a_call_whose_turn_runs(ws, grant, layer, steers=True)
        monkeypatch.setattr(chat_steer, "door", _broken_door)
        ws.push({"type": "chat", "prompt": "and pay the deposit", "turn": 2})
        error = await ws.wait_for_frame(lambda f: f["type"] == "error" and f.get("turn") == 2)
        assert "say" not in error["data"]
        layer.gate.set()
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        await asyncio.sleep(0.05)
        assert layer.steered == [] and FakeCallPump.instances[-1].steers == []
        assert len(layer.prompts) == 1
        await _hang_up(ws, handler)
    asyncio.run(run())


def test_a_talk_over_on_words_still_handed_over_is_answered_at_once(attach_env):
    """M1 and the socket: a steer held in the engine's write, new words
    arrive and are talked over before the ordered hand-over reaches them:
    their ``done`` goes out at once, and the words still reach the agent."""
    ws, layer, grant = attach_env

    async def run():
        handler = await _a_call_whose_turn_runs(ws, grant, layer, steers=True)
        layer.steer_gate = asyncio.Event()
        ws.push({"type": "abort", "turn": 1})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        ws.push({"type": "chat", "prompt": "second", "turn": 2})
        await asyncio.sleep(0.05)
        ws.push({"type": "chat", "prompt": "third", "turn": 3})
        ws.push({"type": "abort", "turn": 3})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 3, timeout=1.0)
        assert layer.steered == []
        layer.steer_gate.set()
        await _until(lambda: layer.steered)
        layer.gate.set()
        await _until(lambda: any(p.endswith("third") for p in layer.prompts))
        await asyncio.sleep(0.05)
        assert len(_dones(ws, 3)) == 1 and _texts(ws, 3) == ""
        await _hang_up(ws, handler)
    asyncio.run(run())


def test_the_chat_runs_its_turn_first(attach_env):
    """The make_call turn is still ending when the daemon's opening arrives:
    the attach waits for the chat's pump to end before it starts its own."""
    ws, layer, grant = attach_env
    from core.events import stream_pump

    class LivePump:
        is_done = False
        source_type = "chat"

    live = LivePump()
    stream_pump._active_pumps[CHAT] = live

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "opening", "turn": 1, "system": True})
        await asyncio.sleep(0.3)
        assert not [f for f in ws.sent if f["type"] in ("text", "done")]
        live.is_done = True
        del stream_pump._active_pumps[CHAT]
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        ws.push({"type": "chat", "prompt": "bye", "turn": 2, "system": True, "resume": True})
        ws.push({"type": "close"})
        await handler
        await _pump_finished()
    asyncio.run(run())
    assert layer.prompts and "opening" in layer.prompts[0]


def _erroring_layer(layer, *, dead_after=False):
    """The fake layer's turn errors on a prompt that says so."""
    from core.events.common_events import ERROR, TEXT

    async def send_message(session_id, prompt, **kwargs):
        layer.prompts.append(prompt)
        if "boom" in prompt:
            yield CommonEvent(ERROR, {"message": "the engine fell over"})
            if dead_after:
                layer.alive = False
            return
        yield CommonEvent(TEXT, {"content": f"reply-to:{prompt}"})
    layer.send_message = send_message


def test_an_engine_error_in_one_turn_leaves_the_call_running(attach_env):
    ws, layer, grant = attach_env
    _erroring_layer(layer)

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "opening", "turn": 1, "system": True})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        ws.push({"type": "chat", "prompt": "boom please", "turn": 2})
        err = await ws.wait_for_frame(lambda f: f["type"] == "error" and f.get("turn") == 2)
        assert "fell over" in err["data"]["message"]
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 2)
        # The call goes on: the pump is the same, the next utterance runs.
        ws.push({"type": "chat", "prompt": "are you there?", "turn": 3})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 3)
        assert len(FakeCallPump.instances) == 1 and not FakeCallPump.instances[0].is_done
        assert ws.closed == []
        ws.push({"type": "chat", "prompt": "bye", "turn": 4, "system": True, "resume": True})
        ws.push({"type": "close"})
        await handler
        await _pump_finished()
    asyncio.run(run())
    assert layer.notes == []
    assert phone_attach.live_for_chat(CHAT) is None


def test_every_turn_of_a_call_says_it_is_spoken(attach_env):
    """What a layer caps a tool call by: the opening's, the person's and the
    words after a cut answer."""
    from core.events.common_events import TEXT
    ws, layer, grant = attach_env
    asked = []

    async def send_message(session_id, prompt, **kwargs):
        asked.append(kwargs)
        layer.prompts.append(prompt)
        yield CommonEvent(TEXT, {"content": "ok"})
    layer.send_message = send_message

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        for turn, frame in enumerate(({"system": True}, {}, {"barge_in_chars": 12}), start=1):
            ws.push({"type": "chat", "prompt": "words", "turn": turn, **frame})
            await ws.wait_for_frame(lambda f, t=turn: f["type"] == "done" and f.get("turn") == t)
        ws.push({"type": "chat", "prompt": "bye", "turn": 4, "system": True, "resume": True})
        ws.push({"type": "close"})
        await handler
        await _pump_finished()
    asyncio.run(run())
    assert len(asked) >= 3 and all(kw.get("spoken") is True for kw in asked)


def test_a_session_that_dies_under_the_call_ends_it_and_tells_the_chat(attach_env):
    ws, layer, grant = attach_env
    _erroring_layer(layer, dead_after=True)

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "opening", "turn": 1, "system": True})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        ws.push({"type": "chat", "prompt": "boom", "turn": 2})
        await ws.wait_for_frame(lambda f: f["type"] == "error" and f.get("turn") == 2)
        # The proxy closes the daemon's socket: the daemon's client marks the
        # attach lost and the pipeline hangs up with its apology.
        await asyncio.wait_for(handler, timeout=5.0)
        await _pump_finished()
    asyncio.run(run())
    assert ws.closed == [1000]
    assert len(layer.notes) == 1 and "session stopped running" in layer.notes[0][1]
    assert layer.notes[0][0] == CHAT and layer.notes[0][2] == "u1"
    assert layer.closed == []                                        # the chat keeps its session
    assert in_session_calls.live_for_chat(CHAT) is None
    assert phone_attach.live_for_chat(CHAT) is None
    assert call_control.binding_for(SID) is None


def test_an_engine_error_while_the_machine_reconnects_keeps_the_call(attach_env, monkeypatch):
    """The turn that failed is told; the session's machine comes back within
    the wait and the next utterance reaches it."""
    ws, layer, grant = attach_env
    _on_compute(monkeypatch, layer)
    _erroring_layer(layer, dead_after=True)
    layer.reconnects = True

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "boom", "turn": 1})
        await ws.wait_for_frame(lambda f: f["type"] == "error" and f.get("turn") == 1)
        ws.push({"type": "chat", "prompt": "still there?", "turn": 2})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 2)
        assert ws.closed == [] and layer.notes == []
        ws.push({"type": "chat", "prompt": "bye", "turn": 3, "system": True, "resume": True})
        ws.push({"type": "close"})
        await handler
        await _pump_finished()
    asyncio.run(run())
    assert layer.prompts[-2] == "Phone (+30210): still there?"


def test_a_stop_in_the_chat_ends_the_call_and_tells_the_chat(attach_env):
    ws, layer, grant = attach_env

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "opening", "turn": 1, "system": True})
        await ws.wait_for_frame(lambda f: f["type"] == "done" and f.get("turn") == 1)
        attach = phone_attach.live_for_chat(CHAT)
        attach.producer.cancel()                                    # what the dashboard's Stop does
        await asyncio.wait_for(handler, timeout=5.0)
        await _pump_finished()
    asyncio.run(run())
    assert ws.closed == [1000]
    assert len(layer.notes) == 1 and "stopped" in layer.notes[0][1]
    assert phone_attach.live_for_chat(CHAT) is None and in_session_calls.live_for_chat(CHAT) is None


def test_a_chat_that_never_frees_itself_ends_the_call(attach_env, monkeypatch):
    ws, layer, grant = attach_env
    from core.events import stream_pump
    monkeypatch.setattr(phone_attach, "FIRST_CLAIM_WAIT_S", 0.3)

    class LivePump:
        is_done = False
        source_type = "chat"
    stream_pump._active_pumps[CHAT] = LivePump()

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "opening", "turn": 1, "system": True})
        await asyncio.wait_for(handler, timeout=5.0)
        del stream_pump._active_pumps[CHAT]
    asyncio.run(run())
    assert ws.closed == [1000]
    assert len(layer.notes) == 1 and "busy" in layer.notes[0][1]
    assert FakeCallPump.instances == []
    assert phone_attach.live_for_chat(CHAT) is None and in_session_calls.live_for_chat(CHAT) is None


def test_the_socket_keeps_reading_while_the_first_claim_waits(attach_env, monkeypatch):
    """The opening waits for the chat's own turn in its own task: a tool
    result, an abort or a close from the daemon is read meanwhile."""
    ws, layer, grant = attach_env
    from core.events import stream_pump
    monkeypatch.setattr(phone_attach, "FIRST_CLAIM_WAIT_S", 30.0)

    class LivePump:
        is_done = False
        source_type = "chat"
    stream_pump._active_pumps[CHAT] = LivePump()

    async def run():
        handler = await _run_handler(ws)
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready")
        ws.push({"type": "chat", "prompt": "opening", "turn": 1, "system": True})
        await asyncio.sleep(0.2)
        req = asyncio.create_task(call_control.request(SID, "end", {}))
        sent = await ws.wait_for_frame(lambda f: f["type"] == "call_control", timeout=2.0)
        ws.push({"type": "call_control_result",
                 "data": {"request_id": sent["data"]["request_id"], "ok": True, "message": "closing"}})
        assert (await asyncio.wait_for(req, 2.0))["ok"] is True   # answered during the wait
        ws.push({"type": "close"})
        await asyncio.wait_for(handler, timeout=2.0)              # the close was read at once
        del stream_pump._active_pumps[CHAT]
    asyncio.run(run())
    assert len(layer.notes) == 1                                  # the chat learns of the call
    assert phone_attach.live_for_chat(CHAT) is None


def test_a_cap_refusal_holds_no_grant_and_a_race_answers_409(relay_app, fake_daemon, daemon_in_session, monkeypatch):  # noqa: F811
    from fastapi import HTTPException

    from api.phone import phone_relay
    tied = _user("tied-c", "editor")
    _tie_route_to(tied)
    _chat(CHAT, tied, session_id="sid-1")

    def refuse(caller):
        raise HTTPException(status_code=429, detail="cap")
    take_slots = phone_relay._take_cap_slots
    monkeypatch.setattr(phone_relay, "_take_cap_slots", refuse)
    assert _post(relay_app, tied).status_code == 429
    assert in_session_calls.live_for_chat(CHAT) is None           # the chat may try again
    monkeypatch.setattr(phone_relay, "_take_cap_slots", take_slots)
    # Two make_calls of one chat raced past the eligibility: the second
    # finds the first's grant at the mint and answers the busy line, not 500.
    monkeypatch.setattr(in_session_calls, "live_for_chat", lambda cid: None)
    in_session_calls.mint(session_id="sid-1", chat_id=CHAT, agent=AGENT, user_sub=tied)
    r = _post(relay_app, tied)
    assert r.status_code == 409 and "already running" in r.json()["detail"]


def test_the_dashboard_builder_adds_the_call_tools_for_a_phone_agent(monkeypatch):
    """A dashboard session of an agent with phone-mcp carries the call-control
    MCP: an in-session call needs its tools in that very session."""
    import inspect

    from core.config import config_builder
    src = inspect.getsource(config_builder.build_agent_config)
    assert "CALL_CONTROL_MCP" in src and "PHONE_MCP in _names" in src
    assert 'client_type == session_kind.DASHBOARD.name and not phone_mode' in src


def test_the_in_session_context_cancels_the_question_rule():
    """The outbound rules tell the model to ask the agent that placed the
    call; a call inside the caller's own chat has none, so the context says
    the rule does not apply, last, after the tools block."""
    text = phone_attach._context_text("", False)
    assert "ask_initiating_agent" in text
    assert "does not apply on this call" in text
    assert text.rstrip().endswith("Decide from what you know.")


@pytest.mark.parametrize("body", [b"[1, 2]", b'"queued"', b"not json", b"{}"])
def test_a_daemon_body_that_is_no_object_releases_the_grant(monkeypatch, body):
    """The daemon's answer is read as an object or not at all: a list or a
    string never raises after the call was placed."""
    from fastapi import Response

    from api.phone import phone_relay
    released, remembered = [], []
    monkeypatch.setattr(in_session_calls, "release", released.append)
    monkeypatch.setattr(in_session_calls, "remember_call", lambda cid, grant: remembered.append(cid))
    phone_relay._remember_in_session(Response(content=body), "grant-1")
    assert released == ["grant-1"] and remembered == []


@pytest.mark.parametrize("a_call_of_its_own_first", [False, True])
def test_the_sockets_end_never_closes_the_chats_session_or_frees_its_slot(
        attach_env, monkeypatch, a_call_of_its_own_first):
    """The attach borrows the chat's session: at the socket's end nothing of
    the chat's is closed or released, also on a socket that warmed a call of
    its own before the grant came."""
    import core.concurrency as concurrency
    ws, layer, grant = attach_env
    freed: list[str] = []
    monkeypatch.setattr(concurrency, "release_chat_slot", freed.append)

    async def run():
        handler = await _run_handler(ws)
        if a_call_of_its_own_first:
            ws.push({"type": "warmup", "model": "unified", "llm_mode": "direct", "phone_mode": True})
            own = await ws.wait_for_frame(lambda f: f["type"] in ("warmup_ready", "error"))
            assert own["type"] == "warmup_ready" and own["data"]["session_id"] != SID
            assert len(layer.started) == 1
        ws.push(_attach_warmup(grant))
        await ws.wait_for_frame(lambda f: f["type"] == "warmup_ready" and f["data"]["session_id"] == SID)
        ws.push({"type": "close"})
        await handler
    asyncio.run(run())
    assert SID not in layer.closed and SID not in freed
