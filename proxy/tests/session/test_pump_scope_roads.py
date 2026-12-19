"""Whose row a paid call is in the four pumps that take their scope by
Shared-only alone (``is_shared_only(agent)``): a delivered result's turn, a
person's typed turn, a voice conversation and a call attached to a chat. Each
runs by its own road and the usage row is read back.

``TODAY`` names the row each builder writes. ``RULE`` names the row
``pump_rows.usage_scope`` gives, which a captured wake and a fee between turns
get. A user-scope row under a synthetic owner is on no person's page and in no
agent's limit, and a round the agent pays is the person's. A paid call in a
turn a person typed or spoke is that person's own row, whatever the chat
(``pump_rows.fee_owner``): it counts in their limit."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.events import chat_writer, stream_pump
from core.events.common_events import DONE, TOOL_ANSWER, CommonEvent
from core.events.pump_rows import usage_scope
from core.session import session_kind, session_state, visibility
from services.scheduler import lanes
from storage import database as task_store
from tests.audio import test_duplex_bridge as voice
from tests.fixtures import ws_dashboard_harness as harness
from tests.session import test_tool_fees_owner as owner
from tests.session.test_tool_fees_owner import (
    _world,  # noqa: F401  # an autouse fixture
)
from tests.session.test_tool_fees_pump import (  # noqa: F401  # an autouse fixture
    TOOL,
    priced,
)
from tests.tasks._run_rows import set_status
from ws import duplex_attach, phone_attach

ALICE, COLLAB = owner.ALICE, owner.COLLAB
LANE = "a lane's earlier round the agent pays, a newer one its person pays"
# the kind of chat: the (user_sub, scope) its builder writes
TODAY = {
    "the agent's task": (f"task::{COLLAB}", "agent"),
    LANE: (ALICE, "agent"),
    "a task whose run row is gone": (f"task::{COLLAB}", "agent"),
    "a phone call": ("phone", "agent"),
    # The person's, and no seat says so: unread, the builder's default would be the agent's.
    "a person's own chat on no seat": (ALICE, "user"),
}
RULE = {name: scope for name, (_owner, scope) in TODAY.items()}


class _Layer:
    """One turn with one paid call that worked, and a process that is there."""

    def __init__(self):
        self._lock = asyncio.Lock()

    def capabilities_for(self, _sid):
        return SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=True))

    def session_lock(self, _sid):
        return self._lock

    async def record_waiting_turns(self, _sid):
        return None

    async def send_message(self, _sid, _prompt, **_kw):
        for event in _paid_turn():
            yield event

    def remote_stream_severed(self, _sid):
        return False

    def session_idle_seconds(self, _sid):
        return 0.0

    async def probe_session_process_dead(self, _sid):
        return False

    async def wait_for_bg_subagents(self, _sid, timeout=120.0):
        return

    async def drain_bg_commands(self, _sid, *, budget=2.0):
        return False

    async def is_session_alive(self, _sid):
        return True


def _paid_turn() -> list[CommonEvent]:
    return [CommonEvent(TOOL_ANSWER, {"tool_id": "t1", "name": TOOL, "tool_input": {"kind": "fine"},
                                      "is_error": False, "answer": "Made.", "once": True}),
            CommonEvent(DONE, {})]


def _fee(chat_id: str) -> list[tuple[str, str]]:
    return [whose[:2] for provider, cost, whose in owner._rows(chat_id) if (provider, cost) == ("walk", 2.0)]


def test_the_rule_the_four_builders_will_take():
    """What the helper answers for the same sessions."""
    for name, scope in RULE.items():
        case = owner.CASES[name]
        owner._set_up(case)
        chat = task_store.get_chat(case.chat_id)
        kind = session_kind.driver_source_type(session_state.get_session_client_type(owner.SID), chat,
                                               as_chat=visibility.runs_as_chat(chat or {}))
        assert usage_scope(chat, kind, owner.SID) == scope, name
        task_store.delete_chat(case.chat_id)


@pytest.mark.parametrize(("first", "scope"), [("agent", "agent"), ("user", "user")])
def test_a_typed_turn_in_an_agents_lane_is_the_agents(temp_db, first, scope):
    """The agent's line, paid by the typist (``usage_owner`` moves an agent's
    row to its payer), as a typed turn in a Shared-only agent's chat; a lane at
    a person's scope stays the person's."""
    import uuid

    from core.events.pump_rows import usage_owner
    slug = harness.make_test_agent(collaborative=True, default_scope="user")
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, ALICE, slug, origin="delegated")
    run_id = str(uuid.uuid4())
    task_store.create_run(run_id, f"t-{run_id}", slug, "delegate", None, "go", task_type="delegate", scope=first)
    task_store.update_run(run_id, chat_id=cid, started_at="2026-11-26T05:00:00+00:00")
    chat = task_store.get_chat(cid)
    assert usage_scope(chat, session_kind.DASHBOARD.source_type, "sid-typed") == scope
    row = usage_owner(chat, cid, scope=scope, source_type="chat", payer="user-typist")
    assert (row["agent"], row["user_sub"]) == (slug, "user-typist" if scope == "agent" else ALICE)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", TODAY)
async def test_a_delivered_results_turn(name):
    """``lanes._run_echo_turn_pumped``. The rule: the row of ``RULE``."""
    case = owner.CASES[name]
    owner._set_up(case)
    assert await lanes._run_echo_turn_pumped(_Layer(), owner.SID, case.chat_id, case.agent, "a result came") == ""
    assert await chat_writer.drain(case.chat_id, timeout=5)
    assert _fee(case.chat_id) == [TODAY[name]]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", TODAY)
async def test_a_voice_turn(name, monkeypatch):
    """``duplex_attach._run_new_turn``. The rule: the row of ``RULE``; the
    paid call is the speaker's."""
    case = owner.CASES[name]
    owner._set_up(case)

    async def no_focus(_bridge):
        return ""
    monkeypatch.setattr(duplex_attach, "_focus_for", no_focus)
    monkeypatch.setattr(duplex_attach, "_start_forward", lambda *a, **k: None)
    bridge = voice._bridge(chat_id=case.chat_id, sub=ALICE)
    st = duplex_attach._AttachState(chat_id=case.chat_id, session_id=owner.SID, agent=case.agent, layer=_Layer())
    st.context_injected = True
    await duplex_attach._run_new_turn(bridge, st, 1, "say it", None)
    await asyncio.wait_for(st.pump._task, timeout=5)
    assert await chat_writer.drain(case.chat_id, timeout=5)
    assert _fee(case.chat_id) == [(ALICE, "user")], "the person who spoke"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", TODAY)
async def test_a_call_attached_to_a_chat(name):
    """``phone_attach._start``. The rule: the row of ``RULE``."""
    case = owner.CASES[name]
    owner._set_up(case)

    async def send(_frame):
        return None
    attach = phone_attach.CallAttach(grant="g", chat_id=case.chat_id, session_id=owner.SID, agent=case.agent,
                                     sub=ALICE, number="", layer=_Layer(), send=send)
    attach.context_injected = True
    for item in ((1, "hello", True, None, False), None):
        attach.utterances.put_nowait(item)
    assert await phone_attach._start(attach)
    await asyncio.wait_for(attach.pump._task, timeout=5)
    attach.forward_task.cancel()
    assert await chat_writer.drain(case.chat_id, timeout=5)
    assert _fee(case.chat_id) == [TODAY[name]]


@pytest.mark.parametrize("name", [n for n in TODAY if n != "a phone call"])
def test_a_typed_turn(temp_db, monkeypatch, name):
    """``DashboardChatStream`` through the socket: a person types into the
    chat while the run's own session is warm. The rule: the row of ``RULE``;
    the paid call is the typist's. A phone call's conversation takes no typed
    message."""
    case = owner.CASES[name]
    layer = harness.FakeExecutionLayer()
    layer.turn_events = lambda sid, prompt: _paid_turn()
    harness.stub_dashboard_seams(monkeypatch, layer)
    slug = harness.make_test_agent()
    harness.set_username("user-admin", "admin")
    synthetic = case.owner.startswith("task::")
    chat_owner = f"task::{slug}" if synthetic else "user-admin"
    kind_word = "task" if case.client_type == "task" else "dashboard"

    async def scenario():
        async with harness.dashboard_connection(harness.session_cookie()) as ws:
            await harness.drain_startup(ws)
            chat_id, sid = await harness.warm_new_chat(ws, layer, slug)
            session_state._sessions.setdefault(sid, {})["client_type"] = kind_word
            if case.run is not None:
                task_store.create_run("r-typed", "dyn-typed", slug, "manual", None, "go",
                                      case.run.get("task_type", "scheduled"), "agent", "user-admin", spender_sub="")
                set_status("r-typed", chat_id=chat_id, session_id=sid, status="completed")
            with task_store.get_conn() as conn:
                conn.execute("UPDATE chats SET user_sub=%s, source_type=%s WHERE id=%s",
                             (chat_owner, "task" if kind_word == "task" else "chat", chat_id))
                conn.commit()
            ws.client_send({"type": "chat", "text": "go on", "chat_id": chat_id})
            for _ in range(300):
                await asyncio.sleep(0.02)
                if layer.messages and stream_pump._active_pumps.get(chat_id) is None:
                    break
            assert await chat_writer.drain(chat_id, timeout=5)
            assert _fee(chat_id) == [("user-admin", "user")], json.dumps(layer.messages, default=str)
            row = task_store.get_chat(chat_id)
            kind = session_kind.driver_source_type(kind_word, row, as_chat=visibility.runs_as_chat(row or {}))
            assert usage_scope(task_store.get_chat(chat_id), kind, sid) == RULE[name]
    harness.run_ws_scenario(scenario)
