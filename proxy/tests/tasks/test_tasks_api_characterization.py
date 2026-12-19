"""Characterization of the task API's helpers (``api/tasks/tasks.py``): a
task's view for each kind, the task and run listings for each role, the
refusals of the scope, permission, run and callback checks, an edit of each
field, and the machine a task may name.

A module split moves these bodies into modules of their own and every answer
stays the same, so each answer is compared with a golden under
``golden/tasks-api/``. Driven through the routes on a small app and through
the helpers themselves, over rows the test writes (agents, people, machines,
tasks, runs, chats); nothing of the module is patched. A change of an answer
records the golden again, and the commit says why.
"""
import asyncio

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import config
from auth.providers import SESSION_SUB_PREFIX, UserContext, get_current_user
from services.scheduler import scheduler
from storage import database as task_store, remote_store
from storage.agents import agent_store
from storage.billing import subscription_store
from storage.identity import db_users
from storage.pg import get_conn
from tests.fixtures.characterization.golden_master import check_golden

AG = "fx-tasks"
PERSONAL = "fx-personal"
SHARED = "fx-shared"
OTHER = "fx-other"
SID = "11111111-2222-4333-8444-0000000000a1"
USID = "11111111-2222-4333-8444-0000000000b2"
MEMBER_ROLES = {"user-manager": "manager", "user-viewer2": "editor", "user-viewer": "viewer"}


def _person(sub: str, role: str, **kw) -> UserContext:
    agents = [AG, PERSONAL, SHARED]
    return UserContext(sub=sub, email=f"{sub}@test.com", name=sub,
                       role="creator" if role == "manager" else "member",
                       agents=agents, agent_roles={a: role for a in agents}, **kw)


def _principals() -> dict[str, UserContext]:
    return {
        "admin": UserContext(sub="user-admin", email="admin@test.com", name="Admin", role="admin"),
        "manager": _person("user-manager", "manager"),
        "editor": _person("user-viewer2", "editor"),
        "viewer": _person("user-viewer", "viewer"),
        "session": UserContext(sub=f"{SESSION_SUB_PREFIX}{SID}", email="session@internal",
                               name="Session Token", role="agent", is_api_key=True,
                               session_id=SID, agent=AG),
        "user-session": _person("user-viewer2", "editor", is_api_key=True, session_id=USID, agent=AG),
        "master-key": UserContext(sub="api-key", email="api@internal", name="API Key", role="admin",
                                  is_api_key=True),
    }


def _task(task_id: str, task_type: str, created_at: str, *, agent: str = AG, **kw) -> None:
    """A dynamic_tasks row as the scheduler stores it, its creation time fixed."""
    fields = {"schedule": None, "run_at": None, "delay_seconds": None, "timeout_seconds": 600,
              "created_by": "user-manager", "notification_mode": "auto", **kw}
    task_store.create_dynamic_task(
        task_id, agent, f"Task {task_id}", f"prompt of {task_id}", "cli", task_type,
        fields.pop("schedule"), fields.pop("run_at"), fields.pop("delay_seconds"),
        fields.pop("timeout_seconds"), fields.pop("created_by"), **fields)
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET created_at=%s WHERE id=%s", (created_at, task_id))
        conn.commit()


def _run(run_id: str, task_id: str, agent: str, scope: str | None, created_by: str | None,
         started_at: str, task_type: str, target: str = "local") -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO task_runs (id, task_id, agent, trigger_type, status, started_at, "
            "completed_at, task_type, scope, created_by, execution_target) "
            "VALUES (%s, %s, %s, 'schedule', 'completed', %s, %s, %s, %s, %s, %s)",
            (run_id, task_id, agent, started_at, started_at, task_type, scope, created_by, target))
        conn.commit()


@pytest.fixture
def world(temp_db, monkeypatch):
    """Two collaborative agents, three members of the first, two models on
    its engine, three machines, a delegation edge from the first to the
    second, the tasks of each kind and their runs."""
    agent_store.create_agent(AG, "Fixture Tasks", created_by="user-admin",
                             execution_paths=["claude-code-cli"])
    agent_store.create_agent(OTHER, "Other Agent", created_by="user-admin")
    for sub, role in MEMBER_ROLES.items():
        db_users.add_user_agent(sub, AG, role, "user-admin")
    agent_store.set_delegation_targets(AG, [OTHER])
    subscription_store.add_model("claude-code-cli", "claude-sonnet-5-5", "Sonnet 5.5", is_builtin=True)
    subscription_store.add_model("claude-code-cli", "claude-opus-5-5", "Opus 5.5", is_builtin=True)
    remote_store.create_remote_machine("m-mgr", "manager-laptop", "user-manager", pairing_scope="user")
    remote_store.create_remote_machine("m-ed", "editor-laptop", "user-viewer2", pairing_scope="user")
    remote_store.create_remote_machine("m-rack", "rack-1", "user-admin", pairing_scope="admin")
    task_store.set_platform_setting("platform_timezone", "UTC")
    monkeypatch.setitem(config._tz_cache, "tz", None)
    # An edit of a task's timing registers its job with the scheduler; the
    # suite records the rows, never a job left in the process's scheduler.
    monkeypatch.setattr(scheduler, "_register_task", lambda task: None)

    _task("t-sched", "scheduled", "2026-01-01T00:00:01+00:00", schedule="0 9 * * 1",
          scope="agent", user_tz="Europe/Athens", override_model="claude-opus-5-5",
          override_execution_path="claude-code-cli", notify_audience="editor")
    _task("t-once", "one_time", "2026-01-01T00:00:02+00:00", run_at="2025-01-15T09:00:00",
          user_tz="Europe/Athens", target_machine="m-mgr", notification_mode="manual")
    _task("t-trig", "trigger", "2026-01-01T00:00:03+00:00", scope="agent",
          created_by="user-viewer2", permission_mode="autoReview", notify_audience="viewer")
    _task("t-view-own", "scheduled", "2026-01-01T00:00:04+00:00", schedule="*/30 * * * *",
          created_by="user-viewer")
    _task("t-ed-user", "scheduled", "2026-01-01T00:00:05+00:00", interval_seconds=7200,
          created_by="user-viewer2")
    _task("t-paused", "scheduled", "2026-01-01T00:00:06+00:00", schedule="0 18 * * *",
          scope="agent", created_by="user-viewer2")
    _task("t-other", "scheduled", "2026-01-01T00:00:07+00:00", agent=OTHER,
          schedule="0 6 * * *", scope="agent", created_by="user-admin")
    _task("t-deleg", "delegate", "2026-01-01T00:00:08+00:00", delay_seconds=0,
          scope="agent", use_persistent=True, on_complete_agent=AG)
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET enabled=FALSE WHERE id='t-paused'")
        conn.execute("UPDATE dynamic_tasks SET transferred_from='user-viewer' WHERE id='t-trig'")
        conn.commit()

    _run("r-1", "t-sched", AG, "agent", "user-manager", "2026-01-05T09:00:00+00:00", "scheduled")
    _run("r-2", "t-sched", AG, "agent", "user-manager", "2026-01-12T09:00:00+00:00", "scheduled",
         target="m-rack")
    _run("r-3", "t-once", AG, "user", "user-manager", "2026-01-02T09:00:00+00:00", "one-time",
         target="m-mgr")
    _run("r-4", "t-view-own", AG, "user", "user-viewer", "2026-01-03T09:00:00+00:00", "scheduled")
    _run("r-5", "t-other", OTHER, "agent", "user-admin", "2026-01-04T09:00:00+00:00", "scheduled")
    _run("r-6", "t-deleg", AG, "agent", "user-manager", "2026-01-06T09:00:00+00:00", "delegate")
    _run("r-7", "t-ed-user", AG, "user", "user-viewer2", "2026-01-07T09:00:00+00:00", "scheduled")
    _run("r-8", "t-gone", AG, None, None, "2026-01-08T09:00:00+00:00", "scheduled")
    _run("r-9", "t-other", OTHER, "user", "user-admin", "2026-01-09T09:00:00+00:00", "scheduled")
    return _principals()


@pytest.fixture
def client(world):
    from api.tasks import tasks as tasks_api
    app = FastAPI()
    app.include_router(tasks_api.router)
    caller: dict = {}

    async def _user():
        return caller["user"]

    app.dependency_overrides[get_current_user] = _user

    def _as(name: str) -> TestClient:
        caller["user"] = world[name]
        return TestClient(app)
    return _as


def _answer(call) -> dict:
    """``ok`` (with the value when there is one), or the refusal's status and
    sentence."""
    try:
        value = call()
        if asyncio.iscoroutine(value):
            value = asyncio.run(value)
    except HTTPException as exc:
        return {"status": exc.status_code, "detail": exc.detail}
    return {"status": "ok"} if value is None else {"status": "ok", "value": value}


# --- the views and the listings -------------------------------------------------

def test_task_view_of_a_scheduled_a_one_time_and_a_trigger_task(world):
    from api.tasks.tasks import _make_model_resolver, _task_view
    from services.agents import offboarding_transfer
    resolve = _make_model_resolver()
    views = {}
    for task_id, job in (("t-sched", {"next_run_time": "2026-01-19T09:00:00+02:00"}),
                         ("t-once", None), ("t-trig", None)):
        t = scheduler._row_to_task(task_store.get_dynamic_task(task_id))
        moved = offboarding_transfer.transferred_from_names([t.transferred_from])
        views[task_id] = _task_view(t, world["manager"], resolve, job, moved_from=moved)
    check_golden("tasks-api/task-views", views)


_LISTED = ("run_count", "can_run", "can_delete", "can_pause", "can_resume", "will_not_fire",
           "engine_notice", "effective_model_source")


def _tasks_of(client: TestClient, query: str = "") -> dict:
    r = client.get(f"/v1/tasks{query}")
    if r.status_code != 200:
        return {"status": r.status_code, "detail": r.json().get("detail")}
    return {"status": 200, "tasks": [{"id": t["id"], **{k: t[k] for k in _LISTED}}
                                     for t in r.json()["tasks"]]}


def test_list_tasks_per_role(client):
    out = {name: _tasks_of(client(name)) for name in _principals()}
    out["admin?audit=true"] = _tasks_of(client("admin"), "?audit=true")
    out["manager?agent=fx-other"] = _tasks_of(client("manager"), f"?agent={OTHER}")
    check_golden("tasks-api/list-tasks", out)


_RUN_FIELDS = ("id", "task_id", "agent", "scope", "created_by", "task_type", "execution_target",
               "execution_target_label", "unread")


def _runs_of(client: TestClient, query: str = "") -> dict:
    r = client.get(f"/v1/tasks/runs{query}")
    if r.status_code != 200:
        return {"status": r.status_code, "detail": r.json().get("detail")}
    body = r.json()
    return {"status": 200, "total": body["total"], "limit": body["limit"], "offset": body["offset"],
            "runs": [{k: run.get(k) for k in _RUN_FIELDS} for run in body["runs"]]}


def test_list_runs_per_role(client):
    out = {name: _runs_of(client(name)) for name in _principals()}
    out["admin?audit=true"] = _runs_of(client("admin"), "?audit=true")
    out["admin?audit=true&include_delegates=true"] = _runs_of(
        client("admin"), "?audit=true&include_delegates=true")
    out["admin?created_by=user-viewer&audit=true"] = _runs_of(
        client("admin"), "?created_by=user-viewer&audit=true")
    out["viewer?created_by=user-manager"] = _runs_of(client("viewer"), "?created_by=user-manager")
    out["manager?task_id=t-deleg"] = _runs_of(client("manager"), "?task_id=t-deleg")
    out["editor?limit=2&offset=1"] = _runs_of(client("editor"), "?limit=2&offset=1")
    check_golden("tasks-api/list-runs", out)


# --- the refusals ----------------------------------------------------------------

def test_enforce_task_scope_refusals(world):
    from api.tasks.tasks import _enforce_task_scope
    agent_store.create_agent(PERSONAL, "Personal Only", created_by="user-admin",
                             collaborative=False, default_scope="user")
    agent_store.create_agent(SHARED, "Shared Only", created_by="user-admin",
                             collaborative=False, default_scope="agent")
    out = {}
    for name, user in world.items():
        out[name] = {
            f"{agent}/{scope}": _answer(
                lambda a=agent, s=scope, u=user: _enforce_task_scope(u, s, a))
            for agent in (AG, PERSONAL, SHARED) for scope in ("user", "agent", "team")
        }
    check_golden("tasks-api/enforce-task-scope", out)


def test_check_task_permission_refusals(world):
    from api.tasks.tasks import _check_task_permission
    rows = {tid: task_store.get_dynamic_task(tid)
            for tid in ("t-sched", "t-once", "t-trig", "t-view-own", "t-ed-user", "t-other")}
    rows["unknown-scope"] = {**rows["t-sched"], "scope": "team"}
    principals = {**world, "unknown-person": UserContext(
        sub="user-ghost", email="ghost@test.com", name="Ghost", role="admin")}
    out = {name: {tid: _answer(lambda r=row, u=user: _check_task_permission(r, u))
                  for tid, row in rows.items()}
           for name, user in principals.items()}
    check_golden("tasks-api/check-task-permission", out)


def test_check_run_access_refusals(world):
    from api.tasks.tasks import _check_run_access
    runs = {rid: task_store.get_run(rid) for rid in ("r-1", "r-3", "r-4", "r-5", "r-7", "r-8", "r-9")}
    out = {name: {rid: _answer(lambda r=run, u=user: _check_run_access(r, u))
                  for rid, run in runs.items()}
           for name, user in world.items()}
    check_golden("tasks-api/check-run-access", out)


def test_check_callback_anchor_refusals(temp_db):
    """Reads no agent: the caller's token and the chat of its session."""
    from api.tasks.tasks import _check_callback_anchor
    task_store.create_chat("chat-user-session", "user-viewer2", AG)
    task_store.update_chat("chat-user-session", session_id=USID)
    task_store.create_chat("chat-session", f"agent::{AG}", AG)
    task_store.update_chat("chat-session", session_id=SID)
    anchors = {
        "none": (None, None, None),
        "own-agent": (AG, None, None),
        "other-agent": (OTHER, None, None),
        "own-session-user": (None, USID, None),
        "own-session-nouser": (None, SID, None),
        "own-chat-user": (None, None, "chat-user-session"),
        "own-chat-nouser": (None, None, "chat-session"),
        "all-three-user": (AG, USID, "chat-user-session"),
    }
    out = {name: {label: _answer(lambda a=anchor, u=user: _check_callback_anchor(u, *a))
                  for label, anchor in anchors.items()}
           for name, user in _principals().items()
           if name in ("editor", "session", "user-session", "master-key")}
    check_golden("tasks-api/check-callback-anchor", out)


# --- the edit --------------------------------------------------------------------

def _row(task_id: str) -> dict:
    return task_store.get_dynamic_task(task_id) or {}


def _edit_cases(client, cases: dict, base) -> dict:
    """Each case on a fresh task (``base(task_id)``): the answer and every
    column the edit changed."""
    out = {}
    for i, (label, (body, *extra)) in enumerate(cases.items()):
        tid = f"t-edit-{i:02d}"
        base(tid, **(extra[0] if extra else {}))
        before = _row(tid)
        r = client.patch(f"/v1/tasks/{tid}", json=body)
        after = _row(tid)
        out[label] = {
            "body": body, "status": r.status_code,
            "answer": {k: (v if k != "task_id" else "<task>") for k, v in r.json().items()},
            "changed": {k: [before.get(k), after.get(k)] for k in sorted(after)
                        if before.get(k) != after.get(k)},
        }
    return out


def _edit_base(tid: str, **kw) -> None:
    fields = {"schedule": "0 9 * * 1", "user_tz": "Europe/Athens", **kw}
    _task(tid, "scheduled", "2026-02-01T00:00:00+00:00", **fields)


def test_edit_task_each_field(client):
    cases = {
        "name": ({"name": "Renamed"},),
        "prompt": ({"prompt": "the new prompt"},),
        "schedule": ({"schedule": "30 7 * * *"},),
        "schedule-not-cron": ({"schedule": "not a cron line"},),
        "schedule-null": ({"schedule": None},),
        "run_at": ({"run_at": "2099-03-01T09:00:00"},),
        "run_at-not-a-time": ({"run_at": "next tuesday"},),
        "interval_seconds": ({"interval_seconds": 3600},),
        "two-timings": ({"schedule": "0 8 * * *", "interval_seconds": 60},),
        "timeout_seconds": ({"timeout_seconds": 1200},),
        "notification_mode": ({"notification_mode": "none"},),
        "notify_severity": ({"notify_severity": "warning"},),
        "notify_severity-unknown": ({"notify_severity": "loud"}, {"notify_severity": "warning"}),
        "user_tz": ({"user_tz": "America/New_York"},),
        "user_tz-unknown": ({"user_tz": "Mars/Olympus"},),
        "model": ({"model": "claude-sonnet-5-5"},),
        "model-unknown": ({"model": "no-such-model"},),
        "model-cleared": ({"model": ""}, {"override_model": "claude-opus-5-5"}),
        "model-null": ({"model": None}, {"override_model": "claude-opus-5-5"}),
        "layer": ({"layer": "claude-code-cli"},),
        "layer-not-enabled": ({"layer": "direct-llm"},),
        "permission_mode-auto": ({"permission_mode": "autoReview"},),
        "permission_mode-dont-ask": ({"permission_mode": "dontAsk"}, {"permission_mode": "autoReview"}),
        "checks-cleared": ({"checks": []}, {"checks": '["agent:review"]'}),
        "checks-unknown": ({"checks": ["no-such-check"]},),
        "notify_audience": ({"notify_audience": "viewer"},),
        "notify_audience-unknown": ({"notify_audience": "everyone"},),
        "nothing": ({},),
    }
    check_golden("tasks-api/edit-fields", _edit_cases(client("manager"), cases, _edit_base))


# The edit fields with no null state, in the order the refusal names them.
REQUIRED_ON_EDIT = ("name", "prompt", "timeout_seconds", "notification_mode", "notify_severity",
                    "notify_audience")


def test_edit_task_required_field_nulls(client):
    cases = {field: ({field: None},) for field in REQUIRED_ON_EDIT}
    cases["all-at-once"] = ({field: None for field in REQUIRED_ON_EDIT},)
    cases["with-a-timing-null"] = ({"name": None, "run_at": None},)
    check_golden("tasks-api/edit-required-nulls", _edit_cases(client("manager"), cases, _edit_base))


def test_edit_task_machine(client, world):
    task_store.create_chat("chat-target", "user-manager", AG)
    cases = {
        "omitted-keeps-it": ({"name": "Same machine"}, {"target_machine": "m-mgr"}),
        "own-machine-by-name": ({"machine": "manager-laptop"},),
        "own-machine-by-id": ({"machine": "m-mgr"},),
        "local": ({"machine": "local"}, {"target_machine": "m-mgr"}),
        "default-word": ({"machine": "default"}, {"target_machine": "m-mgr"}),
        "empty": ({"machine": ""}, {"target_machine": "m-mgr"}),
        "null": ({"machine": None}, {"target_machine": "m-mgr"}),
        "someone-elses": ({"machine": "editor-laptop"},),
        "admin-machine-for-a-manager": ({"machine": "rack-1"},),
        "agent-scope-task-personal-machine": ({"machine": "manager-laptop"}, {"scope": "agent"}),
        "chat-task-a-machine": ({"machine": "manager-laptop"}, {"target_chat_id": "chat-target"}),
        "chat-task-default": ({"machine": "default"}, {"target_chat_id": "chat-target"}),
    }
    check_golden("tasks-api/edit-machine", _edit_cases(client("manager"), cases, _edit_base))


# --- the machine a task may name -------------------------------------------------

def test_resolve_task_machine(world):
    from api.tasks.tasks import resolve_task_machine

    def ask(name, wanted, scope="user", created_by="user-manager"):
        return _answer(lambda: resolve_task_machine(world[name], AG, wanted, scope=scope,
                                                    created_by=created_by))
    out = {
        "default-omitted": ask("manager", None),
        "default-empty": ask("manager", ""),
        "default-word": ask("manager", " default "),
        "no-person-master-key": ask("master-key", "manager-laptop", scope="agent", created_by=AG),
        "no-person-session": ask("session", "rack-1", scope="agent", created_by=AG),
        "no-person-session-default": ask("session", "default", scope="agent", created_by=AG),
        "personal-by-name": ask("manager", "manager-laptop"),
        "personal-by-id": ask("manager", "m-mgr"),
        "personal-of-someone-else": ask("manager", "editor-laptop"),
        "personal-on-agent-scope": ask("manager", "manager-laptop", scope="agent"),
        "local": ask("manager", "local"),
        "admin-machine-for-a-manager": ask("manager", "rack-1"),
        "admin-machine-for-an-admin-agent-scope": ask("admin", "rack-1", scope="agent",
                                                      created_by="user-admin"),
        "unknown-name": ask("manager", "no-such-machine"),
    }
    check_golden("tasks-api/resolve-task-machine", out)
