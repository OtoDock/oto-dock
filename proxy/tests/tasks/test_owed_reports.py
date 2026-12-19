"""A report a run owes its delegator lives in the store
(``task_runs.report_state``, ``services/scheduler/run_end.py``).

The end's one statement writes ``owed`` for a first end of a run with a
delegator, with the report's shape when the caller knows it, and no end
clears it. The send's compare-and-set takes it from ``owed`` to ``sent``
once.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from services.scheduler import run_end, shared
from storage import database as task_store
from storage.automation import db_tasks, run_status
from tests.tasks._run_rows import set_status

AGENT, CALLER = "pa", "boss"
STAMP = "2026-11-26T10:00:00+00:00"


def _definition(task_id: str = "dyn-o1", *, delegated: bool = True, **kw) -> str:
    task_store.create_dynamic_task(
        task_id, AGENT, "lane", "do it", "cli", "one_time", None, None, None, 3600, "user-admin",
        on_complete_agent=CALLER if delegated else None,
        on_complete_prompt="{{output}}" if delegated else None, **kw)
    return task_id


def _run(run_id: str = "run-o1", task_id: str = "dyn-o1", *, chat_id: str = "") -> str:
    task_store.create_run(run_id, task_id, AGENT, "delegate", None, "do it", task_type="delegate")
    if chat_id:
        task_store.update_run(run_id, chat_id=chat_id)
    return run_id


def _state(run_id: str) -> tuple[str, dict]:
    row = task_store.get_run(run_id)
    return row["report_state"], json.loads(row["report_ending"] or "{}")


class TestTheStatement:
    def test_a_first_end_of_a_delegated_run_writes_owed_and_its_shape_in_its_statement(self):
        rid = _run()
        row = db_tasks.end_run(rid, run_status.COMPLETED, owes_report=True,
                               shape={"status": "completed", "output_cursor": 7}, completed_at=STAMP)
        assert row["owes"] is True and row["report_state"] == db_tasks.REPORT_OWED
        assert json.loads(row["report_ending"]) == {"status": "completed", "output_cursor": 7}

    def test_a_run_with_no_delegator_owes_nothing(self):
        rid = _run()
        row = db_tasks.end_run(rid, run_status.COMPLETED, completed_at=STAMP)
        assert row["owes"] is False and _state(rid) == ("", {})

    def test_only_a_first_end_owes_and_no_end_clears_owed(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.COMPLETED, owes_report=True, completed_at=STAMP)
        set_status(rid, run_status.RUNNING)
        second = db_tasks.end_run(rid, run_status.CANCELLED, owes_report=True,
                                  shape={"status": "cancelled"})
        assert second["first_end"] is False and second["owes"] is False
        assert _state(rid) == (db_tasks.REPORT_OWED, {})

    def test_a_second_end_of_a_run_that_owed_nothing_owes_nothing(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.COMPLETED, completed_at=STAMP)
        set_status(rid, run_status.RUNNING)
        second = db_tasks.end_run(rid, run_status.COMPLETED, owes_report=True)
        assert second["owes"] is False and _state(rid) == ("", {})

    def test_a_flipped_back_row_that_reported_owes_nothing_again(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.COMPLETED, owes_report=True, completed_at=STAMP)
        assert db_tasks.report_sent(rid) is not None
        set_status(rid, run_status.RUNNING)
        db_tasks.end_run(rid, run_status.COMPLETED, owes_report=True)
        assert _state(rid)[0] == db_tasks.REPORT_SENT

    def test_a_shape_over_its_bound_is_refused(self):
        rid = _run()
        with pytest.raises(ValueError):
            db_tasks.end_run(rid, run_status.FAILED, owes_report=True,
                             shape={"words": "x" * db_tasks.REPORT_SHAPE_MAX})
        assert task_store.get_run(rid)["status"] == run_status.PENDING


class TestTheOwnerDecides:
    def test_the_task_row_with_a_delegator_owes_and_one_without_does_not(self):
        _definition("dyn-yes")
        _definition("dyn-no", delegated=False)
        task = shared.TaskDefinition(id="dyn-yes", name="lane", agent=AGENT, prompt="do it")
        for rid, tid, owed in (("run-yes", "dyn-yes", db_tasks.REPORT_OWED), ("run-no", "dyn-no", "")):
            _run(rid, tid)
            row = asyncio.run(run_end.end(rid, run_end.finished(completed_at=STAMP),
                                          task=task if tid == "dyn-yes" else None))
            assert row["report_state"] == owed

    def test_the_report_goes_only_when_the_statement_wrote_owed(self):
        _definition("dyn-r")
        _definition("dyn-none", delegated=False)
        sent: list[str] = []

        async def _report():
            sent.append("report")
        _run("run-r1", "dyn-r")
        _run("run-r2", "dyn-none")
        asyncio.run(run_end.end("run-r1", run_end.finished(completed_at=STAMP), report=_report))
        set_status("run-r1", run_status.RUNNING)
        asyncio.run(run_end.end("run-r1", run_end.finished(), report=_report))
        asyncio.run(run_end.end("run-r2", run_end.finished(completed_at=STAMP), report=_report))
        assert sent == ["report"]


class TestTheReportsRows:
    def test_the_shape_is_written_once_and_keeps_the_frames_retire(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.FAILED, owes_report=True, completed_at=STAMP)
        assert db_tasks.mark_report_retire(rid)
        assert db_tasks.write_report_shape(rid, {"status": "failed"})
        assert not db_tasks.write_report_shape(rid, {"status": "completed"})
        assert _state(rid)[1] == {"status": "failed", "retire": True}

    def test_the_send_is_once_and_the_retire_mark_needs_a_row_still_owed(self):
        rid = _run()
        db_tasks.end_run(rid, run_status.COMPLETED, owes_report=True, completed_at=STAMP)
        first = db_tasks.report_sent(rid)
        assert first is not None and first["report_state"] == db_tasks.REPORT_SENT
        assert db_tasks.report_sent(rid) is None
        assert not db_tasks.mark_report_retire(rid)
        assert not db_tasks.write_report_shape(rid, {"status": "completed"})

    def test_the_owed_rows_and_a_chats_others(self):
        for rid in ("run-a", "run-b", "run-c"):
            _run(rid, chat_id="c-lane")
        db_tasks.end_run("run-a", run_status.COMPLETED, owes_report=True, completed_at=STAMP)
        db_tasks.end_run("run-b", run_status.COMPLETED, owes_report=True, completed_at=STAMP)
        db_tasks.report_sent("run-b")
        assert [r["id"] for r in db_tasks.owed_runs()] == ["run-a"]
        assert [r["id"] for r in db_tasks.owed_reports_of_chat("c-lane", "run-c")] == ["run-a"]
        assert db_tasks.owed_reports_of_chat("c-lane", "run-a") == []


# ── The one sender ─────────────────────────────────────────────────────

BOSS_CHAT, BOSS_SID = "c-boss", "s-boss"


def _delegation(task_id: str = "dyn-s1", *, owner: str = "user-admin", chat: bool = True,
                session: bool = True, one_time: bool = False) -> str:
    """A delegated task as ``delegate()`` makes it: its delegator's agent,
    prompt, chat and session; the chat as its owner's."""
    if chat:
        task_store.create_chat(BOSS_CHAT, owner, CALLER)
        if session:
            task_store.update_chat(BOSS_CHAT, session_id=BOSS_SID)
    task_store.create_dynamic_task(
        task_id, AGENT, "lane", "do it", "cli", "one_time" if one_time else "cron",
        None if one_time else "0 3 1 1 *", None, None, 3600, owner, on_complete_agent=CALLER,
        on_complete_prompt="report: {{output}}", on_complete_chat_id=BOSS_CHAT if chat else None,
        on_complete_session_id=BOSS_SID if session else None, scope="agent")
    return task_id


def _owed(task_id: str, run_id: str = "run-s1", *, words: str = "the answer") -> str:
    _run(run_id, task_id)
    db_tasks.end_run(run_id, run_status.COMPLETED, owes_report=True,
                     shape=run_end.shape_of(run_status.COMPLETED, words), completed_at=STAMP)
    return run_id


def _events(chat_id: str = BOSS_CHAT) -> list[dict]:
    return [json.loads(m["event_data"]) for m in task_store.get_chat_messages(chat_id)
            if m.get("event_type") == "delegate_result"]


def _stored(chat_id: str = BOSS_CHAT) -> list[dict]:
    return task_store.wake_records((task_store.get_chat(chat_id) or {}).get("pending_delegate_wake") or "")


@pytest.fixture
def ladder(monkeypatch):
    """Every wake the ladder is handed, by its records; each delivered."""
    from core.session import chat_rebuild
    from core.session.session_delivery import DeliveryOutcome
    calls: list[dict] = []

    async def _rebuild(chat_id, text, **kw):
        calls.append({"chat_id": chat_id, "text": text, **kw})
        return DeliveryOutcome("pump", chat_id=chat_id)
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
    return calls


async def _sent(run_id: str, **kw) -> None:
    from core import background
    await run_end.send(run_id, **kw)
    await asyncio.gather(*background.running("delivery"))


class TestTheSender:
    def test_the_report_goes_once_its_row_record_and_wake_carrying_its_run(self, ladder):
        rid = _owed(_delegation())
        asyncio.run(_sent(rid))
        asyncio.run(_sent(rid))
        (event,) = _events()
        assert event["run_id"] == rid and event["output_text"] == "the answer"
        assert [c["records"][0]["run_id"] for c in ladder] == [rid]
        assert ladder[0].get("persist_event") is None and _stored() == []
        assert _state(rid)[0] == db_tasks.REPORT_SENT

    def test_two_senders_that_both_read_it_owed_write_one_row_and_one_wake(self, ladder):
        from services.scheduler import delivery
        tid = _delegation()
        rid = _owed(tid)
        task = shared.TaskDefinition(id=tid, name="lane", agent=AGENT, prompt="do it")

        async def _both():
            return await asyncio.gather(*(delivery._do_deliver(
                BOSS_SID, CALLER, "report: x", task, chat_id=BOSS_CHAT, output_text="x",
                run_id=rid) for _ in range(2)))
        answers = asyncio.run(_both())
        assert len([a for a in answers if a is not None]) == 1
        assert len(_events()) == 1 and len(ladder) == 1

    def test_a_skip_for_good_is_marked_sent_and_never_tried_again(self, ladder):
        rid = _owed(_delegation(chat=False, session=False))
        asyncio.run(_sent(rid))
        assert _state(rid)[0] == db_tasks.REPORT_SENT
        assert db_tasks.owed_runs() == [] and ladder == []

    def test_a_definition_gone_is_marked_sent(self, ladder):
        rid = _owed(_delegation())
        task_store.delete_dynamic_task("dyn-s1")
        asyncio.run(_sent(rid))
        assert _state(rid)[0] == db_tasks.REPORT_SENT and _events() == [] and ladder == []

    def test_a_refused_persons_result_is_its_row_and_no_record(self, ladder):
        rid = _owed(_delegation(owner="user-viewer"))
        asyncio.run(_sent(rid))
        assert len(_events()) == 1 and _stored() == [] and ladder == []

    def test_a_result_that_wakes_nobody_is_its_card(self, ladder):
        """A run of a boot that did not catch up."""
        from services.infra import platform_marks
        rid = _owed(_delegation())
        platform_marks.note_boot_runs([rid], catches_up=False)
        asyncio.run(_sent(rid))
        assert len(_events()) == 1 and _stored() == [] and ladder == []

    def test_a_claim_that_finds_no_record_sends_nothing(self, ladder, monkeypatch):
        """Another door (a warm-up, a terminal's start, a sweep) claimed it
        between the transaction and the sender's claim: that door delivers."""
        rid = _owed(_delegation())
        taken: list[str] = []
        real = task_store.claim_pending_wake_records

        def _another_door_first(chat_id, **kw):
            taken.extend(task_store.claim_pending_delegate_wake(chat_id))
            return real(chat_id, **kw)
        monkeypatch.setattr(task_store, "claim_pending_wake_records", _another_door_first)
        asyncio.run(_sent(rid))
        assert taken == ["report: the answer"] and ladder == [] and len(_events()) == 1

    def test_a_session_and_no_chat_goes_by_its_session_with_no_row(self, ladder):
        rid = _owed(_delegation(chat=False))
        asyncio.run(_sent(rid))
        assert _state(rid)[0] == db_tasks.REPORT_SENT
        assert [(c["chat_id"], c["session_id"], c["records"]) for c in ladder] == [("", BOSS_SID, None)]

    def test_a_send_that_raises_before_its_transaction_stays_owed(self, ladder, monkeypatch):
        from services.scheduler import delivery
        rid = _owed(_delegation())
        real = delivery.resolve_delivery_person
        down = [True]

        async def _raise_once(*a, **k):
            if down.pop() if down else False:
                raise RuntimeError("the store went away")
            return await real(*a, **k)
        monkeypatch.setattr(delivery, "resolve_delivery_person", _raise_once)
        asyncio.run(_sent(rid))
        assert _state(rid)[0] == db_tasks.REPORT_OWED and _events() == []
        asyncio.run(_sent(rid))
        assert len(_events()) == 1 and len(ladder) == 1


class TestACancelBeforeARungTookIt:
    @pytest.mark.asyncio
    async def test_a_delivery_cancelled_in_its_slot_wait_puts_its_record_back(self, monkeypatch):
        from services.scheduler import delivery
        tid = _delegation()
        rid = _owed(tid)
        waiting = asyncio.Event()

        async def _none(*a, **k):
            return None

        async def _slot_wait(*a, **k):
            waiting.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _none)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _none)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _slot_wait)
        task = shared.TaskDefinition(id=tid, name="lane", agent=AGENT, prompt="do it")
        send = asyncio.ensure_future(delivery._do_deliver(
            BOSS_SID, CALLER, "report: x", task, chat_id=BOSS_CHAT, output_text="x", run_id=rid))
        await asyncio.wait_for(waiting.wait(), 10)
        send.cancel()
        with pytest.raises(asyncio.CancelledError):
            await send
        (back,) = await asyncio.to_thread(_stored)
        assert back["run_id"] == rid and back["prompt"] == "report: x"


class TestTheRetirement:
    def _one_time(self) -> shared.TaskDefinition:
        tid = _delegation("dyn-once", one_time=True)
        return shared.TaskDefinition(id=tid, name="lane", agent=AGENT, prompt="do it")

    def test_a_definition_with_no_frame_retires_with_its_report(self, ladder):
        task = self._one_time()
        rid = _owed(task.id)
        asyncio.run(_sent(rid))
        assert task_store.get_dynamic_task(task.id) is None

    def test_a_definition_whose_frame_is_alive_stays(self, ladder):
        task = self._one_time()
        rid = _owed(task.id)
        shared._active_task_ids[task.id] = "run-the-retry"
        try:
            asyncio.run(_sent(rid))
        finally:
            shared._active_task_ids.pop(task.id, None)
        assert task_store.get_dynamic_task(task.id) is not None


# ── The boot ───────────────────────────────────────────────────────────

@pytest.fixture
def settles(monkeypatch):
    """Every lane settle a send waits, by its quiet time; each over at once."""
    from services.scheduler import lanes
    seen: list[float] = []

    async def _settle(chat_id, *, ceiling_seconds=0.0, settle_seconds=5.0, **kw):
        seen.append(settle_seconds)
    monkeypatch.setattr(lanes, "_await_lane_quiescence", _settle)
    return seen


def _stopped_lane(task_id: str, run_id: str) -> str:
    """A worker a person stopped, its report owed with its lane's cursor, as
    a restart inside the lane's settle leaves it."""
    lane = f"task-{run_id}"
    task_store.create_chat(lane, "user-admin", AGENT)
    _run(run_id, task_id, chat_id=lane)
    cursor = task_store.add_chat_message(lane, "user", "do it")
    task_store.add_chat_message(lane, "assistant", "half of it")
    db_tasks.end_run(run_id, run_status.CANCELLED, owes_report=True, completed_at=STAMP,
                     shape=run_end.shape_of(run_status.USER_INTERRUPTED, worker_chat_id=lane,
                                            output_cursor=cursor - 1, prompt_row_id=cursor))
    return lane


_ROUND_STARTED: dict[str, str] = {}


def _lane_with_an_earlier_round(lane: str) -> str:
    """A worker chat that holds an earlier round's rows before this round
    starts (its start time in ``_ROUND_STARTED``)."""
    import time
    task_store.create_chat(lane, "user-admin", AGENT)
    task_store.add_chat_message(lane, "user", "an earlier round")
    task_store.add_chat_message(lane, "assistant", "the earlier answer")
    time.sleep(0.01)
    _ROUND_STARTED[lane] = datetime.now(timezone.utc).isoformat()
    time.sleep(0.01)
    return lane


def _round(task_id: str, run_id: str, lane: str, *, task=None):
    """A delegated run whose round opened on ``lane``: its prompt and half of
    its answer written, as the runner holds it."""
    from services.scheduler import scheduler, task_run
    _run(run_id, task_id, chat_id=lane)
    task_store.update_run(run_id, session_id=f"s-{run_id}", started_at=_ROUND_STARTED[lane])
    cursor = task_store.get_last_chat_message_id(lane)
    prompt_row = task_store.add_chat_message(lane, "user", "do it")
    task_store.add_chat_message(lane, "assistant", "half of it")
    task = task or scheduler._row_to_task(task_store.get_dynamic_task(task_id))
    run = task_run.TaskRun(run_id, f"s-{run_id}", task, "do it", "manual", None, 1, None, None, "")
    run.chat_id, run.round_opened, run.user_stop = lane, True, True
    run.output_cursor, run.prompt_row_id, run.run_started_at = cursor, prompt_row, _ROUND_STARTED[lane]
    return run


async def _boot() -> int:
    from core import background
    run_end.hold_owed()
    sent = await run_end.send_owed()
    for _ in range(3):
        await asyncio.gather(*background.running("run_end"), *background.running("delivery"))
    return sent


class TestTheBoot:
    @pytest.fixture(autouse=True)
    def _now(self, monkeypatch):
        from datetime import datetime, timedelta, timezone

        from services.infra import platform_marks
        from services.scheduler import run_recovery
        monkeypatch.setattr(run_recovery, "_REPORT_SPACING_S", 0.0)
        monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot(
            stamped=True, down_since=datetime.now(timezone.utc) - timedelta(minutes=5)))
        yield
        run_end._boot_read.clear()
        run_end._boot_holds.clear()

    def test_the_boot_holds_each_lane_and_gives_every_hold_back(self, ladder, settles):
        from services.scheduler import lanes
        lane = _stopped_lane(_delegation(), "run-b1")
        assert run_end.hold_owed() == 1
        assert lanes.report_pending(lane, "")
        asyncio.run(_boot())
        assert not lanes.report_pending(lane, "") and lane not in lanes._report_holds
        (event,) = _events()
        assert event["run_id"] == "run-b1" and event["status"] == run_status.USER_INTERRUPTED
        assert "half of it" in ladder[0]["text"]

    def test_a_stopped_lanes_report_waits_its_settle_at_the_boot(self, ladder, settles):
        _stopped_lane(_delegation(), "run-b2")
        asyncio.run(_boot())
        assert settles == [lanes_settle()]

    def test_a_boot_that_does_not_catch_up_writes_the_card_and_wakes_nobody(
            self, ladder, settles, monkeypatch):
        from services.infra import platform_marks
        monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot(stamped=True))
        _stopped_lane(_delegation(), "run-b3")
        asyncio.run(_boot())
        assert len(_events()) == 1 and _stored() == [] and ladder == []

    def test_a_row_no_send_reaches_gives_its_hold_back(self, settles):
        """A send cancelled while it waits its turn (the spacing)."""
        from services.scheduler import lanes
        lane = _stopped_lane(_delegation(), "run-b4")
        run_end.hold_owed()

        async def _cancelled():
            waiting = asyncio.ensure_future(run_end._send_held(60.0, "run-b4", lane))
            await asyncio.sleep(0)
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        asyncio.run(_cancelled())
        assert not lanes.report_pending(lane, "") and _state("run-b4")[0] == db_tasks.REPORT_OWED

    def test_the_boot_holds_beside_the_runs_it_defers_before_a_machine_can_report(self):
        import inspect

        import startup
        import startup_jobs
        source = inspect.getsource(startup._boot_registrations)
        assert -1 < source.find("run_recovery.defer_orphaned_runs(") < source.find("run_end.hold_owed()")
        steps = inspect.getsource(startup_jobs._boot_continue)
        assert -1 < steps.find("continue_pass.run_pending") < steps.find("run_end.send_owed")

    def test_a_definition_gone_at_the_boot_is_marked_sent(self, ladder, settles):
        _stopped_lane(_delegation(), "run-b5")
        task_store.delete_dynamic_task("dyn-s1")
        asyncio.run(_boot())
        assert _state("run-b5")[0] == db_tasks.REPORT_SENT and _events() == []

    def test_a_one_time_definition_retires_with_its_report_at_the_boot(self, ladder, settles):
        tid = _delegation("dyn-once-b", one_time=True)
        _stopped_lane(tid, "run-b6")
        asyncio.run(_boot())
        assert task_store.get_dynamic_task(tid) is None

    def test_a_persons_stop_while_the_platform_stops_reaches_the_boot_as_stopped(
            self, ladder, settles, monkeypatch):
        """The Stop's end keeps its report's shape: the boot sends a stopped
        run with this round's rows alone, never a run the restart cut."""
        from core import drain
        lane = _lane_with_an_earlier_round("task-run-m1")
        run = _round(_delegation("dyn-m1"), "run-m1", lane)
        monkeypatch.setattr(drain, "_stopping", True)
        asyncio.run(run.cancelled())
        assert _state("run-m1")[0] == db_tasks.REPORT_OWED and ladder == []
        monkeypatch.setattr(drain, "_stopping", False)
        asyncio.run(_boot())
        (event,) = _events()
        assert event["status"] == run_status.USER_INTERRUPTED and not event.get("report_missing")
        assert "half of it" in ladder[0]["text"] and "the earlier answer" not in ladder[0]["text"]
        assert "without a report" not in ladder[0]["text"]


def lanes_settle() -> float:
    from services.scheduler import lanes
    return lanes.STOP_SETTLE_S


# ── The reaper's tick ──────────────────────────────────────────────────

class TestTheTick:
    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        clock = [1_000_000.0]
        monkeypatch.setattr(run_end, "_clock", lambda: clock[0])
        yield clock
        for kept in (run_end._tick_sends, run_end._left_for_the_boot, run_end._boot_read,
                     run_end._senders):
            kept.clear()

    @pytest.fixture
    def sends(self, monkeypatch):
        """The sends the tick starts, by run; each leaves the report owed (a
        send that raised)."""
        started: list[str] = []

        async def _send(run_id, **kw):
            started.append(run_id)
        monkeypatch.setattr(run_end, "send", _send)
        return started

    async def _tick(self) -> int:
        from core import background
        n = await run_end.tick()
        for _ in range(3):
            await asyncio.gather(*background.running("run_end"), *background.running("delivery"))
        return n

    def test_a_report_a_send_left_owed_is_sent_by_the_tick(self, ladder):
        rid = _owed(_delegation())          # its end long ago, no sender alive
        assert asyncio.run(self._tick()) == 1
        assert _state(rid)[0] == db_tasks.REPORT_SENT and len(_events()) == 1

    @pytest.mark.parametrize(("status", "reason", "told"), [
        (run_status.CANCELLED, "Interrupted by user", run_status.USER_INTERRUPTED),
        (run_status.FAILED, "Its person no longer has access to the agent.", run_status.FAILED),
        (run_status.COMPLETED, "", run_status.COMPLETED),
    ])
    def test_a_row_owed_with_no_shape_is_sent_as_its_row_says(self, ladder, settles, status, reason, told):
        """A report whose end wrote no shape: the row's own verdict, collected
        from the row before the run started."""
        lane = _lane_with_an_earlier_round("task-run-t1")
        _run("run-t1", _delegation("dyn-t1"), chat_id=lane)
        task_store.update_run("run-t1", session_id="s-t1", started_at=_ROUND_STARTED[lane])
        task_store.add_chat_message(lane, "assistant", "the whole answer, half of it")
        db_tasks.end_run("run-t1", status, owes_report=True, completed_at=STAMP,
                         **({"error_message": reason} if reason else {}),
                         **({"output_text": "the whole answer"} if status == run_status.COMPLETED else {}))
        assert asyncio.run(self._tick()) == 1
        (event,) = _events()
        assert event["status"] == told and not event.get("reason")
        assert "half of it" in ladder[0]["text"] and "the earlier answer" not in ladder[0]["text"]

    def test_a_young_row_and_one_with_a_sender_alive_wait(self, sends):
        young = _run("run-young", _definition("dyn-young"))
        db_tasks.end_run(young, run_status.COMPLETED, owes_report=True,
                         completed_at=datetime.now(timezone.utc).isoformat())
        alive = _owed(_delegation(), "run-alive")
        run_end._senders[alive] = run_end._clock()
        asyncio.run(self._tick())
        assert sends == []
        # A sender older than its bound counts as gone: the tick replaces it.
        run_end._senders[alive] = (run_end._clock() - lanes_ceiling() - run_end.SENDER_GRACE_S - 1)
        asyncio.run(self._tick())
        assert sends == [alive]

    @pytest.mark.parametrize("hold", ["a drain", "the stop", "the start"])
    def test_nothing_while_the_platform_holds_stops_or_starts(self, sends, hold):
        from core import drain
        _owed(_delegation())

        async def _held():
            if hold == "a drain":
                await drain.drain(bound_s=60)
            elif hold == "the stop":
                drain.note_stopping()
            else:
                drain.hold_for_start()
            try:
                return await self._tick()
            finally:
                drain.reset_for_tests()
        assert asyncio.run(_held()) == 0 and sends == []

    def test_never_a_row_the_boot_read(self, sends):
        rid = _owed(_delegation())
        run_end.hold_owed()
        try:
            asyncio.run(self._tick())
        finally:
            run_end._boot_holds.clear()
        assert sends == [] and rid in run_end._boot_read

    def test_three_sends_a_ceiling_apart_then_it_waits_for_the_next_boot(self, sends, _clean, caplog):
        rid = _owed(_delegation())
        for _ in range(2):
            asyncio.run(self._tick())       # the second within the ceiling: none
        assert sends == [rid]
        for _ in range(4):
            _clean[0] += lanes_ceiling() + 1
            asyncio.run(self._tick())
        assert sends == [rid] * 3
        assert [r.getMessage() for r in caplog.records if "next boot" in r.getMessage()] == [
            f"Run {rid}: its report is still owed after 3 sends: it waits for the next boot"]


def lanes_ceiling() -> float:
    from services.scheduler import lanes
    return lanes.REPORT_SETTLE_CEILING_S


def test_the_reapers_recovery_sweep_runs_the_tick(monkeypatch):
    from services.scheduler import continue_pass, run_recovery, stranded_runs
    ran: list[str] = []

    async def _tick():
        ran.append("tick")
        return 0

    async def _none():
        return None
    monkeypatch.setattr(run_end, "tick", _tick)
    monkeypatch.setattr(stranded_runs, "sweep", _none)
    monkeypatch.setattr(continue_pass, "sweep", _none)
    asyncio.run(run_recovery.sweep_expired())
    assert ran == ["tick"]


class TestAStopOfARunWhoseCallbackCameLater:
    def test_it_is_reported_at_once(self, ladder, settles):
        """The delegator registered after the run started: the task the run
        holds names none, the end's statement read the row and owes."""
        from core import background
        tid = _definition("dyn-late", delegated=False)
        lane = _lane_with_an_earlier_round("task-run-late")
        run = _round(tid, "run-late", lane)
        task_store.create_chat(BOSS_CHAT, "user-admin", CALLER)
        task_store.update_chat(BOSS_CHAT, session_id=BOSS_SID)
        task_store.update_dynamic_task_on_complete(tid, CALLER, "report: {{output}}", BOSS_SID, BOSS_CHAT)
        assert not run.task.on_complete_agent

        async def _go():
            await run.cancelled()
            await asyncio.gather(*background.running("delivery"))
        asyncio.run(_go())
        assert _state("run-late")[0] == db_tasks.REPORT_SENT
        (event,) = _events()
        assert event["status"] == run_status.USER_INTERRUPTED and len(ladder) == 1


class TestADelegatorNamedByItsSessionAlone:
    def test_its_card_goes_on_the_chat_that_holds_the_session(self, ladder):
        rid = _owed(_delegation(chat=False))
        task_store.create_chat("c-holds", "user-admin", CALLER)
        task_store.update_chat("c-holds", session_id=BOSS_SID)
        asyncio.run(_sent(rid))
        assert [e["run_id"] for e in _events("c-holds")] == [rid]
        assert [(c["chat_id"], c["session_id"]) for c in ladder] == [("c-holds", BOSS_SID)]
