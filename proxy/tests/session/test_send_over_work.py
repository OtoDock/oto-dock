"""A message on a shared chat whose idle session still runs another person's
background work (``turn_holder.background_work``, ``dashboard_turn_lock.
work_line``): it would end that session and the work, so it goes out only from
a person who may stop the work, told first whose it is."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from auth import roles
from auth.path_policy import SecurityContext
from core.events import bg_command_state, input_queue
from core.session import background_leash, session_state, turn_holder
from core.session.state import subagents
from core.session.visibility import shared_chat_owner
from storage import database as task_store
from storage.agents import agent_store
from tests import _session_doors as doors
from ws import dashboard_turn_lock
from ws.dashboard_chat_text import HEAL_READY, HEAL_WORKING

SHARED, COLLAB = "work-shared", "work-collab"
ANA, BEN, MIA, ROOT = "local:wk-ana", "local:wk-ben", "local:wk-mia", "local:wk-root"
SID = "sid-over-work"
WAIT = "Ana is working in this chat. Please wait until the agent has finished."
AGAIN = "Ana is working in this chat. Send your message again to stop that work and go on."
PICK_AGAIN = "Ana is working in this chat. Pick it again to stop that work and go on."
PRESS_AGAIN = "Ana is working in this chat. Press it again to stop that work and go on."


@pytest.fixture
def world(temp_db, monkeypatch):
    agent_store.create_agent(SHARED, "Shared Desk", default_scope="agent", collaborative=False)
    agent_store.create_agent(COLLAB, "Team Desk", default_scope="user", collaborative=True)
    for sub, name, role in ((ANA, "Ana", "member"), (BEN, "Ben", "member"), (MIA, "Mia", "member"),
                            (ROOT, "Root", "admin")):
        task_store.upsert_user(sub, f"{name.lower()}@x.test", name, role)
    for agent in (SHARED, COLLAB):
        for sub, role in ((ANA, roles.EDITOR), (BEN, roles.EDITOR), (MIA, roles.MANAGER)):
            task_store.add_user_agent(sub, agent, role, ROOT)
    cmds = bg_command_state.BackgroundCommandRegistry()
    monkeypatch.setitem(bg_command_state._bg_command_registries, SID, cmds)
    monkeypatch.setitem(subagents._subagent_registries, SID, subagents.SubagentRegistry())
    cmds.register_spawn("b1", "tu-1", description="Run the tests")
    w = doors.install(monkeypatch)
    w.cmds = cmds
    yield w
    session_state._built_for.pop(SID, None)
    session_state._session_security.pop(SID, None)
    session_state._session_modes.pop(SID, None)


def _work(world, agent: str, *, of: str = ANA, place: str = doors.RUNS) -> dict:
    """A shared chat whose session, idle now, runs ``of``'s work."""
    world.put(SID, place)
    username = task_store.get_username_by_sub(of) or "" if of else ""
    session_state.set_session_mode(SID, "default")
    session_state.set_session_security(SID, SecurityContext(
        role=roles.EDITOR, username=username, agent=agent, is_admin_agent=False))
    return doors.chat_row(session_id=SID, agent=agent, user_sub=shared_chat_owner(agent))


def _conn(world, row: dict, sub: str):
    role = "admin" if sub == ROOT else "member"
    conn = doors.socket(world, chat_id=row["id"], session_id=SID, agent=row["agent"], user_sub=sub, role=role)
    conn.user = {"sub": sub, "role": role, "username": task_store.get_username_by_sub(sub) or ""}
    return conn


def _send(conn, row) -> tuple[bool, str]:
    refused = asyncio.run(dashboard_turn_lock.refuse_send(conn, row["id"], "q-1"))
    said = [f for f in conn.sent if f["type"] == "error"]
    conn.sent.clear()
    assert all(f["queue_id"] == "q-1" and "turn_for" not in f for f in said)   # handed back, the page not locked
    return refused, said[0]["message"] if said else ""


@pytest.mark.parametrize("agent", [SHARED, COLLAB])
@pytest.mark.parametrize(("sub", "said"), [(BEN, WAIT), (MIA, AGAIN), (ROOT, AGAIN), (ANA, "")])
def test_who_may_send_over_the_work(world, agent, sub, said):
    """Everyone else reads whose work runs, each time. A manager of the agent
    and an admin are told once and may then send. Its own person just sends."""
    row = _work(world, agent)
    conn = _conn(world, row, sub)
    assert _send(conn, row) == (bool(said), said)
    again = (True, WAIT) if said == WAIT else (False, "")
    assert _send(conn, row) == again
    # Told for the one message that went out: the next is told again.
    assert _send(conn, row) == (bool(said), said)


def test_the_one_who_set_the_agents_own_work_up_may_stop_it(world):
    row = _work(world, SHARED, of="")
    session_state.note_built_for(SID, BEN)
    ben, ana = _conn(world, row, BEN), _conn(world, row, ANA)
    assert _send(ben, row)[1] == ("Shared Desk is working in this chat. "
                                  "Send your message again to stop that work and go on.")
    assert _send(ben, row) == (False, "")
    assert _send(ana, row) == (True, "Shared Desk is working in this chat. Please wait until the agent has finished.")


def test_being_told_of_one_job_is_not_being_told_of_the_next(world):
    row = _work(world, SHARED)
    mia = _conn(world, row, MIA)
    assert _send(mia, row) == (True, AGAIN)
    world.cmds.mark_done("b1")
    world.cmds.register_spawn("b2", "tu-2", description="Build the page")
    assert _send(mia, row) == (True, AGAIN)
    assert _send(mia, row) == (False, "")


def test_a_message_that_ends_no_work_goes_out(world, monkeypatch):
    row = _work(world, SHARED)
    ben = _conn(world, row, BEN)
    assert _send(ben, row) == (True, WAIT)
    # Past the ceiling such work has, as the reaper reads it.
    monkeypatch.setattr(world.layer, "session_idle_seconds",
                        lambda sid: background_leash.background_work_ceiling() + 1)
    assert _send(ben, row) == (False, "")
    monkeypatch.setattr(world.layer, "session_idle_seconds", lambda sid: None)
    assert _send(ben, row) == (True, WAIT)
    # The work over.
    world.cmds.mark_done("b1")
    assert _send(ben, row) == (False, "")
    # A session nobody holds runs nothing.
    world.cmds.register_spawn("b3", "tu-3")
    world.layer._sessions.pop(SID)
    assert _send(ben, row) == (False, "")


def test_a_chat_that_is_not_shared_keeps_its_own_rules(world):
    agent_store.create_agent("work-own", "Own", default_scope="user", collaborative=False)
    _work(world, "work-own")
    row = doors.chat_row(session_id=SID, agent="work-own", user_sub=BEN)
    assert _send(_conn(world, row, BEN), row) == (False, "")


def test_a_name_is_said_to_nobody_who_may_not_open_the_chat(world, monkeypatch):
    from core.session import visibility
    row = _work(world, SHARED)
    conn = _conn(world, row, BEN)
    conn.chat_id = "another-chat"
    conn._viewer_context = lambda: None
    monkeypatch.setattr(visibility, "can_access_chat", lambda *a, **k: False)
    assert _send(conn, row) == (False, "")


def test_a_running_turns_own_sentence_comes_first(world, monkeypatch):
    from core.events import stream_pump
    row = _work(world, SHARED)
    monkeypatch.setitem(stream_pump._active_pumps, row["id"], SimpleNamespace(
        is_done=False, session_id=SID, chat_id=row["id"], source_type="chat", message_queue=[]))
    conn = _conn(world, row, MIA)
    assert asyncio.run(dashboard_turn_lock.refuse_send(conn, row["id"], "q-1")) is True
    [frame] = [f for f in conn.sent if f["type"] == "error"]
    assert frame["message"] == WAIT and frame["turn_for"]["sub"] == ANA


# -- a message that waited, and a press ----------------------------------------------------

def _no_caps(conn, monkeypatch) -> None:
    from services.billing import pool_caps, usage_service
    monkeypatch.setattr(usage_service, "check_user_limit", lambda *a: {"allowed": True})
    monkeypatch.setattr(pool_caps, "evaluate", lambda *a, **k: SimpleNamespace(allowed=True, warning=False))


@pytest.mark.parametrize(("sub", "refused"), [(BEN, WAIT), (MIA, ""), (ANA, "")])
def test_a_message_that_waited_goes_back_to_one_who_may_not_stop_the_work(world, monkeypatch, sub, refused):
    """The gate of a queued message at its delivery and at a viewer's drain:
    whoever may stop the work asked for it when they sent."""
    row = _work(world, SHARED)
    conn = _conn(world, row, sub)
    _no_caps(conn, monkeypatch)
    said = asyncio.run(conn._sender_refusal(row["id"]))
    assert said == refused
    # The work line names the chat: a returned message's card may carry it.
    assert not refused or isinstance(said, input_queue.ChatCause)


def test_the_queues_delivery_hands_it_back(world, monkeypatch):
    from core.events.input_queue import QueuedInput, TurnInput
    row = _work(world, SHARED)
    conn = _conn(world, row, BEN)
    _no_caps(conn, monkeypatch)
    conn._revalidate_session, conn._viewer_context = (lambda: True), (lambda: None)

    async def _may(*_a, **_kw):
        return ""
    conn._deny_task_continue = _may
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda *a, **k: True)
    item = QueuedInput(queue_id="q1", chat_id=row["id"], author_sub=BEN, item=TurnInput("hi", chat_id=row["id"]))
    answer = asyncio.run(conn._deliver_queued(row["id"], [item]))
    assert answer == (input_queue.DELIVERY_GATED, WAIT) and world.links.closes() == []


@pytest.mark.parametrize("sub", [ANA, MIA, ROOT])
def test_a_message_that_waited_in_a_paused_agents_chat_goes_back_to_its_author(world, monkeypatch, sub):
    """On a hosted install a message queued in a paused agent's chat never
    starts a turn, whoever sent it: the queue's gate answers the pause's
    sentence first, so the delivery hands it back to its author."""
    import config
    from auth import license
    from core.events.input_queue import QueuedInput, TurnInput
    row = _work(world, SHARED)
    conn = _conn(world, row, sub)
    _no_caps(conn, monkeypatch)
    assert asyncio.run(conn._sender_refusal(row["id"])) == ""
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    with agent_store._paused_lock:
        agent_store.store_paused({SHARED})
    said = asyncio.run(conn._sender_refusal(row["id"]))
    assert said == license.AGENT_PAUSED and isinstance(said, input_queue.ChatCause)
    conn._revalidate_session, conn._viewer_context = (lambda: True), (lambda: None)

    async def _may(*_a, **_kw):
        return ""
    conn._deny_task_continue = _may
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda *a, **k: True)
    item = QueuedInput(queue_id="q1", chat_id=row["id"], author_sub=sub, item=TurnInput("hi", chat_id=row["id"]))
    assert asyncio.run(conn._deliver_queued(row["id"], [item])) == (
        input_queue.DELIVERY_GATED, license.AGENT_PAUSED)


@pytest.mark.parametrize(("sub", "refused"), [(BEN, WAIT), (MIA, ""), (ANA, "")])
def test_a_press_meets_the_same_rule(world, sub, refused):
    row = _work(world, SHARED)
    assert asyncio.run(dashboard_turn_lock.send_refusal(_conn(world, row, sub), row["id"])) == refused


# -- a spoken turn, a mode pick, the switch to a terminal --------------------------------------

def _spoken(world, row: dict, sub: str, monkeypatch):
    """One spoken conversation on the chat, its turns stopped right before
    they would heal or ride the session."""
    from ws import duplex as ws_duplex, duplex_attach

    class _Socket:
        def __init__(self):
            self.sent: list = []

        async def send_json(self, payload):
            self.sent.append(payload)
    bridge = ws_duplex.DuplexBridge(duplex_id="dx-work", sub=sub, chat_id=row["id"], max_seconds=60,
                                    browser_ws=_Socket(), engine_ws=_Socket())
    monkeypatch.setitem(duplex_attach._states, "dx-work", duplex_attach._AttachState(
        chat_id=row["id"], session_id=SID, agent=row["agent"], execution_path="claude-code-cli",
        layer=world.layer))
    went: list[str] = []

    async def _heal(_bridge, _st):
        went.append("goes on")

    async def _turn(*_a, **_kw):
        return None
    monkeypatch.setattr(duplex_attach, "_ensure_live_session", _heal)
    monkeypatch.setattr(duplex_attach, "_run_new_turn", _turn)

    def utter() -> str:
        bridge.engine_ws.sent.clear()
        went.clear()
        asyncio.run(duplex_attach.run_utterance(bridge, {"turn": 1, "text": "hello"}))
        if went:
            return went[0]
        [error] = [f for f in bridge.engine_ws.sent if f["type"] == "error"]
        # The page keeps the written sentence; the speaker hears its spoken form.
        assert error["data"]["message"] and error["data"]["say"]
        return error["data"]["say"]
    return utter


@pytest.mark.parametrize("agent", [SHARED, COLLAB])
@pytest.mark.parametrize(("sub", "said"), [
    (BEN, "Ana is working in this chat. Please wait until the agent has finished, then say it again."),
    (MIA, "Ana is working in this chat. Say it again to stop that work and go on."),
    (ANA, "")])
def test_a_spoken_turn_meets_the_same_rule(world, monkeypatch, agent, sub, said):
    row = _work(world, agent)
    utter = _spoken(world, row, sub, monkeypatch)
    assert utter() == (said or "goes on")
    assert utter() == (said if sub == BEN else "goes on")


@pytest.mark.parametrize("sub", [BEN, MIA, ANA])
def test_a_mode_pick_that_would_close_the_agents_work_meets_the_rule(world, monkeypatch, sub):
    """A pick on a session a wake built for nobody closes it: not over the
    work. Its person who set it up and a manager are told once."""
    row = _work(world, SHARED, of="")
    session_state.note_built_for(SID, ANA)
    monkeypatch.setattr(session_state, "runs_for_nobody", lambda *a, **k: True)
    conn = _conn(world, row, sub)
    lead = "Shared Desk is working in this chat."
    told = (f"{lead} Please wait until the agent has finished." if sub == BEN
            else f"{lead} Pick it again to stop that work and go on.")

    def pick() -> str:
        conn.sent.clear()
        asyncio.run(conn._mode_pick_for_another(SID, row["id"], "plan"))
        [frame] = [f for f in conn.sent if f["type"] == "mode_changed"]
        return frame.get("refusal", "")
    assert pick() == told and world.holds(SID)
    assert pick() == (told if sub == BEN else "")
    assert world.holds(SID) is (sub == BEN)


def test_a_mode_pick_asks_about_the_session_it_closes(world, monkeypatch):
    """The page's session, the one the pick closes, when the row already
    names another."""
    row = _work(world, SHARED, of="")
    session_state.note_built_for(SID, ANA)
    monkeypatch.setattr(session_state, "runs_for_nobody", lambda *a, **k: True)
    task_store.update_chat(row["id"], session_id="sid-the-rows-next")
    conn = _conn(world, row, BEN)
    asyncio.run(conn._mode_pick_for_another(SID, row["id"], "plan"))
    [frame] = [f for f in conn.sent if f["type"] == "mode_changed"]
    assert frame.get("refusal") == "Shared Desk is working in this chat. Please wait until the agent has finished."
    assert world.holds(SID)


@pytest.mark.parametrize(("sub", "refused"), [(BEN, WAIT), (MIA, PICK_AGAIN), (ANA, "")])
def test_the_switch_to_a_terminal_meets_the_rule(world, monkeypatch, sub, refused):
    row = _work(world, SHARED)
    conn = _conn(world, row, sub)

    async def _chat(cid, **_kw):
        return task_store.get_chat(cid)
    conn._open_chat_by_id = _chat
    from ws import dashboard_restart

    async def _none(*_a, **_kw):
        return None
    monkeypatch.setattr(dashboard_restart, "history_and_rewarm", _none)
    asyncio.run(conn._handle_switch_execution_mode({"execution_mode": "interactive", "chat_id": row["id"]}))
    said = [f["message"] for f in conn.sent if f["type"] == "turn_refused"]
    assert said == ([refused] if refused else [])
    assert world.holds(SID) is bool(refused)
    assert (task_store.get_chat(row["id"])["execution_mode"] or "") == ("" if refused else "interactive")


@pytest.mark.parametrize(("sub", "refused"), [(BEN, WAIT), (MIA, PRESS_AGAIN), (ANA, "")])
def test_implementing_a_plan_meets_the_rule(world, monkeypatch, sub, refused):
    """Its press closes the chat's session and starts the plan's: as the switch."""
    row = _work(world, SHARED)
    started = []

    async def _create(sid, *_a, **_kw):
        started.append(sid)
        return SimpleNamespace(session_id=sid)

    conn = _conn(world, row, sub)                           # one page: it is told once
    conn._create_or_resume_session = _create

    def press() -> list[str]:
        conn.sent.clear()
        asyncio.run(conn._implement_plan_held("plan.md", "auto"))
        return [f["message"] for f in conn.sent if f["type"] == "turn_refused"]
    assert press() == ([refused] if refused else [])
    assert world.holds(SID) is bool(refused) and bool(started) is not bool(refused)
    if sub == MIA:
        assert press() == [] and not world.holds(SID)      # pressed again: the work ends, the plan starts


# -- right before the session would be closed ---------------------------------------------

def test_a_session_that_came_back_with_work_is_not_closed_by_one_who_may_not(world):
    """The send's own ask came before its wait for the machine."""
    row = _work(world, SHARED)
    ben, recycled = _conn(world, row, BEN), []

    async def _recycle(why):
        recycled.append(why)
    ben._recycle_session = _recycle
    assert asyncio.run(ben._judge_the_healed_session("q-9")) == HEAL_WORKING
    [frame] = ben.sent
    assert (frame["message"], frame["queue_id"]) == (WAIT, "q-9") and not recycled
    mia = _conn(world, row, MIA)
    mia._recycle_session = _recycle
    assert asyncio.run(mia._judge_the_healed_session("q-9")) == HEAL_READY
    assert len(recycled) == 1 and mia.sent == []


def test_the_work_is_read_with_no_await_and_names_its_jobs(world):
    row = _work(world, SHARED)
    now = turn_holder.background_work(row)
    assert now.session_id == SID and now.token == ("work", SID, frozenset({"b1"}))
    assert turn_holder.background_work({**row, "session_id": ""}) is None
    assert background_leash.running_jobs("sid-nobody") == frozenset()


@pytest.mark.parametrize(("whose", "said"), [("Ana's own turn", WAIT), ("the agent's own round", "")])
def test_a_lane_the_agent_works_in_keeps_a_persons_work_from_another(world, whose, said):
    """In a chat the agent works in as itself the idle session runs Ana's
    work: Ben is told to wait, as on the shared chat. While the session is
    the agent's own round's, a lane's rule by role stands."""
    import uuid

    from storage.pg import get_conn
    row = _work(world, COLLAB, of=ANA if whose.startswith("Ana") else "")
    with get_conn() as conn:
        conn.execute("UPDATE chats SET origin = 'delegated' WHERE id = %s", (row["id"],))
    run_id = str(uuid.uuid4())
    task_store.create_run(run_id, f"t-{run_id}", COLLAB, "delegate", None, "go", task_type="delegate",
                          scope="agent", created_by=COLLAB)
    task_store.update_run(run_id, chat_id=row["id"], started_at="2026-11-26T05:00:00+00:00")
    row = task_store.get_chat(row["id"])
    assert _send(_conn(world, row, BEN), row) == (bool(said), said)


# -- the card of a message its sender's own gates send back --------------------------------------

@pytest.mark.parametrize("viewed", [True, False], ids=["viewed", "unviewed"])
@pytest.mark.parametrize("shared", [True, False], ids=["a-chat-others-open", "the-senders-own-chat"])
def test_a_returned_messages_card_names_the_senders_own_cause_only_in_their_own_chat(
        temp_db, monkeypatch, shared, viewed):
    """The real producer: a message waits behind an answer a team switch's
    close waits for (so the answer's producer leaves it to the chat's
    queue), and its sender is at their usage limit when the answer ends. It
    goes back with its card, through the viewer's drain (the page open) or
    the queue's delivery (the page closed). In a chat others may open the
    card names no cause; in the sender's own chat it says the limit, as
    before."""
    from services.billing import usage_service
    from services.remote import chat_reload
    from tests.fixtures.ws_dashboard_harness import (
        dashboard_connection,
        drain_startup,
        run_ws_scenario,
        session_cookie,
        warm_new_chat,
    )
    from tests.remote.test_setup_reload import _producer_world, _switch_finds, _until
    from tests.session.test_taken_messages import _cards
    from ws.dashboard_chat_send import USAGE_LIMIT_REACHED
    layer, gate, sent, slug = _producer_world(
        monkeypatch, **({"default_scope": "agent", "collaborative": False} if shared else {}))
    if not viewed:
        # The harness's closed socket keeps no cookie to read again: the
        # person's sign-in still holds.
        from ws.dashboard import DashboardConnection
        monkeypatch.setattr(DashboardConnection, "_revalidate_session", lambda self: True)
    limit = {"allowed": True, "warning": False, "periods": {}}
    monkeypatch.setattr(usage_service, "check_user_limit", lambda sub, role: limit)

    async def returned(chat_id):
        assert await _until(lambda: _cards(chat_id) != [], 8.0)
        cards = _cards(chat_id)
        assert [(c["message"], c.get("why")) for c in cards] == [
            ("one more", None if shared else USAGE_LIMIT_REACHED)], cards
        assert len(sent) == 1
        if shared:
            assert "limit" not in repr(cards)

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, sid = await warm_new_chat(ws, layer, slug)
            assert (task_store.get_chat(chat_id)["user_sub"] == "user-admin") is not shared
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            assert await _until(lambda: len(sent) == 1)
            _switch_finds(monkeypatch, slug, sid)
            await chat_reload.team_account_changed(slug, lends=True)
            ws.client_send({"type": "chat", "text": "one more", "chat_id": chat_id, "queue_id": "q-1"})
            while (await ws.next_frame(5.0)).get("type") != "queued":
                pass
            limit["allowed"] = False
            if viewed:
                gate.set()
                await returned(chat_id)
                return
        gate.set()
        await returned(chat_id)
    run_ws_scenario(scenario, timeout=30.0)
