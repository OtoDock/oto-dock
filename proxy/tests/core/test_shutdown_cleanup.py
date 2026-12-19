"""Shutdown tail (``startup._shutdown_cleanup``) — ordering + failsafe.

The order is load-bearing: DB writers (pump flush, orphan cleanup) run before
the pool closes; the background jobs end before the pool closes; the
hard-exit failsafe arms LAST and only when enabled.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time

import pytest

import startup
import startup_shutdown
from services.scheduler import run_end
from storage import pg as pg_pool


class _FakePump:
    def __init__(self):
        self.aborted = False
        self._task = None
        self.records_engine_turn = False
        self.cut = False

    def note_cut_by_stop(self):
        self.cut = True

    def abort(self):
        self.aborted = True


@pytest.fixture(autouse=True)
def _no_failsafe(monkeypatch):
    monkeypatch.setattr(startup_shutdown, "_ARM_EXIT_FAILSAFE", False)


class TestCleanupOrder:
    def test_the_stop_gives_back_right_after_the_workers_stop(self):
        """The keep, the terminals' give-back and the pumps' flush run before
        the steps that can use up a container's 60 s (the sessions' 30 s
        bound, the apps' 15 s): the lifespan's own order."""
        import inspect
        src = inspect.getsource(startup.lifespan)
        steps = ["await _stop_workers()", "await _give_back_first(logger)",
                 "_shutdown_sessions(logger)", "_apps.stop_all()", "await _shutdown_cleanup(logger)"]
        at = [src.index(step) for step in steps]
        assert at == sorted(at)
        assert "_keep_at_stop" not in inspect.getsource(startup_shutdown._shutdown_cleanup)

    def test_db_writers_run_before_pool_close(self, monkeypatch):
        order: list[str] = []

        monkeypatch.setattr(startup.task_store, "list_orphaned_runs",
                            lambda: order.append("orphans") or [])
        monkeypatch.setattr(run_end, "end_many",
                            lambda exclude_ids=None: 0)
        monkeypatch.setattr(startup.task_store, "mark_orphaned_meetings_failed",
                            lambda: 0)
        monkeypatch.setattr(startup.scheduler, "stop",
                            lambda: order.append("scheduler"))
        monkeypatch.setattr(pg_pool, "close_pool",
                            lambda timeout=3.0: order.append("pool"))
        from core.layers.direct import mcp as direct_mcp
        monkeypatch.setattr(direct_mcp, "stop_mcp_thread",
                            lambda join_timeout=2.0: order.append("mcp-io"))

        asyncio.run(startup._shutdown_cleanup(startup.logger))

        assert order.index("orphans") < order.index("pool")
        assert order.index("scheduler") < order.index("pool")
        assert order.index("pool") < order.index("mcp-io")

    def test_session_index_flushed_synchronously_before_the_watchdog_stops(self, monkeypatch):
        order: list[str] = []
        monkeypatch.setattr(startup.task_store, "list_orphaned_runs", lambda: [])
        monkeypatch.setattr(run_end, "end_many",
                            lambda exclude_ids=None: 0)
        monkeypatch.setattr(startup.task_store, "mark_orphaned_meetings_failed",
                            lambda: 0)
        monkeypatch.setattr(startup.scheduler, "stop", lambda: None)
        monkeypatch.setattr(pg_pool, "close_pool",
                            lambda timeout=3.0: order.append("pool"))
        from core import loop_watchdog
        monkeypatch.setattr(loop_watchdog, "stop", lambda: order.append("watchdog"))
        from core.layers.direct import mcp as direct_mcp
        monkeypatch.setattr(direct_mcp, "stop_mcp_thread",
                            lambda join_timeout=2.0: None)
        from core.session import session_state
        monkeypatch.setattr(session_state, "flush_session_index",
                            lambda: order.append("index"))

        asyncio.run(startup._shutdown_cleanup(startup.logger))

        assert order.index("index") < order.index("watchdog") < order.index("pool")

    def test_background_jobs_end_before_pool_close(self, monkeypatch):
        """A boot loop (``CANCEL``) is cancelled at once and a job that ends
        its work (``FINISH``) finishes it in its grace: both before the
        pool closes, and nothing of either is left running."""
        events: list[str] = []
        monkeypatch.setattr(startup.task_store, "list_orphaned_runs", lambda: [])
        monkeypatch.setattr(run_end, "end_many",
                            lambda exclude_ids=None: 0)
        monkeypatch.setattr(startup.task_store, "mark_orphaned_meetings_failed",
                            lambda: 0)
        monkeypatch.setattr(startup.scheduler, "stop", lambda: None)
        monkeypatch.setattr(pg_pool, "close_pool",
                            lambda timeout=3.0: events.append("pool"))
        from core.layers.direct import mcp as direct_mcp
        monkeypatch.setattr(direct_mcp, "stop_mcp_thread",
                            lambda join_timeout=2.0: None)

        from core import background

        async def _run():
            async def _forever():
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    events.append("cancelled")
                    raise

            async def _a_write():
                await asyncio.sleep(0.05)
                events.append("written")

            background.spawn(_forever(), name="a-loop", owner="boot", at_stop=background.CANCEL)
            background.spawn(_a_write(), name="a-write", owner="offboarding")
            await asyncio.sleep(0)
            await startup._shutdown_cleanup(startup.logger)
            return background.running()

        assert asyncio.run(_run()) == []
        assert events.index("cancelled") < events.index("written") < events.index("pool")


class TestPumpFlush:
    def test_recovery_eligible_pump_left_untouched(self, monkeypatch):
        from core.events.stream_pump import _active_pumps
        from services.scheduler import run_recovery

        keep, flush = _FakePump(), _FakePump()
        _active_pumps["chat-keep"] = keep
        _active_pumps["chat-flush"] = flush
        monkeypatch.setattr(run_recovery, "is_recovery_eligible",
                            lambda chat_id: chat_id == "chat-keep")
        try:
            asyncio.run(startup_shutdown._flush_active_pumps(startup.logger))
        finally:
            _active_pumps.pop("chat-keep", None)
            _active_pumps.pop("chat-flush", None)

        assert flush.aborted and not keep.aborted
        assert flush.cut and not keep.cut          # the turn the flush aborts is the stop's cut

    @pytest.mark.parametrize("state", ["its engine runs", "its engine finished", "it ended", "its person stopped it",
                                       "its chat is deleted"])
    def test_the_flush_cuts_only_a_turn_its_engine_had_not_finished(self, state):
        """The stop's cut is a turn its engine had not finished and nobody
        stopped (``ChatStreamPump.note_cut_by_stop``): a finished engine
        turn keeps its answer, a person's Stop stays theirs."""
        from core.events import stream_pump, turn_ending

        async def scenario() -> bool:
            producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
            pump = stream_pump.ChatStreamPump(chat_id="c-cut", session_id="s-cut", producer=producer,
                                              event_queue=asyncio.Queue(), perm_queue=None)
            try:
                pump._engine_done = state == "its engine finished"
                if state == "it ended":
                    pump.last_ending = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail="no")
                pump.stopped = state == "its person stopped it"
                pump.deleting = state == "its chat is deleted"
                pump.note_cut_by_stop()
                pump._settle_stop_cut()                 # the loop's end, nothing more arrived
                return pump.cut_by_platform
            finally:
                producer.cancel()
        assert asyncio.run(scenario()) is (state == "its engine runs")


class TestFailsafe:
    def test_fires_exit_code_3_after_grace(self, monkeypatch):
        fired: list[int] = []
        monkeypatch.setattr(startup_shutdown, "_ARM_EXIT_FAILSAFE", True)
        monkeypatch.setattr(startup_shutdown, "_EXIT_FAILSAFE_GRACE_S", 0.05)
        monkeypatch.setattr(os, "_exit", fired.append)
        monkeypatch.setattr(startup.logging, "shutdown", lambda: None)

        startup._arm_exit_failsafe()
        deadline = time.monotonic() + 2.0
        while not fired and time.monotonic() < deadline:
            time.sleep(0.02)
        assert fired == [3]

    @pytest.mark.parametrize("drained", [True, False])
    def test_flushes_logging_only_when_the_log_writer_drained(self, monkeypatch,
                                                              drained):
        """A wedged writer holds the file handler's lock — logging.shutdown()
        would block on it and the hard exit would never happen."""
        from core import log_queue
        calls: list[str] = []
        monkeypatch.setattr(startup_shutdown, "_ARM_EXIT_FAILSAFE", True)
        monkeypatch.setattr(startup_shutdown, "_EXIT_FAILSAFE_GRACE_S", 0.05)
        monkeypatch.setattr(os, "_exit", lambda code: calls.append(f"exit:{code}"))
        monkeypatch.setattr(startup.logging, "shutdown",
                            lambda: calls.append("shutdown"))
        monkeypatch.setattr(log_queue, "drain",
                            lambda timeout_s: (calls.append(f"drain:{timeout_s}"),
                                               drained)[1])

        startup._arm_exit_failsafe()
        deadline = time.monotonic() + 2.0
        while not any(c.startswith("exit") for c in calls) and time.monotonic() < deadline:
            time.sleep(0.02)
        expected = ["drain:2.0", "shutdown", "exit:3"] if drained else ["drain:2.0", "exit:3"]
        assert calls == expected

    def test_flag_off_arms_nothing(self, monkeypatch):
        armed: list = []
        monkeypatch.setattr(startup_shutdown, "_ARM_EXIT_FAILSAFE", False)
        monkeypatch.setattr(threading, "Timer",
                            lambda *a, **k: armed.append(a))
        startup._arm_exit_failsafe()
        assert armed == []


class TestStopMcpThread:
    def test_skips_close_when_thread_wont_stop(self):
        from unittest.mock import MagicMock

        from core.layers.direct import mcp as direct_mcp

        loop = MagicMock()
        thread = MagicMock()
        thread.is_alive.return_value = True
        direct_mcp._mcp_loop, direct_mcp._mcp_thread = loop, thread
        try:
            direct_mcp.stop_mcp_thread(join_timeout=0.01)
        finally:
            direct_mcp._mcp_loop = direct_mcp._mcp_thread = None
        loop.call_soon_threadsafe.assert_called_once()
        loop.close.assert_not_called()

    def test_closes_stopped_loop_and_is_idempotent(self):
        from unittest.mock import MagicMock

        from core.layers.direct import mcp as direct_mcp

        loop = MagicMock()
        thread = MagicMock()
        thread.is_alive.return_value = False
        direct_mcp._mcp_loop, direct_mcp._mcp_thread = loop, thread
        direct_mcp.stop_mcp_thread(join_timeout=0.01)
        loop.close.assert_called_once()
        # Second call: state cleared — a no-op.
        direct_mcp.stop_mcp_thread(join_timeout=0.01)
        loop.close.assert_called_once()


class TestRouteWarmup:
    """FastAPI builds each included router's route state lazily, on the
    first request that falls through it (0.38 s of loop on the proxy's
    routes): warm_routes builds it at boot, matching only."""

    def _app(self):
        from fastapi import APIRouter, FastAPI
        calls: list[str] = []
        inner = APIRouter()

        @inner.get("/inner/{x}")
        def _inner(x: str):
            calls.append(x)
            return {}

        outer = APIRouter()
        outer.include_router(inner, prefix="/nested")
        app = FastAPI()
        app.include_router(outer, prefix="/v1")

        @app.get("/{path:path}")
        def _spa(path: str):
            calls.append(path)
            return {}
        return app, calls

    def test_every_included_router_is_built_and_no_handler_runs(self):
        from fastapi.routing import _IncludedRouter
        app, calls = self._app()
        included = [r for r in app.router.routes if isinstance(r, _IncludedRouter)]
        assert included
        startup.warm_routes(app)
        for r in included:
            assert r._effective_candidates_version == r.original_router._get_routes_version()
        assert calls == []

    def test_a_route_whose_match_raises_does_not_stop_the_boot(self):
        app, _ = self._app()

        class _Broken:
            def matches(self, scope):
                raise RuntimeError("broken route")

        app.router.routes.insert(0, _Broken())
        startup.warm_routes(app)


@pytest.mark.parametrize("arrived", ["nothing more", "its result", "its own ending", "a next turn after its result"])
def test_the_stops_cut_stands_only_for_a_turn_unfinished_when_its_pump_ends(temp_db, monkeypatch, arrived):
    """The stop notes a turn it aborts as its cut whatever the loop has read
    so far, and the loop's end alone judges: what the engine had already
    sent is read first. A turn whose result or own ending was already on its
    way had ended and is no cut; an ending that came so writes its own card.
    A next engine turn that began after a result the loop had read is
    unfinished, so it is the cut. The judge comes before the turn's tail,
    which keeps the open turn's record for the cut alone."""
    from core.events import stream_pump, turn_ending
    from core.events.common_events import (
        DONE,
        ENGINE_TURN_SENT,
        ERROR,
        PRODUCER_DONE,
        TEXT,
        CommonEvent,
    )
    from storage.chat import open_turns

    async def _quiet(*a, **k):
        return None
    monkeypatch.setattr(stream_pump.notification_manager, "fire_ephemeral", _quiet)
    temp_db.create_chat("c-cut", "user-admin", "agent")

    async def scenario() -> tuple[bool, int, bool]:
        from core.events import chat_writer
        eq: asyncio.Queue = asyncio.Queue()
        eq.put_nowait(CommonEvent(type=TEXT, data={"content": "half"}))
        if arrived in ("its result", "a next turn after its result"):
            eq.put_nowait(CommonEvent(type=DONE, data={}))
        elif arrived == "its own ending":
            ended = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail="the engine stopped")
            eq.put_nowait(CommonEvent(type=ERROR, data={"message": ended.detail, "ending": ended.as_dict()}))
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id="c-cut", session_id="s-cut", producer=producer,
                                          event_queue=eq, perm_queue=None)
        stream_pump._active_pumps["c-cut"] = pump
        try:
            if arrived == "a next turn after its result":
                loop = pump.start()
                for _ in range(500):                # the loop reads the first turn's result
                    if pump._engine_done:
                        break
                    await asyncio.sleep(0.01)
                assert pump._engine_done
                # The next turn begins and its first words wait, unread, when
                # the stop comes: no await between them and the note.
                eq.put_nowait(CommonEvent(type=ENGINE_TURN_SENT, data={}))
                eq.put_nowait(CommonEvent(type=TEXT, data={"content": "part of the next"}))
                pump.note_cut_by_stop()
                eq.put_nowait(CommonEvent(type=PRODUCER_DONE, data={}))
                await loop
            else:
                eq.put_nowait(CommonEvent(type=PRODUCER_DONE, data={}))
                pump.note_cut_by_stop()         # the flush, before the loop read what had arrived
                await pump.start()
        finally:
            stream_pump._active_pumps.pop("c-cut", None)
            stream_pump._chat_streaming_state.pop("c-cut", None)
            producer.cancel()
        await chat_writer.drain("c-cut", timeout=5)
        cards = [r for r in temp_db.get_chat_messages("c-cut") if '"turn_ended"' in (r.get("event_data") or "")]
        return pump.cut_by_platform, len(cards), open_turns.get_open("c-cut") is not None
    cut = arrived in ("nothing more", "a next turn after its result")
    assert asyncio.run(scenario()) == (cut, int(arrived == "its own ending"), cut)


class TestAStopWithATurnRunning:
    def test_the_open_sessions_jobs_end_before_the_index_last_write_and_write_no_end(self, monkeypatch):
        """A stop while a remote turn runs: the Codex router and a background
        sub-agent's supervisor, a terminal's drainer, a prompt's wait, the
        interrupt watchdog and the machine's two grace timers are the
        starter's ``cancel`` jobs, ended at once by the stop's tail while the
        store is open. Each ends before the session index's last write, and
        none writes what the next boot reads as a session's end: the
        supervisor leaves its sub-agent as it is for the session's
        re-adoption (no monitor is told it is done), the prompt's wait drops
        its own entry, the others write nothing."""
        from types import SimpleNamespace

        from core import background, drain
        from core.layers.codex.remote import CodexRemoteAdapter
        from core.layers.direct import mcp as direct_mcp
        from core.remote.remote_abort import RemoteAbortMixin
        from core.remote.satellite_grace import SatelliteGraceMixin
        from core.session import engine_prompts, session_state
        from core.session.interactive_session import InteractiveSession
        from storage import database as task_store

        order: list[str] = []
        monkeypatch.setattr(startup.task_store, "list_orphaned_runs", lambda: [])
        monkeypatch.setattr(run_end, "end_many", lambda exclude_ids=None: 0)
        monkeypatch.setattr(startup.task_store, "mark_orphaned_meetings_failed", lambda: 0)
        monkeypatch.setattr(startup.scheduler, "stop", lambda: None)
        monkeypatch.setattr(pg_pool, "close_pool", lambda timeout=3.0: order.append("the pool closed"))
        monkeypatch.setattr(direct_mcp, "stop_mcp_thread", lambda join_timeout=2.0: None)
        monkeypatch.setattr(session_state, "flush_session_index",
                            lambda: order.append("the session index's last write"))
        monkeypatch.setattr(task_store, "update_chat", lambda *a, **k: order.append("a chat row written"))

        async def waits_for_a_person(*_a, **_k):
            await asyncio.sleep(3600)
        monkeypatch.setattr(session_state, "wait_for_permission", waits_for_a_person)
        monkeypatch.setattr(engine_prompts, "_bound", lambda session_id: (3600.0, ""))

        sid = "s-turn-running"
        state = SimpleNamespace(thread_consumers={"sub-1": asyncio.Queue()})
        info = SimpleNamespace(session_id=sid, engine_state=state, alive=True, turn_active=True,
                               current_send_command_id="cmd-1", compute=False, files_synced=True,
                               last_activity=0.0)
        adapter = SimpleNamespace(
            _resolve_bg_subagent=lambda _info, sub: order.append(f"the supervisor resolved {sub} in memory"))
        aborter = SimpleNamespace(_sessions={sid: info},
                                  _hard_abort=lambda *_a: order.append("a hard abort"))
        manager = SimpleNamespace(_grace_timers={}, _pty_grace_timers={})
        terminal = SimpleNamespace(session_id=sid, chat_id="c-1", _closing=False, on_perm_event=None)
        prompt = engine_prompts.EnginePrompt(request_id="r-1", session_id=sid, chat_id="c-1",
                                             tool_name="Bash", tool_input={})

        async def scene():
            info.event_queue = asyncio.Queue()
            engine_prompts._pending[prompt.request_id] = prompt
            jobs = {
                "the Codex router": (CodexRemoteAdapter._route_notifications(adapter, info), "codex-router"),
                "the sub-agent's supervisor": (CodexRemoteAdapter._supervise_bg_subagent(adapter, info, "sub-1"),
                                               "codex-bg-supervisor"),
                "the terminal's drainer": (InteractiveSession._drain_loop(terminal), "interactive-drainer"),
                "the prompt's wait": (engine_prompts._wait_and_answer(prompt), "engine-prompt-wait"),
                "the interrupt watchdog": (RemoteAbortMixin._soft_interrupt_watchdog(aborter, sid, "cmd-1"),
                                           "interrupt-watchdog"),
                "the grace timer": (SatelliteGraceMixin._expire_grace(manager, "m-1"), "satellite-grace"),
                "the terminals' grace timer": (SatelliteGraceMixin._expire_pty_grace(manager, "m-1"),
                                               "satellite-grace"),
            }
            for what, (coro, owner) in jobs.items():
                task = background.spawn(coro, name=what, owner=owner, at_stop=background.CANCEL)
                task.add_done_callback(lambda _t, what=what: order.append(f"{what} ended"))
            for _ in range(3):
                await asyncio.sleep(0)
            assert order == []
            drain.note_stopping()                      # the lifespan's first step of a stop
            await startup._shutdown_cleanup(startup.logger)
            return background.running()

        assert asyncio.run(scene()) == []
        index = order.index("the session index's last write")
        ended = [line for line in order[:index] if line.endswith(" ended")]
        assert len(ended) == 7, order
        assert "the supervisor resolved sub-1 in memory" not in order
        assert "a chat row written" not in order and "a hard abort" not in order
        assert prompt.request_id not in engine_prompts._pending
        assert order[-1] == "the pool closed"

    def test_a_prompts_wait_started_by_its_card_ends_without_the_grace(self):
        """Through its own start (``engine_prompts.watch``): the wait is a
        ``cancel`` job, so a stop ends it at once and forgets the prompt."""
        from core import background
        from core.session import engine_prompts

        async def scene():
            engine_prompts.watch("s-wait", {"request_id": "r-wait-1", "tool_name": "Bash", "tool_input": {}})
            await asyncio.sleep(0)
            (task,) = background.running("engine-prompt-wait")
            started = time.monotonic()
            await background.cancel_all(grace=5.0, timeout=1.0)
            return task.done(), time.monotonic() - started
        done, took = asyncio.run(scene())
        assert done and took < 2.0, took
        assert "r-wait-1" not in engine_prompts._pending



class TestAStopWithARunWaitingForACodexAgent:
    def test_the_supervisors_cancel_marks_nothing_done_and_the_run_waits_on(self):
        """A delegated run waits for its Codex background agent
        (``wait_for_bg_subagents``) while a stop's ``cancel_all`` cancels the
        agent's supervisor: the registry still holds the agent as running and
        the run waits on, so no review is queued and no prompt is sent; the
        boot takes it up. The session's close resolves the agent itself."""
        from types import SimpleNamespace

        from core import background
        from core.layers.codex.remote import CodexRemoteAdapter
        from core.session.session_state import get_subagent_registry
        sid, sub = "s-waits-for-an-agent", "sub-research"

        async def scene():
            reg = get_subagent_registry(sid)
            reg.register_spawn(sub, "", label="research", background=True)
            state = SimpleNamespace(thread_consumers={sub: asyncio.Queue()}, bg_supervisors={},
                                    translator=None)
            info = SimpleNamespace(session_id=sid, engine_state=state, alive=True, last_activity=0.0)
            adapter = CodexRemoteAdapter.__new__(CodexRemoteAdapter)
            supervisor = background.spawn(adapter._supervise_bg_subagent(info, sub), name="sup",
                                          owner="codex-bg-supervisor", at_stop=background.CANCEL)
            waiting = asyncio.ensure_future(reg.wait_all_done())
            await asyncio.sleep(0.05)
            await background.cancel_all(grace=0.5, timeout=0.5)
            await asyncio.sleep(0.05)
            out = supervisor.cancelled(), waiting.done(), reg.pending_count
            waiting.cancel()
            reg.reset()
            return out
        cancelled, released, pending = asyncio.run(scene())
        assert cancelled and not released and pending == 1

class TestAStopWithAFireAtTheSpacingGate:
    def test_a_fire_that_waits_at_the_gate_is_cancelled_and_writes_nothing(self, monkeypatch):
        """A stop on its real order while one fire went through the spacing
        gate, a second waits for its slot and a ``finish`` job of another
        owner is in its grace: the gate's dispatcher is a ``cancel`` job, and
        its cancel takes the waiting fire with it. That fire writes nothing,
        no run and no chat row, as when the scheduler's own stop cancelled it;
        the next boot starts no herd from it."""
        import config
        from core import background
        from core.layers.direct import mcp as direct_mcp
        from core.session import session_state
        from services.scheduler import firing

        monkeypatch.setattr(startup.task_store, "list_orphaned_runs", lambda: [])
        monkeypatch.setattr(run_end, "end_many", lambda exclude_ids=None: 0)
        monkeypatch.setattr(startup.task_store, "mark_orphaned_meetings_failed", lambda: 0)
        monkeypatch.setattr(startup.scheduler, "stop", lambda: None)
        monkeypatch.setattr(pg_pool, "close_pool", lambda timeout=3.0: None)
        monkeypatch.setattr(direct_mcp, "stop_mcp_thread", lambda join_timeout=2.0: None)
        monkeypatch.setattr(session_state, "flush_session_index", lambda: None)
        monkeypatch.setattr(config, "TASK_SPAWN_SPACING_SECONDS", 10.0)
        monkeypatch.setattr(firing, "_next_spawn_slot", 0.0)

        async def creator(_task_id):
            return "u-1"
        monkeypatch.setattr(firing, "_creator_of", creator)
        written: list[str] = []

        async def fire(task_id):
            # The runner's fire: past the gate it writes its run and its chat row.
            await firing._spawn_spacing_gate(task_id)
            written.append(task_id)

        async def scene():
            first = asyncio.ensure_future(fire("t1"))
            second = asyncio.ensure_future(fire("t2"))
            for _ in range(400):
                if written == ["t1"] and firing._fair_gate().has_waiters():
                    break
                await asyncio.sleep(0.005)
            assert written == ["t1"] and firing._fair_gate().has_waiters()
            graced = background.spawn(asyncio.sleep(1.0), name="graced", owner="a-finish-job",
                                      at_stop=background.FINISH)
            await startup._shutdown_cleanup(startup.logger)
            await asyncio.gather(first, second, return_exceptions=True)
            return second.cancelled(), graced.done()

        cancelled, graced_ended = asyncio.run(scene())
        assert cancelled and graced_ended
        assert written == ["t1"], "the fire that waited at the gate went on during the stop"

class TestACallsTurns:
    """A call's turns start through the starter in the call's own set
    (``ws/phone.py``): the call's end cancels and awaits each, and a stop
    cancels them at once, before the sessions close."""

    @staticmethod
    async def _call_with_a_turn(monkeypatch):
        from ws import phone as ws_phone

        class _Socket:
            async def send_json(self, frame):
                pass
        call = ws_phone._PhoneCall(_Socket())
        call.layer, call.session_id, call.chat_id = object(), "s-call", "c-call"
        began, ended = asyncio.Event(), []

        async def _turn(turn_id, prompt, barge_in_chars):
            began.set()
            try:
                await asyncio.sleep(30)
            finally:
                ended.append(turn_id)
        monkeypatch.setattr(call, "run_turn", _turn)
        await call.on_chat({"type": "chat", "prompt": "hello", "turn": 1})
        await asyncio.wait_for(began.wait(), 5)
        return call, ended

    def test_the_calls_end_cancels_and_awaits_its_turns(self, monkeypatch):
        from core import background

        async def scene():
            call, ended = await self._call_with_a_turn(monkeypatch)
            held = background.running("phone-turns")
            assert held and set(held) <= call.turn_tasks
            call.session_id = ""            # no session of the call's own to close here
            await call.teardown()
            return ended, call.turn_tasks, background.running("phone-turns")
        assert asyncio.run(scene()) == ([1], set(), [])

    def test_a_stop_cancels_a_calls_turn_at_once(self, monkeypatch):
        from core import background

        async def scene():
            _call, ended = await self._call_with_a_turn(monkeypatch)
            started = time.monotonic()
            await background.cancel_all(grace=5.0, timeout=1.0)
            return ended, time.monotonic() - started
        ended, took = asyncio.run(scene())
        assert ended == [1] and took < 2.0, took
