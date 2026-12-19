"""A stored wake waits a bounded time (``delivery.retry_stored_wakes``, from
the reaper's tick).

The tick offers the chats holding a wake stored five minutes ago with tries
left to the redelivery sweep; nothing while the platform holds new work,
stops or starts; no chat a turn runs on, no chat whose computer is away, and
no chat sooner than five minutes after its last offer. A try counts only
when a rung was tried and failed, and only the tick's: a record kept for a
later turn keeps its count, and so does one a restart's or a machine's sweep
failed. Three tries per record, then it waits for the chat's next door.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from core.session import chat_rebuild, session_delivery
from core.session.session_delivery import DeliveryOutcome
from services.scheduler import delivery
from storage import database as task_store
from storage.pg import get_conn

OWNER, AGENT = "user-admin", "pa"


def _ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _chat(chat_id: str, *records: dict) -> str:
    task_store.create_chat(chat_id, OWNER, AGENT)
    with get_conn() as conn:
        conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                     (json.dumps(list(records)), chat_id))
        conn.commit()
    return chat_id


def _wake(prompt: str, *, minutes: float = 6, tries: int = 0, **extra) -> dict:
    return {"prompt": prompt, "person": OWNER, "role": "admin", "by": "", "since": _ago(minutes),
            **({"tries": tries} if tries else {}), **extra}


def _tries(chat_id: str) -> list[int]:
    raw = (task_store.get_chat(chat_id) or {}).get("pending_delegate_wake") or ""
    return [r.get("tries", 0) for r in task_store.wake_records(raw)]


@pytest.fixture(autouse=True)
def _no_offer_yet(monkeypatch):
    monkeypatch.setattr(delivery, "_offered_at", {})


def _five_minutes_on() -> None:
    """The tick's last offers, five minutes back."""
    for chat_id in delivery._offered_at:
        delivery._offered_at[chat_id] -= delivery.WAKE_RETRY_AFTER_S


@pytest.fixture
def ladder(monkeypatch):
    """The ladder fails every wake it is handed; ``tried`` says whether a
    rung was asked."""
    offered: list[str] = []
    tried = [True]

    async def _deliver(chat_id, text, **kw):
        offered.append(chat_id)
        outcome = DeliveryOutcome("none", chat_id=chat_id, tried=tried[0])
        hook = kw.get("on_outcome")
        if hook is not None:
            done = hook(outcome)
            if asyncio.iscoroutine(done):
                await done
        return outcome
    monkeypatch.setattr(session_delivery, "deliver_prompt", _deliver)
    return offered, tried


def test_a_wake_five_minutes_old_is_offered_and_its_failed_try_counts(ladder):
    offered, _ = ladder
    _chat("c-due", _wake("due"))
    _chat("c-new", _wake("too new", minutes=1))
    _chat("c-note", _wake("a note", kind="note"))
    asyncio.run(delivery.retry_stored_wakes())
    assert offered == ["c-due"]
    assert _tries("c-due") == [1] and _tries("c-new") == [0]


def test_a_chat_whose_computer_is_away_is_not_offered_and_keeps_its_count(ladder, monkeypatch):
    """While the machine a chat runs on is away (within its day) the retry
    starts nothing there and spends no try; once it is back the chat is
    offered again."""
    import uuid

    from services.remote import remote_status
    from storage import remote_store
    offered, _ = ladder
    away = str(uuid.uuid4())
    remote_store.create_remote_machine(machine_id=away, name=f"m-away-{away[:6]}",
                                       registered_by=OWNER, pairing_scope="user")
    _chat("c-away", _wake("waits for its computer"))
    task_store.update_chat("c-away", execution_target=away)
    _chat("c-here", _wake("on the platform"))
    reachable = {away: False}
    monkeypatch.setattr(remote_status, "is_reachable",
                        lambda machine_id: reachable.get(machine_id, False))
    asyncio.run(delivery.retry_stored_wakes())
    assert offered == ["c-here"] and _tries("c-here") == [1]
    assert _tries("c-away") == [0] and "c-away" not in delivery._offered_at
    reachable[away] = True
    seen: list[list[str]] = []

    async def _offer(*, chats, counts_tries):
        seen.append([c["id"] for c in chats])
        return 0
    monkeypatch.setattr(delivery, "redeliver_pending_wakes", _offer)
    asyncio.run(delivery.retry_stored_wakes())
    assert seen == [["c-away"]]


def test_the_tick_first_marks_each_machine_that_is_away(monkeypatch):
    """A computer that went away, with no wake of its own waiting: the tick
    writes its mark, its last contact, so its day is kept across a restart."""
    from storage import away_store
    from tests._away_rig import ago, machine, machines_there
    machines_there(monkeypatch)
    left = ago(2)
    mid = machine(seen_hours=2)
    assert (away_store.row_of(mid) or {}).get("away_since") is None
    asyncio.run(delivery.retry_stored_wakes())
    mark = (away_store.row_of(mid) or {}).get("away_since")
    when = mark if isinstance(mark, datetime) else datetime.fromisoformat(str(mark))
    assert abs((when - datetime.fromisoformat(left)).total_seconds()) < 5


def test_three_tries_then_it_waits_for_the_chats_next_door(ladder):
    offered, _ = ladder
    _chat("c-three", _wake("again"))
    for _ in range(5):
        asyncio.run(delivery.retry_stored_wakes())
        _five_minutes_on()
    assert offered == ["c-three"] * 3 and _tries("c-three") == [3]


def test_a_try_with_no_rung_keeps_its_count(ladder):
    offered, tried = ladder
    tried[0] = False
    _chat("c-kept", _wake("kept for a later turn"))
    asyncio.run(delivery.retry_stored_wakes())
    assert offered == ["c-kept"] and _tries("c-kept") == [0]


def test_a_kept_wake_is_offered_once_in_five_minutes(ladder):
    """A record no rung may take keeps its count, so it stays due: its chat
    is offered again five minutes after its last offer, not at every tick."""
    offered, tried = ladder
    tried[0] = False
    _chat("c-once", _wake("kept for its person's next turn"))
    asyncio.run(delivery.retry_stored_wakes())
    asyncio.run(delivery.retry_stored_wakes())
    assert offered == ["c-once"]
    _five_minutes_on()
    asyncio.run(delivery.retry_stored_wakes())
    assert offered == ["c-once"] * 2 and _tries("c-once") == [0]


def test_a_kept_wake_keeps_its_count(monkeypatch):
    """A wake kept for its person's next turn (a turn of someone else holds
    the chat) was not tried."""
    placed: list[str] = []

    async def _keep(chat, *a, **k):
        placed.append(chat["id"])
        return chat_rebuild.KEEP
    monkeypatch.setattr(chat_rebuild, "_wake_place", _keep)
    _chat("c-hold", _wake("kept", cap="admin"))
    asyncio.run(delivery.retry_stored_wakes())
    assert placed and set(placed) == {"c-hold"} and _tries("c-hold") == [0]


def test_only_the_ticks_failed_try_counts(ladder):
    """A restart's sweep and a machine's reconnect sweep count none."""
    offered, _ = ladder
    _chat("c-boot", _wake("after a restart"))
    asyncio.run(delivery.redeliver_pending_wakes())
    assert offered == ["c-boot"] and _tries("c-boot") == [0]


def test_a_wake_past_its_tries_rides_along_with_a_due_one(ladder):
    offered, _ = ladder
    _chat("c-ride", _wake("spent", tries=3), _wake("due"))
    asyncio.run(delivery.retry_stored_wakes())
    assert offered == ["c-ride"] and sorted(_tries("c-ride")) == [1, 4]


@pytest.mark.parametrize("hold", ["a drain", "the stop", "the start"])
def test_nothing_is_offered_while_the_platform_holds_stops_or_starts(ladder, hold):
    from core import drain
    offered, _ = ladder
    _chat("c-drain", _wake("held"))

    async def _held():
        if hold == "a drain":
            await drain.drain(bound_s=60)
        elif hold == "the stop":
            drain.note_stopping()
        else:
            drain.hold_for_start()
        try:
            return await delivery.retry_stored_wakes()
        finally:
            drain.reset_for_tests()
    assert asyncio.run(_held()) == 0 and offered == []


def test_a_chat_a_turn_runs_on_is_not_offered(ladder, monkeypatch):
    from core.session import turn_holder
    offered, _ = ladder
    _chat("c-busy", _wake("behind a turn"))
    monkeypatch.setattr(turn_holder, "live", lambda chat, **k: object() if chat["id"] == "c-busy" else None)
    asyncio.run(delivery.retry_stored_wakes())
    assert offered == [] and _tries("c-busy") == [0]


def test_the_recovery_sweeps_tick_starts_the_retry(monkeypatch):
    from services.scheduler import run_end
    started: list[str] = []

    async def _retry():
        started.append("retry")
        return 0

    async def _tick():
        from core import background
        await run_end.tick()
        await asyncio.gather(*background.running("run_end"))
    monkeypatch.setattr(delivery, "retry_stored_wakes", _retry)
    asyncio.run(_tick())
    assert started == ["retry"]
