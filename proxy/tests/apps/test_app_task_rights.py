"""An app's button that runs a task needs an approver who may run it when
they approve: the rule of ``/v1/tasks/{id}/run`` (``auth/automations``), on
the approver's reach and role then. A press asks the one judge of the
button's target (``task_button_refusal``), never the approver.

Run: cd proxy && venv/bin/python -m pytest tests/apps/test_app_task_rights.py -v
"""

from __future__ import annotations

import pytest

from auth.providers import user_context_for_sub
from services.apps import manifest as mf
from storage import database as task_store
from storage.agents import agent_store
from storage.identity import db_users

AG = "apprights"
ROLES = {"user-manager": "manager", "user-viewer2": "editor", "user-viewer": "contributor"}


@pytest.fixture
def world(temp_db):
    agent_store.create_agent(AG, "App Rights", created_by="user-admin")
    for sub, role in ROLES.items():
        db_users.add_user_agent(sub, AG, role, "user-admin")


def _task(tid: str, scope: str, by: str) -> dict:
    task_store.create_dynamic_task(tid, AG, tid, "p", "cli", "trigger", None, None, None, 600, by, scope=scope)
    return task_store.get_dynamic_task(tid)


SHARED = {"username": "", "owner_sub": "user-viewer"}


def _both(sub: str, dyn: dict, owner_sub: str = "") -> bool:
    """A new approval and a stored one read the same, on a shared app or on
    ``owner_sub``'s own."""
    app = {"username": "x", "owner_sub": owner_sub} if owner_sub else SHARED
    u = user_context_for_sub(sub)
    live = u is not None and mf.user_can_run_task(u, dyn, app)
    assert mf.sub_can_run_task(sub, dyn, app) is live
    return live


def test_a_shared_task_takes_a_manager_or_its_editor(world):
    mine = _task("t-mine", "agent", "user-viewer2")
    theirs = _task("t-theirs", "agent", "user-manager")
    fallen = _task("t-fallen", "agent", "user-viewer")
    assert _both("user-admin", mine) and _both("user-manager", mine) and _both("user-viewer2", mine)
    assert _both("user-manager", theirs) and not _both("user-viewer2", theirs)
    assert not _both("user-viewer", fallen)


def test_a_persons_own_task_takes_its_person(world):
    own = _task("t-own", "user", "user-viewer")
    assert _both("user-viewer", own)
    for sub in ("user-admin", "user-manager", "user-viewer2"):
        assert not _both(sub, own), sub


def test_an_admin_approves_a_persons_app_for_that_persons_own_task(world):
    """An approval an admin gave before counts as a new one does, and only
    for the app owner's own task."""
    own = _task("t-own", "user", "user-viewer")
    assert _both("user-admin", own, owner_sub="user-viewer")
    assert not _both("user-admin", own, owner_sub="user-admin")
    assert not _both("user-admin", own, owner_sub="user-viewer2")
    # Nobody but an admin approves for somebody else.
    assert not _both("user-manager", own, owner_sub="user-viewer")


def test_an_approver_who_lost_the_agent_or_is_gone_approves_nothing(world):
    own = _task("t-own", "user", "user-viewer")
    shared = _task("t-shared", "agent", "user-manager")
    task_store.set_user_agents("user-viewer", [], "user-admin")
    task_store.set_user_agents("user-manager", [], "user-admin")
    assert not _both("user-viewer", own) and not _both("user-manager", shared)
    for sub in ("", "user-gone"):
        assert not mf.sub_can_run_task(sub, own, SHARED) and not mf.sub_can_run_task(sub, shared, SHARED)


def test_an_admins_approval_lends_no_reach_the_apps_owner_lost(world):
    own = _task("t-own", "user", "user-viewer")
    assert _both("user-admin", own, owner_sub="user-viewer") and _both("user-viewer", own, owner_sub="user-viewer")
    task_store.set_user_agents("user-viewer", [], "user-admin")
    assert not _both("user-viewer", own, owner_sub="user-viewer")
    assert not _both("user-admin", own, owner_sub="user-viewer")
    # An owner whose account is gone lends nobody anything.
    gone = _task("t-gone", "user", "user-gone")
    assert not _both("user-admin", gone, owner_sub="user-gone")
    # An admin's own app asks their own reach, which is every agent's.
    admins = _task("t-admin", "user", "user-admin")
    assert _both("user-admin", admins, owner_sub="user-admin")


def test_a_task_that_is_gone_is_run_by_nobody(world):
    assert not _both("user-admin", {}) and not _both("user-admin", {}, owner_sub="user-viewer")


def test_an_app_with_no_owner_lends_an_admin_nobodys_task(world):
    nobodys = _task("t-nobody", "user", "")
    for app in ({"username": "x", "owner_sub": None}, SHARED):
        assert not mf.sub_can_run_task("user-admin", nobodys, app)


def test_a_persons_own_app_runs_the_agents_task_on_the_approval_alone(world):
    """A member's own app with a button on one of the agent's tasks, which the
    member may not run themselves: an admin's approval lends the run, the
    press and the approval give one answer before and after the admin is
    removed, and the run stops when its owner leaves the agent."""
    agents_task = _task("t-agent", "agent", "user-manager")
    app = {"agent": AG, "username": "viewer", "owner_sub": "user-viewer"}
    db_users.upsert_user("ann-sub", "ann@t.com", "Ann", "admin")
    ann = user_context_for_sub("ann-sub")
    assert ann is not None and not mf.sub_can_run_task("user-viewer", agents_task, app)
    assert mf.task_button_refusal(app, agents_task) == ""
    assert mf._manifest_target_error({**app, "actions": _button("t-agent")}, ann) == ""
    # The admin's own task in the member's app: the admin may run it, the
    # app's owner may not, so no approval lends it.
    _task("t-ann", "user", "ann-sub")
    assert mf._manifest_target_error({**app, "actions": _button("t-ann")}, ann) == (
        "action 'go': the app's owner may not run its task")
    db_users.delete_user("ann-sub")
    assert mf.task_button_refusal(app, agents_task) == ""
    # A person's own task in another person's app, and another agent's task,
    # are no target for anyone's approval.
    own = _task("t-own", "user", "user-viewer2")
    assert mf.task_button_refusal(app, own) == mf.OWNER_MAY_NOT_RUN
    elsewhere = {**agents_task, "agent": "another-agent"}
    assert mf.task_button_refusal(app, elsewhere) == "fire_task target belongs to another agent"
    task_store.set_user_agents("user-viewer", [], "user-admin")
    assert mf.task_button_refusal(app, agents_task) == mf.OWNER_MAY_NOT_RUN


def _button(task_id: str) -> str:
    return task_store.canonical_actions_json(
        [{"id": "go", "label": "Go", "type": "fire_task", "task_id": task_id}])
