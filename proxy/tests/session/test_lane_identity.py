"""A chat lane the agent works in as itself, known by its first round.

A chat a delegation drives is a lane. Its first delegate round says what it
is for good (``visibility.lane_round``): one whose first round ran at the
agent's scope, on an agent whose modes offer that scope, is the agent's work
(``visibility.lane_scope``), whatever a later round asked.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from core.session import visibility

AGENT = "lane-agent"


@pytest.fixture
def agent(temp_db):
    from storage.agents import agent_store
    agent_store.create_agent(AGENT, "Lane Agent")
    return AGENT


def _lane(*, origin: str = "delegated", chat_id: str = "") -> str:
    from storage import database as task_store
    cid = chat_id or str(uuid.uuid4())
    task_store.create_chat(cid, visibility.shared_chat_owner(AGENT), AGENT, origin=origin)
    return cid


def _round(cid: str, scope: str, *, started_at: str, by: str = "") -> str:
    from storage import database as task_store
    run_id = str(uuid.uuid4())
    task_store.create_run(run_id, f"task-{run_id}", AGENT, "delegate", None, "do it", task_type="delegate",
                          scope=scope, created_by=by or None)
    task_store.update_run(run_id, started_at=started_at, chat_id=cid)
    return run_id


@pytest.mark.parametrize(("first", "later", "lane"), [
    ("agent", "user", "agent"), ("user", "agent", None), ("agent", None, "agent"), ("user", None, None)])
def test_a_lane_is_known_by_its_first_round(agent, first, later, lane):
    """A later round at the other scope changes nothing."""
    from storage import database as task_store
    cid = _lane()
    _round(cid, first, started_at="2026-11-26T05:00:00+00:00")
    if later:
        _round(cid, later, started_at="2026-11-26T06:00:00+00:00")
    assert visibility.lane_scope(task_store.get_chat(cid)) == lane


def test_a_lane_before_its_first_round_runs_is_known_by_its_delegation(agent):
    from storage import database as task_store
    cid = _lane()
    task_store.create_dynamic_task(str(uuid.uuid4()), AGENT, "w", "do it", "", "delegate", None, None, None, 600,
                                   None, scope="agent", target_chat_id=cid)
    assert visibility.lane_scope(task_store.get_chat(cid)) == "agent"


@pytest.mark.parametrize("why", ["a person's own chat", "a task run's chat", "an agent with no agent scope"])
def test_no_other_chat_is_a_lane(agent, why):
    from storage import database as task_store
    from storage.agents import agent_store
    if why == "a person's own chat":
        cid = _lane(origin="dashboard")
    elif why == "a task run's chat":
        cid = _lane(chat_id=f"task-{uuid.uuid4()}")
    else:
        agent_store.update_agent(AGENT, collaborative=False, default_scope="user")
        cid = _lane()
    _round(cid, "agent", started_at="2026-11-26T05:00:00+00:00")
    assert visibility.lane_scope(task_store.get_chat(cid)) is None


@pytest.mark.parametrize("mode", [(True, "user"), (True, "agent"), (False, "agent")])
@pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
def test_the_session_answers_as_a_shared_only_chat(agent, mode, role):
    """A person's turn in a chat the agent works in as itself, field by field:
    the agent's mount, scopes and default, no memory of the person's own,
    the person's name kept for the token and the attribution."""
    from storage.agents import agent_store
    agent_store.update_agent(AGENT, collaborative=mode[0], default_scope=mode[1])
    vis = visibility.resolve_visibility(AGENT, username="ana", user_role=role, user_sub="user-ana",
                                        agents_work=True)
    assert (vis.mount_scope, vis.mount_username) == ("agent", "")
    assert vis.available_scopes == ("agent",) and vis.effective_default_scope == "agent"
    assert not vis.memory_user_enabled and vis.memory_agent_enabled
    assert not vis.is_service
    if mode[0]:
        # The same person's own chat on that agent keeps its own answers.
        own = visibility.resolve_visibility(AGENT, username="ana", user_role=role, user_sub="user-ana")
        assert own.mount_scope == "user" and own.memory_user_enabled and "user" in own.available_scopes


@pytest.mark.parametrize(("first", "hands"), [("agent", True), ("user", False)])
def test_a_persons_lane_the_agent_works_in_is_judged_as_a_shared_chat(agent, first, hands):
    """Its live session may act for its person or an admin, who may open it:
    each send is judged by whom it serves (``hands_over``)."""
    from storage import database as task_store
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ana", AGENT, origin="delegated")
    _round(cid, first, started_at="2026-11-26T05:00:00+00:00", by="user-ana")
    assert visibility.hands_over(task_store.get_chat(cid)) is hands


@pytest.mark.parametrize(("where", "role", "woken"), [
    ("the platform", "editor", ("", "manager", False)),
    ("the delegator's computer", "editor", ("user-ana", "editor", False)),
    ("the delegator's computer", "contributor", ("user-ana", "", True)),
])
def test_a_turn_nobody_typed_in_the_agents_lane_is_who_its_round_is(agent, monkeypatch, where, role, woken):
    """Whoever owns the lane: nobody at the round's role on the platform and
    the agent's machines, the delegator on their own computer at their role,
    no wake once they lost the editor tier there."""
    import asyncio

    from services.scheduler import delivery_identity
    from storage import database as task_store, remote_store
    task_store.upsert_user("user-ana", "ana@x.test", "Ana", "member")
    task_store.add_user_agent("user-ana", AGENT, role, "user-ana")
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ana", AGENT, origin="delegated")
    _round(cid, "agent", started_at="2026-11-26T05:00:00+00:00", by="user-ana")
    if where == "the delegator's computer":
        task_store.update_chat(cid, execution_target="m-ana")
        monkeypatch.setattr(remote_store, "get_remote_machine",
                            lambda mid: {"id": mid, "pairing_scope": "user", "registered_by": "user-ana"})
    got = asyncio.run(delivery_identity.resolve_delivery_person(cid, "", "user-ana", "agent", AGENT))
    assert (got.person, got.role, got.refused) == woken and got.agents_work and not got.shared


def test_the_wake_with_its_delegator_present_works_as_the_agent(agent):
    """The visibility and the context of such a wake: the agent's mount and
    scope, the delegator's name and role kept."""
    import asyncio

    from core.config.task_config_builder import build_delivery_security_context
    from services.scheduler import delivery_identity
    from storage import database as task_store
    task_store.upsert_user("user-ana", "ana@x.test", "Ana", "member")
    ana = task_store.get_username_by_sub("user-ana")
    vis = delivery_identity._wake_visibility(AGENT, ana, "editor", "user-ana", agents_work=True)
    assert (vis.mount_scope, vis.mount_username) == ("agent", "") and not vis.memory_user_enabled
    ctx = asyncio.run(build_delivery_security_context(
        AGENT, user_sub="user-ana", role="editor", target="local", agents_work=True))
    assert (ctx.session_scope, ctx.username, ctx.role) == ("agent", ana, "editor")
    own = asyncio.run(build_delivery_security_context(AGENT, user_sub="user-ana", role="editor", target="local"))
    assert own.session_scope == "user"


def _ana(role: str = "editor") -> str:
    from storage import database as task_store
    task_store.upsert_user("user-ana", "ana@x.test", "Ana", "member")
    task_store.add_user_agent("user-ana", AGENT, role, "user-ana")
    return task_store.get_username_by_sub("user-ana") or ""


def _persons_lane(scope: str, *, by: str = "user-ana") -> str:
    from storage import database as task_store
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, "user-ana", AGENT, origin="delegated")
    _round(cid, scope, started_at="2026-11-26T05:00:00+00:00", by=by)
    return cid


@pytest.mark.parametrize("mode", [(True, "user"), (False, "agent")])
@pytest.mark.parametrize("role", ["editor", "manager", "admin"])
def test_a_typed_turn_builds_in_the_agents_folder(agent, mode, role):
    """A person's session of the agent's lane: the agent's mount, the
    person's name and role kept. Their lane at their own scope on the same
    agent builds as before."""
    from core.config import config_builder
    from storage.agents import agent_store
    agent_store.update_agent(AGENT, collaborative=mode[0], default_scope=mode[1])
    ana = _ana()
    user = {"username": ana, "display_name": "Ana", "email": "ana@x.test", "role": "member"}
    ident = config_builder._session_identity(AGENT, user, "user-ana", role, None, "", "", _persons_lane("agent"))
    assert ident.lane_chat is not None and (ident.vis.mount_scope, ident.vis.mount_username) == ("agent", "")
    assert (ident.username, ident.user_role, ident.creds_sub) == (ana, role, "user-ana")
    if mode[0]:
        own = config_builder._session_identity(AGENT, user, "user-ana", role, None, "", "", _persons_lane("user"))
        assert own.lane_chat is None and own.vis.mount_scope == "user"


def test_a_lane_with_no_place_builds_at_the_agents_default(agent, monkeypatch):
    """The build asks for the agent's own place, never the typist's."""
    import asyncio

    from core.config import config_builder
    from services.remote import remote_status

    class _Stop(Exception):
        pass
    asked: list = []

    def _resolve(agent_name, sub, role, *, own_override=True, updating_stands=False):
        asked.append((sub, own_override))
        raise _Stop
    monkeypatch.setattr(remote_status, "resolve_execution_target", _resolve)
    user = {"username": _ana(), "role": "member"}
    for cid in (_persons_lane("agent"), _persons_lane("user")):
        with pytest.raises(_Stop):
            asyncio.run(config_builder.build_agent_config(AGENT, user, "user-ana", "editor", chat_id=cid))
    assert asked == [("user-ana", False), ("user-ana", True)]


@pytest.mark.parametrize(("by", "refused"), [(AGENT, True), ("user-ana", False)])
def test_a_chat_the_agent_started_builds_on_no_persons_computer(agent, monkeypatch, by, refused):
    """A delegation with no person records the delegating agent's name as its
    creator: that names nobody."""
    from core.config import config_builder
    from services.remote import chat_targets
    from storage import database as task_store, remote_store
    _ana()
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda mid: {"id": mid, "name": "Ana's laptop", "pairing_scope": "user",
                                     "registered_by": "user-ana"})
    chat = task_store.get_chat(_persons_lane("agent", by=by))
    said = config_builder._placement_refusal("m-ana", "user-ana", "editor", "", chat)
    assert (said == chat_targets.AGENTS_OWN_WORK) is refused


def test_the_upgrade_starts_a_lane_fresh_once(agent):
    """The resume probe looks in the agent's folder: a lane whose newest
    session a person's turn wrote in their own folder starts again from its
    history. Their lane at their own scope keeps their folder, and so does
    the move's home of the session's files."""
    from services.remote import chat_move, chat_targets
    from storage import database as task_store
    from ws.dashboard_session_rules import _resume_username_for_chat
    ana = _ana()
    lane, own = _persons_lane("agent"), _persons_lane("user")
    assert _resume_username_for_chat(lane, AGENT, ana) == ""
    assert _resume_username_for_chat(own, AGENT, ana) == ana
    person = chat_targets.RunPerson("user-ana", "editor")
    assert chat_move.home_user_of(task_store.get_chat(lane), person) == ""
    assert chat_move.home_user_of(task_store.get_chat(own), person) == ana


def test_a_wake_in_a_persons_lane_builds_in_the_agents_folder(agent, monkeypatch):
    """The wake's builder hands the lane to the visibility, the context and
    the prompt's account readers it builds with; their lane at their own
    scope is built as before."""
    import asyncio
    from types import SimpleNamespace

    from core import placement
    from core.config import task_config_builder
    from services.remote import machine_away
    from services.scheduler import wake_session
    from storage import database as task_store, remote_store

    class _Stop(Exception):
        pass
    asked: list = []

    def _vis(*_a, agents_work=False):
        asked.append(agents_work)
        return SimpleNamespace(mount_username="" if agents_work else "ana",
                               mount_scope="agent" if agents_work else "user")

    async def _security(*_a, agents_work=False, **_k):
        asked.append(agents_work)

    async def _contexts(*_a, accounts_sub=None, **_k):
        asked.append(accounts_sub)
        raise _Stop

    async def _placed(*_a, **_k):
        return placement.PlacementCapabilities()
    monkeypatch.setattr(machine_away, "settled_placement", _placed)
    monkeypatch.setattr(remote_store, "get_target_browser_settings", lambda *_a: None)
    monkeypatch.setattr(wake_session, "_wake_visibility", _vis)
    monkeypatch.setattr(task_config_builder, "build_delivery_security_context", _security)
    monkeypatch.setattr(wake_session, "_wake_delegation_targets", lambda *_a: [])
    monkeypatch.setattr(wake_session, "_wake_mcp_build", lambda *_a, **_k: (None, {}, {}, {}, set()))
    monkeypatch.setattr(wake_session, "_wake_dynamic_contexts", _contexts)
    _ana()
    for cid in (_persons_lane("agent"), _persons_lane("user")):
        with pytest.raises(_Stop):
            asyncio.run(wake_session._wake_built_config(
                "s-wake", AGENT, user_sub="user-ana", role="editor", chat_id=cid,
                chat_row=task_store.get_chat(cid), exec_path="claude-code-cli", target="local",
                username="ana", fresh=False, permission_mode="auto", client_type="", woken=True))
    assert asked == [True, True, "", False, False, None]


def test_a_typed_turns_prompt_reads_the_agents_accounts(agent, monkeypatch):
    """The build hands the prompt's account readers the agent's (no person),
    the typist kept as the person; their lane at their own scope hands no
    second word."""
    import asyncio

    from core.config import config_builder
    from services.mcp import dynamic_context

    class _Stop(Exception):
        pass
    handed: list = []

    async def _contexts(agent_name, names, **kwargs):
        handed.append((kwargs["user_sub"], kwargs.get("accounts_sub")))
        return []

    async def _sentence(contexts, agent_name, assigned, person, *_a, **_k):
        handed.append(person)
        raise _Stop
    from tests._compute import serve
    serve(monkeypatch)
    monkeypatch.setattr(dynamic_context, "get_dynamic_contexts", _contexts)
    monkeypatch.setattr(config_builder, "_with_accounts_block", _sentence)
    user = {"username": _ana(), "role": "member"}
    for cid in (_persons_lane("agent"), _persons_lane("user")):
        with pytest.raises(_Stop):
            asyncio.run(config_builder.build_agent_config(AGENT, user, "user-ana", "editor", chat_id=cid))
    assert handed == [("user-ana", ""), "", ("user-ana", None), "user-ana"]


def test_the_probe_and_the_result_files_read_the_lanes_folder(agent, monkeypatch):
    """The one-shot's probe looks for the conversation, and a result's files
    land, where the wake builds: the agent's folder in its lane."""
    import asyncio

    from core.session import session_manager
    from services.delegation import result_files
    from services.remote import remote_status
    from services.scheduler import delivery

    class _Stop(Exception):
        pass
    asked: list = []

    def _vis(*_a, agents_work=False):
        asked.append(agents_work)
        raise _Stop
    monkeypatch.setattr("services.scheduler.wake_session._wake_visibility", _vis)
    monkeypatch.setattr(result_files, "_wake_visibility", _vis)
    monkeypatch.setattr(remote_status, "compute_row_for", lambda *_a, **_k: None)
    monkeypatch.setattr(session_manager, "get_execution_layer", lambda *_a, **_k: object())
    _ana()
    for cid in (_persons_lane("agent"), _persons_lane("user")):
        with pytest.raises(_Stop):
            asyncio.run(delivery._deliver_via_oneshot(
                "s-probe", AGENT, "done", user_sub="user-ana", role="editor", chat_id=cid,
                permission_mode="auto", client_type="", build="wake"))
        row = {"on_complete_agent": AGENT, "on_complete_chat_id": cid, "created_by": "user-ana",
               "scope": "agent"}
        with pytest.raises(_Stop):
            asyncio.run(result_files.authorize({"agent": AGENT}, row, "s-worker"))
    assert asked == [True, True, False, False]


def test_the_wakes_account_readers_take_the_accounts_person(agent, monkeypatch):
    import asyncio

    from core import placement
    from services.mcp import account_context, dynamic_context
    from services.scheduler import wake_session
    handed: list = []

    async def _contexts(agent_name, names, **kwargs):
        handed.append((kwargs["user_sub"], kwargs.get("accounts_sub")))
        return []
    monkeypatch.setattr(dynamic_context, "get_dynamic_contexts", _contexts)
    monkeypatch.setattr(account_context, "account_lines", lambda *_a, user_sub, **_k: handed.append(user_sub))
    for accounts_sub in ("", None):
        asyncio.run(wake_session._wake_dynamic_contexts(
            AGENT, {}, user_sub="user-ana", role="editor", targets=[],
            where=placement.PlacementCapabilities(), accounts_sub=accounts_sub))
    assert handed == [("user-ana", ""), "", ("user-ana", None), "user-ana"]


def _typed_session(agent, cid: str, sid: str, username: str) -> None:
    """A typist's live session of the lane, the one its row names: its
    registered context names them."""
    from auth.path_policy import SecurityContext
    from core import placement
    from core.session import session_state
    from storage import database as task_store
    task_store.update_chat(cid, session_id=sid)
    session_state._session_security[sid] = SecurityContext(
        role="editor", username=username, agent=AGENT, is_admin_agent=False, session_scope="agent",
        placement=placement.PlacementCapabilities())
    session_state._sessions[sid] = {"created": True, "permission_mode": "auto"}


@pytest.mark.parametrize("sender", ["the typist", "another person"])
def test_a_typists_running_turn_takes_input_from_its_typist_alone(agent, monkeypatch, sender):
    """Another person's message is never steered into a typist's turn, nor
    stops it: it waits and becomes their own turn."""
    import asyncio

    from core.session import session_state
    from storage import database as task_store
    from tests import _session_doors as doors
    for sub, name in (("user-ana", "Ana"), ("user-ben", "Ben")):
        task_store.upsert_user(sub, f"{name.lower()}@x.test", name, "member")
        task_store.add_user_agent(sub, AGENT, "editor", sub)
    cid = _persons_lane("agent", by="user-ana")
    _typed_session(agent, cid, "s-ana", task_store.get_username_by_sub("user-ana"))
    me = "user-ana" if sender == "the typist" else "user-ben"
    conn = doors.socket(None, chat_id=cid, session_id="s-ana", agent=AGENT, user_sub=me)
    pump = SimpleNamespace(chat_id=cid, session_id="s-ana")
    try:
        assert asyncio.run(conn._serves_me(pump)) is (sender == "the typist")
    finally:
        session_state._session_security.pop("s-ana", None)
        session_state._sessions.pop("s-ana", None)


def test_a_typed_turn_carries_none_of_the_rounds_stored_wakes(agent):
    """A wake of the lane's round stays stored for the round's own session;
    the typist's own wake and the agent's note go with the typed turn."""
    import asyncio

    from core.session import session_state
    from storage import database as task_store
    from storage.chat.db_chats import WAKE_NOTE
    from tests import _session_doors as doors
    task_store.upsert_user("user-ana", "ana@x.test", "Ana", "member")
    task_store.add_user_agent("user-ana", AGENT, "editor", "user-ana")
    cid = _persons_lane("agent", by="user-ana")
    _typed_session(agent, cid, "s-ana", task_store.get_username_by_sub("user-ana"))
    conn = doors.socket(None, chat_id=cid, session_id="s-ana", agent=AGENT, user_sub="user-ana")
    try:
        _inputs, _identity, take = asyncio.run(conn._turn_person(cid, "s-ana"))
    finally:
        session_state._session_security.pop("s-ana", None)
        session_state._sessions.pop("s-ana", None)
    assert take is not None
    assert not take({"prompt": "the round's result", "person": "", "role": "manager", "by": "user-ana"})
    assert take({"prompt": "her own check-back", "person": "user-ana", "role": "editor", "by": ""})
    assert take({"prompt": "a meeting's note", "person": "", "role": "", "by": "", "kind": WAKE_NOTE})


def test_a_file_lands_in_the_agents_folder_in_its_lane_alone(agent):
    """The chat the agent works in as itself, beside a lane at a person's scope
    and a chat of another agent with the same id's shape."""
    from storage import database as task_store
    lane, own = _persons_lane("agent"), _persons_lane("user")
    assert visibility.lands_in_agents_folder(AGENT, lane)
    assert not visibility.lands_in_agents_folder(AGENT, own)
    assert not visibility.lands_in_agents_folder(AGENT, "")
    assert not visibility.lands_in_agents_folder("another-agent", lane)
    other = str(uuid.uuid4())
    task_store.create_chat(other, "user-ana", AGENT)
    assert not visibility.lands_in_agents_folder(AGENT, other)


def test_a_typists_attachment_reaches_the_lanes_session(agent, tmp_path, monkeypatch):
    """The turn's text names the file where the lane's session reads it."""
    import asyncio

    import config
    from tests import _session_doors as doors
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    ana = _ana()
    lane = _persons_lane("agent")
    note = tmp_path / AGENT / "workspace" / "uploads" / "files" / "note.txt"
    note.parent.mkdir(parents=True)
    note.write_text("hi")
    conn = doors.socket(None, chat_id=lane, session_id="", agent=AGENT, user_sub="user-ana", role="editor")
    conn.user = {"username": ana, "role": "member"}
    item = asyncio.run(conn._prepare_turn_input(
        "read it", [], [{"path": "workspace/uploads/files/note.txt", "name": "note.txt"}]))
    assert item is not None and "/workspace/uploads/files/note.txt" in item.cli_text


def test_a_wake_keeps_the_rounds_stored_cap(agent):
    """A round a capped session set up keeps its cap: its wake is nobody at
    that role, not the manager's."""
    from services.scheduler import delivery_identity
    from storage import database as task_store
    _ana()
    cid = _persons_lane("agent")
    run = task_store.get_run_for_chat(cid)
    assert delivery_identity._lane_round_person(task_store.get_chat(cid)) == ("", "manager", False)
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE task_runs SET role_cap = 'contributor' WHERE id = %s", (run["id"],))
    assert delivery_identity._lane_round_person(task_store.get_chat(cid)) == ("", "contributor", False)


@pytest.mark.parametrize("order", ["the chat's row first", "the delegation's row first"])
def test_a_lane_is_known_by_its_delegation_before_any_round(agent, order):
    """The delegation writes the chat's row and its own task row a moment
    apart: the chat is the agent's work from the moment the delegation's
    record is there, whichever row came first, and no run is needed."""
    from storage import database as task_store
    cid = str(uuid.uuid4())

    def _chat():
        task_store.create_chat(cid, visibility.shared_chat_owner(AGENT), AGENT, origin="delegated")

    def _delegation():
        task_store.create_dynamic_task(str(uuid.uuid4()), AGENT, "w", "do it", "", "delegate", None, None, None,
                                       600, None, scope="agent", target_chat_id=cid)
    first, second = (_chat, _delegation) if order.startswith("the chat") else (_delegation, _chat)
    first()
    if order.startswith("the chat"):
        assert visibility.lane_scope(task_store.get_chat(cid)) is None    # nothing says whose work it is yet
    second()
    assert visibility.lane_scope(task_store.get_chat(cid)) == "agent"


def test_a_chat_the_agent_started_is_its_own_while_its_agent_offers_its_scope(agent):
    """The agent's own first round, and the agent personal-only since: the
    chat builds as the person's, and it is no work of the agent's own."""
    from services.remote import chat_targets
    from storage import database as task_store
    from storage.agents import agent_store
    _ana()
    cid = _persons_lane("agent", by=AGENT)
    assert chat_targets.agent_started(task_store.get_chat(cid))
    agent_store.update_agent(AGENT, collaborative=False, default_scope="user")
    assert not chat_targets.agent_started(task_store.get_chat(cid))


@pytest.mark.parametrize(("whose", "pays", "closes"), [
    ("the typist's", "the typist", "a-persons-session"),
    ("the typist's", "the shared subscriptions", "a-persons-session"),
    ("the round's own", "the typist", ""),
])
def test_a_round_never_rides_a_persons_warm_session_whoever_pays(agent, monkeypatch, whose, pays, closes):
    """A person typed into a side chat their own chat started at the agent's
    scope, on the platform, and their session is idle and marked a task's as
    the runner marks it. The agent's next round closes it and resumes as
    itself, whoever pays for the round. A session of the round's own is kept."""
    import asyncio

    from auth.path_policy import SecurityContext
    from core.session import session_state
    from services.scheduler import lanes, scheduler
    ana = _ana()
    cid = _persons_lane("agent")
    sid = str(uuid.uuid4())
    session_state.set_session_security(sid, SecurityContext(
        role="editor", username=ana if whose == "the typist's" else "", agent=AGENT, is_admin_agent=False))
    session_state._sessions[sid] = {"is_task": True}
    monkeypatch.setattr(lanes, "serves_another_payer", lambda _sid, _task: pays != "the typist")
    task = scheduler.TaskDefinition(id="t-round", name="r", agent=AGENT, prompt="p", created_by="user-ana")
    try:
        said = asyncio.run(lanes.close_reason(task, sid, cid))
    finally:
        session_state._session_security.pop(sid, None)
        session_state._sessions.pop(sid, None)
    assert said == closes, (whose, pays)


class _Waits:
    """A continuation that waits on the chat (``chat_reload.waiting``)."""

    def done(self) -> bool:
        return False


@pytest.mark.parametrize("comes", [
    "no round", "a round before, under the same id", "a round before, under a new id",
    "a round during the move", "another person's session before",
])
def test_a_persons_cut_turn_goes_on_on_their_own_session_alone(agent, monkeypatch, comes):
    """Ana's turn in the agent's side chat was cut by a usage limit, and it
    waits to go on in place, on the account her sign-in moves to. The agent's
    follow-up goes first: its round closes her session while she waits,
    whoever pays, and starts its own under the chat's id, as nobody. Her turn
    then goes on only on a session of hers: the round's own is closed first,
    and hers is built again. Nor does it go on on another person's session
    under the chat's id. With nothing between, it goes on in place."""
    import asyncio

    from auth.path_policy import SecurityContext
    from core.events import input_queue
    from core.session import chat_rebuild, session_state
    from services.engines import pool_limits
    from services.remote import chat_move, chat_reload
    from services.scheduler import lanes, scheduler
    from storage import database as task_store, remote_store
    ana = _ana()
    cid = _persons_lane("agent")
    hers = str(uuid.uuid4())

    def _live(sid: str, username: str) -> None:
        task_store.update_chat(cid, session_id=sid)
        monkeypatch.setitem(session_state._session_security, sid, SecurityContext(
            role="editor", username=username, agent=AGENT, is_admin_agent=False))

    def _the_rounds_own_start() -> None:
        _live(hers if comes.endswith("same id") else str(uuid.uuid4()), "")

    _live(hers, ana)
    monkeypatch.setitem(session_state._sessions, hers, {"is_task": True})
    monkeypatch.setitem(chat_reload._waiters, cid, _Waits())
    if comes.startswith("a round"):
        task = scheduler.TaskDefinition(id="t-round", name="r", agent=AGENT, prompt="p", created_by="user-ana")
        for another in (False, True):
            monkeypatch.setattr(lanes, "serves_another_payer", lambda _sid, _task, a=another: a)
            assert asyncio.run(lanes.close_reason(task, hers, cid)) == lanes.CLOSE_PERSONS, another
    if comes.startswith("a round before"):
        _the_rounds_own_start()
    if comes.startswith("another person's"):
        task_store.upsert_user("user-bob", "bob@x.test", "Bob", "member")
        task_store.add_user_agent("user-bob", AGENT, "editor", "user-bob")
        _live(str(uuid.uuid4()), task_store.get_username_by_sub("user-bob") or "")

    events: list = []
    moves: list[str] = []

    class _Queue:
        def release(self, claim, rearm=False):
            pass

    async def _claim(_cid, timeout):
        return object()

    async def _loaded(_cid):
        return _Queue()

    class _Closed:
        def __init__(self, _cid, **kw):
            events.append(("closed", kw["reason"]))
            self.chat = task_store.get_chat(cid)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    async def _moved_off(sid, old_sub, within):
        moves.append(sid)
        if comes == "a round during the move":
            _the_rounds_own_start()
        return True

    async def _resume(chat, asker, reason, switched=None, *, limit=None, terminal=False):
        events.append(("goes on", asker.sub))

    async def _note(_cid, message, reason="", **kw):
        events.append(("note", message))

    monkeypatch.setattr(input_queue, "claim_when_free", _claim)
    monkeypatch.setattr(input_queue, "loaded", _loaded)
    monkeypatch.setattr(input_queue, "deleting", lambda _cid: False)
    monkeypatch.setattr(chat_rebuild, "closed", _Closed)
    monkeypatch.setattr(pool_limits, "moved_off", _moved_off)
    monkeypatch.setattr(chat_reload, "_resume", _resume)
    monkeypatch.setattr(chat_reload, "_note", _note)
    monkeypatch.setattr(chat_reload, "_refusal", lambda c, a: "")      # the round's run has ended
    monkeypatch.setattr(chat_reload, "_away_machine", lambda c: "")
    monkeypatch.setattr(chat_reload, "_is_terminal_chat", lambda c: False)
    monkeypatch.setattr(chat_reload, "_recent", {})
    monkeypatch.setattr(chat_reload, "_limit_started", set())
    monkeypatch.setattr(chat_move, "open_turn", lambda c, **_: False)
    monkeypatch.setattr(chat_move, "_waiting_message_goes_first", lambda c: False)
    monkeypatch.setattr(remote_store, "resumes_since_person", lambda _cid: 0)
    monkeypatch.setattr("auth.providers.effective_role_of", lambda sub, agent: "editor")
    monkeypatch.setattr(input_queue, "_first_turns", {})
    asker = chat_move.Asker(sub="user-ana", role="editor", platform_admin=False)
    limit = chat_reload._Limit(hers, "sub-a", True, told=True)
    asyncio.run(chat_reload._wait_and_reload(cid, asker, "", {}, ("", 0), None, 60.0, limit=limit))
    if comes == "no round":
        assert events == [("goes on", "user-ana")] and moves == [hers]
    else:
        assert events == [("closed", "account"), ("goes on", "user-ana")], comes
        assert moves == ([hers] if comes == "a round during the move" else [])
