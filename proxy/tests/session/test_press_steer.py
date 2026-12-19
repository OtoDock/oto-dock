"""An approved button's note joins work under way (row 33, plan 3.7).

A press of an approved ``send_prompt`` button at work is the third caller of
the one steer (``chat_steer.steer_into``, beside typed and spoken words): it
joins the running turn where the same person's typed message would, never
ahead of an earlier note or message, at most three a turn, and otherwise
waits for the turn's end as before. Its record is its own: an ``app_action``
row marked steered, in stream order, never the person's row. Each rule's
test steers a press first, so it fails on a platform where a press only
waits.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import ws.dashboard  # noqa: F401  (resolves the dashboard and dashboard_chat cycle)
from auth import roles
from core.events import artifact_events, chat_steer, input_queue
from core.events.stream_pump import _active_pumps
from core.session import session_kind, session_state
from storage import database as task_store
from storage.agents import agent_store
from ws import artifact_interactions as _ai

TEAM = "ps-team"
ANA, BEN, ROOT = "local:ps-ana", "local:ps-ben", "local:ps-root"
SID = "s-turn"
CID = "ps-own"
ACTIONS = [{"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "Analyze {{month}} for me"}]


@pytest.fixture
def rig(temp_db):
    """Ana's own chat on a collaborative agent with an approved app, a turn
    of hers running on it, and the layer that holds its session."""
    agent_store.create_agent(TEAM, "Team Desk", default_scope="user", collaborative=True)
    task_store.upsert_user(ANA, "ana@x.test", "Ana", "member")
    task_store.upsert_user(BEN, "ben@x.test", "Ben", "member")
    task_store.upsert_user(ROOT, "root@x.test", "Root", "admin")
    for sub in (ANA, BEN):
        task_store.add_user_agent(sub, TEAM, roles.EDITOR, ROOT)
    canonical = task_store.canonical_actions_json(ACTIONS)
    app = task_store.upsert_app(TEAM, "", None, "brief", title="Brief", rel_path="workspace/apps/brief.html",
                                actions_json=canonical)
    assert task_store.approve_app_actions(app["id"], task_store.actions_sig(canonical), ROOT)
    task_store.create_chat(CID, ANA, TEAM, "default")
    _ai._rate.clear()
    session_state.set_session_mode(SID, "default")
    yield SimpleNamespace(app=app["id"])
    _ai._rate.clear()
    _active_pumps.clear()
    input_queue._registry.clear()
    session_state.set_session_mode(SID, "default")
    session_state._session_security.pop("s-ben", None)


class _Layer:
    """Holds the turn's session; records what reached its steer."""

    def __init__(self, *, steers: bool = True, supports: bool = True):
        self.steers, self.supports, self.steered = steers, supports, []

    def owns_session(self, sid):
        return sid == SID

    def capabilities_for(self, _sid):
        return SimpleNamespace(behaviour=SimpleNamespace(supports_steer=self.supports,
                                                         attach_images_inline=False))

    async def steer(self, sid, text):
        self.steered.append((sid, text))
        return self.steers


class _Pump:
    """A running dashboard turn on ``CID``: what the door and the steer read
    of it, its own record of a taken note, and a typed message's."""

    def __init__(self, *, done: bool = False):
        self.chat_id, self.session_id, self.is_done = CID, SID, done
        self.source_type = session_kind.DASHBOARD.source_type
        self._meeting_agent = ""
        self.press_steers = 0
        self.artifact_queue: list[dict] = []
        self.artifact_leftover: list[dict] = []
        self.stop_and_send = {"fired": False}
        self.message_queue: list = []
        self.recorded: list[dict] = []
        self.typed: list = []
        self.unread = False
        _active_pumps[CID] = self

    def record_press_steer(self, interaction: dict) -> bool:
        if self.is_done:
            return False
        self.recorded.append(interaction)
        return True

    def record_steer(self, qi) -> bool:
        self.typed.append(qi)
        return True

    def leaves_steers_unread(self) -> bool:
        return self.unread


def _conn(layer: _Layer, *, sub: str = ANA, serves: bool = True):
    from ws.dashboard_chat_send import ChatSendMixin
    from ws.dashboard_chat_support import ChatSupportMixin
    from ws.dashboard_dispatch import ClientMessageDispatcher

    class _Conn(ClientMessageDispatcher, ChatSupportMixin, ChatSendMixin):
        """The presser's socket on the chat: its frames and the notes it
        queued for the turn's end recorded; the press's gates are the real
        ones."""

        def __init__(self):
            person = task_store.get_user(sub) or {}
            self.user_sub, self.user_role = sub, person.get("role") or "member"
            self.agent_roles = task_store.get_user_agent_roles(sub)
            self.user_agents = list(self.agent_roles)
            self.user = {"sub": sub, "username": sub, "role": self.user_role}
            self.chat_id, self.agent_name, self.session_id = CID, TEAM, SID
            self.layer, self.streaming = layer, True
            self.notify_connection_id = ""
            self.artifact_queue: list = []
            self.queued: list[dict] = []
            self.frames: list[dict] = []

        def _viewer_context(self):
            from auth.providers import UserContext
            return UserContext(sub=self.user_sub, email="", name="", role=self.user_role,
                               agents=list(self.user_agents), agent_roles=dict(self.agent_roles))

        async def _serves_me(self, pump) -> bool:
            return serves

        def _queue_interaction(self, pump, interaction, chat_id) -> bool:
            self.queued.append(interaction)
            return True

        async def _send_error(self, text):
            self.frames.append({"type": "error", "message": text})

        async def _send(self, frame):
            self.frames.append(frame)
    return _Conn()


def _press(rig, pump, conn, *, month: str = "May") -> tuple[str, str]:
    """One press of the approved button into the running turn; its ack."""
    from ws.dashboard_dispatch import StreamCtx
    msg = {"type": "app_action", "chat_id": CID, "app_id": rig.app, "action_id": "ask", "args": {"month": month}}
    conn.frames.clear()
    asyncio.run(conn._on_app_action(msg, stream=StreamCtx(pump, asyncio.Queue(), CID)))
    _ai._rate.clear()
    [ack] = [f for f in conn.frames if f.get("type") == "app_action_ack"]
    return ack["status"], ack.get("reason", "")


def test_a_press_joins_its_person_s_running_turn_as_a_framed_note(rig):
    """The engine gets the note fenced with the app's trailer, never the bare
    prompt; the press's own record takes it, and nothing waits."""
    pump, layer = _Pump(), _Layer()
    conn = _conn(layer)
    assert _press(rig, pump, conn) == ("steered", "")
    [(sid, text)] = layer.steered
    [interaction] = pump.recorded
    assert sid == SID and text == _ai.frame_text([interaction])
    assert "```text\nAnalyze May for me\n```" in text and text != interaction["prompt"]
    assert conn.queued == [] and pump.typed == [] and pump.press_steers == 1


@pytest.mark.parametrize("earlier", ["a note on the turn", "a note on this socket", "a closed queue's note",
                                     "a message of the person"])
def test_a_press_never_overtakes_an_earlier_note_or_message(rig, earlier):
    """Nothing waits: the press steers. An earlier note or page send of the
    chat, or a message of the person, waits: the press waits behind it."""
    pump, layer = _Pump(), _Layer()
    conn = _conn(layer)
    assert _press(rig, pump, conn, month="May")[0] == "steered"
    if earlier == "a note on the turn":
        pump.artifact_queue.append({"kind": "app_action"})
    elif earlier == "a note on this socket":
        conn.artifact_queue.append({"kind": "app_action", "chat_id": CID})
    elif earlier == "a closed queue's note":
        pump.artifact_leftover.append({"kind": "app_action"})
    else:
        from core.events.common_events import TurnInput

        async def _wait() -> None:
            q = await input_queue.loaded(CID)
            await q.add("q-ana", ANA, TurnInput("and also June"))
        asyncio.run(_wait())
    assert _press(rig, pump, conn, month="June") == ("queued", "")
    assert len(layer.steered) == 1 and [it["prompt"] for it in conn.queued] == ["Analyze June for me"]


def test_a_running_turn_takes_three_notes_and_the_fourth_waits(rig):
    pump, layer = _Pump(), _Layer()
    conn = _conn(layer)
    acks = [_press(rig, pump, conn, month=m)[0] for m in ("May", "June", "July", "August")]
    assert acks == ["steered", "steered", "steered", "queued"]
    assert len(layer.steered) == 3 and [it["prompt"] for it in conn.queued] == ["Analyze August for me"]


def test_a_note_the_engine_does_not_take_waits_and_gives_its_slot_back(rig):
    pump, layer = _Pump(), _Layer(steers=False)
    conn = _conn(layer)
    assert _press(rig, pump, conn) == ("queued", "")
    assert pump.press_steers == 0 and pump.recorded == [] and len(conn.queued) == 1
    layer.steers = True
    assert _press(rig, pump, conn, month="June") == ("steered", "")


def test_a_press_never_stops_or_cuts_the_running_turn(rig, monkeypatch):
    """Neither a press that joins the turn nor one that waits ends it early
    or marks it as cut by a person (a typed message's stop-and-send is its
    own road)."""
    from core.session import session_events
    stops: list = []
    monkeypatch.setattr(chat_steer, "stop_and_send", lambda pump, hand: stops.append(hand))
    monkeypatch.setattr(session_events, "note_user_message", stops.append)
    pump, layer = _Pump(), _Layer()
    conn = _conn(layer)
    assert _press(rig, pump, conn)[0] == "steered"
    pump.artifact_queue.append({"kind": "app_action"})
    assert _press(rig, pump, conn, month="June")[0] == "queued"
    assert stops == [] and pump.stop_and_send == {"fired": False}


def _ben_s_turn_on_a_shared_chat(rig):
    """Ben's turn runs on the agent's shared chat, where Ana presses."""
    from auth.path_policy import SecurityContext
    from core.session.visibility import shared_chat_owner
    desk = "ps-desk"
    agent_store.create_agent(desk, "Shared Desk", default_scope="agent", collaborative=False)
    for sub in (ANA, BEN):
        task_store.add_user_agent(sub, desk, roles.EDITOR, ROOT)
    canonical = task_store.canonical_actions_json(ACTIONS)
    app = task_store.upsert_app(desk, "", None, "brief", title="Brief", rel_path="workspace/apps/brief.html",
                                actions_json=canonical)
    assert task_store.approve_app_actions(app["id"], task_store.actions_sig(canonical), ROOT)
    shared = "ps-shared"
    task_store.create_chat(shared, shared_chat_owner(desk), desk, "default")
    session_state.set_session_mode("s-ben", "default")
    session_state.set_session_security("s-ben", SecurityContext(
        role=roles.EDITOR, username=task_store.get_username_by_sub(BEN) or "", agent=desk, is_admin_agent=False))
    pump = _Pump()
    del _active_pumps[CID]
    pump.chat_id, pump.session_id = shared, "s-ben"
    _active_pumps[shared] = pump
    return app["id"], shared, desk, pump


@pytest.mark.parametrize("road", ["another person's turn on a shared chat", "a session that serves another",
                                  "a turn of nobody", "an engine that takes no steer"])
def test_a_press_joins_no_turn_its_person_could_not_write_into(rig, road):
    """The same press joins Ana's own turn; on each of these roads it never
    reaches the engine, and waits or is refused with the sentences that
    exist."""
    from ws.dashboard_dispatch import NOT_YOUR_TURN, StreamCtx
    own, own_layer = _Pump(), _Layer()
    assert _press(rig, own, _conn(own_layer))[0] == "steered"
    layer = _Layer(supports=road != "an engine that takes no steer")
    if road == "another person's turn on a shared chat":
        app, shared, desk, pump = _ben_s_turn_on_a_shared_chat(rig)
        conn = _conn(layer)
        conn.chat_id, conn.agent_name = shared, desk
        msg = {"type": "app_action", "chat_id": shared, "app_id": app, "action_id": "ask", "args": {"month": "May"}}
        asyncio.run(conn._on_app_action(msg, stream=StreamCtx(pump, asyncio.Queue(), shared)))
        [ack] = [f for f in conn.frames if f.get("type") == "app_action_ack"]
        assert ack["status"] == "unavailable" and "is working in this chat" in ack["reason"]
    else:
        pump = _Pump()
        if road == "a turn of nobody":
            session_state.set_session_mode(SID, "auto")
            from core.session import session_state as _ss
            assert _ss.runs_for_nobody(SID, CID)
        conn = _conn(layer, serves=road != "a session that serves another")
        status, reason = _press(rig, pump, conn)
        expected = ("unavailable", NOT_YOUR_TURN) if road == "a session that serves another" else ("queued", "")
        assert (status, reason) == expected
    assert layer.steered == [] and pump.recorded == []


@pytest.mark.parametrize("case", ["her own turn", "a turn of nobody", "an engine that takes no steer",
                                  "her earlier message waits"])
def test_a_press_and_a_typed_message_of_the_same_moment_take_the_same_verdict(rig, case):
    """Whose turn a note joins: exactly where the same person's typed message
    would steer at that moment, through the same steer and the same hand, so
    it runs and is paid as the turn it joins."""
    from core.events.common_events import TurnInput

    def world():
        input_queue._registry.clear()
        pump, layer = _Pump(), _Layer(supports=case != "an engine that takes no steer")
        session_state.set_session_mode(SID, "auto" if case == "a turn of nobody" else "default")
        if case == "her earlier message waits":
            async def _wait() -> None:
                q = await input_queue.loaded(CID)
                await q.add("q-earlier", ANA, TurnInput("first"))
            asyncio.run(_wait())
        return pump, layer

    pump, layer = world()
    pressed = _press(rig, pump, _conn(layer))[0] == "steered"
    pump, layer = world()

    async def _typed() -> str:
        async def prepare():
            return TurnInput("Analyze May for me")
        answer = await chat_steer.hand_over(pump, chat_steer.Hand(sub=ANA, layer=layer, told=SimpleNamespace(
            told_of_work=None)), prepare, queue_only=False, serves_hand=_serves)
        return answer.outcome

    async def _serves() -> bool:
        return True
    typed = asyncio.run(_typed()) == chat_steer.STEERED
    assert pressed == typed == (case == "her own turn")


def test_a_press_the_engine_took_after_the_turn_ended_is_recorded_late_and_waits_if_unread(rig, monkeypatch):
    """The steer landed while the pump finished: the late twin writes the
    app's row; when the engine left with nothing after it, the note also
    waits again for the next turn."""
    late: list = []

    async def _late(chat_id, interaction):
        late.append((chat_id, interaction["prompt"]))
    monkeypatch.setattr(input_queue, "record_press_steer_late", _late)
    pump, layer = _Pump(done=False), _Layer()
    conn = _conn(layer)
    pump.is_done = False

    async def steer_then_end(pump_, hand, item, *, behind=lambda: False, lane=None):
        layer.steered.append((SID, item.cli_text))
        pump_.is_done = True
        return True
    monkeypatch.setattr(chat_steer, "steer_into", steer_then_end)
    assert _press(rig, pump, conn) == ("steered", "")
    assert late == [(CID, "Analyze May for me")] and conn.queued == []
    pump.is_done, pump.unread = False, True
    assert _press(rig, pump, conn, month="June") == ("steered", "")
    assert [it["prompt"] for it in conn.queued] == ["Analyze June for me"]


def test_the_road_between_turns_and_a_page_s_free_form_send_never_steer(rig):
    """A press on the door at rest while a stream of this socket runs waits on
    the turn's queue, as before; only the door at work joins a turn."""
    pump, layer = _Pump(), _Layer()
    pump.queue_artifact = lambda interaction: pump.artifact_queue.append(interaction) is None
    conn = _conn(layer)
    assert _press(rig, pump, conn)[0] == "steered"
    msg = {"type": "app_action", "chat_id": CID, "app_id": rig.app, "action_id": "ask", "args": {"month": "June"}}
    conn.frames.clear()
    asyncio.run(conn._on_app_action(msg))
    [ack] = [f for f in conn.frames if f.get("type") == "app_action_ack"]
    assert ack["status"] == "queued" and len(layer.steered) == 1
    assert [it["prompt"] for it in pump.artifact_queue] == ["Analyze June for me"]
    # A page's free-form send at work, which no approval covers, waits too.
    import secrets

    from ws.dashboard_dispatch import StreamCtx
    token = secrets.token_urlsafe(32)
    task_store.create_media_token(token, "/tmp/artifact.html", mime="text/html", media_kind="ui", chat_id=CID,
                                  session_id="", expires_at="")
    conn.frames.clear()
    asyncio.run(conn._on_artifact_interaction(
        {"type": "artifact_interaction", "chat_id": CID, "token": token, "title": "Poll", "payload": {"vote": 1}},
        stream=StreamCtx(pump, asyncio.Queue(), CID)))
    [ack] = [f for f in conn.frames if f.get("type") == "artifact_ack"]
    assert ack["status"] == "queued" and len(layer.steered) == 1 and conn.queued[-1]["payload"] == {"vote": 1}


def test_no_route_delivers_a_note_outside_the_chat(rig):
    """An app's own handler, a link's visitor and the action routes never
    deliver a prompt button's note: only a chat's socket does, through its
    two doors."""
    from fastapi import HTTPException

    from api.apps import app_actions
    from auth.providers import UserContext
    row = task_store.get_app(rig.app)
    ana = UserContext(sub=ANA, email="", name="", role="member", agents=[TEAM], agent_roles={TEAM: roles.EDITOR})
    for kw in ({"u": ana}, {"u": None, "actor": "share:link-1"}, {"u": None, "handler": "on_event"}):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(app_actions._run_action(row, "ask", {"month": "May"}, **kw))
        assert exc.value.status_code == 400 and exc.value.detail == "This action is delivered through the chat"


# -- the record: the press's own, in the pump ---------------------------------

def _interaction(rig) -> dict:
    interaction, err = _ai.validate_app_action(CID, TEAM, ANA, rig.app, "ask", {"month": "May"})
    assert interaction is not None, err
    return interaction


def _rows(cid: str) -> list[dict]:
    from storage.pg import get_conn
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT role, event_type, event_data FROM chat_messages WHERE chat_id=%s ORDER BY id", (cid,)
        ).fetchall()]


def test_a_steered_note_is_the_app_s_row_never_the_person_s(rig):
    """Through the pump's own reader: one ``app_action`` event row marked
    steered after the blocks so far, its frame forwarded in place with the
    mark; no person's row, no title, no new engine turn, and the agent's
    open question still waits for its person."""
    from core.events import chat_writer, stream_pump
    from core.events.common_events import CommonEvent
    from core.events.pump_queue import PRESS_STEERED
    from storage.pg import get_conn
    from ws import wire_events as wire
    interaction = _interaction(rig)
    # A task run's chat with no title yet: a person's row there would stamp it.
    run_chat = "task-ps-run"
    task_store.create_chat(run_chat, ANA, TEAM, "auto", source_type="task")
    with get_conn() as conn:
        conn.execute("UPDATE chats SET title='' WHERE id=%s", (run_chat,))
        conn.commit()

    async def run() -> tuple[list[dict], dict]:
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=run_chat, session_id=SID, producer=producer,
                                          event_queue=asyncio.Queue(), perm_queue=None)
        viewer = pump.attach()
        pump._asked = True
        pump.press_steers = 2
        assert pump.record_press_steer(interaction) is True
        event: CommonEvent = pump.event_queue.get_nowait()
        assert event.type == PRESS_STEERED
        await pump._on_accept_event(event)
        await chat_writer.submit(run_chat, lambda: None, label="flush")
        producer.cancel()
        frames = []
        while not viewer.empty():
            frames.append(viewer.get_nowait())
        return frames, {"asked": pump._asked, "in_flight": pump.accepts_in_flight, "unread": pump._presses_unread,
                        "count": pump.press_steers}
    frames, state = asyncio.run(run())
    rows = _rows(run_chat)
    assert [r["role"] for r in rows] == ["event"] and rows[0]["event_type"] == wire.APP_ACTION
    assert json.loads(rows[0]["event_data"]) == {**json.loads(artifact_events.event_row_json(interaction)),
                                                 "steered": True}
    assert (task_store.get_chat(run_chat) or {}).get("title") == ""
    [frame] = [f for f in frames if f.get("pump_type") == wire.APP_ACTION]
    assert frame["steered"] is True and frame["prompt"] == "Analyze May for me"
    assert state == {"asked": True, "in_flight": 0, "unread": [interaction], "count": 2}


def test_the_running_pump_s_own_loop_records_a_steered_note(rig):
    """The event goes through the loop that reads the engine's events, so its
    row lands where the stream is when the engine took the note."""
    from core.events import stream_pump
    from ws import wire_events as wire
    interaction = _interaction(rig)

    async def run() -> list[dict]:
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=CID, session_id=SID, producer=producer,
                                          event_queue=asyncio.Queue(), perm_queue=None)
        pump.start()
        assert pump.record_press_steer(interaction) is True
        for _ in range(200):
            rows = await asyncio.to_thread(_rows, CID)
            if rows:
                break
            await asyncio.sleep(0.01)
        producer.cancel()
        await asyncio.wait({pump._task}, timeout=5)
        return rows
    rows = asyncio.run(run())
    assert [(r["role"], r["event_type"]) for r in rows] == [("event", wire.APP_ACTION)]
    assert json.loads(rows[0]["event_data"])["steered"] is True


def test_a_note_the_engine_never_read_outlives_the_turn_s_cost_and_waits_again(rig):
    """The cost of the calls a turn made, put ahead of its lost ending, is
    nothing the engine said: an app's note steered in before it waits again
    for the next turn, through the pump's own loop."""
    from core.events import stream_pump, turn_ending
    from core.events.common_events import ERROR, METADATA, CommonEvent
    interaction = _interaction(rig)

    async def run() -> list[dict]:
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=CID, session_id=SID, producer=producer,
                                          event_queue=asyncio.Queue(), perm_queue=None)
        pump.start()
        assert pump.record_press_steer(interaction) is True
        for _ in range(200):
            if pump._presses_unread:
                break
            await asyncio.sleep(0.01)
        pump.event_queue.put_nowait(CommonEvent(type=METADATA, data={
            "cost_usd": 0.07, "cost_is_delta": True, "cost_only": True, "input_tokens": 500}))
        pump.event_queue.put_nowait(CommonEvent(type=ERROR, data={
            "message": "gone", "ending": turn_ending.TurnEnding(reason=turn_ending.LOST, detail="gone").as_dict()}))
        await asyncio.wait({pump._task}, timeout=5)
        producer.cancel()
        return list(pump.artifact_leftover)
    assert asyncio.run(run()) == [interaction]


def test_a_note_steered_after_the_pump_ended_is_still_the_app_s_row(rig, monkeypatch):
    from ws import wire_events as wire
    told: list = []
    monkeypatch.setattr(input_queue, "fan_out", lambda chat_id, frame, **kw: told.append(frame) or set())
    interaction = _interaction(rig)
    asyncio.run(input_queue.record_press_steer_late(CID, interaction))
    rows = _rows(CID)
    assert [(r["role"], r["event_type"]) for r in rows] == [("event", wire.APP_ACTION)]
    assert json.loads(rows[0]["event_data"])["steered"] is True
    assert [(f["type"], f.get("steered")) for f in told] == [(wire.APP_ACTION, True)]


def test_the_count_of_notes_starts_over_with_each_engine_turn_and_an_unread_note_waits_again(rig):
    from core.events import stream_pump
    interaction = _interaction(rig)

    async def run():
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=CID, session_id=SID, producer=producer,
                                          event_queue=asyncio.Queue(), perm_queue=None)
        pump.press_steers = 3
        pump._engine_turn_begins()
        count = pump.press_steers
        pump._presses_unread.append(interaction)
        pump._unread_presses_wait()
        producer.cancel()
        return count, list(pump.artifact_leftover), list(pump._presses_unread)
    count, leftover, unread = asyncio.run(run())
    assert count == 0 and leftover == [interaction] and unread == []


def _bare_pump():
    """A dashboard turn's own pump on ``CID`` with no loop running: the test
    hands its events to the readers."""
    from core.events.stream_pump import ChatStreamPump
    producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    pump = ChatStreamPump(chat_id=CID, session_id=SID, producer=producer,
                          event_queue=asyncio.Queue(), perm_queue=None)
    pump._init_live_state()
    return pump


def _forget(pump) -> None:
    from core.session.session_state import _chat_streaming_state
    pump.producer.cancel()
    _active_pumps.pop(pump.chat_id, None)
    _chat_streaming_state.pop(pump.chat_id, None)


def test_the_viewer_s_socket_sends_a_steered_note_with_its_mark(rig):
    """The page draws a note inside the running reply only from a frame with
    the mark: the socket that streams the turn to a page sends the pump's
    item whole, as the stored row and the late twin's frame carry it. A note
    that waited goes out without the mark, as before."""
    from core.events import chat_writer
    from ws import wire_events as wire
    from ws.dashboard_chat_stream import ChatStreamMixin
    interaction = _interaction(rig)
    sent: list[dict] = []

    async def _send(frame):
        sent.append(frame)

    async def run() -> None:
        pump = _bare_pump()
        try:
            viewer = pump.attach()
            assert pump.record_press_steer(interaction) is True
            await pump._on_accept_event(pump.event_queue.get_nowait())
            await chat_writer.drain(CID, timeout=5)
            items = []
            while not viewer.empty():
                items.append(viewer.get_nowait())
            [steered] = [i for i in items if i.get("pump_type") == wire.APP_ACTION]
            waited = artifact_events.ws_frame(interaction, CID)
            waited["pump_type"] = waited.pop("type")
            socket = SimpleNamespace(_send=_send)
            for item in (steered, waited):
                assert await ChatStreamMixin._stream_pump_item(socket, item, CID, {}) is False
        finally:
            _forget(pump)
    asyncio.run(run())
    assert sent == [artifact_events.ws_frame(interaction, CID, steered=True),
                    artifact_events.ws_frame(interaction, CID)]


def _marks(cid: str = CID) -> list:
    """Each app row's steered mark, in order."""
    return [json.loads(r["event_data"]).get("steered") for r in _rows(cid) if r["event_type"] == "app_action"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "waits"), [("exited", 1), ("lost", 1), ("silent", 1), ("error", 0)])
async def test_a_note_taken_as_its_turn_ends_is_read_by_the_tail(rig, reason, waits):
    """A note the engine took while its turn's ending is shown is read by
    the pump's tail after the loop's last read: its marked row, and one copy
    waiting for the next turn when the ending leaves it unread."""
    from core.events import chat_writer, turn_ending
    interaction = _interaction(rig)
    pump = _bare_pump()
    try:
        assert pump.record_press_steer(interaction) is True
        await pump.show_card(turn_ending.TurnEnding(reason=reason, detail="gone"), {"type": "error"})
        await pump._persist_tail()
        await chat_writer.drain(CID, timeout=5)
        assert _marks() == [True]
        assert pump.artifact_leftover == [interaction][:waits] and pump.accepts_in_flight == 0
    finally:
        _forget(pump)


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "waits"), [("lost", True), ("error", False)])
async def test_a_note_taken_after_its_pump_is_done_keeps_the_endings_verdict(rig, monkeypatch, reason, waits):
    """The engine took the note as the pump finished: the done pump takes no
    record, the late twin writes the marked row, and the ending's verdict
    says whether the door queues the note again."""
    from core.events import chat_writer, turn_ending
    monkeypatch.setattr(input_queue, "fan_out", lambda chat_id, frame, **kw: set())
    interaction = _interaction(rig)
    pump = _bare_pump()
    try:
        await pump.show_card(turn_ending.TurnEnding(reason=reason, detail="gone"), {"type": "error"})
        await pump._persist_tail()
        assert pump.record_press_steer(interaction) is False and pump.queue_closed
        await input_queue.record_press_steer_late(CID, interaction)
        await chat_writer.drain(CID, timeout=5)
        assert _marks() == [True]
        assert pump.leaves_steers_unread() is waits
    finally:
        _forget(pump)


def _agent_work(kind: str) -> tuple[str, str]:
    """A chat the agent works in as itself, its turn running: (chat, source)."""
    from core.session import visibility
    if kind == "a delegated lane":
        cid = "ps-lane"
        task_store.create_chat(cid, visibility.shared_chat_owner(TEAM), TEAM, "auto", origin="delegated")
        return cid, session_kind.DASHBOARD.source_type
    cid = "task-run-ps-agent-run"
    task_store.create_chat(cid, visibility.task_chat_owner(TEAM), TEAM, "auto", source_type="task")
    task_store.create_run(session_kind.run_id_of_chat(cid), "dyn-ps", TEAM, "delegate", None, "go", "scheduled",
                          "agent", ANA)
    return cid, session_kind.TASK.source_type


@pytest.mark.parametrize("kind", ["a delegated lane", "a task run of the agent"])
@pytest.mark.parametrize("who", [ANA, BEN])
def test_on_the_agent_s_own_work_a_press_and_a_typed_message_take_the_same_verdict(rig, kind, who):
    """Decision 43 on the agent's own work: an editor's press joins a lane's
    or a task run's turn where their typed message of the same moment does,
    through the same steer, and so runs as that work."""
    from core.events.common_events import TurnInput
    from ws.dashboard_dispatch import StreamCtx
    cid, source = _agent_work(kind)
    session_state.set_session_mode(SID, "auto")

    def pump_on() -> _Pump:
        input_queue._registry.clear()
        pump = _Pump()
        _active_pumps.pop(CID, None)
        pump.chat_id, pump.source_type = cid, source
        _active_pumps[cid] = pump
        return pump

    layer = _Layer()
    pump = pump_on()
    conn = _conn(layer, sub=who)
    conn.chat_id = cid
    msg = {"type": "app_action", "chat_id": cid, "app_id": rig.app, "action_id": "ask", "args": {"month": "May"}}
    asyncio.run(conn._on_app_action(msg, stream=StreamCtx(pump, asyncio.Queue(), cid)))
    _ai._rate.clear()
    pressed = [(f["status"], f.get("reason", "")) for f in conn.frames if f.get("type") == "app_action_ack"]
    assert (pressed, len(layer.steered), len(pump.recorded), conn.queued) == ([("steered", "")], 1, 1, [])

    layer = _Layer()
    pump = pump_on()

    async def prepare():
        return TurnInput("Analyze May for me")
    answer = asyncio.run(chat_steer.hand_over(
        pump, chat_steer.Hand(sub=who, layer=layer, told=SimpleNamespace(told_of_work=None)), prepare,
        queue_only=False))
    assert (answer.outcome, answer.sentence, len(layer.steered), len(pump.typed)) == ("steered", "", 1, 1)
