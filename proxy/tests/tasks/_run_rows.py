"""The tests' one way to put a task run's row in a status.

Production code writes a run's status through the store's own statements
(``create_run``, ``open_round``, ``stamp_running``, ``end_run``,
``end_many``, ``reopen_for_person_turn``), and ``update_run`` takes no
status. A test that needs a row in a state those statements would not lead
to from where the test stands (a row ended long ago, a row back to
``pending``) sets it here, then the other columns through ``update_run``.
"""

from typing import Any

from services.scheduler import shared
from storage import database as task_store
from storage.pg import get_conn


def set_status(run_id: str, status: str, **fields: Any) -> None:
    """Write ``status`` on the run, whatever it read, and ``fields``."""
    with get_conn() as conn:
        conn.execute("UPDATE task_runs SET status=%s WHERE id=%s", (status, run_id))
        conn.commit()
    if fields:
        task_store.update_run(run_id, **fields)


def task_of_row(row: dict) -> shared.TaskDefinition:
    """A faked dynamic task row as ``scheduler._row_to_task`` builds it, for a
    test that stands in for the store: a run's end pages by its task's mode
    (``run_end.page_of``), and this one's is ``none``, which pages nobody."""
    return shared.TaskDefinition(id=row["id"], name=row.get("name") or row["id"],
                                 agent=row.get("agent") or "agent-x", prompt=row.get("prompt") or "",
                                 notification_mode="none")


def owed_run(task: shared.TaskDefinition, run_id: str = "", *, chat_id: str = "") -> str:
    """A run of ``task`` that ended owing its report, as a delegated run's
    end leaves it; its id is ``run_id``, else one the task's runs make
    unique. Synchronous."""
    from storage.automation import db_tasks, run_status
    if not run_id:
        with get_conn() as conn:
            n = conn.execute("SELECT count(*) AS n FROM task_runs WHERE task_id = %s",
                             (task.id,)).fetchone()["n"]
        run_id = f"run-{task.id}-{n + 1}"
    task_store.create_run(run_id, task.id, task.agent, "delegate", None, task.prompt or "p",
                          task_type="delegate")
    if chat_id:
        task_store.update_run(run_id, chat_id=chat_id)
    db_tasks.end_run(run_id, run_status.COMPLETED, owes_report=True,
                     completed_at="2026-11-26T10:00:00+00:00")
    return run_id


async def owed_deliver(*args: Any, run_id: str = "", **kw: Any):
    """``delivery._do_deliver`` of a run that owes its report: ``args`` as
    it takes them, the task fourth."""
    import asyncio

    from services.scheduler import delivery
    rid = run_id or await asyncio.to_thread(owed_run, args[3])
    return await delivery._do_deliver(*args, run_id=rid, **kw)


async def owed_result(task: shared.TaskDefinition, *args: Any, run_id: str = "", **kw: Any):
    """``delivery._deliver_task_result`` of a run that owes its report."""
    import asyncio

    from services.scheduler import delivery
    rid = run_id or await asyncio.to_thread(owed_run, task)
    return await delivery._deliver_task_result(task, *args, run_id=rid, **kw)


def sent(run_id: str) -> None:
    """The run's report sent, as a send that went through leaves it (a
    test's stand-in for the sender: the frame retires its one-time row
    then)."""
    from storage.automation import db_tasks
    if run_id:
        db_tasks.report_sent(run_id)
