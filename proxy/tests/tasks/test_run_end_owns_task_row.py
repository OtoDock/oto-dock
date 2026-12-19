"""The run's end owns the one-time task's row, and a failure after the
verdict is a cleanup failure.

A one-time task's ``dynamic_tasks`` row used to be deleted in the run
body's ``finally`` under ``attempt >= max_attempts``: a run cancelled or
failed before admission never reached it (the row stayed, ``fired`` and
inert, listed until someone deleted it), and a task with retries
configured kept its row after a completed or cancelled run (no retry
follows either). The frame ``_run_task`` now retires the row whenever the
run ended without a retry successor (the dedup reservation says so).

After the success path's verdict (``run_end.end``), a raise in the delegate
delivery or the session close used to re-deliver a synthesized "failed",
page "Task failed" and, with retries configured, run the completed task
again. The handler now re-delivers what the success path was delivering,
pages nobody and retries nothing; the completion page goes out before the
delivery so a raise there cannot lose it.

The harness is ``test_run_stream_terminal``'s: the real ``_run_task`` on
``temp_db`` with a fake layer and the builders patched. ``max_attempts``
above one is a config only a test can build (``retry`` is not a column).
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from core.concurrency_scan import Admission
from services.scheduler import run_end, runner, scheduler, shared
from storage import database as task_store
from storage.automation import db_tasks, run_status
from tests.tasks.test_run_stream_terminal import _drive, _Layer, _settle

pytestmark = pytest.mark.asyncio


def _one_time(task_id: str, *, notification_mode: str = "none",
              max_attempts: int = 1, delegated: bool = False,
              delegator_session: str = "") -> shared.TaskDefinition:
    """``delegated``: the run's result goes to a delegator, so its end owes
    a report; ``delegator_session`` is where it goes."""
    callback = {"on_complete_agent": "boss", "on_complete_prompt": "{{output}}"} if delegated else {}
    if delegator_session:
        callback["on_complete_session_id"] = delegator_session
    db_tasks.create_dynamic_task(task_id, "agent-x", "count", "count", "cli", "one_time",
                                 None, None, 0, 600, None, scope="agent",
                                 notification_mode=notification_mode, **callback)
    shared._dynamic_task_ids.add(task_id)
    return shared.TaskDefinition(
        id=task_id, name="count", agent="agent-x", prompt="count", scope="agent",
        notification_mode=notification_mode, delay_seconds=0,
        retry=shared.RetryPolicy(max_attempts=max_attempts, delay_seconds=0), **callback,
    )


class _TerminalLayer(_Layer):
    """A start that registers its own terminal under the id, as a terminal
    round's start does: the run's end closes that one (an inert stand-in no
    chat's reader finds)."""

    async def start_session(self, session_id, agent_cfg):
        from types import SimpleNamespace

        from core.session import interactive_session
        interactive_session._sessions[session_id] = SimpleNamespace(session_id=session_id, chat_id="", alive=False)


def _row_gone(task_id: str) -> bool:
    return (task_store.get_dynamic_task(task_id) is None
            and task_id not in shared._dynamic_task_ids)


@contextlib.asynccontextmanager
async def _parked_slot(session_id, target="", execution_path=None, ring_key=""):
    await asyncio.sleep(3600)
    yield Admission(True)


@pytest.fixture
def notifications(monkeypatch):
    """Every page the runner fires, by title."""
    from services.notifications import notification_manager
    titles: list[str] = []

    async def _record(**kw):
        titles.append(kw.get("title", ""))

    monkeypatch.setattr(notification_manager, "fire_notification", _record)
    return titles


@pytest.fixture
def retries(monkeypatch):
    """The retry hand-offs the handler makes (``_execute_task(attempt + 1)``),
    each reserving the task under a successor's run id as the real one does."""
    calls: list[dict] = []

    async def _record(task, **kw):
        calls.append({"task_id": task.id, **kw})
        shared._active_task_ids[task.id] = f"run-retry-{len(calls)}"
        return f"run-retry-{len(calls)}"

    monkeypatch.setattr(runner, "_execute_task", _record)
    yield calls
    for c in calls:
        shared._active_task_ids.pop(c["task_id"], None)


async def _tick():
    for _ in range(3):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# The one-time task's row
# ---------------------------------------------------------------------------

async def test_a_one_time_task_cancelled_while_parked_loses_its_row(temp_db, monkeypatch):
    from core import concurrency
    run_id, task_id = "run-row1", "t-row1"
    task = _one_time(task_id)
    t, _q = _drive(monkeypatch, _Layer(hold=False), task, run_id, "s-row1")
    monkeypatch.setattr(concurrency, "task_slot", _parked_slot)  # before the body's first step
    await asyncio.sleep(0.1)
    assert await scheduler.cancel_run(run_id)
    with pytest.raises(asyncio.CancelledError):
        await t
    assert temp_db.get_run(run_id)["status"] == run_status.CANCELLED
    assert _row_gone(task_id)
    assert shared._active_task_ids.get(task_id) is None


async def test_a_one_time_task_with_retries_cancelled_mid_flight_loses_its_row(temp_db, monkeypatch):
    run_id, task_id = "run-row2", "t-row2"
    task = _one_time(task_id, max_attempts=3)
    layer = _Layer(hold=True)
    t, q = _drive(monkeypatch, layer, task, run_id, "22222222-2222-4222-8222-22222222row2")
    try:
        await asyncio.wait_for(q.first_text.wait(), 10)
        assert await scheduler.cancel_run(run_id)
        await asyncio.wait_for(t, 10)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert temp_db.get_run(run_id)["status"] == run_status.CANCELLED
    assert _row_gone(task_id)


async def test_a_one_time_task_with_retries_left_to_complete_loses_its_row(temp_db, monkeypatch):
    run_id, task_id = "run-row3", "t-row3"
    task = _one_time(task_id, max_attempts=3)
    t, _q = _drive(monkeypatch, _Layer(hold=False), task, run_id, "33333333-3333-4333-8333-33333333row3")
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert temp_db.get_run(run_id)["status"] == run_status.COMPLETED
    assert _row_gone(task_id)


# ---------------------------------------------------------------------------
# A failure after the verdict
# ---------------------------------------------------------------------------

async def test_a_failure_after_the_verdict_neither_pages_nor_retries(temp_db, monkeypatch, notifications, retries):
    from services.scheduler import interactive
    run_id, task_id = "run-row4", "t-row4"
    task = _one_time(task_id, notification_mode="auto", max_attempts=3)
    closes: list[str] = []

    async def _close_once(session_id):
        closes.append(session_id)
        if len(closes) == 1:
            raise RuntimeError("the PTY close blew up after the verdict")

    monkeypatch.setattr(interactive, "_close_interactive_task_session", _close_once)
    sid = "44444444-4444-4444-8444-44444444row4"
    t, q = _drive(monkeypatch, _TerminalLayer(hold=False), task, run_id, sid)
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
        await _tick()
    finally:
        shared._run_subscribers.pop(run_id, None)
        from core.session import interactive_session
        interactive_session._sessions.pop(sid, None)
    assert len(closes) == 2  # the success path's close raised; the handler's went through
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.COMPLETED and row["error_message"] is None
    assert notifications == ["Task Complete: count"]
    assert retries == []
    assert q.dones() == [({"type": "done", "status": run_status.COMPLETED}, run_status.COMPLETED)]
    assert _row_gone(task_id)


async def test_a_failure_before_the_verdict_still_pages_retries_and_keeps_the_row(temp_db, monkeypatch, notifications, retries):
    run_id, task_id = "run-row5", "t-row5"
    task = _one_time(task_id, notification_mode="auto", max_attempts=2)

    class _DeadOnSpawn(_Layer):
        async def start_session(self, session_id, agent_cfg):
            raise RuntimeError("spawn failed")

    t, q = _drive(monkeypatch, _DeadOnSpawn(hold=False), task, run_id, "55555555-5555-4555-8555-55555555row5")
    try:
        await asyncio.wait_for(t, 20)
        await _tick()
    finally:
        shared._run_subscribers.pop(run_id, None)
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.FAILED and row["error_message"] == "spawn failed"
    assert notifications == ["Task failed: count"]
    assert [c["attempt"] for c in retries] == [2]
    assert q.dones() == [({"type": "done", "status": run_status.FAILED}, run_status.FAILED)]
    # The retry owns the row from here: kept, and the reservation is its.
    assert task_store.get_dynamic_task(task_id) is not None
    assert shared._active_task_ids.get(task_id) == "run-retry-1"
    db_tasks.delete_dynamic_task(task_id)
    shared._dynamic_task_ids.discard(task_id)


async def test_a_delivery_that_raises_after_the_verdict_is_retried_with_the_same_word(temp_db, monkeypatch, notifications, retries):
    from core import background
    from services.scheduler import delivery
    run_id, task_id = "run-row6", "t-row6"
    task = _one_time(task_id, notification_mode="auto", max_attempts=3, delegated=True,
                     delegator_session="s-boss")
    real_read = run_end._read_owed
    reads: list[str] = []
    bodies: list[tuple[str, str]] = []

    def _read_fails_once(rid, shape, task_def):
        reads.append(rid)
        if len(reads) == 1:
            raise RuntimeError("the delivery's read failed")
        return real_read(rid, shape, task_def)

    async def _body(owed, *, run_id, output="", **kw):
        # The send's body: what it delivers, then its transaction.
        bodies.append((owed.shape["status"], output))
        return await asyncio.to_thread(db_tasks.report_sent, run_id)

    monkeypatch.setattr(run_end, "_read_owed", _read_fails_once)
    monkeypatch.setattr(delivery, "finish_report", _body)
    t, _q = _drive(monkeypatch, _Layer(hold=False), task, run_id, "66666666-6666-4666-8666-66666666row6")
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
        await asyncio.gather(*background.running("delivery"))
        await _tick()
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert temp_db.get_run(run_id)["status"] == run_status.COMPLETED
    # The first send raised in its read; the frame's second went through the
    # one sender, with the first's word and output.
    assert reads == [run_id, run_id]
    assert bodies == [(run_status.COMPLETED, "1\n2\n")]
    assert temp_db.get_run(run_id)["report_state"] == db_tasks.REPORT_SENT
    assert notifications == ["Task Complete: count"]  # sent before the delivery, once
    assert retries == []
    assert _row_gone(task_id)


# ---------------------------------------------------------------------------
# What the runner tells the delivery about the run's own end (the delegate
# result's "ended without a report")
# ---------------------------------------------------------------------------
def _recorded_deliveries(monkeypatch) -> list[dict]:
    from services.scheduler import delivery
    seen: list[dict] = []

    async def _record(task_def, final_status, final_output, **kw):
        seen.append({"status": final_status, "output": final_output, **kw})

    monkeypatch.setattr(delivery, "_deliver_task_result", _record)
    return seen


async def test_a_failure_after_the_turn_finished_never_marks_the_report_cut(temp_db, monkeypatch, notifications, retries):
    from services.scheduler import lanes
    run_id, task_id = "run-rm1", "t-rm1"
    task = _one_time(task_id, delegated=True)
    seen = _recorded_deliveries(monkeypatch)

    def _boom(chat_row):
        raise RuntimeError("a read after the turn failed")

    monkeypatch.setattr(lanes, "_post_run_session_action", _boom)
    t, _q = _drive(monkeypatch, _Layer(hold=False), task, run_id, "77777777-7777-4777-8777-777777rm0001")
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
        await _tick()
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert [(d["status"], d["output"], d["cut_short"]) for d in seen] == [
        (run_status.FAILED, "1\n2\n", "")]


async def test_a_turn_the_engine_ends_half_way_is_cut_short(temp_db, monkeypatch, notifications, retries):
    from core.events.common_events import DONE, ERROR, TEXT, CommonEvent
    run_id, task_id = "run-rm2", "t-rm2"
    task = _one_time(task_id, delegated=True)
    seen = _recorded_deliveries(monkeypatch)

    class _ErrorsHalfWay(_Layer):
        async def send_message(self, session_id, prompt, **kw):
            yield CommonEvent(type=TEXT, data={"content": "Now I will run the gates.\n"})
            yield CommonEvent(type=ERROR, data={"message": "Not logged in"})
            yield CommonEvent(type=DONE, data={})

    t, _q = _drive(monkeypatch, _ErrorsHalfWay(hold=False), task, run_id, "77777777-7777-4777-8777-777777rm0002")
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
        await _tick()
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert len(seen) == 1
    assert seen[0]["status"] == run_status.FAILED
    assert seen[0]["cut_short"] == "error"
    # The chat's last row when the turn ended: a later person's row continues the lane.
    assert seen[0]["turn_end_cursor"] > 0


# ---------------------------------------------------------------------------
# The row and the run's owed report: the frame does not retire it while the
# report is owed; it marks it, and the send retires it by the mark
# ---------------------------------------------------------------------------
def _owed_run(task: shared.TaskDefinition, run_id: str) -> None:
    task_store.create_run(run_id, task.id, "agent-x", "delegate", None, "count", task_type="delegate")
    db_tasks.end_run(run_id, run_status.COMPLETED, owes_report=True,
                     completed_at="2026-11-26T10:00:00+00:00")


@pytest.fixture
def deletes(monkeypatch) -> list[str]:
    real = task_store.delete_dynamic_task
    gone: list[str] = []

    def _delete(task_id):
        gone.append(task_id)
        return real(task_id)
    monkeypatch.setattr(task_store, "delete_dynamic_task", _delete)
    return gone


@pytest.mark.parametrize("frame_first", [True, False])
async def test_the_frame_and_the_send_retire_a_one_time_row_once_in_either_order(
        temp_db, deletes, frame_first):
    from services.scheduler import run_end
    run_id, task = f"run-ret-{frame_first}", _one_time(f"t-ret-{frame_first}", delegated=True)
    _owed_run(task, run_id)
    shared._active_task_ids[task.id] = run_id
    shared._running_tasks[run_id] = asyncio.current_task()
    try:
        if frame_first:
            await runner._retire(run_id, task)
            assert deletes == [] and task_store.get_dynamic_task(task.id) is not None
            await run_end._retire_after(db_tasks.report_sent(run_id), task)
        else:
            await run_end._retire_after(db_tasks.report_sent(run_id), task)
            assert deletes == []
            await runner._retire(run_id, task)
    finally:
        shared._running_tasks.pop(run_id, None)
    assert deletes == [task.id] and _row_gone(task.id)


@pytest.mark.parametrize("sent_before_the_frame_ends", [True, False])
async def test_a_retrys_row_is_kept_through_the_first_report(temp_db, deletes,
                                                             sent_before_the_frame_ends):
    """The first attempt failed and a retry re-reserved the task under its
    own run: the first report, sent before or after the first frame ends,
    retires nothing, and the retry runs on the row."""
    from services.scheduler import run_end
    task = _one_time("t-retry-kept", delegated=True, max_attempts=2)
    _owed_run(task, "run-first")
    shared._active_task_ids[task.id] = "run-the-retry"
    try:
        if sent_before_the_frame_ends:
            await run_end._retire_after(db_tasks.report_sent("run-first"), task)
            await runner._retire("run-first", task)
        else:
            await runner._retire("run-first", task)
            await run_end._retire_after(db_tasks.report_sent("run-first"), task)
    finally:
        shared._active_task_ids.pop(task.id, None)
    assert deletes == [] and task_store.get_dynamic_task(task.id) is not None
