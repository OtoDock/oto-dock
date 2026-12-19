"""A person's own chat after its call is their chat at every site.

A call on a route tied to a person writes in that person's own chat. While a
call holds the chat (``services/phone/call_chats``), every site answers as for
the call's chat; once the hold is gone, every site answers as for a dashboard
chat of the same owner (``visibility.runs_as_chat``); a conversation of the
Conversations tab is never such a chat. No turn of the chat runs on a session
built for the call after the hang-up (``chat_rebuild.calls_leftover``).

Each site is asked in three states (held, released, a conversation), and the
sites that read a live session in a fourth: released, while the row's session
is still the call's. The sweep at the end lists every reader of a chat row's
kind, so a new one is placed on a list before it ships.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from auth import roles
from core.session import chat_rebuild, session_kind, session_state, visibility as vis
from storage import database as task_store

AGENT = "agent-cc"
MARIA = "user-cc-maria"
NIKOS = "user-cc-nikos"
PHONE = session_kind.PHONE.source_type
CALL_SID = "sid-cc-call"


@pytest.fixture
def world(temp_db):
    from storage.agents import agent_store
    agent_store.create_agent(AGENT, "Calls", collaborative=True, default_scope="user")
    for sub, role in ((MARIA, roles.EDITOR), (NIKOS, roles.EDITOR)):
        task_store.upsert_user(sub, f"{sub}@test.com", sub, "member")
        task_store.add_user_agent(sub, AGENT, role, "test")
    return AGENT


@pytest.fixture
def calls():
    """The chats a call writes in, empty around each test."""
    from services.phone import call_chats
    call_chats._held.clear()
    yield call_chats
    call_chats._held.clear()


@pytest.fixture
def kinds():
    """The session index's recorded kinds, set by a test and cleared after it."""
    recorded: list[str] = []

    def record(sid: str, kind: str) -> None:
        session_state._sessions[sid] = {**session_state._sessions.get(sid, {}), "client_type": kind}
        recorded.append(sid)
    yield record
    for sid in recorded:
        session_state._sessions.pop(sid, None)


def _chat(cid: str, owner: str, *, source_type: str = PHONE, session_id: str = "") -> dict:
    task_store.create_chat(cid, owner, AGENT, "auto", source_type=source_type)
    if session_id:
        task_store.update_chat(cid, session_id=session_id)
    return task_store.get_chat(cid)


def _states(calls) -> dict[str, dict]:
    """Maria's chat a call holds, her chat after the call, the agent's
    conversation, and a dashboard chat of hers."""
    held = _chat("c-cc-held", MARIA, session_id="sid-cc-held")
    calls.hold("c-cc-held", "sid-cc-held")
    return {
        "held": held,
        "released": _chat("c-cc-after", MARIA, session_id="sid-cc-after"),
        "conversation": _chat("c-cc-conv", vis.PHONE_CHAT_OWNER, session_id="sid-cc-conv"),
        "dashboard": _chat("c-cc-dash", MARIA, source_type="chat", session_id="sid-cc-dash"),
    }


# --- the first test: no turn after the hang-up runs on the call's session ---------------

def test_a_session_built_for_a_call_has_no_display_tool_and_the_chats_own_has():
    """The visible sign of the rule: a call's build matches the ``phone``
    context, which the display tool leaves out; a person's chat's build does
    not."""
    import json

    from services.mcp.mcp_session_filter import (
        _exclusion_contexts,
        session_exclusion_reason,
    )
    manifest = json.loads((Path(__file__).resolve().parents[3] / "mcps/custom/display-mcp/manifest.json").read_text())
    display = SimpleNamespace(name="display-mcp", exclude_from=manifest["exclude_from"])
    call = _exclusion_contexts(True, False, False, False, False)
    chat = _exclusion_contexts(False, False, False, False, False)
    assert session_exclusion_reason(display, contexts=call, external=False)
    assert session_exclusion_reason(display, contexts=chat, external=False) is None


def test_after_the_hang_up_a_wake_and_a_driven_turn_build_the_chat_as_its_persons(world, calls):
    """Ways 2 and 5: a wake builds Maria's chat after its call as hers, and a
    turn driven into a session whose kind nobody recorded is a chat turn."""
    after = _chat("c-cc-way", MARIA, session_id=CALL_SID)
    assert chat_rebuild.wake_build(after, MARIA, roles.EDITOR).kind == session_kind.DASHBOARD.name
    assert session_kind.driver_source_type("", after, as_chat=vis.runs_as_chat(after)) == "chat"


#: Way 6, one answer: whether a session a chat's row names is a call's own
#: that outlived its call, by the chat, the kind the index recorded for the
#: session and whose call holds the chat now.
_LEFTOVER_CASES = [
    # chat, recorded kind, hold, leftover
    ("released", "phone", "none", True),
    ("released", "", "none", True),            # a kind a crash lost: the call's
    ("released", "dashboard", "none", False),  # the person's own session
    ("released", "phone", "this", False),      # the call that writes there now
    ("released", "phone", "other", True),      # a later call holds the chat
    ("released", "", "other", True),
    ("conversation", "phone", "none", False),
    ("conversation", "", "none", False),
    ("dashboard", "", "none", False),
    ("dashboard", "dashboard", "none", False),
]


@pytest.mark.parametrize("state, recorded, hold, leftover", _LEFTOVER_CASES)
def test_one_answer_for_a_calls_session_that_outlived_its_call(world, calls, kinds, monkeypatch,
                                                               state, recorded, hold, leftover):
    """The one predicate, recovery's decline, the driven turn's own-session
    rule and the machine resume pass's question (``takes_chat_contract``,
    whether the chat's monitors are armed again) answer every case alike."""
    from services.scheduler import lanes, run_readopt
    owner, source = {"released": (MARIA, PHONE), "conversation": (vis.PHONE_CHAT_OWNER, PHONE),
                     "dashboard": (MARIA, "chat")}[state]
    cid = f"c-cc-{state}"
    _chat(cid, owner, source_type=source, session_id=CALL_SID)
    if hold != "none":
        calls.hold(cid, CALL_SID if hold == "this" else "sid-cc-later-call")
    if recorded:
        kinds(CALL_SID, recorded)
    chat = task_store.get_chat(cid)
    assert chat_rebuild.calls_leftover(chat, CALL_SID) is leftover
    monkeypatch.setattr(run_readopt, "_placed_here", lambda ctx, machine_id: True)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: object())
    assert run_readopt._a_cut_call("m-cc", CALL_SID, chat) is leftover
    own = vis.runs_as_chat(chat) and not leftover
    assert lanes.drives_own_session(chat, CALL_SID) is own
    assert lanes.takes_chat_contract(chat, CALL_SID) is own


@pytest.mark.parametrize("recorded, closed", [("phone", True), ("", True), ("dashboard", False)])
def test_a_typed_turn_after_the_call_never_runs_on_the_calls_session(world, monkeypatch, recorded, closed):
    """Way 6 for a typed turn, through the dashboard's start: Maria's chat
    after its call names a live session. A call's own, or one whose kind was
    lost, is closed and never adopted, and the chat's own session is built;
    the chat's own is adopted."""
    from storage.pg import get_conn
    from tests import _session_doors as doors
    from ws import dashboard_bind
    sid = "11111111-2222-3333-4444-777777777777"
    pool = doors.install(monkeypatch)
    pool.put(sid, doors.RUNS)
    row = doors.chat_row(session_id=sid)
    with get_conn() as conn:
        conn.execute("UPDATE chats SET source_type = 'phone' WHERE id = %s", (row["id"],))
        conn.commit()
    row = task_store.get_chat(row["id"])
    if recorded:
        monkeypatch.setitem(session_state._sessions, sid, {"client_type": recorded})
    shut: list[str] = []
    adopted: list[str] = []

    async def _close(chat, **kw):
        shut.append(chat.get("session_id") or "")
        pool.layer._sessions.pop(sid, None)
        return True
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)

    async def _adopt(conn, chat, session_id, **kw):
        adopted.append(session_id)
        return True
    monkeypatch.setattr(dashboard_bind, "adopt_live_session", _adopt)
    from ws.dashboard_warmup import _WarmupPlan
    plan = _WarmupPlan(agent=doors.AGENT, msg={"chat_id": row["id"]}, requested_model="",
                       requested_exec_mode="", requested_theme="", warmup_role="manager",
                       effective_exec_path="claude-code-cli", permission_mode="ask", cid=row["id"],
                       pw_task=None)
    conn = doors.socket(pool, chat_id=row["id"], session_id=sid)
    verdict = asyncio.run(conn._warm_existing_chat(plan))
    assert shut == ([sid] if closed else [])
    assert adopted == ([] if closed else [sid])
    # Closed: a spawn of the chat's own session follows. Adopted: it runs on it.
    assert verdict == (None if closed else "inline")


class _LeftoverWake:
    """Maria's own chat on an ordinary agent, after its call, its row naming
    the live session ``s-live``; through ``rebuild_and_resume``, the road a
    real wake takes, with the ladder caught (``_JudgedWake``'s harness)."""

    def __init__(self, monkeypatch, *, recorded: str):
        from tests.session.test_chat_rebuild import _JudgedWake
        self.w = _JudgedWake(monkeypatch, identity="u-p", owner="u-p", shared_only=False)
        self.w.chat["source_type"] = PHONE
        if recorded:
            monkeypatch.setitem(session_state._sessions, "s-live", {"client_type": recorded})


@pytest.mark.parametrize("recorded", ["phone", ""])
def test_a_wake_for_the_person_replaces_a_calls_leftover_and_never_rides_it(temp_db, monkeypatch, recorded):
    """A delegated result's wake for Maria closes the call's session and
    starts the chat's own: the ladder gets no ride of the call's session."""
    case = _LeftoverWake(monkeypatch, recorded=recorded)
    case.w.wake("u-p")
    (kw,) = case.w.calls
    assert case.w.closed == ["s-live"]
    assert kw["persistent_fn"] is None and kw["oneshot_fn"] is not None
    assert (kw["allow_ws"], kw["allow_pty"], kw["allow_live_turn"]) == (False, False, False)


def test_a_wake_that_names_nobody_is_kept_rather_than_ride_a_calls_leftover(temp_db, monkeypatch):
    case = _LeftoverWake(monkeypatch, recorded="phone")
    out, _payload = case.w.wake(None, by="u-p")
    (kw,) = case.w.calls
    assert kw["persistent_fn"] is None and kw["oneshot_fn"] is None
    assert case.w.closed == [] and out.path == chat_rebuild.KEPT


def test_a_wake_rides_the_chats_own_session_after_the_call(temp_db, monkeypatch):
    case = _LeftoverWake(monkeypatch, recorded="dashboard")
    case.w.wake("u-p")
    (kw,) = case.w.calls
    assert kw["persistent_fn"] is not None and case.w.closed == []



def test_a_task_never_continues_a_calls_leftover_session(world, calls, kinds):
    """A task that names the session a person's chat after its call still
    names, the call's own, is refused where the task is made: a session a
    person's chat names is never a task's to continue."""
    import uuid

    from api.tasks import delegation
    from auth.providers import UserContext
    sid = str(uuid.uuid4())
    _chat("c-cc-task", MARIA, session_id=sid)
    kinds(sid, session_kind.PHONE.name)
    maria = UserContext(sub=MARIA, email="m@test.com", name="Maria", role="member", agents=[AGENT],
                        agent_roles={AGENT: roles.EDITOR})
    assert delegation.session_continue_refusal(maria, AGENT, sid) == delegation.SESSION_NOT_CONTINUED

# --- rows 13 to 21 and S1 to S9: each site, three states --------------------------------

def test_a_move(world, calls):
    from services.remote.chat_move import _movable_kind
    s = _states(calls)
    assert [_movable_kind(s[k]) for k in ("held", "released", "conversation", "dashboard")] == \
        [False, True, False, True]


def test_a_reload(world, calls):
    from services.remote import chat_reload
    from services.remote.chat_move import Asker
    s = _states(calls)
    maria = Asker(MARIA, roles.EDITOR, False)
    assert chat_reload._refusal(s["held"], maria) == chat_reload.A_CALL
    assert chat_reload._refusal(s["conversation"], maria) == chat_reload.A_CALL
    assert chat_reload._refusal(s["released"], maria) not in (chat_reload.A_CALL, chat_reload.ONLY_A_CHAT)
    assert chat_reload._refusal(s["released"], maria) == chat_reload._refusal(s["dashboard"], maria)


def test_the_chats_account_choice(world, calls):
    from services.mcp import account_context
    s = _states(calls)
    assert account_context._chat_of_kind("c-cc-after", session_kind.DASHBOARD)["id"] == "c-cc-after"
    assert account_context._chat_of_kind("c-cc-held", session_kind.DASHBOARD) is None
    assert account_context._chat_of_kind("c-cc-conv", session_kind.DASHBOARD) is None
    assert account_context._chat_of_kind("c-cc-after", session_kind.TASK) is None
    assert s["dashboard"]


def test_checks_at_a_turns_end(world, calls, kinds, monkeypatch):
    from auth.path_policy import SecurityContext
    from services.checks import evaluator
    _states(calls)
    for sid in ("sid-cc-after", "sid-cc-held", "sid-cc-conv"):
        kinds(sid, session_kind.DASHBOARD.name)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: SecurityContext(
        role=roles.EDITOR, username="maria", agent=AGENT, is_admin_agent=False))
    judged = {sid: asyncio.run(evaluator.resolve_target(sid)) is not None
              for sid in ("sid-cc-after", "sid-cc-held", "sid-cc-conv")}
    assert judged == {"sid-cc-after": True, "sid-cc-held": False, "sid-cc-conv": False}


def test_a_keys_turn(world, calls, monkeypatch):
    from api.public import common, key_turns
    from auth.providers import UserContext
    s = _states(calls)
    monkeypatch.setattr(common, "reaches", lambda u, agent: True)
    key = UserContext(sub=MARIA, email="m@test.com", name="Maria", role="member", agents=[AGENT],
                      agent_roles={AGENT: roles.EDITOR}, is_api_key=True)
    assert key_turns.reachable_chat(key, s["released"])
    assert key_turns.reachable_chat(key, s["dashboard"])
    assert not key_turns.reachable_chat(key, s["held"])
    assert not key_turns.reachable_chat(key, s["conversation"])


def test_the_background_monitors(world, calls, kinds):
    from services.scheduler.lanes import drives_own_session
    s = _states(calls)
    kinds("sid-cc-after", session_kind.DASHBOARD.name)
    assert drives_own_session(s["released"], "sid-cc-after")
    assert not drives_own_session(s["held"], "sid-cc-held")
    assert not drives_own_session(s["conversation"], "sid-cc-conv")
    kinds("sid-cc-after", session_kind.PHONE.name)
    assert not drives_own_session(s["released"], "sid-cc-after"), "the call's session left behind"



def test_an_engine_switch(world, calls):
    """Row 21a. A colleague's engine switch on Maria's chat: while the call
    holds it, the rule's own sentence; after the call, the sentence of any
    chat of hers."""
    from core.session.visibility import drive_refusal
    from tests.session.test_ws_dashboard_resume_controls import _bare_connection
    s = _states(calls)

    def switch(cid: str) -> str:
        conn = _bare_connection(cid, None, user_sub=NIKOS, agent=AGENT)
        asyncio.run(conn._handle_switch_engine({"execution_path": "codex-cli", "model": "m"}))
        denied = [f for f in conn.sent if f.get("type") == "switch_engine_denied"]
        return denied[0]["message"] if denied else ""
    held = switch("c-cc-held")
    assert held and held == drive_refusal(s["held"], NIKOS, roles.EDITOR)
    assert switch("c-cc-after") == "Only the chat owner can switch its engine."
    assert switch("c-cc-dash") == "Only the chat owner can switch its engine."


def test_the_owners_gate_reads_the_rule_only_while_a_call_holds_the_chat(world, calls, monkeypatch):
    """Row 21b. Maria's own chat skips the rule's read on every frame once no
    call holds it, as any chat of hers does; while the call holds it the
    rule is read and refuses her."""
    from core.session import visibility
    from tests.session.test_ws_dashboard_resume_controls import _bare_connection
    _states(calls)
    asked: list[str] = []
    real = visibility.drive_refusal

    def counted(chat, *a, **kw):
        asked.append((chat or {}).get("id") or "")
        return real(chat, *a, **kw)
    monkeypatch.setattr(visibility, "drive_refusal", counted)

    def gate(cid: str) -> str:
        conn = _bare_connection(cid, None, user_sub=MARIA, agent=AGENT)
        return asyncio.run(conn._deny_task_continue(cid, quiet=True))
    assert gate("c-cc-held")
    assert "c-cc-held" in asked
    asked.clear()
    assert gate("c-cc-after") == "" and asked == []
    assert gate("c-cc-dash") == "" and asked == []

def test_a_cards_person(world, calls):
    from services.cards.cards import person_present
    s = _states(calls)
    assert person_present("sid-unrecorded", s["released"])
    assert not person_present("sid-unrecorded", s["held"])
    assert not person_present("sid-unrecorded", s["conversation"])


def test_the_terminals_model(world, calls):
    from core.session.interactive_turn import _terminal_model_job
    s = _states(calls)
    for cid in ("c-cc-held", "c-cc-after", "c-cc-conv"):
        task_store.update_chat(cid, model="old", execution_path="claude-code-cli")
    with pytest.MonkeyPatch.context() as m:
        from services.engines import engine_resolution
        m.setattr(engine_resolution, "engine_for_model", lambda *a, **k: "claude-code-cli")
        m.setattr(engine_resolution, "model_allowed_on", lambda *a, **k: True)
        m.setattr(engine_resolution, "engine_catalog", lambda *a, **k: {})
        changed = {cid: _terminal_model_job(cid, "new", "claude-code-cli")
                   for cid in ("c-cc-held", "c-cc-after", "c-cc-conv")}
    assert changed == {"c-cc-held": False, "c-cc-after": True, "c-cc-conv": False}
    assert s["dashboard"]


def test_a_worker_a_person_delegated_from_the_chat(world, calls, monkeypatch):
    from core.config import task_config_builder as tcb
    _states(calls)
    monkeypatch.setattr(tcb, "worker_machine_owner", lambda task: MARIA)
    monkeypatch.setattr(task_store, "get_dynamic_task", lambda tid: {"attended_by_turn": True})
    asked = {parent: tcb.attended_chat_worker(SimpleNamespace(id="t", parent_chat_id=parent), MARIA)
             for parent in ("c-cc-after", "c-cc-held", "c-cc-conv", "c-cc-dash")}
    assert asked == {"c-cc-after": True, "c-cc-held": False, "c-cc-conv": False, "c-cc-dash": True}


def test_a_calls_turn_has_no_typist():
    """A worker a call's own turn delegated carries no typed turn's stamp: the
    call's pump is built with no typist."""
    src = (Path(__file__).resolve().parents[2] / "ws/phone.py").read_text()
    pump = src.split("pump = ChatStreamPump(", 1)[1].split(")", 1)[0]
    assert "typist" not in pump


def test_a_session_kept_when_an_account_leaves(world, calls):
    from services.remote.account_closing import kept_on_leave
    s = _states(calls)
    assert not kept_on_leave("sid-cc-after", s["released"], None, turn_open=False)
    assert not kept_on_leave("sid-cc-dash", s["dashboard"], None, turn_open=False)
    assert kept_on_leave("sid-cc-held", s["held"], None, turn_open=False)
    assert kept_on_leave("sid-cc-conv", s["conversation"], None, turn_open=False)


@pytest.mark.parametrize("state, kind", [("released", "phone"), ("held", "phone"), ("conversation", "phone"),
                                         ("dashboard", "dashboard")])
def test_a_lost_session_with_no_kind_takes_the_rows(world, calls, monkeypatch, state, kind):
    """S6. A session a machine lost, whose kind nobody recorded, takes its
    chat's: in a call's chat, the call's, so it is never resumed as the
    chat's (the one rule, ``chat_rebuild.calls_leftover``)."""
    from services.remote import machine_sessions
    from services.scheduler import continue_pass
    chat = _states(calls)[state]
    told: list[str] = []

    async def _gone(chat_id, session_id, machine_id, *, facts=None, run_id=""):
        told.append(facts.kind)
        return True
    monkeypatch.setattr(continue_pass, "session_gone", _gone)
    asyncio.run(machine_sessions.machine_lost_session(
        chat["id"], chat["session_id"], "m-cc", session_state.SessionFacts(username="maria")))
    assert told == [kind]


def test_an_apps_picture_as_the_person_from_their_chat_after_its_call(world, calls, monkeypatch):
    """S2, through the picture's own steps: Maria's chat after its call is
    hers to draw in, as her dashboard chat is; while a call holds it, and for
    a conversation, it is not."""
    from auth.path_policy import SecurityContext
    from services.apps import person_render
    s = _states(calls)
    monkeypatch.setattr(task_store, "get_user_sub_by_username", {"maria": MARIA}.get)
    for state in s.values():
        monkeypatch.setitem(session_state._session_security, state["session_id"], SecurityContext(
            role=roles.EDITOR, username="maria", agent=AGENT, is_admin_agent=False))
        monkeypatch.setitem(session_state._sessions, state["session_id"], {"client_type": "dashboard"})
    answer = {k: person_render._their_chat(v["session_id"]) for k, v in s.items()}
    assert answer["released"] == (task_store.get_chat("c-cc-after"), MARIA)
    assert answer["dashboard"] == (task_store.get_chat("c-cc-dash"), MARIA)
    assert answer["held"] == answer["conversation"] == person_render.NOT_THEIR_CHAT


def test_a_row_the_conversations_tab_owns_is_never_a_persons_chat(world, calls, monkeypatch):
    """The owner test lives in ``runs_as_chat`` for every kind: a row the
    Conversations tab owns, whatever kind it says, is refused at each site."""
    from api.public import key_turns
    from auth.providers import UserContext
    from services.remote import chat_move, chat_reload
    from services.scheduler import lanes
    odd = _chat("c-cc-odd", vis.PHONE_CHAT_OWNER, source_type="chat", session_id="sid-cc-odd")
    assert not vis.runs_as_chat(odd)
    assert not chat_move._movable_kind(odd)
    assert chat_reload._refusal(odd, chat_move.Asker(MARIA, roles.EDITOR, False)) == chat_reload.A_CALL
    assert not lanes.drives_own_session(odd, "sid-cc-odd")
    key = UserContext(sub=MARIA, email="m@test.com", name="Maria", role="member", agents=[AGENT],
                      agent_roles={AGENT: roles.EDITOR}, is_api_key=True)
    assert not key_turns.reachable_chat(key, odd)


def test_the_driven_turns_kind(world, calls):
    s = _states(calls)
    kind = {k: session_kind.driver_source_type("", s[k], as_chat=vis.runs_as_chat(s[k]))
            for k in ("held", "released", "conversation", "dashboard")}
    assert kind == {"held": "phone", "released": "chat", "conversation": "phone", "dashboard": "chat"}


def test_the_chats_on_an_accounts_default(world, calls):
    from storage.identity import service_account_set
    s = _states(calls)
    got = set(service_account_set.chats_without_a_choice("github-mcp", AGENT, chat_owner=MARIA, any_owner=True))
    assert {"c-cc-after", "c-cc-held", "c-cc-dash"} <= got and "c-cc-conv" not in got
    from services.remote import chat_reload
    from storage.agents import agent_store
    agent_store.update_agent(AGENT, team_account=True)   # every person's chat runs on the agent's accounts
    told = set(chat_reload._chats_on_default("github-mcp", AGENT))
    assert {"c-cc-after", "c-cc-dash"} <= told
    assert "c-cc-held" not in told and "c-cc-conv" not in told
    assert s["released"]


def test_old_history_takes_a_persons_call_chat(world, calls):
    """The history windows take a chat a call wrote for a person as that
    person's chat, never a conversation of the Conversations tab."""
    from storage.chat import history_store
    from storage.pg import get_conn
    _states(calls)
    with get_conn() as conn:
        conn.execute("UPDATE chats SET updated_at = '2020-01-01T00:00:00+00:00' WHERE agent = %s", (AGENT,))
        conn.commit()
    sources = session_kind.source_types(session_kind.DASHBOARD, session_kind.TASK, session_kind.PHONE)
    old = {c["id"] for c in history_store.candidate_chats(AGENT, "2024-01-01T00:00:00+00:00", sources, 100)}
    assert {"c-cc-after", "c-cc-dash"} <= old and "c-cc-conv" not in old
    src = (Path(__file__).resolve().parents[2] / "services/infra/history_retention.py").read_text()
    assert "session_kind.source_types(session_kind.DASHBOARD, session_kind.TASK, session_kind.PHONE)" in src


def test_a_call_records_its_machine_on_its_chat(world, monkeypatch):
    from core.session import session_manager
    from ws import phone as ws_phone
    placed: list[tuple[str, str]] = []
    monkeypatch.setattr(session_manager, "record_chat_place", lambda cid, sid: placed.append((cid, sid)))
    monkeypatch.setattr(ws_phone.config, "get_cli_model", lambda agent: "model-cc")
    ws_phone._create_call_chat("c-cc-new", AGENT, None, execution_path="claude-code-cli",
                               session_id="sid-cc-new", identity_id="", call_type="inbound")
    assert placed == [("c-cc-new", "sid-cc-new")]


# --- the sweep: every reader of a chat row's kind is on one of two lists ----------------

PROXY = Path(__file__).resolve().parents[2]

#: The sites that ask ``runs_as_chat``, or the leftover predicate built beside it.
ASK = {
    ("services/remote/chat_move.py", "_movable_kind"),
    ("services/remote/chat_reload.py", "_refusal"),
    ("services/mcp/account_context.py", "_chat_of_kind"),
    ("services/checks/evaluator.py", "resolve_target"),
    ("api/public/key_turns.py", "reachable_chat"),
    ("services/scheduler/lanes.py", "drives_own_session"),
    ("services/scheduler/lanes.py", "close_reason"),
    ("services/phone/in_session_calls.py", "eligible_chat"),
    ("ws/dashboard_dispatch.py", "_handle_switch_engine"),
    ("ws/dashboard_chat_support.py", "_deny_task_continue"),
    ("ws/dashboard_warmup.py", "_warm_existing_chat"),
    ("services/cards/cards.py", "person_present"),
    ("services/apps/person_render.py", "_their_chat"),
    ("core/session/interactive_turn.py", "_terminal_model_job"),
    ("core/config/task_config_builder.py", "attended_chat_worker"),
    ("services/remote/account_closing.py", "kept_on_leave"),
    ("services/scheduler/run_readopt.py", "_a_cut_call"),
    ("core/events/fees_between_turns.py", "_write"),
    ("core/events/pump_rows.py", "_read"),
    ("core/events/pump_rows.py", "read_scope"),
    ("core/events/wake_capture.py", "capture_wake_turn"),
    ("core/session/transcript_tool_events.py", "record_batch_usage"),
    ("services/tool_jobs/jobs.py", "_owner_at_open"),
    ("core/session/chat_rebuild.py", "calls_leftover"),
    ("core/session/chat_rebuild.py", "_wake_place"),
    ("core/session/chat_rebuild.py", "rebuild_and_resume"),
    ("core/session/visibility.py", "runs_as_chat"),
}

_TASK = "a task's chat, which decides nothing about a call's"
_KIND_OF_A_LOST_SESSION = ("a session with no recorded kind takes the row's: in a call's chat it is the "
                           "call's (chat_rebuild.calls_leftover)")
_THE_SESSIONS_OWN = "the session's own kind, not the row's"

#: The readers that stay, each by its function and with its reason.
STAY = {
    ("core/session/session_kind.py", "<module>"): "the owner of the kinds",
    ("core/session/session_kind.py", "driver_source_type"): "its callers pass runs_as_chat as `as_chat`",
    ("core/session/visibility.py", "in_chat_history"): _TASK,
    ("core/session/visibility.py", "may_open_chat"): _TASK,
    ("services/remote/account_closing.py", "_sessions_to_close"): "reached only for a session kept_on_leave kept",
    ("services/remote/machine_sessions.py", "machine_lost_session"): _KIND_OF_A_LOST_SESSION,
    ("services/scheduler/run_readopt.py", "_client_type_of"): _KIND_OF_A_LOST_SESSION,
    ("api/phone/phone_usage.py", "_audit_trail"): "the record: a call's usage",
    ("api/notebook/notebook.py", "_surface"): "the record: an entry's label",
    ("api/agents/chats.py", "_shape_active_row"): "the record: the chat list's label",
    ("api/agents/chats.py", "_active_rows"): _TASK,
    ("api/agents/chats.py", "_hidden_workers"): _TASK,
    ("api/agents/chats.py", "can_share_chat"): _TASK,
    ("api/agents/chats.py", "sub_can_share_chat"): _TASK,
    ("api/checks/checks.py", "not_a_run"): _TASK,
    ("api/checks/checks.py", "detach"): _TASK,
    ("api/sharing/shares.py", "_chat_share_target"): _TASK,
    ("api/tasks/delegation.py", "_nouser_edge_peek"): _TASK,
    ("services/remote/remote_status.py", "chat_place"): _TASK,
    ("services/title_generator.py", "_lane_facts"): _TASK,
    ("services/apps/catalog.py", "session_row"): "the record: the kind as a label",
    ("ws/dashboard_chat_resume.py", "_resume_history"): "a live call's view-only branch, by the pump's own kind",
    ("ws/phone.py", "_validated_reuse_sid"): "a reuse names a conversation only",
    ("ws/dashboard_chat_stream.py", "_enter_pump_loop"): _THE_SESSIONS_OWN,
    ("ws/dashboard_chat_stream.py", "_drain_input_queue"): _THE_SESSIONS_OWN,
    ("ws/dashboard_chat_stream.py", "_await_chat_pump"): _THE_SESSIONS_OWN,
    ("services/infra/history_retention.py", "_sweep_agent"): "the windows take a person's call chat as theirs",
    ("storage/chat/history_store.py", "candidate_chats"): "keeps a conversation out by its owner in SQL",
    ("storage/identity/service_account_set.py", "chats_without_a_choice"):
        "keeps a conversation out by its owner in SQL; its caller drops a held chat",
    ("storage/chat/conversation_store.py", "calls_with_no_person"): "the record: conversations by their owner",
    ("storage/chat/conversation_store.py", "chats_of_identity"): "the record: conversations by their owner",
    ("storage/chat/db_chat_retention.py", "get_phone_chats"): "the caller-data pass: conversations alone",
    ("storage/chat/schema.py", "backfill_conversation_records"): "conversations by their owner",
    ("storage/chat/db_chat_lists.py", "<module>"): "the task list",
}


def _names_source_type(node: ast.AST) -> bool:
    """``x.get("source_type")`` or ``x["source_type"]``."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        return bool(node.args) and isinstance(node.args[0], ast.Constant) and node.args[0].value == "source_type"
    return (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
            and node.slice.value == "source_type")


def _reads_a_kind(node: ast.AST, docs: set[int]) -> bool:
    """A call of ``of_chat``, ``driver_source_type`` or ``source_types``, a
    ``source_type`` key compared with a value, a read of ``external_driven``
    or ``EXTERNAL_DRIVEN_SOURCE_TYPES``, or a text that names both
    ``source_type`` and ``phone`` (a docstring aside)."""
    if isinstance(node, ast.Call):
        called = (node.func.attr if isinstance(node.func, ast.Attribute)
                  else node.func.id if isinstance(node.func, ast.Name) else "")
        return called in ("of_chat", "driver_source_type", "source_types")
    if isinstance(node, ast.Compare):
        return any(_names_source_type(side) for side in (node.left, *node.comparators))
    if isinstance(node, ast.Attribute):
        return node.attr in ("external_driven", "EXTERNAL_DRIVEN_SOURCE_TYPES")
    if isinstance(node, ast.Name):
        return node.id == "EXTERNAL_DRIVEN_SOURCE_TYPES"
    return (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs
            and "source_type" in node.value and "phone" in node.value)


def _readers_in(rel: str, source: str) -> set[tuple[str, str]]:
    """The functions of one module's text that read a chat row's kind; a
    read at the module's top level is named ``<module>``."""
    tree = ast.parse(source)
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and ast.get_docstring(n, clean=False) is not None}

    def reads(top: ast.AST) -> bool:
        return any(_reads_a_kind(n, docs) for n in ast.walk(top))
    found = {(rel, fn.name) for fn in ast.walk(tree)
             if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and reads(fn)}
    if any(not isinstance(top, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and reads(top)
           for top in tree.body):
        found.add((rel, "<module>"))
    return found


def _readers() -> set[tuple[str, str]]:
    """Every function under ``proxy/`` (tests aside) that reads a chat row's kind."""
    found: set[tuple[str, str]] = set()
    for path in PROXY.rglob("*.py"):
        rel = path.relative_to(PROXY).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/tests/" in rel:
            continue
        found |= _readers_in(rel, path.read_text())
    return found


def _unplaced(readers: set[tuple[str, str]]) -> list[tuple[str, str]]:
    return sorted(r for r in readers if r not in ASK and r not in STAY)


def test_every_reader_of_a_chat_rows_kind_is_on_a_list():
    """A new reader of a chat row's kind fails here until it is placed: a site
    that asks ``runs_as_chat``, or a reader that stays with its reason. Every
    entry names its function, and no entry outlives its reader."""
    readers = _readers()
    assert not _unplaced(readers)
    gone = sorted(f"{f}:{fn}" for f, fn in STAY if (f, fn) not in readers)
    assert not gone, gone


def test_the_sweep_finds_a_new_reader_in_a_placed_module():
    """Two readers planted in modules the lists already name, one by the kind
    and one by a plain ``source_type`` compare, are both found unplaced."""
    planted = {
        "api/tasks/delegation.py": (
            "def a_new_reader(chat):\n"
            "    return session_kind.of_chat(chat) is session_kind.DASHBOARD\n"),
        "services/remote/chat_move.py": (
            "def another_new_reader(chat):\n"
            "    return chat.get(\"source_type\") == \"phone\"\n"),
    }
    found = set().union(*(_readers_in(rel, text) for rel, text in planted.items()))
    assert _unplaced(found) == [("api/tasks/delegation.py", "a_new_reader"),
                                ("services/remote/chat_move.py", "another_new_reader")]


def test_each_site_that_asks_does_ask():
    for rel, name in ASK:
        tree = ast.parse((PROXY / rel).read_text())
        fns = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name]
        assert fns, (rel, name)
        text = "\n".join(ast.unparse(f) for f in fns)
        assert "runs_as_chat" in text or "calls_leftover" in text, (rel, name)
