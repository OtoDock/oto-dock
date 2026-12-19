"""What the closes of Direct LLM and of a terminal clear by their id.

The other layer's closes are ``tests/remote/test_remote_close_owner.py``. Here
are the session the proxy holds itself and its reaper, a chat's terminal and
the one that replaces it, and the three that release by an id alone (the
reapers' ``session_state.reap``, the evictor and ``release_unheld``). Each step acts
only while its owner is the closed session. Every order is made by an event
the test holds.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from core import concurrency
from core.execution_layer import AgentConfig
from core.layers.direct import layer as direct_layer, session as direct_session
from core.session import (
    interactive_session,
    session_closing,
    session_manager,
    session_state,
)
from tests import _terminal
from tests._kept_by_id import (
    GATHERED,
    HELD,
    PULLED,
    STARTED,
    STATE,
    TERMINAL,
    FakeTailer,
    Kept,
)

SID, CHAT = "sid-by-id", "chat-by-id"


@pytest.fixture
def kept(monkeypatch):
    session_closing.reset()
    k = Kept(monkeypatch)
    yield k
    k.drop_all(SID)
    direct_session._direct_sessions.pop(SID, None)
    session_closing.reset()


# -- Direct LLM -----------------------------------------------------------------------------------

class Direct:
    """The layer in the proxy, one session of it, and a close of its tools that can be parked."""

    def __init__(self, kept: Kept, monkeypatch):
        self.kept, self.mp = kept, monkeypatch
        self.layer = direct_layer.DirectLLMExecutionLayer()
        self.reached, self.go_on = asyncio.Event(), asyncio.Event()
        self.go_on.set()

        async def _tools(sid):
            kept.steps.append("tools")
            self.reached.set()
            await self.go_on.wait()
            return True
        monkeypatch.setattr(direct_session.mcp_pool, "close_session", _tools)

    def put(self, mark: str = "old", *, last_activity: float = 0.0) -> None:
        self.record()
        direct_session._direct_sessions[SID].last_activity = last_activity
        self.kept.plant(SID, mark, *STATE, *PULLED, *HELD)

    @staticmethod
    def record() -> None:
        direct_session._direct_sessions[SID] = SimpleNamespace(
            mcp_manager=None, lock=asyncio.Lock(), last_activity=1e18)

    async def parked(self, coro) -> asyncio.Task:
        self.go_on.clear()
        task = asyncio.create_task(coro)
        await asyncio.wait_for(self.reached.wait(), 5)
        return task

    def starts(self, *, parked: asyncio.Event | None = None, fails: bool = False) -> None:
        began = self.began = asyncio.Event()

        async def _impl(session_id, _config):
            self.kept.plant(session_id, "new", *STATE, *HELD)
            began.set()
            if parked is not None:
                await parked.wait()
            if fails:
                raise RuntimeError("no tools")
            self.record()
        self.mp.setattr(self.layer, "_start_session_impl", _impl)

    async def start(self) -> None:
        await self.layer.start_session(SID, AgentConfig(agent_name="a"))


@pytest.fixture
def direct(kept, monkeypatch):
    return lambda: Direct(kept, monkeypatch)


@pytest.mark.asyncio
async def test_the_steps_of_a_direct_llm_close(direct, kept):
    """The id is held from before its record goes to the last line."""
    d = direct()
    d.put()
    held = []
    kept.at_write = lambda: held.append((session_closing.is_closing(SID), SID in direct_session._direct_sessions))
    await d.layer.close_session(SID)
    assert kept.steps == ["tools", "host cache", "outputs", "session events", "key mark", "open start", "secrets",
                          "removal on disk", "seat", "slot"]
    assert held == [(True, False)] and not session_closing.is_closing(SID)
    assert kept.left(SID, "old") == set()


@pytest.mark.asyncio
async def test_a_direct_llm_close_of_an_id_nobody_holds_clears_what_is_there(direct, kept):
    d = direct()
    kept.plant(SID, "old", *STATE, *HELD)
    await d.layer.close_session(SID)
    assert kept.left(SID, "old") == set() and "tools" not in kept.steps


@pytest.mark.asyncio
async def test_a_direct_llm_start_waits_for_a_close_that_runs(direct, kept):
    d = direct()
    d.put()
    close = await d.parked(d.layer.close_session(SID))
    d.starts()
    start = asyncio.create_task(d.start())
    for _ in range(20):
        await asyncio.sleep(0)
    assert not d.began.is_set()
    d.go_on.set()
    await asyncio.gather(close, start)
    assert kept.left(SID, "new") >= {*STATE, *HELD}


@pytest.mark.asyncio
async def test_a_direct_llm_close_past_its_bound_leaves_the_next_start_what_is_its(direct, kept, monkeypatch):
    d = direct()
    d.put()
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    close = await d.parked(d.layer.close_session(SID))
    d.starts()
    await asyncio.wait_for(d.start(), 5)
    d.go_on.set()
    await close
    assert kept.left(SID, "new") >= {*STATE, *HELD} and SID in direct_session._direct_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [False, True])
async def test_a_direct_llm_close_while_a_start_is_in_flight(direct, kept, record):
    """With no session it clears nothing. With a dead one still held it takes
    what that one gathered, and leaves what the start registered and the tools'
    manager, which the start may have been handed."""
    d = direct()
    if record:
        d.put()
    parked = asyncio.Event()
    d.starts(parked=parked)
    start = asyncio.create_task(d.start())
    await asyncio.wait_for(d.began.wait(), 5)
    await d.layer.close_session(SID)
    parked.set()
    await start
    assert kept.left(SID, "new") == ({*STARTED, *HELD} if record else {*STATE, *HELD})
    assert "tools" not in kept.steps


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
async def test_a_direct_llm_start_that_fails(direct, kept, held):
    """It drops the state it registered, never over a session that was held.
    The seat and the slot are its caller's."""
    d = direct()
    if held:
        d.put()
    d.starts(fails=True)
    with pytest.raises(RuntimeError):
        await d.start()
    assert kept.gone(SID, "new", *STARTED) is not held and kept.left(SID, "new") >= set(HELD)
    assert "removal on disk" not in kept.steps and not session_state.is_starting(SID)


@pytest.mark.asyncio
async def test_a_direct_llm_start_that_fails_over_a_session_closed_meanwhile(direct, kept):
    d = direct()
    d.put()
    parked = asyncio.Event()
    d.starts(parked=parked, fails=True)
    start = asyncio.create_task(d.start())
    await asyncio.wait_for(d.began.wait(), 5)
    await d.layer.close_session(SID)
    assert kept.left(SID, "new") >= {*STARTED, *HELD}
    parked.set()
    with pytest.raises(RuntimeError):
        await start
    assert kept.gone(SID, "new", *STARTED, *HELD)


@pytest.mark.asyncio
async def test_a_direct_llm_session_has_its_starts_life(direct, kept):
    d = direct()
    d.starts()
    await d.start()
    session = direct_session._direct_sessions[SID]
    assert session.life is session_closing.life_of(SID) is not None
    assert session_closing.owns(SID, session)


@pytest.mark.asyncio
async def test_what_a_resume_of_lost_tools_drops_holds_the_id(direct, kept, monkeypatch):
    """Its slot stays the caller's."""
    d = direct()
    d.put()
    monkeypatch.setattr(d.layer, "_tools_gone", lambda sid, session: True)
    seen = []
    kept.at_write = lambda: seen.append(session_closing.is_closing(SID))
    await d.layer.prepare_resume(SID)
    assert seen == [True] and kept.gone(SID, "old", *STATE, "seat") and kept.whose(SID, "slot") == "old"


# -- Direct LLM's reaper --------------------------------------------------------------------------------

def _idle(d: Direct) -> None:
    """A session past the timeout that waits on nobody."""
    d.put(last_activity=-1e18)
    d.kept.drop_all(SID)
    d.kept.plant(SID, "old", *(k for k in (*STATE, *PULLED, *HELD) if k != "card"))
    d.kept.steps.clear()


@pytest.mark.asyncio
async def test_the_idle_reaper_gives_back_a_direct_llm_session(direct, kept):
    """Its tools, its state, its slot and its seat, as a close does."""
    d = direct()
    _idle(d)
    await direct_session._reap_idle_direct_pass()
    assert kept.steps[0] == "tools" and kept.steps[-3:] == ["seat", "slot", "removal on disk"]
    assert SID not in direct_session._direct_sessions and kept.left(SID, "old") == set()


@pytest.mark.asyncio
async def test_a_session_that_waits_on_a_person_is_not_reaped(direct, kept):
    d = direct()
    d.put(last_activity=-1e18)
    await direct_session._reap_idle_direct_pass()
    assert kept.steps == [] and SID in direct_session._direct_sessions


@pytest.mark.asyncio
async def test_a_start_waits_for_the_reapers_close(direct, kept):
    d = direct()
    _idle(d)
    reap = await d.parked(direct_session._reap_idle_direct_pass())
    assert session_closing.is_closing(SID)
    d.starts()
    start = asyncio.create_task(d.start())
    for _ in range(20):
        await asyncio.sleep(0)
    assert not d.began.is_set()
    d.go_on.set()
    await asyncio.gather(reap, start)
    assert kept.left(SID, "new") >= {*STATE, *HELD} and SID in direct_session._direct_sessions


@pytest.mark.asyncio
async def test_a_reapers_close_past_its_bound_leaves_the_next_start_what_is_its(direct, kept, monkeypatch):
    d = direct()
    _idle(d)
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    reap = await d.parked(direct_session._reap_idle_direct_pass())
    d.starts()
    await asyncio.wait_for(d.start(), 5)
    d.go_on.set()
    await reap
    assert kept.left(SID, "new") >= {*STATE, *HELD} and SID in direct_session._direct_sessions


@pytest.mark.asyncio
async def test_a_start_between_the_records_removal_and_the_close_keeps_its_tools(direct, kept):
    """The pass takes every record out first and closes them one by one."""
    d = direct()
    kept.plant(SID, "new", *STATE, *HELD)
    with session_closing.starting(SID):
        await session_state.reap(SID, direct_session.mcp_pool.close_session)
        assert kept.left(SID, "new") >= {*STARTED, *HELD} and "tools" not in kept.steps
    assert kept.gone(SID, "new", *STARTED, *HELD)          # it came to nothing
    assert d is not None


# -- the three that release by an id ---------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("started", [False, True])
async def test_a_reapers_close_gives_back_what_nobody_else_owns_whatever_it_does(kept, fails, started):
    kept.plant(SID, "old", *STARTED, *HELD)
    going, go_on = asyncio.Event(), asyncio.Event()

    async def _close(_sid):
        going.set()
        await go_on.wait()
        if fails:
            raise OSError("stuck")
    reap = asyncio.create_task(session_state.reap(SID, _close))
    await going.wait()
    if started:
        direct_session._direct_sessions[SID] = SimpleNamespace(life=None)
        kept.plant(SID, "new", *STARTED, *HELD)
    go_on.set()
    await reap
    if started:
        assert kept.left(SID, "new") == {*STARTED, *HELD}
    else:
        assert kept.left(SID, "old") == set()


@pytest.mark.parametrize("taken_by", ["nobody", "a start", "a door", "a machine's report", "a record"])
def test_what_nobody_holds_is_given_back(kept, taken_by):
    """What its process gathered goes while no record owns it, the rest with
    the seat and the slot while nothing has the id."""
    kept.plant(SID, "new", *STATE, *HELD)
    start = None
    if taken_by in ("a start", "a door"):
        start = session_closing._begin(session_closing.Start(SID, live=taken_by == "a start"))
    elif taken_by == "a machine's report":
        session_state.mark_starting(SID, 60)
    elif taken_by == "a record":
        direct_session._direct_sessions[SID] = SimpleNamespace(life=None)
    session_manager.release_unheld(SID)
    left = kept.left(SID, "new")
    if taken_by == "nobody":
        assert left == set()
        assert kept.steps == ["host cache", "outputs", "session events", "key mark", "open start", "secrets", "seat",
                              "slot"]
    else:
        assert left == {*STARTED, *HELD} | (set(STATE) if taken_by == "a record" else set())
    if start is not None:
        # One that comes to nothing gives it back.
        session_closing.end(start)
        assert kept.left(SID, "new") == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("prewarm", [False, True])
@pytest.mark.parametrize("taken_by", ["nobody", "a start", "a door", "another record"])
async def test_the_evictor_takes_the_slot_of_the_record_it_chose(kept, monkeypatch, taken_by, prewarm):
    """A start over the record, or another record that owns, has the slot by
    now: the scan offers no such victim, and the evictor asks once more. A
    pre-warm it does not take stays one."""
    from core.session import prewarm_session_registry
    monkeypatch.setattr(prewarm_session_registry, "_entries", {})
    if prewarm:
        await prewarm_session_registry.register(SID, agent="a", role="member")
    record = SimpleNamespace(life=None, last_activity=0.0, user_sub="", mcp_manager=None, lock=asyncio.Lock())
    direct_session._direct_sessions[SID] = record
    monkeypatch.setattr(concurrency, "_cond", asyncio.Condition())
    monkeypatch.setattr(concurrency, "_sessions", {SID: "chat"})
    from core import concurrency_scan
    monkeypatch.setattr(concurrency_scan, "_sessions", concurrency._sessions)
    start = None
    if taken_by in ("a start", "a door"):
        start = session_closing._begin(session_closing.Start(SID, live=taken_by == "a start"))
    elif taken_by == "another record":
        record.life = object()
        monkeypatch.setitem(interactive_session._sessions, SID, SimpleNamespace(life=None, alive=True, is_remote=True))
    scan = await concurrency_scan._oldest_evictable_local(0.0)
    assert (scan.victim is not None) is (taken_by == "nobody")
    closed = []

    async def _close(sid):
        closed.append(sid)
    monkeypatch.setattr(session_manager.holding_engines()["direct-llm"], "close_session", _close)
    assert await concurrency._evict_one(SID, "direct", is_prewarm=prewarm) is (taken_by == "nobody")
    assert (SID in concurrency._sessions) is (taken_by != "nobody")
    assert closed == ([SID] if taken_by == "nobody" else [])
    assert (SID in prewarm_session_registry._entries) is (prewarm and taken_by != "nobody")
    session_closing.end(start)


# -- a terminal --------------------------------------------------------------------------------------------

class Term:
    """Real terminals on a stand-in PTY, over a tailer the test holds."""

    def __init__(self, kept: Kept, monkeypatch):
        from core.events import stream_pump
        from services.scheduler import delivery
        self.kept, self.mp = kept, monkeypatch
        self.tailer = FakeTailer(kept)
        self.asked: list[str] = []

        async def _slot(sid, **kw):
            self.asked.append(kw["target"])
            kept.plant(sid, "new" if "slot" in self._new else "old", "slot")
            return concurrency.Admission(True, "", "")

        async def _none(*_a, **_kw):
            return 0
        self._new: set[str] = set()
        monkeypatch.setattr(interactive_session.InteractiveSession, "_tailer", lambda _s: self.tailer)
        self.rehomed: list[str] = []

        async def _rehome(sid, **kw):
            self.rehomed.append(kw["target"])
            return concurrency.Admission(True, "", "")
        monkeypatch.setattr(concurrency, "acquire_chat_slot", _slot)
        monkeypatch.setattr(concurrency, "rehome_slot", _rehome)
        monkeypatch.setattr(delivery, "hand_stored_wakes_to", _none)
        monkeypatch.setattr(stream_pump, "replay_noted_wakes", lambda cid: kept.steps.append("held wakes"))

    async def register(self, mark: str = "old"):
        if mark == "new":
            self._new.add("slot")
        return await _terminal.register(session_id=SID, chat_id=CHAT, agent_name="a")

    async def last_rows_held(self, term, reason="exited") -> asyncio.Task:
        """The close of ``term``, waiting in its last read of the transcript."""
        self.tailer.held, self.tailer.reading = threading.Event(), asyncio.Event()
        task = asyncio.create_task(term.close(reason=reason))
        await asyncio.wait_for(self.tailer.reading.wait(), 5)
        return task

    def let_go(self) -> None:
        self.tailer.held.set()
        self.tailer.held = self.tailer.reading = None


#: What a terminal's close clears under its id, beside the process's own.
_CLEARED = {*STATE, *PULLED, *HELD, "home", *TERMINAL}
#: Of it, what is a start's from its registration on.
_STARTS = {*STARTED, *HELD, "home", *TERMINAL}


@pytest.mark.asyncio
async def test_the_steps_of_a_terminals_close(kept, monkeypatch):
    """The registry lets go between the home and the seat. The id is held
    from the first line to the last step by it, and no longer."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    kept.plant(SID, "old")
    kept.steps.clear()
    seen = []
    kept.at_write = lambda: seen.append((session_closing.is_closing(SID), term._closed))
    await term.close(reason="asked")
    assert kept.steps == ["last rows", "home", "seat", "slot", "host cache", "outputs", "session events", "key mark",
                          "open start", "secrets", "cursor", "engine text", "listed tools", "held wakes",
                          "removal on disk"]
    assert seen == [(False, True)] and interactive_session.get(SID) is None
    assert kept.gone(SID, "old", *_CLEARED)


@pytest.mark.asyncio
async def test_a_start_waits_for_a_terminals_close(kept, monkeypatch):
    """From its first line, its last rows included. Its prompts are handed
    back and its viewers told once nothing holds the id."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    told = []
    term.on_close = lambda _s, _r: told.append(session_closing.is_closing(SID))
    close = await t.last_rows_held(term)
    wait = asyncio.create_task(session_closing.wait_closed(SID))
    for _ in range(20):
        await asyncio.sleep(0)
    assert interactive_session.get(SID) is term and not term.alive
    assert session_closing.is_closing(SID) and not wait.done()
    t.let_go()
    await asyncio.gather(close, wait)
    assert interactive_session.get(SID) is None and told == [False]


@pytest.mark.asyncio
async def test_a_terminal_that_ends_past_its_bound_leaves_its_successor_what_is_its(kept, monkeypatch):
    """The process ended and its close reads the last rows when the chat is
    started again under the id, past the hold."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    kept.plant(SID, "old")
    close = await t.last_rows_held(term)
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    held = t.tailer.held
    try:
        with session_closing.starting(SID):
            kept.plant(SID, "new")           # what ``start_session`` registers before the terminal
            t.tailer.held = None
            successor = await t.register("new")
        assert interactive_session.get(SID) is successor
    finally:
        held.set()
        await close
    assert interactive_session.get(SID) is successor and successor.alive
    assert kept.left(SID, "new") >= _STARTS
    await successor.close()


@pytest.mark.asyncio
async def test_a_terminal_that_is_replaced_leaves_what_its_successor_registered(kept, monkeypatch):
    """The registration closes the live terminal it replaces, inside its own
    start: what that process gathered goes before the new one exists, what
    the start registered stays, its slot on the box the new one runs on."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    with session_closing.starting(SID):
        kept.plant(SID, "new")
        kept.steps.clear()
        made = []

        def _pty(**kw):
            made.append((term._closed, kept.left(SID, "new") & set(GATHERED)))
            return _terminal.StandInPty(**kw)
        t._new.add("slot")
        successor = await _terminal.register(session_id=SID, chat_id=CHAT, agent_name="a", pty=_pty)
    assert made == [(True, set())] and interactive_session.get(SID) is successor
    assert kept.left(SID, "new") >= _STARTS
    assert t.rehomed == [_terminal.MACHINE] and "removal on disk" not in kept.steps       # the id registers again at once
    await successor.close()


@pytest.mark.asyncio
async def test_the_replaced_terminals_floor_word_and_maker_are_not_the_successors(kept, monkeypatch):
    """They were kept while its process ran. Its tokens are refused from the
    moment it ended, the new process's pass."""
    t = Term(kept, monkeypatch)
    session_state.register_session_state(SID, "ask", None, token_minted_at=100)
    await t.register()
    session_state.note_built_for(SID, "someone")
    with session_closing.starting(SID):
        session_state.register_session_state(SID, "plan", None, token_minted_at=200)
        assert session_state._session_token_floor[SID] == 100       # its process still runs
        chat = {"id": CHAT}
        successor = interactive_session.InteractiveSession(target="m-stand-in", session_id=SID, chat_id=CHAT, agent_name="a", chat_row=chat)
        successor.permission_mode, successor.token_minted_at = "plan", 200

        async def _make(s):
            assert session_state._session_token_floor[SID] == 200 and session_state.built_for(SID) == ""
            return _terminal.StandInPty(on_output=s._fanout_output)
        await interactive_session._register_session(successor, pty_factory=_make)
    asked = [session_state.session_token_refusal({"sid": SID, "iat": iat}) for iat in (150, 200)]
    assert asked == ["stale", ""] and session_state._live_words[SID] == session_state.terminal_mode("plan")
    await successor.close()


@pytest.mark.asyncio
async def test_a_start_after_a_terminals_close_ended_keeps_its_own(kept, monkeypatch):
    t = Term(kept, monkeypatch)
    term = await t.register()
    kept.plant(SID, "old")
    await term.close(reason="exited")
    kept.plant(SID, "new")
    successor = await t.register("new")
    assert kept.left(SID, "new") >= _CLEARED
    await successor.close()


@pytest.mark.asyncio
async def test_a_registration_that_replaced_a_terminal_and_failed_gives_up_what_was_left_to_it(kept, monkeypatch):
    t = Term(kept, monkeypatch)
    term = await t.register()

    def _no(**_kw):
        raise OSError("no terminal")
    with pytest.raises(OSError):
        with session_closing.starting(SID):
            kept.plant(SID, "new", *STATE, *HELD)
            await _terminal.register(session_id=SID, chat_id=CHAT, agent_name="a", pty=_no)
    assert term._closed and interactive_session.get(SID) is None
    assert kept.gone(SID, "new", *STARTED, *HELD)


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "replaced", "waits"), [
    ("closed", False, True), ("chat_deleted", False, True), ("superseded", False, True), ("superseded", True, False)])
async def test_which_close_of_a_terminal_waits_for_the_disk(kept, monkeypatch, reason, replaced, waits):
    """All but a registration's, which says so itself: the reason's word is
    also what a take-over on its machine closes with."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    kept.plant(SID, "old")
    await term.close(reason=reason, replaced=replaced)
    assert ("removal on disk" in kept.steps) is waits


@pytest.mark.asyncio
@pytest.mark.parametrize("beside", [False, True])
async def test_the_end_its_last_rows_tell(kept, monkeypatch, beside):
    """The tail reads by the id: beside a later session of it, the end it
    finds may be that one's, and completes nothing here."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    done = []
    monkeypatch.setattr(term, "_maybe_fire_turn_complete", lambda *a, **k: done.append(True))
    monkeypatch.setattr(t.tailer, "resolve_and_tail", lambda *_a: {"turn_complete": True})
    if beside:
        direct_session._direct_sessions[SID] = SimpleNamespace(life=None)
    await term.close()
    assert done == ([] if beside else [True])


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_came_last", [True, False])
async def test_a_terminal_beside_another_session_of_its_id(kept, monkeypatch, terminal_came_last):
    """What is kept is the one's whose start came last: its close clears it
    and ends the other, which would run by a state that was never its own."""
    t = Term(kept, monkeypatch)
    first = session_closing.new_life(SID)
    second = session_closing.new_life(SID)
    term = await t.register()
    term.life, other = (second, first) if terminal_came_last else (first, second)
    direct_session._direct_sessions[SID] = SimpleNamespace(life=other, mcp_manager=None, lock=asyncio.Lock())
    kept.plant(SID, "old")
    await term.close(reason="idle")
    assert (SID in direct_session._direct_sessions) is not terminal_came_last
    assert bool(kept.left(SID, "old") & _STARTS) is not terminal_came_last
    # The other session's waiting cards are its own to answer.
    assert ("card" in kept.left(SID, "old")) is not terminal_came_last


@pytest.mark.asyncio
async def test_a_terminal_on_its_machine_gives_up_the_slot_of_the_one_it_replaced(monkeypatch):
    """A paired machine counts its own sessions."""
    monkeypatch.setattr(concurrency, "_cond", asyncio.Condition())
    monkeypatch.setattr(concurrency, "_no_machine", lambda sid, target: False)
    monkeypatch.setattr(concurrency, "_box_for", lambda sid, target: None)
    removed = []
    monkeypatch.setattr(concurrency, "_remove", lambda sid: removed.append(sid) or 100)

    async def _acquire(sid, **kw):
        return concurrency.Admission(True, "", "")
    monkeypatch.setattr(concurrency, "acquire_chat_slot", _acquire)
    assert await concurrency.rehome_slot(SID, target="machine")
    assert removed == [SID]


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_the_prompts_a_terminal_holds_are_handed_back_after_its_last_line(kept, monkeypatch, queued):
    t = Term(kept, monkeypatch)
    term = await t.register()
    handed = []

    async def _redeliver(sess, items):
        handed.append((sess._closed, interactive_session.get(SID), [i["text"] for i in items]))
    monkeypatch.setattr(interactive_session, "_redeliver_pending", _redeliver)
    if queued:
        term._prompt_queue.append({"text": "hi"})
    await term.close(reason="idle")
    await asyncio.sleep(0)
    assert handed == ([(True, None, ["hi"])] if queued else [])
    assert ("held wakes" in kept.steps) is not queued


@pytest.mark.asyncio
async def test_a_close_twice_is_one_close(kept, monkeypatch):
    """The second caller comes back before the first is done."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    close = await t.last_rows_held(term)
    await asyncio.wait_for(term.close(reason="again"), 1)
    assert interactive_session.get(SID) is term
    t.let_go()
    await close
    assert kept.steps.count("seat") == 1


@pytest.mark.asyncio
async def test_a_close_its_caller_cuts_lets_go_of_the_id(kept, monkeypatch):
    """Cut in its last read of the transcript: the registry, the seat, the
    slot and what is kept by the id go, as at the close's own end."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    kept.plant(SID, "old")
    close = await t.last_rows_held(term)
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close
    t.let_go()
    assert interactive_session.get(SID) is None and not session_state.session_is_held(SID)
    assert kept.gone(SID, "old", *STARTED, "seat", "slot")
    assert not session_state.may_take_back(SID)


def test_a_close_drops_the_card_its_page_would_show_again(kept, monkeypatch):
    """Nobody else owns what the id gathered: the page's copy of its waiting
    card goes. A record of the id that owns keeps its own."""
    from core.events import pump_prompts
    monkeypatch.setitem(pump_prompts._pending_permissions, SID, {"request_id": "r-closed"})
    session_state.forget_parts(SID)
    assert SID not in pump_prompts._pending_permissions
    monkeypatch.setitem(pump_prompts._pending_permissions, SID, {"request_id": "r-its-own"})
    monkeypatch.setitem(interactive_session._sessions, SID, SimpleNamespace(life=None, alive=True, is_remote=True))
    session_state.forget_parts(SID, object())
    assert pump_prompts._pending_permissions[SID]["request_id"] == "r-its-own"


@pytest.mark.asyncio
async def test_a_close_cut_while_its_drainer_ends_is_cut(kept, monkeypatch):
    """Its caller's cancel is told apart from the drainer's own end, and it
    lets go of the id as any cut close does."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    stopping, release = asyncio.Event(), asyncio.Event()

    async def _drain():
        try:
            await asyncio.Event().wait()
        finally:
            stopping.set()
            await release.wait()
    if term._drainer is not None:
        term._drainer.cancel()
    term._drainer = asyncio.create_task(_drain())
    await asyncio.sleep(0)
    close = asyncio.create_task(term.close(reason="closed"))
    await asyncio.wait_for(stopping.wait(), 5)       # the close waits for its drainer's end
    close.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await close
    assert interactive_session.get(SID) is None and not session_state.session_is_held(SID)


@pytest.mark.asyncio
async def test_a_task_that_caught_its_cancel_closes_its_terminal_whole(kept, monkeypatch):
    """A run's handler closes its terminal from the cancel it caught. The
    drainer's own end is no cut, however its cancel surfaces."""
    t = Term(kept, monkeypatch)
    term = await t.register()

    async def _drain():
        await asyncio.Event().wait()                 # its cancel surfaces at its end
    if term._drainer is not None:
        term._drainer.cancel()
    term._drainer = asyncio.create_task(_drain())
    pty = term.pty
    entered = asyncio.Event()

    async def _handler():
        try:
            entered.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await term.close(reason="closed")
    run = asyncio.create_task(_handler())
    await entered.wait()
    run.cancel()
    await run
    assert pty.closed and "last rows" in kept.steps
    assert interactive_session.get(SID) is None and not session_state.session_is_held(SID)


@pytest.mark.asyncio
async def test_a_pre_warms_close_goes_on_when_the_next_pre_warm_cuts_its_socket_task(monkeypatch):
    from core.session import prewarm_session_registry as prewarm, session_manager
    from tests import _session_doors as doors
    began, go_on, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class _Layer:
        async def close_session(self, sid):
            began.set()
            await go_on.wait()
            ended.set()
    monkeypatch.setattr(session_manager, "layer_for_prewarm", lambda sid, path: _Layer())
    monkeypatch.setitem(prewarm._entries, SID, SimpleNamespace(user_sub=doors.OWNER, agent=doors.AGENT))
    conn = doors.socket(None)
    conn._pre_warmed_sid, conn._pre_warmed_exec_path = SID, "claude-code-cli"

    async def scenario():
        task = asyncio.create_task(conn._release_prewarm())
        await asyncio.wait_for(began.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        go_on.set()
        await ended.wait()

    await asyncio.wait_for(scenario(), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("beside", [False, True])
async def test_a_terminal_whose_pty_fails_gives_back_its_own_slot_alone(kept, monkeypatch, beside):
    """Beside the chat's headless session of the id, that one's slot stays."""
    Term(kept, monkeypatch)
    if beside:
        direct_session._direct_sessions[SID] = SimpleNamespace(life=None, mcp_manager=None, lock=asyncio.Lock())
    released: list[str] = []
    monkeypatch.setattr(concurrency, "release_chat_slot", released.append)

    def _fails(*_a, **_kw):
        raise OSError("no pty")
    with pytest.raises(OSError):
        await _terminal.register(session_id=SID, chat_id=CHAT, agent_name="a", pty=_fails)
    direct_session._direct_sessions.pop(SID, None)
    assert released == ([] if beside else [SID])


@pytest.mark.asyncio
async def test_a_submits_tail_leaves_the_debounces_timer(kept, monkeypatch):
    """Both wait at once, and the close cancels what waits."""
    t = Term(kept, monkeypatch)
    term = await t.register()
    timer = term._tail_handle = asyncio.get_running_loop().call_later(3600, lambda: None)

    async def _tail():
        return None
    monkeypatch.setattr(term, "_tail_and_maybe_complete", _tail)
    term._mark_ready()
    term._schedule_submit_tails()
    assert [h._callback.__name__ for h in term._submit_tail_handles] == ["_run_submit_tail"] * 2
    term._run_submit_tail()
    await term.close()
    assert timer.cancelled()


def test_the_two_parts_cover_what_a_close_of_state_clears(kept):
    """``forget_session`` is both parts, in one call."""
    kept.plant(SID, "old", *STATE)
    assert session_state.cleanup_session_permission_state(SID) is True     # the context named a machine
    assert kept.left(SID, "old") == set()
    assert set(GATHERED) | set(STARTED) == set(STATE)
    assert session_state.cleanup_session_permission_state(SID) is False


def test_a_terminals_drainer_is_started_once_and_its_close_ends_it():
    """The drainer's handle is kept: a second start starts none, and the
    session's close cancels and awaits it."""
    from core import background
    from core.session.interactive_session import InteractiveSession

    async def scene():
        sess = InteractiveSession.__new__(InteractiveSession)
        sess.session_id, sess.chat_id, sess._closing, sess.on_perm_event = "s-drain", "", False, None
        sess._drainer = None
        sess._start_drainer()
        sess._start_drainer()
        started = len(background.running("interactive-drainer"))
        sess._drainer.cancel()
        await asyncio.gather(sess._drainer, return_exceptions=True)
        return started, background.running("interactive-drainer")
    assert asyncio.run(scene()) == (1, [])
