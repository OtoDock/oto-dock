"""Rules of the task routes (``api/tasks``) and of the definitions they read,
each through the routes or the store over the test database."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.providers import UserContext, get_current_user
from services.scheduler import runner, scheduler, task_fields, task_kinds, task_run
from storage import database as task_store
from storage.automation import db_tasks

ADMIN = UserContext(sub="user-admin", email="admin@test.com", name="Admin", role="admin")


@pytest.fixture
def client(temp_db, monkeypatch):
    from api.tasks import tasks as tasks_api
    from storage.agents import agent_store
    agent_store.create_agent("pa", "PA", created_by="user-admin")
    monkeypatch.setattr(scheduler, "_register_task", lambda task: None)
    app = FastAPI()
    app.include_router(tasks_api.router)

    async def _user():
        return ADMIN
    app.dependency_overrides[get_current_user] = _user
    return TestClient(app)


def _task(task_id: str, task_type: str = task_kinds.SCHEDULED, **kw) -> None:
    fields = {"schedule": None, "run_at": None, "delay_seconds": None, **kw}
    db_tasks.create_dynamic_task(task_id, "pa", task_id, "do it", "cli", task_type,
                                 fields.pop("schedule"), fields.pop("run_at"),
                                 fields.pop("delay_seconds"), 600, "user-admin", scope="agent",
                                 **fields)


def _run(run_id: str, task_id: str, *, session_id: str = "", chat_id: str = "") -> None:
    task_store.create_run(run_id, task_id, "pa", "scheduled", None, "do it", task_type="scheduled")
    task_store.update_run(run_id, started_at="2026-01-01T00:00:00+00:00",
                          session_id=session_id or None, chat_id=chat_id or None)


def test_a_run_listings_total_counts_what_it_lists(client):
    _task("t-a", schedule="0 9 * * *")
    _task("t-b", schedule="0 9 * * *")
    for i in range(3):
        _run(f"run-a{i}", "t-a", session_id="s-a" if i else "")
    _run("run-b0", "t-b")
    for query, want in (("task_id=t-a", 3), ("task_id=t-b", 1), ("session_id=s-a", 2),
                        ("task_id=t-a&session_id=s-a", 2), ("", 4)):
        body = client.get(f"/v1/tasks/runs?audit=true&{query}").json()
        assert (body["total"], len(body["runs"])) == (want, want), query


def test_an_edit_that_leaves_a_clocked_task_untimed_is_refused(client):
    _task("t-cron", schedule="0 9 * * *")
    _task("t-once", task_kinds.ONE_TIME, run_at="2099-01-01T09:00:00+00:00")
    _task("t-trig", task_kinds.TRIGGER)
    for task_id, body in (("t-cron", {"schedule": None}), ("t-once", {"run_at": None})):
        r = client.patch(f"/v1/tasks/{task_id}", json=body)
        assert r.status_code == 400 and "needs a schedule, an interval or a time" in r.json()["detail"]
    assert task_store.get_dynamic_task("t-cron")["schedule"] == "0 9 * * *"
    assert task_store.get_dynamic_task("t-once")["run_at"] == "2099-01-01T09:00:00+00:00"
    # A trigger task has no clock to lose; a switch to another timing goes through.
    assert client.patch("/v1/tasks/t-trig", json={"interval_seconds": None}).status_code == 200
    assert client.patch("/v1/tasks/t-cron", json={"interval_seconds": 3600}).status_code == 200
    assert task_store.get_dynamic_task("t-cron")["interval_seconds"] == 3600


def test_a_task_chat_is_found_by_the_run_its_id_names(client):
    _task("t-chat", schedule="0 9 * * *")
    task_store.create_run("run-unstamped", "t-chat", "pa", "scheduled", None, "do it")
    task_store.create_chat("task-run-unstamped", "task::pa", "pa", source_type="task")
    r = client.get("/v1/tasks/runs/by-chat/task-run-unstamped")
    assert r.status_code == 200 and r.json()["id"] == "run-unstamped"
    # A run of another chat names no task chat of its own.
    task_store.create_run("run-worker", "t-chat", "pa", "manual", None, "do it")
    task_store.update_run("run-worker", chat_id="worker-chat")
    assert client.get("/v1/tasks/runs/by-chat/task-run-worker").status_code == 404
    assert client.get("/v1/tasks/runs/by-chat/task-run-none").status_code == 404


#: A timeout below the bound, a negative one and a day plus one.
_OUTSIDE = (0, -1, task_fields.MAX_TIMEOUT_S + 1)


@pytest.mark.parametrize("timeout", _OUTSIDE)
def test_a_timeout_outside_the_bound_is_refused_in_one_sentence_at_the_task_routes(client, timeout):
    """A run lasts at most a day, the life of its session's credential."""
    day = task_fields.MAX_TIMEOUT_S
    assert day == 24 * 3600
    base = {"name": "n", "agent": "pa", "prompt": "p", "schedule": "0 9 * * *",
            "notification_mode": "none", "scope": "agent"}
    r = client.post("/v1/tasks/scheduled", json={**base, "timeout_seconds": timeout})
    assert r.status_code == 422
    assert [e["msg"] for e in r.json()["detail"]] == [task_fields.TIMEOUT_REFUSED]
    r = client.post("/v1/tasks/one-time", json={**base, "schedule": None, "timeout_seconds": timeout,
                                                "run_at": "2099-01-01T09:00:00+00:00"})
    assert r.status_code == 422
    _task("t-long", schedule="0 9 * * *")
    assert client.patch("/v1/tasks/t-long", json={"timeout_seconds": timeout}).status_code == 422
    assert client.patch("/v1/tasks/t-long", json={"timeout_seconds": day}).status_code == 200
    assert client.patch("/v1/tasks/t-long", json={"timeout_seconds": task_fields.MIN_TIMEOUT_S}).status_code == 200


@pytest.mark.parametrize("timeout", _OUTSIDE)
def test_a_timeout_outside_the_bound_is_refused_at_every_other_door(timeout):
    """The public API, a delegate's spawn, and a template's and a
    blueprint's task (``clean_timeout``) read the one bound."""
    import re

    from pydantic import ValidationError

    from api.public.tasks import NewTask
    from api.tasks.delegation import SpawnDelegateRequest
    doors = (lambda t: NewTask(agent="pa", name="n", prompt="p", timeout_seconds=t),
             lambda t: SpawnDelegateRequest(name="n", prompt="p", surface="task", timeout_seconds=t))
    for door in doors:
        with pytest.raises(ValidationError, match=re.escape(task_fields.TIMEOUT_REFUSED)):
            door(timeout)
        for held in (task_fields.MIN_TIMEOUT_S, task_fields.MAX_TIMEOUT_S):
            assert door(held).timeout_seconds == held
    assert task_fields.clean_timeout(timeout) is None


def test_the_runner_bounds_a_stored_rows_timeout_at_a_day(temp_db, monkeypatch):
    """A row stored before the routes refused a longer timeout runs at most
    a day."""
    from core import placement
    seen: list[int] = []

    class _Run:
        report_keys: tuple = ()

        def __init__(self, run_id, session_id, task, *args, **kwargs):
            seen.append(task.timeout_seconds)

        async def admitted(self):
            return None

        def release(self):
            return None

    async def _local(task, ident):
        return placement.LOCAL

    @contextlib.asynccontextmanager
    async def _slot(*args, **kwargs):
        yield concurrency.Admission(True)
    from core import concurrency
    monkeypatch.setattr(concurrency, "task_slot", _slot)
    monkeypatch.setattr(task_run, "TaskRun", _Run)
    monkeypatch.setattr(runner, "_slot_target_of", _local)
    for timeout in (3 * 24 * 3600, 3600):
        task = scheduler.TaskDefinition(id=f"dyn-long-{timeout}", name="long", agent="pa", prompt="go",
                                        scope="agent", timeout_seconds=timeout)
        asyncio.run(runner._run_task_body(f"run-long-{timeout}", f"s-long-{timeout}", task, "go",
                                          "manual", None, 1))
    assert seen == [task_fields.MAX_TIMEOUT_S, 3600]


def test_a_recurring_continuations_run_count_is_its_rows(temp_db):
    from api.tasks.task_views import _run_count_for
    _task("dyn-watch", task_kinds.CONTINUATION, interval_seconds=600, max_runs=10)
    for _ in range(3):
        task_store.increment_dynamic_task_run_count("dyn-watch")
    task = scheduler._row_to_task(task_store.get_dynamic_task("dyn-watch"))
    assert task.run_count == 3
    assert _run_count_for(task, 0) == 3
    # A row from before the column reads none.
    row = {**task_store.get_dynamic_task("dyn-watch"), "run_count": None}
    assert scheduler._row_to_task(row).run_count == 0
