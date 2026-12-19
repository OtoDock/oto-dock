"""The task rows nothing runs again, at every boot
(``scheduler.remove_leftovers``): a delegate's row that its run's end or its
report's send would have removed. A deleted person's own rows are the
offboarding's boot pass (``test_offboarding_transfer.py``). A delegate and a
judge register no timer, so neither is a warning at a start."""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta, timezone

import startup_jobs
from services.scheduler import scheduler, shared, task_kinds
from storage import database as task_store
from storage.automation import db_tasks
from storage.pg import get_conn


def _row(task_id: str, task_type: str, *, scope: str = "agent", created_by: str | None = None,
         schedule: str | None = None) -> None:
    db_tasks.create_dynamic_task(task_id, "pa", task_id, "do it", "cli", task_type, schedule,
                                 None, None, 600, created_by, scope=scope)


def _later(task_id: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE dynamic_tasks SET created_at=%s WHERE id=%s",
                     ((datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), task_id))
        conn.commit()


def test_the_boot_removes_the_delegate_rows_nothing_runs_again(temp_db):
    _row("dyn-left", task_kinds.DELEGATE)
    _row("dyn-live", task_kinds.DELEGATE)
    task_store.create_run("run-live", "dyn-live", "pa", "manual", None, "go", task_type="delegate")
    _row("dyn-owed", task_kinds.DELEGATE)
    task_store.create_run("run-owed", "dyn-owed", "pa", "manual", None, "go", task_type="delegate")
    db_tasks.end_run("run-owed", "completed", owes_report=True)
    _row("dyn-new", task_kinds.DELEGATE)
    _later("dyn-new")
    _row("t-agent", task_kinds.SCHEDULED, schedule="0 9 * * *")
    _row("t-gone", task_kinds.SCHEDULED, scope="user", created_by="user-gone", schedule="0 9 * * *")
    removed = asyncio.run(scheduler.remove_leftovers(datetime.now(timezone.utc) + timedelta(seconds=1)))
    assert removed == "removed 1 of delegates"
    left = {r["id"] for r in task_store.list_dynamic_tasks()}
    assert left == {"dyn-live", "dyn-owed", "dyn-new", "t-agent", "t-gone"}
    # Nothing left: the boot's line says nothing.
    assert asyncio.run(scheduler.remove_leftovers(datetime.now(timezone.utc))) == ""


def test_the_boot_removes_them_after_the_runs_it_starts():
    steps = inspect.getsource(startup_jobs._boot_continue)
    assert -1 < steps.find("run_recovery.start_pending_runs") < steps.find("scheduler.remove_leftovers")


def test_a_delegate_and_a_judge_register_no_timer_and_warn_of_none(temp_db, monkeypatch, caplog):
    added: list[str] = []

    class _Scheduler:
        def add_job(self, fn, trigger=None, id=None, **kw):
            added.append(id)
    monkeypatch.setattr(scheduler, "_scheduler", _Scheduler())
    with caplog.at_level(logging.WARNING, logger="otodock.scheduler"):
        for kind in (task_kinds.DELEGATE, task_kinds.CHECK, task_kinds.TRIGGER):
            scheduler._register_task(shared.TaskDefinition(id=f"dyn-{kind}", name=kind, agent="pa",
                                                           prompt="go", task_type=kind))
        # A kind that asks for a timer and has none still says so.
        scheduler._register_task(shared.TaskDefinition(id="dyn-bare", name="bare", agent="pa",
                                                       prompt="go", task_type=task_kinds.SCHEDULED))
    assert added == []
    assert [r.getMessage() for r in caplog.records] == [
        "Task dyn-bare has no schedule/run_at/delay_seconds/interval_seconds — skipping"]
