"""Remote sessions at a graceful shutdown.

uvicorn closes the satellite sockets before the lifespan's shutdown runs, so
a close sent then never reaches the satellite and only dropped the session's
security context: the satellite kept the process, the next proxy re-adopted
it with no context, and every hook was refused. A session whose engine is
re-adopted after a restart is now left open, idle or mid-turn; a turn the
shutdown leaves running is marked for its replay.
"""

from __future__ import annotations

import contextlib
import logging
from types import SimpleNamespace

import pytest

import startup
import startup_shutdown
from core.session import session_state


class _Remote:
    def __init__(self, sessions: dict):
        self._sessions = sessions
        self.closed: list[str] = []

    def local_session_ids(self):
        return list(self._sessions)

    async def close_session(self, sid):
        self.closed.append(sid)
        self._sessions.pop(sid, None)


@pytest.mark.asyncio
async def test_re_adoptable_sessions_stay_open_others_close():
    """Claude's sessions and Codex's (an idle one is taken back by the
    satellite's report; one mid-turn is closed by it) stay open with their
    contexts; an engine that takes nothing back closes as before."""
    remote = _Remote({
        "claude-idle": SimpleNamespace(execution_path="claude-code-cli", turn_active=False),
        "claude-turn": SimpleNamespace(execution_path="claude-code-cli", turn_active=True),
        "codex-idle": SimpleNamespace(execution_path="codex-cli", turn_active=False),
        "codex-turn": SimpleNamespace(execution_path="codex-cli", turn_active=True),
        "acme": SimpleNamespace(execution_path="acme-cli", turn_active=False),
    })
    await startup._shutdown_remote_sessions(remote, logging.getLogger("test"))
    assert remote.closed == ["acme"]


@pytest.mark.asyncio
async def test_a_recoverable_pump_is_marked_for_its_replay(monkeypatch):
    from core.events import stream_pump
    from services.scheduler import run_recovery
    aborted: list[str] = []

    class Pump:
        def __init__(self, sid, source_type="dashboard", engine_turn=False):
            self.session_id = sid
            self.source_type = source_type
            self.records_engine_turn = engine_turn
            self._task = None

        def note_cut_by_stop(self):
            return None

        def abort(self):
            aborted.append(self.session_id)

        async def give_back_unsent(self):
            return None                   # carries nothing

        def close_queue(self):
            return None                   # queues nothing

    monkeypatch.setattr(stream_pump, "_active_pumps", {
        "chat-remote": Pump("sess-remote"), "chat-local": Pump("sess-local"),
        "chat-run": Pump("sess-run", "task"),
        # A turn the engine started by itself: what it wrote is kept now, the
        # rest is read after the restart, nothing is replayed.
        "chat-own": Pump("sess-own", engine_turn=True)})
    monkeypatch.setattr(startup_shutdown, "_active_pumps", stream_pump._active_pumps, raising=False)
    monkeypatch.setattr(run_recovery, "is_recovery_eligible",
                        lambda cid: cid in ("chat-remote", "chat-run", "chat-own"))
    try:
        await startup._flush_active_pumps(logging.getLogger("test"))
        assert aborted == ["sess-local", "sess-own"]
        assert "chat-own" not in stream_pump._recovery_suppress_flush
        assert session_state.take_recover_pending("sess-own") is False
        assert "chat-remote" in stream_pump._recovery_suppress_flush
        assert session_state.take_recover_pending("sess-remote") is True
        assert session_state.take_recover_pending("sess-local") is False
        # A run is recovered by its run id: suppressed, never marked.
        assert "chat-run" in stream_pump._recovery_suppress_flush
        assert session_state.take_recover_pending("sess-run") is False
    finally:
        stream_pump._recovery_suppress_flush.discard("chat-remote")
        stream_pump._recovery_suppress_flush.discard("chat-run")
        session_state._sessions.pop("sess-remote", None)


def test_an_idle_session_keeps_its_running_background_work_for_the_boot(temp_db, monkeypatch):
    """A session left open with background work running keeps that work in
    the session index for its take-back after the restart: Claude Code's
    command, and Codex's terminal with its process id. The stop's first
    step reads the sessions itself, ahead of the sessions' step (here
    ``_shutdown_sessions`` never ran)."""
    import asyncio

    from core.events import bg_command_state
    from core.session import session_manager
    _quiet_stop(monkeypatch)
    codex_translator = SimpleNamespace(pending_bg_commands=lambda: [
        {"item_id": "item-1", "process_id": 41, "command": "npm test"}])
    remote = _Remote({
        "s-claude": SimpleNamespace(execution_path="claude-code-cli", turn_active=False),
        "s-codex": SimpleNamespace(execution_path="codex-cli", turn_active=False,
                                   engine_state=SimpleNamespace(translator=codex_translator)),
        "s-acme": SimpleNamespace(execution_path="acme-cli", turn_active=False),
    })
    monkeypatch.setattr(session_manager, "_remote_layer", remote)
    for sid, task in (("s-claude", "b5gxm4wuh"), ("s-codex", "item-1"), ("s-acme", "j-1")):
        reg = bg_command_state.get_bg_command_registry(sid)
        reg.register_spawn(task, f"tu-{sid}", label=f"{task} — the build", description="the build")
        reg.chat_id = f"c-{sid}"
    try:
        asyncio.run(startup_shutdown._give_back_first(logging.getLogger("test")))
        (claude,) = session_state.take_background("s-claude")
        assert claude == {"task_id": "b5gxm4wuh", "tool_use_id": "tu-s-claude",
                          "label": "b5gxm4wuh — the build", "description": "the build", "chat_id": "c-s-claude"}
        (codex,) = session_state.take_background("s-codex")
        assert codex["task_id"] == "item-1" and codex["process_id"] == 41
        assert session_state.take_background("s-acme") == []
        # The mark goes with the read: a second take-back of the id finds none.
        assert session_state.take_background("s-claude") == []
    finally:
        for sid in ("s-claude", "s-codex", "s-acme"):
            bg_command_state._bg_command_registries.pop(sid, None)
            session_state._sessions.pop(sid, None)


def test_background_work_a_stop_left_running_is_watched_again_after_the_take_back():
    """The take-back registers the kept work again before the machine's kept
    lines are read: the registry holds it pending (the reaper spares the
    session, a held line resolves it), and Codex's adapter puts its terminal
    back on the translator's list as started and swept by its turn's end, so
    its late completion is one nobody saw yet and earns its review."""
    from core.events import bg_command_state
    from core.events.common_events import BG_COMMAND_END
    from core.layers.codex.events import CodexEvent
    from core.layers.codex.layer import CodexEventTranslator
    from core.layers.codex.remote import CodexRemoteAdapter
    from core.remote import remote_resume
    jobs = [{"task_id": "item-1", "tool_use_id": "tu-1", "label": "npm test", "description": "npm test",
             "chat_id": "c-1", "process_id": 41}]
    translator = CodexEventTranslator(model="gpt-6.2-sol", supervised_bg=True, session_id="s-back",
                                      supervised_bg_commands=True)
    info = SimpleNamespace(session_id="s-back", engine_state=SimpleNamespace(translator=translator))
    session_state.keep_background("s-back", jobs)
    try:
        remote_resume._restore_background(info, CodexRemoteAdapter(layer=None))
        reg = bg_command_state.get_bg_command_registry("s-back")
        assert reg.has_pending and reg.pending_count == 1 and reg.chat_id == "c-1"
        assert translator._bg_commands == {"item-1": {"process_id": 41, "command": "npm test",
                                                      "started": True, "swept": True}}
        ended = translator.translate(CodexEvent("item/completed", {"threadId": "t-1", "item": {
            "type": "commandExecution", "id": "item-1", "status": "completed", "exitCode": 0}}))
        assert [e.type for e in ended] == [BG_COMMAND_END]
        assert not reg.has_pending and reg.unsurfaced_count == 1
    finally:
        bg_command_state._bg_command_registries.pop("s-back", None)
        session_state._sessions.pop("s-back", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("self_wakes, armed", [(True, False), (False, True)],
                         ids=["claude-reviews-by-itself", "codex-gets-its-review"])
async def test_a_job_that_ended_during_the_downtime_gets_one_review(self_wakes, armed):
    """A job that ended while the platform was away (its kept line resolved
    it at the take-back) arms the platform's review only for an engine that
    does not review by itself: Claude Code's own review is not paid twice."""
    from core.events import bg_command_state
    from services.scheduler import run_readopt

    class _Layer:
        async def session_self_wakes(self, sid):
            return self_wakes
    reg = bg_command_state.get_bg_command_registry("s-ended")
    reg.register_spawn("t-1", "tu-1", label="the build")
    reg.mark_done("t-1", surfaced=False)
    try:
        assert await run_readopt._unseen_for_its_review(_Layer(), "s-ended") is armed
    finally:
        bg_command_state._bg_command_registries.pop("s-ended", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("self_wakes, armed", [(False, True), (True, False)],
                         ids=["codex-gets-its-review", "claude-reviews-by-itself"])
async def test_a_job_that_ended_unseen_arms_the_chats_review_at_the_return(
        temp_db, monkeypatch, self_wakes, armed):
    """A job whose end was read at the take-back and nobody saw arms its
    chat's monitor at the machine's return, with no job still running, on
    an engine that does not review by itself (``_machine_resume_pass``)."""
    import core.session.session_manager as sm
    from core.events import bg_command_state, pump_bg_monitors
    from services.scheduler import run_readopt
    from storage import database as task_store
    task_store.create_chat("c-done", "user-1", "pa", "default")
    task_store.update_chat("c-done", session_id="s-done", execution_target="machine-1")

    class _Layer:
        def session_ids_on(self, machine_id):
            return ["s-done"]

        def remote_stream_severed(self, sid):
            return False

        async def session_self_wakes(self, sid):
            return self_wakes
    monkeypatch.setattr(sm, "_get_remote_layer", _Layer)
    armed_monitors: list[tuple[str, str]] = []
    monkeypatch.setattr(pump_bg_monitors, "arm_bg_monitors",
                        lambda lyr, sid, cid: armed_monitors.append((sid, cid)))
    reg = bg_command_state.get_bg_command_registry("s-done")
    reg.register_spawn("t-1", "tu-1", label="the build")
    reg.mark_done("t-1", surfaced=False)
    try:
        await run_readopt._machine_resume_pass("machine-1", {"s-done"})
    finally:
        bg_command_state._bg_command_registries.pop("s-done", None)
    assert armed_monitors == ([("s-done", "c-done")] if armed else [])


# ---------------------------------------------------------------------------
# The stop as a whole: a stored result in every holder
# ---------------------------------------------------------------------------

_OWNER = "user-admin"


def _stored_runs(chat_id: str) -> list[str]:
    from storage import database as task_store
    raw = (task_store.get_chat(chat_id) or {}).get("pending_delegate_wake") or ""
    return [r.get("run_id") for r in task_store.wake_records(raw)]


def _claimed(chat_id: str) -> list[dict]:
    from storage import database as task_store
    task_store.create_chat(chat_id, _OWNER, "pa")
    task_store.append_pending_delegate_wake(chat_id, f"the report of {chat_id}", person=_OWNER,
                                            role="admin", run_id=f"run-{chat_id}")
    return task_store.claim_pending_wake_records(chat_id)


def _quiet_stop(monkeypatch) -> None:
    """Only what would reach past this test: the pool and the executor stay
    open, no exit timer, no MCP thread, no session index file, no clean-stop
    mark."""
    from core.events.stream_pump import notification_manager as pump_notes
    from core.layers.direct import mcp as direct_mcp
    from core.session import session_manager
    from services.notifications import notification_manager
    from services.scheduler import scheduler
    from storage import pg

    async def _quiet(*a, **k):
        return None
    monkeypatch.setattr(startup_shutdown, "_ARM_EXIT_FAILSAFE", False)
    monkeypatch.setattr(pg, "shutdown_db_executor", lambda *a, **k: None)
    monkeypatch.setattr(pg, "close_pool", lambda *a, **k: None)
    monkeypatch.setattr(direct_mcp, "stop_mcp_thread", lambda *a, **k: None)
    monkeypatch.setattr(session_state, "flush_session_index", lambda *a, **k: None)
    monkeypatch.setattr(startup_shutdown, "_note_the_clean_stop", lambda *a, **k: None)
    monkeypatch.setattr(session_manager, "_remote_layer", None)
    monkeypatch.setattr(scheduler, "stop", lambda: None)    # never started here
    monkeypatch.setattr(pump_notes, "fire_ephemeral", _quiet)
    monkeypatch.setattr(notification_manager, "fire_notification", _quiet)


def _link_closed(monkeypatch) -> None:
    """uvicorn closed the computer's socket: its machine is away."""
    from core.remote import satellite_connection

    async def _drained(timeout):
        return True
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: SimpleNamespace(
        drain_persists=_drained, is_pty_in_grace=lambda machine_id: True))


def _page_pump(chat_id: str, records: list[dict], produce):
    """A page's turn on ``chat_id`` carrying ``records``, its producer
    ``produce(pump, event_queue)``, registered as a running pump."""
    import asyncio

    from core.events import stream_pump
    queue: asyncio.Queue = asyncio.Queue()
    holder: dict = {}

    async def _producer():
        await asyncio.sleep(0)
        await produce(holder["pump"], queue)
    producer = asyncio.get_running_loop().create_task(_producer())
    pump = holder["pump"] = stream_pump.ChatStreamPump(
        chat_id=chat_id, session_id=f"s-{chat_id}", producer=producer, event_queue=queue, perm_queue=None)
    pump.carried = list(records)
    stream_pump._active_pumps[chat_id] = pump
    pump.start()
    return pump, producer


@pytest.mark.asyncio
async def test_the_stop_puts_back_a_result_from_every_holder(temp_db, monkeypatch):
    """The computer's link is closed first (uvicorn closes the sockets), then
    the lifespan's stop runs in its real order (``_stop_workers``,
    ``_shutdown_sessions`` under its bound, ``_shutdown_cleanup``) with a
    stored result in each holder: a page's turn left for the boot's replay
    that never sent, one whose send meets the closed link, a terminal on the
    computer, a pump's queued system prompt, a start waiting past its slot.
    Each is back in the store once; the one a sent turn carried is not."""
    import asyncio

    from core import background, concurrency
    from core.events import stream_pump
    from core.events.common_events import PRODUCER_DONE, CommonEvent
    from core.execution_layer import watching_prompt
    from core.session import (
        chat_rebuild,
        interactive_session as isess,
        session_delivery,
    )
    from core.session.state import pump_bridge
    from services.scheduler import delivery, run_recovery
    from tests._terminal import register
    from tests.remote.test_remote_send_dead_session import _layer_with_live_session
    _quiet_stop(monkeypatch)
    monkeypatch.setattr(pump_bridge, "_queue_pump_message_fn", startup._queue_on_pump)
    monkeypatch.setattr(run_recovery, "is_recovery_eligible", lambda chat: chat != "c-d")
    concurrency.init()
    forever = asyncio.Event()

    async def _waits(pump, queue):                      # its scope, its rows, the lock
        await forever.wait()

    async def _into_the_closed_link(pump, queue):
        layer, _info = _layer_with_live_session(RuntimeError("Satellite m-1 is not connected"))
        await held["link"].wait()                       # it sends in the stop's first seconds
        with watching_prompt(pump):
            async for event in layer.send_message("sess-1", "the report"):
                await queue.put(event)
        await queue.put(CommonEvent(type=PRODUCER_DONE, data={}))

    async def _sent(pump, queue):
        assert pump.handed()                            # its frame went out before the stop
        await forever.wait()

    held: dict = {"link": asyncio.Event()}

    async def _role_after_wait(*a, **k):
        held["waiting"].set()
        await forever.wait()

    async def _reserve(*a, **k):
        return "reserved"

    async def _rebuild(chat_id, text, **kw):
        return await delivery._reserve_and_spawn(
            None, None, "s-c-d", "pa", text, user_sub=_OWNER, role="admin", chat_id=chat_id, chat_row=None,
            exec_path="claude-code-cli", target="m-1", built=None, compute_row=None, pin="",
            vis=SimpleNamespace(available_scopes=()), username="", dead=None, fresh=False, live_ids=(),
            permission_mode="default", client_type="", build=chat_rebuild.AS_WAKE, driven_by="", cap="")
    monkeypatch.setattr(concurrency, "reserve_background", _reserve)
    monkeypatch.setattr("services.scheduler.wake_session._role_after_wait", _role_after_wait)
    monkeypatch.setattr("services.scheduler.wake_session._release_wake_slot", lambda *a: None)
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)

    producers, terminal = [], None
    try:
        for chat, produce in (("c-a", _waits), ("c-link", _into_the_closed_link), ("c-sent", _sent)):
            _pump, producer = _page_pump(chat, _claimed(chat), produce)
            producers.append(producer)
        queued, producer = _page_pump("c-c", [], _waits)
        producers.append(producer)
        queued.system_queue_consumer = True
        outcome = await session_delivery.deliver_prompt(
            "c-c", "the report of c-c", source="delegate_result_replay", session_id="s-c-c", agent="pa",
            role="admin", allow_pty=False, allow_ws=False, records=_claimed("c-c"))
        assert outcome.path == "pump"
        terminal = await register(session_id="s-c-b", chat_id="c-b", agent_name="pa")
        terminal._turn_open = True
        (record,) = _claimed("c-b")
        assert terminal.queue_prompt(record["prompt"], "delegate_result_replay", chat_id="c-b",
                                     note=True, record=record)
        held["waiting"] = asyncio.Event()
        task_records = _claimed("c-d")
        background.spawn(delivery._redeliver_group(
            {"id": "c-d", "agent": "pa", "user_sub": _OWNER}, task_records, person=_OWNER, role="admin",
            by=""), name="sweep-group", owner="test")
        await asyncio.wait_for(held["waiting"].wait(), 5)
        assert all(_stored_runs(c) == [] for c in ("c-a", "c-link", "c-sent", "c-c", "c-b", "c-d"))

        _link_closed(monkeypatch)
        held["link"].set()
        log = logging.getLogger("test")
        # The sessions' step stalls (a close that hangs): the bound cuts it,
        # as the lifespan's 30 s would. What was given back is back already.
        from services.scheduler import scheduler as _scheduler

        async def _stalls():
            await forever.wait()
        monkeypatch.setattr(_scheduler, "shutdown", _stalls)
        await startup._stop_workers()
        await startup._give_back_first(log)
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(startup._shutdown_sessions(log), timeout=0.5)
        await asyncio.sleep(0.3)                        # the closed link's turn ends
        for chat in ("c-a", "c-link", "c-c", "c-b"):
            assert _stored_runs(chat) == [f"run-{chat}"], chat
        await startup._shutdown_cleanup(log)            # a start in flight goes back in its cancel
        assert _stored_runs("c-d") == ["run-c-d"]
        assert _stored_runs("c-sent") == []
    finally:
        forever.set()
        for producer in producers:
            producer.cancel()
        for chat in ("c-a", "c-link", "c-sent", "c-c"):
            stream_pump._active_pumps.pop(chat, None)
            stream_pump._recovery_suppress_flush.discard(chat)
            stream_pump._chat_streaming_state.pop(chat, None)
        if terminal is not None:
            terminal._on_a_computer = False
            await terminal.close(reason="test-teardown")
        isess._sessions.clear()


def test_a_kept_list_is_not_restored_onto_a_new_process_of_the_same_id(monkeypatch):
    """The stop kept a session's running background work for its take-back.
    The computer restarted meanwhile and the chat's next turn starts a new
    process under the same id: the kept list was the old process's, so a
    later take-back of the new one restores nothing."""
    monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
    sid = "s-new-life"
    session_state.keep_background(sid, [{"task_id": "t-1", "label": "the build"}])
    try:
        session_state.register_session_state(sid, "default", None)
        assert session_state.take_background(sid) == []
    finally:
        session_state._sessions.pop(sid, None)
        session_state.cleanup_session_permission_state(sid)
