"""The routes that act on a task, a trigger, a notification or a run, and the
flags their listings carry, ask the one rule (``auth/automations``): for every
person and every row a listing shows, a button it offers is a button the
route takes, and one it does not offer is one the route refuses.

The rows are written as 2.0.0 stored them (raw SQL for the columns an older
install leaves empty). The rule's own table is ``tests/auth/test_automations.py``.

Run: cd proxy && venv/bin/python -m pytest tests/api/test_automation_acts.py -v
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth import automations, roles
from auth.providers import UserContext, capped_principal, get_current_user
from services.scheduler import scheduler
from storage import database as task_store
from storage.agents import agent_store
from storage.automation import notification_store, trigger_store
from storage.identity import db_users
from storage.pg import get_conn

AG = "acts-agent"
OTHER = "acts-other"
ROLES = {"user-manager": "manager", "user-viewer2": "editor", "user-viewer": "contributor"}


def _person(sub: str, role: str, **kw) -> UserContext:
    return UserContext(sub=sub, email=f"{sub}@t.com", name=sub, role="member",
                       agents=[AG], agent_roles={AG: role}, **kw)


PEOPLE = {
    "admin": UserContext(sub="user-admin", email="a@t.com", name="Admin", role="admin"),
    "manager": _person("user-manager", "manager"),
    "editor": _person("user-viewer2", "editor"),
    "contributor": _person("user-viewer", "contributor"),
}
SESSIONS = {
    "admin-session": UserContext(sub="user-admin", email="a@t.com", name="Admin", role="admin",
                                 is_api_key=True, session_id="s-a", agent=AG),
    "editor-session": _person("user-viewer2", "editor", is_api_key=True, session_id="s-e", agent=AG),
    "away-session": UserContext(sub="user-manager", email="m@t.com", name="M", role="member",
                                agents=[AG, OTHER], agent_roles={AG: "manager", OTHER: "manager"},
                                is_api_key=True, session_id="s-m", agent=OTHER),
    "no-person": UserContext(sub="session:s-n", email="", name="", role=roles.SERVICE,
                             is_api_key=True, session_id="s-n", agent=AG),
}
PRINCIPALS = {**PEOPLE, **SESSIONS}
# The rest of who may read a listing, for the flags alone.
READERS = {
    **PRINCIPALS,
    "viewer": _person("user-viewer", "viewer"),
    "stranger": UserContext(sub="user-viewer", email="s@t.com", name="S", role="member"),
    "creator": UserContext(sub="user-manager", email="c@t.com", name="C", role="creator",
                           agents=[AG], agent_roles={AG: "manager"}),
    "capped-session": capped_principal(SESSIONS["admin-session"], AG, "editor"),
    # A person's session whose own agent is wired to AG.
    "wired-session": SESSIONS["away-session"],
    "outside": dataclasses.replace(SESSIONS["no-person"], external_claim="phone:+30"),
    "master-key": UserContext(sub="api-key", email="", name="", role="admin", is_api_key=True),
}


def _task(tid: str, scope: str, by: str, agent: str = AG, *, enabled: bool = True) -> None:
    task_store.create_dynamic_task(tid, agent, f"Task {tid}", "p", "cli", "scheduled", "0 9 * * 1",
                                   None, None, 600, by, scope=scope)
    if not enabled:
        with get_conn() as conn:
            conn.execute("UPDATE dynamic_tasks SET enabled=FALSE WHERE id=%s", (tid,))
            conn.commit()


def _run(rid: str, scope: str | None, by: str | None, agent: str = AG) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO task_runs (id, task_id, agent, trigger_type, status, task_type, scope, created_by) "
            "VALUES (%s, 't-x', %s, 'manual', 'running', 'scheduled', %s, %s)", (rid, agent, scope, by))
        conn.commit()


def _seed(kind: str) -> dict[str, str]:
    """One row of ``kind`` per maker and scope, live and paused: label -> id."""
    out: dict[str, str] = {}
    for label, scope, by in (("own-editor", "user", "user-viewer2"), ("own-admin", "user", "user-admin"),
                             ("own-contributor", "user", "user-viewer"),
                             ("team-manager", "agent", "user-manager"),
                             ("team-editor", "agent", "user-viewer2"),
                             ("team-fallen", "agent", "user-viewer"), ("team-itself", "agent", AG),
                             ("team-api", "agent", "api")):
        for enabled in (True, False):
            name = f"{label}{'' if enabled else '-paused'}"
            if kind == "task":
                _task(name, scope, by, enabled=enabled)
                out[name] = name
            elif kind == "trigger":
                row = trigger_store.create_trigger(slug=name, name=name, scope=scope, agent=AG,
                                                   created_by=by, enabled=enabled, notify_enabled=True,
                                                   notify_title="t", notify_target_scope="agent")
                out[name] = row["id"]
            else:
                row = notification_store.create_notification(
                    name, "b", scope=scope, target=by if scope == "user" else AG,
                    notification_type="recurring", schedule="0 9 * * 1", created_by=by, agent_slug=AG)
                if not enabled:
                    notification_store.set_notification_enabled(row["id"], False)
                out[name] = row["id"]
    if kind == "notification":
        # For everyone; aimed at the editor by an admin and by one who is an
        # admin no more; and an agent's own as a template seeds it.
        for label, scope, target, by in (("global", "global", None, "user-admin"),
                                         ("aimed", "user", "user-viewer2", "user-admin"),
                                         ("aimed-fallen", "user", "user-viewer2", "user-manager"),
                                         ("seeded", "agent", None, "user-admin"),
                                         ("static", "agent", AG, "user-manager")):
            row = notification_store.create_notification(
                label, "b", scope=scope, target=target, source="static" if label == "static" else "mcp",
                notification_type="recurring", schedule="0 9 * * 1",
                created_by=by, agent_slug=AG if scope == "agent" else None,
                community_template_item_slug="weekly" if label == "seeded" else None)
            out[label] = row["id"]
    return out


@pytest.fixture
def world(temp_db, monkeypatch):
    agent_store.create_agent(AG, "Acts", created_by="user-admin")
    agent_store.create_agent(OTHER, "Other", created_by="user-admin")
    for sub, role in ROLES.items():
        db_users.add_user_agent(sub, AG, role, "user-admin")
    db_users.add_user_agent("user-manager", OTHER, "manager", "user-admin")

    from api.events import triggers as triggers_api
    from api.notifications import notifications as notifications_api
    from api.tasks import tasks as tasks_api

    # What a granted act does is not this suite's: it answers, and changes nothing.
    async def _done(*_a, **_kw):
        return True

    async def _edited(*_a, **_kw):
        return True, None

    async def _started(*_a, **_kw):
        return "run-1"

    async def _fired(*_a, **_kw):
        return {"status": "ok"}
    for name in ("remove_dynamic_task", "pause_dynamic_task", "resume_dynamic_task", "cancel_run"):
        monkeypatch.setattr(scheduler, name, _done)
    monkeypatch.setattr(scheduler, "update_dynamic_task", _edited)
    monkeypatch.setattr(scheduler, "trigger_task_now", _started)
    monkeypatch.setattr(triggers_api.trigger_manager, "fire_trigger", _fired)
    for name in ("update_trigger", "delete_trigger", "pause_trigger", "resume_trigger"):
        monkeypatch.setattr(triggers_api.trigger_manager, name, lambda *_a, **_kw: (True, ""))
    for name in ("pause_notification", "resume_notification", "delete_notification"):
        monkeypatch.setattr(notifications_api.notification_manager, name, _done)
    monkeypatch.setattr(notifications_api.notification_manager, "update_notification", _edited)
    monkeypatch.setattr(notifications_api.notification_manager, "fire_stored_notification", _fired)

    app = FastAPI()
    for module in (tasks_api, triggers_api, notifications_api):
        app.include_router(module.router)
    caller: dict = {}

    async def _user():
        return caller["user"]
    app.dependency_overrides[get_current_user] = _user
    client = TestClient(app)

    def _as(u: UserContext | str) -> TestClient:
        caller["user"] = PRINCIPALS[u] if isinstance(u, str) else u
        return client
    return _as


LISTS = {
    "task": ("/v1/tasks", "tasks"),
    "trigger": ("/v1/triggers", "triggers"),
    "notification": ("/v1/notifications?view=definitions", "notifications"),
}
# flag -> the route it stands for
VERBS = {
    "task": {"can_run": ("POST", "/v1/tasks/{id}/run"), "can_pause": ("POST", "/v1/tasks/{id}/pause"),
             "can_resume": ("POST", "/v1/tasks/{id}/resume"), "can_delete": ("DELETE", "/v1/tasks/{id}")},
    "trigger": {"can_edit": ("PATCH", "/v1/triggers/{id}"), "can_fire": ("POST", "/v1/triggers/{id}/fire"),
                "can_pause": ("POST", "/v1/triggers/{id}/pause"),
                "can_resume": ("POST", "/v1/triggers/{id}/resume"), "can_delete": ("DELETE", "/v1/triggers/{id}")},
    "notification": {"can_fire": ("POST", "/v1/notifications/{id}/fire"),
                     "can_pause": ("POST", "/v1/notifications/{id}/pause"),
                     "can_resume": ("POST", "/v1/notifications/{id}/resume"),
                     "can_delete": ("DELETE", "/v1/notifications/{id}")},
}


# The single reads that answer the same flags, and the settings dialog, which
# a page offers where a task may be run.
SINGLE = {"task": lambda a: a, "trigger": lambda a: a.get("trigger", a)}
SETTINGS = ("PATCH", "/v1/tasks/{id}")


def _call(client: TestClient, method: str, path: str) -> int:
    body = {"json": {"name": "renamed"}} if method == "PATCH" else {"json": {}} if method == "POST" else {}
    return client.request(method, path, **body).status_code


@pytest.mark.parametrize("kind", list(LISTS))
@pytest.mark.parametrize("who", list(READERS))
@pytest.mark.parametrize("audit", [False, True])
def test_a_listed_flag_is_the_routes_answer(world, kind, who, audit):
    """Every flag of every row a listing shows, the single read's the same. A
    live row offers no resume and a paused one no pause and no fire: those
    the route may still take or answer 400, so they are read on the row whose
    state fits."""
    _seed(kind)
    if who == "wired-session":
        agent_store.set_delegation_targets(OTHER, [AG])
    path, key = LISTS[kind]
    client = world(READERS[who])
    if who == "master-key":      # it acts for the agent its header names
        client.headers["X-Agent-Name"] = AG
    rows = client.get(path + ("&" if "?" in path else "?") + f"audit={str(audit).lower()}").json()[key]
    # Below the agent's access a listing shows a person's own rows and the
    # notifications for everyone, an outside session's the latter alone.
    assert rows or (who in ("stranger", "outside") and kind != "notification")
    for row in rows:
        if kind in SINGLE:
            one = client.get(f"{path}/{row['id']}?audit={str(audit).lower()}")
            assert one.status_code == 200, (who, row["id"], one.status_code)
            read = SINGLE[kind](one.json())
            assert {f: read[f] for f in VERBS[kind]} == {f: row[f] for f in VERBS[kind]}, (who, row["id"])
        if kind == "task":
            status = _call(client, SETTINGS[0], SETTINGS[1].format(id=row["id"]))
            assert row["can_run"] == (status == 200), (who, row["id"], "settings")
        enabled = bool(row.get("enabled", True))
        for flag, (method, template) in VERBS[kind].items():
            if flag in ("can_pause", "can_fire", "can_run") and not enabled or flag == "can_resume" and enabled:
                continue
            status = _call(client, method, template.format(id=row["id"]))
            assert status in (200, 403), (who, row.get("slug") or row.get("title") or row["id"], flag, status)
            assert row[flag] == (status == 200), (who, row.get("slug") or row.get("title") or row["id"], flag)


@pytest.mark.parametrize("kind", list(LISTS))
def test_a_state_flag_needs_its_state(world, kind):
    _seed(kind)
    path, key = LISTS[kind]
    rows = world("manager").get(path).json()[key]
    team = [r for r in rows if r["scope"] == "agent"]
    assert {bool(r.get("enabled", True)) for r in team} == {True, False}
    for row in team:
        enabled = bool(row.get("enabled", True))
        assert row["can_pause"] is enabled and row["can_resume"] is not enabled


# ---------------------------------------------------------------------------
# A person's own task
# ---------------------------------------------------------------------------

def test_a_colleagues_own_task_is_run_changed_and_deleted_by_nobody_else(world):
    """But an admin at the dashboard, who pauses, resumes and deletes it and
    neither runs nor changes it."""
    _task("theirs", "user", "user-viewer2")
    uses = (("POST", "/v1/tasks/theirs/run"), ("PATCH", "/v1/tasks/theirs"), ("POST", "/v1/tasks/theirs/edit"),
            ("PATCH", "/v1/tasks/theirs/on-complete"))
    stops = (("POST", "/v1/tasks/theirs/pause"), ("POST", "/v1/tasks/theirs/resume"),
             ("POST", "/v1/tasks/theirs/delete"), ("DELETE", "/v1/tasks/theirs"))
    for who in ("admin", "manager", "contributor", "admin-session", "no-person"):
        client = world(who)
        for method, path in (*uses, *stops):
            r = client.request(method, path, **({} if method == "DELETE" else {"json": {"name": "x"}}))
            may = who == "admin" and (method, path) in stops
            assert r.status_code == (200 if may else 403), (who, method, path)
    listed = next(t for t in world("admin").get("/v1/tasks?audit=true").json()["tasks"] if t["id"] == "theirs")
    assert {f: listed[f] for f in ("can_run", "can_pause", "can_resume", "can_delete")} == {
        "can_run": False, "can_pause": True, "can_resume": False, "can_delete": True}
    client = world("editor")
    assert client.post("/v1/tasks/theirs/run").status_code == 200
    assert client.patch("/v1/tasks/theirs", json={"name": "x"}).status_code == 200
    assert client.delete("/v1/tasks/theirs").status_code == 200


def test_a_persons_task_on_an_agent_they_lost_is_theirs_to_stop_only_at_the_tools(world):
    """The dashboard answers by the agent's access, as for every row there."""
    _task("left", "user", "user-viewer2", agent=OTHER)
    client = world("editor")
    for method, path in (("POST", "/v1/tasks/left/run"), ("DELETE", "/v1/tasks/left")):
        assert client.request(method, path).status_code == 403
    agent_store.set_delegation_targets(AG, [OTHER])
    client = world("editor-session")
    for method, path in (("POST", "run"), ("PATCH", ""), ("POST", "edit"), ("PATCH", "on-complete")):
        r = client.request(method, f"/v1/tasks/left/{path}".rstrip("/"), json={"name": "x"})
        assert r.status_code == 403, (method, path)
    for method, path in (("POST", "pause"), ("POST", "resume"), ("DELETE", "")):
        assert _call(client, method, f"/v1/tasks/left/{path}".rstrip("/")) == 200, (method, path)


def test_a_task_row_of_a_scope_nobody_knows_takes_no_act(world):
    _task("odd", "user", "user-viewer2")
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET scope='team' WHERE id='odd'")
        conn.commit()
    for who in PRINCIPALS:
        client = world(who)
        for method, path in (("POST", "/v1/tasks/odd/run"), ("POST", "/v1/tasks/odd/pause"),
                             ("DELETE", "/v1/tasks/odd")):
            assert client.request(method, path).status_code == 403, (who, path)


def test_a_session_reaches_its_wired_targets_tasks_and_no_others(world):
    """The edge is judged before the rule, as on a create, and the flags of
    the session's listing agree: a session with no person has the tasks its
    own agent made there."""
    _task("far", "agent", OTHER, agent=OTHER)
    _task("far-made", "agent", AG, agent=OTHER)
    client = world("no-person")
    for tid in ("far", "far-made"):
        assert client.post(f"/v1/tasks/{tid}/run").status_code == 403
    agent_store.set_delegation_targets(AG, [OTHER])
    assert client.post("/v1/tasks/far-made/run").status_code == 200
    assert client.post("/v1/tasks/far/run").status_code == 403
    rows = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
    assert rows["far-made"]["can_run"] and rows["far-made"]["can_delete"]
    assert not rows["far"]["can_run"] and not rows["far"]["can_delete"]
    # A person's session needs its person's own role there too.
    assert world("editor-session").post("/v1/tasks/far-made/run").status_code == 403


def test_a_task_a_session_with_no_person_makes_on_a_wired_target_stays_its_agents_to_change(world, monkeypatch):
    """Made through the route, as the agent's own tool makes it."""
    made: list = []

    async def _add(task):
        made.append(task)
        _task(task.id, task.scope, task.created_by, agent=task.agent)
    monkeypatch.setattr(scheduler, "add_dynamic_task", _add)
    agent_store.set_delegation_targets(AG, [OTHER])
    client = world("no-person")
    r = client.post("/v1/tasks/scheduled", json={"name": "Weekly", "agent": OTHER, "prompt": "p", "scope": "agent",
                                                 "schedule": "0 9 * * 1", "notification_mode": "none"},
                    headers={"X-Agent-Name": OTHER})
    assert r.status_code == 200, r.text
    assert [(t.agent, t.created_by) for t in made] == [(OTHER, AG)]
    tid = r.json()["task_id"]
    for method, path in (("POST", "run"), ("POST", "pause"), ("POST", "resume"), ("PATCH", ""), ("DELETE", "")):
        assert _call(client, method, f"/v1/tasks/{tid}/{path}".rstrip("/")) == 200, (method, path)
    # The connection is asked at each act.
    agent_store.set_delegation_targets(AG, [])
    assert client.post(f"/v1/tasks/{tid}/run").status_code == 403


@pytest.mark.parametrize("answer", [automations.WIRED_EVERY, automations.WIRED_MADE])
def test_a_connections_answer_on_tasks_is_the_routes_and_the_lists(world, answer, monkeypatch):
    """Whichever it is, the routes and the flags of the session's listing
    read the one place."""
    monkeypatch.setattr(automations, "WIRED_TASKS", answer)
    agent_store.set_delegation_targets(AG, [OTHER])
    _task("theirs", "agent", "user-manager", agent=OTHER)
    _task("made", "agent", AG, agent=OTHER)
    client = world("no-person")
    listed = {t["id"]: t for t in client.get("/v1/tasks").json()["tasks"]}
    for tid, may in (("theirs", answer == automations.WIRED_EVERY), ("made", True)):
        for flag in ("can_run", "can_pause", "can_delete"):
            method, path = VERBS["task"][flag]
            assert listed[tid][flag] is may, (tid, flag)
            assert (_call(client, method, path.format(id=tid)) == 200) is may, (tid, flag)
        assert (_call(client, "PATCH", f"/v1/tasks/{tid}") == 200) is may, tid


# ---------------------------------------------------------------------------
# A run's cancel
# ---------------------------------------------------------------------------

def test_who_cancels_a_run(world):
    _run("r-own", "user", "user-viewer2")
    _run("r-team", "agent", "user-manager")
    _run("r-team-editor", "agent", "user-viewer2")
    _run("r-old", None, None)            # a run from before the columns
    _run("r-far", "agent", AG, agent=OTHER)
    _run("r-far-else", "agent", "user-manager", agent=OTHER)
    _run("r-odd", "team", "user-manager")
    agent_store.set_delegation_targets(AG, [OTHER])
    may = {
        "admin": {"r-own", "r-team", "r-team-editor", "r-old", "r-far", "r-far-else"},
        "manager": {"r-team", "r-team-editor", "r-old"},
        "editor": {"r-own", "r-team-editor"},
        "contributor": set(),
        # A session keeps to its person: an admin's own hand is the dashboard's.
        "admin-session": {"r-team", "r-team-editor", "r-old", "r-far", "r-far-else"},
        "editor-session": {"r-own", "r-team-editor"},
        "away-session": {"r-team", "r-team-editor", "r-old", "r-far", "r-far-else"},
        "no-person": {"r-team", "r-team-editor", "r-old", "r-far"},
    }
    runs = ("r-own", "r-team", "r-team-editor", "r-old", "r-far", "r-far-else", "r-odd")
    for who, expected in may.items():
        client = world(who)
        got = {r for r in runs if client.post(f"/v1/tasks/runs/{r}/cancel").status_code == 200}
        assert got == expected, who


def test_a_run_is_cancelled_only_by_who_may_read_it(world):
    """The read gate stands before the rule: a person's own run on an agent
    they cannot open any more, and the run of a session's agent on a target
    it is wired to no more."""
    _run("r-left", "user", "user-viewer2", agent=OTHER)
    _run("r-unwired", "agent", AG, agent=OTHER)
    for who, run in (("editor", "r-left"), ("no-person", "r-unwired")):
        assert world(who).post(f"/v1/tasks/runs/{run}/cancel").status_code == 403, who
    agent_store.set_delegation_targets(AG, [OTHER])
    assert world("no-person").post("/v1/tasks/runs/r-unwired/cancel").status_code == 200


# ---------------------------------------------------------------------------
# Triggers and notifications
# ---------------------------------------------------------------------------

def test_an_admin_stops_a_persons_trigger_and_never_fires_or_rewrites_it(world):
    row = trigger_store.create_trigger(slug="theirs", name="t", scope="user", agent=AG,
                                       created_by="user-viewer2", notify_enabled=True, notify_title="x")
    client = world("admin")
    assert client.post(f"/v1/triggers/{row['id']}/fire", json={}).status_code == 403
    assert client.patch(f"/v1/triggers/{row['id']}", json={"name": "x"}).status_code == 403
    for verb in ("pause", "resume"):
        assert client.post(f"/v1/triggers/{row['id']}/{verb}").status_code == 200
    assert client.delete(f"/v1/triggers/{row['id']}").status_code == 200
    # The same admin's agent session acts for its person, on their own rows.
    client = world("admin-session")
    for method, path in (("POST", "fire"), ("POST", "pause"), ("POST", "resume")):
        assert client.request(method, f"/v1/triggers/{row['id']}/{path}", json={}).status_code == 403
    assert client.delete(f"/v1/triggers/{row['id']}").status_code == 403


def test_an_admin_stops_a_persons_notification_and_never_fires_or_rewrites_it(world):
    row = notification_store.create_notification(
        "n", "b", scope="user", target="user-viewer2", created_by="user-viewer2",
        notification_type="recurring", schedule="0 9 * * 1", agent_slug=AG)
    base = f"/v1/notifications/{row['id']}"
    client = world("admin")
    assert client.post(f"{base}/fire").status_code == 403
    assert client.patch(base, json={"title": "x"}).status_code == 403
    for verb in ("pause", "resume"):
        assert client.post(f"{base}/{verb}").status_code == 200
    assert client.delete(base).status_code == 200
    assert world("admin-session").delete(base).status_code == 403


@pytest.mark.parametrize("by,template", [("user-admin", False), ("user-manager", False), ("user-manager", True)])
def test_the_person_a_notification_is_aimed_at_stops_it_whoever_made_it(world, by, template):
    """It shows and stops as any other of theirs: pause, resume and delete.
    Fire and edit stay its maker's."""
    row = notification_store.create_notification(
        "n", "b", scope="user", target="user-viewer2", created_by=by, notification_type="recurring",
        schedule="0 9 * * 1", agent_slug=AG if template else None, source="template" if template else "mcp",
        community_template_item_slug="weekly" if template else None)
    base = f"/v1/notifications/{row['id']}"

    def _flags(client) -> set[str] | None:
        rows = client.get("/v1/notifications?view=definitions").json()["notifications"]
        mine = next((n for n in rows if n["id"] == row["id"]), None)
        return mine and {f for f in ("can_fire", "can_pause", "can_resume", "can_delete") if mine[f]}

    for who in ("editor", "editor-session"):
        client = world(who)
        assert _flags(client) == {"can_pause", "can_delete"}, who
        assert client.post(f"{base}/fire").status_code == 403
        assert client.patch(base, json={"title": "x"}).status_code == 403
        assert client.post(f"{base}/pause").status_code == 200
        notification_store.set_notification_enabled(row["id"], False)
        assert _flags(world(who)) == {"can_resume", "can_delete"}, who
        assert client.post(f"{base}/resume").status_code == 200
        notification_store.set_notification_enabled(row["id"], True)
    # Nobody else's: not a colleague's, not the agent's own session's.
    for who in ("contributor", "no-person", "away-session" if by == "user-admin" else "contributor"):
        assert world(who).delete(base).status_code == 403, who
    assert world("editor").delete(base).status_code == 200


def test_a_notification_aimed_at_a_colleague_stops_with_its_makers_admin_role(world):
    row = notification_store.create_notification(
        "n", "b", scope="user", target="user-viewer2", created_by="user-manager",
        notification_type="recurring", schedule="0 9 * * 1")
    base = f"/v1/notifications/{row['id']}"
    client = world("manager")
    assert client.post(f"{base}/fire").status_code == 403
    assert client.patch(base, json={"title": "x"}).status_code == 403
    assert client.post(f"{base}/pause").status_code == 200
    assert client.post(f"{base}/resume").status_code == 403
    assert client.delete(base).status_code == 200


def test_a_notification_for_everyone_is_an_admins(world):
    row = notification_store.create_notification(
        "n", "b", scope="global", created_by="user-manager", notification_type="recurring",
        schedule="0 9 * * 1")
    base = f"/v1/notifications/{row['id']}"
    for who in ("manager", "editor", "away-session", "no-person"):
        client = world(who)
        assert client.post(f"{base}/fire").status_code == 403
        assert client.delete(base).status_code == 403
    client = world("admin")
    listed = next(n for n in client.get("/v1/notifications?view=definitions").json()["notifications"]
                  if n["id"] == row["id"])
    assert listed["can_fire"] and listed["can_delete"] and listed["can_pause"]
    assert client.delete(base).status_code == 200


def test_an_agents_notification_a_template_seeded_is_the_agents(world):
    """2.0.0's seeder names the agent in ``agent_slug`` and no target."""
    row = notification_store.create_notification(
        "n", "b", scope="agent", target=None, source="template", created_by="user-viewer2",
        notification_type="recurring", schedule="0 9 * * 1", agent_slug=AG,
        community_template="tpl", community_template_item_slug="weekly")
    base = f"/v1/notifications/{row['id']}"
    for who, status in (("manager", 200), ("editor", 200), ("contributor", 403), ("away-session", 403),
                        ("no-person", 200)):
        assert world(who).post(f"{base}/pause").status_code == status, who


def test_an_agents_notification_a_template_seeded_is_listed_as_the_agents(world):
    """To whom its buttons are, on its agent's page and no other's, and under
    its agent on the admin's."""
    row = notification_store.create_notification(
        "n", "b", scope="agent", target=None, source="template", created_by="user-admin",
        notification_type="recurring", schedule="0 9 * * 1", agent_slug=AG,
        community_template="tpl", community_template_item_slug="weekly")

    def _listed(who: str, query: str = "") -> dict | None:
        answer = world(who).get(f"/v1/notifications?view=definitions{query}").json()["notifications"]
        return next((n for n in answer if n["id"] == row["id"]), None)

    for who, acts in (("manager", True), ("editor", False), ("no-person", True), ("away-session", False)):
        for query in ("", f"&agent={AG}"):
            seen = _listed(who, query)
            assert seen and seen["target"] == AG, (who, query)
            assert {seen[f] for f in ("can_fire", "can_pause", "can_delete")} == {acts}, (who, query)
        assert _listed(who, f"&agent={OTHER}") is None
    assert _listed("contributor") is None
    for query in ("&audit=true", f"&audit=true&agent={AG}"):
        assert (_listed("admin", query) or {}).get("target") == AG, query
    assert _listed("admin", f"&audit=true&agent={OTHER}") is None


def test_a_row_made_by_hand_that_names_no_target_is_no_agents(world):
    """Whatever it says of where it came from: an admin's, and on no agent's
    page."""
    row = notification_store.create_notification(
        "n", "b", scope="agent", target=None, source="template", created_by="user-viewer2",
        notification_type="recurring", schedule="0 9 * * 1", agent_slug=AG)
    for who, status in (("manager", 403), ("editor", 403), ("no-person", 403), ("admin", 200)):
        client = world(who)
        listed = client.get(f"/v1/notifications?view=definitions&agent={AG}").json()["notifications"]
        assert row["id"] not in {n["id"] for n in listed}, who
        assert client.post(f"/v1/notifications/{row['id']}/pause").status_code == status, who


def test_the_agents_access_is_asked_before_the_rule(world):
    """A cookie reaches the agents it can open, a token its own agent and its
    wired targets, whatever the row says."""
    _task("far", "agent", "user-viewer2", agent=OTHER)
    stranger = dataclasses.replace(PEOPLE["editor"], agents=[], agent_roles={})
    assert world(stranger).post("/v1/tasks/far/run").status_code == 403
    r = world("no-person").post("/v1/tasks/far/run")
    assert r.status_code == 403 and "cannot manage tasks for agent" in r.json()["detail"]


@pytest.mark.parametrize("who, typist", [("admin", "user-admin"), ("admin-session", None)])
def test_a_persons_own_run_now_carries_them_as_its_typist(world, monkeypatch, who, typist):
    """Its start reads their own usage limit beside its payer's
    (``runner._limit_refusal``). An agent's session's call names nobody."""
    started: list = []

    async def _start(task, **_kw):
        started.append(task.typist)
        return "run-1"
    monkeypatch.setattr(scheduler, "trigger_task_now", _start)
    _task("team-run", "agent", "user-manager")
    assert world(who).post("/v1/tasks/team-run/run").status_code == 200
    assert started == [typist]


def test_run_now_names_the_agent_that_ran_it_and_no_words_of_a_person(world, monkeypatch):
    """A run started by hand records the agent of the session that ran it,
    from the session's own claim. A person's request records none, whatever
    header it sends."""
    started: list = []

    async def _start(_task_def, **kw):
        started.append(kw.get("trigger_source"))
        return "run-1"
    monkeypatch.setattr(scheduler, "trigger_task_now", _start)
    _task("mine", "user", "user-viewer2")
    _task("team", "agent", AG)
    header = {"X-Agent-Name": "webhook:prov/sub-1/push"}
    assert world("editor").post("/v1/tasks/mine/run", headers=header).status_code == 200
    assert world("no-person").post("/v1/tasks/team/run", headers=header).status_code == 200
    assert started == [None, AG]
