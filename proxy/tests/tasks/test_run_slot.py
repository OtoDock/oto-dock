"""A task run and its slot's wait (``core.concurrency.task_slot``): the wait is
the admin's bound (``OTODOCK_TASK_WAIT_MINUTES``), never the run's own time
limit; a wait past it ends the run as refused, through the run's own failure
path; a compute machine that stayed away leaves the decision to the run's
build.

Run: env TEST_DATABASE_URL=... venv/bin/python -m pytest tests/tasks/test_run_slot.py -q
"""

import contextlib

import pytest

import config
from core import concurrency, concurrency_scan
from services.scheduler import runner, shared, task_run
from storage.automation import run_status
from tests._compute import serve

pytestmark = pytest.mark.asyncio


def _task(task_id: str, timeout: int = 30) -> shared.TaskDefinition:
    return shared.TaskDefinition(id=task_id, name="q", agent="agent-x", prompt="p", scope="agent",
                                 notification_mode="none", timeout_seconds=timeout)


def _slot(admission, seen: list):
    @contextlib.asynccontextmanager
    async def _task_slot(session_id, target="", execution_path=None, ring_key=""):
        seen.append(session_id)
        yield admission
    return _task_slot


def _wire(monkeypatch, admission, seen: list) -> None:
    from core.config import task_config_builder
    from services.remote import remote_status
    monkeypatch.setattr(concurrency, "task_slot", _slot(admission, seen))
    monkeypatch.setattr(task_config_builder, "resolve_task_identity",
                        lambda *a, **k: task_config_builder.TaskIdentity("", "manager", "agent", None))
    monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
    serve(monkeypatch)


async def _run(run_id: str, task: shared.TaskDefinition, temp_db) -> dict:
    temp_db.create_run(run_id, task.id, task.agent, "schedule", None, task.prompt, "scheduled", task.scope, None)
    shared._active_task_ids[task.id] = run_id
    await runner._run_task(run_id, f"sess-{run_id}", task, task.prompt, "scheduled", None, 1)
    return temp_db.get_run(run_id)


async def _bound_seen(temp_db, monkeypatch, run_id: str) -> list:
    """The bound the run's real slot asks admission for."""
    from core.config import task_config_builder
    from services.remote import remote_status
    seen: list = []

    async def acquire(*_a, wait_s=None, **_k):
        seen.append(wait_s)
        return concurrency_scan._DENY_WAITED
    monkeypatch.setattr(concurrency, "acquire", acquire)
    monkeypatch.setattr(task_config_builder, "resolve_task_identity",
                        lambda *a, **k: task_config_builder.TaskIdentity("", "manager", "agent", None))
    monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
    serve(monkeypatch)
    await _run(run_id, _task(run_id.replace("run", "t"), timeout=30), temp_db)
    return seen


async def test_the_wait_is_the_admins_bound_never_the_runs_time_limit(temp_db, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_TASK_WAIT_MINUTES", 1440)
    assert await _bound_seen(temp_db, monkeypatch, "run-slot1") == [1440 * 60.0]


async def test_no_bound_is_set_at_zero(temp_db, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_TASK_WAIT_MINUTES", 0)
    assert await _bound_seen(temp_db, monkeypatch, "run-slot2") == [None]


async def test_a_run_that_waited_too_long_ends_as_refused(temp_db, monkeypatch):
    seen: list = []
    _wire(monkeypatch, concurrency_scan._DENY_WAITED, seen)
    started: list = []
    monkeypatch.setattr(task_run.TaskRun, "admitted", lambda self: started.append(1))
    run = await _run("run-slot3", _task("t-slot3"), temp_db)
    assert run["status"] == run_status.FAILED
    assert run["error_message"] == concurrency_scan._DENY_WAITED.user_message
    assert started == []


async def test_a_run_whose_machine_left_goes_on_to_its_build(temp_db, monkeypatch):
    seen: list = []
    _wire(monkeypatch, concurrency.Admission(False, "no_compute", "none"), seen)
    started: list = []

    async def admitted(self):
        started.append(self.run_id)
    monkeypatch.setattr(task_run.TaskRun, "admitted", admitted)
    await _run("run-slot4", _task("t-slot4"), temp_db)
    assert started == ["run-slot4"]


async def test_a_slot_that_waited_too_long_releases_nothing(monkeypatch):
    """The id holds no slot: a release by it would free another holder's."""
    released: list = []
    monkeypatch.setattr(concurrency, "release", released.append)

    async def acquire(*_a, **_k):
        return concurrency_scan._DENY_WAITED
    monkeypatch.setattr(concurrency, "acquire", acquire)
    async with concurrency.task_slot("held-elsewhere") as admission:
        assert admission.reason == concurrency_scan.BUSY_WAITED
    assert released == []


async def test_the_retake_inside_a_run_ends_it_at_the_bound(monkeypatch):
    """A round that closed its lane's session to change its model takes the slot
    back by the same bound, and a wait past it ends the run."""
    from core.session import chat_rebuild, session_manager
    from services.scheduler import lanes

    async def acquire(*_a, **_k):
        return concurrency_scan._DENY_WAITED

    async def close_chat_session(*_a, **_k):
        return True
    monkeypatch.setattr(concurrency, "acquire", acquire)
    monkeypatch.setattr(chat_rebuild, "close_chat_session", close_chat_session)
    monkeypatch.setattr(session_manager, "find_layer_for_session", lambda _sid: None)
    with pytest.raises(concurrency_scan.SlotWaited):
        await lanes._close_for_model_change("sid-lane", "run-1", slot_target="local", retake=True)



async def test_a_build_on_another_box_takes_its_slot_again_by_the_bound(monkeypatch):
    """The build put the run on another box than the one its slot waited on:
    the slot moves there by the admin's bound, and a wait past it ends the
    run as refused with the sentence."""
    from types import SimpleNamespace

    from core import placement
    from core.config import task_config_builder
    from storage import database as task_store
    released: list = []
    bounds: list = []

    async def build(*_a, **_k):
        return SimpleNamespace(execution_path="claude-code-cli", mcp_config_path="", security_context=None)

    async def acquire(*_a, **kw):
        bounds.append(kw.get("wait_s"))
        return concurrency_scan._DENY_WAITED
    monkeypatch.setattr(task_config_builder, "build_task_agent_config", build)
    monkeypatch.setattr(task_store, "get_chat", lambda _cid: {})
    monkeypatch.setattr(task_run.TaskRun, "_built_on", lambda self: SimpleNamespace(machine_id="box-2"))
    monkeypatch.setattr(placement, "runs_on", lambda _target, _machine: False)
    monkeypatch.setattr(concurrency, "release", released.append)
    monkeypatch.setattr(concurrency, "acquire", acquire)
    run = task_run.TaskRun("run-part", "sid-part", _task("t-part"), "go", "scheduled", None, 1, None, None, "")
    with pytest.raises(concurrency_scan.SlotWaited) as refused:
        await run._build_config()
    assert str(refused.value) == concurrency_scan._DENY_WAITED.user_message
    assert released == ["sid-part"] and bounds == [concurrency_scan.task_wait_s()]

class _PastTheDoor(Exception):
    pass


async def test_a_judge_and_a_wrapup_pass_a_full_disk(monkeypatch):
    """On a full disk a schedule, a trigger, a one-time run and a delegated
    lane are refused at their start; a check's judge and a call's wrap-up
    finish work under way and go on, as the drain lets them."""
    from core import work_gate
    from core.config import spender
    from services.scheduler import task_kinds
    from storage.files import disk_floor
    monkeypatch.setattr(disk_floor, "full", lambda now=None: True)

    def past(_task):
        raise _PastTheDoor
    monkeypatch.setattr(spender, "run_spender", past)
    refused, passed = [], []
    for kind in (task_kinds.SCHEDULED, task_kinds.ONE_TIME, task_kinds.TRIGGER, task_kinds.DELEGATE,
                 task_kinds.CHECK, task_kinds.WRAPUP):
        task = _task(f"t-{kind}")
        task.task_type = kind
        try:
            assert await runner._limit_refusal(task) == work_gate.DISK_FULL
            refused.append(kind)
        except _PastTheDoor:
            passed.append(kind)
    assert passed == [task_kinds.CHECK, task_kinds.WRAPUP]
    assert len(refused) == 4
