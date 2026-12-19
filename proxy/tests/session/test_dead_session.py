"""A dead session: what is asked about it, and what goes when it is retired.

The order of the steps at each door is ``test_dead_session_doors.py``. Here is
the owner itself: its answers, what it looks at once more and when, and whose
what it drops is by then. Every order is made by an event the test holds.
"""

from __future__ import annotations

import asyncio

import pytest

from core.execution_layer import MachineReach, ResumeVerdict
from core.session import (
    dead_session,
    interactive_session,
    resume_probe,
    session_closing,
    session_state,
)
from core.session.dead_session import Outcome, Settled
from tests import _session_doors as doors
from tests._kept_by_id import GATHERED, HELD, STARTED, Kept

SID, THREAD = "sid-dead", "thread-dead"
RESUMABLE, FRESH, UNKNOWN = ResumeVerdict.RESUMABLE, ResumeVerdict.FRESH, ResumeVerdict.UNKNOWN


@pytest.fixture
def kept(monkeypatch):
    session_closing.reset()
    k = Kept(monkeypatch)
    yield k
    k.drop_all(SID)
    session_closing.reset()


@pytest.fixture
def world(monkeypatch, kept):
    w = doors.install(monkeypatch)
    from core import concurrency
    kept._on(concurrency, "release_chat_slot", "slot")      # ``doors.install`` records the slots itself
    return w


def _answers(monkeypatch, world, verdict, *, at=lambda: None, reach=MachineReach.AWAY):
    """The probe's answer, with ``at`` run while it is out."""
    asked = []

    async def _settle(_layer, sid, **kw):
        asked.append((sid, kw))
        at()
        return verdict
    monkeypatch.setattr(resume_probe, "settle_resume", _settle)
    monkeypatch.setattr(world.layer, "resume_machine_reach", lambda *a, **k: reach)
    return asked


async def _settle(world, **kw):
    return await dead_session.settle_dead(world.layer, SID, agent="a", username="u", budget_s=1.0, **kw)


# -- what is asked -------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(("verdict", "outcome"), [(RESUMABLE, Outcome.RESUMABLE), (FRESH, Outcome.FRESH)])
async def test_what_is_left_of_it(monkeypatch, world, kept, verdict, outcome):
    """Nothing is touched by the question."""
    world.put(SID, doors.ENDED)
    kept.plant(SID, "old")
    asked = _answers(monkeypatch, world, verdict)
    got = await _settle(world, thread=THREAD, external_home="/h", keep_probe=True)
    assert got == Settled(SID, outcome, world.layer, THREAD)
    assert asked == [(SID, {"agent_name": "a", "username": "u", "external_home": "/h", "budget_s": 1.0,
                            "keep_probe": True})]
    assert world.holds(SID) and kept.left(SID, "old") >= {*GATHERED, *STARTED, *HELD}


@pytest.mark.asyncio
@pytest.mark.parametrize(("reach", "local", "connected"), [
    (MachineReach.AWAY, False, False), (MachineReach.CONNECTED, False, True), (MachineReach.LOCAL, True, False)])
async def test_no_answer_changes_nothing(monkeypatch, world, reach, local, connected):
    world.put(SID, doors.ENDED)
    _answers(monkeypatch, world, UNKNOWN, reach=reach)
    with pytest.raises(dead_session.ResumeUndecided) as e:
        await _settle(world)
    assert (e.value.local, e.value.connected) == (local, connected) and world.holds(SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [RESUMABLE, FRESH, UNKNOWN])
@pytest.mark.parametrize("how", ["its process", "its terminal"])
async def test_one_that_came_back_while_it_was_asked_about(monkeypatch, world, verdict, how):
    """Whatever the probe said, no answer included."""
    def _back():
        if how == "its process":
            world.put(SID, doors.RUNS)
        else:
            monkeypatch.setitem(interactive_session._sessions, SID, doors.Terminal("c", SID))
    _answers(monkeypatch, world, verdict, at=_back)
    assert (await _settle(world)).outcome is Outcome.ALIVE


@pytest.mark.asyncio
@pytest.mark.parametrize("place", [doors.ENDED, doors.GRACE, doors.AWAY, doors.NOBODY])
async def test_one_whose_machine_is_not_there_did_not_come_back(world, place):
    world.put(SID, place)
    assert await dead_session.came_back(SID) is False


@pytest.mark.asyncio
async def test_a_terminal_that_ended_did_not_come_back(monkeypatch, world):
    term = doors.Terminal("c", SID)
    term.alive = False
    monkeypatch.setitem(interactive_session._sessions, SID, term)
    assert await dead_session.came_back(SID) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["no wait", "it ends", "the wait runs out"])
async def test_the_one_shot_wake_of_the_chat_ends_first(monkeypatch, world, how):
    """It still writes the conversation the probe reads. Past the wait the
    question is asked beside it."""
    from core.session import session_delivery
    moved = asyncio.Event()

    class _Wake:
        async def wait(self):
            await moved.wait()
            if how == "the wait runs out":
                raise TimeoutError          # what the door's bounded wait raises at its end
            return True
    monkeypatch.setattr(session_delivery, "oneshot_inflight", lambda cid: _Wake() if cid == "c" else None)
    asked = _answers(monkeypatch, world, FRESH)
    task = asyncio.create_task(_settle(world, chat_id="c", oneshot_wait_s=0.0 if how == "no wait" else 30.0))
    for _ in range(5):
        await asyncio.sleep(0)
    assert bool(asked) is (how == "no wait")
    moved.set()
    assert (await asyncio.wait_for(task, 20)).outcome is Outcome.FRESH and asked


# -- what goes -----------------------------------------------------------------------------------

def _settled(world, outcome) -> Settled:
    return Settled(SID, outcome, world.layer, THREAD)


@pytest.mark.asyncio
async def test_a_session_to_resume_keeps_its_id_its_seat_and_its_slot(world, kept):
    world.put(SID, doors.ENDED)
    kept.plant(SID, "old")
    retired = await dead_session.retire(_settled(world, Outcome.RESUMABLE))
    assert (retired.session_id, retired.resume, retired.alive, retired.start) == (SID, True, False, None)
    assert world.prepared == [SID] and not world.holds(SID)
    assert kept.left(SID, "old") >= {*GATHERED, *STARTED, *HELD}


@pytest.mark.asyncio
async def test_a_session_with_nothing_left_gives_back_what_it_held(world, kept):
    world.put(SID, doors.ENDED)
    kept.plant(SID, "old")
    retired = await dead_session.retire(_settled(world, Outcome.FRESH))
    assert retired.session_id != SID and not retired.resume and not retired.alive
    assert world.prepared == [SID] and not world.holds(SID)
    assert kept.gone(SID, "old", *GATHERED, *STARTED, *HELD)


@pytest.mark.asyncio
async def test_a_round_that_keeps_its_slot_gives_back_everything_else(world, kept):
    """A task run's continued round starts fresh under a new id and keeps
    the slot its run holds under the dead one: what the dead id's process
    gathered goes, its seat and the rest of what its start registered go
    back, and the slot stays. The round's own start of the dead id (its
    build) holds nothing back, and leaves nothing owed to its end."""
    world.put(SID, doors.ENDED)
    kept.plant(SID, "old")
    async with session_closing.opening(SID) as start:
        retired = await dead_session.retire(_settled(world, Outcome.FRESH), keep_slot=True)
        assert not start.owes
    assert retired.session_id != SID and not retired.resume and not retired.alive
    assert world.prepared == [SID] and not world.holds(SID)
    assert kept.gone(SID, "old", *GATHERED, *STARTED, "seat")
    assert "slot" in kept.left(SID, "old")


@pytest.mark.asyncio
async def test_a_round_that_keeps_its_slot_finds_a_session_that_came_back(world, kept):
    record = world.put(SID, doors.RUNS)
    kept.plant(SID, "new")
    retired = await dead_session.retire(_settled(world, Outcome.FRESH), keep_slot=True)
    assert retired.alive and retired.session_id == SID
    assert world.layer._sessions[SID] is record and world.prepared == []
    assert kept.left(SID, "new") >= {*GATHERED, *STARTED, *HELD}


@pytest.mark.asyncio
async def test_what_an_ending_terminal_of_the_id_gathered_stays(monkeypatch, world, kept):
    """It is still registered under the id, so its waiting card is its own."""
    world.put(SID, doors.ENDED)
    kept.plant(SID, "old")
    term = doors.Terminal("c", SID)
    term.alive = False
    monkeypatch.setitem(interactive_session._sessions, SID, term)
    await dead_session.retire(_settled(world, Outcome.FRESH))
    assert kept.left(SID, "old") >= set(GATHERED)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [Outcome.RESUMABLE, Outcome.FRESH])
async def test_a_caller_that_keeps_its_id_has_its_start_in_flight(world, kept, outcome):
    """Its seat and its slot stay, and a close of the id that still runs
    leaves them to its start."""
    world.put(SID, doors.ENDED)
    kept.plant(SID, "old")
    retired = await dead_session.retire(_settled(world, outcome), keep_id=True)
    assert retired.session_id == SID and retired.start is not None
    assert kept.left(SID, "old") >= set(HELD) and not session_closing.free(SID)
    assert bool(kept.left(SID, "old") & set(GATHERED)) is (outcome is Outcome.RESUMABLE)
    session_closing.release_held(SID)               # a close that hung, in its last lines
    assert kept.left(SID, "old") >= set(HELD)
    session_closing.end(retired.start)
    assert kept.gone(SID, "old", *HELD)             # the start came to nothing: nobody has it now


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_id", [False, True])
@pytest.mark.parametrize("outcome", [Outcome.RESUMABLE, Outcome.FRESH, Outcome.ALIVE])
async def test_one_that_came_back_before_it_is_retired(world, kept, outcome, keep_id):
    """Read again with nothing between it and the act."""
    record = world.put(SID, doors.RUNS)
    kept.plant(SID, "new")
    retired = await dead_session.retire(_settled(world, outcome), keep_id=keep_id)
    assert retired.alive and retired.session_id == SID and retired.start is None
    assert world.layer._sessions[SID] is record and world.prepared == []
    assert kept.left(SID, "new") >= {*GATHERED, *STARTED, *HELD}
    assert not session_closing.any_start(SID)


@pytest.mark.asyncio
async def test_a_caller_that_keeps_its_id_waits_for_its_close_and_looks_again(world, kept):
    """A start that ran inside that wait is the session then."""
    world.put(SID, doors.ENDED)
    with session_closing.closing(SID):
        task = asyncio.create_task(dead_session.retire(_settled(world, Outcome.FRESH), keep_id=True))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not task.done() and world.prepared == []
        world.put(SID, doors.RUNS)
    retired = await asyncio.wait_for(task, 5)
    assert retired.alive and world.holds(SID) and not session_closing.any_start(SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["a start", "a machine's report"])
async def test_what_another_start_of_the_id_owns_stays(world, kept, by):
    world.put(SID, doors.ENDED)
    kept.plant(SID, "new", *STARTED, *HELD)
    start = None
    if by == "a start":
        start = session_closing._begin(session_closing.Start(SID, live=True))
    else:
        session_state.mark_starting(SID, 60)
    await dead_session.retire(_settled(world, Outcome.FRESH))
    assert kept.left(SID, "new") >= {*STARTED, *HELD}
    assert start is None or start.owes              # one that comes to nothing gives them back
    if start is not None:
        start.owes = False
    session_closing.end(start)


@pytest.mark.asyncio
async def test_a_retire_that_fails_ends_its_start(monkeypatch, world):
    async def _fails(_sid):
        raise OSError("the engine's state")
    monkeypatch.setattr(world.layer, "prepare_resume", _fails)
    with pytest.raises(OSError):
        await dead_session.retire(_settled(world, Outcome.RESUMABLE), keep_id=True)
    assert not session_closing.any_start(SID)


@pytest.mark.asyncio
async def test_a_session_no_layer_was_asked_about(kept):
    """A chat with no layer to ask: nothing resumes it, and its id's own go."""
    kept.plant(SID, "old")
    retired = await dead_session.retire(Settled(SID, Outcome.FRESH))
    assert retired.session_id != SID and kept.gone(SID, "old", *HELD)


# -- the chat's row --------------------------------------------------------------------------------

@pytest.mark.parametrize(("thread", "after"), [
    (THREAD, None),                     # the dead one's: dropped
    ("thread-new", "thread-new"),       # the fresh start wrote its own first
    (None, None)])
def test_the_row_after_a_fresh_start(temp_db, thread, after):
    row = doors.chat_row(session_id=SID, codex_thread_id=thread, context_used=12)
    dead_session.write_fresh_row(row["id"], Settled(SID, Outcome.FRESH, None, THREAD), "sid-new")
    got = temp_db.get_chat(row["id"])
    assert (got["session_id"], got["pending_history_seed"], got["codex_thread_id"], got["context_used"]) == (
        "sid-new", "resume_failed", after, 12)


@pytest.mark.parametrize("seed", ["moved:move-1", "machine_removed:Laptop"])
def test_the_row_after_a_fresh_start_keeps_the_seed_it_holds(temp_db, seed):
    """Its own card and digest are the ones the next turn takes."""
    row = doors.chat_row(session_id=SID, pending_history_seed=seed)
    dead_session.write_fresh_row(row["id"], Settled(SID, Outcome.FRESH), "sid-new")
    got = temp_db.get_chat(row["id"])
    assert (got["session_id"], got["pending_history_seed"]) == ("sid-new", seed)


def test_the_row_of_an_engine_that_has_no_threads(temp_db):
    row = doors.chat_row(session_id=SID, codex_thread_id="another")
    dead_session.write_fresh_row(row["id"], Settled(SID, Outcome.FRESH), "sid-new")
    assert temp_db.get_chat(row["id"])["codex_thread_id"] == "another"


# -- a tool a person allowed -------------------------------------------------------------------------

def _runs_as(username: str, *, caller: str = ""):
    from auth.path_policy import SecurityContext
    outside = {"external_channel": "phone", "external_id": caller} if caller else {}
    return SecurityContext(role="editor", username=username, agent="a", is_admin_agent=False, **outside)


@pytest.mark.parametrize(("before", "now", "kept_there"), [
    (_runs_as("mona"), _runs_as("mona"), True),
    (_runs_as(""), _runs_as(""), True),                    # the agent's own, again
    (_runs_as("mona"), _runs_as("vic"), False),
    (_runs_as("mona"), _runs_as(""), False),
    (_runs_as("", caller="+30210"), _runs_as("", caller="+30210"), True),
    (_runs_as("", caller="+30210"), _runs_as("", caller="+30211"), False),
    (_runs_as("", caller="+30210"), _runs_as(""), False),
    (None, _runs_as("mona"), False),
])
def test_an_allow_covers_its_tool_for_the_person_who_gave_it(before, now, kept_there):
    """A resumed conversation keeps it for them alone. With nobody proven it
    is asked again."""
    try:
        if before is not None:
            session_state.set_session_security(SID, before)
        session_state.remember_session_tool_allow(SID, "a-tool")
        session_state.register_session_state(SID, "ask", now)
        assert session_state.remembers_tool_allows(SID) is kept_there
    finally:
        session_state.cleanup_session_permission_state(SID)
