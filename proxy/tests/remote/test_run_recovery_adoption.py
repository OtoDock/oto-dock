"""A recovery handed to a task of its own is on its way to its binding
(``satellite_link.adoption_begins`` and ``adoption_ends``). The report's
callback counts it before the task starts, and the task takes it off the
count when it ends, with a binding or with none. A machine's kept sessions
are back only when the count is empty (``reported_since_boot``). On a hosted
install a paused agent's work under way is adopted as any other's."""

import asyncio

import pytest

from core.remote import satellite_link
from services.scheduler import run_readopt, run_recovery
from storage import database as task_store
from tests.remote.test_run_recovery import (  # noqa: F401  (``_clean_parked`` and ``placed`` are fixtures)
    _clean_parked,
    _FakeLayer,
    _mk_remote_run,
    _new_life,
    placed,
)


@pytest.fixture(autouse=True)
def _no_adoption_left():
    satellite_link._adopting.clear()
    yield
    satellite_link._adopting.clear()


async def _settled(done) -> None:
    """Let the recovery's task end, its last step (off the count) included."""
    for _ in range(100):
        await asyncio.sleep(0.02)
        if done() and not satellite_link._adopting.get("machine-1"):
            return


@pytest.mark.asyncio
async def test_a_runs_recovery_is_on_its_way_until_its_task_ends(temp_db, monkeypatch, placed):  # noqa: F811
    import core.session.session_manager as sm
    run_id, _chat_id, sid = _mk_remote_run(temp_db)
    placed(sid)
    run_recovery.defer_orphaned_runs()
    layer = _FakeLayer()
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    await run_recovery.on_sessions_alive("machine-1", [{"session_id": sid, "turn_active": True, "command_id": "c1"}])
    # From the moment the report's callback returns.
    assert satellite_link._adopting.get("machine-1") == {sid}
    await _settled(lambda: task_store.get_run(run_id)["status"] != "running")
    assert layer.adopted == [sid] and task_store.get_run(run_id)["status"] == "completed"
    assert not satellite_link._adopting.get("machine-1")


@pytest.mark.asyncio
async def test_a_plain_chats_recovery_is_on_its_way_too(temp_db, monkeypatch, placed):  # noqa: F811
    import core.session.session_manager as sm
    from core.session import session_state
    _run_id, _chat_id, sid = _mk_remote_run(temp_db, status="completed")
    placed(sid, mode="default")
    session_state.mark_recover_pending(sid)
    layer = _FakeLayer()
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    await run_recovery.on_sessions_alive("machine-1", [{
        "session_id": sid, "turn_active": False, "command_id": "c9", "buffered_events": 12}])
    assert satellite_link._adopting.get("machine-1") == {sid}
    await _settled(lambda: bool(layer.adopted))
    assert layer.adopted == [sid]
    assert not satellite_link._adopting.get("machine-1")


@pytest.mark.asyncio
async def test_a_recovery_that_reaches_no_binding_is_off_the_count_when_its_task_ends(temp_db, monkeypatch):
    import core.session.session_manager as sm
    run_id, chat_id, sid = _mk_remote_run(temp_db)
    ended: list[tuple] = []

    async def _fail(run, chat, reason, **kw):
        ended.append((run, chat, reason))
    monkeypatch.setattr(run_readopt, "_fail_and_report", _fail)
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: None)
    satellite_link.adoption_begins("machine-1", sid)
    await run_readopt._recover_session(
        "machine-1", sid, {"session_id": sid}, run_id=run_id, chat_id=chat_id, agent="pa")
    assert ended == [(run_id, chat_id, run_recovery.RUN_SESSION_CLOSED)]
    assert not satellite_link._adopting.get("machine-1")


@pytest.mark.asyncio
async def test_a_start_that_takes_the_id_while_a_stopped_runs_machine_is_told_keeps_its_context(
        temp_db, monkeypatch, placed):  # noqa: F811
    from core.session import session_state
    run_id, chat_id, sid = _mk_remote_run(temp_db)
    placed(sid)
    session_state.mark_starting(sid, 30)
    assert task_store.end_run(run_id, "cancelled", error_message="Interrupted by user",
                              completed_at=run_recovery._now())
    layer = _FakeLayer()
    new_ctx = _new_life(sid)

    async def close_unadopted(machine_id, session_id, incarnation=""):
        layer.unadopted_closed.append(session_id)
        session_state.mark_starting(sid, 900)
        session_state.register_session_state(sid, "default", new_ctx)
    layer.close_unadopted = close_unadopted
    import core.session.session_manager as sm
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    try:
        await run_readopt._recover_session(
            "machine-1", sid, {"session_id": sid}, run_id=run_id, chat_id=chat_id, agent="pa")
        assert layer.unadopted_closed == [sid]
        kept = session_state.get_session_security(sid)
        assert kept is not None and kept.role == "viewer"
    finally:
        session_state.cleanup_session_permission_state(sid)
        session_state.clear_starting(sid)


@pytest.mark.asyncio
async def test_a_paused_agents_work_under_way_comes_back_and_its_idle_session_does_not(
        temp_db, monkeypatch, placed):  # noqa: F811
    """On a hosted install a pause never cuts work under way, a restart
    between included: a parked run and a chat whose turn was live are
    taken back as on an agent that runs; an idle session of the paused
    agent is declined (a person with no seat loses every session:
    ``tests/auth/test_seat_lock.py``)."""
    import config
    from storage.agents import agent_store
    run_id, _run_chat, run_sid = _mk_remote_run(temp_db)
    placed(run_sid)
    run_recovery.defer_orphaned_runs()
    _, _chat, busy_sid = _mk_remote_run(temp_db, status="completed")
    placed(busy_sid, mode="default")
    _, _chat2, idle_sid = _mk_remote_run(temp_db, status="completed")
    placed(idle_sid, mode="default")
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    with agent_store._paused_lock:
        agent_store.store_paused({"pa"})
    layer = _FakeLayer()
    import core.session.session_manager as sm
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    from services.remote import chat_reload
    closes: list[tuple[str, str]] = []
    monkeypatch.setattr(chat_reload, "close_when_idle", lambda cid, reason="": closes.append((cid, reason)))
    await run_recovery.on_sessions_alive("machine-1", [
        {"session_id": run_sid, "turn_active": True, "command_id": "c1"},
        {"session_id": busy_sid, "turn_active": True, "command_id": "c2"},
        {"session_id": idle_sid, "turn_active": False},
    ])
    for _ in range(250):
        await asyncio.sleep(0.02)
        if len(layer.adopted) == 2 and task_store.get_run(run_id)["status"] != "running" and closes:
            break
    assert sorted(layer.adopted) == sorted([run_sid, busy_sid])
    assert task_store.get_run(run_id)["status"] == "completed"
    assert layer.unadopted_closed == [idle_sid] and layer.idle_adopted == []
    from auth import license
    assert closes == [(_chat, license.PAUSE_CLOSE)]   # the chat, once its taken-back turn is over
