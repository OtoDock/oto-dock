"""One answer to "the platform is going down": ``core.drain.stopping()``.

It rises at the stop signal. From there a cancel nobody asked for leaves a
run for the boot, a start that fails is left for the boot (but a failure a
person or a rule made), a pending run the platform ended with a reason ends
with it, and no app step starts while the platform holds new work.
"""

from __future__ import annotations

import contextlib

import pytest

from core import drain, placement
from services.apps import app_handlers
from services.scheduler import interactive, lanes, runner, shared, task_run
from storage import database as task_store
from storage.automation import run_status

pytestmark = pytest.mark.usefixtures("temp_db")


def _run(run_id: str = "run-sig") -> task_run.TaskRun:
    task_store.create_run(run_id, "task-sig", "agent-x", "manual", None, "go")
    task = shared.TaskDefinition(id="task-sig", name="Go", agent="agent-x", prompt="go",
                                 scope="agent", notification_mode="none")
    return task_run.TaskRun(run_id, "s-sig", task, "go", "manual", None, 1, None, None, "")


@pytest.fixture
def stopping(monkeypatch):
    monkeypatch.setattr(drain, "_stopping", True)


class TestAStartTheStopCut:
    def test_a_link_error_under_the_stop_is_left_for_the_boot(self, stopping):
        assert _run().cut_by_the_stop(RuntimeError("Satellite is not connected"))

    def test_before_the_stop_a_failure_fails(self):
        assert not _run().cut_by_the_stop(RuntimeError("Satellite is not connected"))

    @pytest.mark.parametrize("error", [
        lanes.LaneNotStarted("busy"),
        placement.PlacementRefused("no machine"),
        interactive._InteractiveSessionDied("closed", had_viewer=True),
    ])
    def test_a_refusal_or_a_persons_close_ends_as_it_would(self, stopping, error):
        assert not _run().cut_by_the_stop(error)

    def test_a_failure_after_the_verdict_ends_as_it_would(self, stopping):
        run = _run()
        run.row_ended = True
        assert not run.cut_by_the_stop(RuntimeError("delivery"))

    @pytest.mark.asyncio
    async def test_the_runs_frame_leaves_it_live_for_the_boot_and_tries_it_no_more(
            self, stopping, monkeypatch):
        from core import concurrency
        from core.config import task_config_builder

        @contextlib.asynccontextmanager
        async def _instant_slot(session_id, target="", execution_path=None, ring_key=""):
            yield concurrency.Admission(True)

        async def _local(task, ident):
            return "local"

        async def _start_meets_the_stop(self):
            raise RuntimeError("Satellite is not connected")

        retried: list[dict] = []

        async def _retry(task, **kw):
            retried.append(kw)
            return "run-again"

        monkeypatch.setattr(concurrency, "task_slot", _instant_slot)
        monkeypatch.setattr(task_config_builder, "resolve_task_identity",
                            lambda *a, **k: task_config_builder.TaskIdentity("", "manager", "agent", None))
        monkeypatch.setattr(runner, "_slot_target_of", _local)
        monkeypatch.setattr(task_run.TaskRun, "admitted", _start_meets_the_stop)
        monkeypatch.setattr(runner, "_execute_task", _retry)
        task_store.create_run("run-cut", "task-sig", "agent-x", "manual", None, "go")
        task = shared.TaskDefinition(id="task-sig", name="Go", agent="agent-x", prompt="go",
                                     scope="agent", notification_mode="none",
                                     retry=shared.RetryPolicy(max_attempts=3, delay_seconds=0))
        try:
            await runner._run_task_body("run-cut", "s-sig", task, "go", "manual", None, 1)
            left = "run-cut" in shared._left_for_reopen
        finally:
            shared._left_for_reopen.discard("run-cut")
        assert left
        assert task_store.get_run("run-cut")["status"] == run_status.PENDING
        assert retried == []


class TestACancelUnderTheStop:
    def test_a_cancel_nobody_asked_for_leaves_the_run(self, stopping):
        assert _run().leave_for_recovery()

    def test_before_the_stop_it_does_not(self):
        assert not _run().leave_for_recovery()

    @pytest.mark.asyncio
    async def test_a_pending_run_the_platform_ended_with_a_reason_ends_with_it(self, stopping):
        _run("run-pend")
        shared._platform_interrupts["run-pend"] = "offboarded"
        try:
            await runner._end_unstamped("run-pend")
        finally:
            shared._platform_interrupts.pop("run-pend", None)
        row = task_store.get_run("run-pend")
        assert (row["status"], row["error_message"]) == (run_status.FAILED, "offboarded")

    @pytest.mark.asyncio
    async def test_a_pending_run_nobody_ended_stays_for_the_boot(self, stopping):
        _run("run-wait")
        await runner._end_unstamped("run-wait")
        assert task_store.get_run("run-wait")["status"] == run_status.PENDING


class TestAppStepsUnderAHold:
    def test_a_held_platform_starts_no_drain(self, monkeypatch):
        monkeypatch.setattr(app_handlers.platform_drain, "holding", lambda: True)
        app_handlers.schedule_drain("app-held")
        assert not app_handlers.draining("app-held")

    @pytest.mark.asyncio
    async def test_a_held_platform_claims_no_due_row(self, monkeypatch):
        monkeypatch.setattr(app_handlers.platform_drain, "holding", lambda: True)
        claimed = []
        monkeypatch.setattr(app_handlers.deliveries, "claim_next", lambda *a, **k: claimed.append(a))
        assert await app_handlers.drain("app-held") == 0
        assert claimed == []


def test_the_two_later_flags_are_gone():
    """Nothing but the drain says the platform is going down."""
    from core.events import stream_pump
    assert not hasattr(shared, "_shutting_down")
    assert not hasattr(stream_pump, "_platform_ending")
    assert not hasattr(stream_pump, "note_platform_ending")
