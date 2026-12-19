"""Work a session built below its person's role sets up keeps that role.

A builder may build a session below its person's role on purpose (a call on
a line tied to a person is capped at manager). It marks the session, every
route judges it at that role, and the task, the check back, the delegated
worker and the meeting it creates store that role (``role_cap``). What runs
them later runs at the lower of the role it would run at and the stored one.
A row written before the column has none and runs as it always ran.

Run: cd proxy && python -m pytest tests/tasks/test_work_role_cap.py -v
"""

import asyncio
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

from auth import roles
from auth.providers import UserContext, get_current_user, session_principal, work_cap
from services.scheduler import scheduler
from storage import database as task_store
from storage.agents import agent_store
from storage.pg import get_conn
from tests.tasks._run_rows import owed_deliver

AGENT, OTHER = "rc-agent", "rc-other"
ADMIN = "user-admin"


def _admin(**kw) -> UserContext:
    return UserContext(sub=ADMIN, email="admin@test.com", name="Admin User", role="admin",
                       agents=[AGENT, OTHER], agent_roles={AGENT: "manager"}, **kw)


def _the_tied_call() -> UserContext:
    """An admin's call on a line tied to them: capped at manager on its agent,
    and marked by its builder."""
    from auth.providers import capped_principal
    return __import__("dataclasses").replace(
        capped_principal(_admin(), AGENT, roles.MANAGER), role_cap=roles.MANAGER,
        session_id="s-call", agent=AGENT, is_api_key=True)


@pytest.fixture
def agents(temp_db):
    agent_store.create_agent(AGENT, "Capped", collaborative=True, default_scope="user")
    agent_store.create_agent(OTHER, "Other", collaborative=True, default_scope="user")
    with get_conn() as conn:
        conn.execute("UPDATE users SET username='admin' WHERE sub=%s", (ADMIN,))
        conn.commit()


# --------------------------------------------------------------------------
# The mark
# --------------------------------------------------------------------------

def test_a_line_tied_to_an_admin_marks_its_cap_and_one_tied_to_a_manager_does_not(agents):
    from services.phone import phone_identity
    admin = task_store.get_user(ADMIN)
    assert phone_identity.line_role_cap(admin, AGENT) == roles.MANAGER
    task_store.upsert_user("user-mona", "mona@test.com", "Mona", "member")
    task_store.add_user_agent("user-mona", AGENT, roles.MANAGER, ADMIN)
    assert phone_identity.line_role_cap(task_store.get_user("user-mona"), AGENT) == ""


def test_the_token_carries_the_mark_and_a_later_mint_reads_it_from_the_session(agents):
    from auth.path_policy import SecurityContext
    from auth.session_token import create_session_token, validate_session_token
    from core.session import session_state
    session_state.set_session_security("s-call", SecurityContext(
        role=roles.MANAGER, role_cap=roles.MANAGER, username="admin", agent=AGENT,
        is_admin_agent=False))
    try:
        claims = validate_session_token(create_session_token("s-call", AGENT, ADMIN))
        assert claims["cap"] == roles.MANAGER and claims["role"] == roles.MANAGER
        plain = validate_session_token(create_session_token("s-other", AGENT, ADMIN, role="admin"))
        assert "cap" not in plain
    finally:
        session_state._session_security.pop("s-call", None)


def test_only_a_marked_session_passes_its_role_to_work(agents):
    """A person raised during a session is judged at the old role there, but
    marks nothing: their work follows their role."""
    person = _admin(session_id="s-raised", agent=AGENT, is_api_key=True)
    raised = session_principal(person, {"sid": "s-raised", "agent": AGENT, "role": roles.EDITOR})
    assert raised.acting_role(AGENT) == roles.EDITOR and raised.role_cap == ""
    assert work_cap(raised, AGENT) == ""
    marked = session_principal(person, {"sid": "s-call", "agent": AGENT, "role": roles.MANAGER,
                                        "cap": roles.MANAGER})
    assert marked.role_cap == roles.MANAGER
    assert work_cap(marked, AGENT) == roles.MANAGER
    # Elsewhere it acts at its own row, never an admin's standing.
    assert work_cap(marked, OTHER) == roles.VIEWER
    assert work_cap(_admin(), AGENT) == ""


# --------------------------------------------------------------------------
# Stored where work is created, and lowered, never raised
# --------------------------------------------------------------------------

@pytest.fixture
def client(agents, monkeypatch):
    from api.tasks import tasks as tasks_api
    monkeypatch.setattr(scheduler, "_register_task", lambda task: None)
    app = FastAPI()
    app.include_router(tasks_api.router)
    who = {"u": _the_tied_call()}

    async def _current_user():
        return who["u"]
    app.dependency_overrides[get_current_user] = _current_user
    c = TestClient(app)
    c.who = who
    return c


def _one_time(client, **kw):
    body = {"name": "Later", "agent": AGENT, "prompt": "do it", "delay_seconds": 600,
            "scope": "user", "notification_mode": "none", **kw}
    return client.post("/v1/tasks/one-time", json=body)


def test_a_capped_sessions_task_stores_its_role_and_an_honest_one_none(client):
    r = _one_time(client)
    assert r.status_code == 200, r.text
    assert task_store.get_dynamic_task(r.json()["task_id"])["role_cap"] == roles.MANAGER
    client.who["u"] = _admin()
    r = _one_time(client)
    assert r.status_code == 200, r.text
    assert task_store.get_dynamic_task(r.json()["task_id"])["role_cap"] == ""


def test_an_edit_by_a_capped_session_lowers_the_stored_role(client):
    client.who["u"] = _admin()
    task_id = _one_time(client).json()["task_id"]
    assert task_store.get_dynamic_task(task_id)["role_cap"] == ""
    client.who["u"] = _the_tied_call()
    r = client.patch(f"/v1/tasks/{task_id}", json={"prompt": "do something else"})
    assert r.status_code == 200, r.text
    assert task_store.get_dynamic_task(task_id)["role_cap"] == roles.MANAGER


def test_the_stored_role_only_goes_down(agents):
    task_store.create_dynamic_task("dyn-rc", AGENT, "n", "p", "cli", "one_time", None, None,
                                   600, 3600, ADMIN)
    task_store.lower_task_role_cap("dyn-rc", "")
    assert task_store.get_dynamic_task("dyn-rc")["role_cap"] == ""
    task_store.lower_task_role_cap("dyn-rc", roles.MANAGER)
    assert task_store.get_dynamic_task("dyn-rc")["role_cap"] == roles.MANAGER
    task_store.lower_task_role_cap("dyn-rc", roles.ADMIN)
    assert task_store.get_dynamic_task("dyn-rc")["role_cap"] == roles.MANAGER
    task_store.lower_task_role_cap("dyn-rc", roles.EDITOR)
    assert task_store.get_dynamic_task("dyn-rc")["role_cap"] == roles.EDITOR


def test_the_stored_roles_rank_in_the_store_is_roles_rank(agents):
    """The one statement that lowers a stored role keeps the lower of two as
    the runner does (``shared.lower_cap``, by ``roles.rank``): every pair of
    the effective roles, none, ``external``, which ranks below viewer, and a
    word outside the table, which ranks with viewer."""
    from services.scheduler import shared
    task_store.create_dynamic_task("dyn-rank", AGENT, "n", "p", "cli", "one_time", None, None,
                                   600, 3600, ADMIN)
    words = ["", *roles.EFFECTIVE_ROLES, roles.EXTERNAL, "steward"]
    for stored in words:
        for cap in words:
            with get_conn() as conn:
                conn.execute("UPDATE dynamic_tasks SET role_cap=%s WHERE id='dyn-rank'", (stored,))
                conn.commit()
            task_store.lower_task_role_cap("dyn-rank", cap)
            assert task_store.get_dynamic_task("dyn-rank")["role_cap"] == \
                shared.lower_cap(stored, cap), (stored, cap)


def test_a_meeting_keeps_the_lowest_role_the_session_has_on_its_agents():
    from api.meetings.meetings import _meeting_cap
    assert _meeting_cap(_the_tied_call(), [AGENT, OTHER]) == roles.VIEWER
    assert _meeting_cap(_the_tied_call(), [AGENT]) == roles.MANAGER
    assert _meeting_cap(_admin(), [AGENT, OTHER]) == ""


def test_a_run_copies_its_tasks_role(agents):
    task_store.create_dynamic_task("dyn-run", AGENT, "n", "p", "cli", "one_time", None, None,
                                   600, 3600, ADMIN, role_cap=roles.MANAGER)
    task = scheduler._row_to_task(task_store.get_dynamic_task("dyn-run"))
    assert task.role_cap == roles.MANAGER
    task_store.create_run("run-rc", "dyn-run", AGENT, "manual", None, "p", "one_time", "user",
                          ADMIN, None, task.role_cap)
    assert task_store.get_run("run-rc")["role_cap"] == roles.MANAGER


# --------------------------------------------------------------------------
# Read where it runs
# --------------------------------------------------------------------------

def test_a_capped_tasks_identity_runs_at_its_stored_role(agents):
    from core.config.task_config_builder import resolve_task_identity
    honest = resolve_task_identity(AGENT, "user", ADMIN)
    assert honest.role == roles.ADMIN and honest.role_cap == ""
    capped = resolve_task_identity(AGENT, "user", ADMIN, cap=roles.MANAGER)
    assert capped.role == roles.MANAGER and capped.role_cap == roles.MANAGER
    # The agent's own work on an admin-only agent runs at the cap too.
    agent_store.create_agent("rc-admins", "Admins", collaborative=False, default_scope="agent")
    agent_store.update_agent("rc-admins", is_admin_only=True)
    own = resolve_task_identity("rc-admins", "agent", ADMIN, allow_knowledge_rw=True,
                                cap=roles.MANAGER)
    assert own.role == roles.MANAGER


def test_a_task_from_before_the_column_runs_at_its_creators_role(agents):
    """A database from 2.0.0: the column added by the boot's migrations, empty.
    The pool is closed around the change of shape: a pooled connection's
    prepared statements read the old one."""
    from core.config.task_config_builder import resolve_task_identity
    from storage import pg, schema as pg_schema
    pg.close_pool()
    with get_conn() as conn:
        conn.execute("ALTER TABLE dynamic_tasks DROP COLUMN role_cap")
        conn.execute("ALTER TABLE task_runs DROP COLUMN role_cap")
        conn.execute("ALTER TABLE meetings DROP COLUMN role_cap")
        conn.execute(
            "INSERT INTO dynamic_tasks (id, agent, name, prompt, llm_mode, task_type, "
            "timeout_seconds, created_at, created_by, scope) "
            "VALUES ('dyn-old', %s, 'old', 'p', 'cli', 'one_time', 3600, now()::text, %s, 'user')",
            (AGENT, ADMIN))
        conn.execute(
            "INSERT INTO task_runs (id, task_id, agent, trigger_type, status) "
            "VALUES ('run-old', 'dyn-old', %s, 'manual', 'completed')", (AGENT,))
        conn.commit()
    pg.close_pool()
    with get_conn() as conn:
        pg_schema.init_schema(conn)
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()
    row = task_store.get_dynamic_task("dyn-old")
    assert row["role_cap"] == ""
    task = scheduler._row_to_task(row)
    assert resolve_task_identity(AGENT, task.scope, task.created_by, cap=task.role_cap).role \
        == roles.ADMIN
    assert task_store.get_run("run-old")["role_cap"] == ""
    with get_conn() as conn:
        cols = {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'meetings'").fetchall()}
    assert "role_cap" in cols


def test_a_wake_keeps_its_cap_through_the_wait_and_an_honest_one_its_persons_role(agents, monkeypatch):
    """After the slot's wait the role is read again: a capped wake never
    passes its cap, and an honest one takes its person's role now (an admin
    with no row on the agent, handed viewer at the fire, runs as admin)."""
    from services.scheduler import wake_session

    def after(handed, **kw):
        return asyncio.run(wake_session._role_after_wait(AGENT, ADMIN, handed, "local", "s-w",
                                                         pinned=True, **kw))
    assert after(roles.MANAGER, cap=roles.MANAGER) == roles.MANAGER
    assert after(roles.VIEWER) == roles.ADMIN


def test_a_session_a_capped_wake_starts_is_built_at_the_cap_and_marked(agents):
    """Its own work keeps the cap too: the context and the token carry it,
    for a session of a person and one of no person alike."""
    from auth.session_token import create_session_token, validate_session_token
    from core.config.task_config_builder import build_delivery_security_context
    ctx = asyncio.run(build_delivery_security_context(
        AGENT, user_sub=ADMIN, role=roles.MANAGER, target="local", role_cap=roles.MANAGER))
    assert ctx.role == roles.MANAGER and ctx.role_cap == roles.MANAGER
    nobody = validate_session_token(create_session_token("s-own", AGENT, "", cap=roles.MANAGER))
    assert nobody["cap"] == roles.MANAGER


def test_a_capped_wake_takes_no_socket_and_joins_no_running_turn(agents, monkeypatch):
    """Even where it may ride, a capped wake goes only where its cap is
    stored with it: never a socket's turn or a running turn's queue, and
    the session it starts carries the cap."""
    from core.session import chat_rebuild, session_delivery
    task_store.create_chat("c-capped", ADMIN, AGENT, "auto", title="own")
    seen: dict = {}

    async def _ride(*a, **k):
        return chat_rebuild.RIDE

    async def _deliver(chat_id, text, **kw):
        seen.update(kw)
        return session_delivery.DeliveryOutcome("persistent", chat_id=chat_id)
    monkeypatch.setattr(chat_rebuild, "_wake_place", _ride)
    monkeypatch.setattr(session_delivery, "deliver_prompt", _deliver)
    asyncio.run(chat_rebuild.rebuild_and_resume(
        "c-capped", "the call's check back", source="continuation", person=ADMIN,
        role=roles.MANAGER, mode="auto", kind="", build=chat_rebuild.AS_WAKE, agent=AGENT,
        cap=roles.MANAGER))
    assert seen["allow_ws"] is False and seen["allow_live_turn"] is False
    assert seen["oneshot_fn"].keywords["cap"] == roles.MANAGER
    seen.clear()
    asyncio.run(chat_rebuild.rebuild_and_resume(
        "c-capped", "a result", source="continuation", person=ADMIN, role=roles.ADMIN,
        mode="auto", kind="", build=chat_rebuild.AS_WAKE, agent=AGENT))
    assert seen["allow_ws"] is True and seen["oneshot_fn"].keywords["cap"] == ""


def test_a_cut_turn_of_a_capped_session_goes_on_at_its_cap(agents, monkeypatch):
    from auth.path_policy import SecurityContext
    from core.session import session_state
    from services.scheduler import continue_pass
    from storage.chat import cut_records
    task_store.create_chat("c-cut", ADMIN, AGENT, "auto", title="own")
    monkeypatch.setattr(cut_records, "person_wrote_since", lambda *a: False)
    monkeypatch.setattr(cut_records, "continued_in_a_row", lambda *a: 0)
    monkeypatch.setattr(cut_records, "continued_since", lambda *a: 0)
    record = {"chat_id": "c-cut", "kind": "dashboard", "person": ADMIN, "session_id": "s-cut",
              "cut_at": datetime.now(timezone.utc).isoformat(), "cause": ""}
    session_state.set_session_security("s-cut", SecurityContext(
        role=roles.MANAGER, role_cap=roles.MANAGER, username="admin", agent=AGENT,
        is_admin_agent=False))
    try:
        verdict = continue_pass.judge(record)
    finally:
        session_state._session_security.pop("s-cut", None)
    assert verdict.action == continue_pass.CONTINUE
    assert verdict.role == roles.MANAGER and verdict.cap == roles.MANAGER
    assert continue_pass.judge({**record, "session_id": "s-gone"}).role == roles.ADMIN


def test_a_cut_turn_whose_context_is_gone_goes_on_at_most_at_its_recorded_cap(agents, monkeypatch):
    """The cap is the cut record's fourth fact, read with the other three
    while the session is held, so a close that forgets the context forgets
    none of it. A record of before the fact has none."""
    from auth.path_policy import SecurityContext
    from core.session import session_state
    from services.scheduler import continue_pass
    from storage.chat import cut_records
    task_store.create_chat("c-cut-gone", ADMIN, AGENT, "auto", title="own")
    monkeypatch.setattr(cut_records, "person_wrote_since", lambda *a: False)
    monkeypatch.setattr(cut_records, "continued_in_a_row", lambda *a: 0)
    monkeypatch.setattr(cut_records, "continued_since", lambda *a: 0)
    written: list[dict] = []
    monkeypatch.setattr(cut_records, "add", lambda chat_id, **kw: written.append(kw) or {"id": 1})
    monkeypatch.setattr(continue_pass, "kick", lambda: None)
    session_state.set_session_security("s-held", SecurityContext(
        role=roles.MANAGER, role_cap=roles.MANAGER, username="admin", agent=AGENT,
        is_admin_agent=False))
    try:
        facts = session_state.session_facts("s-held")
    finally:
        session_state._session_security.pop("s-held", None)
    assert facts.cap == roles.MANAGER
    assert asyncio.run(continue_pass.session_gone("c-cut-gone", "s-held", "m-1", facts=facts))
    assert written[-1]["cap"] == roles.MANAGER
    record = {"chat_id": "c-cut-gone", "kind": "dashboard", "person": ADMIN, "session_id": "s-held",
              "cut_at": datetime.now(timezone.utc).isoformat(), "cause": "", "cap": written[-1]["cap"]}
    verdict = continue_pass.judge(record)
    assert verdict.action == continue_pass.CONTINUE
    assert verdict.role == roles.MANAGER and verdict.cap == roles.MANAGER
    assert continue_pass.judge({**record, "cap": ""}).role == roles.ADMIN


def test_a_capped_follow_up_never_steers_into_a_round_above_its_cap(agents, monkeypatch):
    """The round of the same person for the same caller chat takes the
    follow-up only when its own stored role is at or below the follow-up's
    cap: past that check the steer goes on (``prompt_row_meta`` is its next
    step)."""
    from core.events import stream_pump
    from services.scheduler import lane_steer, lanes
    task_store.create_chat("task-run-cap", ADMIN, AGENT, "auto", origin="delegated", title="lane")
    task_store.create_dynamic_task("dyn-cap", AGENT, "lane", "work", "cli", "delegate", None, None,
                                   None, 3600, ADMIN, on_complete_chat_id="c-parent")
    rounds = {"run": {"task_id": "dyn-cap", "role_cap": ""}}
    monkeypatch.setattr(lane_steer, "running_delegate_run", lambda cid: rounds["run"])

    class _Reached(Exception):
        pass

    def _next_step(*a, **k):
        raise _Reached()
    monkeypatch.setattr(lanes, "prompt_row_meta", _next_step)
    stream_pump._active_pumps["task-run-cap"] = SimpleNamespace(is_done=False, source_type="task")

    def steer(cap):
        return asyncio.run(lane_steer.try_steer_continue(
            task_store.get_chat("task-run-cap"), "also this", parent_chat_id="c-parent",
            source_agent=AGENT, created_by=ADMIN, cap=cap))
    try:
        assert steer(roles.MANAGER) is None
        rounds["run"] = {"task_id": "dyn-cap", "role_cap": roles.ADMIN}
        assert steer(roles.MANAGER) is None
        rounds["run"] = {"task_id": "dyn-cap", "role_cap": roles.MANAGER}
        with pytest.raises(_Reached):
            steer(roles.MANAGER)
        rounds["run"] = {"task_id": "dyn-cap", "role_cap": ""}
        with pytest.raises(_Reached):
            steer("")
    finally:
        stream_pump._active_pumps.pop("task-run-cap", None)


def _built(sid: str, role: str) -> None:
    from auth.path_policy import SecurityContext
    from core.session import session_state
    session_state.set_session_security(sid, SecurityContext(
        role=role, username="admin", agent=AGENT, is_admin_agent=False))


def test_a_capped_round_never_rides_a_session_built_above_its_role(agents, monkeypatch):
    """A follow-up's round keeps its stored role. A lane whose live session
    an admin's own turn built is closed and started again for it, as for a
    payer change, and never ridden warm. A session built within the role
    may be ridden, and a round that keeps no role rides as it always did."""
    from core.session import session_manager, session_state
    from services.scheduler import lanes
    capped = scheduler.TaskDefinition(id="t-round", name="r", agent=AGENT, prompt="p",
                                      created_by=ADMIN, role_cap=roles.MANAGER)
    honest = capped.model_copy(update={"role_cap": ""})
    monkeypatch.setattr(lanes, "serves_another_payer", lambda sid, task: False)

    async def _alive(sid):
        return False
    info = SimpleNamespace(alive=True, cli_dead=False, turn_active=False, machine_id="m-1",
                           compute=False)
    remote = SimpleNamespace(_sessions={"s-by-admin": info, "s-by-manager": info},
                             is_session_process_dead=_alive)
    monkeypatch.setattr(session_manager, "_remote_layer", remote)
    _built("s-by-admin", roles.ADMIN)
    _built("s-by-manager", roles.MANAGER)
    for sid in remote._sessions:
        session_state._sessions[sid] = {"is_task": True}

    def reason(task, sid):
        return asyncio.run(lanes.close_reason(task, sid, "c-lane-round"))

    def rides(sid, cap):
        return asyncio.run(lanes._try_reuse_warm_session(
            remote, SimpleNamespace(execution_target="m-1"), sid, "run-round", cap=cap))
    try:
        assert reason(capped, "s-by-admin") == lanes.CLOSE_ROLE
        assert reason(capped, "s-by-manager") == "" and reason(honest, "s-by-admin") == ""
        assert not rides("s-by-admin", roles.MANAGER)
        assert rides("s-by-manager", roles.MANAGER) and rides("s-by-admin", "")
    finally:
        for sid in remote._sessions:
            session_state._session_security.pop(sid, None)
            session_state._sessions.pop(sid, None)


def test_a_capped_round_drives_no_terminal_built_above_its_role(agents):
    """A borrowed terminal runs at the role it was built with: a round that
    keeps a lower role never types into it. A prompt a round queues keeps
    the round's role, so a hand-back joins no turn above it."""
    from core.session import session_state
    from services.scheduler import interactive
    capped = scheduler.TaskDefinition(id="t-term", name="r", agent=AGENT, prompt="p",
                                      created_by=ADMIN, role_cap=roles.MANAGER)
    queued: list[dict] = []

    class _Terminal:
        chat_id, alive, had_viewer = "c-term", True, False

        def __init__(self, sid, driver=ADMIN):
            self.session_id, self.driver = sid, driver

        def may_drive(self, sub):
            return sub == self.driver

        def limit_ending(self):
            return None

        def queue_prompt(self, text, source, **context):
            queued.append(context)
            context["on_injected"]()
            return context

        def add_turn_end_waiter(self, cb):
            cb("done")

        def remove_turn_end_waiter(self, cb):
            pass
    _built("s-term-admin", roles.ADMIN)
    _built("s-term-manager", roles.MANAGER)
    try:
        assert interactive.terminal_refusal(_Terminal("s-term-admin"), capped) == \
            interactive.TERMINAL_ABOVE_ROLE
        assert interactive.terminal_refusal(_Terminal("s-term-manager"), capped) == ""
        assert interactive.terminal_refusal(
            _Terminal("s-term-admin"), capped.model_copy(update={"role_cap": ""})) == ""
        assert interactive.terminal_refusal(_Terminal("s-term-manager", "user-other"), capped) == \
            interactive.TERMINAL_OF_ANOTHER
        asyncio.run(interactive._run_borrowed_terminal_turn(
            _Terminal("s-term-manager"), "and this", cap=roles.MANAGER))
        assert queued[-1]["cap"] == roles.MANAGER
    finally:
        for sid in ("s-term-admin", "s-term-manager"):
            session_state._session_security.pop(sid, None)


@pytest.mark.parametrize("route", ["put_check", "delete_check", "put_user_check",
                                   "delete_user_check", "patch_settings", "attach",
                                   "run_now", "detach"])
def test_a_capped_session_sets_up_no_check(agents, route):
    """A check's script runs later in its person's other sessions: a session
    built below its person's role changes none, and runs or detaches none
    (a run by hand of a handler check wakes an app's handler). Every refused
    route answers with the one sentence that says what was refused."""
    from fastapi import HTTPException

    from api.checks import checks
    call = _the_tied_call()
    args = {"put_check": (AGENT, "c", checks.CheckBody(doc={})),
            "delete_check": (AGENT, "c"), "put_user_check": (AGENT, "c", checks.CheckBody(doc={})),
            "delete_user_check": (AGENT, "c"),
            "patch_settings": (AGENT, checks.SettingsBody()),
            "attach": (checks.AttachBody(ref="c"),), "run_now": (checks.AttachBody(ref="c"),),
            "detach": (checks.AttachBody(ref="c"),)}[route]
    with pytest.raises(HTTPException) as e:
        asyncio.run(getattr(checks, route)(*args, user=call))
    assert e.value.status_code == 403
    assert e.value.detail == ("Checks cannot be set up, run or detached from this session. "
                              "Use the dashboard.")


# --------------------------------------------------------------------------
# A capped wake never rides a session built above it
# --------------------------------------------------------------------------

def _live_session(monkeypatch, sid: str, built: str) -> None:
    from auth.path_policy import SecurityContext
    from core.session import session_manager, session_state
    session_state.set_session_security(sid, SecurityContext(
        role=built, username="admin", agent=AGENT, is_admin_agent=False))
    monkeypatch.setattr(session_manager, "live_session",
                        lambda s: SimpleNamespace(layer=None) if s == sid else None)


@pytest.mark.parametrize("built,place", [("admin", "recycle"), ("manager", "ride"),
                                         ("editor", "ride")])
def test_a_capped_wake_rides_only_a_session_built_at_or_below_it(agents, monkeypatch, built, place):
    """A person's own chat (not shared): the admin's session after the call is
    built at admin. The call's check back keeps manager: it never rides it."""
    from core.session import chat_rebuild, interactive_session
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid: None)
    sid = f"s-built-{built}"
    _live_session(monkeypatch, sid, built)
    chat = {"id": "c-own", "agent": AGENT, "user_sub": ADMIN, "session_id": sid}
    got = asyncio.run(chat_rebuild._wake_place(chat, ADMIN, spawns=True, cap=roles.MANAGER))
    assert got == {"recycle": chat_rebuild.RECYCLE, "ride": chat_rebuild.RIDE}[place]
    # Without a cap, a person's own chat rides as it always did.
    assert asyncio.run(chat_rebuild._wake_place(chat, ADMIN, spawns=True)) == chat_rebuild.RIDE


def test_a_stored_capped_record_is_carried_only_by_a_session_within_it(agents):
    from auth.path_policy import SecurityContext
    from core.session import chat_rebuild, session_state
    capped = {"prompt": "the call's check back", "person": ADMIN, "role": "manager", "by": "",
              "cap": roles.MANAGER}
    honest = {"prompt": "a result", "person": ADMIN, "role": "admin", "by": ""}
    session_state.set_session_security("s-adm", SecurityContext(
        role=roles.ADMIN, username="admin", agent=AGENT, is_admin_agent=False))
    session_state.set_session_security("s-mgr", SecurityContext(
        role=roles.MANAGER, username="admin", agent=AGENT, is_admin_agent=False))
    try:
        above, within = chat_rebuild.cap_taker("s-adm"), chat_rebuild.cap_taker("s-mgr")
        assert not above(capped) and above(honest)
        assert within(capped) and within(honest)
        # No registered role carries no capped record.
        assert not chat_rebuild.cap_taker("s-none")(capped)
        shared = chat_rebuild.takes_wake(ADMIN, AGENT, built=roles.ADMIN)
        assert not shared(capped) and shared(honest)
    finally:
        session_state._session_security.pop("s-adm", None)
        session_state._session_security.pop("s-mgr", None)


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/tasks/scheduled"), ("POST", "/v1/tasks/one-time"), ("POST", "/v1/continuations"),
    ("POST", "/v1/triggers"), ("POST", "/v1/meetings"), ("POST", "/v1/delegation/spawn"),
    ("PATCH", "/v1/tasks/dyn-1"), ("POST", "/v1/tasks/dyn-1/run"), ("POST", "/v1/triggers/t-1/fire"),
])
def test_a_press_below_its_identity_reaches_no_route_that_sets_up_work(method, path):
    """An app button's press below its identity is held to its tool's file
    routes: it sets up no task, check back, trigger, meeting or worker."""
    from auth.external_endpoints import is_press_endpoint_allowed
    assert not is_press_endpoint_allowed(method, path)


# --------------------------------------------------------------------------
# Existing work started on such a session's word, and the changes that stay
# --------------------------------------------------------------------------

@pytest.fixture
def routes(agents, monkeypatch):
    """The task, trigger and meeting routes as the tied call. A run's start
    is recorded at the runner, after the one door every start passes."""
    from api.events import triggers as triggers_api
    from api.meetings import meetings as meetings_api
    from api.tasks import tasks as tasks_api
    from services.scheduler import runner
    monkeypatch.setattr(scheduler, "_register_task", lambda task: None)
    started: list = []

    async def _execute(task, **kw):
        started.append(task)
        return f"run-{len(started)}"
    monkeypatch.setattr(runner, "_execute_task", _execute)
    app = FastAPI()
    for module in (tasks_api, triggers_api, meetings_api):
        app.include_router(module.router)
    who = {"u": _the_tied_call()}

    async def _current_user():
        return who["u"]
    app.dependency_overrides[get_current_user] = _current_user
    c = TestClient(app)
    c.who, c.started = who, started
    return c


def _stored_role(task_id: str) -> str:
    return task_store.get_dynamic_task(task_id)["role_cap"]


def _honest_task(task_id: str, task_type: str = "one_time") -> str:
    task_store.create_dynamic_task(task_id, AGENT, "n", "p", "cli", task_type, None, None,
                                   None if task_type == "trigger" else 600, 3600, ADMIN,
                                   scope="user")
    return task_id


def test_a_run_now_on_a_capped_sessions_word_runs_at_its_role_for_that_run_alone(routes):
    task_id = _honest_task("dyn-now")
    r = routes.post(f"/v1/tasks/{task_id}/run")
    assert r.status_code == 200, r.text
    assert routes.started[-1].role_cap == roles.MANAGER
    assert _stored_role(task_id) == ""
    routes.who["u"] = _admin()
    assert routes.post(f"/v1/tasks/{task_id}/run").status_code == 200
    assert routes.started[-1].role_cap == ""


def _pending_run(run_id: str, task_id: str, role_cap: str) -> dict:
    task_store.create_run(run_id, task_id, AGENT, "manual", None, "p", "one_time", "user",
                          ADMIN, None, role_cap)
    return task_store.get_run(run_id)


def test_a_run_started_again_keeps_the_role_it_was_started_at(agents, monkeypatch):
    """A start on a capped session's word kept its role on the run's row
    alone. The start after a planned stop keeps it, and so does a run the
    continue pass opens again. A run that keeps none runs at its task's."""
    from core.session import session_state
    from services.scheduler import run_recovery, runner, shared
    started: list = []
    monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
    monkeypatch.setattr(runner, "_launch_run",
                        lambda run_id, sid, task, *a, **kw: started.append((sid, task)))
    _honest_task("dyn-again")
    _pending_run("run-again", "dyn-again", roles.MANAGER)
    task = scheduler._row_to_task(task_store.get_dynamic_task("dyn-again"))
    try:
        assert asyncio.run(run_recovery.start_pending_runs()) == 1
        assert started[-1][1].role_cap == roles.MANAGER
        shared._active_task_ids.pop("dyn-again", None)
        assert runner.reopen(task_store.get_run("run-again"), task, "go on", fresh=True)
        assert started[-1][1].role_cap == roles.MANAGER
        shared._active_task_ids.pop("dyn-again", None)
        assert runner.reopen({"id": "run-plain", "role_cap": ""}, task, "go on", fresh=True)
        assert started[-1][1].role_cap == ""
    finally:
        shared._active_task_ids.pop("dyn-again", None)
        for sid, _task in started:
            session_state._sessions.pop(sid, None)


def test_a_recovered_runs_result_wakes_at_most_at_the_role_it_was_started_at(agents, monkeypatch):
    from services.scheduler import run_recovery
    delivered: list = []

    async def _deliver(task, *a, **kw):
        delivered.append(task)
    monkeypatch.setattr(scheduler, "_deliver_task_result", _deliver)
    _honest_task("dyn-told")
    asyncio.run(run_recovery._report(_pending_run("run-told", "dyn-told", roles.MANAGER),
                                     "failed", "", None))
    assert delivered[-1].role_cap == roles.MANAGER


def test_a_resume_on_a_capped_sessions_word_lowers_the_row_before_it_is_armed(routes, monkeypatch):
    task_id = _honest_task("dyn-resume")
    seen: list[str] = []

    async def _resume(tid):
        seen.append(_stored_role(tid))
    monkeypatch.setattr(scheduler, "resume_dynamic_task", _resume)
    r = routes.post(f"/v1/tasks/{task_id}/resume")
    assert r.status_code == 200, r.text
    assert seen == [roles.MANAGER] and _stored_role(task_id) == roles.MANAGER


def test_an_edit_lowers_the_row_before_its_change_lands(routes, monkeypatch):
    task_id = _honest_task("dyn-edit-first")
    seen: list[str] = []
    real = scheduler.update_dynamic_task

    async def _update(tid, fields):
        seen.append(_stored_role(tid))
        return await real(tid, fields)
    monkeypatch.setattr(scheduler, "update_dynamic_task", _update)
    r = routes.patch(f"/v1/tasks/{task_id}", json={"prompt": "something else"})
    assert r.status_code == 200, r.text
    assert seen == [roles.MANAGER]


def test_an_on_complete_change_by_a_capped_session_lowers_the_row(routes):
    task_id = _honest_task("dyn-on-complete")
    r = routes.patch(f"/v1/tasks/{task_id}/on-complete", json={"on_complete_agent": AGENT})
    assert r.status_code == 200, r.text
    assert _stored_role(task_id) == roles.MANAGER


def _trigger(task_id: str | None = None, **kw) -> dict:
    from storage.automation import trigger_store
    slug = kw.pop("slug", f"t-{task_id or 'app'}")
    return trigger_store.create_trigger(slug=slug, name=slug, scope="user", agent=AGENT,
                                        created_by=ADMIN, task_id=task_id, **kw)


def test_a_trigger_made_on_a_task_lowers_the_task_before_the_trigger_lands(routes, monkeypatch):
    from services.scheduler import trigger_manager
    task_id = _honest_task("dyn-trig-new", "trigger")
    seen: list[str] = []
    real = trigger_manager.register_trigger

    def _register(**kw):
        seen.append(_stored_role(task_id))
        return real(**kw)
    monkeypatch.setattr(trigger_manager, "register_trigger", _register)
    r = routes.post("/v1/triggers", json={"name": "Hook", "scope": "user", "agent": AGENT,
                                          "task_id": task_id})
    assert r.status_code == 200, r.text
    assert seen == [roles.MANAGER] and _stored_role(task_id) == roles.MANAGER


def test_a_trigger_changed_or_resumed_lowers_its_task_and_none_it_may_not_link(routes, monkeypatch):
    from services.scheduler import trigger_manager
    task_id = _honest_task("dyn-trig-edit", "trigger")
    row = _trigger(task_id)
    seen: list[str] = []
    real = trigger_manager.update_trigger

    def _update(tid, fields, **kw):
        seen.append(_stored_role(task_id))
        return real(tid, fields, **kw)
    monkeypatch.setattr(trigger_manager, "update_trigger", _update)
    r = routes.patch(f"/v1/triggers/{row['id']}", json={"name": "Renamed"})
    assert r.status_code == 200, r.text
    assert seen == [roles.MANAGER]
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET role_cap='' WHERE id=%s", (task_id,))
        conn.commit()
    assert routes.post(f"/v1/triggers/{row['id']}/resume").status_code == 200
    assert _stored_role(task_id) == roles.MANAGER
    # A task the trigger may not link (another scope) is never lowered.
    other = "dyn-agent-scope"
    task_store.create_dynamic_task(other, AGENT, "n", "p", "cli", "trigger", None, None, None,
                                   3600, ADMIN, scope="agent")
    r = routes.patch(f"/v1/triggers/{row['id']}", json={"task_id": other})
    assert r.status_code == 400 and _stored_role(other) == ""


def test_a_test_fire_runs_the_task_at_the_sessions_role_and_leaves_the_row(routes):
    task_id = _honest_task("dyn-trig-fire", "trigger")
    row = _trigger(task_id)
    r = routes.post(f"/v1/triggers/{row['id']}/fire", json={"x": 1})
    assert r.status_code == 200, r.text
    assert routes.started[-1].id == task_id and routes.started[-1].role_cap == roles.MANAGER
    assert _stored_role(task_id) == ""
    routes.who["u"] = _admin()
    assert routes.post(f"/v1/triggers/{row['id']}/fire", json={"x": 2}).status_code == 200
    assert routes.started[-1].role_cap == ""


def test_a_trigger_aimed_at_an_apps_handler_is_refused_with_where_to_do_it(routes):
    from api.events.triggers import APP_TRIGGER_REFUSAL
    r = routes.post("/v1/triggers", json={"name": "App", "scope": "user", "agent": AGENT,
                                          "app_slug": "board", "handler": "on_hook"})
    assert r.status_code == 403 and r.json()["detail"] == APP_TRIGGER_REFUSAL
    row = _trigger(app_id="app-1", handler="on_hook")
    for method, path, body in (("PATCH", f"/v1/triggers/{row['id']}", {"name": "x"}),
                               ("POST", f"/v1/triggers/{row['id']}/fire", {}),
                               ("POST", f"/v1/triggers/{row['id']}/resume", None)):
        r = routes.request(method, path, json=body)
        assert r.status_code == 403 and r.json()["detail"] == APP_TRIGGER_REFUSAL, (path, r.text)
    plain = _trigger(slug="plain")
    r = routes.patch(f"/v1/triggers/{plain['id']}", json={"app_slug": "board", "handler": "h"})
    assert r.status_code == 403 and r.json()["detail"] == APP_TRIGGER_REFUSAL
    assert "dashboard" in APP_TRIGGER_REFUSAL


def _meeting(meeting_id: str, role_cap: str = "") -> None:
    import json
    task_store.create_meeting(meeting_id, "topic", json.dumps([AGENT, OTHER]), AGENT, "round_robin",
                              5, "", "", "", "user", ADMIN, role_cap)


def test_a_meeting_a_capped_session_convenes_stores_its_lowest_role(routes):
    r = routes.post("/v1/meetings", json={"topic": "plan", "agents": [AGENT, OTHER], "scope": "user"})
    assert r.status_code == 200, r.text
    assert task_store.get_meeting(r.json()["meeting_id"])["role_cap"] == roles.VIEWER


def test_a_pending_meeting_started_on_a_capped_sessions_word_runs_at_its_role(routes, monkeypatch):
    from services.meetings import meeting_orchestrator

    async def _start(meeting_id):
        return None
    monkeypatch.setattr(meeting_orchestrator, "start_meeting", _start)
    _meeting("mtg-capped")
    assert routes.post("/v1/meetings/mtg-capped/start").status_code == 200
    assert task_store.get_meeting("mtg-capped")["role_cap"] == roles.VIEWER
    routes.who["u"] = _admin()
    _meeting("mtg-honest")
    assert routes.post("/v1/meetings/mtg-honest/start").status_code == 200
    assert task_store.get_meeting("mtg-honest")["role_cap"] == ""


# --------------------------------------------------------------------------
# Each hop that carries the stored role
# --------------------------------------------------------------------------

def test_a_session_of_no_person_passes_its_mark_to_its_work(agents):
    """The agent's own capped run: its work keeps the mark it carries."""
    from auth.providers import SESSION_SUB_PREFIX
    nobody = UserContext(sub=f"{SESSION_SUB_PREFIX}s-own", email="", name="", role="member",
                         is_api_key=True, session_id="s-own", agent=AGENT, role_cap=roles.MANAGER)
    assert nobody.is_no_user_session
    assert work_cap(nobody, AGENT) == roles.MANAGER


def test_a_token_without_the_claim_is_marked_from_its_sessions_context(agents):
    """A token minted before the claim existed: its session's context says it."""
    from auth.path_policy import SecurityContext
    from core.session import session_state
    session_state.set_session_security("s-old-token", SecurityContext(
        role=roles.MANAGER, role_cap=roles.MANAGER, username="admin", agent=AGENT,
        is_admin_agent=False))
    try:
        person = _admin(session_id="s-old-token", agent=AGENT, is_api_key=True)
        marked = session_principal(person, {"sid": "s-old-token", "agent": AGENT,
                                            "role": roles.MANAGER})
    finally:
        session_state._session_security.pop("s-old-token", None)
    assert marked.role_cap == roles.MANAGER and work_cap(marked, AGENT) == roles.MANAGER


def test_a_capped_sessions_environment_names_the_platform_role_member(agents):
    from auth.path_policy import SecurityContext
    from core.sandbox import env_builder
    from core.session import session_state
    session_state.set_session_security("s-env", SecurityContext(
        role=roles.MANAGER, role_cap=roles.MANAGER, username="admin", agent=AGENT,
        is_admin_agent=False))
    try:
        env = env_builder.build_session_env("s-env", AGENT, username="admin", user_sub=ADMIN)
    finally:
        session_state._session_security.pop("s-env", None)
    assert env["OTO_PLATFORM_ROLE"] == "member"
    honest = env_builder.build_session_env("s-env-2", AGENT, username="admin", user_sub=ADMIN)
    assert honest["OTO_PLATFORM_ROLE"] == "admin"


def test_a_capped_task_builds_as_a_platform_member(agents):
    from core.config.task_config_builder import _task_session_reads
    task = scheduler.TaskDefinition(id="t-pr", name="n", agent=AGENT, prompt="p", scope="user",
                                    created_by=ADMIN, role_cap=roles.MANAGER)
    assert _task_session_reads(AGENT, task).platform_role == roles.MEMBER
    honest = task.model_copy(update={"role_cap": ""})
    assert _task_session_reads(AGENT, honest).platform_role == "admin"


def test_a_session_a_capped_builder_starts_is_a_platform_member(agents):
    from core.config.config_builder import _session_identity
    admin = task_store.get_user(ADMIN)
    capped = _session_identity(AGENT, admin, ADMIN, roles.MANAGER, None, "claude-code-cli",
                               roles.MANAGER)
    assert capped.platform_role == roles.MEMBER
    honest = _session_identity(AGENT, admin, ADMIN, roles.ADMIN, None, "claude-code-cli")
    assert honest.platform_role == "admin"


def test_a_task_chats_rewarm_keeps_its_runs_role(agents):
    from core.config.task_config_builder import rewarm_task_identity
    task_store.create_dynamic_task("dyn-rw", AGENT, "n", "p", "cli", "one_time", None, None,
                                   600, 3600, ADMIN, scope="user", role_cap=roles.MANAGER)
    task_store.create_run("run-rw", "dyn-rw", AGENT, "manual", None, "p", "one_time", "user",
                          ADMIN, None, roles.MANAGER)
    assert rewarm_task_identity("task-run-rw", AGENT).role == roles.MANAGER
    task_store.create_run("run-rw2", "dyn-rw", AGENT, "manual", None, "p", "one_time", "user",
                          ADMIN, None, "")
    assert rewarm_task_identity("task-run-rw2", AGENT).role == roles.ADMIN


def test_a_change_of_owner_keeps_the_stored_role(agents):
    task_store.upsert_user("user-gone", "gone@test.com", "Gone", "member")
    task_store.create_dynamic_task("dyn-moved", AGENT, "n", "p", "cli", "scheduled", "0 9 * * *",
                                   None, None, 3600, "user-gone", scope="agent",
                                   role_cap=roles.EDITOR)
    moved = task_store.transfer_agent_scope_automations(AGENT, "user-gone", ADMIN, ["scheduled"])
    assert [t["id"] for t in moved["tasks"]] == ["dyn-moved"]
    row = task_store.get_dynamic_task("dyn-moved")
    assert row["created_by"] == ADMIN and row["role_cap"] == roles.EDITOR


def test_a_stored_wake_never_keeps_a_role_above_the_one_handed_in(agents):
    from core.events import stream_pump
    task_store.create_chat("c-store", ADMIN, AGENT, "auto", title="own")
    assert stream_pump.store_chat_wake("c-store", "a wake", ADMIN, role=roles.EDITOR)
    (rec,) = task_store.claim_pending_wake_records("c-store")
    assert rec["role"] == roles.EDITOR


def test_a_terminal_takes_a_stored_wake_with_its_cap_and_stores_it_again_with_it(agents, monkeypatch):
    from core.config import spender
    from core.session import chat_rebuild
    from services.scheduler import delivery
    task_store.create_chat("c-hand", ADMIN, AGENT, "auto", title="own")
    task_store.append_pending_delegate_wake("c-hand", "the call's result", person=ADMIN,
                                            role=roles.MANAGER, cap=roles.MANAGER)
    monkeypatch.setattr(spender, "serves_lane", lambda *a, **k: True)
    monkeypatch.setattr(chat_rebuild, "wake_taker", lambda *a, **k: None)
    queued: list[dict] = []

    class _Terminal:
        chat_id, session_id, payer = "c-hand", "s-term", ""

        def __init__(self, takes):
            self.takes = takes

        def queue_prompt(self, text, source, **context):
            queued.append(context)
            return context if self.takes else None
    assert asyncio.run(delivery.hand_stored_wakes_to(_Terminal(True))) == 1
    assert queued[-1]["cap"] == roles.MANAGER and queued[-1]["record"]["cap"] == roles.MANAGER
    task_store.append_pending_delegate_wake("c-hand", "again", person=ADMIN, role=roles.MANAGER,
                                            cap=roles.MANAGER)
    assert asyncio.run(delivery.hand_stored_wakes_to(_Terminal(False))) == 0
    (rec,) = task_store.claim_pending_wake_records("c-hand")
    assert rec["cap"] == roles.MANAGER


def _captured_delivery(monkeypatch) -> list[dict]:
    from core.session import session_delivery
    calls: list[dict] = []

    async def _deliver(chat_id, text, **kw):
        calls.append(kw)
        return session_delivery.DeliveryOutcome("pump", chat_id=chat_id)
    monkeypatch.setattr(session_delivery, "deliver_prompt", _deliver)
    return calls


def test_a_workers_result_wakes_its_caller_at_most_at_the_workers_role(agents, monkeypatch):
    task_store.create_chat("c-caller", ADMIN, AGENT, "auto", title="own")
    calls = _captured_delivery(monkeypatch)
    task = scheduler.TaskDefinition(id="t-worker", name="w", agent=AGENT, prompt="p", scope="user",
                                    created_by=ADMIN, role_cap=roles.EDITOR)
    asyncio.run(owed_deliver("s-caller", AGENT, "RESULT", task, chat_id="c-caller",
                                     output_text="OUT"))
    assert calls and calls[-1]["role"] == roles.EDITOR


def test_a_check_back_wakes_at_most_at_its_stored_role(agents, monkeypatch):
    from services.scheduler import firing
    task_store.create_chat("c-wake", ADMIN, AGENT, "auto", title="own")
    calls = _captured_delivery(monkeypatch)
    task = scheduler.TaskDefinition(id="t-wake", name="w", agent=AGENT, prompt="look again",
                                    scope="user", created_by=ADMIN, role_cap=roles.EDITOR,
                                    task_type="continuation", target_chat_id="c-wake",
                                    delay_seconds=60)
    asyncio.run(scheduler.add_dynamic_task(task))
    asyncio.run(firing._fire_continuation(task))
    assert calls and calls[-1]["role"] == roles.EDITOR


def test_a_stored_wake_redelivered_runs_at_most_at_its_cap(agents, monkeypatch):
    from services.scheduler import delivery
    task_store.create_chat("c-sweep", ADMIN, AGENT, "auto", title="own")
    calls = _captured_delivery(monkeypatch)
    asyncio.run(delivery._redeliver_group(task_store.get_chat("c-sweep"), [{"prompt": "a wake"}], person=ADMIN,
                                          role=roles.MANAGER, by="", cap=roles.EDITOR))
    assert calls and calls[-1]["role"] == roles.EDITOR


def test_a_terminals_hand_back_keeps_a_capped_item_off_a_running_turn(monkeypatch):
    """A hand-back offers an item to the chat's pump only when it keeps no
    cap: a turn there may run above it."""
    import functools

    from core.events import stream_pump
    from core.session import chat_rebuild, interactive_session
    from core.session.session_delivery import DeliveryOutcome
    seen: list[bool] = []

    async def _deliver(chat_id, text, **kw):
        seen.append(kw["allow_live_turn"])
        return DeliveryOutcome("pump", chat_id=chat_id)
    monkeypatch.setattr("core.session.session_delivery.deliver_prompt", _deliver)
    monkeypatch.setattr(chat_rebuild, "judged_chat", lambda cid: False)
    monkeypatch.setattr(stream_pump, "replay_noted_wakes", lambda cid: None)

    async def _oneshot(*a, **k):
        return None
    items = [
        {"chat_id": "c-own", "text": "a", "record": {"prompt": "a", "cap": roles.MANAGER}},
        {"chat_id": "c-own", "text": "b", "oneshot_fn": functools.partial(_oneshot, cap=roles.MANAGER)},
        {"chat_id": "c-own", "text": "c", "cap": roles.MANAGER},
        {"chat_id": "c-own", "text": "d", "oneshot_fn": functools.partial(_oneshot, cap="")},
    ]
    sess = SimpleNamespace(session_id="s-term", chat_id="c-own")
    asyncio.run(interactive_session._redeliver_pending(sess, items))
    assert seen == [False, False, False, True]


def test_a_run_resolves_its_identity_at_its_stored_role_and_a_follow_up_its_own_slot(
        agents, monkeypatch):
    """The identity that places the run's slot and names its layer's role is
    the capped one the build uses. A follow-up drives its lane's session: its
    slot is held under its own id, a fresh run's under its new session."""
    from contextlib import asynccontextmanager

    from core import concurrency
    from core.config import task_config_builder
    from core.session import session_state
    from services.scheduler import runner, task_run
    asked: list[dict] = []
    slots: list[str] = []

    def _identity(agent, scope, created_by, **kw):
        asked.append(kw)
        return task_config_builder.TaskIdentity("admin", roles.MANAGER, "user", ADMIN)

    async def _target(task, ident):
        return "local"

    @asynccontextmanager
    async def _slot(sid, **kw):
        slots.append(sid)
        yield concurrency.Admission(True)

    async def _admitted(self):
        return None
    monkeypatch.setattr(task_config_builder, "resolve_task_identity", _identity)
    monkeypatch.setattr(runner, "_slot_target_of", _target)
    monkeypatch.setattr(concurrency, "task_slot", _slot)
    monkeypatch.setattr(task_run.TaskRun, "admitted", _admitted)
    monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
    lane = "55555555-5555-4555-8555-555555555555"
    task = scheduler.TaskDefinition(id="t-ident", name="n", agent=AGENT, prompt="p", created_by=ADMIN,
                                    role_cap=roles.MANAGER, continue_session=lane,
                                    target_chat_id="c-lane")
    asyncio.run(runner._run_task_body("run-follow", lane, task, "p", "manual", None, 1))
    fresh = task.model_copy(update={"continue_session": None, "target_chat_id": None})
    asyncio.run(runner._run_task_body("run-fresh", "s-fresh", fresh, "p", "manual", None, 1))
    assert [kw["cap"] for kw in asked] == [roles.MANAGER, roles.MANAGER]
    assert slots == ["run-follow", "s-fresh"]


def test_a_capped_runs_rewarmed_chat_is_a_platform_member(agents):
    from core.config.config_builder import _session_identity
    from core.config.task_config_builder import TaskIdentity
    admin = task_store.get_user(ADMIN)
    capped = TaskIdentity(username="admin", role=roles.MANAGER, scope="user", creds_user_sub=ADMIN,
                          role_cap=roles.MANAGER)
    assert _session_identity(AGENT, admin, ADMIN, roles.MANAGER, capped,
                             "claude-code-cli").platform_role == roles.MEMBER
    honest = capped._replace(role_cap="")
    assert _session_identity(AGENT, admin, ADMIN, roles.ADMIN, honest,
                             "claude-code-cli").platform_role == "admin"


# --------------------------------------------------------------------------
# More hops that carry the stored role
# --------------------------------------------------------------------------

def test_a_typed_turn_on_a_chat_nobody_shares_takes_a_capped_wake_only_within_its_session(
        agents, monkeypatch):
    """The admin's own session after the call was built at admin: the call's
    stored result keeps manager and stays stored for a session within it,
    while a result that keeps no role rides the admin's typed turn."""
    from tests.fixtures.ws_dashboard_harness import FakeExecutionLayer
    from ws import dashboard_bind
    from ws.dashboard import DashboardConnection
    task_store.create_chat("c-own-turn", ADMIN, AGENT, "auto", title="own")
    task_store.update_chat("c-own-turn", session_id="s-own-turn")
    task_store.append_pending_delegate_wake("c-own-turn", "the call's result", person=ADMIN,
                                            role=roles.MANAGER, cap=roles.MANAGER)
    task_store.append_pending_delegate_wake("c-own-turn", "a result", person=ADMIN, role=roles.ADMIN)
    layer = FakeExecutionLayer()
    layer.alive.add("s-own-turn")
    conn = DashboardConnection.__new__(DashboardConnection)
    conn.user_sub, conn.chat_id, conn.session_id, conn.layer = ADMIN, "c-own-turn", "s-own-turn", layer
    conn.deferred_mode = conn.deferred_model = conn.deferred_for = ""
    conn.implement_queue, conn.artifact_queue, conn.agent_name = [], [], AGENT

    async def _quiet(*a, **k):
        return None
    conn._refresh_turn_token = conn._send = conn._send_error = _quiet
    monkeypatch.setattr(dashboard_bind, "apply_owed_model", _quiet)
    taken: list[str] = []
    claim = task_store.claim_pending_wake_records

    class _Claimed(Exception):
        pass

    def _claim(chat_id, **kw):
        taken.extend(r["prompt"] for r in claim(chat_id, **kw))
        raise _Claimed()
    monkeypatch.setattr(task_store, "claim_pending_wake_records", _claim)
    _built("s-own-turn", roles.ADMIN)
    try:
        with pytest.raises(_Claimed):
            asyncio.run(conn._start_new_stream("hello", target_session_id="s-own-turn",
                                               target_chat_id="c-own-turn", target_layer=layer,
                                               typed=True))
    finally:
        from core.session import session_state
        session_state._session_security.pop("s-own-turn", None)
    assert taken == ["a result"]
    (left,) = claim("c-own-turn")
    assert left["cap"] == roles.MANAGER


def test_a_capped_run_on_its_creators_own_computer_runs_at_its_role_as_a_platform_member(
        temp_db, monkeypatch, tmp_path):
    """A chat lane on its delegator's own computer runs as that person: at
    most at its stored role there too, and a platform member, as on the
    platform."""
    from auth.session_token import validate_session_token
    from core.config import task_config_builder as tcb
    from services.scheduler import task_kinds
    from storage import remote_store
    from tests.fixtures.loop_builder_rig import AGENT as RIG_AGENT, install, run
    rig = install(monkeypatch, tmp_path)
    remote_store.create_remote_machine("m-adm", "admin-laptop", "user-admin", pairing_scope="user")
    monkeypatch.setattr(tcb, "task_target",
                        lambda task, identity, agent="": tcb.TaskTarget("m-adm", None, ""))

    def build(cap):
        task = SimpleNamespace(scope="agent", created_by="user-admin", task_type=task_kinds.DELEGATE,
                               target_chat_id="chat-adm-lane", agent=RIG_AGENT,
                               notification_mode="none", name="lane", id="dyn-adm-lane",
                               override_execution_path="claude-code-cli", role_cap=cap)
        cfg = run(tcb.build_task_agent_config(RIG_AGENT, task, f"s-adm-lane-{cap or 'none'}"))
        env = [c for c in rig.calls if c["call"] == "build_oto_env"][-1]["kwargs"]
        return env["platform_role"], validate_session_token(cfg.credential_env["PROXY_API_KEY"])["role"]
    assert build(roles.MANAGER) == (roles.MEMBER, roles.MANAGER)
    assert build("")[0] == "admin"


def test_a_capped_wakes_own_environment_names_a_platform_member(agents, monkeypatch):
    from core import placement
    from services.mcp import mcp_registry
    from services.scheduler import wake_session
    monkeypatch.setattr(mcp_registry, "get_agent_mcps", lambda *a, **k: [])
    vis = SimpleNamespace(mount_username="admin", memory_user_enabled=True, memory_agent_enabled=True,
                          effective_default_scope="user", available_scopes=("user",),
                          config_visible=False)

    def env(cap, role):
        return wake_session._wake_credential_env(
            AGENT, f"s-wake-env-{cap or 'none'}", user_sub=ADMIN, role=role, vis=vis,
            where=placement.LOCAL_PLACEMENT, mcp_config=None, flat_env={}, bash_env_keys=set(),
            mcp_format="json", cap=cap)[1]
    assert env(roles.MANAGER, roles.MANAGER)["OTO_PLATFORM_ROLE"] == roles.MEMBER
    assert env("", roles.ADMIN)["OTO_PLATFORM_ROLE"] == "admin"
