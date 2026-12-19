"""A stored wake that waits for a computer that went away, at each door
(``services/remote/away_day.py``): the five-minute retry, the boot's sweep,
the machine's return, a delegation's result and a scheduled continuation's
fire. Within the computer's day nothing is spent and its return offers the
wake; past it nothing starts it by itself, and it rides the person's next
message there. A message a person typed meanwhile goes at a return within
the day; past it, its text is kept for them in the undelivered card."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from core import background
from core.session import session_delivery
from core.session.session_delivery import DeliveryOutcome
from services.remote import away_day
from services.scheduler import delivery, firing, run_readopt, scheduler
from services.scheduler.scheduler import TaskDefinition
from storage import database as task_store
from storage.agents import agent_store
from storage.pg import get_conn
from tests._away_rig import ago as _ago, machine, machines_there
from ws import wire_events as wire

AGENT, OWNER = "pa", "user-admin"


@pytest.fixture
def there(temp_db, monkeypatch):
    """The machines that are there; every other one is away."""
    return machines_there(monkeypatch)


def _machine(seen_hours: float) -> str:
    return machine(seen_hours=seen_hours)


def _chat(chat_id: str, machine: str = "", *records) -> str:
    task_store.create_chat(chat_id, OWNER, AGENT)
    if machine:
        task_store.update_chat(chat_id, execution_target=machine)
    if records:
        with get_conn() as conn:
            conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                         (json.dumps(list(records)), chat_id))
            conn.commit()
    return chat_id


def _wake(prompt: str, **extra) -> dict:
    return {"prompt": prompt, "person": OWNER, "role": "admin", "by": "", "since": _ago(0.2),
            **extra}


def _stored(chat_id: str) -> list[tuple[str, bool, int]]:
    raw = (task_store.get_chat(chat_id) or {}).get("pending_delegate_wake") or ""
    return [(r["prompt"], task_store.past_its_day(r), r.get("tries", 0))
            for r in task_store.wake_records(raw)]


@pytest.fixture
def ladder(there, monkeypatch):
    """The ladder fails every wake it is handed, a rung tried each time."""
    monkeypatch.setattr(delivery, "_offered_at", {})
    offered: list[str] = []

    async def _deliver(chat_id, text, **kw):
        offered.append(chat_id)
        outcome = DeliveryOutcome("none", chat_id=chat_id, tried=True)
        hook = kw.get("on_outcome")
        if hook is not None:
            done = hook(outcome)
            if asyncio.iscoroutine(done):
                await done
        return outcome
    monkeypatch.setattr(session_delivery, "deliver_prompt", _deliver)
    return offered


# --- a stored wake -------------------------------------------------------------------


def test_the_retry_starts_nothing_while_away_and_past_the_day_keeps_the_wake(ladder, there):
    """Within the day the retry offers nothing and spends no try. Past it the
    wake is kept for the person's next message, and the machine's coming
    back does not make the retry start it."""
    within, late = _machine(3), _machine(30)
    _chat("c-within", within, _wake("waits", since=_ago(1)))
    _chat("c-late", late, _wake("kept", since=_ago(1)))
    asyncio.run(delivery.retry_stored_wakes())
    assert ladder == []
    assert _stored("c-within") == [("waits", False, 0)] and _stored("c-late") == [("kept", True, 0)]
    there.update({within, late})
    delivery._offered_at.clear()
    asyncio.run(delivery.retry_stored_wakes())
    assert ladder == ["c-within"] and _stored("c-late") == [("kept", True, 0)]


def test_the_boot_sweep_offers_no_chat_whose_computer_is_away(ladder):
    within, late = _machine(3), _machine(30)
    _chat("c-b-within", within, _wake("waits"))
    _chat("c-b-late", late, _wake("kept"))
    _chat("c-b-here", "", _wake("on the platform"))
    asyncio.run(delivery.redeliver_pending_wakes())
    assert ladder == ["c-b-here"]
    assert _stored("c-b-within") == [("waits", False, 0)]
    assert _stored("c-b-late") == [("kept", True, 0)]


def test_a_wake_past_its_day_rides_the_persons_next_message_and_no_door(ladder, there):
    """Every door that starts a turn by itself leaves it (the machine's sweep,
    a pump's end), and the person's next message carries it."""
    mid = _machine(30)
    _chat("c-next", mid, _wake("the result"), _wake("a note", kind="note"))
    asyncio.run(delivery.redeliver_pending_wakes())
    there.add(mid)
    asyncio.run(delivery.redeliver_pending_wakes(machine_id=mid))
    assert asyncio.run(delivery._redeliver_chat(task_store.get_chat("c-next"))) is False
    assert ladder == []
    assert task_store.claim_pending_delegate_wake("c-next", notes=True) == ["the result", "a note"]


def test_a_chat_moved_to_another_machine_is_served_by_its_new_machine(ladder, there):
    """The old machine is past its day; the chat's place now is a machine
    that is there: the retry offers it."""
    old, new = _machine(30), _machine(0)
    there.add(new)
    _chat("c-moved", old, _wake("follows the chat", since=_ago(1)))
    task_store.update_chat("c-moved", execution_target=new)
    asyncio.run(delivery.retry_stored_wakes())
    assert ladder == ["c-moved"] and _stored("c-moved") == [("follows the chat", False, 1)]


def test_a_released_installs_wakes_wait_for_a_laptop_away_a_week(ladder):
    """The upgrade's first boot: a record of 2.0.0 names no machine and the
    owner is asked about its chat's place; the laptop's last contact is T,
    so nothing starts, and nothing is dropped."""
    mid = _machine(24 * 7)
    task_store.create_chat("c-old", OWNER, AGENT)
    task_store.update_chat("c-old", execution_target=mid)
    with get_conn() as conn:
        conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s", (json.dumps(
            ["a plain one", {"prompt": "a 2.0.0 one", "person": OWNER, "role": "admin", "by": ""}]),
            "c-old"))
        conn.commit()
    away_day.mark_away()
    asyncio.run(delivery.redeliver_pending_wakes())
    assert ladder == []
    assert [(p, kept) for p, kept, _ in _stored("c-old")] == [
        ("a plain one", True), ("a 2.0.0 one", True)]


async def _return(mid: str) -> bool | None:
    """The return's own two steps (``run_readopt.on_sessions_alive``): the
    owner's answer, then the wake pass."""
    back = await asyncio.to_thread(away_day.came_back, mid)
    if back is False:
        await delivery.keep_past_day(mid)
    else:
        await delivery.redeliver_pending_wakes(machine_id=mid)
    return back


def test_a_delegations_result_is_a_stored_wake_at_the_same_doors(ladder, there):
    """A result stored on a chat whose computer is away: its return within
    the day offers it; past the day it waits for the person's message. Each
    return is judged by the mark written while it was away, not by the
    contact its sign-in wrote first."""
    within, late = _machine(3), _machine(30)
    for chat_id, mid in (("c-r-within", within), ("c-r-late", late)):
        _chat(chat_id, mid)
        task_store.append_pending_delegate_wake(chat_id, "the worker's result", person=OWNER,
                                                role="admin", run_id=f"run-{chat_id}")
    away_day.mark_away()
    with get_conn() as conn:
        conn.execute("UPDATE remote_machines SET last_seen = %s", (_ago(0),))
        conn.commit()
    there.update({within, late})
    assert asyncio.run(_return(within)) is True
    assert asyncio.run(_return(late)) is False
    assert ladder == ["c-r-within"]
    assert _stored("c-r-late") == [("the worker's result", True, 0)]
    assert task_store.claim_pending_delegate_wake("c-r-late") == ["the worker's result"]


# --- a scheduled continuation --------------------------------------------------------


@pytest.fixture
def fire(there, monkeypatch):
    """A continuation's fire with the ladder recorded."""
    agent_store.create_agent(AGENT, "PA", collaborative=True, default_scope="user")
    task_store.add_user_agent("user-viewer2", AGENT, "editor", "test")
    tried: list[str] = []

    async def _deliver(chat_id, text, **kw):
        tried.append(chat_id)
        return DeliveryOutcome("pump", chat_id=chat_id)
    monkeypatch.setattr(session_delivery, "deliver_prompt", _deliver)
    firing._continuation_cursors.clear()
    firing._continuation_skip_counts.clear()
    yield tried
    firing._continuation_cursors.clear()
    firing._continuation_skip_counts.clear()


def _continuation(chat_id: str, **kw) -> TaskDefinition:
    task = TaskDefinition(id=f"dyn-{uuid.uuid4().hex[:8]}", name="wake", agent=AGENT,
                          prompt="check the build", task_type="continuation",
                          target_chat_id=chat_id, created_by="user-viewer2", scope="user",
                          notification_mode="none", **kw)
    asyncio.run(scheduler.add_dynamic_task(task))
    return task


def _wake_rows(chat_id: str) -> int:
    return sum(1 for r in task_store.get_chat_messages(chat_id)
               if r.get("event_type") == wire.PERSISTED_SCHEDULE_WAKE)


@pytest.mark.parametrize(("hours", "kept"), [(3, False), (30, True)])
def test_a_continuation_on_an_away_computer_is_stored_and_tries_no_rung(fire, hours, kept):
    """Within the day its wake waits stored for the return; past it, for the
    person's next message. Its row is on the chat, and the series' next fire
    coalesces behind it."""
    mid = _machine(hours)
    chat_id = _chat(f"c-cont-{hours}", mid)
    task = _continuation(chat_id, schedule="*/10 * * * *", max_runs=5)
    asyncio.run(scheduler._fire_continuation(task))
    assert fire == [] and _wake_rows(chat_id) == 1
    assert _stored(chat_id) == [("check the build", kept, 0)]
    asyncio.run(scheduler._fire_continuation(task))
    assert fire == [] and _wake_rows(chat_id) == 1 and len(_stored(chat_id)) == 1
    assert firing.wake_skips(task.id) == 1


def test_a_continuation_on_a_computer_that_is_there_goes_down_the_ladder(fire, there):
    mid = _machine(0)
    there.add(mid)
    chat_id = _chat("c-cont-here", mid)
    asyncio.run(scheduler._fire_continuation(_continuation(chat_id, delay_seconds=60)))
    assert fire == [chat_id] and _stored(chat_id) == []


# --- the machine's return ------------------------------------------------------------


@pytest.fixture
def returned(there, monkeypatch):
    """The return with no remote layer; the wake pass's two answers recorded."""
    import core.session.session_manager as sm
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: None)
    offered: list[str] = []

    async def _offer(machine_id=None, session_ids=()):
        offered.append(machine_id)
        return 0
    monkeypatch.setattr(scheduler, "redeliver_pending_wakes", _offer)
    kept: list[str] = []
    real_keep = delivery.keep_past_day

    async def _keep(machine_id, session_ids=()):
        kept.append(machine_id)
        return await real_keep(machine_id, session_ids)
    monkeypatch.setattr(delivery, "keep_past_day", _keep)

    async def _back(mid: str) -> None:
        there.add(mid)
        await run_readopt.on_sessions_alive(mid, [])
        for owner in ("run_recovery", "continue_pass"):
            for task in background.running(owner):
                await task
    return SimpleNamespace(offered=offered, kept=kept, back=_back)


@pytest.mark.asyncio
async def test_back_within_its_day_the_stored_wakes_are_offered(returned):
    mid = await asyncio.to_thread(_machine, 3)
    await asyncio.to_thread(_chat, "c-within-back", mid, _wake("the result"))
    await asyncio.to_thread(away_day.mark_away)
    await returned.back(mid)
    assert returned.offered == [mid] and returned.kept == []


@pytest.mark.asyncio
async def test_back_after_its_day_nothing_is_offered_and_the_wakes_stay(returned):
    """The return reads T before it clears the mark: past the day its wakes
    are not offered, and each stays stored for the person's next message."""
    mid = await asyncio.to_thread(_machine, 30)
    await asyncio.to_thread(_chat, "c-late-back", mid, _wake("the result"))
    await asyncio.to_thread(away_day.mark_away)
    await returned.back(mid)
    assert returned.offered == [] and returned.kept == [mid]
    assert await asyncio.to_thread(_stored, "c-late-back") == [("the result", True, 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("hours", "goes"), [(3, True), (30, False)], ids=["within", "past"])
async def test_a_message_typed_while_its_computer_was_away_waits_its_day(returned, monkeypatch, hours, goes):
    """Back within its day, the message goes out at the return. Past the
    day it is not sent by itself: it leaves the queue, and its text is kept
    for its person in the undelivered card."""
    from core.events import chat_writer, input_queue
    armed: list[str] = []
    monkeypatch.setattr(input_queue, "arm", armed.append)
    mid = await asyncio.to_thread(_machine, hours)
    chat = await asyncio.to_thread(_chat, f"c-typed-{hours}", mid)
    await asyncio.to_thread(task_store.enqueue_chat_input, chat, "q-typed", OWNER,
                            text="typed while it was away", cli_text="", event_data="", images="",
                            origin_conn="")
    await asyncio.to_thread(away_day.mark_away)
    await returned.back(mid)
    await chat_writer.drain(chat, timeout=5.0)
    queued = [r["text"] for r in await asyncio.to_thread(task_store.list_chat_input_queue, chat)]
    cards = [json.loads(r["event_data"]) for r in await asyncio.to_thread(task_store.get_chat_messages, chat)
             if r.get("event_type") == wire.SYSTEM
             and json.loads(r["event_data"]).get("subtype") == wire.SUBTYPE_UNDELIVERED_INPUT]
    if goes:
        assert armed == [chat] and queued == ["typed while it was away"] and cards == []
    else:
        # Nothing is left for a delivery to send.
        assert queued == [] and input_queue.peek(chat) == []
        assert [(c["reason"], c["message"]) for c in cards] == [
            (wire.UNDELIVERED_QUEUED, "typed while it was away")]
