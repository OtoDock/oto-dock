"""A cut turn that waits for a computer that went away
(``services/remote/away_day.py``): a session its machine lost counts its day
from when the machine left, never from the report's cut; a record whose
chat's computer is away waits for it with no attempt spent; a turn a restart
cut there whose machine comes back after its day gets the card and its run
fails as one whose machine did not come back in time."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from auth import roles
from core import background
from core.remote import satellite_link
from core.session import chat_rebuild, session_kind
from core.session.session_delivery import DeliveryOutcome
from services.infra import platform_marks
from services.remote import away_day
from services.scheduler import continue_pass, cut_turns, run_recovery
from storage import database as task_store
from storage.chat import cut_records, open_turns
from storage.pg import get_conn
from tests._away_rig import ago, machine, machines_there
from ws import wire_events as wire

AGENT, PERSON = "pa", "user-viewer"


@pytest.fixture
def there(temp_db, monkeypatch):
    """The machines that are there; every other one is away."""
    return machines_there(monkeypatch)


@pytest.fixture
def person(there, monkeypatch):
    """A member who holds the agent as an editor; the pass's spacing off."""
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO user_agents (sub, agent, assigned_at, assigned_by, agent_role) "
            "VALUES (%s, %s, '2026-01-01T00:00:00+00:00', 'user-admin', %s)",
            (PERSON, AGENT, roles.EDITOR))
        conn.commit()
    monkeypatch.setattr(continue_pass, "_PASS_SPACING_S", 0.0)
    monkeypatch.setattr(continue_pass, "_running", False)
    monkeypatch.setattr(continue_pass, "_again", False)
    monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot(
        stamped=True, down_since=datetime.now(timezone.utc) - timedelta(minutes=5)))
    return PERSON


def _lost(chat_id: str, mid: str, *, cut_hours: float = 0, cause: str = cut_records.CAUSE_MACHINE,
          run_id: str = "") -> dict:
    """A record of a session its machine lost, reported ``cut_hours`` ago."""
    task_store.create_chat(chat_id, PERSON, AGENT, "default")
    task_store.update_chat(chat_id, session_id=f"sid-{chat_id}", execution_target=mid)
    record = cut_records.add(chat_id, cause=cause, state=cut_records.PENDING,
                             kind=session_kind.DASHBOARD.name, person=PERSON,
                             session_id=f"sid-{chat_id}", machine_id=mid, run_id=run_id,
                             started_at="2026-01-01T00:00:00+00:00")
    with get_conn() as conn:
        conn.execute("UPDATE chat_cut_turns SET cut_at = %s WHERE id = %s",
                     (ago(cut_hours), record["id"]))
        conn.commit()
    return cut_records.get(record["id"])


def test_a_session_its_machine_lost_counts_its_day_from_when_the_machine_left(person, there):
    """Not from the report's cut: a record cut two days ago whose machine is
    there is continued; one whose machine left 30 hours ago gets the card."""
    here, late = machine(seen_hours=0), machine(seen_hours=30)
    there.add(here)
    verdict = continue_pass.judge(_lost("c-lost-here", here, cut_hours=48))
    assert verdict.action == continue_pass.CONTINUE
    verdict = continue_pass.judge(_lost("c-lost-late", late))
    assert (verdict.action, verdict.reason) == (continue_pass.CARD, "its machine was away too long")


def test_a_cut_turn_waits_for_its_computer_within_its_day_with_no_attempt(person, there,
                                                                          monkeypatch):
    started: list[str] = []

    async def _resume(chat_id, text, **kw):
        started.append(chat_id)
        if kw.get("persist_event") is not None:
            kw["persist_event"](chat_id)
        return DeliveryOutcome("oneshot", chat_id=chat_id)
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _resume)
    mid = machine(seen_hours=3)
    record = _lost("c-waits", mid)
    assert asyncio.run(_pass()) == 0
    row = cut_records.get(record["id"])
    assert (row["state"], row["attempts"], started) == (cut_records.PENDING, 0, [])
    there.add(mid)
    assert asyncio.run(_pass()) == 1 and started == ["c-waits"]


def _cut_turn(chat_id: str, mid: str, *, run_id: str = "") -> dict:
    """A turn on ``mid`` the platform's restart cut, waiting for its report."""
    sid = f"sid-{chat_id}"
    task_store.create_chat(chat_id, "user-admin", AGENT)
    task_store.update_chat(chat_id, session_id=sid, execution_target=mid)
    open_turns.open_turn(chat_id, f"tok-{chat_id}", sid, kind="dashboard", person="user-admin",
                         machine_id=mid, run_id=run_id)
    cut_turns.record_at_boot(clean_stop=False, catches_up=True)
    record = cut_records.unsettled_of(chat_id)
    assert record["state"] == cut_records.WAITING
    return record


def _report(mid: str, *, complete: bool = True):
    return satellite_link.AliveReport(
        machine_id=mid, headless=frozenset(), terminals=frozenset(), complete=complete, sessions=(),
        other_sessions=(), signed_in_at=time.monotonic() + 1, report_id="r", _current=lambda: True)


async def _pass() -> int:
    taken = await continue_pass.run_pending()
    for task in background.running("continue_pass"):
        await task
    return taken


@pytest.mark.asyncio
@pytest.mark.parametrize(("hours", "late"), [(3, False), (30, True)])
async def test_a_turn_a_restart_cut_there_waits_for_its_machines_day(there, monkeypatch, hours, late):
    """Back within its day, a cut turn it no longer holds is the pass's; back
    after it, the turn gets the card and its run fails as one whose machine
    did not come back in time."""
    failed: list[tuple[str, str]] = []

    async def _fail(run_id, chat_id, reason, **kw):
        failed.append((run_id, reason))
    monkeypatch.setattr(run_recovery, "_fail_and_report", _fail)
    mid = await asyncio.to_thread(machine, seen_hours=hours)
    record = await asyncio.to_thread(_cut_turn, f"c-cut-{hours}", mid, run_id="run-cut")
    await asyncio.to_thread(away_day.mark_away)
    there.add(mid)
    assert await asyncio.to_thread(away_day.came_back, mid) is (not late)
    gone = await cut_turns.machine_reported(_report(mid))
    for task in background.running("cut_turns"):
        await task
    row = await asyncio.to_thread(cut_records.get, record["id"])
    if late:
        assert gone == [] and (row["state"], row["reason"]) == (
            cut_records.DROPPED, "its machine was away too long")
        assert failed == [("run-cut", run_recovery.RUN_MACHINE_NOT_BACK)]
        rows = await asyncio.to_thread(task_store.get_chat_messages, record["chat_id"])
        cards = [json.loads(r["event_data"]) for r in rows if r.get("event_type") == wire.SYSTEM]
        assert [c.get("subtype") for c in cards] == [wire.SUBTYPE_TURN_ENDED]
    else:
        assert gone == [record["id"]] and row["state"] == cut_records.PENDING and failed == []


@pytest.mark.asyncio
async def test_a_return_after_its_day_whose_first_report_is_not_complete_is_judged_by_the_next(
        there, monkeypatch):
    """The answer of a return after the day stays until a complete report
    judged it: a first report that is not complete judges nothing, and the
    next sign-in reads after its day again."""
    failed: list[tuple[str, str]] = []

    async def _fail(run_id, chat_id, reason, **kw):
        failed.append((run_id, reason))
    monkeypatch.setattr(run_recovery, "_fail_and_report", _fail)
    mid = await asyncio.to_thread(machine, seen_hours=30)
    record = await asyncio.to_thread(_cut_turn, "c-cut-twice", mid, run_id="run-twice")
    await asyncio.to_thread(away_day.mark_away)
    there.add(mid)
    assert await asyncio.to_thread(away_day.came_back, mid) is False
    await run_recovery.on_alive_report(_report(mid, complete=False))
    assert await asyncio.to_thread(away_day.came_back, mid) is False
    assert await cut_turns.machine_reported(_report(mid)) == []
    row = await asyncio.to_thread(cut_records.get, record["id"])
    assert (row["state"], row["reason"]) == (cut_records.DROPPED, "its machine was away too long")
    assert failed == [("run-twice", run_recovery.RUN_MACHINE_NOT_BACK)]
    assert not await asyncio.to_thread(away_day.past_its_day, mid)


def test_a_record_whose_machine_came_back_after_its_day_is_not_continued(person, there):
    """The pass's own judge asks the answer while it stands."""
    mid = machine(seen_hours=30)
    record = _lost("c-back-late", mid)
    away_day.mark_away()
    there.add(mid)
    assert away_day.came_back(mid) is False
    verdict = continue_pass.judge(record)
    assert (verdict.action, verdict.reason) == (continue_pass.CARD, continue_pass.AWAY_TOO_LONG)


def test_the_complete_report_of_a_return_after_its_day_cards_its_chats_waiting_records(
        person, there, monkeypatch):
    """Before the report clears the answer, the pass judges the records of
    the machine's chats: none is continued by a pass that comes after it."""
    started: list[str] = []

    async def _resume(chat_id, text, **kw):
        started.append(chat_id)
        if kw.get("persist_event") is not None:
            kw["persist_event"](chat_id)
        return DeliveryOutcome("oneshot", chat_id=chat_id)
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _resume)
    mid, other = machine(seen_hours=30), machine(seen_hours=0)
    there.add(other)
    record, elsewhere = _lost("c-late-pending", mid), _lost("c-other-pending", other)
    away_day.mark_away()
    there.add(mid)
    assert away_day.came_back(mid) is False
    assert asyncio.run(cut_turns.machine_reported(_report(mid))) == []
    row = cut_records.get(record["id"])
    assert (row["state"], row["reason"]) == (cut_records.DROPPED, continue_pass.AWAY_TOO_LONG)
    assert cut_records.get(elsewhere["id"])["state"] == cut_records.PENDING
    assert not away_day.past_its_day(mid)
    assert asyncio.run(_pass()) == 1 and started == ["c-other-pending"]
    assert cut_records.get(record["id"])["state"] == cut_records.DROPPED


def test_a_record_whose_computer_is_away_past_its_day_is_taken_and_carded(person, there):
    """The pass holds back only a record whose computer is away within its
    day: past it, the record is taken, with the card."""
    record = _lost("c-away-past", machine(seen_hours=30))
    assert asyncio.run(_pass()) == 1
    row = cut_records.get(record["id"])
    assert (row["state"], row["reason"]) == (cut_records.DROPPED, continue_pass.AWAY_TOO_LONG)


@pytest.mark.parametrize(("cause", "said"), [
    (cut_records.CAUSE_MACHINE, run_recovery.RUN_MACHINE_AWAY),
    (cut_records.CAUSE_CRASH, run_recovery.RUN_CUT),
])
def test_a_run_whose_computer_only_went_away_says_so(person, there, monkeypatch, cause, said):
    """A turn its machine alone cut, carded past the machine's day: its run
    says the machine went away and did not come back within a day. One the
    platform's own restart cut keeps the restart's words."""
    failed: list[tuple[str, str]] = []

    async def _fail(run_id, chat_id, reason, **kw):
        failed.append((run_id, reason))
    monkeypatch.setattr(run_recovery, "_fail_and_report", _fail)
    _lost("c-run-away", machine(seen_hours=30), cause=cause, run_id="run-away")
    assert asyncio.run(_pass()) == 1
    assert failed == [("run-away", said)]
    assert run_recovery.RUN_MACHINE_AWAY == (
        "Cut short when its machine went away. It did not come back within a day.")
