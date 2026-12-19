"""Graceful abort must keep a delegated/task lane's session warm.

The failure it guards: dashboard Stop on a delegated worker ran the
graceful path end-to-end (soft interrupt, turn closed, CLI + subagent
children survived) — then the run's turn-end branch closed the session off
``last_turn_aborted`` alone, killing the warm CLI and its 8 in-flight
subagents. The close now consults ``last_abort_graceful`` (stamped by every
dashboard abort site alongside the aborted flag): graceful → keep warm for
the idle reaper, exactly like a dashboard chat; hard/crash/PTY → close as
before.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.scheduler.scheduler import _post_run_session_action
from tests.tasks._run_rows import set_status

# --- The close decision -----------------------------------------------------

def test_completed_run_never_closes():
    assert _post_run_session_action({"last_turn_aborted": False}) == (
        "completed", False)
    assert _post_run_session_action(None) == ("completed", False)


def test_graceful_abort_keeps_session_warm():
    row = {"last_turn_aborted": True, "last_abort_graceful": True}
    assert _post_run_session_action(row) == ("user_interrupted", True)


def test_hard_abort_closes():
    row = {"last_turn_aborted": True, "last_abort_graceful": False}
    assert _post_run_session_action(row) == ("user_interrupted", False)
    # PTY stops / crashes never stamp the graceful flag at all.
    assert _post_run_session_action({"last_turn_aborted": True}) == (
        "user_interrupted", False)


def test_stale_graceful_without_abort_is_ignored():
    # Step 1 clears both flags per round; even if a stale graceful=True
    # survived, it must not matter without last_turn_aborted.
    row = {"last_turn_aborted": False, "last_abort_graceful": True}
    assert _post_run_session_action(row) == ("completed", False)


# --- Subscription seat accounting on re-bind --------------------------------

def _bind(session_id, sub_id, monkeypatch, calls):
    from services.engines import subscription_pool as pool
    monkeypatch.setattr(
        pool.subscription_store, "upsert_session_binding",
        lambda *a, **k: None)
    monkeypatch.setattr(
        pool.subscription_store, "decrement_active_sessions",
        calls.append)
    pool.bind_session(session_id, sub_id)


def test_fresh_bind_releases_nothing(monkeypatch):
    from services.engines import subscription_pool as pool
    calls: list[str] = []
    sid = "seat-fresh-1"
    pool._session_subscriptions.pop(sid, None)
    try:
        _bind(sid, "sub-A", monkeypatch, calls)
        assert calls == []
    finally:
        pool._session_subscriptions.pop(sid, None)


@pytest.mark.parametrize("second_sub", ["sub-A", "sub-B"])
def test_rebind_releases_replaced_seat(monkeypatch, second_sub):
    """A warm continue round acquires a FRESH seat before re-binding — the
    replaced binding's seat must be released, same-sub included (two
    increments, one binding, one eventual release = +1 leak per round)."""
    from services.engines import subscription_pool as pool
    calls: list[str] = []
    sid = "seat-rebind-1"
    pool._session_subscriptions.pop(sid, None)
    try:
        _bind(sid, "sub-A", monkeypatch, calls)
        _bind(sid, second_sub, monkeypatch, calls)
        assert calls == ["sub-A"]
        assert pool._session_subscriptions[sid] == second_sub
    finally:
        pool._session_subscriptions.pop(sid, None)


# --- Idle-reaper leash (pending subagents / recent hooks) -------------------

def test_reaper_leash_pending_subagents(temp_db):
    from core.remote.remote_execution import _idle_session_has_pending_work
    from core.session.session_state import (
        get_subagent_registry,
        reset_subagent_registry,
    )
    sid = "leash-sess-1"
    reset_subagent_registry(sid)
    now = time.monotonic()
    assert _idle_session_has_pending_work(sid, now, 900.0) is False
    reg = get_subagent_registry(sid)
    reg.register_spawn("task1", "tu1")
    assert _idle_session_has_pending_work(sid, now, 900.0) is True
    reg.mark_done("task1")
    assert _idle_session_has_pending_work(sid, now, 900.0) is False


def test_reaper_leash_fresh_boot_no_hook_activity(temp_db):
    """The 0 that get_hook_activity returns for a hook-less session must not
    read as 'active at boot': with now < idle_timeout (a host up less than
    the timeout — every fresh CI VM and freshly booted server),
    `now - 0 <= idle_timeout` held the leash and suppressed reaping."""
    from core.remote.remote_execution import _idle_session_has_pending_work
    from core.session.session_state import reset_subagent_registry
    sid = "leash-sess-fresh-boot"
    reset_subagent_registry(sid)
    assert _idle_session_has_pending_work(sid, 300.0, 900.0) is False


def test_reaper_leash_recent_hook_activity(temp_db, monkeypatch):
    from core.remote import remote_execution as rex
    from core.session import session_state
    sid = "leash-sess-2"
    now = time.monotonic()
    monkeypatch.setattr(session_state, "get_hook_activity",
                        lambda s: now - 10.0)
    assert rex._idle_session_has_pending_work(sid, now, 900.0) is True
    monkeypatch.setattr(session_state, "get_hook_activity",
                        lambda s: now - 5000.0)
    assert rex._idle_session_has_pending_work(sid, now, 900.0) is False


# --- Chat delete closes the live session ------------------------------------

@pytest.mark.asyncio
async def test_delete_chat_closes_remote_session(monkeypatch):
    from core.session import session_manager
    from services.agents import chat_removal

    closed: list[str] = []
    remote = MagicMock()
    remote._sessions = {"sess-del-1": object()}
    remote.machine_of_session = lambda _sid: "m-away"
    remote.is_session_grace_held = lambda _sid: False
    remote.close_session = AsyncMock(side_effect=closed.append)
    monkeypatch.setattr(session_manager, "_remote_layer", remote)

    # Its machine is away: the record of a chat that is gone goes all the same.
    await chat_removal._close_live({"session_id": "sess-del-1", "agent": "pa"})
    assert closed == ["sess-del-1"]


@pytest.mark.asyncio
async def test_delete_chat_noop_without_live_session(monkeypatch):
    from core.session import session_manager
    from services.agents import chat_removal
    monkeypatch.setattr(session_manager, "_remote_layer", None)
    # No registry holds the session — must be a silent no-op.
    await chat_removal._close_live({"session_id": "sess-del-absent", "agent": "pa"})
    await chat_removal._close_live({"session_id": "", "agent": "pa"})


# --- A2: warm-session reuse decision ----------------------------------------

class _Info:
    def __init__(self, machine_id="m-1", alive=True, cli_dead=False,
                 turn_active=False):
        self.machine_id = machine_id
        self.alive = alive
        self.cli_dead = cli_dead
        self.turn_active = turn_active
        self.files_synced = True
        self.compute = False


class _Cfg:
    def __init__(self, execution_target="m-1"):
        self.execution_target = execution_target


def _mk_remote(monkeypatch, sid, info, *, proc_dead=False, is_task=True):
    from core.session import session_manager, session_state as _state
    remote = MagicMock()
    remote._sessions = {sid: info} if info else {}
    remote.is_session_process_dead = AsyncMock(return_value=proc_dead)
    monkeypatch.setattr(session_manager, "_remote_layer", remote)
    if is_task:
        _state._sessions[sid] = {"is_task": True}
    else:
        _state._sessions.pop(sid, None)
    return remote


@pytest.mark.asyncio
async def test_reuse_warm_remote_task_session(monkeypatch):
    from services.scheduler.scheduler import _try_reuse_warm_session
    sid = "reuse-sess-1"
    remote = _mk_remote(monkeypatch, sid, _Info())
    assert await _try_reuse_warm_session(remote, _Cfg(), sid, "run-1") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "no_info", "not_alive", "cli_dead", "turn_active",
    "machine_mismatch", "not_task", "proc_dead", "local_layer",
])
async def test_reuse_vetoes(monkeypatch, case):
    from services.scheduler.scheduler import _try_reuse_warm_session
    sid = f"reuse-veto-{case}"
    info = _Info()
    kwargs = dict(proc_dead=False, is_task=True)
    cfg = _Cfg()
    if case == "no_info":
        info = None
    elif case == "not_alive":
        info.alive = False
    elif case == "cli_dead":
        info.cli_dead = True
    elif case == "turn_active":
        info.turn_active = True
    elif case == "machine_mismatch":
        cfg = _Cfg(execution_target="m-OTHER")
    elif case == "not_task":
        kwargs["is_task"] = False
    elif case == "proc_dead":
        kwargs["proc_dead"] = True
    remote = _mk_remote(monkeypatch, sid, info, **kwargs)
    layer = MagicMock() if case == "local_layer" else remote
    assert await _try_reuse_warm_session(layer, cfg, sid, "run-1") is False


# --- A2: run-start lane gate (wait healthy, reap wedged, veto reuse) --------

def test_lane_pump_wedged_states(monkeypatch):
    from core.session import session_manager
    from services.scheduler.scheduler import _lane_pump_wedged
    sid = "wedge-sess-1"
    pump = MagicMock()
    pump.session_id = sid

    remote = MagicMock()
    remote._sessions = {sid: _Info()}
    remote.remote_stream_severed = MagicMock(return_value=False)
    monkeypatch.setattr(session_manager, "_remote_layer", remote)
    assert _lane_pump_wedged(pump) is False          # healthy remote
    remote.remote_stream_severed = MagicMock(return_value=True)
    assert _lane_pump_wedged(pump) is True           # severed stream
    remote.remote_stream_severed = MagicMock(return_value=False)
    remote._sessions[sid].cli_dead = True
    assert _lane_pump_wedged(pump) is True           # dead CLI
    remote._sessions = {}
    monkeypatch.setattr(session_manager, "_remote_layer", None)
    assert _lane_pump_wedged(pump) is True           # no backing session
    # A Direct LLM session the platform holds itself has no process to lose.
    from core.layers.direct import session as direct_session
    monkeypatch.setitem(direct_session._direct_sessions, sid, MagicMock())
    assert _lane_pump_wedged(pump) is False


@pytest.mark.asyncio
async def test_settle_prior_lane_waits_healthy_and_reaps_wedged(monkeypatch):
    from core.events.stream_pump import _active_pumps
    from services.scheduler import lanes, scheduler as sched

    waited: list[str] = []
    reaped: list[str] = []

    async def _fake_wait(chat_id, **kw):
        waited.append(chat_id)
        # The healthy turn finishes while we wait.
        _active_pumps.pop(chat_id, None)

    async def _fake_reap(chat_id, run_id):
        reaped.append(chat_id)
        _active_pumps.pop(chat_id, None)

    monkeypatch.setattr(lanes, "_await_lane_quiescence", _fake_wait)
    monkeypatch.setattr(lanes, "_reap_prior_lane_pump", _fake_reap)

    # No pump at all → nothing happens.
    assert await sched._settle_prior_lane("lane-none", "run-1") is False
    assert waited == [] and reaped == []

    # Healthy live pump → waited out, never reaped, reuse stays allowed.
    pump = MagicMock()
    pump.session_id = "settle-sess-1"
    pump.is_done = False
    _active_pumps["lane-healthy"] = pump
    monkeypatch.setattr(lanes, "_lane_pump_wedged", lambda p: False)
    assert await sched._settle_prior_lane("lane-healthy", "run-1") is False
    assert waited == ["lane-healthy"] and reaped == []

    # Wedged pump → reaped immediately, reuse vetoed.
    _active_pumps["lane-wedged"] = pump
    monkeypatch.setattr(lanes, "_lane_pump_wedged", lambda p: True)
    assert await sched._settle_prior_lane("lane-wedged", "run-1") is True
    assert reaped == ["lane-wedged"]


@pytest.mark.asyncio
async def test_a_follow_up_never_ends_a_healthy_turn_past_the_ceiling(monkeypatch):
    """A follow-up waits behind the lane's turn and never ends it: past the
    gate's ceiling, a turn that still runs ends the follow-up with its words,
    the turn runs on. A wedged pump is still reaped."""
    from core.events.stream_pump import _active_pumps
    from services.scheduler import lanes, scheduler as sched

    real_wait = lanes._await_lane_quiescence

    async def _short(chat_id, **kw):
        await real_wait(chat_id, ceiling_seconds=0.05, settle_seconds=0.01,
                        **{k: v for k, v in kw.items() if k == "ends_at_ceiling"})

    async def _no_turn(chat_id, run_id, **kw):
        return None
    monkeypatch.setattr(lanes, "_await_lane_quiescence", _short)
    monkeypatch.setattr(lanes, "_await_lane_turn", _no_turn)
    reaped: list[str] = []

    async def _reap(chat_id, run_id):
        reaped.append(chat_id)
        _active_pumps.pop(chat_id, None)
    monkeypatch.setattr(lanes, "_reap_prior_lane_pump", _reap)
    pump = MagicMock()
    pump.session_id = "settle-sess-2"
    pump.is_done = False
    _active_pumps["lane-busy"] = pump
    try:
        monkeypatch.setattr(lanes, "_lane_pump_wedged", lambda p: False)
        with pytest.raises(lanes.LaneNotStarted) as ended:
            await sched._settle_prior_lane("lane-busy", "run-2")
        assert str(ended.value) == (
            "The worker's chat is still busy. Send the follow-up again with "
            'delegate(continue_id="lane-busy") later.')
        pump.abort.assert_not_called()
        assert reaped == [] and _active_pumps.get("lane-busy") is pump
        # The result's collection keeps its ceiling: it collects, never ends.
        await _short("lane-busy")
        pump.abort.assert_not_called()
    finally:
        _active_pumps.pop("lane-busy", None)


@pytest.mark.asyncio
async def test_a_waiting_message_at_the_ceiling_ends_the_follow_up_with_true_words(monkeypatch):
    """The lane is busy with no turn at all (a message waits in its queue):
    the words name no turn."""
    from core.events import input_queue
    from services.scheduler import lanes
    monkeypatch.setattr(input_queue, "busy", lambda chat_id, own=None: True)
    with pytest.raises(lanes.LaneNotStarted) as ended:
        await lanes._await_lane_quiescence("lane-queued", ceiling_seconds=0.05,
                                           settle_seconds=0.01, ends_at_ceiling=True)
    assert str(ended.value) == lanes.lane_words(lanes.LANE_STILL_BUSY, "lane-queued")
    assert "turn" not in str(ended.value)


@pytest.mark.asyncio
async def test_a_message_no_connection_can_deliver_holds_no_lane(temp_db):
    """A message restored after a restart while its author was away waits for
    their next touch of the chat: the lane's wait goes on past it. A message
    its author can be run as holds the wait until it goes."""
    from types import SimpleNamespace

    from core.events import input_queue
    from core.events.common_events import TurnInput
    from services.scheduler import lanes
    cid = "lane-q-away"
    q = input_queue.get(cid)
    qi = input_queue.QueuedInput(queue_id="q-away", chat_id=cid, author_sub="user-ana",
                                 item=TurnInput("when you can"))
    q.items.append(qi)
    try:
        assert not input_queue.busy(cid)
        await asyncio.wait_for(lanes._await_lane_quiescence(
            cid, settle_seconds=0.01, ends_at_ceiling=True), 5)
        qi.conn = SimpleNamespace(_closed_by_revalidation=False)
        assert input_queue.busy(cid)
        wait = asyncio.ensure_future(lanes._await_lane_quiescence(
            cid, settle_seconds=0.05, ceiling_seconds=120, ends_at_ceiling=True))
        await asyncio.sleep(1.5)
        assert not wait.done()
        q.items.clear()
        await asyncio.wait_for(wait, 10)
    finally:
        q.items.clear()
        input_queue._registry.pop(cid, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["first", "second"])
async def test_a_follow_up_the_gate_ends_leaves_the_lanes_live_session_as_it_was(
        temp_db, monkeypatch, gate):
    """A follow-up that ends with its words at either lane gate owns nothing
    of the session it waited behind: it closes nothing, gives back none of
    its seat or its reservation, collects none of its rows and keeps its
    index entry and the account round it asked for."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from core import concurrency
    from core.events import stream_pump
    from core.session import session_state, start_context
    from services.remote import chat_reload
    from services.scheduler import delivery, interactive, lanes, scheduler
    from storage import database as task_store
    from storage.automation import run_status
    from tests.tasks.test_go_on import SID, _follow_up, _lane_chat, _ResumingLayer
    from tests.tasks.test_run_stream_terminal import _drive, _settle

    told: list[dict] = []

    async def _deliver(task, final_status, output, **kw):
        told.append({"output": output, **kw})
    monkeypatch.setattr(delivery, "_deliver_task_result", _deliver)
    monkeypatch.setattr(scheduler, "_deliver_task_result", _deliver)
    chat_id = _lane_chat()
    words = lanes.lane_words(lanes.LANE_STILL_BUSY, chat_id)
    closed_terminals: list[str] = []
    forgotten: list[str] = []

    async def _close_terminal(sid):
        closed_terminals.append(sid)
    monkeypatch.setattr(interactive, "_close_interactive_task_session", _close_terminal)
    monkeypatch.setattr(start_context, "forget", forgotten.append)
    reserved = {SID: "the live session"}
    entered: list[str] = []

    @asynccontextmanager
    async def _slot(sid, target="", execution_path=None, ring_key=""):
        entered.append(sid)
        reserved.setdefault(sid, "a run")
        try:
            yield concurrency.Admission(True)
        finally:
            reserved.pop(sid, None)

    reads = 0

    async def _gate(cid, rid):
        nonlocal reads
        reads += 1
        if gate == "second" and reads == 2:
            task_store.add_chat_message(cid, "assistant", "the running turn's words")
        if gate == "first" or reads == 2:
            raise lanes.LaneNotStarted(words)
        return False
    monkeypatch.setattr(lanes, "_settle_prior_lane", _gate)
    if gate == "second":
        stream_pump._active_pumps[chat_id] = SimpleNamespace(is_done=False, session_id=SID)
    run_id = f"run-gate-{gate}"
    layer = _ResumingLayer(hold=False)
    t, _q = _drive(monkeypatch, layer, _follow_up(f"t-gate-{gate}", chat_id), run_id, SID)
    monkeypatch.setattr(concurrency, "task_slot", _slot)
    session_state._sessions[SID] = {"created": True, "message_count": 3}
    chat_reload._task_rounds[SID] = ("account", [])
    try:
        await asyncio.wait_for(t, 10)
        kept_entry = SID in session_state._sessions
        kept_round = chat_reload._task_rounds.get(SID)
    finally:
        stream_pump._active_pumps.pop(chat_id, None)
        chat_reload._task_rounds.pop(SID, None)
        session_state._sessions.pop(SID, None)
        await _settle(chat_id)
    row = temp_db.get_run(run_id)
    assert row["status"] == run_status.FAILED and row["error_message"] == words
    assert layer.closes == 0 and closed_terminals == [] and forgotten == []
    assert entered == [run_id] and reserved == {SID: "the live session"}
    assert kept_entry and kept_round == ("account", [])
    (result,) = told
    assert result["lane_chat_id"] == chat_id and "worker_chat_id" not in result
    assert result["output"] == f'⚠ Delegated task "follow up" was not started: {words}'


# --- A follow-up on a shared chat waits behind a turn in any state -----------

SHARED_DESK = "lanes-shared-desk"
ANA = "local:lanes-ana"
TURN_STATES = ("a card that waits", "a key's turn", "a first turn",
               "a delivery bringing a turn up", "a starter holding the claim")


@pytest.fixture
def shared_chat(temp_db):
    """A shared chat a follow-up continues by its id (``continue_id`` takes a
    chat of the caller's own pool), with its session on the row."""
    from core.events import input_queue
    from core.session import key_rows
    from core.session.visibility import shared_chat_owner
    from storage import database as task_store
    from storage.agents import agent_store
    agent_store.create_agent(SHARED_DESK, "Shared Desk", default_scope="agent", collaborative=False)
    task_store.create_chat("c-shared-round", shared_chat_owner(SHARED_DESK), SHARED_DESK, "auto")
    task_store.update_chat("c-shared-round", session_id="s-shared-round")
    yield task_store.get_chat("c-shared-round")
    input_queue._first_turns.pop("c-shared-round", None)
    input_queue._registry.pop("c-shared-round", None)
    key_rows._in_flight.pop("c-shared-round", None)
    key_rows._in_flight_person.pop("c-shared-round", None)


def _hold_turn(state: str, chat: dict, monkeypatch):
    """Put ``chat`` in ``state`` for Ana, with no pump; returns its release."""
    from core.events import input_queue
    from core.session import key_rows, session_delivery, session_state
    cid, sid = chat["id"], chat["session_id"]
    if state == "a card that waits":
        monkeypatch.setattr(session_state, "has_pending_prompt", lambda s: s == sid)
        return lambda: monkeypatch.setattr(session_state, "has_pending_prompt", lambda s: False)
    if state == "a key's turn":
        key_rows.hold(cid, "req-round", ANA)
        return lambda: key_rows.release(cid, "req-round")
    if state == "a first turn":
        input_queue.hold_first_turn(cid, ANA)
        return lambda: input_queue._first_turns.pop(cid, None)
    if state == "a delivery bringing a turn up":
        mark = session_delivery.delivering(cid, ANA)
        mark.__enter__()
        return lambda: mark.__exit__(None, None, None)
    queue = input_queue.get(cid)
    claim = queue.try_claim(ANA)
    return lambda: queue.release(claim, rearm=False)


@pytest.mark.parametrize("state", TURN_STATES)
def test_a_follow_up_on_a_shared_chat_waits_behind_a_turn_in_any_state(shared_chat, state, monkeypatch):
    """The one answer (``turn_holder.live``) on a shared chat: a turn that is
    starting, or that waits on a card, holds a follow-up as a running pump
    does. The worker reads as mid-turn, the run-start gate and the round's
    last gate wait for it, and the close before a round that moved its payer
    comes only once the answer names no turn."""
    from api.tasks import delegation
    from core.session import chat_rebuild
    from services.scheduler import lanes
    cid = shared_chat["id"]
    held = {"release": _hold_turn(state, shared_chat, monkeypatch)}
    waited: list[str] = []
    at_close: list[bool] = []

    async def _wait(chat_id, **kw):
        waited.append(chat_id)
        held["release"]()

    async def _no_cut_turn(chat_id, run_id, **kw):
        return None

    async def _close(chat, **kw):
        at_close.append(await lanes.judged_turn(cid))
        return True
    monkeypatch.setattr(lanes, "_await_lane_quiescence", _wait)
    monkeypatch.setattr(lanes, "_await_lane_turn", _no_cut_turn)
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)
    assert asyncio.run(delegation._worker_mid_turn(cid))
    assert asyncio.run(lanes.lane_busy(cid))
    assert asyncio.run(lanes._settle_prior_lane(cid, "run-shared")) is False
    assert waited == [cid]
    assert not asyncio.run(delegation._worker_mid_turn(cid))
    held["release"] = _hold_turn(state, shared_chat, monkeypatch)
    assert asyncio.run(lanes._close_for_model_change(
        "s-shared-round", "run-shared", slot_target="local", reason=lanes.CLOSE_PAYER,
        retake=False, chat_id=cid))
    assert waited == [cid, cid] and at_close == [False]


def test_a_lanes_turn_is_its_pump(temp_db):
    """A delegated lane's chat is not shared: a starting fact there is no
    turn a follow-up waits for, its pump is."""
    from api.tasks import delegation
    from core.events import input_queue
    from services.scheduler import lanes
    from storage import database as task_store
    task_store.create_chat("c-lane-only", ANA, SHARED_DESK, "auto", origin="delegated")
    input_queue.hold_first_turn("c-lane-only", ANA)
    try:
        assert not asyncio.run(delegation._worker_mid_turn("c-lane-only"))
        assert not asyncio.run(lanes.lane_busy("c-lane-only"))
    finally:
        input_queue._first_turns.pop("c-lane-only", None)


BEN = "local:lanes-ben"


def _short_wait(monkeypatch) -> None:
    """The real quiet wait behind a lane's turn, with a short settle and a
    ceiling no test reaches."""
    from services.scheduler import lanes
    real = lanes._await_lane_quiescence

    async def _wait(chat_id, **kw):
        await real(chat_id, settle_seconds=0.05, ceiling_seconds=120,
                   **{k: v for k, v in kw.items() if k in ("ends_at_ceiling", "immediate_quiet_ok")})
    monkeypatch.setattr(lanes, "_await_lane_quiescence", _wait)


@pytest.mark.asyncio
async def test_a_follow_up_goes_first_and_a_limits_continuation_after_its_round(
        shared_chat, monkeypatch):
    """A continuation after a usage limit waits on a shared chat for Ana and
    holds the chat's first turn for her, while a follow-up's round is in line
    there. The follow-up's gates pass over that continuation and its first
    turn, so the follow-up starts. Another person's first turn still holds
    it. The continuation waits for the round and goes on once the round is
    over."""
    import contextlib

    from api.tasks import delegation
    from core.events import input_queue
    from services.remote import chat_move, chat_reload
    from services.scheduler import lanes
    from storage import database as task_store
    from storage.automation import run_status
    cid = shared_chat["id"]
    _short_wait(monkeypatch)
    task_store.create_run("run-follow", "dyn-follow", SHARED_DESK, "manual", None, "go on", "delegate")
    task_store.update_run("run-follow", chat_id=cid)
    waiter = asyncio.ensure_future(asyncio.sleep(3600))
    monkeypatch.setitem(chat_reload._waiters, cid, waiter)
    monkeypatch.setitem(chat_reload._limit_waiters, waiter, True)
    monkeypatch.setitem(chat_reload._limit_persons, waiter, ANA)
    input_queue.hold_first_turn(cid, ANA)
    its_own = {("limit", ANA), ("first", ANA)}
    try:
        assert chat_move.open_turn(shared_chat, leave_out=its_own)
        assert not await lanes.lane_busy(cid)
        assert not await delegation._worker_mid_turn(cid)
        assert await asyncio.wait_for(lanes._settle_prior_lane(cid, "run-follow"), 5) is False
        input_queue.hold_first_turn(cid, BEN)
        assert await lanes.judged_turn(cid)
        input_queue.hold_first_turn(cid, ANA)
        set_status("run-follow", status=run_status.RUNNING)
        assert chat_move.open_turn(shared_chat, leave_out=its_own)
        set_status("run-follow", status=run_status.COMPLETED)
        assert not chat_move.open_turn(shared_chat, leave_out=its_own)
    finally:
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter


# --- The real wait behind a shared chat's turn, at each of its readers -------

async def _waits_until_it_goes(started: asyncio.Future, release, *, held_for: float = 1.5):
    """``started`` is not done while the turn's state holds. Once ``release``
    lets the state go, it ends. Returns its result."""
    await asyncio.sleep(held_for)
    assert not started.done()
    release()
    return await asyncio.wait_for(started, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", TURN_STATES)
async def test_the_quiet_wait_waits_while_a_shared_chat_holds_a_turn(shared_chat, state, monkeypatch):
    """The wait behind a lane's turn reads a shared chat's turn in any state:
    while it holds, the wait does not return, and once it goes, it does."""
    from services.scheduler import lanes
    release = _hold_turn(state, shared_chat, monkeypatch)
    wait = asyncio.ensure_future(lanes._await_lane_quiescence(
        shared_chat["id"], settle_seconds=0.05, ceiling_seconds=120, ends_at_ceiling=True))
    assert await _waits_until_it_goes(wait, release) is None


@pytest.mark.asyncio
async def test_the_run_start_gate_waits_while_a_shared_chat_holds_a_turn(shared_chat, monkeypatch):
    """A follow-up's run-start gate waits behind a card that waits on a
    shared chat, with no pump, and goes on once it is answered."""
    from services.scheduler import lanes
    _short_wait(monkeypatch)
    release = _hold_turn("a card that waits", shared_chat, monkeypatch)
    gate = asyncio.ensure_future(lanes._settle_prior_lane(shared_chat["id"], "run-gated"))
    assert await _waits_until_it_goes(gate, release) is False


@pytest.mark.asyncio
async def test_the_worker_reads_as_working_while_a_shared_chat_holds_a_turn(shared_chat, monkeypatch):
    """The steer's reading of the worker and the wait behind it agree: while
    a card waits, the worker reads as working and the wait does not return.
    Once it is answered, the worker reads as idle and the wait returns."""
    from api.tasks import delegation
    from services.scheduler import lanes
    cid = shared_chat["id"]
    _short_wait(monkeypatch)
    release = _hold_turn("a card that waits", shared_chat, monkeypatch)
    assert await delegation._worker_mid_turn(cid)
    wait = asyncio.ensure_future(lanes._await_lane_quiescence(cid, ends_at_ceiling=True))
    await asyncio.sleep(1.5)
    assert not wait.done() and await delegation._worker_mid_turn(cid)
    release()
    assert not await delegation._worker_mid_turn(cid)
    await asyncio.wait_for(wait, 10)


@pytest.mark.asyncio
async def test_the_close_before_a_round_waits_while_a_shared_chat_holds_a_turn(shared_chat, monkeypatch):
    """The close before a round that moved its payer waits behind a card
    that waits on a shared chat, and closes once the card is answered, with
    no turn left there."""
    from core.session import chat_rebuild
    from services.scheduler import lanes
    cid = shared_chat["id"]
    _short_wait(monkeypatch)
    at_close: list[bool] = []

    async def _close(chat, **kw):
        at_close.append(await lanes.judged_turn(cid))
        return True
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)
    release = _hold_turn("a card that waits", shared_chat, monkeypatch)
    close = asyncio.ensure_future(lanes._close_for_model_change(
        "s-shared-round", "run-close", slot_target="local", reason=lanes.CLOSE_PAYER,
        retake=False, chat_id=cid))
    await asyncio.sleep(1.5)
    assert at_close == []
    assert await _waits_until_it_goes(close, release, held_for=0) is True
    assert at_close == [False]


@pytest.mark.asyncio
async def test_a_continue_round_does_not_open_while_a_shared_chat_holds_a_turn(shared_chat, monkeypatch):
    """A follow-up's round reads the shared chat once more at its second
    gate: while a card waits there, the round does not go past it, and once
    the card is answered, it does."""
    from core.events import chat_writer
    from services.scheduler import shared, task_run
    cid = shared_chat["id"]
    _short_wait(monkeypatch)
    task = shared.TaskDefinition(id="dyn-shared-round", name="follow up", agent=SHARED_DESK,
                                 prompt="go on", task_type="delegate", target_chat_id=cid,
                                 continue_session="s-shared-round")
    run = task_run.TaskRun("run-shared-round", "s-shared-round", task, "go on", "manual", None, 1,
                           None, None, "local")
    release = _hold_turn("a card that waits", shared_chat, monkeypatch)
    gate = asyncio.ensure_future(run._second_gate())
    try:
        await asyncio.sleep(1.5)
        assert not gate.done()
        release()
        await asyncio.wait_for(gate, 10)
        assert not run.lane_reaped
    finally:
        await chat_writer.drain(cid, timeout=5.0)


@pytest.mark.asyncio
async def test_the_wait_behind_a_lane_passes_over_the_rounds_own_hold(shared_chat):
    """A continued round holds its chat, and its close meets another turn
    running there: the lane's wait returns when that turn ends (within its
    one-second probes), never waiting for the round's own hold until its
    ceiling."""
    from types import SimpleNamespace

    from core.events import input_queue
    from core.events.stream_pump import _active_pumps
    from services.scheduler import lanes
    cid = shared_chat["id"]
    own = input_queue.get(cid).try_claim("", "local:lanes-boss")
    turn = SimpleNamespace(is_done=False, session_id="s-other", chat_id=cid)
    _active_pumps[cid] = turn

    async def _ends():
        await asyncio.sleep(0.2)
        turn.is_done = True
    ender = asyncio.get_running_loop().create_task(_ends())
    try:
        start = time.monotonic()
        await asyncio.wait_for(lanes._await_lane_quiescence(
            cid, settle_seconds=0.05, ceiling_seconds=30, claim=own), 60)
        assert 0.2 <= time.monotonic() - start < 10
    finally:
        ender.cancel()
        _active_pumps.pop(cid, None)
        input_queue.get(cid).release(own)


@pytest.mark.asyncio
async def test_the_close_before_a_round_passes_over_the_rounds_own_claim(shared_chat, monkeypatch):
    """A follow-up holds its shared chat from its last gate: the close
    before its round reads that hold as its own, not as a turn to wait for,
    while a starter's hold is still waited for."""
    from core.events import input_queue
    from core.session import chat_rebuild
    from services.scheduler import lanes
    cid = shared_chat["id"]
    _short_wait(monkeypatch)
    closed: list[str] = []

    async def _close(chat, **kw):
        closed.append(chat["session_id"])
        return True
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)
    own = input_queue.get(cid).try_claim("", "local:lanes-boss")
    assert await lanes.judged_turn(cid) and not await lanes.judged_turn(cid, claim=own)
    assert await asyncio.wait_for(lanes._close_for_model_change(
        "s-shared-round", "run-own", slot_target="local", reason=lanes.CLOSE_PAYER,
        retake=False, chat_id=cid, claim=own), 5) is True
    assert closed == ["s-shared-round"]
    input_queue.get(cid).release(own)
