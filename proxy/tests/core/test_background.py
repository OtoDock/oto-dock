"""Background tasks (core/background.py): tracked until done, a death logged
under its owner, ended at the stop by each job's ``at_stop``, one registry per
loop, a thread's hand-over; and every task the proxy starts goes through the
starter, or is kept by its shape or by a reason ``_KEPT`` names."""

from __future__ import annotations

import ast
import asyncio
import gc
import logging
import re
import time
from pathlib import Path

import pytest

from core import background


@pytest.fixture(autouse=True)
def _empty_registry():
    background._registries.clear()
    background.unbind_loop()
    yield
    background._registries.clear()
    background.unbind_loop()


def _all_tracked() -> int:
    return sum(len(reg.tasks) for reg in background._registries.values())


def test_a_finished_task_leaves_the_registry():
    async def scenario():
        done = asyncio.Event()

        async def work():
            await done.wait()
            return 7

        task = background.spawn(work(), name="work", owner="test")
        assert task.get_name() == "test:work"
        assert background.running("test") == [task]
        del task
        gc.collect()
        # The registry is the only strong reference: the task survives.
        assert len(background.running()) == 1
        done.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return background.running(), _all_tracked()

    still, kept = asyncio.run(scenario())
    assert still == [] and kept == 0


def test_a_task_that_dies_is_logged_with_its_owner_and_name(caplog):
    caplog.set_level(logging.ERROR, logger="otodock.background")

    async def scenario():
        async def boom():
            raise RuntimeError("the reason")

        background.spawn(boom(), name="boom", owner="sched")
        for _ in range(3):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    records = [r for r in caplog.records if r.name == "otodock.background"]
    assert len(records) == 1
    assert "sched:boom" in records[0].getMessage()
    assert "the reason" in records[0].getMessage()
    assert records[0].exc_info is not None
    assert _all_tracked() == 0


def test_a_cancelled_task_is_silent(caplog):
    caplog.set_level(logging.DEBUG, logger="otodock.background")

    async def scenario():
        task = background.spawn(asyncio.sleep(30), name="nap", owner="test")
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert [r for r in caplog.records if r.name == "otodock.background"] == []
    assert _all_tracked() == 0


def test_cancel_all_cancels_and_waits_for_the_teardown():
    torn_down: list[str] = []

    async def scenario():
        async def holds():
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(0)
                torn_down.append("holds")

        background.spawn(holds(), name="holds", owner="a")
        background.spawn(holds(), name="holds", owner="b")
        await asyncio.sleep(0)
        n = await background.cancel_all(grace=0.05, timeout=2.0)
        return n, background.running()

    n, left = asyncio.run(scenario())
    assert n == 2 and left == []
    assert torn_down == ["holds", "holds"]


def test_the_grace_lets_a_task_finish_its_work():
    finished: list[str] = []

    async def scenario():
        async def short():
            await asyncio.sleep(0.05)
            finished.append("short")

        background.spawn(short(), name="short", owner="test")
        return await background.cancel_all(grace=2.0, timeout=1.0)

    assert asyncio.run(scenario()) == 0
    assert finished == ["short"]


def test_cancelling_a_watcher_leaves_the_task_it_watches_running():
    # A spawned task waits on a pump it does not own through asyncio.wait:
    # the shutdown cancel ends the watcher, never the pump.
    async def scenario():
        pump = asyncio.ensure_future(asyncio.sleep(30))

        async def watch():
            await asyncio.wait({pump})

        background.spawn(watch(), name="watch", owner="test")
        await asyncio.sleep(0)
        n = await background.cancel_all(grace=0.05, timeout=1.0)
        alive = not pump.done()
        pump.cancel()
        return n, alive

    n, alive = asyncio.run(scenario())
    assert n == 1 and alive


def test_a_loop_callback_may_spawn():
    async def scenario():
        loop = asyncio.get_running_loop()
        ran = asyncio.Event()

        async def work():
            ran.set()

        loop.call_soon(lambda: background.spawn(work(), name="cb", owner="test"))
        await asyncio.wait_for(ran.wait(), 2)

    asyncio.run(scenario())


def test_spawn_off_the_loop_raises():
    async def work():
        pass

    coro = work()
    with pytest.raises(RuntimeError):
        background.spawn(coro, name="x", owner="test")
    coro.close()


def test_a_cancel_job_takes_no_grace_and_a_finish_job_its_grace():
    ended: list[str] = []

    async def scenario():
        async def loop_forever():
            try:
                await asyncio.sleep(30)
            finally:
                ended.append("loop")

        async def short_work():
            await asyncio.sleep(0.2)
            ended.append("work")

        background.spawn(loop_forever(), name="loop", owner="boot", at_stop=background.CANCEL)
        background.spawn(short_work(), name="work", owner="test")
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        began = loop.time()
        n = await background.cancel_all(grace=2.0, timeout=1.0)
        return n, loop.time() - began

    n, took = asyncio.run(scenario())
    # The loop is cancelled at once; the work finishes inside its grace and
    # is not counted as cancelled.
    assert ended == ["loop", "work"]
    assert n == 0 and took < 1.0


def test_a_stop_with_only_cancel_jobs_waits_no_grace():
    async def scenario():
        for i in range(3):
            background.spawn(asyncio.sleep(30), name=f"loop-{i}", owner="boot", at_stop=background.CANCEL)
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        began = loop.time()
        n = await background.cancel_all(grace=2.0, timeout=1.0)
        return n, loop.time() - began, background.running()

    n, took, left = asyncio.run(scenario())
    assert n == 0 and left == [] and took < 0.5


def test_stop_ends_the_named_jobs_in_order_and_goes_on_past_one_that_hangs(caplog):
    caplog.set_level(logging.ERROR, logger="otodock.background")
    order: list[str] = []

    async def scenario():
        async def job(name):
            try:
                await asyncio.sleep(30)
            finally:
                order.append(name)

        async def stubborn():
            while True:
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    order.append("stubborn")
                    await asyncio.sleep(0.3)
                    return

        background.spawn(job("a"), name="a", owner="boot")
        background.spawn(stubborn(), name="b", owner="boot")
        background.spawn(job("c"), name="c", owner="boot")
        await asyncio.sleep(0)
        stopped = await background.stop("boot", "c", "b", "a", "gone", timeout=0.1)
        await asyncio.sleep(0.4)
        return stopped

    stopped = asyncio.run(scenario())
    # The answer names the jobs that ended: b outlived its bound.
    assert stopped == ["c", "a"]
    assert order[:2] == ["c", "stubborn"] and "a" in order
    assert any("boot:b did not stop" in r.getMessage() for r in caplog.records)


def test_stop_returns_only_after_each_job_ended_and_in_order():
    order: list[str] = []

    async def scenario():
        def job(name):
            async def body():
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    order.append(f"{name} cancelled")
                    await asyncio.sleep(0.2)        # a teardown that takes a moment
                    order.append(f"{name} ended")
                    raise
            return body()
        for name in ("first", "second"):
            background.spawn(job(name), name=name, owner="boot", at_stop=background.CANCEL)
        await asyncio.sleep(0)
        stopped = await background.stop("boot", "first", "second", timeout=5.0)
        order.append("stop returned")
        return stopped
    assert asyncio.run(scenario()) == ["first", "second"]
    assert order == ["first cancelled", "first ended", "second cancelled", "second ended", "stop returned"]


def test_with_no_finish_job_the_cancelled_jobs_get_the_whole_bound_for_their_teardown():
    """The stop's tail is bounded at ``grace + timeout`` in all: with no
    ``FINISH`` job alive, a ``CANCEL`` job's teardown gets all of it."""
    async def scenario():
        def slow_teardown(seconds):
            async def body():
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    await asyncio.sleep(seconds)
                    raise
            return body()
        short = background.spawn(slow_teardown(1.6), name="short", owner="boot", at_stop=background.CANCEL)
        long = background.spawn(slow_teardown(30), name="long", owner="boot", at_stop=background.CANCEL)
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        began = loop.time()
        await background.cancel_all(grace=2.0, timeout=1.0)
        seen = (short.done(), long.done(), loop.time() - began)
        long.cancel()
        await asyncio.wait({long})
        return seen

    short_done, long_done, took = asyncio.run(scenario())
    assert short_done and not long_done
    assert 2.9 < took < 3.5


def test_the_tail_keeps_its_bound_with_a_finish_job_beside_a_cancel_job():
    def slow_teardown(seconds):
        async def body():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(seconds)
                raise
        return body()

    async def scenario(work, teardown):
        loop_job = background.spawn(slow_teardown(teardown), name="loop", owner="boot", at_stop=background.CANCEL)
        work_job = background.spawn(asyncio.sleep(work), name="work", owner="x", at_stop=background.FINISH)
        await asyncio.sleep(0)
        began = time.monotonic()
        cut = await background.cancel_all(grace=2.0, timeout=1.0)
        seen = (cut, loop_job.done(), work_job.done(), time.monotonic() - began)
        for t in (loop_job, work_job):
            t.cancel()
        await asyncio.wait({loop_job, work_job}, timeout=1)
        return seen
    # The work ends early: the loop's teardown still gets the rest of the whole bound.
    cut, loop_done, work_done, took = asyncio.run(scenario(0.1, 2.4))
    assert (cut, loop_done, work_done) == (0, True, True) and 2.3 < took < 2.9
    # The work takes its whole grace and the loop never ends: the tail stops at grace + timeout.
    cut, loop_done, work_done, took = asyncio.run(scenario(3600, 30))
    assert (cut, loop_done) == (1, False) and 2.9 < took < 3.5


def test_a_cancel_job_that_ended_leaves_the_registry_and_the_cancel_set():
    async def scenario():
        task = background.spawn(asyncio.sleep(0), name="once", owner="boot", at_stop=background.CANCEL)
        await task
        await asyncio.sleep(0)
        reg = background._registries[asyncio.get_running_loop()]
        return task in reg.tasks, task in reg.cancel_at_stop

    assert asyncio.run(scenario()) == (False, False)


def test_a_thread_hands_work_to_the_bound_loop_and_hears_whether_it_did():
    import threading

    ran: list[str] = []

    async def scenario():
        answers: dict[str, bool] = {}
        done = asyncio.Event()

        async def work():
            ran.append(threading.current_thread().name)
            done.set()

        def from_thread():
            answers["before_bind"] = background.spawn_from_thread(work, name="w", owner="test")

        t = threading.Thread(target=from_thread)
        t.start()
        t.join()
        background.bind_loop()

        def from_thread_bound():
            answers["bound"] = background.spawn_from_thread(work, name="w", owner="test")

        t = threading.Thread(target=from_thread_bound, name="worker")
        t.start()
        t.join()
        await asyncio.wait_for(done.wait(), 2)
        # On the loop's own thread the task starts at once.
        answers["on_loop"] = background.spawn_from_thread(work, name="w2", owner="test")
        started_at_once = bool(background.live("test", "w2"))
        await asyncio.sleep(0)
        return answers, started_at_once

    answers, started_at_once = asyncio.run(scenario())
    assert answers == {"before_bind": False, "bound": True, "on_loop": True}
    assert started_at_once
    # The work ran on the loop's thread, never on the worker's.
    assert ran and all(name != "worker" for name in ran)


def test_a_hop_after_the_loop_closed_answers_false_and_makes_no_coroutine():
    made: list[int] = []

    async def work():
        pass

    def factory():
        made.append(1)
        return work()

    async def bind():
        background.bind_loop()

    loop = asyncio.new_event_loop()
    loop.run_until_complete(bind())
    assert background.bound_loop() is loop
    loop.close()
    assert background.bound_loop() is None
    assert background.spawn_from_thread(factory, name="w", owner="test") is False
    assert made == []


def test_each_loop_keeps_its_own_registry():
    import threading

    second: dict[str, object] = {}
    ready = threading.Event()
    release = threading.Event()

    def other_loop():
        async def run():
            task = background.spawn(asyncio.sleep(30), name="other", owner="test", at_stop=background.CANCEL)
            second["loop"] = asyncio.get_running_loop()
            ready.set()
            await asyncio.to_thread(release.wait, 5)
            second["alive"] = not task.done()
            task.cancel()
            await asyncio.wait({task})
        asyncio.run(run())

    t = threading.Thread(target=other_loop)
    t.start()
    ready.wait(2)
    try:
        async def scenario():
            mine = background.spawn(asyncio.sleep(30), name="mine", owner="test", at_stop=background.CANCEL)
            await asyncio.sleep(0)
            seen = [task.get_name() for task in background.running("test")]
            n = await background.cancel_all(grace=0.1, timeout=0.5)
            return seen, n, mine.cancelled()
        seen, n, mine_cancelled = asyncio.run(scenario())
    finally:
        release.set()
        t.join(2)
    # This loop never saw the other loop's task, and its stop did not touch it.
    assert seen == ["test:mine"] and mine_cancelled and n == 0
    assert second["loop"] is not None and second["alive"] is True


def test_off_a_loop_running_reads_every_loop():
    async def scenario():
        background.spawn(asyncio.sleep(30), name="kept", owner="test")
        await asyncio.sleep(0)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(scenario())
        assert [t.get_name() for t in background.running("test")] == ["test:kept"]
        for task in background.running("test"):
            task.cancel()
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()
    background.forget_closed_loops()
    assert background._registries == {}


def test_the_shutdown_tail_cancels_the_spawned_tasks(monkeypatch):
    import startup
    import startup_shutdown
    from services.scheduler import run_end
    from storage import pg as pg_pool

    order: list[str] = []
    monkeypatch.setattr(startup_shutdown, "_ARM_EXIT_FAILSAFE", False)

    async def _fake_cancel_all(**kw):
        order.append("background")
        return 0

    monkeypatch.setattr(startup.task_store, "list_orphaned_runs", lambda: [])
    monkeypatch.setattr(run_end, "end_many", lambda exclude_ids=None: 0)
    monkeypatch.setattr(startup.task_store, "mark_orphaned_meetings_failed", lambda: 0)
    monkeypatch.setattr(background, "cancel_all", _fake_cancel_all)
    monkeypatch.setattr(startup.scheduler, "stop", lambda: order.append("scheduler"))
    monkeypatch.setattr(pg_pool, "close_pool", lambda timeout=3.0: order.append("pool"))
    from core.layers.direct import mcp as direct_mcp
    monkeypatch.setattr(direct_mcp, "stop_mcp_thread", lambda join_timeout=2.0: None)

    asyncio.run(startup._shutdown_cleanup(startup.logger))
    # The pumps' flush ran before the tail (``_give_back_first``).
    assert order.index("background") < order.index("pool")


# --- every task start goes through the starter -------------------------------

PROXY = Path(__file__).resolve().parents[2]
_STARTERS = {"create_task", "ensure_future", "run_coroutine_threadsafe"}

# A start kept out of the starter, keyed ``file::function::callable`` with how
# many such starts the function makes and why the starter is not theirs: its
# owner reads its end, it runs on another loop, it is vendored into the paired
# computer's program, or it ends with the call by a shape the rule below does
# not read. A new start beside one of these fails, as does a stale entry.
_KEPT: dict[str, tuple[int, str]] = {
    'api/agents/chats.py::_ActiveMemo.get::job': (1, 'a flight its callers await through a shield: each caller reads its failure'),
    'api/apps/app_actions.py::run_app_actions_batch::_one': (1, 'awaited by the streaming answer as each ends; a reader who leaves mid-stream leaves the rest to end unheld'),
    'api/apps/app_media.py::JudgedFileResponse.__call__::watch': (1, 'kept inside: cancelled before the call returns'),
    'api/duplex/duplex.py::duplex_prewarm::spawn_detached_prewarm': (1, 'a flight its callers await through a shield for 10 s; past that it runs on and nobody reads its failure'),
    'api/hooks/permission.py::_answer_with_keepalive::decision': (1, "shielded from the keepalive's timeouts and cancelled when the request goes; a stream whose body never starts leaves it to its own wait's end"),
    'api/mcp/gateway.py::gateway::client.send': (1, 'polled until it ends and its result is read, or cancelled when the caller left; a cancel of the route itself leaves it to its end'),
    'api/mcp/local_templates.py::_pull_remote_snapshot::_worker': (1, "the pull's workers: each result read, or each cancelled and awaited on any raise"),
    'api/media/wopi_access.py::_Kept.ask::self._read': (1, 'a flight its callers await through a shield: each caller reads its failure'),
    'api/media/wopi_proof.py::_read_keys::_do_read': (1, 'a flight its callers await through a shield: each caller reads its failure'),
    'api/sharing/external.py::share_actions_batch::_one': (1, 'awaited by the streaming answer as each ends; a reader who leaves, or an entry that raises past HTTPException, leaves the rest to end unheld'),
    'core/events/chat_writer.py::submit::_flush': (1, 'drained by the stop after cancel_all: a cancel there would drop what is queued'),
    'core/events/pump_loop.py::PumpLoopMixin.start::self._run': (1, 'the stop flushes each open pump before cancel_all and leaves one its machine replays: a cancel would cut what it writes'),
    'core/events/wake_capture.py::capture_wake_turn::_read_bracket': (1, 'read by the wake while its pump runs; a wake cancelled meanwhile leaves it to the pump, whose end cancels and awaits it'),
    'core/layers/codex/app_server_client.py::AppServerClient._dispatch::self._dispatch_server_request': (1, "vendored into the paired computer's program, standard library only"),
    'core/layers/codex/app_server_client.py::AppServerClient.start::self._drain_stderr': (1, "vendored into the paired computer's program, standard library only"),
    'core/layers/codex/app_server_client.py::AppServerClient.start::self._reader_loop': (1, "vendored into the paired computer's program, standard library only"),
    'core/layers/direct/mcp.py::AgentMCPManager._start_impl::conn.ensure_started': (1, "runs on the Direct layer's own loop, awaited by its owner there"),
    'core/layers/direct/mcp.py::AgentMCPManager.execute_tools::batch': (1, "another loop's future, awaited through a shield; a Stop cancels its calls"),
    'core/layers/direct/mcp.py::MCPServerConnection.start::self._serve': (1, "runs on the Direct layer's own loop, awaited by its owner there"),
    'core/layers/direct/sandbox_program.py::SandboxProgram._begin::self._in_turn': (1, "a step of the program, held until it ends with its failure read, and awaited by the program's close"),
    'core/layers/direct/sandbox_program.py::SandboxProgram.call::self._whole': (1, "one call's piece, awaited by its caller through a shield; the close waits 3 s for it, and a failure after the caller left is read by nobody"),
    'core/loop_watchdog.py::start::_tick_loop': (1, "the stop sets the watchdog's stop flag before it cancels the tick"),
    'core/remote/satellite_connection.py::SatelliteConnectionManager._request_persist::self._persist_flusher': (1, 'drained by the stop after cancel_all: a cancel there would drop what is queued'),
    'core/remote/satellite_file_verbs.py::SatelliteFileVerbsMixin.pull_file_to_path::asyncio.to_thread': (1, 'awaited through a shield, and to its end on one cancel; a second cancel during that wait leaves the open job to its done callback, which closes the handle'),
    'core/remote/satellite_file_verbs.py::SatelliteFileVerbsMixin.pull_file_to_path::file_commit.run': (1, 'awaited through a shield, and to its end on a cancel: every road reads its end'),
    'core/remote/satellite_file_verbs.py::SatelliteFileVerbsMixin.push_file::stop.wait': (1, "kept inside: raced among the push's waits and cancelled in the push's finally"),
    'core/remote/sync/steps.py::whole::steps': (1, 'awaited through a shield, and to its end on a cancel: every road reads its end'),
    'services/agents/offboarding_bindings.py::clear_at_demotion::clear_unmanaged_bindings': (1, 'a flight the demotion awaits through a shield for 15 s; past that it runs on, its failure read only if the offboarding waits for it'),
    'services/agents/offboarding_sessions.py::close_sessions.batch::one': (1, 'the batch waits its bound for each close; one still running past it is held by nothing'),
    'services/apps/app_supervisor.py::_launch::_pump': (1, "its owner waits for its end and cancels it before the stop's cancel"),
    'services/apps/headless_exec.py::_followed_press::asyncio.wait_for': (1, "a press's call: its answer read, or handed to the press's job, which awaits it; cancelled on a raise while it waits, but not on a cancel at the pool lock"),
    'services/billing/relay_client.py::_RelayIdentity.get::self._refresh': (1, 'a flight its callers await through a shield: each caller reads its failure'),
    'services/community/community_agent_updater.py::_push::file_bookkeeping.push_file_write': (1, 'a config write a worker thread hands to the loop its update runs on (a test runs its own), not the bound one; nothing reads its end'),
    'services/containers/door.py::_forwarded::client.send': (1, 'polled until it ends and its result is read, or dropped when the carrier left'),
    'services/infra/health_parts.py::_sample_disk::asyncio.to_thread': (1, 'awaited through a shield for its bound; a failure is logged at debug, and a slow read runs on while later rounds skip the disk'),
    'services/infra/health_parts.py::sample_once::run_db_fast': (1, 'the sampler reads its failure into its state and warns once'),
    'services/mcp/dynamic_context.py::_resolve_manifest_blocks::coro': (1, 'kept inside: a member of a list the call gathers'),
    'services/mcp/mcp_sync.py::_await_plan::watch.changed.wait': (1, "a wait on the watch's event, cancelled in its function's finally"),
    'services/mcp/mcp_sync.py::sync_mcps_for_session::cm.send_command': (1, "the install's ack: read when the plan ends, or handed to the plan's tail, which awaits it; cancelled otherwise"),
    'services/meetings/meeting_failure.py::_notify_meeting_failed::_produce_failure': (1, "a turn's producer handed to its pump, which awaits it"),
    'services/meetings/meeting_orchestrator.py::_start_meeting_claimed::meeting_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'services/notifications/notification_manager.py::_install_id_async::_read': (1, 'a flight its callers await through a shield: each caller reads its failure'),
    'services/oauth/oauth_refresh_worker.py::_refresh_candidate::_under_lock': (1, 'shielded so a cancelled caller leaves the refresh whole; its callers log its failure and the stop waits for it'),
    'services/phone/phone_config.py::classifier_credentials::_mint_bounded': (1, 'a flight its callers await through a shield; the mint logs its own failure and answers empty credentials'),
    'services/remote/chat_reload.py::_arm._waiter::run_db': (1, "shielded so a person's Stop clears the row once it is written, and awaited on that road; a waiter replaced, moved or cut by the stop leaves it to end unawaited"),
    'services/scheduler/lanes.py::_run_echo_turn_pumped::_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'services/scheduler/run_readopt.py::_recover_session_turn::_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'services/scheduler/runner.py::_launch_run::_run_task': (1, "a run handed to the scheduler's running set, which its shutdown awaits"),
    'services/scheduler/task_run.py::TaskRun._drive_turn::task_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'startup_sweeps.py::run_sweep_items::_one': (1, 'kept inside: a member of a list the tick gathers'),
    'ws/audio.py::_Dictation.run::self.ws.receive': (1, 'a receive raced by a shielded wait and taken up at the next tick of the call'),
    'ws/audio.py::ws_audio_tts_handler::_pump': (1, "the speech socket's pump: awaited when the text ends, else cancelled and awaited when the socket closes"),
    'ws/dashboard.py::DashboardConnection.run::asyncio.sleep': (1, "raced in the connection's wait each round, the unfinished ones cancelled and gathered; a cancel of the connection during the wait leaves them running"),
    'ws/dashboard.py::DashboardConnection.run::self._receive_client_text': (1, "raced in the connection's wait each round, the unfinished ones cancelled and gathered; a cancel of the connection during the wait leaves them running"),
    'ws/dashboard.py::DashboardConnection.run::self.live_queue.get': (1, "raced in the connection's wait each round, the unfinished ones cancelled and gathered; a cancel of the connection during the wait leaves them running"),
    'ws/dashboard.py::DashboardConnection.run::self.notify_queue.get': (1, "raced in the connection's wait each round, the unfinished ones cancelled and gathered; a cancel of the connection during the wait leaves them running"),
    'ws/dashboard_chat_stream.py::ChatStreamMixin._start_new_stream::_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'ws/dashboard_chat_stream.py::ChatStreamMixin._stream_via_pump::self._receive_client_text': (1, "raced with the stream's other reads: read when done, else cancelled and gathered at the stream's end"),
    'ws/dashboard_chat_stream.py::ChatStreamMixin._stream_via_pump::self.live_queue.get': (1, "raced with the stream's other reads: read when done, else cancelled and gathered at the stream's end"),
    'ws/dashboard_chat_stream.py::ChatStreamMixin._stream_via_pump::self.notify_queue.get': (1, "raced with the stream's other reads: read when done, else cancelled and gathered at the stream's end"),
    'ws/dashboard_chat_stream.py::ChatStreamMixin._stream_via_pump::ws_queue.get': (1, "raced with the stream's other reads: read when done, else cancelled and gathered at the stream's end"),
    'ws/dashboard_chat_support.py::_save_photo_off_loop::asyncio.to_thread': (1, 'awaited through a shield, and to its end on a cancel: every road reads its end'),
    'ws/dashboard_pty.py::_PtyOutbox._start::self._drain': (1, "a viewer's send loop held by its outbox: it ends when its queue is empty, and its owner cancels it at a detach or an eviction"),
    'ws/dashboard_warmup.py::WarmupController._do_warmup::_heartbeat_loop': (1, 'kept inside: handed to the tail, which awaits it before the warm-up ends'),
    'ws/dashboard_warmup.py::WarmupController._do_warmup::self._spawn_tail': (1, "the warm-up's tail, held by the connection and awaited only by an auto warm-up; a socket's end leaves it to finish"),
    'ws/dashboard_warmup.py::WarmupController._handle_pre_warmup::build_agent_config': (1, 'a build shielded so the rollback waits for it, awaited in the call'),
    'ws/duplex_attach.py::_run_new_turn::_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'ws/phone.py::_PhoneCall.run_turn::_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'ws/phone_attach.py::_run_call::_engine_turn': (1, 'kept inside: awaited by its starter'),
    'ws/phone_attach.py::_start::_produce': (1, "a turn's producer handed to its pump, which awaits it"),
    'ws/phone_management.py::ws_phone_management_handler::_ping_loop': (1, 'kept inside: a ping loop cancelled when the socket ends'),
}

# The starts that once ran outside the starter, each with its count: each
# stands as a starter call of the same callable in its function, or as a kept
# start.
_ONCE_OUTSIDE_THE_STARTER: dict[str, int] = {
    'api/apps/apps.py::warm_app::_build': 1,
    'api/mcp/community.py::install_community_mcp::_run_catalog_install': 1,
    'api/mcp/community.py::install_community_skill::_run_skill_catalog_install': 1,
    'core/events/input_queue.py::_spawn::coro': 1,
    'core/events/pump_prompts.py::PumpPromptsMixin._ping_needs_input::self._send_ping': 1,
    'core/events/stream_pump.py::_spawn_replay::_replay_stored_wakes': 1,
    'core/layers/cli/remote.py::_stop_turn_in_background::send_stop_turn': 1,
    'core/layers/codex/remote.py::CodexRemoteAdapter._build_state::self._route_notifications': 1,
    'core/layers/codex/remote.py::CodexRemoteAdapter._handoff_bg_subagents::self._supervise_bg_subagent': 1,
    'core/remote/mcp_gateway_push.py::_pass::_machine_tick': 1,
    'core/remote/remote_abort.py::RemoteAbortMixin.abort::self._soft_interrupt_watchdog': 1,
    'core/remote/remote_file_flow.py::pull_through::_repush': 1,
    'core/remote/remote_workspace_sync.py::RemoteWorkspaceSyncMixin._initial_workspace_sync::self._run_deferred_pulls': 1,
    'core/remote/remote_workspace_sync.py::RemoteWorkspaceSyncMixin.run_idle_fingerprint_sweep::self._idle_fingerprint_sync_one': 1,
    'core/remote/satellite_connection.py::SatelliteConnectionManager.deregister::self._expire_grace': 2,
    'core/remote/satellite_connection.py::SatelliteConnectionManager.deregister::self._expire_pty_grace': 1,
    'core/remote/satellite_connection.py::SatelliteConnectionManager.register::self._writer_loop': 1,
    'core/remote/upload_inflight.py::track::coro': 1,
    'core/session/engine_prompts.py::watch::_wait_and_answer': 1,
    'core/session/interactive_queue.py::InteractiveQueueMixin._kick_prompt_queue_post_turn::self._try_drain_prompt_queue': 1,
    'core/session/interactive_session.py::InteractiveSession._start_drainer::self._drain_loop': 1,
    'core/session/warmup_registry.py::_chain_send::_run': 1,
    'services/apps/app_handlers.py::_start_step::_run': 1,
    'services/apps/app_handlers.py::schedule_drain::drain': 1,
    'services/apps/app_supervisor.py::start::_watch': 1,
    'services/apps/headless_exec.py::_ensure_sweeper::_sweep_loop': 1,
    'services/community/community_agent_updater.py::_push::file_bookkeeping.push_file_write': 1,
    'services/community/community_agent_updater.py::apply::_job': 1,
    'services/containers/door_jobs.py::relay::_read': 1,
    'services/engines/pool_acquire.py::schedule_rebalance._spawn::asyncio.to_thread': 1,
    'services/engines/pool_rebind.py::schedule_rebind::asyncio.to_thread': 1,
    'services/mcp/result_files.py::_push::remote_file_flow.push_back': 1,
    'services/mcp/result_files.py::_written::_after_written': 1,
    'services/notifications/file_updates.py::_flush_file_batch::_send_file_updates': 1,
    'services/remote/chat_reload.py::close_when_idle::_close_when_idle': 1,
    'services/scheduler/firing.py::_spawn_spacing_gate::_dispatch_fair': 1,
    'ws/dashboard.py::DashboardConnection._refuse_further_work::input_queue.drop_where': 2,
    'ws/dashboard.py::DashboardConnection.run::self._revalidation_ticker': 1,
    'ws/dashboard_dispatch.py::ClientMessageDispatcher._on_pre_warmup::self._handle_pre_warmup': 1,
    'ws/dashboard_prewarm.py::_schedule_pre_warmup_rollback::_pre_warmup_rollback': 1,
    'ws/duplex.py::ws_duplex_handler::_budget_loop': 1,
    'ws/duplex_attach.py::_start_forward::_forward': 1,
    'ws/phone.py::_PhoneCall._hand_over::self.run_turn': 1,
    'ws/phone.py::_PhoneCall.on_chat::self._run_utterances': 1,
    'ws/phone_attach.py::_start::_forward': 1,
    'ws/phone_attach.py::utterance::_run_steers': 1,
    'ws/phone_attach.py::utterance::_start_or_terminate': 1,
}


def _call_name(func: ast.expr) -> str:
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


# A call whose await ends with every task handed to it; a ``wait`` with a
# timeout returns with them still running.
_WAITERS = {"gather", "wait", "wait_for", "wrap_future"}
# A statement a road may skip: an await inside one is not on every road.
_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Match, ast.ExceptHandler)


def _task_starts(source: str, rel: str) -> tuple[list[str], list[str]]:
    """The starts in ``source`` that are not kept inside by their shape, as
    ``file::function::callable`` keys, and the shapes refused outright. A
    start is kept inside when it is the value of an ``await``, alone or
    handed to a waiter, or when its handle is a local the same function
    awaits that way on every road, with no ``return`` or ``raise`` between
    the start and that await. A ``shield`` or any other call between the
    start and the await keeps nothing: the awaiter may go while the task
    runs on."""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    def function_of(node):
        p = parents.get(node)
        while p is not None and not isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            p = parents.get(p)
        return p

    def qualname(node) -> str:
        names, p = [], parents.get(node)
        while p is not None:
            if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(p.name)
            p = parents.get(p)
        return ".".join(reversed(names)) or "<module>"

    def under_await(node) -> bool:
        p = parents.get(node)
        while p is not None and not isinstance(p, ast.stmt):
            if isinstance(p, ast.Await):
                return True
            p = parents.get(p)
        return False

    def waits_for_all(call: ast.Call) -> bool:
        name = _call_name(call.func)
        if name not in _WAITERS:
            return False
        return not (name == "wait" and any(k.arg == "timeout" for k in call.keywords))

    def awaited_as_is(node) -> bool:
        p, child = parents.get(node), node
        while p is not None:
            if isinstance(p, ast.Await):
                return True
            if not (isinstance(p, (ast.List, ast.Tuple, ast.Set, ast.Starred))
                    or (isinstance(p, ast.Call) and child is not p.func and waits_for_all(p))):
                return False
            p, child = parents.get(p), p
        return False

    def on_every_road(node, fn) -> bool:
        p, child = parents.get(node), node
        while p is not None and p is not fn:
            if isinstance(p, (*_BRANCHES, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                return False
            if isinstance(p, ast.Try) and child in p.orelse:
                return False
            p, child = parents.get(p), p
        return p is fn

    def leaves_before(fn, start, until) -> bool:
        """A ``return`` or a ``raise`` of ``fn`` between the start and the
        await that would keep it (not the statement that holds the await)."""
        lo, hi = (start.lineno, start.col_offset), (until.lineno, until.col_offset)
        return any(isinstance(node, (ast.Return, ast.Raise)) and function_of(node) is fn
                   and lo < (node.lineno, node.col_offset) < hi
                   and not any(sub is until for sub in ast.walk(node)) for node in ast.walk(fn))

    def awaited(fn, name: str, start) -> bool:
        return any(isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load)
                   and awaited_as_is(node) and on_every_road(node, fn) and not leaves_before(fn, start, node)
                   for node in ast.walk(fn))

    def local_holder(call):
        p = parents.get(call)
        while isinstance(p, (ast.List, ast.Tuple, ast.Set, ast.ListComp, ast.SetComp, ast.GeneratorExp,
                             ast.comprehension, ast.Starred)):
            p = parents.get(p)
        if isinstance(p, ast.Assign) and len(p.targets) == 1 and isinstance(p.targets[0], ast.Name):
            return p.targets[0].id
        if isinstance(p, ast.AnnAssign) and isinstance(p.target, ast.Name):
            return p.target.id
        return None

    def kept_inside(call) -> bool:
        fn, name = function_of(call), local_holder(call)
        if fn is None or name is None:
            return False
        if any(isinstance(s, (ast.Global, ast.Nonlocal)) and name in s.names for s in ast.walk(fn)):
            return False
        return awaited(fn, name, call)

    found: list[str] = []
    refused: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "asyncio":
            refused += [f"{rel}:{node.lineno} a starter imported by name ({alias.name})"
                        for alias in node.names if alias.name in _STARTERS]
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            receiver = ast.unparse(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            if name == "Task" and receiver == "asyncio":
                refused.append(f"{rel}:{node.lineno} asyncio.Task built by hand")
            elif name in ("gather", "shield") and receiver == "asyncio":
                # A gather or a shield is no task of its own: awaited at all,
                # its result is read.
                if not under_await(node) and not kept_inside(node):
                    refused.append(f"{rel}:{node.lineno} asyncio.{name} whose result is not awaited")
            elif name in _STARTERS and not awaited_as_is(node) and not kept_inside(node):
                first = node.args[0] if node.args else None
                callee = (ast.unparse(first.func) if isinstance(first, ast.Call)
                          else ast.unparse(first) if first is not None else "")
                found.append(f"{rel}::{qualname(node)}::{callee}")
        elif isinstance(node, (ast.Attribute, ast.Name)):
            name = node.attr if isinstance(node, ast.Attribute) else node.id
            parent = parents.get(node)
            if name in _STARTERS and not (isinstance(parent, ast.Call) and parent.func is node) \
                    and not isinstance(parent, ast.Attribute):
                refused.append(f"{rel}:{node.lineno} a starter passed as a value ({name})")
    return found, refused


def _proxy_starts() -> tuple[dict[str, int], list[str]]:
    counts: dict[str, int] = {}
    refused: list[str] = []
    for path in sorted(PROXY.rglob("*.py")):
        rel = path.relative_to(PROXY).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/tests/" in rel or rel == "core/background.py":
            continue
        found, bad = _task_starts(path.read_text(encoding="utf-8"), rel)
        for key in found:
            counts[key] = counts.get(key, 0) + 1
        refused += bad
    return counts, refused


def test_every_task_start_goes_through_the_starter_or_is_kept_with_its_reason():
    counts, refused = _proxy_starts()
    assert refused == [], "\n".join(refused)
    expected = {k: n for k, (n, _why) in _KEPT.items()}
    new = {k: n for k, n in counts.items() if expected.get(k, 0) < n}
    stale = {k: n for k, n in expected.items() if counts.get(k, 0) < n}
    assert new == {}, (
        "a task started outside the starter: use core.background.spawn(coro, name=..., owner=..., "
        "at_stop=...), or await it in the function that starts it\n" + "\n".join(sorted(new)))
    assert stale == {}, "moved or gone, drop or lower in _KEPT:\n" + "\n".join(sorted(stale))


def test_each_start_that_ran_outside_the_starter_is_now_a_starter_call_or_kept():
    """Start for start: each start that once ran outside the starter is a
    starter call of the same callable in its function, or a kept start. A
    shield of the coroutine itself makes the same task, and the gate sees no
    start, so nothing else would hold it."""
    callees: dict[str, list[str]] = {}
    for rel in sorted({key.split("::", 1)[0] for key in _ONCE_OUTSIDE_THE_STARTER}):
        callees.update(_starter_callees(rel))
    loose = []
    for key, owed in sorted(_ONCE_OUTSIDE_THE_STARTER.items()):
        function, callee = key.rsplit("::", 1)
        held = callees.get(function, []).count(callee) + _KEPT.get(key, (0, ""))[0]
        if held < owed:
            loose.append(f"{key}: {held} of {owed}")
    assert loose == [], "a start held by neither a starter call nor a kept entry:\n" + "\n".join(loose)

def test_the_kept_list_gives_every_start_a_reason():
    assert all(why.strip() for _n, why in _KEPT.values())


def test_no_list_of_starts_waits_beside_the_kept_one():
    """A start goes through the starter or is kept with its reason: no list
    of starts waiting for the starter stands beside ``_KEPT``."""
    source = Path(__file__).read_text(encoding="utf-8")
    assert "_OWED" not in globals()
    assert re.search(r"^_OWED\s*[:=]", source, re.M) is None


def test_the_three_jobs_a_drain_ends_stay_out_of_the_starter():
    """The chat writer's lane and the machines' status flusher end in the
    stop's drains, which run after ``cancel_all``, and a turn's pump in the
    stop's flush before it: a cancel would drop what each holds, so none of
    the three is the starter's."""
    drained = "drained by the stop after cancel_all: a cancel there would drop what is queued"
    for key in ("core/events/chat_writer.py::submit::_flush",
                "core/remote/satellite_connection.py::SatelliteConnectionManager._request_persist::"
                "self._persist_flusher"):
        assert _KEPT[key] == (1, drained), key
    assert _KEPT["core/events/pump_loop.py::PumpLoopMixin.start::self._run"][1].startswith(
        "the stop flushes each open pump before cancel_all")


def test_no_task_is_started_and_dropped_outside_the_helper():
    offenders = []
    for path in sorted(PROXY.rglob("*.py")):
        rel = path.relative_to(PROXY).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/tests/" in rel:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) \
                    and _call_name(node.value.func) in ("create_task", "ensure_future"):
                offenders.append(f"{rel}:{node.lineno}")
    assert offenders == [], (
        "a task started and never stored can be collected mid-flight: "
        "use core.background.spawn(coro, name=..., owner=...)\n" + "\n".join(offenders)
    )


_SHAPES = """
import asyncio

async def kept(c):
    t = asyncio.create_task(c())
    await t

async def gathered(cs):
    tasks = [asyncio.create_task(c()) for c in cs]
    await asyncio.gather(*tasks)

async def shielded_only(c):
    t = asyncio.ensure_future(c())
    await asyncio.wait_for(asyncio.shield(t), 1)

async def cancelled_only(c):
    t = asyncio.create_task(c())
    t.cancel()

def stored(self, c):
    self.t = asyncio.create_task(c())

async def not_awaited(cs):
    g = asyncio.gather(*cs)

def as_value(loop, c):
    loop.call_later(1, asyncio.ensure_future, c)

def by_hand(c):
    return asyncio.Task(c())

async def waited_with_a_timeout(c):
    t = asyncio.create_task(c())
    await asyncio.wait([t], timeout=1)

async def ensured_inside_a_shield(c):
    await asyncio.wait_for(asyncio.shield(asyncio.ensure_future(c())), 1)

async def created_inside_a_shield(c):
    await asyncio.wait_for(asyncio.shield(asyncio.create_task(c())), 1)

async def handed_to_a_queue(q, c):
    await q.put(asyncio.create_task(c()))

async def handed_to_a_method(self, c):
    await self.register(asyncio.create_task(c()))

async def awaited_on_one_road(x, c):
    t = asyncio.create_task(c())
    if x:
        await t

async def returns_before_its_await(x, c):
    t = asyncio.create_task(c())
    if x:
        return
    await t

async def raises_before_its_await(x, c):
    t = asyncio.create_task(c())
    if x:
        raise ValueError(x)
    await t

from asyncio import create_task as ct
"""


def test_the_rule_keeps_an_awaited_start_and_counts_every_other_shape():
    found, refused = _task_starts(_SHAPES, "x.py")
    assert sorted(found) == ["x.py::awaited_on_one_road::c", "x.py::cancelled_only::c",
                             "x.py::created_inside_a_shield::c", "x.py::ensured_inside_a_shield::c",
                             "x.py::handed_to_a_method::c", "x.py::handed_to_a_queue::c",
                             "x.py::raises_before_its_await::c", "x.py::returns_before_its_await::c",
                             "x.py::shielded_only::c", "x.py::stored::c", "x.py::waited_with_a_timeout::c"]
    assert any("asyncio.gather whose result is not awaited" in r for r in refused)
    assert any("a starter passed as a value (ensure_future)" in r for r in refused)
    assert any("asyncio.Task built by hand" in r for r in refused)


def test_the_rule_counts_the_shapes_that_wait_for_nothing():
    """A wait with a timeout returns with the task running; a start inside a
    shield or handed to another call is not awaited; an await on one road
    leaves the others; a starter imported by name hides from the rule."""
    found, refused = _task_starts(_SHAPES, "x.py")
    assert {"x.py::waited_with_a_timeout::c", "x.py::ensured_inside_a_shield::c",
            "x.py::created_inside_a_shield::c", "x.py::handed_to_a_queue::c",
            "x.py::handed_to_a_method::c", "x.py::awaited_on_one_road::c"} <= set(found)
    assert any("a starter imported by name (create_task)" in r for r in refused)


def test_the_rule_counts_a_start_its_function_may_leave_before_the_await():
    """A ``return`` or a ``raise`` between a start and its await leaves the
    task running on that road, held by nobody."""
    found, _refused = _task_starts(_SHAPES, "x.py")
    assert {"x.py::returns_before_its_await::c", "x.py::raises_before_its_await::c"} <= set(found)


def test_a_second_bare_start_in_a_kept_function_fails_the_gate():
    key = "ws/dashboard.py::DashboardConnection.run::asyncio.sleep"
    assert _KEPT[key][0] == 1
    source = (PROXY / "ws" / "dashboard.py").read_text(encoding="utf-8")
    found, _ = _task_starts(source, "ws/dashboard.py")
    assert found.count(key) == 1
    # One more start of the same callable in that function is one past the count.
    extra = source.replace("poll_task = asyncio.create_task(asyncio.sleep(",
                           "self._poll = asyncio.create_task(asyncio.sleep(1)); "
                           "poll_task = asyncio.create_task(asyncio.sleep(", 1)
    assert extra != source
    found, _ = _task_starts(extra, "ws/dashboard.py")
    assert found.count(key) == 2


# --- what a stop does to each moved job --------------------------------------

#: Every starter call of the files whose jobs go through the starter, as
#: ``file::function`` with each call's owner and ``at_stop`` in the file's
#: order: a loop or a timer is cancelled at
#: once, a job that ends its work gets the stop's grace (``cancel_all``),
#: what the starter's own tests show.
_AT_STOP = {
    "core/remote/satellite_http_tunnel.py::SatelliteHttpTunnelDispatcher.handle_request_frame":
        [("'http-tunnel'", "finish")],
    "services/agents/offboarding.py::on_user_offboarded": [("'offboarding'", "finish")],
    "services/agents/offboarding.py::dispatch_losses": [("'offboarding'", "finish")],
    "services/agents/offboarding_sessions.py::close_sessions": [("'offboarding'", "finish")],
    "services/agents/offboarding_sessions.py::on_offboard": [("'offboarding-later'", "cancel")],
    "services/agents/offboarding_transfer.py::reconcile_person": [("'offboarding'", "finish")],
    "services/agents/offboarding_transfer.py::on_offboard": [("'offboarding-later'", "cancel")],
    "services/agents/offboarding_transfer.py::reconcile_at_boot": [("'offboarding'", "finish")],
    "services/engines/token_fanout.py::fan_out": [("'token-fanout'", "finish")],
    "services/mcp/tool_listing.py::_spawn": [("OWNER", "finish"), ("OWNER", "finish")],
    "services/notifications/audience.py::_start_audience_refresh": [("'audience'", "finish")],
    "services/notifications/notification_manager.py::fire_from_thread":
        [("'notifications'", "finish"), ("'notifications'", "finish")],
    "services/oauth/github_apps.py::_stale_build": [("'github-reach'", "finish")],
    "services/remote/account_closing.py::_stale_build": [("'account-closing'", "finish")],
    "startup_jobs.py::start": [("OWNER", "cancel")],
    "startup_sweeps.py::_registry_sweep_loop": [("'sweeps'", "finish")],
    'core/events/input_queue.py::_spawn': [('OWNER', 'finish')],
    'core/events/pump_prompts.py::PumpPromptsMixin._ping_needs_input': [('PING_OWNER', 'finish')],
    'core/events/stream_pump.py::_spawn_replay': [('REPLAY_OWNER', 'finish')],
    'core/layers/cli/remote.py::ClaudeRemoteAdapter._stream_turn': [("'remote-layer'", 'finish')],
    'core/layers/cli/remote.py::_stop_turn_in_background': [("'remote-layer'", 'finish')],
    'core/layers/codex/remote.py::CodexRemoteAdapter.adopt_state':
        [("'remote'", 'finish'), ("'remote'", 'finish')],
    'core/layers/codex/remote.py::CodexRemoteAdapter._build_state': [("'codex-router'", 'cancel')],
    'core/layers/codex/remote.py::CodexRemoteAdapter._route_notifications': [("'codex-remote'", 'finish')],
    'core/layers/codex/remote.py::CodexRemoteAdapter._handoff_bg_subagents':
        [("'codex-bg-supervisor'", 'cancel')],
    'core/remote/mcp_gateway_push.py::tick_soon': [("'mcp_gateway_push'", 'finish')],
    'core/remote/mcp_gateway_push.py::_pass': [("'mcp_gateway_push'", 'finish')],
    'core/remote/mcp_gateway_push.py::on_purge': [("'mcp_gateway_push'", 'finish')],
    'core/remote/remote_abort.py::RemoteAbortMixin.abort': [("'interrupt-watchdog'", 'cancel')],
    'core/remote/remote_file_flow.py::pull_through': [('REPUSH_OWNER', 'finish')],
    'core/remote/remote_workspace_sync.py::RemoteWorkspaceSyncMixin.run_idle_fingerprint_sweep':
        [("'workspace-sync'", 'finish')],
    'core/remote/remote_workspace_sync.py::RemoteWorkspaceSyncMixin._initial_workspace_sync':
        [("'workspace-sync'", 'finish')],
    'core/remote/satellite_connection.py::SatelliteConnectionManager.register':
        [("'satellite-writer'", 'cancel'), ("'satellite_connection'", 'finish')],
    'core/remote/satellite_connection.py::SatelliteConnectionManager._kick_reconnect_steps._machine_row':
        [("'satellite_connection'", 'finish')],
    'core/remote/satellite_connection.py::SatelliteConnectionManager._kick_reconnect_steps':
        [("'satellite_connection'", 'finish'), ("'satellite_connection'", 'finish'), ("'satellite_connection'", 'finish')],
    'core/remote/satellite_connection.py::SatelliteConnectionManager.deregister':
        [("'satellite-grace'", 'cancel'), ("'satellite-grace'", 'cancel'), ("'satellite-grace'", 'cancel')],
    'core/remote/upload_inflight.py::track': [("'upload-push'", 'finish')],
    'core/session/engine_prompts.py::watch': [("'engine-prompt-wait'", 'cancel')],
    'core/session/engine_prompts.py::note_frame': [("'engine_prompts'", 'finish')],
    'core/session/engine_prompts.py::_refuse_review_fallback': [("'engine_prompts'", 'finish')],
    'core/session/engine_prompts.py::_answer_gate_allow': [("'engine_prompts'", 'finish')],
    'core/session/engine_prompts.py::_ping_hook_card': [("'engine_prompts'", 'finish')],
    'core/session/interactive_queue.py::InteractiveQueueMixin.queue_prompt':
        [("'interactive_session'", 'finish')],
    'core/session/interactive_queue.py::InteractiveQueueMixin.drop_limit_continuation':
        [("'interactive_queue'", 'finish')],
    'core/session/interactive_queue.py::InteractiveQueueMixin._kick_prompt_queue_post_turn':
        [("'interactive_queue'", 'finish')],
    'core/session/interactive_queue.py::InteractiveQueueMixin._fire_inject_backstop':
        [("'interactive_session'", 'finish')],
    'core/session/interactive_queue.py::InteractiveQueueMixin.handle_inject_result':
        [("'interactive_session'", 'finish')],
    'core/session/interactive_session.py::InteractiveSession._start_drainer':
        [("'interactive-drainer'", 'cancel')],
    'core/session/interactive_session.py::InteractiveSession._on_pty_exit':
        [("'interactive_session'", 'finish')],
    'core/session/interactive_session.py::InteractiveSession._close_told':
        [("'interactive_session'", 'finish')],
    'core/session/interactive_session.py::adopt_remote': [("'interactive_session'", 'finish')],
    'core/session/warmup_registry.py::_chain_send': [("'warmup-listeners'", 'finish')],
    'services/apps/app_handlers.py::on_feed_delta': [("'app_handlers'", 'finish')],
    'services/apps/app_handlers.py::schedule_drain': [("'app_handlers'", 'finish')],
    'services/apps/app_handlers.py::_start_step': [("'app_handlers'", 'finish')],
    'services/apps/app_supervisor.py::start': [("'apps'", 'finish'), ("'app-watch'", 'cancel')],
    'services/apps/headless_exec.py::_get_entry':
        [("'headless_exec'", 'finish'), ("'headless_exec'", 'finish'), ("'headless_exec'", 'finish')],
    'services/apps/headless_exec.py::drop_idle': [("'headless_exec'", 'finish')],
    'services/apps/headless_exec.py::_ensure_sweeper': [("'headless-sweeper'", 'cancel')],
    'services/apps/headless_exec.py::_followed_press': [("'press-job'", 'finish')],
    'services/community/community_agent_updater.py::apply': [("'agent-updater'", 'finish')],
    'services/containers/door_jobs.py::relay': [("'containers'", 'finish'), ("'containers'", 'finish')],
    'services/engines/pool_acquire.py::schedule_rebalance._spawn': [('REBIND_OWNER', 'finish')],
    'services/engines/pool_rebind.py::schedule_rebind': [('REBIND_OWNER', 'finish')],
    'services/mcp/result_files.py::_push': [('PUSH_OWNER', 'finish')],
    'services/mcp/result_files.py::_written': [('PUSH_OWNER', 'finish')],
    'services/notifications/file_updates.py::_flush_file_batch': [("'file-updates'", 'finish')],
    'services/remote/chat_reload.py::_arm': [("'chat_reload'", 'finish')],
    'services/remote/chat_reload.py::close_when_idle': [("'chat-idle-close'", 'cancel')],
    'services/remote/chat_reload.py::_watch_terminal': [("'chat_reload'", 'finish')],
    'services/remote/chat_reload.py::_after_terminal_queue': [("'chat_reload'", 'finish')],
    'services/scheduler/firing.py::_spawn_spacing_gate': [("'spacing-gate'", 'cancel')],
    'api/apps/apps.py::warm_app': [("'app-warm'", 'finish')],
    'api/mcp/community.py::install_community_mcp': [('INSTALL_OWNER', 'finish')],
    'api/mcp/community.py::install_community_skill': [('INSTALL_OWNER', 'finish')],
    'ws/dashboard.py::DashboardConnection.run': [("'dashboard-ticker'", 'cancel')],
    'ws/dashboard.py::DashboardConnection._rescue_queued_kicks': [("'dashboard'", 'finish')],
    'ws/dashboard.py::DashboardConnection._refuse_further_work':
        [("'socket-refusal'", 'finish'), ("'socket-refusal'", 'finish')],
    'ws/dashboard_dispatch.py::ClientMessageDispatcher._on_pre_warmup': [("'pre-warmup'", 'finish')],
    'ws/dashboard_prewarm.py::_schedule_pre_warmup_rollback': [('ROLLBACK_OWNER', 'cancel')],
    'ws/duplex.py::ws_duplex_handler': [("'duplex-budget'", 'cancel')],
    'ws/duplex_attach.py::receive_utterance': [("'duplex_attach'", 'finish')],
    'ws/duplex_attach.py::_on_words_end': [("'duplex_attach'", 'finish')],
    'ws/duplex_attach.py::_refuse': [("'duplex_attach'", 'finish')],
    'ws/duplex_attach.py::on_interactive_batch': [("'duplex_attach'", 'finish')],
    'ws/duplex_attach.py::_run_new_turn': [("'duplex_attach'", 'finish')],
    'ws/duplex_attach.py::_start_forward': [("'duplex-forward'", 'cancel')],
    'ws/phone.py::_PhoneCall.on_chat': [("'phone-turns'", 'cancel')],
    'ws/phone.py::_PhoneCall._hand_over': [("'phone-turns'", 'cancel')],
    'ws/phone.py::_PhoneCall.teardown': [("'phone'", 'finish')],
    'ws/phone_attach.py::utterance': [("'call-attach'", 'finish'), ("'call-steers'", 'cancel')],
    'ws/phone_attach.py::_start': [("'call-forward'", 'cancel')],
}


def _starter_call_nodes(rel: str) -> list[tuple[str, ast.Call]]:
    """Every call of the starter in ``rel``, by its module (``background.spawn``)
    or by its own name imported from ``core.background``, with the
    ``file::function`` it sits in, in the file's order."""
    tree = ast.parse((PROXY / rel).read_text(encoding="utf-8"))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    by_name = {alias.asname or alias.name for node in ast.walk(tree)
               if isinstance(node, ast.ImportFrom) and node.module == "core.background"
               for alias in node.names if alias.name in ("spawn", "spawn_from_thread")}
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and (
        (isinstance(n.func, ast.Attribute) and n.func.attr in ("spawn", "spawn_from_thread")
         and ast.unparse(n.func.value) == "background")
        or (isinstance(n.func, ast.Name) and n.func.id in by_name))]
    found = []
    for call in sorted(calls, key=lambda n: (n.lineno, n.col_offset)):
        names, p = [], parents.get(call)
        while p is not None:
            if isinstance(p, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.append(p.name)
            p = parents.get(p)
        found.append((f"{rel}::{'.'.join(reversed(names))}", call))
    return found


def _starter_calls(rel: str) -> dict[str, list[tuple[str, str]]]:
    found: dict[str, list[tuple[str, str]]] = {}
    for function, call in _starter_call_nodes(rel):
        kw = {k.arg: ast.unparse(k.value) for k in call.keywords}
        # A moved job says what the stop does to it: the default is no answer.
        assert kw.get("at_stop") in ("background.CANCEL", "background.FINISH", "CANCEL", "FINISH"), (
            f"{rel}:{call.lineno} writes no at_stop=FINISH or CANCEL")
        at_stop = "cancel" if kw["at_stop"].endswith("CANCEL") else "finish"
        found.setdefault(function, []).append((kw["owner"], at_stop))
    return found


def _starter_callees(rel: str) -> dict[str, list[str]]:
    """What each starter call of ``rel`` runs: the callable of its first
    argument, or the name it is handed (``spawn(coro, ...)``)."""
    found: dict[str, list[str]] = {}
    for function, call in _starter_call_nodes(rel):
        first = call.args[0] if call.args else None
        callee = ast.unparse(first.func) if isinstance(first, ast.Call) else ast.unparse(first) if first else ""
        found.setdefault(function, []).append(callee)
    return found

def test_each_moved_job_says_what_a_stop_does_to_it():
    files = sorted({key.split("::", 1)[0] for key in _AT_STOP})
    found: dict[str, list[tuple[str, str]]] = {}
    for rel in files:
        found.update(_starter_calls(rel))
    assert found == _AT_STOP
