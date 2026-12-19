"""A parked run waits for its machine up to the machine's day
(``run_recovery._waits_on``, ``services/remote/away_day.py``): past its 30
minutes it keeps waiting while its machine is away, bounded by its task's
own timeout from its start; a machine that is there but did not report the
session, or one past its day, fails it as before."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from services.scheduler import (
    continue_pass,
    cut_turns,
    run_end,
    run_recovery,
    stranded_runs,
)
from storage import database as task_store
from tests._away_rig import ago, machine, machines_there
from tests.tasks._run_rows import set_status

AGENT = "pa"


@pytest.fixture
def there(temp_db, monkeypatch):
    """The machines that are there; every other one is away."""
    return machines_there(monkeypatch)


@pytest.fixture
def parked(there, monkeypatch):
    """A parked run past its 30 minutes, the sweep's other steps quiet."""
    failed: list[tuple[str, str]] = []

    async def _fail(run_id, chat_id, reason, **kw):
        failed.append((run_id, reason))

    async def _quiet(*a, **kw):
        return 0
    monkeypatch.setattr(run_recovery, "_fail_and_report", _fail)
    for owner, name in ((cut_turns, "tell_waiting"), (run_end, "tick"), (stranded_runs, "sweep"),
                        (continue_pass, "sweep")):
        monkeypatch.setattr(owner, name, _quiet)

    def _park(mid: str, *, timeout_s: int = 86400, started_hours: float = 2) -> dict:
        task_store.create_dynamic_task("task-long", AGENT, "Long", "p", "cli", "one_time", None,
                                       None, None, timeout_s, "user-admin")
        task_store.create_run("run-p", "task-long", AGENT, "manual", None, "do it")
        set_status("run-p", status="running", started_at=ago(started_hours))
        rec = {"run_id": "run-p", "chat_id": "c-p", "machine_id": mid, "agent": AGENT,
               "deadline": 0.0}
        run_recovery._parked["sid-p"] = rec
        return rec
    yield SimpleNamespace(failed=failed, park=_park)
    run_recovery._parked.pop("sid-p", None)


def test_a_parked_run_waits_past_its_half_hour_while_its_machine_is_away(parked):
    rec = parked.park(machine(seen_hours=2))
    asyncio.run(run_recovery.sweep_expired())
    left = rec["deadline"] - time.monotonic()
    assert parked.failed == [] and run_recovery._parked["sid-p"] is rec
    assert 21 * 3600 < left < 22 * 3600              # its machine's day, 22 hours on


def test_a_parked_run_waits_no_longer_than_its_tasks_timeout(parked):
    rec = parked.park(machine(seen_hours=2), timeout_s=3 * 3600, started_hours=2)
    asyncio.run(run_recovery.sweep_expired())
    assert parked.failed == [] and 0.9 * 3600 < rec["deadline"] - time.monotonic() < 3600


@pytest.mark.parametrize("case", ["there", "past its day"])
def test_a_parked_run_fails_when_its_machine_is_there_or_past_its_day(parked, there, case):
    mid = machine(seen_hours=2 if case == "there" else 25)
    if case == "there":
        there.add(mid)
    parked.park(mid)
    asyncio.run(run_recovery.sweep_expired())
    assert parked.failed == [("run-p", run_recovery.RUN_MACHINE_NOT_BACK)]
    assert "sid-p" not in run_recovery._parked
