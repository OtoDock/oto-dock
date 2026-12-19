"""A boot that does not catch up, and what it leaves.

After a restore, or a downtime past a day, a result stored for the agent and
a message waiting in a chat's queue are not run: the chat gets one line that
says so. A note still rides the next typed message. A boot that catches up
leaves everything as it was, and so does the first boot of a database an
older release left with no marks (an update, not a restore). The runs live
at such a boot are kept in the store: their reports wake nobody, at that boot
or a later one.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.infra import platform_marks
from services.scheduler import continue_pass
from storage import database as task_store
from storage.chat import db_chat_inputs, db_chat_wakes
from ws import wire_events as wire

RESTORED = platform_marks.Boot(restored=True)
DOWN_A_DAY = platform_marks.Boot(stamped=True)
CAUGHT_UP = platform_marks.Boot(stamped=True, down_since=datetime.now(timezone.utc))


def _chat(chat_id: str) -> str:
    task_store.create_chat(chat_id, "user-1", "pa", "default")
    return chat_id


def _queued(chat_id: str, n: int) -> None:
    for i in range(n):
        db_chat_inputs.enqueue_chat_input(chat_id, f"q-{i}", "user-1", text=f"message {i}", cli_text="",
                                          event_data="", images="", origin_conn="")


def _lines(chat_id: str) -> list[str]:
    return [json.loads(r["event_data"])["message"] for r in task_store.get_chat_messages(chat_id)
            if r.get("event_type") == "system"
            and json.loads(r["event_data"]).get("subtype") == wire.SUBTYPE_SET_ASIDE]


def _kept(chat_id: str) -> list[dict]:
    """The undelivered-input cards the chat holds."""
    return [json.loads(r["event_data"]) for r in task_store.get_chat_messages(chat_id)
            if r.get("event_type") == "system"
            and json.loads(r["event_data"]).get("subtype") == wire.SUBTYPE_UNDELIVERED_INPUT]


def _stored(chat_id: str) -> list[dict]:
    return db_chat_wakes.wake_records((task_store.get_chat(chat_id) or {}).get("pending_delegate_wake") or "")


@pytest.mark.parametrize(("marks", "why"), [(RESTORED, continue_pass.SET_ASIDE_RESTORED),
                                            (DOWN_A_DAY, continue_pass.SET_ASIDE_DOWN)])
def test_a_boot_that_does_not_catch_up_runs_nothing_that_waited(temp_db, marks, why):
    both, results, messages, idle = _chat("sa-both"), _chat("sa-results"), _chat("sa-messages"), _chat("sa-idle")
    db_chat_wakes.append_pending_delegate_wake(both, "a worker's result")
    db_chat_wakes.append_pending_delegate_wake(both, "a meeting's summary", note=True)
    _queued(both, 1)
    for prompt in ("one result", "another result"):
        db_chat_wakes.append_pending_delegate_wake(results, prompt)
    _queued(messages, 2)
    assert continue_pass.set_aside_at_boot(marks) == 3
    assert _lines(both) == [f"{why} A result and a message that waited here were not sent."]
    assert _lines(results) == [f"{why} The results that waited here were not sent."]
    assert _lines(messages) == [f"{why} The messages that waited here were not sent."]
    assert _lines(idle) == []
    assert [r["prompt"] for r in _stored(both)] == ["a meeting's summary"]
    assert _stored(results) == [] and db_chat_inputs.chats_with_queued_input() == []
    assert [c["message"] for c in _kept(messages)] == ["message 0\n\nmessage 1"] and _kept(results) == []
    # A second boot of the same kind finds nothing left and writes no second line.
    assert continue_pass.set_aside_at_boot(marks) == 0
    assert len(_lines(both)) == 1


def _boot() -> platform_marks.Boot:
    """A process's boot reads the marks the database holds."""
    return platform_marks.read_at_boot()


@pytest.fixture
def boots(temp_db, monkeypatch):
    """Each boot reads the store as a new process does."""
    monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot())
    monkeypatch.setattr(platform_marks, "_not_taken_up", frozenset())


def test_a_database_with_no_marks_sets_nothing_aside(boots):
    """An update from a release that kept no marks, not a restore."""
    chat = _chat("sa-unmarked")
    db_chat_wakes.append_pending_delegate_wake(chat, "a worker's result")
    marks = _boot()
    assert not marks.catches_up and not marks.restored
    assert continue_pass.set_aside_at_boot(marks) == 0
    assert [r["prompt"] for r in _stored(chat)] == ["a worker's result"] and _lines(chat) == []


def test_the_restores_mark_sets_aside_with_the_restores_sentence(boots):
    chat = _chat("sa-marked")
    db_chat_wakes.append_pending_delegate_wake(chat, "a worker's result")
    task_store.set_platform_setting(platform_marks.RESTORED, "1")
    marks = _boot()
    assert marks.restored and not marks.catches_up
    assert continue_pass.set_aside_at_boot(marks) == 1
    assert _lines(chat) == [f"{continue_pass.SET_ASIDE_RESTORED} A result that waited here was not sent."]
    # The stamp clears it: the next boot catches up.
    platform_marks.stamp_at_boot()
    again = _boot()
    assert not again.restored and again.catches_up


def test_the_restores_mark_reads_as_a_restore_whatever_else_the_database_holds(boots):
    """A restore whose boot wrote its alive mark and ended before its stamp
    cleared the restore's: the next boot reads the restore again."""
    task_store.set_platform_setting(platform_marks.RESTORED, "1")
    platform_marks.beat()
    marks = _boot()
    assert marks.restored and marks.stamped and not marks.catches_up


def test_the_restores_own_statement_marks_a_restore(boots):
    """``scripts/restore.sh``'s statement, run on a database: the source's
    marks go and the boot reads a restore."""
    script = (Path(__file__).resolve().parents[3] / "scripts" / "restore.sh").read_text()
    sql = re.search(r'^MARKS_SQL="([^"]+)"$', script, re.M)
    assert sql is not None
    platform_marks.beat()
    task_store.set_platform_setting(platform_marks.CLEAN_STOP, "1")
    from storage.pg import get_conn
    for _ in range(2):           # twice: a second restore over a marked database
        with get_conn() as conn:
            conn.execute(sql.group(1))
            conn.commit()
    marks = _boot()
    assert (marks.restored, marks.stamped, marks.clean_stop) == (True, False, False)


def test_a_database_an_older_release_migrated_keeps_its_waiting_work(boots):
    """A 1.9.1 database, which keeps no marks, at its first boot on this
    release: its stored results and queued messages stay, and no line is
    written; the boot after it catches up and keeps them too."""
    from storage import schema
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("DELETE FROM schema_meta")
        conn.execute("INSERT INTO schema_meta (id, created_by, last_migrated_by, last_migrated_at) "
                     "VALUES (1, '1.9.0', '1.9.1', now())")
        schema.record_platform_version(conn, "2.1.0")
        conn.commit()
        assert schema.read_platform_version(conn)["upgraded_from"] == "1.9.1"
    results, messages = _chat("sa-191-results"), _chat("sa-191-messages")
    for prompt in ("one result", "another result"):
        db_chat_wakes.append_pending_delegate_wake(results, prompt)
    _queued(messages, 2)
    for _ in range(2):
        marks = _boot()
        assert continue_pass.set_aside_at_boot(marks) == 0
        platform_marks.stamp_at_boot()
    assert marks.catches_up
    assert [r["prompt"] for r in _stored(results)] == ["one result", "another result"]
    assert db_chat_inputs.chats_with_queued_input() == [messages]
    assert _lines(results) == [] and _lines(messages) == []


def test_a_downtime_past_a_day_sets_aside_with_its_sentence(boots):
    chat = _chat("sa-down")
    _queued(chat, 1)
    task_store.set_platform_setting(platform_marks.ALIVE_AT,
                                    (datetime.now(timezone.utc) - timedelta(days=3)).isoformat())
    marks = _boot()
    assert marks.stamped and not marks.restored and not marks.catches_up
    assert continue_pass.set_aside_at_boot(marks) == 1
    assert _lines(chat) == [f"{continue_pass.SET_ASIDE_DOWN} A message that waited here was not sent."]


def test_the_text_a_person_typed_is_kept_in_one_card(temp_db):
    """The queued messages a restore sets aside go to the undelivered card,
    one card for the chat after its line, with every text. A card's answer
    among them goes on no card, and its button can be pressed again."""
    from storage.cards import db_cards
    chat = _chat("sa-typed")
    db_chat_wakes.append_pending_delegate_wake(chat, "a worker's result")
    _queued(chat, 2)
    card = db_cards.create_card(chat_id=chat, session_id="s-1", agent="pa", person_sub="user-1", title="Go?",
                                text="", note="", buttons=[{"id": "yes", "label": "Yes"}], options=[])
    assert db_cards.claim_click(card["id"], "yes", "user-1", {}, resolves=True) is not None
    db_chat_inputs.enqueue_chat_input(chat, "q-answer", "user-1", text="Yes", cli_text="", images="",
                                      event_data=json.dumps({"card": {"card_id": card["id"], "button": "yes"}}),
                                      origin_conn="")
    assert continue_pass.set_aside_at_boot(RESTORED) == 1
    assert _lines(chat) == [
        f"{continue_pass.SET_ASIDE_RESTORED} A result and the messages that waited here were not sent."]
    assert _kept(chat) == [{"type": wire.SYSTEM, "subtype": wire.SUBTYPE_UNDELIVERED_INPUT,
                            "reason": wire.UNDELIVERED_QUEUED, "message": "message 0\n\nmessage 1"}]
    rows = [json.loads(r["event_data"]).get("subtype") for r in task_store.get_chat_messages(chat)
            if r.get("event_type") == "system"]
    assert rows == [wire.SUBTYPE_SET_ASIDE, wire.SUBTYPE_UNDELIVERED_INPUT]
    assert db_cards.clicks_of(card["id"]) == [] and db_cards.get_card(card["id"])["resolved_at"] is None


def test_a_boot_that_ends_during_the_set_aside_leaves_each_chat_its_line(temp_db, monkeypatch):
    """The set-aside raises after one chat's claim (the process ends there):
    the next boot, with the same marks, sets that chat aside with its line."""
    from storage.chat import db_chats
    chats = _chat("sa-first"), _chat("sa-second")
    for chat in chats:
        db_chat_wakes.append_pending_delegate_wake(chat, f"a result for {chat}")
        _queued(chat, 1)
    written = db_chats.add_chat_message_on

    def _ends(*_a, **_kw):
        raise RuntimeError("the process ends here")
    monkeypatch.setattr(db_chats, "add_chat_message_on", _ends)
    with pytest.raises(RuntimeError):
        continue_pass.set_aside_at_boot(RESTORED)
    monkeypatch.setattr(db_chats, "add_chat_message_on", written)
    assert continue_pass.set_aside_at_boot(RESTORED) == 2
    for chat in chats:
        assert _lines(chat) == [
            f"{continue_pass.SET_ASIDE_RESTORED} A result and a message that waited here were not sent."]
        assert _stored(chat) == []
    assert db_chat_inputs.chats_with_queued_input() == []


def test_a_restore_sets_aside_a_chats_results_that_are_all_past_their_day(temp_db):
    """A chat whose computer was away past its day holds results that wait
    for its person's next message: a restore sets them aside too. A chat
    with notes alone keeps them, with no line."""
    past, notes = _chat("sa-past-day"), _chat("sa-notes")
    db_chat_wakes.append_pending_delegate_wake(past, "a result past its day")
    assert db_chat_wakes.keep_past_day(past) == 1
    db_chat_wakes.append_pending_delegate_wake(notes, "a meeting's summary", note=True)
    assert continue_pass.set_aside_at_boot(RESTORED) == 1
    assert _lines(past) == [f"{continue_pass.SET_ASIDE_RESTORED} A result that waited here was not sent."]
    assert _stored(past) == []
    assert [r["prompt"] for r in _stored(notes)] == ["a meeting's summary"] and _lines(notes) == []


def test_a_boot_that_catches_up_leaves_what_waited(temp_db):
    chat = _chat("sa-kept")
    db_chat_wakes.append_pending_delegate_wake(chat, "a worker's result")
    _queued(chat, 1)
    assert continue_pass.set_aside_at_boot(CAUGHT_UP) == 0
    assert [r["prompt"] for r in _stored(chat)] == ["a worker's result"]
    assert db_chat_inputs.chats_with_queued_input() == [chat] and _lines(chat) == []


@pytest.mark.parametrize(("results", "messages", "what"), [
    (1, 0, "A result that waited here was not sent."),
    (0, 1, "A message that waited here was not sent."),
    (1, 1, "A result and a message that waited here were not sent."),
    (1, 3, "A result and the messages that waited here were not sent."),
    (2, 1, "The results and a message that waited here were not sent."),
    (2, 2, "The results and messages that waited here were not sent."),
])
def test_the_line_names_what_waited(results, messages, what):
    assert continue_pass.set_aside_line(restored=True, results=results, messages=messages) == (
        f"{continue_pass.SET_ASIDE_RESTORED} {what}")


def test_the_runs_of_a_boot_not_taken_up_stay_so_at_the_next_boot(temp_db, monkeypatch):
    monkeypatch.setattr(platform_marks, "_boot", platform_marks._boot)
    monkeypatch.setattr(platform_marks, "_not_taken_up", frozenset())
    first = platform_marks.read_at_boot()
    assert not first.catches_up
    platform_marks.note_boot_runs(["run-dump"], catches_up=first.catches_up)
    platform_marks.stamp_at_boot()
    # The next process: memory starts empty, the store answers.
    monkeypatch.setattr(platform_marks, "_not_taken_up", frozenset())
    second = platform_marks.read_at_boot()
    assert second.catches_up
    platform_marks.note_boot_runs(["run-dump", "run-later"], catches_up=second.catches_up)
    assert platform_marks.of_a_boot_not_taken_up("run-dump")
    assert not platform_marks.of_a_boot_not_taken_up("run-later")
    # A newer boot that does not catch up names its own.
    platform_marks.note_boot_runs(["run-later"], catches_up=False)
    assert not platform_marks.of_a_boot_not_taken_up("run-dump")
    assert platform_marks.of_a_boot_not_taken_up("run-later")


@pytest.fixture
def sent(monkeypatch):
    """Each report a send goes on with, and whether it wakes its delegator."""
    from services.scheduler import delivery, run_end, run_recovery
    out: list[tuple[str, bool]] = []

    async def _finish(owed, *, run_id, **kw):
        out.append((run_id, owed.shape.get("wake", True) is not False))
        return None
    monkeypatch.setattr(delivery, "finish_report", _finish)
    monkeypatch.setattr(run_recovery, "_REPORT_SPACING_S", 0.0)
    yield out
    run_end._boot_read.clear()
    run_end._boot_holds.clear()


def _delegated(run_id: str) -> str:
    """A delegated run, its delegating chat there."""
    from storage.automation import db_tasks
    if task_store.get_chat("c-boss") is None:
        task_store.create_chat("c-boss", "user-1", "boss", "default")
    db_tasks.create_dynamic_task(f"t-{run_id}", "pa", "w", "do it", "cli", "one_time", None, None, 0,
                                 600, None, scope="agent", notification_mode="none",
                                 on_complete_agent="boss", on_complete_prompt="{{output}}",
                                 on_complete_chat_id="c-boss")
    task_store.create_run(run_id, f"t-{run_id}", "pa", "manual", None, "do it")
    return run_id


def _owed(run_id: str) -> str:
    """A delegated run that ended with its report owed, its shape stored as
    an end writes it (it wakes)."""
    from services.scheduler import run_end
    from storage.automation import db_tasks, run_status
    db_tasks.end_run(_delegated(run_id), run_status.COMPLETED, owes_report=True,
                     shape=run_end.shape_of(run_status.COMPLETED, "the answer"),
                     completed_at="2026-11-26T10:00:00+00:00")
    return run_id


async def _settled() -> None:
    from core import background
    for _ in range(3):
        await asyncio.gather(*background.running("run_end"), *background.running("delivery"))


@pytest.mark.asyncio
async def test_the_recovery_report_of_a_dump_run_wakes_nobody(temp_db, monkeypatch, sent):
    from services.scheduler import run_recovery
    from tests.tasks._run_rows import set_status
    monkeypatch.setattr(platform_marks, "_not_taken_up", frozenset())
    for run_id in ("run-dump", "run-later"):
        await asyncio.to_thread(_delegated, run_id)
        await asyncio.to_thread(set_status, run_id, "running")
    await asyncio.to_thread(platform_marks.note_boot_runs, ["run-dump"], catches_up=False)
    for run_id in ("run-dump", "run-later"):
        await run_recovery._fail_and_report(run_id, "", run_recovery.RUN_CUT)
    await _settled()
    assert sent == [("run-dump", False), ("run-later", True)]


def test_a_report_read_at_a_boot_that_did_not_catch_up_wakes_nobody_at_a_later_one(boots, sent):
    """The boot reads a report owed from before it and ends before it sends
    it; the next boot catches up and sends it: written, waking nobody."""
    from services.scheduler import lanes, run_end
    rid = _owed("run-read")
    task_store.set_platform_setting(platform_marks.ALIVE_AT,
                                    (datetime.now(timezone.utc) - timedelta(days=3)).isoformat())
    first = _boot()
    assert not first.catches_up
    platform_marks.note_boot_runs([], catches_up=first.catches_up)
    assert run_end.hold_owed() == 1
    platform_marks.stamp_at_boot()
    # The next process: memory starts empty, the store answers.
    for lane in run_end._boot_holds.values():
        lanes.release_report(lane)
    run_end._boot_read.clear()
    run_end._boot_holds.clear()
    platform_marks._not_taken_up = frozenset()
    second = _boot()
    assert second.catches_up and platform_marks.of_a_boot_not_taken_up(rid)

    async def _next_boot() -> None:
        assert run_end.hold_owed() == 1
        assert await run_end.send_owed() == 1
        await _settled()
    asyncio.run(_next_boot())
    assert sent == [(rid, False)]


def test_a_report_of_a_run_such_a_boot_kept_wakes_nobody_whoever_sends_it(boots, sent, monkeypatch):
    """The first send raises before its transaction, and the report stays
    owed. The send after it (the tick's) reads the shape the run's end
    stored, which wakes: the send does not. A run of no such boot wakes."""
    from services.scheduler import delivery, run_end
    from storage.automation import db_tasks
    rid, other = _owed("run-kept"), _owed("run-other")
    platform_marks.note_boot_runs([rid], catches_up=False)
    finish, raised = delivery.finish_report, []

    async def _raises_once(owed, *, run_id, **kw):
        if not raised:
            raised.append(run_id)
            raise RuntimeError("the send fails before its transaction")
        return await finish(owed, run_id=run_id, **kw)
    monkeypatch.setattr(delivery, "finish_report", _raises_once)

    async def _sends() -> None:
        await run_end.send(rid)
        await _settled()
        assert task_store.get_run(rid)["report_state"] == db_tasks.REPORT_OWED
        for run_id in (rid, other):
            await run_end.send(run_id)
        await _settled()
    asyncio.run(_sends())
    assert raised == [rid] and sent == [(rid, False), (other, True)]
