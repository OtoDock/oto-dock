"""Meeting creation authorization — a real-human VIEWER must not be able to
convene a meeting that makes a Shared-only agent (or any agent-scope meeting)
run with agent-scope MANAGER capability (shared ``/workspace/`` RW).

This mirrors ``_enforce_task_scope`` for tasks (api/tasks/task_access.py): agent-scope
participation requires editor+. A participant runs agent scope when the meeting
is agent-scoped OR the agent is Shared-only. User-scope participants run as the
caller's own per-agent role (self-limiting), so read access suffices.

Run individually (conftest DB-pool gotcha):
    venv/bin/python -m pytest tests/meetings/test_meeting_authz.py -q
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from api.meetings.meetings import CreateMeetingRequest, create_meeting
from auth.providers import UserContext
from core.sandbox.session_config_dir import SHARED_ONLY_BELOW_EDITOR
from storage.agents import agent_store


def _user(role_map: dict[str, str], sub: str = "u-1") -> UserContext:
    return UserContext(
        sub=sub, email=f"{sub}@x.test", name="U", role="member",
        agents=list(role_map.keys()), agent_roles=dict(role_map),
    )


def _create(user, agents, scope="user", x_agent_name=None):
    req = CreateMeetingRequest(
        topic="t", agents=agents, scope=scope,
        parent_session_id="", parent_run_id="",
    )
    return asyncio.run(create_meeting(req, user=user, x_agent_name=x_agent_name))


def test_viewer_cannot_include_shared_only_agent(temp_db):
    agent_store.create_agent("ops", "Ops", collaborative=True)
    agent_store.create_agent("caller", "Caller", default_scope="agent", collaborative=False)
    # Manager on the moderator (ops), only VIEWER on the Shared-only caller.
    u = _user({"ops": "manager", "caller": "viewer"})
    with pytest.raises(HTTPException) as ei:
        _create(u, ["ops", "caller"], scope="user", x_agent_name="ops")
    assert ei.value.status_code == 403
    assert "caller" in ei.value.detail
    # The one short sentence a person below editor reads on a Shared-only agent.
    assert SHARED_ONLY_BELOW_EDITOR in ei.value.detail


def test_editor_can_include_shared_only_agent(temp_db):
    agent_store.create_agent("ops", "Ops", collaborative=True)
    agent_store.create_agent("caller", "Caller", default_scope="agent", collaborative=False)
    u = _user({"ops": "manager", "caller": "editor"})
    out = _create(u, ["ops", "caller"], scope="user", x_agent_name="ops")
    assert out["status"] == "pending"


def test_viewer_user_scope_collaborative_meeting_ok(temp_db):
    # A viewer CAN convene a user-scope meeting of collaborative agents — they
    # run as the viewer's own read-only per-agent role, so it is self-limiting.
    agent_store.create_agent("a1", "A1", collaborative=True)
    agent_store.create_agent("a2", "A2", collaborative=True)
    u = _user({"a1": "viewer", "a2": "viewer"})
    out = _create(u, ["a1", "a2"], scope="user", x_agent_name="a1")
    assert out["status"] == "pending"


def test_viewer_cannot_create_agent_scope_meeting(temp_db):
    # Agent-scope meeting → every participant runs agent-scope → editor+ required.
    agent_store.create_agent("a1", "A1", default_scope="agent", collaborative=True)
    agent_store.create_agent("a2", "A2", default_scope="agent", collaborative=True)
    u = _user({"a1": "viewer", "a2": "viewer"})
    with pytest.raises(HTTPException) as ei:
        _create(u, ["a1", "a2"], scope="agent", x_agent_name="a1")
    assert ei.value.status_code == 403


def test_no_meeting_is_created_while_the_platform_is_updating(temp_db, monkeypatch):
    from core import drain
    agent_store.create_agent("a1", "A1", collaborative=True)
    agent_store.create_agent("a2", "A2", collaborative=True)
    u = _user({"a1": "editor", "a2": "editor"})
    monkeypatch.setattr(drain, "_state", drain.HELD)
    with pytest.raises(HTTPException) as ei:
        _create(u, ["a1", "a2"], scope="user", x_agent_name="a1")
    assert ei.value.status_code == 503 and "updating" in ei.value.detail
    assert ei.value.headers == {"Retry-After": "60"}
    monkeypatch.setattr(drain, "_state", drain.RUNNING)
    assert _create(u, ["a1", "a2"], scope="user", x_agent_name="a1")["status"] == "pending"



def test_no_meeting_is_created_or_started_on_a_full_disk(temp_db, monkeypatch):
    from core import work_gate
    from storage.files import disk_floor
    agent_store.create_agent("a1", "A1", collaborative=True)
    agent_store.create_agent("a2", "A2", collaborative=True)
    u = _user({"a1": "editor", "a2": "editor"})
    monkeypatch.setattr(disk_floor, "full", lambda now=None: True)
    with pytest.raises(HTTPException) as ei:
        _create(u, ["a1", "a2"], scope="user", x_agent_name="a1")
    assert (ei.value.status_code, ei.value.detail) == (503, work_gate.DISK_FULL)
    monkeypatch.setattr(disk_floor, "full", lambda now=None: False)
    mid = _create(u, ["a1", "a2"], scope="user", x_agent_name="a1")["meeting_id"]
    # A meeting made before the disk filled does not start on a full disk.
    from api.meetings.meetings import start_meeting_endpoint
    from services.meetings import meeting_orchestrator
    started: list = []

    async def _start(meeting_id):
        started.append(meeting_id)
    monkeypatch.setattr(meeting_orchestrator, "start_meeting", _start)
    monkeypatch.setattr(disk_floor, "full", lambda now=None: True)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(start_meeting_endpoint(mid, user=u, x_agent_name=None))
    assert (ei.value.status_code, ei.value.detail) == (503, work_gate.DISK_FULL)
    assert started == []
    monkeypatch.setattr(disk_floor, "full", lambda now=None: False)
    assert asyncio.run(start_meeting_endpoint(mid, user=u, x_agent_name=None))["status"] == "starting"

def _nouser(agent: str) -> UserContext:
    """No-user AGENT_SESSION JWT (agent-scope task / trigger / phone)."""
    return UserContext(
        sub="session:s-1", email="", name="", role="agent",
        is_api_key=True, session_id="s-1", agent=agent,
    )


def test_nouser_session_clamped_to_roster(temp_db):
    # C4 (2026-08-14): a no-user session used to skip ALL per-participant
    # checks — it could convene any agent that exists. Its reach is now its
    # agent's delegation roster ∪ itself (autonomy needs explicit wiring).
    agent_store.create_agent("a1", "A1", default_scope="agent", collaborative=True)
    agent_store.create_agent("a2", "A2", default_scope="agent", collaborative=True)
    agent_store.create_agent("a3", "A3", default_scope="agent", collaborative=True)
    agent_store.set_delegation_targets("a1", ["a2"])
    # Wired participant: allowed.
    out = _create(_nouser("a1"), ["a1", "a2"], scope="agent", x_agent_name="a1")
    assert out["status"] == "pending"
    # Unwired participant: 403, naming the agent.
    with pytest.raises(HTTPException) as ei:
        _create(_nouser("a1"), ["a1", "a3"], scope="agent", x_agent_name="a1")
    assert ei.value.status_code == 403
    assert "a3" in ei.value.detail


def test_nouser_clamp_ignores_client_header(temp_db):
    # The roster is read from the TOKEN's agent — a spoofed X-Agent-Name
    # naming a well-wired agent must not widen the reach.
    agent_store.create_agent("a1", "A1", default_scope="agent", collaborative=True)
    agent_store.create_agent("hub", "Hub", default_scope="agent", collaborative=True)
    agent_store.create_agent("a3", "A3", default_scope="agent", collaborative=True)
    agent_store.set_delegation_targets("hub", ["a3", "a1"])
    with pytest.raises(HTTPException) as ei:
        _create(_nouser("a1"), ["a1", "a3"], scope="agent", x_agent_name="hub")
    assert ei.value.status_code == 403


def test_master_key_unclamped(temp_db):
    agent_store.create_agent("a1", "A1", default_scope="agent", collaborative=True)
    agent_store.create_agent("a2", "A2", default_scope="agent", collaborative=True)
    svc = UserContext(sub="api-key", email="", name="", role="admin",
                      is_api_key=True)
    out = _create(svc, ["a1", "a2"], scope="agent", x_agent_name="a1")
    assert out["status"] == "pending"


# ---------------------------------------------------------------------------
# Reading a meeting: every participant, or nothing. Acting in one: the
# creator, an admin, or a session of the participant it is about.
# ---------------------------------------------------------------------------

from api.meetings.meetings import (
    end_meeting_endpoint,
    get_meeting_endpoint,
    get_transcript_endpoint,
    leave_meeting_endpoint,
    list_meetings_endpoint,
    propose_conclude_endpoint,
    start_meeting_endpoint,
)
from storage import database as task_store
from storage.chat import meeting_status


def _nouser_on(agent: str, sid: str) -> UserContext:
    return UserContext(sub=f"session:{sid}", email="", name="", role="agent",
                       is_api_key=True, session_id=sid, agent=agent)


def _office():
    for slug in ("head", "alpha", "beta"):
        agent_store.create_agent(slug, slug.title(), default_scope="agent", collaborative=True)
    agent_store.set_delegation_targets("head", ["alpha", "beta"])


def _turns(mid: str) -> None:
    import json
    task_store.add_meeting_turn(mid, 1, 0, "head", "assistant", "HEAD office margin",
                                "x" * 400, json.dumps([{"name": "Read", "input": "office/x.xlsx"}]),
                                "s-head", 0.0)
    task_store.add_meeting_turn(mid, 2, 0, "beta", "assistant", "BETA other project", "",
                                "[]", "s-beta", 0.0)


def _list(user, agent=None):
    return asyncio.run(list_meetings_endpoint(agent=agent, status=None, created_by=None,
                                              limit=50, offset=0, user=user))


def _status_of(call, *args, **kw) -> int:
    with pytest.raises(HTTPException) as ei:
        asyncio.run(call(*args, **kw))
    return ei.value.status_code


def test_pm_cannot_read_meeting_with_foreign_participants(temp_db):
    """A contributor on one project agent never lists, opens or transcribes
    an agent-scope meeting that includes agents they cannot read, nor
    another person's user-scope meeting by id; a reader of every
    participant does, and the page's total counts what it lists."""
    _office()
    mid = _create(_nouser_on("head", "s-h"), ["head", "alpha", "beta"], scope="agent",
                  x_agent_name="head")["meeting_id"]
    _turns(mid)
    pm = _user({"alpha": "contributor"}, sub="pm-1")
    rows = _list(pm)
    assert rows["meetings"] == [] and rows["total"] == 0
    assert _list(pm, agent="alpha")["meetings"] == []
    for call in (get_meeting_endpoint, get_transcript_endpoint):
        assert _status_of(call, mid, user=pm) == 404
    # Readers of every participant: the CEO, and the head's own run.
    ceo = _user({"head": "manager", "alpha": "manager", "beta": "manager"}, sub="ceo-1")
    assert {t["agent"] for t in asyncio.run(get_transcript_endpoint(mid, user=ceo))["turns"]} == {"head", "beta"}
    listed = _list(ceo)
    assert [m["id"] for m in listed["meetings"]] == [mid] and listed["total"] == 1
    assert asyncio.run(get_meeting_endpoint(mid, user=_nouser_on("head", "s-h2")))["id"] == mid
    # A no-user session on alpha reads alpha's own meetings only.
    assert _list(_nouser_on("alpha", "s-a"))["meetings"] == []
    assert _status_of(get_meeting_endpoint, mid, user=_nouser_on("alpha", "s-a")) == 404

    # A user-scope meeting is its creator's: not listed to a run on alpha,
    # not readable by id by the PM, nor by another manager of both agents.
    mid2 = _create(ceo, ["head", "alpha"], scope="user", x_agent_name="head")["meeting_id"]
    _turns(mid2)
    assert mid2 not in [m["id"] for m in _list(_nouser_on("alpha", "s-a"))["meetings"]]
    assert _status_of(get_transcript_endpoint, mid2, user=pm) == 404
    assert _status_of(get_meeting_endpoint, mid2, user=_nouser_on("alpha", "s-a")) == 404
    cfo = _user({"head": "manager", "alpha": "manager"}, sub="cfo-1")
    assert _status_of(get_meeting_endpoint, mid2, user=cfo) == 404
    assert asyncio.run(get_meeting_endpoint(mid2, user=ceo))["id"] == mid2
    assert [m["id"] for m in _list(ceo)["meetings"]] == [mid2, mid]


def _person_session(role_map: dict[str, str], agent: str, sub: str = "u-1") -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@x.test", name="U", role="member",
                       agents=list(role_map), agent_roles=dict(role_map),
                       is_api_key=True, session_id="s-u", agent=agent)


@pytest.mark.parametrize("role,reads", [("viewer", False), ("contributor", False),
                                        ("editor", True), ("manager", True)])
def test_an_agents_own_meeting_shows_from_the_editor_tier(temp_db, role, reads):
    """The list, its total, the single read and the transcript, for a person
    at the dashboard and for their session; on every participant, so one
    agent below the tier closes the meeting."""
    _office()
    # As 2.0.0 stored one: an agent-scope row of the agent's own run.
    mid = task_store.create_meeting("mtg-own", "t", '["head", "alpha"]', "head", "round_robin", 30,
                                    "chat-1", None, None, "agent", "head")["id"]
    _turns(mid)
    both = {"head": role, "alpha": role}
    mixed = {"head": "manager", "alpha": role}
    for rows in (both, mixed):
        for u in (_user(rows), _person_session(rows, "head"), _person_session(rows, "alpha")):
            listed = _list(u)
            assert ([m["id"] for m in listed["meetings"]], listed["total"]) == (([mid], 1) if reads else ([], 0))
            assert [m["id"] for m in _list(u, agent="alpha")["meetings"]] == ([mid] if reads else [])
            for call in (get_meeting_endpoint, get_transcript_endpoint):
                if reads:
                    assert asyncio.run(call(mid, user=u))
                else:
                    assert _status_of(call, mid, user=u) == 404


def test_the_agent_itself_and_an_admin_read_the_agents_own_meeting(temp_db):
    _office()
    mid = task_store.create_meeting("mtg-own", "t", '["head", "alpha"]', "head", "round_robin", 30,
                                    "chat-1", None, None, "agent", "head")["id"]
    admin = UserContext(sub="user-admin", email="a@x.test", name="A", role="admin")
    for u in (_nouser_on("head", "s-h"), admin):
        assert asyncio.run(get_meeting_endpoint(mid, user=u))["id"] == mid
        assert [m["id"] for m in _list(u)["meetings"]] == [mid]
    # An outside person's session reaches no meeting route; the read answers
    # the same, also for a meeting of its own agent with itself.
    alone = task_store.create_meeting("mtg-alone", "t", '["head", "head"]', "head", "round_robin", 30,
                                      "chat-2", None, None, "agent", "head")["id"]
    assert {m["id"] for m in _list(_nouser_on("head", "s-h"))["meetings"]} == {mid, alone}
    outside = UserContext(sub="session:s-x", email="", name="", role="agent", is_api_key=True,
                          session_id="s-x", agent="head", external_claim="phone:+30")
    assert _list(outside)["meetings"] == []
    for m in (mid, alone):
        assert _status_of(get_transcript_endpoint, m, user=outside) == 404


def test_a_persons_own_meeting_stays_theirs_below_the_tier(temp_db):
    _office()
    mine = {"head": "viewer", "alpha": "viewer"}
    mid = _create(_user(mine), ["head", "alpha"], scope="user", x_agent_name="head")["meeting_id"]
    _turns(mid)
    for u in (_user(mine), _person_session(mine, "head")):
        assert [m["id"] for m in _list(u)["meetings"]] == [mid]
        assert asyncio.run(get_meeting_endpoint(mid, user=u))["id"] == mid
        assert asyncio.run(get_transcript_endpoint(mid, user=u))["turns"]


def test_a_persons_own_meeting_is_started_by_them(temp_db, monkeypatch):
    """It runs on their accounts. An admin starts one the agent convened."""
    from services.meetings import meeting_orchestrator
    started: list = []

    async def _no_start(meeting_id):
        started.append(meeting_id)
    monkeypatch.setattr(meeting_orchestrator, "start_meeting", _no_start)
    _office()
    ceo = _user({"head": "manager", "alpha": "manager"}, sub="ceo-1")
    admin = UserContext(sub="user-admin", email="a@x.test", name="A", role="admin")
    admins_session = UserContext(sub="user-admin", email="a@x.test", name="A", role="admin",
                                 is_api_key=True, session_id="s-adm", agent="head")
    own = _create(ceo, ["head", "alpha"], scope="user", x_agent_name="head")["meeting_id"]
    for u in (admin, admins_session):
        assert _status_of(start_meeting_endpoint, own, user=u, x_agent_name=None) == 403
    assert asyncio.run(start_meeting_endpoint(own, user=ceo, x_agent_name=None))["status"] == "starting"
    theirs = _create(ceo, ["head", "alpha"], scope="agent", x_agent_name="head")["meeting_id"]
    assert asyncio.run(start_meeting_endpoint(theirs, user=admin, x_agent_name=None))["status"] == "starting"
    assert _status_of(end_meeting_endpoint, own, user=admin, x_agent_name=None) == 400  # not running yet


def test_a_meeting_of_the_agents_is_started_at_the_editor_tier_by_the_role_now(temp_db, monkeypatch):
    """By its maker and by their own session in it, on every participant; a
    maker who lost the role on one of them reads what to ask for. The agent
    itself and an admin need no row at this door (the build judges the
    convener again)."""
    from api.meetings import meetings as meetings_api
    from services.meetings import meeting_orchestrator

    async def _no_start(meeting_id):
        return None
    monkeypatch.setattr(meeting_orchestrator, "start_meeting", _no_start)

    _office()
    task_store.upsert_user("ceo-1", "c@x.test", "C", "member")
    made = _user({"head": "manager", "alpha": "editor"}, sub="ceo-1")

    def _meeting(mid: str, by: str) -> str:
        """Hosted in the chat of session ``s-host``, whose standing the route
        asks of the orchestrator itself."""
        return task_store.create_meeting(mid, "t", '["head", "alpha"]', "head", "round_robin", 30,
                                         "", "s-host", None, "agent", by)["id"]

    def _as(rows: dict[str, str], *, session: bool) -> UserContext:
        return UserContext(sub="ceo-1", email="c@x.test", name="C", role="member", agents=list(rows),
                           agent_roles=dict(rows), is_api_key=session,
                           session_id="s-host" if session else "", agent="head" if session else "")

    mid = _meeting("mtg-ceos", "ceo-1")
    for session in (False, True):
        for lower in ({"head": "manager", "alpha": "viewer"}, {"head": "contributor", "alpha": "editor"},
                      {"head": "manager"}, {}):
            with pytest.raises(HTTPException) as e:
                asyncio.run(start_meeting_endpoint(mid, user=_as(lower, session=session), x_agent_name=None))
            assert (e.value.status_code, e.value.detail) == (403, meetings_api.START_BELOW_EDITOR), (session, lower)
        still = _as({"head": "editor", "alpha": "editor"}, session=session)
        assert asyncio.run(start_meeting_endpoint(mid, user=still, x_agent_name=None))["status"] == "starting"
    admin = UserContext(sub="user-admin", email="a@x.test", name="A", role="admin")
    assert asyncio.run(start_meeting_endpoint(mid, user=admin, x_agent_name=None))["status"] == "starting"
    theirs = _meeting("mtg-heads", "head")
    assert asyncio.run(start_meeting_endpoint(theirs, user=_nouser_on("head", "s-host"),
                                              x_agent_name=None))["status"] == "starting"
    # The hosting session acts for the meeting's convener alone: for nobody it
    # starts no person's, for a person it starts not the agent's own, and
    # another session of the agent starts neither.
    everywhere = {"head": "manager", "alpha": "manager"}
    for meeting, who in ((mid, _nouser_on("head", "s-host")), (theirs, _as(everywhere, session=True)),
                         (mid, _nouser_on("head", "s-else")), (theirs, _nouser_on("head", "s-else"))):
        with pytest.raises(HTTPException) as e:
            asyncio.run(start_meeting_endpoint(meeting, user=who, x_agent_name=None))
        assert (e.value.status_code, e.value.detail) == (403, meetings_api.START_AGENTS)
    # A row that names nobody is started by no role.
    nobodys = task_store.create_meeting("mtg-nobody", "t", "[]", "head", "round_robin", 30, "", None, None,
                                        "agent", "ceo-1")["id"]
    assert _status_of(start_meeting_endpoint, nobodys, user=made, x_agent_name=None) == 403


def test_a_meeting_is_a_persons_or_its_agents(temp_db):
    """A scope is one of the two its moderator's mode offers; a row of
    another, or of none, is no exception at the start."""
    from api.meetings import meetings as meetings_api
    _office()
    ceo = _user({"head": "manager", "alpha": "manager"}, sub="ceo-1")
    for scope in ("team", "global", ""):
        with pytest.raises(HTTPException) as e:
            _create(ceo, ["head", "alpha"], scope=scope, x_agent_name="head")
        assert (e.value.status_code, e.value.detail) == (400, (
            "This agent can hold a personal meeting or a meeting of its own. Set the scope to user or agent.")), scope
    # An agent of one mode names its own.
    agent_store.create_agent("pool", "Pool", default_scope="agent", collaborative=False)
    agent_store.create_agent("own", "Own", default_scope="user", collaborative=False)
    both = _user({"pool": "manager", "own": "manager", "alpha": "manager"}, sub="ceo-1")
    for moderator, scope, said in (
            ("pool", "user", "This agent can hold a meeting of its own. Set the scope to agent."),
            ("own", "agent", "This agent can hold a personal meeting. Set the scope to user.")):
        with pytest.raises(HTTPException) as e:
            _create(both, [moderator, "alpha"], scope=scope, x_agent_name=moderator)
        assert (e.value.status_code, e.value.detail) == (400, said)
    below = _user({"head": "viewer", "alpha": "viewer"}, sub="ceo-1")
    for scope, said in (("team", meetings_api.START_BELOW_EDITOR), ("", "")):
        row = task_store.create_meeting(f"mtg-{scope}", "t", '["head", "alpha"]', "head", "round_robin", 30,
                                        "", None, None, scope, "ceo-1")
        assert meetings_api._start_refusal(row, below, own_session=False) == said, scope


def test_the_master_key_passes_the_start_and_its_route_list_holds_no_meeting(temp_db):
    from api.meetings import meetings as meetings_api
    from auth.service_endpoints import is_service_endpoint_allowed
    _office()
    svc = UserContext(sub="api-key", email="", name="", role="admin", is_api_key=True)
    ceo = _user({"head": "viewer", "alpha": "viewer"}, sub="ceo-1")
    own = _create(ceo, ["head", "alpha"], scope="user", x_agent_name="head")["meeting"]
    assert meetings_api._start_refusal(own, svc, own_session=False) == ""
    admin = UserContext(sub="user-admin", email="a@x.test", name="A", role="admin")
    assert meetings_api._start_refusal(own, admin, own_session=False) == meetings_api.START_PERSONAL
    for method, path in (("POST", "/start"), ("POST", "/end"), ("GET", ""), ("GET", "/transcript")):
        assert not is_service_endpoint_allowed(method, f"/v1/meetings/{own['id']}{path}")


def test_each_refused_start_says_who_may(temp_db):
    from api.meetings import meetings as meetings_api
    _office()
    ceo = _user({"head": "manager", "alpha": "manager"}, sub="ceo-1")
    other = _user({"head": "manager", "alpha": "manager"}, sub="cfo-1")
    admin = UserContext(sub="user-admin", email="a@x.test", name="A", role="admin")
    for scope, who, said in (("agent", other, meetings_api.START_AGENTS),
                             ("user", admin, meetings_api.START_PERSONAL)):
        mid = _create(ceo, ["head", "alpha"], scope=scope, x_agent_name="head")["meeting_id"]
        with pytest.raises(HTTPException) as e:
            asyncio.run(start_meeting_endpoint(mid, user=who, x_agent_name=None))
        assert (e.value.status_code, e.value.detail) == (403, said)


def test_the_verbs_take_the_creator_or_the_participants_own_session(temp_db, monkeypatch):
    """start and end: the creator, an admin or the moderator's own session in
    the meeting; leave and propose-conclude: the creator, an admin or the
    named participant's own meeting session. Another session of the same
    agent is none of them. A header a cookie sends grants nothing; a session
    acts for its own agent whatever it sends; a caller who can neither read
    nor act gets 404."""
    from services.meetings import meeting_orchestrator

    async def _no_start(meeting_id):
        return None
    monkeypatch.setattr(meeting_orchestrator, "start_meeting", _no_start)
    _office()
    ceo = _user({"head": "manager", "alpha": "manager", "beta": "manager"}, sub="ceo-1")
    mid = _create(ceo, ["head", "alpha", "beta"], scope="agent", x_agent_name="head")["meeting_id"]
    pm = _user({"alpha": "contributor"}, sub="pm-1")
    reader = _user({"head": "manager", "alpha": "manager", "beta": "manager"}, sub="cfo-1")
    head, alpha, beta = (_nouser_on(a, f"s-{a}") for a in ("head", "alpha", "beta"))
    # The meeting's own sessions; another session of the moderator's agent is none of them.
    from core.session import session_state
    for slug in ("head", "alpha", "beta"):
        monkeypatch.setitem(session_state._meeting_session_info, f"s-{slug}", {
            "pump_session_id": meeting_orchestrator.pump_session_of(mid), "agent_slug": slug,
            "is_moderator": slug == "head"})
    elsewhere = _nouser_on("head", "s-head-elsewhere")

    # start
    assert _status_of(start_meeting_endpoint, mid, user=pm, x_agent_name="head") == 404
    assert _status_of(start_meeting_endpoint, mid, user=reader, x_agent_name="head") == 403
    assert _status_of(start_meeting_endpoint, mid, user=alpha, x_agent_name="head") == 403
    assert _status_of(start_meeting_endpoint, mid, user=elsewhere, x_agent_name="head") == 403
    assert asyncio.run(start_meeting_endpoint(mid, user=head, x_agent_name="beta"))["status"] == "starting"
    task_store.update_meeting(mid, status=meeting_status.ACTIVE)

    # propose-conclude: the session's own agent is the proposer
    assert _status_of(propose_conclude_endpoint, mid, user=pm, x_agent_name="alpha") == 404
    assert _status_of(propose_conclude_endpoint, mid, user=reader, x_agent_name="alpha") == 403
    out = asyncio.run(propose_conclude_endpoint(mid, user=alpha, x_agent_name="head"))
    assert out["status"] == "paused" and out["proposed_by"] == "alpha"
    task_store.update_meeting(mid, status=meeting_status.ACTIVE)

    # leave: beta's session leaves beta; the creator names the agent
    assert _status_of(leave_meeting_endpoint, mid, user=reader, x_agent_name="beta") == 403
    assert _status_of(leave_meeting_endpoint, mid, user=_nouser_on("beta", "s-beta-elsewhere")) == 403
    assert asyncio.run(leave_meeting_endpoint(mid, user=beta, x_agent_name="head"))["agent"] == "beta"
    assert asyncio.run(leave_meeting_endpoint(mid, user=ceo, x_agent_name="alpha"))["agent"] == "alpha"

    # end: a participant's session cannot, the moderator's can
    assert _status_of(end_meeting_endpoint, mid, user=pm, x_agent_name="head") == 404
    assert _status_of(end_meeting_endpoint, mid, user=reader, x_agent_name="head") == 403
    assert _status_of(end_meeting_endpoint, mid, user=alpha, x_agent_name="head") == 403
    assert _status_of(end_meeting_endpoint, mid, user=elsewhere, x_agent_name=None) == 403
    assert asyncio.run(end_meeting_endpoint(mid, user=head, x_agent_name=None))["status"] == "concluding"


def test_a_paused_resume_never_overwrites_an_end(temp_db):
    """The orchestrator's read-then-write steps run on the DB executor now:
    the resume after a propose-conclude and the conclusion are conditional
    writes, and a leave takes the row's lock."""
    _office()
    mid = task_store.create_meeting("mtg-atomic", "t", '["head", "alpha", "beta"]', "head",
                                    "round_robin", 30, "chat-1", None, None, "agent", "ceo-1")["id"]
    task_store.update_meeting(mid, status=meeting_status.PAUSED)
    assert task_store.update_meeting_if(mid, meeting_status.ENDABLE,
                                        status=meeting_status.CONCLUDING) is True
    # The resume that lost the race writes nothing.
    assert task_store.update_meeting_if(mid, (meeting_status.PAUSED,),
                                        status=meeting_status.ACTIVE) is False
    assert task_store.get_meeting(mid)["status"] == meeting_status.CONCLUDING
    # The conclusion keeps a terminal row as it is.
    task_store.update_meeting(mid, status=meeting_status.FAILED)
    assert task_store.update_meeting_if(mid, meeting_status.STATUSES - meeting_status.TERMINAL,
                                        status=meeting_status.CONCLUDED) is False
    assert task_store.get_meeting(mid)["status"] == meeting_status.FAILED

    task_store.update_meeting(mid, status=meeting_status.ACTIVE)
    assert task_store.remove_active_participant(mid, "beta", meeting_status.LEAVABLE) == ["head", "alpha"]
    assert task_store.remove_active_participant(mid, "alpha", meeting_status.LEAVABLE) == ["head"]
    assert task_store.remove_active_participant(mid, "beta", meeting_status.LEAVABLE) is None
    task_store.update_meeting(mid, status=meeting_status.CONCLUDED)
    assert task_store.remove_active_participant(mid, "head", meeting_status.LEAVABLE) is None


# ---------------------------------------------------------------------------
# A leave through the route reaches the round loop: the loop re-reads the
# row's active list each round and writes its own departures through the
# row's lock.
# ---------------------------------------------------------------------------

def _leave_office(monkeypatch):
    import json

    from services.meetings import meeting_orchestrator as MO
    _office()
    agent_store.create_agent("gamma", "Gamma", default_scope="agent", collaborative=True)
    ceo = _user({a: "manager" for a in ("head", "alpha", "beta", "gamma")}, sub="ceo-1")
    mid = task_store.create_meeting(
        "mtg-leave", "t", json.dumps(["head", "alpha", "beta", "gamma"]), "head",
        "directed", 30, "chat-leave", None, None, "agent", "ceo-1")["id"]
    task_store.update_meeting(mid, status=meeting_status.ACTIVE)
    sessions = {a: f"s-{a}" for a in ("head", "alpha", "beta", "gamma")}
    closed: list[str] = []

    class _Layer:
        async def close_session(self, sid):
            closed.append(sid)
    from core.session import session_state
    for agent, sid in sessions.items():
        monkeypatch.setitem(MO._meeting_session_layers, sid, _Layer())
        # The meeting's own sessions, as the orchestrator registers them.
        monkeypatch.setitem(session_state._meeting_session_info, sid, {
            "pump_session_id": MO.pump_session_of(mid), "agent_slug": agent, "is_moderator": agent == "head"})
    return ceo, mid, sessions, closed


def _run_rounds(monkeypatch, mid, sessions, turn):
    """meeting_produce on the real row, each turn scripted by ``turn(agent)``;
    returns the rounds run and the SYSTEM events emitted."""
    from types import SimpleNamespace

    from core.events.common_events import SYSTEM
    from services.meetings import meeting_orchestrator as MO
    rounds: list[list[str]] = []

    async def fake_live(agent, agent_sessions, meeting, transcript, pending, q, meeting_id):
        rounds.append([agent])
        return await turn(agent)

    async def fake_batch(ready, agent_sessions, meeting, transcript, pending, q, meeting_id):
        rounds.append(list(ready))
        return [await turn(a) for a in ready]
    monkeypatch.setattr(MO, "_run_live_turn", fake_live)
    monkeypatch.setattr(MO, "_run_parallel_batch", fake_batch)

    async def _go():
        q: asyncio.Queue = asyncio.Queue()
        await MO.meeting_produce(mid, sessions, q,
                                 SimpleNamespace(chat_id="chat-mtg", system_queue=[]))
        events = []
        while not q.empty():
            ev = q.get_nowait()
            if ev.type == SYSTEM:
                events.append(ev.data)
        return events
    return rounds, asyncio.run(_go())


def _said(agent, *, directed=(), called=()):
    from services.meetings import meeting_orchestrator as MO
    text = f"{agent} reports its findings in full. " * 3
    return MO.TurnResult(agent=agent, events=[], content=text, directed_to=list(directed),
                         tools_called=set(called), tail_text=len(text))


def test_a_rest_leave_during_a_round_keeps_the_agent_out(temp_db, monkeypatch):
    """The creator takes beta out while alpha's turn runs and alpha then
    addresses beta: beta gets no further turn, its session is closed and the
    dashboard is told it left."""
    import json

    from ws import wire_events as wire
    ceo, mid, sessions, closed = _leave_office(monkeypatch)
    spoken: list[str] = []

    async def turn(agent):
        spoken.append(agent)
        if agent == "head":
            return (_said("head", directed=["alpha"]) if spoken.count("head") == 1
                    else _said("head", called=("end_meeting",)))
        if agent == "alpha":
            await leave_meeting_endpoint(mid, user=ceo, x_agent_name="beta")
            return _said("alpha", directed=["beta", "gamma"])
        return _said(agent)

    rounds, events = _run_rounds(monkeypatch, mid, sessions, turn)
    # gamma answers alone, then the moderator wraps up.
    assert rounds == [["head"], ["alpha"], ["gamma"], ["head"]]
    assert closed == ["s-beta"]
    assert [e["agent"] for e in events
            if e.get("subtype") == wire.SUBTYPE_MEETING_AGENT_LEFT] == ["beta"]
    assert json.loads(task_store.get_meeting(mid)["active_participants"]) == ["head", "alpha", "gamma"]


def test_work_queued_for_a_removed_agent_is_dropped(temp_db, monkeypatch):
    """The moderator addresses only beta while the creator takes beta out:
    the work is dropped, nobody else is ready and the moderator spoke last,
    so the meeting concludes."""
    ceo, mid, sessions, closed = _leave_office(monkeypatch)

    async def turn(agent):
        await leave_meeting_endpoint(mid, user=ceo, x_agent_name="beta")
        return _said("head", directed=["beta"])

    rounds, events = _run_rounds(monkeypatch, mid, sessions, turn)
    assert rounds == [["head"]]
    assert closed == ["s-beta"]
    ends = [e for e in events if e.get("subtype") == "meeting_concluded"]
    assert ends and "error" not in ends[-1]


def test_a_rest_leave_of_the_moderator_ends_the_meeting(temp_db, monkeypatch):
    """The creator takes the moderator out while alpha's turn runs: the
    meeting ends after that round, as when the moderator fails, and beta,
    whom alpha addressed, never runs."""
    from ws import wire_events as wire
    ceo, mid, sessions, closed = _leave_office(monkeypatch)
    spoken: list[str] = []

    async def turn(agent):
        spoken.append(agent)
        if agent == "head":
            return _said("head", directed=["alpha"])
        await leave_meeting_endpoint(mid, user=ceo, x_agent_name="head")
        return _said("alpha", directed=["beta"])

    rounds, events = _run_rounds(monkeypatch, mid, sessions, turn)
    assert rounds == [["head"], ["alpha"]]
    assert closed == ["s-head"]
    assert [e["agent"] for e in events
            if e.get("subtype") == wire.SUBTYPE_MEETING_AGENT_LEFT] == ["head"]
    ends = [e for e in events if e.get("subtype") == "meeting_concluded"]
    assert ends and "error" not in ends[-1]


@pytest.mark.parametrize("gamma_ends", ["leaves", "fails"])
def test_the_round_loop_never_writes_a_removed_agent_back(temp_db, monkeypatch, gamma_ends):
    """The creator takes beta out while gamma's turn runs, and gamma then
    leaves (its own leave_meeting) or fails: the loop's own departure is
    written through the row's lock and beta stays out of the row."""
    import json
    ceo, mid, sessions, closed = _leave_office(monkeypatch)
    spoken: list[str] = []

    async def turn(agent):
        spoken.append(agent)
        if agent == "head":
            return (_said("head", directed=["gamma"]) if spoken.count("head") == 1
                    else _said("head", called=("end_meeting",)))
        if agent == "gamma":
            await leave_meeting_endpoint(mid, user=ceo, x_agent_name="beta")
            if gamma_ends == "leaves":
                await leave_meeting_endpoint(mid, user=_nouser_on("gamma", "s-gamma"))
                return _said("gamma", called=("leave_meeting",))
            return _said("gamma", called=("_failed",))
        return _said(agent)

    rounds, _ = _run_rounds(monkeypatch, mid, sessions, turn)
    assert "beta" not in spoken
    assert json.loads(task_store.get_meeting(mid)["active_participants"]) == ["head", "alpha"]
    # Every departure's session is closed when it leaves (the failed one by
    # the failure path, which closes it the same way).
    assert sorted(closed) == ["s-beta", "s-gamma"]


def test_thinking_goes_to_an_admin_or_the_creator_only(temp_db):
    """The rule: a turn's thinking is hidden from the other agents and from
    every reader but a person at the dashboard who is an admin or the
    meeting's creator."""
    _office()
    ceo = _user({"head": "manager", "alpha": "manager", "beta": "manager"}, sub="ceo-1")
    mid = _create(ceo, ["head", "alpha", "beta"], scope="agent", x_agent_name="head")["meeting_id"]
    _turns(mid)
    head_turn = lambda u: next(t for t in asyncio.run(
        get_transcript_endpoint(mid, user=u))["turns"] if t["agent"] == "head")
    assert head_turn(ceo)["thinking"] == "x" * 400                       # the creator
    admin = UserContext(sub="root-1", email="r@x", name="r", role="admin", agents=[])
    assert head_turn(admin)["thinking"] == "x" * 400                     # an admin
    reader = _user({"head": "manager", "alpha": "manager", "beta": "manager"}, sub="cfo-1")
    assert "thinking" not in head_turn(reader)                           # another reader
    token = UserContext(sub="ceo-1", email="c@x", name="c", role="admin", agents=[],
                        is_api_key=True, session_id="s9", agent="head")
    assert "thinking" not in head_turn(token)                            # never a token


def test_the_participants_prompt_carries_no_thinking(temp_db):
    import json

    from services.meetings import meeting_context
    _office()
    meeting = {"id": "m1", "topic": "margins", "participants": json.dumps(["head", "beta"]),
               "moderator": "head", "scope": "agent"}
    transcript = [{"agent": "head", "role": "assistant", "content": "HEAD says hi",
                   "thinking": "SECRET-REASONING", "tools": []}]
    prompt = meeting_context.build_turn_prompt(meeting, "beta", transcript)
    assert "HEAD says hi" in prompt and "SECRET-REASONING" not in prompt


@pytest.mark.parametrize("gamma_ends", ["leaves", "fails"])
def test_every_departure_reaches_the_others_without_a_turn_of_its_own(temp_db, monkeypatch, gamma_ends):
    """The creator takes beta out while gamma's turn runs, and gamma then
    leaves or fails: the transcript says each is gone, the moderator reads it
    in its next prompt (the wrap-up after gamma's leave), and no line queues
    anybody."""
    from types import SimpleNamespace

    from services.meetings import meeting_context, meeting_orchestrator as MO
    ceo, mid, sessions, _closed = _leave_office(monkeypatch)
    spoken: list[str] = []
    prompts: list[str] = []
    seen: list[list[dict]] = []

    async def fake_live(agent, agent_sessions, meeting, transcript, pending, q, meeting_id):
        spoken.append(agent)
        seen.append(transcript)
        if agent == "head":
            prompts.append(meeting_context.build_turn_prompt(meeting, "head", transcript))
            return (_said("head", directed=["gamma"]) if spoken.count("head") == 1
                    else _said("head", called=("end_meeting",)))
        await leave_meeting_endpoint(mid, user=ceo, x_agent_name="beta")
        if gamma_ends == "leaves":
            await leave_meeting_endpoint(mid, user=_nouser_on("gamma", "s-gamma"))
            return _said("gamma", called=("leave_meeting",))
        return _said("gamma", called=("_failed",))
    monkeypatch.setattr(MO, "_run_live_turn", fake_live)
    asyncio.run(MO.meeting_produce(mid, sessions, asyncio.Queue(),
                                   SimpleNamespace(chat_id="chat-mtg", system_queue=[])))
    lines = [e["content"] for e in seen[-1] if e["agent"] == "system"]
    assert "Beta (`beta`) is no longer in the meeting; do not address them." in lines
    assert "Gamma (`gamma`) is no longer in the meeting; do not address them." in lines
    if gamma_ends == "leaves":
        assert spoken == ["head", "gamma", "head"]
        assert "Beta (`beta`) is no longer in the meeting" in prompts[-1]
        assert "Gamma (`gamma`) is no longer in the meeting" in prompts[-1]
    else:
        # The moderator spoke last before the failure: the meeting concludes.
        assert spoken == ["head", "gamma"]


def test_the_roster_lists_the_agents_still_in_the_meeting(temp_db):
    import json

    from services.meetings import meeting_context
    _office()
    meeting = {"id": "m1", "topic": "margins", "moderator": "head", "scope": "agent",
               "participants": json.dumps(["head", "alpha", "beta"]),
               "active_participants": json.dumps(["head", "alpha"])}
    prompt = meeting_context.build_turn_prompt(meeting, "alpha", [])
    assert "(`head`)" in prompt and "(`alpha`)" in prompt and "(`beta`)" not in prompt
    # A row without the live list (an older caller) shows the convened roster.
    meeting.pop("active_participants")
    assert "(`beta`)" in meeting_context.build_turn_prompt(meeting, "alpha", [])


# ---------------------------------------------------------------------------
# A concluded meeting leaves its host chat a note for the next turn
# ---------------------------------------------------------------------------

def _note_office(monkeypatch, *, person=True, run_id=None, chat_id="chat-leave"):
    """A real meeting row (topic, host chat, run) on a real host chat; the
    creator a person with a row, or not."""
    import json

    from services.meetings import meeting_orchestrator as MO
    _office()
    agent_store.create_agent("gamma", "Gamma", default_scope="agent", collaborative=True)
    if person:
        task_store.upsert_user("ceo-1", "ceo@x.test", "Ceo", "member")
        task_store.set_user_agents("ceo-1", ["head", "alpha", "beta", "gamma"], "test",
                                   {a: "manager" for a in ("head", "alpha", "beta", "gamma")})
    task_store.create_chat(chat_id, "ceo-1", "head", "default")
    mid = task_store.create_meeting(
        "mtg-note", "office margins", json.dumps(["head", "alpha", "beta", "gamma"]), "head",
        "directed", 30, chat_id, None, run_id, "agent", "ceo-1")["id"]
    task_store.update_meeting(mid, status=meeting_status.ACTIVE)
    sessions = {a: f"s-{a}" for a in ("head", "alpha", "beta", "gamma")}

    class _Layer:
        async def close_session(self, sid):
            pass
    for sid in sessions.values():
        monkeypatch.setitem(MO._meeting_session_layers, sid, _Layer())
    return mid, sessions


def _wakes(chat_id="chat-leave") -> list[dict]:
    import json
    return json.loads(task_store.get_chat(chat_id)["pending_delegate_wake"] or "[]")


def test_an_ended_meeting_leaves_its_summary_for_the_host_chats_next_turn(temp_db, monkeypatch):
    from services.meetings import meeting_orchestrator as MO
    mid, sessions = _note_office(monkeypatch)
    spoken: list[str] = []

    async def turn(agent):
        spoken.append(agent)
        if agent == "head" and spoken.count("head") == 1:
            return _said("head", directed=["alpha"])
        if agent == "head":
            await MO.end_meeting(mid, "head")
            return MO.TurnResult(agent="head", events=[], content="We keep the margin at 12 %.",
                                 directed_to=[], tools_called={"end_meeting"}, tail_text=27)
        return _said(agent, directed=["head"])
    _run_rounds(monkeypatch, mid, sessions, turn)
    wakes = _wakes()
    assert len(wakes) == 1
    note = wakes[0]["prompt"]
    assert note.startswith(f'[Meeting "office margins" ({mid}) ended ')
    assert "after 3 turns, with Head, Alpha, Beta, Gamma." in note
    assert "Summary: We keep the margin at 12 %." in note
    assert note.endswith("you have only this note.]")
    assert wakes[0]["person"] == "ceo-1" and wakes[0]["role"]
    # The next turn's claim takes it once.
    assert wakes[0]["kind"] == task_store.WAKE_NOTE
    # A sweep's claim leaves it; the next typed turn's claim takes it, once.
    assert task_store.claim_pending_delegate_wake("chat-leave") == []
    assert task_store.claim_pending_delegate_wake("chat-leave", notes=True) == [note]
    assert task_store.claim_pending_delegate_wake("chat-leave", notes=True) == []


def test_a_meeting_that_ran_out_of_speakers_quotes_the_moderators_last_turn(temp_db, monkeypatch):
    mid, sessions = _note_office(monkeypatch, person=False)
    spoken: list[str] = []

    async def turn(agent):
        spoken.append(agent)
        first = agent == "head" and spoken.count("head") == 1
        return _said(agent, directed=["alpha"] if first else [])
    _run_rounds(monkeypatch, mid, sessions, turn)
    wakes = _wakes()
    assert len(wakes) == 1 and "The moderator's last turn: head reports" in wakes[0]["prompt"]
    assert "after 3 turns" in wakes[0]["prompt"]
    assert wakes[0]["person"] == ""


def test_a_task_runs_meeting_leaves_no_note(temp_db, monkeypatch):
    """The run takes the summary as its result; a later continue of the
    run's chat must not be handed the meeting a second time."""
    mid, sessions = _note_office(monkeypatch, run_id="run-1")
    spoken: list[str] = []

    async def turn(agent):
        spoken.append(agent)
        first = agent == "head" and spoken.count("head") == 1
        return _said(agent, directed=["alpha"] if first else [])
    _run_rounds(monkeypatch, mid, sessions, turn)
    assert _wakes() == []


def _drain(q: asyncio.Queue) -> list:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def _produce(mid, sessions, turn):
    """``meeting_produce`` on the real row with ``turn(agent)`` as every live
    turn; returns the events it queued."""
    from types import SimpleNamespace

    from services.meetings import meeting_orchestrator as MO

    async def _go():
        q: asyncio.Queue = asyncio.Queue()
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(MO, "_run_live_turn", lambda agent, *a: turn(agent))
            await MO.meeting_produce(mid, sessions, q,
                                     SimpleNamespace(chat_id="chat-mtg", system_queue=[]))
        return _drain(q)
    return asyncio.run(_go())


def test_a_stopped_meeting_leaves_no_note_and_ends_its_pump(temp_db, monkeypatch):
    """A Stop or a shutdown cancels the producer mid-meeting: no note, and
    the done event still goes out."""
    from types import SimpleNamespace

    from core.events.common_events import PRODUCER_DONE
    from services.meetings import meeting_orchestrator as MO
    mid, sessions = _note_office(monkeypatch)
    started = asyncio.Event()

    async def fake_live(agent, *a):
        if agent == "head":
            return _said("head", directed=["alpha"])
        started.set()
        await asyncio.sleep(3600)
    monkeypatch.setattr(MO, "_run_live_turn", fake_live)

    async def _go():
        q: asyncio.Queue = asyncio.Queue()
        task = asyncio.create_task(MO.meeting_produce(
            mid, sessions, q, SimpleNamespace(chat_id="chat-mtg", system_queue=[])))
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait({task}, timeout=5)
        return _drain(q)
    events = asyncio.run(_go())
    assert events[-1].type == PRODUCER_DONE
    assert any(e.data.get("cancelled") for e in events if e.type != PRODUCER_DONE)
    assert _wakes() == []


def test_a_failed_producer_leaves_no_note(temp_db, monkeypatch):
    from core.events.common_events import PRODUCER_DONE
    mid, sessions = _note_office(monkeypatch)

    async def turn(agent):
        if agent == "head":
            return _said("head", directed=["alpha"])
        raise RuntimeError("the engine went away")
    events = _produce(mid, sessions, turn)
    assert events[-1].type == PRODUCER_DONE
    assert any("error" in e.data for e in events if e.type != PRODUCER_DONE)
    assert _wakes() == []


def test_a_meeting_with_no_turn_leaves_no_note(monkeypatch):
    from services.meetings import meeting_orchestrator as MO
    stored = []
    monkeypatch.setattr(MO.task_store, "append_pending_delegate_wake",
                        lambda *a, **k: stored.append(a) or True)
    asyncio.run(MO._leave_parent_note("mtg-x", [], 0, MO._ENDED, summary=True))
    assert stored == []


def test_a_meeting_a_person_ended_quotes_the_moderators_last_turn(temp_db, monkeypatch):
    """The creator (or an admin) ending the meeting through the route makes
    the moderator's last turn no summary: the note says what it is."""
    from services.meetings import meeting_orchestrator as MO
    mid, sessions = _note_office(monkeypatch)

    async def turn(agent):
        if agent == "head":
            return _said("head", directed=["alpha"])
        assert (await MO.end_meeting(mid))["status"] == meeting_status.CONCLUDING
        return _said("alpha", directed=["head"])
    _produce(mid, sessions, turn)
    (wake,) = _wakes()
    assert "The moderator's last turn: head reports" in wake["prompt"]
    assert "Summary:" not in wake["prompt"]


def test_a_note_that_cannot_be_stored_still_ends_the_host_chats_pump(temp_db, monkeypatch):
    """Whatever the note's store raises, the meeting's done event goes out
    and the host chat's pump ends and leaves the chat."""
    from core.events.stream_pump import ChatStreamPump, _active_pumps
    from core.session import session_kind
    from services.meetings import meeting_orchestrator as MO
    mid, sessions = _note_office(monkeypatch)

    def _broken(*a, **k):
        raise RuntimeError("the store's executor is shutting down")
    monkeypatch.setattr(MO.task_store, "append_pending_delegate_wake", _broken)
    monkeypatch.setattr(MO, "_run_live_turn", lambda agent, *a: _said_now(agent))

    async def _go():
        q: asyncio.Queue = asyncio.Queue()
        pump = ChatStreamPump(chat_id="chat-leave", session_id=f"meeting-{mid}", producer=None,
                              event_queue=q, perm_queue=None, scope="agent",
                              source_type=session_kind.MEETING.source_type)
        pump.producer = asyncio.create_task(MO.meeting_produce(mid, sessions, q, pump))
        pump.system_queue_consumer = True
        pump.queue_closed = False
        _active_pumps["chat-leave"] = pump
        pump.start()
        await asyncio.wait_for(pump._task, 10)
        return pump
    try:
        pump = asyncio.run(_go())
    finally:
        released = "chat-leave" not in _active_pumps
        _active_pumps.pop("chat-leave", None)
    assert pump._task.done() and released
    assert _wakes() == []


async def _said_now(agent):
    return (_said("head", directed=["alpha"]) if agent == "head"
            else _said(agent, directed=["head"]))


def test_the_done_event_goes_out_whatever_the_note_path_raises(temp_db, monkeypatch):
    from core.events.common_events import PRODUCER_DONE
    from services.meetings import meeting_orchestrator as MO
    mid, sessions = _note_office(monkeypatch)

    async def _boom(*a, **k):
        raise KeyError("an unexpected store shape")
    monkeypatch.setattr(MO, "_leave_parent_note", _boom)
    q: asyncio.Queue = asyncio.Queue()

    async def _go():
        from types import SimpleNamespace
        monkeypatch.setattr(MO, "_run_live_turn", lambda agent, *a: _said_now(agent))
        with pytest.raises(KeyError):
            await MO.meeting_produce(mid, sessions, q,
                                     SimpleNamespace(chat_id="chat-mtg", system_queue=[]))
    asyncio.run(_go())
    assert _drain(q)[-1].type == PRODUCER_DONE


def test_a_meeting_gone_before_its_start_still_ends_the_pump(temp_db):
    from types import SimpleNamespace

    from core.events.common_events import PRODUCER_DONE
    from services.meetings import meeting_orchestrator as MO
    q: asyncio.Queue = asyncio.Queue()
    asyncio.run(MO.meeting_produce("mtg-gone", {}, q,
                                   SimpleNamespace(chat_id="chat-mtg", system_queue=[])))
    assert [e.type for e in _drain(q)] == [PRODUCER_DONE]


def test_the_note_cuts_long_closing_words():
    from services.meetings import meeting_context
    note = meeting_context.parent_note(
        {"id": "m1", "topic": "t"}, turns=2, names=["A", "B"],
        last_words="word " * 1000, summary=True, ended_at="2026-10-15 21:00")
    words = note.split("Summary: ", 1)[1].split(" The person sees", 1)[0]
    assert len(words) <= meeting_context.PARENT_NOTE_SUMMARY_CHARS + 1 and words.endswith("…")
    empty = meeting_context.parent_note({"id": "m1", "topic": "t"}, turns=1, names=["A"],
                                        last_words="", summary=False, ended_at="x")
    assert "The moderator wrote no closing words." in empty
