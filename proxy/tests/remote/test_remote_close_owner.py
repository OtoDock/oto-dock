"""What the close of a machine's session clears by its id, and whose it was.

The close of a record clears what is kept under the id: what its process
gathered and what its start registered. Between its steps it waits (for the
engine's state, the machine's ack, the disk), and a start that went on past
the hold's bound, or was in flight before the close, owns what a start
registers: each step acts only while its owner is the closed session.
Every order is made by an event the test holds.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core import concurrency, file_commit
from core.execution_layer import AgentConfig
from core.remote import remote_execution, remote_session_start
from core.session import session_closing, session_state
from tests import _session_doors as doors
from tests._kept_by_id import FILES, GATHERED, HELD, PULLED, STARTED, Kept

SID = "sid-owner"
#: What a start owns from its registration on, and what a process gathers.
STARTS = {*STARTED, *HELD, *FILES}
GATHERS = {*GATHERED, *PULLED}


class Scene:
    """A real remote layer holding one session, whose close can be parked."""

    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.kept = Kept(monkeypatch)
        self.world = doors.install(monkeypatch)
        # ``doors.install`` records the slots itself: the kinds' own stand-in again.
        self.kept._on(concurrency, "release_chat_slot", "slot")
        self.links, self.layer = self.world.links, self.world.layer
        self.reached = asyncio.Event()
        self.park_at = ""
        self.go_on = asyncio.Event()
        steps = self.kept.steps
        real_send, real_run = self.links.send_command, file_commit.run_in
        adapter = self.layer._adapter(SimpleNamespace(execution_path="claude-code-cli"))

        async def _close_state(_info):
            steps.append("engine's state")
            await self.wait("engine")

        async def _send(machine_id, frame, timeout=30.0):
            steps.append(f"frame {frame['type']}")
            got = await real_send(machine_id, frame, timeout)
            await self.wait("ack")
            return got

        async def _run_in(lane, fn, /, *args, **kw):
            await self.wait("disk")
            return await real_run(lane, fn, *args, **kw)
        monkeypatch.setattr(type(adapter), "close_state", lambda _a, info: _close_state(info))
        self.links.send_command = _send
        self.links.remove_session_queue = lambda m, sid: steps.append("queue")
        self.links.debit_reported_session = lambda m: steps.append("count")
        monkeypatch.setattr(remote_execution.file_commit, "run_in", _run_in)

    async def wait(self, where: str) -> None:
        if self.park_at == where and not self.go_on.is_set():
            self.reached.set()
            await self.go_on.wait()

    def put(self, mark: str = "old"):
        info = self.world.put(SID, doors.RUNS)
        info.prompt_file = f"/nowhere/{SID}"
        self.kept.plant(SID, mark)
        return info

    async def close_parked(self, where: str) -> asyncio.Task:
        """The close, waiting at ``where``."""
        self.park_at = where
        if where == "written":
            self.kept.written, self.kept.at_write = self.go_on, self.reached.set
        task = asyncio.create_task(self.layer.close_session(SID))
        await asyncio.wait_for(self.reached.wait(), 5)
        return task

    def starts(self, *, parked: asyncio.Event | None = None, fails: bool = False) -> None:
        """The start's own body: what it puts under the id, and its record.
        ``parked`` is waited for once it registered, before the insert."""
        began = self.began = asyncio.Event()

        async def _impl(_layer, session_id, config, registered):
            self.kept.plant(session_id, "new")
            registered.append(True)
            began.set()
            if parked is not None:
                await parked.wait()
            if fails:
                raise RuntimeError("the machine refused it")
            info = self.world.put(session_id, doors.RUNS, incarnation="new")
            info.prompt_file = f"/nowhere/{session_id}"
        self.mp.setattr(remote_session_start.RemoteSessionStartMixin, "_start_session_impl", _impl)

    async def start(self) -> None:
        await self.layer.start_session(SID, AgentConfig(agent_name=doors.AGENT))


@pytest.fixture
def scene(monkeypatch):
    session_closing.reset()
    made = []

    def _make() -> Scene:
        s = Scene(monkeypatch)
        made.append(s)
        return s
    yield _make
    for s in made:
        s.kept.drop_all(SID)
    session_closing.reset()


# -- a close alone -----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_steps_of_a_close(scene):
    """Their order, with the record out of the registry before the first and
    the id held from there to the last."""
    s = scene()
    s.put()
    held = []
    s.kept.at_write = lambda: held.append((session_closing.is_closing(SID), s.world.holds(SID)))
    await s.layer.close_session(SID)
    assert s.kept.steps == [
        "engine's state", "frame close_session", "count", "queue", "host cache", "outputs", "session events",
        "key mark", "open start", "secrets", "removal on disk", "prompt file", "home", "seat", "slot"]
    assert held == [(True, False)] and not session_closing.is_closing(SID)
    assert not session_state.is_starting(SID)


@pytest.mark.asyncio
async def test_a_close_leaves_nothing_of_its_session(scene):
    s = scene()
    s.put()
    await s.layer.close_session(SID)
    assert s.kept.gone(SID, "old", *STARTS, *GATHERS)
    await asyncio.sleep(0)
    assert s.kept.ended == [SID]          # its sessions with the Docker tools


@pytest.mark.asyncio
async def test_a_close_that_fails_on_the_way_gives_back_the_seat_and_the_slot(scene):
    s = scene()
    s.put()

    def _raise():
        raise OSError("the disk")
    s.kept.at_write = _raise
    with pytest.raises(OSError):
        await s.layer.close_session(SID)
    assert s.kept.gone(SID, "old", *HELD) and not session_closing.is_closing(SID)
    assert s.kept.whose(SID, "home") == "old"


@pytest.mark.asyncio
async def test_a_machine_that_is_away_is_told_nothing_and_the_rest_goes(scene):
    s = scene()
    s.put()
    s.links.linked.clear()
    await s.layer.close_session(SID)
    assert s.links.closes() == [] and s.kept.gone(SID, "old", *STARTS, *GATHERS)


def _close_frames(s: Scene) -> list[dict]:
    return [f for _m, f in s.links.frames if f["type"] == "close_session"]


@pytest.mark.asyncio
async def test_the_close_frame_names_the_object_the_machine_started(scene):
    s = scene()
    s.put().incarnation = "the-one-closed"
    await s.layer.close_session(SID)
    assert _close_frames(s) == [
        {"type": "close_session", "session_id": SID, "incarnation": "the-one-closed"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("beside", ["nobody", "a start", "a record"])
async def test_a_record_that_names_no_object_closes_by_its_id_alone(scene, beside):
    """Only while no later start or record of the id may be what the machine holds."""
    s = scene()
    info = s.put()
    s.layer._sessions.pop(SID)
    if beside == "a record":
        s.world.put(SID, doors.RUNS, incarnation="later")
    if beside == "a start":
        with session_closing.starting(SID):
            await s.layer._end_process(SID, info)
    else:
        await s.layer._end_process(SID, info)
    assert _close_frames(s) == ([{"type": "close_session", "session_id": SID}] if beside == "nobody" else [])


@pytest.mark.asyncio
async def test_a_close_of_an_id_nobody_holds_clears_nothing(scene):
    s = scene()
    s.kept.plant(SID, "new")
    await s.layer.close_session(SID)
    assert s.kept.steps == [] and s.kept.left(SID, "new") >= STARTS | GATHERS


# -- a start after a close that still runs ------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["engine", "ack", "written", "disk"])
async def test_a_start_waits_for_a_close_that_runs(scene, where):
    s = scene()
    s.put()
    close = await s.close_parked(where)
    s.starts()
    start = asyncio.create_task(s.start())
    for _ in range(20):
        await asyncio.sleep(0)
    assert not s.began.is_set()
    s.go_on.set()
    await asyncio.gather(close, start)
    assert s.kept.left(SID, "new") >= STARTS | GATHERS and s.world.holds(SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["engine", "ack", "written", "disk"])
async def test_a_close_past_its_bound_leaves_the_next_start_what_is_its(scene, monkeypatch, where):
    """Its state, its files, its seat, its slot, and what its process gathered
    since: the record is there, and nothing under its id is the closed one's."""
    s = scene()
    s.put()
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    close = await s.close_parked(where)
    s.starts()
    await asyncio.wait_for(s.start(), 5)
    s.kept.steps.clear()
    s.go_on.set()
    await close
    assert s.kept.left(SID, "new") >= STARTS | GATHERS
    assert s.world.holds(SID) and s.layer._sessions[SID].incarnation == "new"
    assert not {"queue", *STARTS, *GATHERS} & set(s.kept.steps)


@pytest.mark.asyncio
async def test_a_start_beside_a_close_finds_nothing_its_process_left(scene, monkeypatch):
    """What the closing process gathered goes before the new one exists."""
    s = scene()
    s.put()
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    close = await s.close_parked("ack")
    seen = {}

    async def _impl(_layer, session_id, config, registered):
        seen["old"] = s.kept.left(session_id, "old")
    monkeypatch.setattr(remote_session_start.RemoteSessionStartMixin, "_start_session_impl", _impl)
    await asyncio.wait_for(s.start(), 5)
    assert not seen["old"] & set(GATHERED)
    s.go_on.set()
    await close
    # It put nothing there, so the close ends its own.
    assert s.kept.gone(SID, "old", *STARTS)


@pytest.mark.asyncio
async def test_the_count_of_the_machine_is_the_closes_own(scene, monkeypatch):
    s = scene()
    s.put()
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    close = await s.close_parked("ack")
    s.starts()
    await asyncio.wait_for(s.start(), 5)
    s.kept.steps.clear()
    s.go_on.set()
    await close
    assert s.kept.steps == ["count"]


# -- a close while a start is in flight ------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("record", [False, True])
async def test_a_close_while_a_start_is_in_flight(scene, record):
    """With a dead record still registered (a re-warm over it) the close takes
    what its process gathered and leaves what the start registered."""
    s = scene()
    if record:
        s.put()
    parked = asyncio.Event()
    s.starts(parked=parked)
    start = asyncio.create_task(s.start())
    await asyncio.wait_for(s.began.wait(), 5)
    await s.layer.close_session(SID)
    assert session_state.is_starting(SID)
    parked.set()
    await start
    assert s.kept.left(SID, "new") >= STARTS and s.world.holds(SID)
    assert bool(s.kept.left(SID, "new") & GATHERS) is not record


@pytest.mark.asyncio
async def test_the_queue_a_start_made_is_left_to_it(scene):
    s = scene()
    s.put()
    with session_closing.starting(SID):
        session_closing.queue_made(SID)
        await s.layer.close_session(SID)
    assert "queue" not in s.kept.steps


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_start_that_fails(scene, held, cancelled):
    """It drops what it registered, with its removal on disk before the
    failure is told, never awaited by a cancel. A start over a session the
    layer held leaves all of it. The seat and the slot are its caller's."""
    s = scene()
    if held:
        s.put()
    parked = asyncio.Event()
    s.starts(parked=parked, fails=True)
    start = asyncio.create_task(s.start())
    await asyncio.wait_for(s.began.wait(), 5)
    s.kept.steps.clear()
    if cancelled:
        start.cancel()
    else:
        parked.set()
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await start
    assert s.kept.gone(SID, "new", *STARTED, *GATHERED) is not held
    assert ("removal on disk" in s.kept.steps) is (not held and not cancelled)
    assert s.kept.left(SID, "new") >= {*HELD, *FILES}
    assert not session_state.is_starting(SID)


@pytest.mark.asyncio
async def test_a_start_that_fails_over_a_session_closed_meanwhile_gives_up_what_was_left_to_it(scene):
    s = scene()
    s.put()
    parked = asyncio.Event()
    s.starts(parked=parked, fails=True)
    start = asyncio.create_task(s.start())
    await asyncio.wait_for(s.began.wait(), 5)
    await s.layer.close_session(SID)
    assert s.kept.left(SID, "new") >= STARTS
    parked.set()
    with pytest.raises(RuntimeError):
        await start
    assert s.kept.gone(SID, "new", *STARTED, *HELD)


@pytest.mark.asyncio
@pytest.mark.parametrize("second_fails", [False, True])
async def test_of_two_starts_the_first_ones_failure_is_the_seconds_to_give_up(scene, second_fails):
    """What both registered is the second's, and its mark stays."""
    s = scene()
    first, second = asyncio.Event(), asyncio.Event()
    s.starts(parked=first, fails=True)
    a = asyncio.create_task(s.start())
    await asyncio.wait_for(s.began.wait(), 5)
    s.starts(parked=second, fails=second_fails)
    b = asyncio.create_task(s.start())
    await asyncio.wait_for(s.began.wait(), 5)
    first.set()
    with pytest.raises(RuntimeError):
        await a
    assert session_state.is_starting(SID) and SID in s.layer._spawning and not b.done()
    assert s.kept.left(SID, "new") >= STARTS
    second.set()
    await asyncio.gather(b, return_exceptions=True)
    assert s.world.holds(SID) is not second_fails and SID not in s.layer._spawning
    assert s.kept.gone(SID, "new", *STARTED, *HELD) is second_fails


@pytest.mark.asyncio
async def test_a_second_start_that_registered_nothing_gives_up_what_the_first_left(scene):
    s = scene()
    first, second = asyncio.Event(), asyncio.Event()
    s.starts(parked=first, fails=True)
    a = asyncio.create_task(s.start())
    await asyncio.wait_for(s.began.wait(), 5)
    entered = asyncio.Event()

    async def _refused(_layer, _sid, _config, _registered):
        entered.set()
        await second.wait()
        raise RuntimeError("no room")
    s.mp.setattr(remote_session_start.RemoteSessionStartMixin, "_start_session_impl", _refused)
    b = asyncio.create_task(s.start())
    await asyncio.wait_for(entered.wait(), 5)
    first.set()
    with pytest.raises(RuntimeError):
        await a
    assert s.kept.left(SID, "new") >= STARTS
    second.set()
    with pytest.raises(RuntimeError):
        await b
    assert s.kept.gone(SID, "new", *STARTED, *HELD)


@pytest.mark.asyncio
async def test_a_door_that_fails_its_start_beside_a_close_gives_up_the_whole(scene, monkeypatch):
    """The door's own start in flight spans the build, the admission and the
    layer's start."""
    s = scene()
    s.put()
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    close = await s.close_parked("ack")
    async with session_closing.opening(SID):
        s.kept.plant(SID, "new", "accounts", "open start", "slot")     # what a build and an admission write
        s.go_on.set()
        await close
        assert s.kept.left(SID, "new") == {"accounts", "open start", "slot"}
    assert s.kept.gone(SID, "new", "accounts", "open start", "slot")


@pytest.mark.asyncio
async def test_what_a_door_builds_while_a_close_runs_is_there_after_it(scene):
    """A send right after an idle close: the door waits for the close first."""
    s = scene()
    s.put()
    close = await s.close_parked("ack")

    async def _door():
        async with session_closing.opening(SID):
            s.kept.plant(SID, "new", "accounts", "open start", "slot")
            s.starts()
            await s.start()
    door = asyncio.create_task(_door())
    for _ in range(20):
        await asyncio.sleep(0)
    assert s.kept.left(SID, "new") == set()
    s.go_on.set()
    await asyncio.gather(close, door)
    assert s.kept.left(SID, "new") >= STARTS


@pytest.mark.asyncio
async def test_a_close_its_caller_cuts_forgets_what_is_kept_by_the_id(scene):
    """Cut while it waits for the machine's ack: nothing of the session is
    left under the id, so the machine's next report takes nothing back."""
    s = scene()
    s.put()
    close = await s.close_parked("ack")
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close
    assert s.kept.gone(SID, "old", *STARTED, *HELD)
    assert not session_state.may_take_back(SID) and not session_closing.close_runs(SID)


# -- a start that fails beside a record of the id -------------------------------------------------------

def _person(username: str):
    return SimpleNamespace(username=username, external_channel="", external_id="", placement=None)


def _registers(s: Scene, *, parked: asyncio.Event, fails: bool, who: str, minted: int) -> asyncio.Event:
    """A start body that registers as the layer's own does, for ``who``,
    puts its person's secrets in the broker, and whose record carries the
    life its registration made."""
    began = asyncio.Event()

    async def _impl(_layer, session_id, config, registered):
        session_state.register_session_state(session_id, "ask" if fails else "plan", None, token_minted_at=minted)
        session_state._session_security[session_id] = _person(who)
        remote_session_start.provision_secrets(session_id, {"mail": SimpleNamespace(env={"who": who}, token=None)})
        registered.append(session_closing.life_of(session_id))
        began.set()
        await parked.wait()
        if fails:
            raise RuntimeError("the machine refused it")
        info = s.world.put(session_id, doors.RUNS, incarnation=who)
        info.life = registered[-1]
    s.mp.setattr(remote_session_start.RemoteSessionStartMixin, "_start_session_impl", _impl)
    return began


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", ["the later", "the earlier"])
async def test_of_two_registrations_the_one_that_fails_leaves_the_others_record_whole(scene, fails):
    """Two starts of one id registered one after the other, and the one that
    did not fail inserted its record: that record keeps its person, its mode,
    its token's floor, its life, and with them its seat and its slot."""
    s = scene()
    go_first, go_second = asyncio.Event(), asyncio.Event()
    began = _registers(s, parked=go_first, fails=fails == "the earlier", who="first", minted=100)
    first = asyncio.create_task(s.start())
    await asyncio.wait_for(began.wait(), 5)
    began = _registers(s, parked=go_second, fails=fails == "the later", who="second", minted=200)
    second = asyncio.create_task(s.start())
    await asyncio.wait_for(began.wait(), 5)
    failing, going_on = (second, first) if fails == "the later" else (first, second)
    (go_first if going_on is first else go_second).set()
    await going_on
    (go_second if failing is second else go_first).set()
    with pytest.raises(RuntimeError):
        await failing
    who, floor = ("first", 100) if fails == "the later" else ("second", 200)
    record = s.layer._sessions[SID]
    assert session_state.get_session_security(SID).username == who
    assert session_state._session_modes[SID] == "plan" and session_state._session_token_floor[SID] == floor
    assert session_closing.owns(SID, record) and not session_closing.alone(SID)
    assert not session_closing.free_but_for_mine(SID)
    assert session_state.session_token_refusal({"sid": SID, "iat": floor}) == ""
    from core.credentials import mcp_broker
    assert mcp_broker.get(SID, "mail").env == {"who": who}
    mcp_broker.purge_session(SID)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_to_fail", ["the second", "the third"])
async def test_of_three_starts_the_two_that_fail_leave_the_first_whole(scene, first_to_fail):
    """The first inserted its record; the second and the third registered
    over it one after the other and failed, in either order: the record keeps
    the first's person, mode, floor and secrets. It owns the id again, so a
    give-back takes nothing of it: its Allows and its waiting card stay."""
    from core.credentials import mcp_broker
    from core.events import pump_prompts
    s = scene()
    go = asyncio.Event()
    go.set()
    _registers(s, parked=go, fails=False, who="first", minted=100)
    await s.start()
    session_state.remember_session_tool_allow(SID, "mcp__mail__send")
    card = {"request_id": "r-first", "event_type": "permission_request"}
    pump_prompts._pending_permissions[SID] = card
    tasks, gates = {}, {}
    for who, minted in (("second", 200), ("third", 300)):
        gates[who] = asyncio.Event()
        began = _registers(s, parked=gates[who], fails=True, who=who, minted=minted)
        tasks[who] = asyncio.create_task(s.start())
        await asyncio.wait_for(began.wait(), 5)
    order = ("second", "third") if first_to_fail == "the second" else ("third", "second")
    for who in order:
        gates[who].set()
        with pytest.raises(RuntimeError):
            await tasks[who]
    assert session_state.get_session_security(SID).username == "first"
    assert session_state._session_modes[SID] == "plan" and session_state._session_token_floor[SID] == 100
    assert mcp_broker.get(SID, "mail").env == {"who": "first"}
    assert session_closing.owns(SID, s.layer._sessions[SID])
    session_closing.give_back(SID)
    assert session_state.is_session_tool_allowed(SID, "mcp__mail__send")
    assert pump_prompts._pending_permissions.pop(SID, None) is card
    mcp_broker.purge_session(SID)


def _registers_then_provides(s: Scene, *, provide: asyncio.Event, parked: asyncio.Event, who: str,
                             minted: int) -> asyncio.Event:
    """``_registers`` with an await between the registration and the secrets,
    as the layer's own start awaits its spawn and its payload there; it fails."""
    began = asyncio.Event()

    async def _impl(_layer, session_id, config, registered):
        session_state.register_session_state(session_id, "ask", None, token_minted_at=minted)
        session_state._session_security[session_id] = _person(who)
        registered.append(session_closing.life_of(session_id))
        began.set()
        await provide.wait()
        remote_session_start.provision_secrets(session_id, {"mail": SimpleNamespace(env={"who": who}, token=None)})
        await parked.wait()
        raise RuntimeError("the machine refused it")
    s.mp.setattr(remote_session_start.RemoteSessionStartMixin, "_start_session_impl", _impl)
    return began


@pytest.mark.asyncio
async def test_a_third_start_that_provides_after_the_second_failed_puts_back_the_firsts_secrets(scene):
    """The second registered and put its secrets in, the third registered and
    awaited, the second failed and handed on what it replaced, then the third
    put its secrets in and failed: the first's secrets are back."""
    from core.credentials import mcp_broker
    s = scene()
    go = asyncio.Event()
    go.set()
    _registers(s, parked=go, fails=False, who="first", minted=100)
    await s.start()
    second_gate = asyncio.Event()
    began = _registers(s, parked=second_gate, fails=True, who="second", minted=200)
    second = asyncio.create_task(s.start())
    await asyncio.wait_for(began.wait(), 5)
    provide, third_gate = asyncio.Event(), asyncio.Event()
    began = _registers_then_provides(s, provide=provide, parked=third_gate, who="third", minted=300)
    third = asyncio.create_task(s.start())
    await asyncio.wait_for(began.wait(), 5)
    second_gate.set()
    with pytest.raises(RuntimeError):
        await second
    provide.set()
    third_gate.set()
    with pytest.raises(RuntimeError):
        await third
    assert mcp_broker.get(SID, "mail").env == {"who": "first"}
    assert session_state.get_session_security(SID).username == "first"
    mcp_broker.purge_session(SID)


@pytest.mark.asyncio
async def test_a_start_that_fails_over_a_held_session_gives_it_back_its_own(scene):
    """A start for another person over a session that was held when it began:
    the session runs for its own person again, with its mode, its floor and
    its secrets."""
    from core.credentials import mcp_broker
    s = scene()
    go = asyncio.Event()
    go.set()
    _registers(s, parked=go, fails=False, who="first", minted=100)
    await s.start()
    session_state.remember_session_tool_allow(SID, "mcp__mail__send")  # the first person's Allow
    parked = asyncio.Event()
    began = _registers(s, parked=parked, fails=True, who="second", minted=200)
    later = asyncio.create_task(s.start())
    await asyncio.wait_for(began.wait(), 5)
    assert session_state.get_session_security(SID).username == "second"
    assert not session_state.is_session_tool_allowed(SID, "mcp__mail__send")
    parked.set()
    with pytest.raises(RuntimeError):
        await later
    assert session_state.get_session_security(SID).username == "first"
    assert session_state._session_modes[SID] == "plan" and session_state._session_token_floor[SID] == 100
    assert session_state.is_session_tool_allowed(SID, "mcp__mail__send")
    assert mcp_broker.get(SID, "mail").env == {"who": "first"}
    assert session_closing.owns(SID, s.layer._sessions[SID])
    mcp_broker.purge_session(SID)


@pytest.mark.asyncio
async def test_a_failed_start_over_a_session_closed_meanwhile_leaves_nothing_of_it(scene):
    """The held session closed while the start ran: what the start put back
    of it goes with the rest at the start's end, its Allow and whom it was
    built for included, since no session of the id is left to read them."""
    from core.credentials import mcp_broker
    s = scene()
    go = asyncio.Event()
    go.set()
    _registers(s, parked=go, fails=False, who="first", minted=100)
    await s.start()
    session_state.remember_session_tool_allow(SID, "mcp__mail__send")
    session_state.note_built_for(SID, "first")
    parked = asyncio.Event()
    began = _registers(s, parked=parked, fails=True, who="second", minted=200)
    later = asyncio.create_task(s.start())
    await asyncio.wait_for(began.wait(), 5)
    await s.layer.close_session(SID)
    parked.set()
    with pytest.raises(RuntimeError):
        await later
    assert not session_closing.records(SID) and not session_closing.any_start(SID)
    assert not session_state.is_session_tool_allowed(SID, "mcp__mail__send")
    assert SID not in session_state._built_for and session_state.get_session_security(SID) is None
    mcp_broker.purge_session(SID)


@pytest.mark.asyncio
async def test_a_start_over_a_live_record_voids_the_old_token(scene):
    """The old process's token passes while that process runs, and from the
    insert that replaces its record on, the new start's alone."""
    from core.remote.remote_session_info import RemoteSessionInfo
    s = scene()
    session_state.register_session_state(SID, "plan", None, token_minted_at=100)
    old = s.world.put(SID, doors.RUNS, incarnation="old")
    session_state.register_session_state(SID, "plan", None, token_minted_at=200)
    assert session_state._session_token_floor[SID] == 100        # the old process still runs
    new = RemoteSessionInfo(session_id=SID, machine_id=old.machine_id, agent_name=old.agent_name,
                            execution_path=old.execution_path, event_queue=asyncio.Queue(), incarnation="new")
    await s.layer._insert_session(new, token_minted_at=200)
    assert session_state._session_token_floor[SID] == 200        # a token minted at 100 is refused now


def test_a_failed_start_leaves_the_records_queue():
    """The record of the id on that machine reads its own queue again, which
    the failed start's replaced; with no record the queue goes."""
    from core.remote.remote_execution import RemoteExecutionLayer
    from core.remote.remote_session_info import RemoteSessionInfo
    from core.remote.satellite_connection import (
        SatelliteConnection,
        SatelliteConnectionManager,
    )

    async def run():
        cm = SatelliteConnectionManager()
        cm._connections["m1"] = SatelliteConnection(machine_id="m1", ws=None, satellite_version="0.5.201")
        layer = RemoteExecutionLayer(cm)
        own = cm.create_session_queue("m1", SID, "codex-cli")
        layer._sessions[SID] = RemoteSessionInfo(session_id=SID, machine_id="m1", agent_name="pa",
                                                 execution_path="codex-cli", event_queue=own)
        failed = cm.create_session_queue("m1", SID, "claude-code-cli")         # the failed start's
        layer._undo_start("m1", SID, None, failed)
        assert cm._connections["m1"].session_queues[SID] is own
        assert cm._connections["m1"].session_execution_paths[SID] == "codex-cli"
        del layer._sessions[SID]
        failed = cm.create_session_queue("m1", SID, "claude-code-cli")
        layer._undo_start("m1", SID, None, failed)
        assert SID not in cm._connections["m1"].session_queues
    asyncio.run(run())


def test_a_failed_start_beside_another_in_flight_gives_the_record_its_queue():
    """Another start of the id is in flight and has made no queue yet (it may
    fail before it does, or start a terminal, which makes none): the record
    reads its own queue again. A queue a later start made stays that start's."""
    from core.remote.remote_execution import RemoteExecutionLayer
    from core.remote.remote_session_info import RemoteSessionInfo
    from core.remote.satellite_connection import (
        SatelliteConnection,
        SatelliteConnectionManager,
    )

    async def run():
        cm = SatelliteConnectionManager()
        cm._connections["m1"] = SatelliteConnection(machine_id="m1", ws=None, satellite_version="0.5.201")
        layer = RemoteExecutionLayer(cm)
        own = cm.create_session_queue("m1", SID, "claude-code-cli")
        layer._sessions[SID] = RemoteSessionInfo(session_id=SID, machine_id="m1", agent_name="pa",
                                                 execution_path="claude-code-cli", event_queue=own)
        with session_closing.starting(SID), session_closing.starting(SID):
            failed = cm.create_session_queue("m1", SID, "claude-code-cli")
            layer._undo_start("m1", SID, None, failed)
            assert cm._connections["m1"].session_queues[SID] is own
            failed = cm.create_session_queue("m1", SID, "claude-code-cli")
            later = cm.create_session_queue("m1", SID, "claude-code-cli")
            assert failed is not later
            layer._undo_start("m1", SID, None, failed)
            assert cm._connections["m1"].session_queues[SID] is later
    asyncio.run(run())


# -- what a token of the id is worth while it starts ---------------------------------------------------

@pytest.mark.asyncio
async def test_a_token_minted_before_the_start_is_refused_from_the_registration_on(scene):
    s = scene()
    parked, began = asyncio.Event(), asyncio.Event()

    async def _impl(_layer, session_id, config, registered):
        session_state.register_session_state(session_id, "ask", None, token_minted_at=200)
        registered.append(session_closing.life_of(session_id))
        began.set()
        await parked.wait()
        s.world.put(session_id, doors.RUNS)
    s.mp.setattr(remote_session_start.RemoteSessionStartMixin, "_start_session_impl", _impl)
    start = asyncio.create_task(s.start())
    await asyncio.wait_for(began.wait(), 5)
    asked = [session_state.session_token_refusal({"sid": SID, "iat": iat}) for iat in (100, 199, 200, 300)]
    assert asked == ["stale", "stale", "", ""]
    parked.set()
    await start
    asked = [session_state.session_token_refusal({"sid": SID, "iat": iat}) for iat in (100, 199, 200, 300)]
    assert asked == ["stale", "stale", "", ""]


def test_a_door_makes_no_token_pass(scene):
    async def _ask():
        async with session_closing.opening(SID):
            return session_state.session_token_refusal({"sid": SID, "iat": 1})
    assert asyncio.run(_ask()) == "not live"


# -- two records of one id --------------------------------------------------------------------------------

class _OtherTerminal:
    def __init__(self, life):
        self.life, self.closed = life, ""

    async def close(self, *, reason="closed"):
        from core.session import interactive_session
        self.closed = reason
        interactive_session._sessions.pop(SID, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("headless_came_last", [True, False])
async def test_a_headless_session_beside_a_terminal_of_its_id(scene, monkeypatch, headless_came_last):
    """What is kept is the one's whose start came last: its close clears it
    and ends the other, which would run by a state that was never its own.
    The other's close leaves it."""
    from core.session import interactive_session
    s = scene()
    info = s.put()
    lives = [session_closing.new_life(SID), session_closing.new_life(SID)]
    if headless_came_last:
        lives.reverse()
    info.life, terminal = lives[0], _OtherTerminal(lives[1])
    monkeypatch.setitem(interactive_session._sessions, SID, terminal)
    await s.layer.close_session(SID)
    if headless_came_last:
        assert s.kept.gone(SID, "old", *STARTS, *GATHERS) and terminal.closed == "superseded"
    else:
        assert s.kept.left(SID, "old") >= STARTS | GATHERS and terminal.closed == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("elsewhere", [True, False])
async def test_a_record_replaced_by_a_later_insert(scene, elsewhere):
    """On another machine nothing names its process any more, so it is ended
    there by its name. On the same one the program ends it itself."""
    s = scene()
    old = s.world.put(SID, doors.RUNS, machine="machine-b2" if elsewhere else doors.MACHINE, incarnation="one")
    s.links.linked.add("machine-b2")
    from core.remote.remote_session_info import RemoteSessionInfo
    new = RemoteSessionInfo(session_id=SID, machine_id=doors.MACHINE, agent_name=doors.AGENT,
                            execution_path="claude-code-cli", event_queue=asyncio.Queue(), incarnation="two")
    await s.layer._insert_session(new)
    for _ in range(5):
        await asyncio.sleep(0)
    assert s.layer._sessions[SID] is new and old is not new
    assert s.links.frames == ([("machine-b2", {"type": "close_session", "session_id": SID, "incarnation": "one"})]
                              if elsewhere else [])


@pytest.mark.asyncio
async def test_a_start_that_fails_after_its_ack_ends_the_process_and_its_queue(scene):
    s = scene()
    with session_closing.starting(SID):
        own = s.links.create_session_queue(doors.MACHINE, SID, "claude-code-cli")
        s.layer._undo_start(doors.MACHINE, SID, {"incarnation": "acked"}, own)
    for _ in range(5):
        await asyncio.sleep(0)
    assert _close_frames(s) == [{"type": "close_session", "session_id": SID, "incarnation": "acked"}]
    assert s.kept.steps.count("queue") == 1


@pytest.mark.asyncio
async def test_a_queue_a_later_start_made_is_left(scene):
    s = scene()
    with session_closing.starting(SID), session_closing.starting(SID):
        own = s.links.create_session_queue(doors.MACHINE, SID, "claude-code-cli")
        s.links.create_session_queue(doors.MACHINE, SID, "claude-code-cli")
        s.layer._undo_start(doors.MACHINE, SID, None, own)
    assert "queue" not in s.kept.steps and _close_frames(s) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_the_home_of_a_cancelled_start(scene, monkeypatch, tmp_path, retry):
    """Its removal runs behind the cancel and asks on its own thread: a retry
    of the id made the same folder."""
    from core.sandbox import session_config_dir, session_home
    s = scene()
    home = tmp_path / "own" / SID
    dropped = []
    monkeypatch.setattr(session_config_dir, "_own_home", lambda sid, h: True)
    monkeypatch.setattr(session_home, "drop", lambda store, sid, links: dropped.append(sid) or True)
    assert s.kept.steps == []
    if retry:
        with session_closing.starting(SID):
            session_config_dir.drop_unstarted_home(SID, str(home))
    else:
        session_config_dir.drop_unstarted_home(SID, str(home))
    assert dropped == ([] if retry else [SID])


@pytest.mark.parametrize("subscribed", [True, False])
@pytest.mark.parametrize("delivered", [True, False])
def test_what_an_earlier_session_was_bound_to(monkeypatch, subscribed, delivered):
    """A start that binds no account lets the one left under the id go, its
    home first. One that delivers no sign-in file lets the file's renewal go."""
    from core.sandbox import session_config_dir
    from services.engines import pool_bindings, subscription_pool, token_fanout
    did = []
    monkeypatch.setattr(subscription_pool, "session_bound", lambda sid: True)
    monkeypatch.setattr(pool_bindings, "bound_folder", lambda sid: "/store/own/x")
    monkeypatch.setattr(session_config_dir, "drop_left_home", lambda sid, home: did.append(("home", home)))
    monkeypatch.setattr(subscription_pool, "release_subscription", lambda sid: did.append(("seat", sid)))
    monkeypatch.setattr(token_fanout, "unregister_session_target", lambda sid: did.append(("target", sid)))
    remote_session_start.RemoteSessionStartMixin._release_left_binding(
        SID, AgentConfig(agent_name="a", subscription_id="sub" if subscribed else ""), delivered)
    if subscribed:
        assert did == ([] if delivered else [("target", SID)])
    else:
        assert did == [("home", "/store/own/x"), ("seat", SID)]


@pytest.mark.parametrize(("bound", "left"), [("/store/own/x", []), ("", []), ("/other/own/x", ["/other/own/x"])])
def test_the_home_the_start_itself_runs_from_is_no_home_left(monkeypatch, bound, left):
    from core.sandbox import session_config_dir
    from services.engines import pool_bindings, subscription_pool
    homes, seats = [], []
    monkeypatch.setattr(subscription_pool, "session_bound", lambda sid: True)
    monkeypatch.setattr(pool_bindings, "bound_folder", lambda sid: bound)
    monkeypatch.setattr(session_config_dir, "drop_left_home", lambda sid, home: homes.append(home))
    monkeypatch.setattr(subscription_pool, "release_subscription", seats.append)
    remote_session_start.RemoteSessionStartMixin._release_left_binding(
        SID, AgentConfig(agent_name="a", session_home="/store/own/x"), True)
    assert homes == left and seats == [SID]


def test_a_home_left_under_an_id_goes_whole_and_no_other_does(tmp_path, monkeypatch):
    """With the sign-in in it. Another session's, one in no agent's folder and
    the store itself stay."""
    import config
    from core.sandbox import session_home
    from core.sandbox.session_config_dir import drop_left_home
    sid, other = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", "11111111-2222-3333-4444-555555555555"
    agents, elsewhere = tmp_path / "agents", tmp_path / "elsewhere" / ".claude"
    store = agents / "an-agent" / "workspace" / ".claude"
    store.mkdir(parents=True)
    elsewhere.mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    home, sibling, outside = (session_home.prepare(where, name, ())
                              for where, name in ((store, sid), (store, other), (elsewhere, sid)))
    (home / ".credentials.json").write_text("the earlier account's")
    for kept in (sibling, outside, store):
        assert drop_left_home(sid, str(kept)) is False and kept.is_dir()
    assert drop_left_home(sid, "") is False
    assert drop_left_home(sid, str(home)) is True and not home.exists() and sibling.is_dir()


@pytest.mark.asyncio
async def test_a_start_with_no_credentials_clears_what_was_pushed_for_the_id(monkeypatch):
    from core.credentials import mcp_gateway
    from core.remote import mcp_gateway_push
    did = []
    for name in ("credentials_of", "cli_credentials_of", "token_credentials_of", "exit_credentials_of",
                 "env_names_of", "accounts_of"):
        monkeypatch.setattr(mcp_gateway, name, lambda sid: {})
    monkeypatch.setattr(mcp_gateway, "remove_descriptor", lambda sid: did.append(("descriptor", sid)))
    monkeypatch.setattr(mcp_gateway_push, "on_purge", lambda sid: did.append(("pushed", sid)))
    await remote_session_start.RemoteSessionStartMixin._provision_gateway(
        SID, AgentConfig(agent_name="a"), {}, "machine")
    assert did == [("descriptor", SID), ("pushed", SID)]


# -- a session taken back from its machine ------------------------------------------------------------------

def _adopts(s: Scene) -> None:
    async def _gateway(_sid, _mid):
        return None
    s.mp.setattr(s.layer, "_reprovision_gateway", _gateway)
    s.mp.setattr(s.layer, "_restore_adopted_credentials", lambda *a, **k: None)


async def _adopt_idle(s: Scene, named: str = "reported") -> bool:
    return await s.layer.adopt_idle_session(
        machine_id=doors.MACHINE, session_id=SID, agent_name=doors.AGENT, execution_path="claude-code-cli",
        incarnation=named)


async def _adopt_turn(s: Scene, named: str = "reported") -> bool:
    """A turn taken back, up to the wait for its replay. False when it was declined."""
    asked = asyncio.Event()

    async def _send(_mid, frame):
        if frame["type"] == "resume_session_stream":
            asked.set()
    s.links.send_fire_and_forget = _send

    async def _read():
        async for _event in s.layer.adopt_session(
                machine_id=doors.MACHINE, session_id=SID, agent_name=doors.AGENT,
                execution_path="claude-code-cli", command_id="c", incarnation=named):
            pass
    task = asyncio.create_task(_read())
    waited = asyncio.create_task(asked.wait())
    await asyncio.wait({task, waited}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
    for t in (task, waited):
        t.cancel()
    await asyncio.gather(task, waited, return_exceptions=True)
    return asked.is_set()


ADOPTS = pytest.mark.parametrize("adopt", [_adopt_idle, _adopt_turn])
NAMED = [{"type": "close_session", "session_id": SID, "incarnation": "reported"}]
BY_ID = [{"type": "close_session", "session_id": SID}]


@pytest.mark.asyncio
@ADOPTS
async def test_an_adoption_holds_what_its_machine_reported(scene, adopt):
    """Its record owns what is kept by the id, and its close names the object
    of the report."""
    s = scene()
    _adopts(s)
    s.kept.plant(SID, "old")
    assert await adopt(s) is True
    record = s.layer._sessions[SID]
    assert record.incarnation == "reported" and session_closing.owns(SID, record)
    assert record.life is session_closing.life_of(SID)
    await s.layer.close_session(SID)
    assert _close_frames(s) == NAMED


@pytest.mark.asyncio
@ADOPTS
@pytest.mark.parametrize("named", ["reported", ""])
async def test_an_adoption_past_the_bound_of_a_close_is_declined(scene, monkeypatch, adopt, named):
    """The object the report named ends. One it did not name is the close's
    own to end."""
    s = scene()
    s.put().incarnation = "closed"
    _adopts(s)
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    close = await s.close_parked("engine")
    assert await adopt(s, named) is False
    assert _close_frames(s) == (NAMED if named else [])
    s.go_on.set()
    await close
    assert not s.world.holds(SID) and s.kept.gone(SID, "old", *STARTS, *GATHERS)


@pytest.mark.asyncio
@ADOPTS
@pytest.mark.parametrize("named", ["reported", ""])
async def test_an_adoption_after_its_close_is_declined(scene, adopt, named):
    """The close forgot the context: the adoption that waited for it takes
    nothing back, and what still runs on the machine ends."""
    s = scene()
    s.put().incarnation = "closed"
    _adopts(s)
    close = await s.close_parked("engine")
    taken = asyncio.create_task(adopt(s, named))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not taken.done()
    s.go_on.set()
    await close
    assert await taken is False and not s.world.holds(SID)
    assert _close_frames(s)[1:] == (NAMED if named else BY_ID)
    assert s.kept.gone(SID, "old", *STARTS, *GATHERS)


@pytest.mark.asyncio
@ADOPTS
async def test_an_adoption_beside_a_start_is_declined(scene, adopt):
    """The start replaces the process on the machine by itself: no frame is
    sent beside it, and what it registered stays."""
    s = scene()
    _adopts(s)
    parked = asyncio.Event()
    s.starts(parked=parked)
    start = asyncio.create_task(s.start())
    await asyncio.wait_for(s.began.wait(), 5)
    assert await adopt(s) is False and session_state.is_starting(SID)
    parked.set()
    await start
    assert s.layer._sessions[SID].incarnation == "new" and _close_frames(s) == []
    assert s.kept.left(SID, "new") >= STARTS


@pytest.mark.asyncio
@ADOPTS
async def test_an_adoption_beside_a_door_that_builds_is_declined(scene, adopt):
    """The door's build writes by the id ahead of its layer's start."""
    s = scene()
    _adopts(s)
    async with session_closing.opening(SID):
        s.kept.plant(SID, "new")
        assert await adopt(s) is False
    assert not s.world.holds(SID) and _close_frames(s) == []
    assert s.kept.left(SID, "new") >= {"seat", "home"}


@pytest.mark.asyncio
@ADOPTS
async def test_an_adoption_replaces_no_record(scene, adopt):
    """And the mark of the report goes, as at every decline."""
    s = scene()
    _adopts(s)
    record = s.put("new")
    session_state.mark_starting(SID, 60)
    assert await adopt(s) is False
    assert s.layer._sessions[SID] is record and not session_state.is_starting(SID)
    assert _close_frames(s) == []
    # One another machine holds: what this one reported ends here.
    record.machine_id = "another"
    assert await adopt(s) is False
    assert _close_frames(s) == NAMED


@pytest.mark.asyncio
@ADOPTS
@pytest.mark.parametrize("named", ["reported", ""])
async def test_an_adoption_beside_a_terminal_is_declined(scene, monkeypatch, adopt, named):
    s = scene()
    _adopts(s)
    s.kept.plant(SID, "old")
    from core.session import interactive_session
    monkeypatch.setitem(interactive_session._sessions, SID, doors.Terminal("c", SID))
    assert await adopt(s, named) is False
    assert not s.world.holds(SID) and _close_frames(s) == (NAMED if named else [])


@pytest.mark.asyncio
@ADOPTS
@pytest.mark.parametrize("closes", [True, False])
async def test_an_adopted_session_that_closes_while_its_seat_is_bound_again(scene, monkeypatch, adopt, closes):
    """The seat comes back in a hop after the insert. One that closed inside
    it keeps none."""
    s = scene()
    _adopts(s)
    s.kept.plant(SID, "old")
    loop = asyncio.get_running_loop()

    def _bind(*_a, **_k):
        if closes:
            asyncio.run_coroutine_threadsafe(s.layer.close_session(SID), loop).result(5)
        s.kept.plant(SID, "bound", "seat")
    s.mp.setattr(s.layer, "_restore_adopted_credentials", _bind)
    assert await adopt(s) is not closes
    assert s.world.holds(SID) is not closes
    assert s.kept.whose(SID, "seat") == ("" if closes else "bound")


# -- the reaper of a machine's sessions, and the evictor ---------------------------------------------------------

@pytest.mark.asyncio
async def test_an_eviction_past_the_bound_leaves_the_next_start_its_slot(scene, monkeypatch):
    """The evictor takes the slot before it closes. The next start's is not
    the close's to give."""
    from core.session import session_manager
    s = scene()
    s.put()
    monkeypatch.setattr(session_manager, "_remote_layer", s.layer)
    monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
    monkeypatch.setattr(concurrency, "_cond", asyncio.Condition())
    for name in ("_session_est", "_session_box", "_session_added_at", "_session_owner", "_session_host"):
        monkeypatch.setattr(concurrency, name, {})
    monkeypatch.setattr(concurrency, "_sessions", {SID: "chat"})
    monkeypatch.setattr(concurrency, "_reserved_mb", 0)
    s.park_at = "ack"
    evict = asyncio.create_task(concurrency._evict_one(SID, "remote"))
    await asyncio.wait_for(s.reached.wait(), 5)
    assert SID not in concurrency._sessions       # freed before the close
    s.starts()
    await asyncio.wait_for(s.start(), 5)
    s.go_on.set()
    assert await evict is True
    assert s.kept.left(SID, "new") >= set(HELD) and s.world.holds(SID)
