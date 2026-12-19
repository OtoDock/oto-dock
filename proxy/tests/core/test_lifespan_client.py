"""What a test's app startup (a lifespan client) reaches on its host: the autouse
``_no_mcp_installs_at_boot`` and ``_no_real_readers_at_boot`` of
``tests/conftest.py``, seen from a real client."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from app import app
from auth import check_call, roles
from auth.security_context import SecurityContext
from core import check_pool, drain
from services.mcp import docker_manager, mcp_venv_bootstrap
from tests._check_reader import read_in_thread


def test_a_lifespan_client_installs_no_mcp_and_starts_no_container(monkeypatch):
    """The real pass builds a venv for every bundled MCP in the checkout before
    the app answers, past the test's timeout on a host with no uv. The real
    bring-up dials the box's container engine. Each of the two is stopped at its
    first step here, so a regression fails this test and builds nothing."""
    # The lifespan's end raises the scheduler's shutdown flag: it comes down
    # with this test.
    monkeypatch.setattr(drain, "_stopping", False)
    reached: list[str] = []

    def _refused(step: str):
        def refuse(*_args, **_kwargs):
            reached.append(step)
            raise RuntimeError(f"{step} reached from a test")
        return refuse

    monkeypatch.setattr(mcp_venv_bootstrap, "find_uv", _refused("the install pass"))
    monkeypatch.setattr(docker_manager, "_warn_foreign_mcp_leftovers", _refused("the docker bring-up"))

    with TestClient(app):
        pass

    assert reached == []


def test_a_boot_and_its_stop_leave_the_suites_reader_of_the_command_check_answering(monkeypatch):
    """A real boot would start the check's reader processes, whose folders
    are not the suite's, and its stop would leave the door with no reader
    for every later test of the process. After a boot and its stop here the
    suite's reader is the one installed, no pool was made, and a call that
    needs a reading gets the check's own answer."""
    monkeypatch.setattr(drain, "_stopping", False)

    with TestClient(app):
        pass

    assert check_pool._reader is read_in_thread and check_pool._pool is None
    call = check_call.Call(
        check_call.ACCESS, SecurityContext(role=roles.EDITOR, username="p", agent="p", is_admin_agent=False),
        tool_name="Bash", tool_input={"command": "ls"})
    assert check_call.needs_reading(call.tool_name, call.tool_input)
    answer = asyncio.run(check_pool.read("a-session", call))
    assert answer.failure == "" and answer.decision is not None


# --- the boot's jobs, seen from a real boot ----------------------------------

#: The tasks a boot starts outside the table, each with its reason. Read off
#: the coroutine each runs (module and qualified name).
_NOT_THE_TABLES = {
    "core.loop_watchdog._tick_loop": "the loop watchdog's tick: its stop clears the watchdog's flag first "
                                     "and then ends the tick, never a fake stall at the stop",
}


def _runs(coro) -> str:
    return f"{coro.cr_frame.f_globals['__name__']}.{coro.cr_code.co_qualname}"


def test_a_boot_starts_each_job_of_its_table_once_and_each_runs_its_function(monkeypatch, temp_db, caplog):
    """The window is the lifespan's start to its yield, every task started
    there recorded by a task factory on the client's loop, whoever started
    it. The jobs of owner ``boot`` are the table's rows whose condition holds
    on this install (not the cloud, no relay, the release check off), each
    once, each running the function the table's golden names; each ran (done
    with no death, or suspended in its own coroutine). Every other task the
    window started is named with its reason. ``/health`` answers from the
    first pass of the ``health-sample`` job. At the lifespan's end, on the
    client's own loop, no job of the boot is left."""
    import asyncio
    import contextlib
    import inspect
    import json
    import logging
    from pathlib import Path

    import config
    import startup_jobs
    from core import background
    from services.billing import license_check_worker, relay_client
    from services.infra import health_parts

    monkeypatch.setattr(drain, "_stopping", False)
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(license_check_worker.config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(relay_client, "is_available", lambda: False)
    monkeypatch.setattr(config, "RELEASE_CHECK_ENABLED", False)
    monkeypatch.setattr(health_parts, "_db_answered_at", None)
    golden = Path(__file__).resolve().parents[1] / "fixtures/characterization/golden/startup/boot-jobs.json"
    table = {row["name"]: row["runs"] for row in json.loads(golden.read_text(encoding="utf-8"))}
    off = {"license-check", "release-check"}

    started: list[tuple[asyncio.Task, str]] = []
    window = {"open": False}
    left_at_the_end: list[list[str]] = []
    real = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def watched(a):
        loop = asyncio.get_running_loop()
        prior = loop.get_task_factory()

        def factory(lp, coro, **kw):
            task = prior(lp, coro, **kw) if prior is not None else asyncio.Task(coro, loop=lp, **kw)
            if window["open"]:
                started.append((task, _runs(coro) if inspect.iscoroutine(coro) else repr(coro)))
            return task
        loop.set_task_factory(factory)
        window["open"] = True
        try:
            async with real(a) as state:
                window["open"] = False
                yield state
            left_at_the_end.append([t.get_name() for t in background.running(startup_jobs.OWNER)])
        finally:
            loop.set_task_factory(prior)
    monkeypatch.setattr(app.router, "lifespan_context", watched)

    def state_of_the_boot_jobs():
        """On the client's loop: each boot job's name, function and whether
        it has run its first step, and the names left running."""
        rows = []
        for task, runs in started:
            name = task.get_name()
            if not name.startswith(f"{startup_jobs.OWNER}:"):
                continue
            ran = task.done() or inspect.getcoroutinestate(task.get_coro()) == inspect.CORO_SUSPENDED
            died = task.done() and not task.cancelled() and task.exception() is not None
            rows.append((name.split(":", 1)[1], runs, ran, died))
        return rows

    with caplog.at_level(logging.INFO), TestClient(app) as client:
        for _ in range(100):
            rows = client.portal.call(state_of_the_boot_jobs)
            sampled = client.portal.call(lambda: health_parts._db_answered_at is not None)
            if sampled and all(ran for _n, _r, ran, _d in rows):
                break
            client.portal.call(asyncio.sleep, 0.05)
        health = client.get("/health")
        others = sorted({runs for task, runs in started
                         if not task.get_name().startswith(f"{startup_jobs.OWNER}:")})
    names = [name for name, _r, _ran, _d in rows]
    assert sorted(names) == sorted(set(table) - off) and len(names) == len(set(names))
    assert {name: runs for name, runs, _ran, _d in rows} == {n: r for n, r in table.items() if n not in off}
    assert [name for name, _r, ran, died in rows if not ran or died] == []
    assert "died" not in " ".join(r.getMessage() for r in caplog.records if r.name == "otodock.background")
    assert others == sorted(_NOT_THE_TABLES), others
    assert sampled, "the health-sample job never answered for the database"
    assert health.status_code == 200 and health.json()["parts"]["database"] == "ok"
    assert isinstance(health.json()["ready"], bool)
    assert left_at_the_end == [[]]


def test_the_boot_waits_for_the_settle_and_its_raise_stops_nothing(monkeypatch, temp_db):
    """The settle holds until the services step starts its jobs, or 1 s: a boot
    that waits for it records it first."""
    import threading

    import startup_jobs
    from services.remote import chat_move
    seen: list[str] = []
    reached = threading.Event()

    def settle():
        reached.wait(1.0)
        seen.append("settle")
        raise RuntimeError("the store is slow")
    real_start = startup_jobs.start

    def start(phase):
        if phase == startup_jobs.SERVICES:
            seen.append("the services step's jobs")
            reached.set()
        return real_start(phase)
    monkeypatch.setattr(drain, "_stopping", False)
    monkeypatch.setattr(chat_move, "settle_at_start", settle)
    monkeypatch.setattr(startup_jobs, "start", start)
    with TestClient(app) as client:
        code = client.get("/health").status_code
    assert seen == ["settle", "the services step's jobs"] and code == 200
