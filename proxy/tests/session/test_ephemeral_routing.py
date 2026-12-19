"""End-of-turn alert emission policy — fire_ephemeral routing + the pump gate.

Pins the decision table row by row:

- **pump path** (defaults): origin-routed — a browser-origin chat pings THAT
  connection and never FCM; an app-origin chat pushes only when backgrounded;
  the no-origin fallthrough keeps the legacy activity rule.
- **interactive** terminals: presence overlay — while any dashboard connection
  is active, the alert takes ``turn_complete`` frames to the active
  connections INSTEAD of the FCM/silent fallthroughs.
- **cli_attached** (otodock terminal owns the session): the recorded origin is
  ignored and only ACTIVE dashboard presence suppresses the push — the CLI
  attachment itself never does. The always-push row is the regression pin.
- **task runs**: the pump's ``source_type == "task"`` never fires the alert
  (completion is the task's ``notification_mode`` contract); a continued
  task chat rides the normal ``"chat"`` pump and keeps it.

Connection/origin state is swapped per-test via monkeypatch; the FCM leg is
stubbed at ``push_sender.send_fcm``.
"""
import asyncio

import pytest

import services.notifications.notification_manager as nm
from services.notifications import chat_broadcasts, connections, file_updates

pytestmark = pytest.mark.asyncio


def _conn(cid, *, active, platform="web", away=False):
    return nm.ConnectionInfo(
        connection_id=cid, queue=asyncio.Queue(), active=active,
        platform=platform, away=away,
    )


def _frames(conn):
    out = []
    while not conn.queue.empty():
        out.append(conn.queue.get_nowait())
    return out


@pytest.fixture
def routing(monkeypatch):
    """Fresh connection/origin state + a captured FCM leg."""
    sent_fcm = []

    async def fake_send_fcm(token, payload, platform="android"):
        sent_fcm.append(payload)

    import services.notifications.push_sender as ps
    from storage.automation import notification_store as ns
    monkeypatch.setattr(ps, "send_fcm", fake_send_fcm)
    monkeypatch.setattr(ns, "get_push_subscriptions",
                        lambda u: [{"platform": "android", "subscription_data": "tok"}])
    monkeypatch.setattr(nm, "_install_id", lambda: "INST")
    _user_connections = {}
    monkeypatch.setattr(connections, "_user_connections", _user_connections)
    monkeypatch.setattr(chat_broadcasts, "_user_connections", _user_connections)
    monkeypatch.setattr(file_updates, "_user_connections", _user_connections)
    monkeypatch.setattr(nm, "_chat_turn_origin", {})
    return {"fcm": sent_fcm}


# --- pump path (defaults) — origin routing, unchanged -----------------------


async def test_pump_browser_origin_pings_that_conn_only(routing):
    # active=False, away=False = a HIDDEN origin tab: frame only, never FCM
    # (same-machine multitasking must not buzz the phone).
    c_origin = _conn("c1", active=False)
    c_other = _conn("c2", active=True)
    connections._user_connections["u"] = [c_origin, c_other]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert [f["type"] for f in _frames(c_origin)] == ["turn_complete"]
    assert _frames(c_other) == []
    assert routing["fcm"] == []


async def test_a_mid_turn_ping_rides_the_origin_live_queue(routing):
    """A prompt's "needs your input" fires while the origin socket streams
    the chat: its notification queue drains only after the turn, the live
    queue during it."""
    c_origin = nm.ConnectionInfo(connection_id="c1", queue=asyncio.Queue(), active=False,
                                 platform="web", live_queue=nm.LiveQueue())
    connections._user_connections["u"] = [c_origin]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", mid_turn=True)
    assert _frames(c_origin) == []
    assert c_origin.live_queue.get_nowait()["type"] == "turn_complete"
    assert routing["fcm"] == []
    # Away: the frame still rides the live queue, and the phone hears it.
    c_origin.away = True
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", mid_turn=True)
    assert c_origin.live_queue.get_nowait()["type"] == "turn_complete"
    assert len(routing["fcm"]) == 1


async def test_an_alert_answered_during_its_reads_sends_nothing_more(routing, monkeypatch):
    """A card answered while the alert reads the person's place: no frame and no
    push, and the caller hears that nothing went out. Answered while the push's
    own reads run: the away origin's frame is out, the push is not."""
    from storage.automation import notification_store as ns
    c_origin = nm.ConnectionInfo(connection_id="c1", queue=asyncio.Queue(), active=False,
                                 platform="web", live_queue=nm.LiveQueue())
    connections._user_connections["u"] = [c_origin]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    waits = {"card": True}

    def answered_during(read):
        def run(*a):
            waits["card"] = False
            return read(*a)
        return run

    with monkeypatch.context() as m:
        m.setattr(nm, "_may_hear_of_chat", answered_during(lambda *a: True))
        assert await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", mid_turn=True,
                                       still_due=lambda: waits["card"]) is False
    assert len(c_origin.live_queue) == 0 and _frames(c_origin) == [] and routing["fcm"] == []
    c_origin.away, waits["card"] = True, True
    monkeypatch.setattr(ns, "get_push_subscriptions", answered_during(ns.get_push_subscriptions))
    assert await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", mid_turn=True,
                                   still_due=lambda: waits["card"]) is True
    assert c_origin.live_queue.get_nowait()["type"] == "turn_complete" and routing["fcm"] == []


async def test_a_push_withdrawn_with_nothing_framed_says_nothing_went_out(routing, monkeypatch):
    """An app in the background takes the alert as a push alone: a card answered
    while the push's reads run gets no push, and the caller hears that nothing
    went out."""
    from storage.automation import notification_store as ns
    nm._chat_turn_origin["chat-1"] = ("c1", "android")
    waits = {"card": True}
    read = ns.get_push_subscriptions

    def answered_during(*a):
        waits["card"] = False
        return read(*a)

    monkeypatch.setattr(ns, "get_push_subscriptions", answered_during)
    assert await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", mid_turn=True,
                                   still_due=lambda: waits["card"]) is False
    assert routing["fcm"] == []


async def test_a_mid_turn_ping_without_a_live_queue_takes_the_notification_queue(routing):
    c_origin = _conn("c1", active=False)
    connections._user_connections["u"] = [c_origin]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", mid_turn=True)
    assert [f["type"] for f in _frames(c_origin)] == ["turn_complete"]


async def test_pump_browser_origin_away_pushes_too(routing):
    # Dashboard visibly open but input-idle: the frame still plays the local
    # toast/sound AND the FCM leg runs — the user stepped away from the screen.
    c_origin = _conn("c1", active=False, away=True)
    connections._user_connections["u"] = [c_origin]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert [f["type"] for f in _frames(c_origin)] == ["turn_complete"]
    assert len(routing["fcm"]) == 1


async def test_pump_browser_origin_away_defers_to_other_active(routing):
    # Away origin + a genuinely active connection elsewhere: the engaged
    # device covers it — origin frame only, no push.
    c_origin = _conn("c1", active=False, away=True)
    c_other = _conn("c2", active=True)
    connections._user_connections["u"] = [c_origin, c_other]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert [f["type"] for f in _frames(c_origin)] == ["turn_complete"]
    assert _frames(c_other) == []
    assert routing["fcm"] == []


async def test_pump_browser_origin_gone_drops(routing):
    # A browser chat never buzzes the phone, even with another tab active.
    c_other = _conn("c2", active=True)
    connections._user_connections["u"] = [c_other]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert _frames(c_other) == []
    assert routing["fcm"] == []


async def test_pump_android_origin_foreground_silent(routing):
    c_app = _conn("c1", active=True, platform="android")
    connections._user_connections["u"] = [c_app]
    nm._chat_turn_origin["chat-1"] = ("c1", "android")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert _frames(c_app) == []
    assert routing["fcm"] == []


async def test_pump_android_origin_backgrounded_pushes(routing):
    # The pump path stays origin-routed: an app-origin chat pushes when the
    # app is backgrounded, even while a browser tab is active elsewhere.
    c_app = _conn("c1", active=False, platform="android")
    c_web = _conn("c2", active=True)
    connections._user_connections["u"] = [c_app, c_web]
    nm._chat_turn_origin["chat-1"] = ("c1", "android")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert _frames(c_web) == []
    assert len(routing["fcm"]) == 1


async def test_pump_no_origin_active_conn_silent(routing):
    c = _conn("c1", active=True)
    connections._user_connections["u"] = [c]
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert _frames(c) == []
    assert routing["fcm"] == []


async def test_pump_no_origin_no_active_pushes(routing):
    connections._user_connections["u"] = [_conn("c1", active=False)]
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert len(routing["fcm"]) == 1
    assert routing["fcm"][0]["ephemeral"] is True


async def test_an_iphone_token_gets_the_push_as_an_ios_one(monkeypatch):
    sent = []

    async def fake_send_fcm(token, payload, platform="android"):
        sent.append((token, platform))

    import services.notifications.push_sender as ps
    from storage.automation import notification_store as ns
    monkeypatch.setattr(ps, "send_fcm", fake_send_fcm)
    monkeypatch.setattr(ns, "get_push_subscriptions", lambda u: [
        {"platform": "android", "subscription_data": "tok-a"},
        {"platform": "ios", "subscription_data": "tok-i"},
        {"platform": "web", "subscription_data": "{}"},
    ])
    monkeypatch.setattr(nm, "_install_id", lambda: "INST")
    _user_connections = {}
    monkeypatch.setattr(connections, "_user_connections", _user_connections)
    monkeypatch.setattr(chat_broadcasts, "_user_connections", _user_connections)
    monkeypatch.setattr(file_updates, "_user_connections", _user_connections)
    monkeypatch.setattr(nm, "_chat_turn_origin", {})
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1")
    assert sorted(sent) == [("tok-a", "android"), ("tok-i", "ios")]


# --- interactive presence overlay --------------------------------------------


async def test_interactive_no_origin_active_conns_get_frames(routing):
    # Where the pump path stays silent, an interactive turn end reaches the
    # engaged dashboard as turn_complete frames on every active connection.
    c_active1 = _conn("c1", active=True)
    c_active2 = _conn("c2", active=True)
    c_idle = _conn("c3", active=False)
    connections._user_connections["u"] = [c_active1, c_active2, c_idle]
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", interactive=True)
    assert [f["chat_id"] for f in _frames(c_active1)] == ["chat-1"]
    assert [f["chat_id"] for f in _frames(c_active2)] == ["chat-1"]
    assert _frames(c_idle) == []
    assert routing["fcm"] == []


async def test_interactive_android_origin_backgrounded_prefers_dashboard(routing):
    # Backgrounded app origin + a focused browser: the in-app path wins.
    c_app = _conn("c1", active=False, platform="android")
    c_web = _conn("c2", active=True)
    connections._user_connections["u"] = [c_app, c_web]
    nm._chat_turn_origin["chat-1"] = ("c1", "android")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", interactive=True)
    assert [f["type"] for f in _frames(c_web)] == ["turn_complete"]
    assert routing["fcm"] == []


async def test_interactive_browser_origin_still_pings_origin(routing):
    c_origin = _conn("c1", active=False)
    c_active = _conn("c2", active=True)
    connections._user_connections["u"] = [c_origin, c_active]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", interactive=True)
    assert [f["type"] for f in _frames(c_origin)] == ["turn_complete"]
    assert _frames(c_active) == []
    assert routing["fcm"] == []


async def test_interactive_no_presence_pushes(routing):
    # No active presence → FCM; the idle-but-open web dashboard still gets the
    # frame so it toasts alongside the push (the user may be looking).
    c_idle = _conn("c1", active=False)
    connections._user_connections["u"] = [c_idle]
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", interactive=True)
    assert len(routing["fcm"]) == 1
    assert [f["type"] for f in _frames(c_idle)] == ["turn_complete"]


async def test_interactive_browser_origin_away_frames_once_and_pushes(routing):
    # Interactive turn, away browser origin, everything else idle: the origin
    # gets exactly ONE frame (not re-framed by the idle-web loop), other idle
    # web conns get theirs, android stays FCM-only — and the push fires.
    c_origin = _conn("c1", active=False, away=True)
    c_idle = _conn("c2", active=False)
    c_app = _conn("c3", active=False, platform="android")
    connections._user_connections["u"] = [c_origin, c_idle, c_app]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", interactive=True)
    assert [f["type"] for f in _frames(c_origin)] == ["turn_complete"]
    assert [f["type"] for f in _frames(c_idle)] == ["turn_complete"]
    assert _frames(c_app) == []
    assert len(routing["fcm"]) == 1


async def test_interactive_browser_origin_away_prefers_other_active(routing):
    # Away origin but someone is genuinely active on another device: frames to
    # the origin + the active conns, no push.
    c_origin = _conn("c1", active=False, away=True)
    c_active = _conn("c2", active=True)
    connections._user_connections["u"] = [c_origin, c_active]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral("u", "T", "B", chat_id="chat-1", interactive=True)
    assert [f["type"] for f in _frames(c_origin)] == ["turn_complete"]
    assert [f["type"] for f in _frames(c_active)] == ["turn_complete"]
    assert routing["fcm"] == []


async def test_set_connection_active_away_lifecycle():
    q: asyncio.Queue = asyncio.Queue()
    connections._user_connections["u2"] = [nm.ConnectionInfo(connection_id="c1", queue=q)]
    nm.set_connection_active("u2", "c1", False, away=True)
    conn = nm.get_connection("u2", "c1")
    assert (conn.active, conn.away) == (False, True)
    nm.set_connection_active("u2", "c1", True)
    assert (conn.active, conn.away) == (True, False)
    # away can never ride an active connection
    nm.set_connection_active("u2", "c1", True, away=True)
    assert (conn.active, conn.away) == (True, False)
    connections._user_connections.pop("u2", None)


# --- otodock CLI attachment — always-push regression pins --------------------


async def test_cli_attached_always_pushes_without_active_presence(routing):
    # THE regression pin: an open otodock terminal, a stale viewer origin from
    # before the takeover, and idle (connected-but-inactive) dashboard
    # connections — the phone push MUST still fire. A CLI attachment is not
    # dashboard presence, and the stale origin must never swallow the push.
    c_stale = _conn("c1", active=False)  # the superseded viewer, still connected
    connections._user_connections["u"] = [c_stale]
    nm._chat_turn_origin["chat-1"] = ("c1", "web")
    await nm.fire_ephemeral(
        "u", "T", "B", chat_id="chat-1", interactive=True, cli_attached=True,
    )
    assert _frames(c_stale) == []
    assert len(routing["fcm"]) == 1


async def test_cli_attached_no_connections_pushes(routing):
    await nm.fire_ephemeral(
        "u", "T", "B", chat_id="chat-1", interactive=True, cli_attached=True,
    )
    assert len(routing["fcm"]) == 1


async def test_cli_attached_active_dashboard_takes_in_app_path(routing):
    # Dashboard presence (a genuinely active client) is the ONE thing that
    # suppresses the CLI-attached push — the frames fire instead.
    c_active = _conn("c1", active=True)
    connections._user_connections["u"] = [c_active]
    await nm.fire_ephemeral(
        "u", "T", "B", chat_id="chat-1", interactive=True, cli_attached=True,
    )
    assert [f["type"] for f in _frames(c_active)] == ["turn_complete"]
    assert routing["fcm"] == []


# --- pump emission gate — task runs -------------------------------------------


def _pump(source_type):
    from core.events.stream_pump import ChatStreamPump
    return ChatStreamPump(
        chat_id="task-42", session_id="sid-1", producer=None,
        event_queue=asyncio.Queue(), perm_queue=None, source_type=source_type,
    )


@pytest.fixture
def pump_end(monkeypatch):
    """Stub the pump's end-of-turn collaborators; returns the recorded calls."""
    calls = {"ready": [], "ephemeral": []}

    async def fake_fire_ephemeral(user_sub, title, body, chat_id=None, **kw):
        calls["ephemeral"].append((user_sub, chat_id))
        calls.setdefault("words", []).append((title, body))

    from core.events import stream_pump as sp
    monkeypatch.setattr(sp.task_store, "get_chat",
                        lambda cid: {"user_sub": "u", "agent": "researcher"})
    monkeypatch.setattr(sp.task_store, "get_active_meeting_for_chat", lambda cid: None)
    monkeypatch.setattr(sp.notification_manager, "broadcast_chat_status",
                        lambda u, c, s, agent="": calls["ready"].append((c, s)))
    monkeypatch.setattr(sp.notification_manager, "fire_ephemeral", fake_fire_ephemeral)
    return calls


# --- chat_status fan-out — shared-only chats route to the agent's users -------


async def test_chat_status_targets_plain_owner():
    from services.notifications import notification_manager as nm
    assert nm.chat_status_targets("user-1", "researcher") == ["user-1"]
    assert nm.chat_status_targets("", "researcher") == []


async def test_chat_status_targets_shared_owner(monkeypatch):
    # The synthetic agent:: owner has no connections of its own — the fan-out
    # resolves to every user of the agent (same set the notification system
    # uses for scope="agent"). Read from a worker thread: a fan-out's first
    # read on the loop answers nobody while its entry fills.
    from core.session import visibility
    from services.notifications import notification_manager as nm
    monkeypatch.setattr(nm.notification_store, "get_agent_members",
                        lambda agent: [("alice", "viewer"), ("bob", "editor")] if agent in ("so", "co") else [])
    monkeypatch.setattr(visibility, "is_shared_only", lambda agent: agent == "so")
    assert await asyncio.to_thread(nm.chat_status_targets, "agent::so", "so") == ["bob"]
    # Off a Shared-only agent the owner is a delegated worker: the same tier.
    assert await asyncio.to_thread(nm.chat_status_targets, "agent::co", "co") == ["bob"]
    assert nm.chat_status_targets("agent::so", "") == []


_END_ROW = {"user_sub": "u", "agent": "researcher"}  # what the turn-end job returns


async def test_task_pump_broadcasts_ready_but_never_pings(pump_end):
    _pump("task")._fire_end_of_turn(_END_ROW, False, "researcher")
    await asyncio.sleep(0)
    assert pump_end["ready"] == [("task-42", "ready")]
    assert pump_end["ephemeral"] == []


async def test_continued_task_chat_pump_keeps_ping(pump_end):
    # A re-warmed task chat runs through the dashboard pump (source_type
    # "chat") — its follow-up turns keep the end-of-turn ping.
    _pump("chat")._fire_end_of_turn(_END_ROW, False, "researcher")
    await asyncio.sleep(0)
    assert pump_end["ready"] == [("task-42", "ready")]
    assert pump_end["ephemeral"] == [("u", "task-42")]


async def test_a_plain_turn_end_says_finished(pump_end):
    _pump("chat")._fire_end_of_turn(_END_ROW, False, "researcher")
    await asyncio.sleep(0)
    assert pump_end["words"] == [("researcher finished", "Response ready")]


@pytest.mark.parametrize("tool", ["AskUserQuestion", "request_user_input", "request_user_input_async"])
async def test_a_turn_that_asked_says_an_answer_is_waited_for(pump_end, tool):
    # The terminal's words, on either engine: the question's card ended the
    # turn and the person's next message is the answer.
    pump = _pump("chat")
    await pump._handle_perm_event({"event_type": "question", "tool_name": tool,
                                   "tool_input": {"questions": [{"title": "Which colour?"}]}})
    pump._fire_end_of_turn(_END_ROW, False, "researcher")
    await asyncio.sleep(0)
    assert pump_end["words"] == [("researcher needs your input", "Waiting for your answer")]


async def test_the_persons_next_turn_clears_the_question(pump_end, monkeypatch):
    # The answer queued behind the turn runs in the same pump: its end is a
    # plain one.
    pump = _pump("chat")
    await pump._handle_perm_event({"event_type": "question", "tool_name": "AskUserQuestion",
                                   "tool_input": {"questions": []}})
    monkeypatch.setattr(pump, "_save_turn_blocks", lambda *a, **k: None)
    await pump._accept_queue_turn({"inputs": []})
    pump._fire_end_of_turn(_END_ROW, False, "researcher")
    await asyncio.sleep(0)
    assert pump_end["words"] == [("researcher finished", "Response ready")]


async def test_a_codex_plan_left_for_review_says_the_plan_waits(pump_end):
    # A Codex plan's card comes as its turn ends, nothing waiting on it: the
    # notice says the plan waits, not that the agent finished.
    pump = _pump("chat")
    await pump._handle_perm_event({
        "event_type": "plan_review", "request_id": "r-plan", "plan": "1. a",
        "tool_input": {"plan": "1. a", "planFilePath": "plan-x.md", "between_turns": True}})
    pump._fire_end_of_turn(_END_ROW, False, "researcher")
    await asyncio.sleep(0)
    assert pump_end["words"] == [("researcher needs your input", "Review the plan")]


async def test_an_answer_steered_into_the_turn_clears_the_question(pump_end, monkeypatch):
    # The card's answer sent while the turn still streams goes in as a steer:
    # the work goes on with it, and the turn's end is a plain one.
    from core.events import input_queue

    pump = _pump("chat")
    await pump._handle_perm_event({"event_type": "question", "tool_name": "AskUserQuestion",
                                   "tool_input": {"questions": []}})
    monkeypatch.setattr(pump, "_save_turn_blocks", lambda *a, **k: None)
    monkeypatch.setattr(pump, "_flush_pending_previews", _anoop)
    monkeypatch.setattr(pump, "_forward", _anoop)
    pump._recovery_eligible = False

    class _Queue:
        async def accept_job(self, items, extra_meta=None, pump=None):
            return [1]
    monkeypatch.setattr(input_queue, "get", lambda chat_id: _Queue())
    monkeypatch.setattr(input_queue, "steered_frame", lambda *a, **k: {})
    pump.accepts_in_flight = 1
    await pump._accept_steer({"item": input_queue.QueuedInput(
        queue_id="q-answer", chat_id="chat", author_sub="u", item=input_queue.TurnInput("the answer"))})
    pump._fire_end_of_turn(_END_ROW, False, "researcher")
    await asyncio.sleep(0)
    assert pump_end["words"] == [("researcher finished", "Response ready")]


async def _anoop(*a, **k):
    return None


# --- file_updated: the catalog's file_changes delta ------------------------


async def test_a_file_change_is_one_catalog_delta_whoever_watches(monkeypatch):
    """Frames go to each active member who may see the path, but the
    catalog's ``file_changes`` delta (app servers, handlers) is emitted
    once per change: not once per watching member, and not skipped when
    nobody watches."""
    from core.remote import file_sync
    from services.apps import catalog
    from storage import database as task_store
    deltas: list[list[str]] = []
    monkeypatch.setattr(catalog, "file_changed",
                        lambda users, agent, rel, **kw: deltas.append(sorted(users)))
    _resolve_targets = lambda scope, target, audience=None: ["u1", "u2", "u3"]
    monkeypatch.setattr(nm, "resolve_targets", _resolve_targets)
    monkeypatch.setattr(file_updates, "resolve_targets", _resolve_targets)
    _acting_role_of = lambda sub, agent: "editor"
    monkeypatch.setattr(file_updates, "acting_role_of", _acting_role_of)
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: sub)
    monkeypatch.setattr(file_sync, "should_sync_to_target", lambda rel, username, role: True)
    c1, c2 = _conn("c1", active=True), _conn("c2", active=True)
    connections._user_connections.clear()
    connections._user_connections.update({"u1": [c1], "u2": [c2]})
    try:
        await nm.broadcast_file_updated("agent-x", "workspace/a.md")
        await nm.flush_file_updates()
        assert [f["type"] for f in _frames(c1)] == ["file_updated"]
        assert [f["type"] for f in _frames(c2)] == ["file_updated"]
        assert deltas == [["u1", "u2"]]

        connections._user_connections.clear()
        await nm.broadcast_file_updated("agent-x", "workspace/b.md")
        await nm.flush_file_updates()
        assert deltas[-1] == []
        assert len(deltas) == 2
    finally:
        connections._user_connections.clear()
