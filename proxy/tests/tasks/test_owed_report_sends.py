"""The owed report's one sender (``services/scheduler/run_end.send``): a
second sender of the same process, the words a send from the store
carries, a send that raised and what its log says, and the shape each end
of a run hands its statement."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

import pytest

from services.scheduler import delivery, run_end
from storage import database as task_store
from storage.automation import db_tasks, run_status

AGENT, CALLER = "pa", "boss"
BOSS_CHAT, BOSS_SID = "c-boss", "s-boss"
STAMP = "2026-11-26T10:00:00+00:00"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(run_end, "_clock", lambda: clock[0])
    yield clock
    for kept in (run_end._tick_sends, run_end._left_for_the_boot, run_end._boot_read,
                 run_end._senders, run_end._raised):
        kept.clear()


@pytest.fixture
def ladder(monkeypatch):
    """Every wake the ladder is handed; each delivered."""
    from core.session import chat_rebuild
    from core.session.session_delivery import DeliveryOutcome
    calls: list[dict] = []

    async def _rebuild(chat_id, text, **kw):
        calls.append({"chat_id": chat_id, "text": text, **kw})
        return DeliveryOutcome("pump", chat_id=chat_id)
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
    return calls


def _delegation(task_id: str = "dyn-r1", **kw) -> str:
    """A delegated task as ``delegate()`` makes it, its delegator's chat its
    owner's."""
    task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
    task_store.update_chat(BOSS_CHAT, session_id=BOSS_SID)
    task_store.create_dynamic_task(
        task_id, AGENT, "lane", "do it", "cli", "cron", "0 3 1 1 *", None, None, 3600, "user-admin",
        on_complete_agent=CALLER, on_complete_prompt="report: {{output}}",
        on_complete_chat_id=BOSS_CHAT, on_complete_session_id=BOSS_SID, scope="agent", **kw)
    return task_id


def _owed(task_id: str, run_id: str = "run-r1", *, words: str = "the answer", output: str = "",
          ended: str = STAMP) -> str:
    task_store.create_run(run_id, task_id, AGENT, "delegate", None, "do it", task_type="delegate")
    db_tasks.end_run(run_id, run_status.COMPLETED, owes_report=True,
                     shape=run_end.shape_of(run_status.COMPLETED, words), completed_at=ended,
                     **({"output_text": output} if output else {}))
    return run_id


def _events(chat_id: str = BOSS_CHAT) -> list[dict]:
    return [json.loads(m["event_data"]) for m in task_store.get_chat_messages(chat_id)
            if m.get("event_type") == "delegate_result"]


def _state(run_id: str) -> tuple[str, dict]:
    row = task_store.get_run(run_id)
    return row["report_state"], json.loads(row["report_ending"] or "{}")


async def _settled() -> None:
    from core import background
    for _ in range(3):
        await asyncio.gather(*background.running("run_end"), *background.running("delivery"))


async def _sent(run_id: str, **kw) -> None:
    await run_end.send(run_id, **kw)
    await _settled()


class TestASecondSender:
    def test_a_send_while_this_processs_sender_is_alive_starts_nothing_and_gives_its_hold_back(
            self, monkeypatch):
        from services.scheduler import lanes
        rid = _owed(_delegation())
        bodies: list[str] = []
        began, go_on = asyncio.Event(), asyncio.Event()

        async def _body(owed, *, run_id, **kw):
            bodies.append(run_id)
            began.set()
            await go_on.wait()
            return None
        monkeypatch.setattr(delivery, "finish_report", _body)

        async def _scene():
            await run_end.send(rid)
            await began.wait()
            lanes.hold_report("c-held")
            await run_end.send(rid, held="c-held")
            held_after = lanes.report_pending("c-held", "")
            go_on.set()
            await _settled()
            return held_after
        assert asyncio.run(_scene()) is False
        assert bodies == [rid]


class TestTheWordsFromTheStore:
    def test_a_send_after_a_restart_carries_the_runs_own_output_before_the_shapes_words(self, ladder):
        whole = "A" * 4000 + " THE END"
        rid = _owed(_delegation(), words=whole, output=whole)
        assert len(_state(rid)[1]["words"]) < len(whole)
        asyncio.run(_sent(rid))
        assert ladder and ladder[0]["text"].endswith("THE END")

    def test_a_row_with_no_output_sends_the_shapes_words(self, ladder):
        rid = _owed(_delegation(), words="the shape's words")
        asyncio.run(_sent(rid))
        assert ladder[0]["text"] == "report: the shape's words"


def _raise_once(monkeypatch, where: str) -> None:
    """The next send raises once: before its transaction (the person it wakes
    cannot be read) or after it (its record cannot be claimed)."""
    down = [True]
    if where == "before":
        real = delivery.resolve_delivery_person

        async def _person(*a, **k):
            if down and down.pop():
                raise RuntimeError("the store went away")
            return await real(*a, **k)
        monkeypatch.setattr(delivery, "resolve_delivery_person", _person)
        return
    real_claim = task_store.claim_pending_wake_records

    def _claim(*a, **k):
        if down and down.pop():
            raise RuntimeError("the store went away")
        return real_claim(*a, **k)
    monkeypatch.setattr(task_store, "claim_pending_wake_records", _claim)


class TestASendThatRaised:
    def test_before_its_transaction_the_tick_sends_it_again_after_a_short_wait(
            self, ladder, monkeypatch, _clean):
        rid = _owed(_delegation(), ended=datetime.now(timezone.utc).isoformat())
        _raise_once(monkeypatch, "before")
        asyncio.run(_sent(rid))
        assert _state(rid)[0] == db_tasks.REPORT_OWED and _events() == []

        async def _tick() -> int:
            n = await run_end.tick()
            await _settled()
            return n
        assert asyncio.run(_tick()) == 0
        _clean[0] += run_end.RAISED_RETRY_S + 1
        assert asyncio.run(_tick()) == 1
        assert _state(rid)[0] == db_tasks.REPORT_SENT and len(_events()) == 1

    def test_a_raise_while_its_row_is_read_is_sent_again_after_a_short_wait(
            self, ladder, monkeypatch, _clean):
        rid = _owed(_delegation(), ended=datetime.now(timezone.utc).isoformat())
        real, down = run_end._read_owed, [True]

        def _read(*a, **k):
            if down and down.pop():
                raise RuntimeError("the store went away")
            return real(*a, **k)
        monkeypatch.setattr(run_end, "_read_owed", _read)
        with pytest.raises(RuntimeError):
            asyncio.run(_sent(rid))
        assert _state(rid)[0] == db_tasks.REPORT_OWED and rid in run_end._raised

        async def _tick() -> int:
            n = await run_end.tick()
            await _settled()
            return n
        assert asyncio.run(_tick()) == 0
        _clean[0] += run_end.RAISED_RETRY_S + 1
        assert asyncio.run(_tick()) == 1
        assert _state(rid)[0] == db_tasks.REPORT_SENT and len(_events()) == 1

    def test_its_log_says_it_stays_owed_only_for_a_raise_before_its_transaction(
            self, ladder, monkeypatch, caplog):
        caplog.set_level(logging.INFO, logger="otodock.scheduler")
        rid = _owed(_delegation())
        _raise_once(monkeypatch, "after")
        asyncio.run(_sent(rid))
        said = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"Run {rid}:")]
        assert _state(rid)[0] == db_tasks.REPORT_SENT
        assert said == [f"Run {rid}: its report was sent, and what followed the send failed"]
        assert rid not in run_end._raised
        caplog.clear()
        other = _owed("dyn-r1", "run-r2")
        _raise_once(monkeypatch, "before")
        asyncio.run(_sent(other))
        said = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"Run {other}:")]
        assert said == [f"Run {other}: its report's send failed before it was sent: it stays owed"]


# ── The shape an end hands its statement ────────────────────────────────

def _lane_round(run_id: str):
    """A delegated run whose round opened on its lane: the lane's earlier
    round, this round's prompt row and half of its answer, as the runner
    holds it; its delegation as ``delegate()`` makes it."""
    from services.scheduler import scheduler, task_run
    tid = _delegation(f"dyn-{run_id}", notification_mode="none")
    lane = f"task-{run_id}"
    task_store.create_chat(lane, "user-admin", AGENT)
    task_store.add_chat_message(lane, "user", "an earlier round")
    task_store.add_chat_message(lane, "assistant", "the earlier answer")
    started = datetime.now(timezone.utc).isoformat()
    task_store.create_run(run_id, tid, AGENT, "delegate", None, "do it", task_type="delegate")
    task_store.update_run(run_id, chat_id=lane, session_id=f"s-{run_id}", started_at=started)
    cursor = task_store.add_chat_message(lane, "assistant", "a note of the lane")
    prompt_row = task_store.add_chat_message(lane, "user", "do it")
    task_store.add_chat_message(lane, "assistant", "half of it")
    task = scheduler._row_to_task(task_store.get_dynamic_task(tid))
    run = task_run.TaskRun(run_id, f"s-{run_id}", task, "do it", "manual", None, 1, None, None, "")
    run.chat_id, run.round_opened = lane, True
    run.output_cursor, run.prompt_row_id, run.run_started_at = cursor, prompt_row, started
    return run


@pytest.fixture
def no_send(monkeypatch):
    """The end's own shape alone: the send that would follow it is not made,
    as when the process stops between the two."""
    async def _none(*a, **k):
        return None
    monkeypatch.setattr(delivery, "_deliver_task_result", _none)


class TestTheShapeAnEndHands:
    def test_a_persons_stop_stores_this_rounds_prompt_row_and_cursor(self, no_send):
        run = _lane_round("run-stop")
        run.user_stop = True
        asyncio.run(run.cancelled())
        state, shape = _state("run-stop")
        assert state == db_tasks.REPORT_OWED and shape["status"] == run_status.USER_INTERRUPTED
        assert (shape["worker_chat_id"], shape["prompt_row_id"], shape["output_cursor"]) == (
            run.chat_id, run.prompt_row_id, run.output_cursor)

    def test_a_failure_stores_this_rounds_prompt_row_and_cursor(self, no_send):
        run = _lane_round("run-fail")
        asyncio.run(run.failed(RuntimeError("the engine broke")))
        state, shape = _state("run-fail")
        assert state == db_tasks.REPORT_OWED and shape["status"] == run_status.FAILED
        assert (shape["worker_chat_id"], shape["prompt_row_id"], shape["output_cursor"]) == (
            run.chat_id, run.prompt_row_id, run.output_cursor)


class TestAFireTheLimitRefused:
    def test_its_stored_shape_and_a_send_from_the_store_say_it_was_not_run(self, ladder, monkeypatch):
        from services.billing import usage_service
        from services.scheduler import runner, scheduler, task_kinds
        monkeypatch.setattr(usage_service, "check_agent_limit", lambda agent: {"allowed": False})
        task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
        task_store.update_chat(BOSS_CHAT, session_id=BOSS_SID)
        task_store.create_dynamic_task(
            "dyn-lim", AGENT, "the lane", "do it", "cli", task_kinds.DELEGATE, None, None, None,
            600, "user-admin", scope="agent", notification_mode="none")
        task_store.update_dynamic_task_on_complete("dyn-lim", CALLER, "report: {{output}}",
                                                   BOSS_SID, BOSS_CHAT)
        task = scheduler._row_to_task(task_store.get_dynamic_task("dyn-lim"))
        told = '⚠ Delegated task "the lane" was not run: Agent usage limit exceeded'

        async def _none(*a, **k):
            return None
        real = delivery._deliver_task_result
        monkeypatch.setattr(delivery, "_deliver_task_result", _none)
        run_id = asyncio.run(runner._execute_task(task, trigger_type="delegate"))
        state, shape = _state(run_id)
        assert task_store.get_run(run_id)["status"] == run_status.LIMIT_EXCEEDED
        assert (state, shape["status"], shape["words"]) == (db_tasks.REPORT_OWED, run_status.FAILED, told)
        monkeypatch.setattr(delivery, "_deliver_task_result", real)
        asyncio.run(_sent(run_id))
        (event,) = _events()
        assert event["output_text"] == told and ladder[0]["text"] == f"report: {told}"
