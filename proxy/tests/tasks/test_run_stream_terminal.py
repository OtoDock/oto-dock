"""The run stream's terminal frame (``GET /v1/tasks/runs/{id}/stream``).

A row that already ended asks the run vocabulary's ``is_terminal`` — a
``limit_exceeded`` row (a run the usage check blocked before it ran, which
no scheduler task ever publishes an end for) replays and closes with
``done`` instead of keep-alives forever.

The cancel stream: the runner is the one sender of ``done``, after the row
is stamped (``run_end.end``); the producer's own three ``done`` frames are
gone (they were early, unheard after a cancel, or a word the row did not
read); the loop asks the row once after the subscribe and on every
keep-alive tick; a frame broadcast after the run ended is dropped, not
buffered. The ordering pins read the LIVE row at the moment the frame lands
— never a patched ``get_run`` or ``_broadcast``.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from core.concurrency_scan import Admission
from core.events.common_events import DONE, METADATA, TEXT, CommonEvent
from core.execution_layer import ResumeVerdict
from services.scheduler import interactive, run_end, runner, scheduler, shared
from storage import database as task_store
from storage.automation import run_status
from tests._compute import serve
from tests.tasks._run_rows import set_status

pytestmark = pytest.mark.asyncio


async def _stream(monkeypatch, row: dict) -> list[str]:
    from api.tasks import tasks as tasks_api
    from auth.providers import UserContext
    admin = UserContext(sub="api-key", email="api@internal", name="API Key",
                        role="admin", agents=[], is_api_key=True)

    async def _user(_request):
        return admin

    monkeypatch.setattr(tasks_api, "get_current_user", _user)
    monkeypatch.setattr(tasks_api.task_store, "get_run", lambda _rid: dict(row))
    monkeypatch.setattr(tasks_api, "_check_run_access", lambda _run, _user: None)

    async def _never(_run_id):
        raise AssertionError("a terminal row never subscribes to the scheduler")

    monkeypatch.setattr(tasks_api.scheduler, "subscribe_run", _never)
    resp = await tasks_api.stream_run_output(row["id"], SimpleNamespace())
    lines: list[str] = []
    async for chunk in resp.body_iterator:
        lines.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))
    return lines


@pytest.mark.parametrize("status", sorted(run_status.TERMINAL))
async def test_every_terminal_row_replays_and_closes(monkeypatch, status):
    row = {"id": "run-t", "status": status, "output_text": "", "agent": "a", "scope": "agent"}
    lines = await _stream(monkeypatch, row)
    assert len(lines) == 1 and '"type": "done"' in lines[0] and f'"status": "{status}"' in lines[0]


async def test_a_limit_blocked_run_no_longer_streams_keepalives_forever(monkeypatch):
    row = {"id": "run-l", "status": run_status.LIMIT_EXCEEDED, "output_text": "",
           "agent": "a", "scope": "agent"}
    lines = await _stream(monkeypatch, row)
    assert lines == ['data: {"type": "done", "status": "limit_exceeded"}\n\n']


# ---------------------------------------------------------------------------
# The runner's end: the stamp, then the frame
# ---------------------------------------------------------------------------

class _SnapQueue(asyncio.Queue):
    """A subscriber that records the LIVE row's status as each frame lands."""

    def __init__(self, run_id: str):
        super().__init__()
        self.run_id = run_id
        self.seen: list[tuple[dict, str | None]] = []
        self.first_text = asyncio.Event()

    async def put(self, event):
        row = task_store.get_run(self.run_id)
        self.seen.append((event, row["status"] if row else None))
        if event.get("type") == "text":
            self.first_text.set()
        await super().put(event)

    def dones(self) -> list[tuple[dict, str | None]]:
        return [(e, s) for e, s in self.seen if e.get("type") == "done"]


def _registries_clear(run_id: str, task_id: str) -> bool:
    return (run_id not in shared._run_event_buffer
            and run_id not in shared._run_subscribers
            and run_id not in shared._user_cancelled_runs
            and run_id not in shared._platform_interrupts
            and shared._active_task_ids.get(task_id) != run_id)


async def test_end_run_stamps_then_tells_and_the_word_is_the_rows(temp_db):
    run_id = "run-end1"
    temp_db.create_run(run_id, "t1", "agent-x", "manual", None, "p")
    shared._run_event_buffer[run_id] = []
    q = _SnapQueue(run_id)
    shared._run_subscribers.setdefault(run_id, []).append(q)
    try:
        await run_end.end(run_id, run_end.stopped_by_person(completed_at=shared.now_iso()))
        assert q.dones() == [({"type": "done", "status": run_status.CANCELLED}, run_status.CANCELLED)]
        assert temp_db.get_run(run_id)["error_message"] == "Interrupted by user"
        # ``done`` is the last frame: the buffer and the subscribers retired with it.
        assert run_id not in shared._run_event_buffer and run_id not in shared._run_subscribers
        await runner._broadcast(run_id, {"type": "text", "text": "tail"})
        assert q.qsize() == 1
    finally:
        shared._run_event_buffer.pop(run_id, None)
        shared._run_subscribers.pop(run_id, None)


async def test_a_frame_after_the_run_ended_is_dropped_not_buffered(temp_db):
    run_id = "run-late"
    q: asyncio.Queue = asyncio.Queue()
    shared._run_subscribers.setdefault(run_id, []).append(q)
    try:
        assert run_id not in shared._run_event_buffer
        await runner._broadcast(run_id, {"type": "text", "text": "tail"})
        assert run_id not in shared._run_event_buffer
        assert q.empty()
    finally:
        shared._run_subscribers.pop(run_id, None)


# ---------------------------------------------------------------------------
# The loop asks the row
# ---------------------------------------------------------------------------

async def _live_stream(monkeypatch, run_id: str, *, keepalive: float = 0.5,
                       after_subscribe=None) -> list[str]:
    """The endpoint over the real store and the real ``subscribe_run``;
    ``after_subscribe(q)`` runs once the queue is registered (a stamp with
    no broadcast, a queued frame) — the assertions read the row and the
    frames, never a patched lookup."""
    from api.tasks import tasks as tasks_api
    from auth.providers import UserContext
    admin = UserContext(sub="api-key", email="api@internal", name="API Key",
                        role="admin", agents=[], is_api_key=True)

    async def _user(_request):
        return admin

    real_subscribe = scheduler.subscribe_run

    async def _subscribe(rid):
        q = await real_subscribe(rid)
        if after_subscribe is not None:
            after_subscribe(q)
        return q

    monkeypatch.setattr(tasks_api, "get_current_user", _user)
    monkeypatch.setattr(tasks_api, "_check_run_access", lambda _run, _user: None)
    monkeypatch.setattr(tasks_api.run_stream, "KEEPALIVE_S", keepalive)
    monkeypatch.setattr(tasks_api.scheduler, "subscribe_run", _subscribe)
    resp = await tasks_api.stream_run_output(run_id, SimpleNamespace())
    lines: list[str] = []
    async for chunk in resp.body_iterator:
        lines.append(chunk if isinstance(chunk, str) else chunk.decode("utf-8"))
    return lines


def _dones(lines: list[str]) -> list[str]:
    return [ln for ln in lines if '"type": "done"' in ln]


async def test_a_stamp_with_no_broadcast_closes_the_stream_on_the_next_tick(temp_db, monkeypatch):
    run_id = "run-tick"
    temp_db.create_run(run_id, "t1", "agent-x", "manual", None, "p")
    set_status(run_id, run_status.RUNNING)

    async def _stamp_later():
        await asyncio.sleep(0.15)
        task_store.end_run(run_id, run_status.CANCELLED)

    stamp = asyncio.ensure_future(_stamp_later())
    try:
        lines = await asyncio.wait_for(_live_stream(monkeypatch, run_id, keepalive=0.05), 5)
    finally:
        await stamp
    assert lines[0] == 'data: {"type": "status", "status": "running"}\n\n'
    assert ": keep-alive\n\n" in lines
    assert _dones(lines) == ['data: {"type": "done", "status": "cancelled"}\n\n']
    assert lines[-1] == _dones(lines)[0]
    assert run_id not in shared._run_subscribers


async def test_a_row_that_ended_between_the_precheck_and_the_subscribe_closes_at_once(temp_db, monkeypatch):
    run_id = "run-gap"
    temp_db.create_run(run_id, "t1", "agent-x", "manual", None, "p")
    set_status(run_id, run_status.RUNNING)
    # The subscribe replays the buffer (the runner appends every frame there
    # while the run lives); the stamp lands in the gap.
    shared._run_event_buffer[run_id] = [{"type": "text", "text": "partial"}]

    def _ended(_q):
        task_store.end_run(run_id, run_status.COMPLETED, output_text="partial")

    try:
        lines = await asyncio.wait_for(_live_stream(monkeypatch, run_id, keepalive=5.0, after_subscribe=_ended), 5)
    finally:
        shared._run_event_buffer.pop(run_id, None)
    assert lines == [
        'data: {"type": "status", "status": "running"}\n\n',
        'data: {"type": "text", "text": "partial"}\n\n',
        'data: {"type": "done", "status": "completed"}\n\n',
    ]


async def test_a_queued_done_and_a_terminal_row_yield_exactly_one_done(temp_db, monkeypatch):
    run_id = "run-both"
    temp_db.create_run(run_id, "t1", "agent-x", "manual", None, "p")
    set_status(run_id, run_status.RUNNING)

    def _both(q):
        task_store.end_run(run_id, run_status.CANCELLED)
        q.put_nowait({"type": "done", "status": run_status.CANCELLED})

    lines = await asyncio.wait_for(_live_stream(monkeypatch, run_id, keepalive=5.0, after_subscribe=_both), 5)
    assert _dones(lines) == ['data: {"type": "done", "status": "cancelled"}\n\n']


async def test_a_terminal_row_read_with_no_text_yet_replays_the_output(temp_db, monkeypatch):
    run_id = "run-out"
    temp_db.create_run(run_id, "t1", "agent-x", "manual", None, "p")
    set_status(run_id, run_status.RUNNING)

    def _ended(_q):
        task_store.end_run(run_id, run_status.COMPLETED, output_text="final answer")

    lines = await asyncio.wait_for(_live_stream(monkeypatch, run_id, keepalive=5.0, after_subscribe=_ended), 5)
    assert lines[1:] == [
        'data: {"type": "text", "text": "final answer"}\n\n',
        'data: {"type": "done", "status": "completed"}\n\n',
    ]


async def test_the_runners_end_reaches_a_live_subscriber_through_the_queue(temp_db, monkeypatch):
    run_id = "run-live"
    temp_db.create_run(run_id, "t1", "agent-x", "manual", None, "p")
    set_status(run_id, run_status.RUNNING)
    shared._run_event_buffer[run_id] = []

    async def _end_later():
        await asyncio.sleep(0.1)
        await run_end.end(run_id, run_end.finished(output_text="x", completed_at=shared.now_iso()))

    ending = asyncio.ensure_future(_end_later())
    try:
        lines = await asyncio.wait_for(_live_stream(monkeypatch, run_id, keepalive=5.0), 5)
    finally:
        await ending
        shared._run_event_buffer.pop(run_id, None)
    assert lines == [
        'data: {"type": "status", "status": "running"}\n\n',
        'data: {"type": "done", "status": "completed"}\n\n',
    ]


# ---------------------------------------------------------------------------
# The run itself: a cancel mid-flight, a run left to complete
# ---------------------------------------------------------------------------

class _Layer:
    """One text frame and the turn's end; then — when asked to hold — the
    turn stays open until the session is closed (the cancel handler's
    ``close_session``), yields one trailing frame (the closing CLI's tail)
    and returns, the way the CLI reader returns on EOF."""

    def __init__(self, *, hold: bool):
        self.hold = hold
        self._closed = asyncio.Event()
        self._locks: dict[str, asyncio.Lock] = {}
        self.closes = 0

    @asynccontextmanager
    async def session_lock(self, session_id):
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            yield

    async def start_session(self, session_id, agent_cfg):
        pass

    async def close_session(self, session_id):
        self.closes += 1
        self._closed.set()

    async def send_message(self, session_id, prompt, **kw):
        yield CommonEvent(type=TEXT, data={"content": "1\n2\n"})
        yield CommonEvent(type=DONE, data={})
        if self.hold:
            await self._closed.wait()
            yield CommonEvent(type=TEXT, data={"content": "3\n"})

    async def wait_for_bg_subagents(self, session_id, timeout=0.0):
        return 0

    async def drain_bg_commands(self, session_id, *, budget=0.0):
        return False

    async def is_session_alive(self, session_id):
        return not self._closed.is_set()

    def remote_stream_severed(self, session_id):
        return False

    def session_idle_seconds(self, session_id):
        return 0.0

    async def probe_session_process_dead(self, session_id):
        return False

    async def prepare_resume(self, session_id):
        pass

    async def can_resume_session(self, *a, **k):
        return ResumeVerdict.FRESH


@asynccontextmanager
async def _instant_slot(session_id, target="", execution_path=None, ring_key=""):
    yield Admission(True)


def _drive(monkeypatch, layer: _Layer, task: shared.TaskDefinition, run_id: str,
           session_id: str, *, reopened: dict | None = None) -> tuple[asyncio.Task, _SnapQueue]:
    """``_run_task`` the way ``_execute_task`` launches it: the run row, the
    dedup reservation and the running-tasks registry set; the builders and
    the slot patched; a snapshotting subscriber registered up front.
    ``reopened``: the run's row as the restart's reopen hands it."""
    from core import concurrency
    from core.config import task_config_builder
    from core.session import session_manager, session_state
    from services.remote import remote_status

    async def _cfg(agent, task_def, sid, **kw):
        return SimpleNamespace(placement_sub=None, execution_target="local", execution_path="claude-code-cli",
                               interactive=False, resume=False, extra_env={}, chat_id="")

    monkeypatch.setattr(task_config_builder, "build_task_agent_config", _cfg)
    monkeypatch.setattr(task_config_builder, "resolve_task_identity",
                        lambda *a, **k: task_config_builder.TaskIdentity("", "manager", "agent", None))
    monkeypatch.setattr(session_manager, "get_execution_layer", lambda *a, **k: layer)
    monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
    # A run of the platform's place takes its slot on the compute machine
    # that serves (with none it would wait for one before its slot).
    serve(monkeypatch)
    monkeypatch.setattr(concurrency, "task_slot", _instant_slot)
    monkeypatch.setattr("configuration.models.get_cli_model", lambda agent, layer=None: "test-model")
    monkeypatch.setattr(session_state, "_save_sessions", lambda: None)

    task_store.create_run(run_id, task.id, task.agent, "manual", None, task.prompt,
                          "one-time", task.scope, None)
    shared._active_task_ids[task.id] = run_id
    q = _SnapQueue(run_id)
    shared._run_subscribers.setdefault(run_id, []).append(q)
    t = asyncio.get_running_loop().create_task(
        runner._run_task(run_id, session_id, task, task.prompt, "manual", None, 1, reopened=reopened))
    shared._running_tasks[run_id] = t
    t.add_done_callback(lambda _: shared._running_tasks.pop(run_id, None))
    return t, q


async def _settle(chat_id: str) -> None:
    """The pump outlives ``_run_task`` on a cancel (the shield keeps it): wait
    for it, then clear what a pump leaves in memory."""
    from core.events import chat_writer, stream_pump
    pump = stream_pump._active_pumps.get(chat_id)
    if pump is not None and pump._task is not None:
        await asyncio.wait_for(asyncio.shield(pump._task), 10)
    await chat_writer.drain(chat_id, timeout=5.0)
    stream_pump._active_pumps.pop(chat_id, None)
    stream_pump._chat_streaming_state.pop(chat_id, None)


def _task(task_id: str) -> shared.TaskDefinition:
    return shared.TaskDefinition(id=task_id, name="count", agent="agent-x", prompt="count",
                                 scope="agent", notification_mode="none")


async def test_a_cancel_mid_flight_closes_the_live_stream_with_the_rows_verdict(temp_db, monkeypatch):
    run_id, session_id = "run-cx1", "11111111-1111-4111-8111-111111111111"
    layer = _Layer(hold=True)
    t, q = _drive(monkeypatch, layer, _task("t-cx1"), run_id, session_id)
    try:
        await asyncio.wait_for(q.first_text.wait(), 10)
        assert temp_db.get_run(run_id)["status"] == run_status.RUNNING
        assert await scheduler.cancel_run(run_id)
        await asyncio.wait_for(t, 10)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
        shared._run_event_buffer.pop(run_id, None)
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.CANCELLED
    assert row["error_message"] == "Interrupted by user"
    assert row["duration_ms"] is not None  # the body's own handler, not the pre-body end
    assert layer.closes == 1
    # Exactly one done, the row's word, and the row already read it when it landed.
    assert q.dones() == [({"type": "done", "status": run_status.CANCELLED}, run_status.CANCELLED)]
    # The closing CLI's trailing frame never reached the stream or a buffer.
    assert not any(e.get("text") == "3\n" for e, _ in q.seen)
    assert _registries_clear(run_id, "t-cx1")


async def test_a_run_left_to_complete_sends_exactly_one_done_after_the_stamp(temp_db, monkeypatch):
    run_id, session_id = "run-cx2", "22222222-2222-4222-8222-222222222222"
    layer = _Layer(hold=False)
    t, q = _drive(monkeypatch, layer, _task("t-cx2"), run_id, session_id)
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
        shared._run_event_buffer.pop(run_id, None)
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.COMPLETED
    assert row["output_text"] == "1\n2\n"
    assert q.dones() == [({"type": "done", "status": run_status.COMPLETED}, run_status.COMPLETED)]
    assert [e["type"] for e, _ in q.seen] == ["text", "done"]
    assert _registries_clear(run_id, "t-cx2")


class _Spending(_Layer):
    """A turn that costs 0.05 (a per-turn cost, as Codex reports it)."""

    async def send_message(self, session_id, prompt, **kw):
        yield CommonEvent(type=TEXT, data={"content": "1\n2\n"})
        yield CommonEvent(type=METADATA, data={"cost_usd": 0.05, "cost_is_delta": True})
        yield CommonEvent(type=DONE, data={})


@pytest.mark.parametrize(("worker", "reopened"), [(True, False), (False, False), (True, True)],
                         ids=["worker-chat", "own-chat", "reopened-worker-chat"])
async def test_a_run_records_what_its_round_spent(temp_db, monkeypatch, worker, reopened):
    """A worker chat that spent 0.10 in earlier rounds runs one round of
    0.05: the run records 0.05. A run's own chat records its whole cost, and
    so does a worker chat's run the restart reopened: its 0.10 is the round
    it ran before the restart."""
    run_id, session_id = "run-cx6", "66666666-6666-4666-8666-666666666666"
    task = _task("t-cx6")
    chat_id = f"task-{run_id}"
    if worker:
        chat_id = task.target_chat_id = "worker-cx6"
        temp_db.create_chat(chat_id, "", "agent-x", source_type="task")
        temp_db.update_chat(chat_id, total_cost=0.10)
    row = {"id": run_id, "started_at": "2026-01-01T00:00:00+00:00", "prompt_text": task.prompt}
    t, _q = _drive(monkeypatch, _Spending(hold=False), task, run_id, session_id,
                   reopened=row if reopened else None)
    try:
        await asyncio.wait_for(t, 20)
        await _settle(chat_id)
    finally:
        shared._run_subscribers.pop(run_id, None)
        shared._run_event_buffer.pop(run_id, None)
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.COMPLETED
    assert row["cost_usd"] == pytest.approx(0.15 if reopened else 0.05)
    assert temp_db.get_chat(chat_id)["total_cost"] == pytest.approx(0.15 if worker else 0.05)


async def test_the_run_owes_its_report_while_it_runs(temp_db, monkeypatch):
    """A turn the platform drives into the run's chat or session meanwhile
    keeps the task producer (lanes.report_pending); the run's end releases
    the keys it took."""
    from services.scheduler import lanes
    run_id, session_id = "run-cx5", "55555555-5555-4555-8555-555555555555"
    seen: list[bool] = []

    class _Watching(_Layer):
        async def send_message(self, session_id_, prompt, **kw):
            seen.append(lanes.report_pending(f"task-{run_id}", "")
                        and lanes.report_pending("", session_id_))
            async for event in super().send_message(session_id_, prompt, **kw):
                yield event

    t, _q = _drive(monkeypatch, _Watching(hold=False), _task("t-cx5"), run_id, session_id)
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
        shared._run_event_buffer.pop(run_id, None)
    assert seen == [True]
    assert not lanes.report_pending(f"task-{run_id}", session_id)


async def test_the_streams_word_waits_for_the_demotion(temp_db, monkeypatch):
    """A run the runner demotes after a clean turn (an engine error recorded
    by the pump) streams ``done failed`` — the producer's early ``completed``
    was the wrong word and is gone."""
    from core.events import stream_pump
    run_id, session_id = "run-cx3", "33333333-3333-4333-8333-333333333333"
    layer = _Layer(hold=False)
    real_start = stream_pump.ChatStreamPump.start

    def _start(self):
        self.last_error = "Not logged in"
        return real_start(self)

    monkeypatch.setattr(stream_pump.ChatStreamPump, "start", _start)
    t, q = _drive(monkeypatch, layer, _task("t-cx3"), run_id, session_id)
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
        shared._run_event_buffer.pop(run_id, None)
    assert temp_db.get_run(run_id)["status"] == run_status.FAILED
    assert q.dones() == [({"type": "done", "status": run_status.FAILED}, run_status.FAILED)]


async def test_a_turn_the_engine_stopped_fails_the_run_with_its_reason(temp_db, monkeypatch):
    """A declined turn (or a usage limit) the pump recorded as a typed ending
    fails the run with the reason first in its error message, and the run's
    output names it when the turn produced none."""
    from core.events import stream_pump, turn_ending
    run_id, session_id = "run-cx4", "44444444-4444-4444-8444-444444444444"
    layer = _Layer(hold=False)
    real_start = stream_pump.ChatStreamPump.start
    ending = turn_ending.TurnEnding(reason=turn_ending.DECLINED, detail="cyber")

    def _start(self):
        self.last_error = ending.line()
        self.last_ending = ending
        return real_start(self)

    monkeypatch.setattr(stream_pump.ChatStreamPump, "start", _start)
    t, q = _drive(monkeypatch, layer, _task("t-cx4"), run_id, session_id)
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
        shared._run_event_buffer.pop(run_id, None)
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.FAILED
    assert row["error_message"] == "Declined by the model's safety classifier (cyber)."


async def test_a_stopped_ending_leaves_the_run_interrupted_not_failed(temp_db, monkeypatch):
    """A review turn or a queued message met the process the person's Stop
    ended (the pump recorded the ``stopped`` ending and its line as the
    error): the run reads as the person's stop, with no chat flag to say so,
    never as an engine failure: ``cancelled``, "Interrupted by user", its
    output kept (a person's Stop wrote ``completed`` before ``run_end``)."""
    from core.events import stream_pump, turn_ending
    run_id, session_id = "run-cx6", "66666666-6666-4666-8666-666666666666"
    layer = _Layer(hold=False)
    real_start = stream_pump.ChatStreamPump.start
    ending = turn_ending.TurnEnding(reason=turn_ending.STOPPED, detail="CLI process not running")

    def _start(self):
        self.last_error = ending.line()
        self.last_ending = ending
        return real_start(self)

    monkeypatch.setattr(stream_pump.ChatStreamPump, "start", _start)
    t, q = _drive(monkeypatch, layer, _task("t-cx6"), run_id, session_id)
    try:
        await asyncio.wait_for(t, 20)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
        shared._run_event_buffer.pop(run_id, None)
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.CANCELLED
    assert row["error_message"] == "Interrupted by user"
    assert row["output_text"] == "1\n2\n"
    assert q.dones() == [({"type": "done", "status": run_status.CANCELLED}, run_status.CANCELLED)]


async def test_a_cancel_in_the_pre_slot_window_ends_the_row(temp_db, monkeypatch):
    """The first ``await`` of ``_run_task`` (the target resolve) is reachable
    the instant the run id is returned; a cancel there used to leave the
    row ``pending`` forever with the registries reserved."""
    from core.config import task_config_builder
    from services.remote import remote_status
    run_id, task_id = "run-pre1", "t-pre1"
    task = _task(task_id)
    monkeypatch.setattr(task_config_builder, "resolve_task_identity",
                        lambda *a, **k: task_config_builder.TaskIdentity("", "manager", "agent", None))
    monkeypatch.setattr(remote_status, "resolve_execution_target",
                        lambda *a, **k: time.sleep(0.4) or ("local", None))
    task_store.create_run(run_id, task_id, task.agent, "manual", None, task.prompt,
                          "one-time", task.scope, None)
    shared._active_task_ids[task_id] = run_id
    q = _SnapQueue(run_id)
    shared._run_subscribers.setdefault(run_id, []).append(q)
    t = asyncio.get_running_loop().create_task(
        runner._run_task(run_id, "s-pre1", task, task.prompt, "manual", None, 1))
    shared._running_tasks[run_id] = t
    t.add_done_callback(lambda _: shared._running_tasks.pop(run_id, None))
    await asyncio.sleep(0.05)  # inside the thread hop
    assert await scheduler.cancel_run(run_id)
    with pytest.raises(asyncio.CancelledError):
        await t
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.CANCELLED
    assert row["error_message"] == "Interrupted by user"
    assert q.dones() == [({"type": "done", "status": run_status.CANCELLED}, run_status.CANCELLED)]
    assert _registries_clear(run_id, task_id)


# ---------------------------------------------------------------------------
# A Direct LLM worker's continue keeps its conversation
# ---------------------------------------------------------------------------

class _ColdDirectLayer(_Layer):
    """A Direct LLM session no longer in memory: it never resumes from a
    file, and the round must start it again."""

    def __init__(self):
        super().__init__(hold=False)
        self.starts: list[tuple[str, object]] = []

    async def is_session_alive(self, session_id):
        return False

    async def start_session(self, session_id, agent_cfg):
        self.starts.append((session_id, agent_cfg))


async def test_a_direct_workers_continue_keeps_its_id_and_skips_its_prompt_row(temp_db,
                                                                             monkeypatch):
    from core.config import task_config_builder
    run_id, session_id = "run-dc1", "22222222-2222-4222-8222-222222222222"
    layer = _ColdDirectLayer()
    task = _task("t-dc1")
    task.continue_session = session_id
    t, _q = _drive(monkeypatch, layer, task, run_id, session_id)

    async def _direct_cfg(agent, task_def, sid, **kw):
        return SimpleNamespace(placement_sub=None, execution_target="local", execution_path="direct-llm",
                               interactive=False, resume=False, extra_env={}, chat_id="")
    monkeypatch.setattr(task_config_builder, "build_task_agent_config", _direct_cfg)
    try:
        await asyncio.wait_for(t, 15)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
    [(sid, cfg)] = layer.starts
    assert sid == session_id and cfg.resume is True
    prompt_rows = [m for m in task_store.get_chat_messages(f"task-{run_id}")
                   if m["role"] == "user" and m["content"] == "count"]
    assert cfg.extra_env["_RESUME_SKIP_ROW"] == str(prompt_rows[0]["id"])
    assert temp_db.get_run(run_id)["session_id"] == session_id


# ---------------------------------------------------------------------------
# A run's first prompt carries the time and parallel-activity lines
# ---------------------------------------------------------------------------

class _RecordingLayer(_Layer):
    """Records each send's keywords (the engine's turn site stamps the
    prompt when ``inject_time`` rides along)."""

    def __init__(self):
        super().__init__(hold=False)
        self.sends: list[dict] = []

    async def send_message(self, session_id, prompt, **kw):
        from core.session import session_state
        self.sends.append({"prompt": prompt, "zone": session_state.get_session_user_tz(session_id),
                           **kw})
        async for ev in super().send_message(session_id, prompt, **kw):
            yield ev


async def test_a_headless_runs_first_prompt_is_stamped_in_the_tasks_zone(temp_db, monkeypatch):
    run_id, session_id = "run-tz1", "33333333-3333-4333-8333-333333333331"
    layer = _RecordingLayer()
    task = _task("t-tz1")
    task.user_tz = "Europe/Athens"
    t, _q = _drive(monkeypatch, layer, task, run_id, session_id)
    try:
        await asyncio.wait_for(t, 15)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert layer.sends[0]["prompt"] == "count"     # the engine's turn site stamps it
    assert layer.sends[0]["inject_time"] is True
    assert layer.sends[0]["zone"] == "Europe/Athens"


async def test_a_checks_judge_run_gets_no_prelude(temp_db, monkeypatch):
    from services.scheduler import task_kinds
    run_id, session_id = "run-tz2", "33333333-3333-4333-8333-333333333332"
    layer = _RecordingLayer()
    task = _task("t-tz2")
    task.task_type = task_kinds.CHECK
    t, _q = _drive(monkeypatch, layer, task, run_id, session_id)
    try:
        await asyncio.wait_for(t, 15)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert "inject_time" not in layer.sends[0]


@pytest.mark.parametrize("engine,via_argv", [("codex-cli", True), ("claude-code-cli", False)])
async def test_an_interactive_runs_first_prompt_carries_the_time_once(temp_db, monkeypatch, engine, via_argv):
    """The time line on the prompt's own line; the parallel sessions come
    with the start's data (the terminal's start hook), never on the prompt."""
    from core.config import task_config_builder
    from core.session import sibling_awareness
    run_id = f"run-tz3-{via_argv}"
    session_id = f"33333333-3333-4333-8333-33333333333{int(via_argv)}"
    layer = _RecordingLayer()
    task = _task(f"t-tz3-{via_argv}")
    task.user_tz = "UTC"
    t, _q = _drive(monkeypatch, layer, task, run_id, session_id)
    cfg = SimpleNamespace(placement_sub=None, execution_target="local", execution_path=engine, interactive=True,
                          resume=False, extra_env={}, chat_id="", interactive_first_prompt="")

    async def _interactive_cfg(agent, task_def, sid, **kw):
        return cfg
    monkeypatch.setattr(task_config_builder, "build_task_agent_config", _interactive_cfg)
    parallel = ("[Parallel activity — for awareness only, no action needed: "
                "sibling sessions: 'Inbox' (generating). Check one only if your work "
                "depends on it (peek_session / get_task_result).]")

    async def _line(sid):
        return parallel
    monkeypatch.setattr(sibling_awareness, "prelude_line", _line)
    driven: list[str] = []

    async def _run(sid, chat_id, prompt, first_prompt_in_argv, *, run_id=""):
        driven.append(prompt)
        assert first_prompt_in_argv is via_argv
    monkeypatch.setattr(interactive, "_run_interactive_task", _run)
    try:
        await asyncio.wait_for(t, 15)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
    [prompt] = driven
    # One line: the Claude TUI would journal a multi-line prompt as a paste.
    assert prompt.startswith("[Current time: ") and prompt.endswith("] count")
    assert parallel not in prompt
    assert "\n" not in prompt
    assert cfg.interactive_first_prompt == (prompt if via_argv else "")
    assert layer.sends == []      # no pump for a terminal
    # The run's prompt row is the card, an interactive run's too; the argv
    # prompt is noted before the spawn so the rollout's copy is skipped (the
    # PTY path notes where it submits, patched out here).
    import json as _json

    from core.session import transcript_tool_events as TE
    rows = [m for m in task_store.get_chat_messages(f"task-{run_id}") if m["role"] == "user"]
    assert [(m["content"], _json.loads(m["event_data"])["badge"]) for m in rows] == [
        ("count", "task prompt")]
    assert TE.consume_sent_prompt(f"task-{run_id}", prompt) is via_argv


async def test_a_failed_start_takes_the_argv_prompts_note_back(temp_db, monkeypatch):
    """Codex's launch argument is noted before the spawn; a start that fails
    registers no session, so the note would stand for a journal line that
    never comes until the hour: the start's failure drops it."""
    from core.config import task_config_builder
    from core.session import sibling_awareness, transcript_tool_events as TE
    run_id, session_id = "run-argv-fail", "33333333-3333-4333-8333-333333333339"

    class _RefusingLayer(_RecordingLayer):
        async def start_session(self, session_id, agent_cfg):
            raise RuntimeError("the spawn failed")

    layer = _RefusingLayer()
    task = _task("t-argv-fail")
    task.user_tz = "UTC"
    t, _q = _drive(monkeypatch, layer, task, run_id, session_id)
    cfg = SimpleNamespace(placement_sub=None, execution_target="local", execution_path="codex-cli", interactive=True,
                          resume=False, extra_env={}, chat_id="", interactive_first_prompt="")

    async def _interactive_cfg(agent, task_def, sid, **kw):
        return cfg
    monkeypatch.setattr(task_config_builder, "build_task_agent_config", _interactive_cfg)

    async def _line(sid):
        return ""
    monkeypatch.setattr(sibling_awareness, "prelude_line", _line)
    TE._sent_prompts.pop(f"task-{run_id}", None)
    try:
        await asyncio.wait_for(t, 15)
        await _settle(f"task-{run_id}")
    finally:
        shared._run_subscribers.pop(run_id, None)
    assert cfg.interactive_first_prompt.endswith("count")
    assert temp_db.get_run(run_id)["status"] == run_status.FAILED
    assert f"task-{run_id}" not in TE._sent_prompts
