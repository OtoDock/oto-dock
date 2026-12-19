"""Every door that builds for an id that lived before has it in flight first.

The build notes the accounts it took and the open start, the admission takes
the slot, all by the id and before the layer's start. So each door waits for a
close of the id that still runs, and from then on a close leaves what is there
(``session_closing.opening``).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from types import SimpleNamespace

import pytest

from core.session import resume_probe, session_closing
from tests import _session_doors as doors
from tests.fixtures.wake_defaults import WAKE

SID = "11111111-2222-3333-4444-666666666666"


@pytest.fixture(autouse=True)
def _none_in_flight():
    session_closing.reset()
    yield
    session_closing.reset()


async def warm_up(mp, world, row, at):
    from ws import dashboard_warmup_spawn as spawn
    mp.setattr(spawn, "build_agent_config", at)
    mp.setattr(spawn, "acting_role_of", lambda *a, **k: "manager")
    await doors.socket(world, chat_id=row["id"], session_id=SID)._create_or_resume_session(
        SID, doors.AGENT, "ask", resume=True, chat_id=row["id"])


async def headless(mp, world, row, at):
    from core.execution_layer import ResumeVerdict
    from ws import headless_resume as hr

    async def _settle(*_a, **_kw):
        return ResumeVerdict.RESUMABLE
    mp.setattr(resume_probe, "settle_resume", _settle)
    mp.setattr(hr, "build_agent_config", at)
    await hr.resume_dead_session_headless(row["id"], SID, world.layer, user_sub=doors.OWNER)


async def wake(mp, world, row, at):
    from core import concurrency
    from core.execution_layer import ResumeVerdict
    from core.session import session_manager
    from services.remote import remote_status
    from services.scheduler import delivery

    async def _settle(*_a, **_kw):
        return ResumeVerdict.RESUMABLE
    mp.setattr(resume_probe, "settle_resume", _settle)
    mp.setattr(session_manager, "get_execution_layer", lambda *a, **k: world.layer)
    mp.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
    mp.setattr(remote_status, "compute_row_for", lambda *a, **k: None)
    mp.setattr(concurrency, "reserve_background", at)
    await delivery._deliver_via_oneshot(
        SID, doors.AGENT, "wake", user_sub=None, role="manager", chat_id=row["id"], **WAKE)


async def local_command(mp, world, row, at, *, wait: bool = False, role: str = "manager", owner=None):
    from core.config import config_builder
    from core.session import otodock_session, visibility
    from storage import database as task_store
    task_store.update_chat(row["id"], execution_target=doors.MACHINE)

    async def _owner(_machine):
        return {"pairing_scope": "admin"}, doors.OWNER, {"username": "admin"}

    async def _role(*_a):
        return role
    mp.setattr(otodock_session, "_owner_for_machine", owner or _owner)
    mp.setattr(otodock_session, "_owner_role_for_agent", _role)
    mp.setattr(otodock_session, "_model_for_path", lambda agent, path, model: model)
    mp.setattr(otodock_session, "_allows_otodock_tui", lambda path: True)
    mp.setattr(visibility, "chat_history_owner", lambda agent, sub: row["user_sub"])
    mp.setattr(config_builder, "build_agent_config", at)
    return await otodock_session.open_local_session(
        doors.MACHINE, {"resume_chat_id": row["id"], **({"wait": True} if wait else {})})


async def round_of_a_run(mp, world, row, at):
    from services.scheduler import task_run
    run = task_run.TaskRun.__new__(task_run.TaskRun)
    run.session_id, run.chat_id, run.lane_claim = SID, row["id"], None
    run._build_config = at
    await run._spawn_and_drive()


DOORS = {f.__name__: f for f in (warm_up, headless, wake, local_command, round_of_a_run)}


@pytest.mark.parametrize("door", DOORS)
def test_a_door_waits_for_the_close_and_is_in_flight_when_it_builds(monkeypatch, door):
    world = doors.install(monkeypatch)
    row = doors.chat_row(session_id=SID)
    built: list[bool] = []

    async def scenario():
        release, held, waits = asyncio.Event(), asyncio.Event(), asyncio.Event()
        real = session_closing.wait_closed

        async def _wait(sid):
            waits.set()
            return await real(sid)
        monkeypatch.setattr(session_closing, "wait_closed", _wait)

        async def _close():
            with session_closing.closing(SID):
                held.set()
                await release.wait()

        async def _at(*_a, **_kw):
            built.append(session_closing.free(SID))
            raise doors.Reached
        close = asyncio.create_task(_close())
        await held.wait()

        async def _door():
            with contextlib.suppress(doors.Reached):
                await DOORS[door](monkeypatch, world, row, _at)
        task = asyncio.create_task(_door())
        await asyncio.wait_for(waits.wait(), 5)
        assert built == [] and not task.done()
        release.set()
        await asyncio.gather(close, task)
    asyncio.run(scenario())
    assert built == [False]
    assert session_closing.free(SID)          # and over when the door is


def test_the_undo_of_a_failed_start_leaves_another_starts_seat_and_slot(monkeypatch):
    """A door's own start in flight does not stop its own undo. Another's
    does, and so does a record of the id."""
    from core import concurrency
    from core.config import config_builder
    from services.engines import subscription_pool
    did: list[str] = []
    monkeypatch.setattr(concurrency, "release_chat_slot", lambda sid: did.append("slot"))
    monkeypatch.setattr(subscription_pool, "session_bound", lambda sid: True)
    monkeypatch.setattr(subscription_pool, "release_subscription", lambda sid: did.append("bound seat"))
    monkeypatch.setattr(subscription_pool, "release_unbound_seat", lambda *a, **k: did.append("built seat"))
    cfg = SimpleNamespace(subscription_id="sub-1", execution_target="local", sandbox_host_claude_dir="",
                          session_home="")

    def undo() -> list[str]:
        did.clear()
        session_closing.release_slot_unstarted(SID)
        config_builder.release_config_seat(SID, cfg)
        return list(did)

    async def scenario():
        assert undo() == ["slot", "bound seat", "built seat"]
        async with session_closing.opening(SID):
            assert undo() == ["slot", "bound seat", "built seat"]
            with session_closing.starting(SID):
                assert undo() == ["built seat"]
        world = doors.install(monkeypatch)
        monkeypatch.setattr(concurrency, "release_chat_slot", lambda sid: did.append("slot"))
        world.put(SID, doors.RUNS)
        assert undo() == ["built seat"]
    asyncio.run(scenario())


@pytest.mark.parametrize(("held", "given_back"), [(False, ["seat", "slot"]), (True, [])])
def test_a_wake_whose_terminal_is_not_there_gives_back_what_its_start_took(monkeypatch, held, given_back):
    """Unless something holds the id by then: a terminal another door started."""
    from core import concurrency
    from core.execution_layer import AgentConfig
    from core.session import interactive_session
    from services.engines import subscription_pool
    from services.scheduler import wake_session
    world = doors.install(monkeypatch)
    row = doors.chat_row(session_id=SID)
    back: list[str] = []

    class _Layer:
        async def start_session(self, sid, cfg):
            back.clear()
            if held:
                world.put(SID, doors.RUNS)
    monkeypatch.setattr(subscription_pool, "release_subscription", lambda sid: back.append("seat"))
    for mod, name in ((concurrency, "release_chat_slot"), (concurrency, "release_unless_live")):
        monkeypatch.setattr(mod, name, lambda sid, **_kw: back.append("slot"))
    monkeypatch.setattr(interactive_session, "get", lambda sid: None)
    cfg = AgentConfig(agent_name=doors.AGENT, user_sub="", system_prompt="", mcp_config_path="",
                      permission_mode="auto", client_type="", resume=True)
    assert asyncio.run(wake_session._rewarm_interactive_and_wake(
        _Layer(), SID, doors.AGENT, "WAKE", chat_id=row["id"], base_cfg=cfg,
        chat_row={"execution_mode": "interactive"})) is None
    assert sorted(set(back)) == given_back


def test_a_wakes_terminal_declined_for_a_record_of_the_id_is_delivered_there(monkeypatch):
    """Its start undid itself: the seat its build took goes back, and the
    caller delivers the wake to the record that holds the id."""
    from core.execution_layer import AgentConfig
    from core.session import dead_session, interactive_session
    from services.scheduler import wake_session
    row = doors.chat_row(session_id=SID)
    seats: list[str] = []

    class _Layer:
        async def start_session(self, sid, cfg):
            raise dead_session.SessionHeld(sid)
    from core.config import config_builder
    monkeypatch.setattr(config_builder, "release_config_seat", lambda sid, _cfg: seats.append(sid))
    monkeypatch.setattr(interactive_session, "get", lambda sid: None)
    cfg = AgentConfig(agent_name=doors.AGENT, user_sub="", system_prompt="", mcp_config_path="",
                      permission_mode="auto", client_type="", resume=True)
    with pytest.raises(dead_session.SessionCameBack):
        asyncio.run(wake_session._rewarm_interactive_and_wake(
            _Layer(), SID, doors.AGENT, "WAKE", chat_id=row["id"], base_cfg=cfg,
            chat_row={"execution_mode": "interactive"}))
    assert seats == [SID]


def test_a_lanes_round_behind_a_persons_terminal_ends_with_its_sentence(monkeypatch):
    """A person opened a terminal of the lane on their laptop while the round
    started: the round ends with a sentence its delegator reads, and its end
    closes nothing of the terminal."""
    from core.session import dead_session, interactive_session
    from services.scheduler import task_run
    from storage import remote_store
    remote_store.create_remote_machine("m-ana-laptop", "Ana's laptop", doors.OWNER, pairing_scope="user")
    terminal = doors.Terminal("c-lane", SID, target="m-ana-laptop")

    class _Layer:
        async def start_session(self, sid, cfg):
            interactive_session._sessions[sid] = terminal
            raise dead_session.SessionHeld(sid)
    run = task_run.TaskRun.__new__(task_run.TaskRun)
    run.session_id, run.chat_id, run.layer = SID, "c-lane", _Layer()
    run.agent_cfg = SimpleNamespace(resume=False)
    run.reused_warm = run.first_prompt_in_argv = run.not_started = run.session_started = False
    run.prompt_row_id = None
    try:
        with pytest.raises(RuntimeError) as told:
            asyncio.run(run._start_session())
    finally:
        interactive_session._sessions.pop(SID, None)
    assert str(told.value) == ("A person has this chat open in a terminal, so the agent could not continue it. "
                               "Send the follow-up again once that terminal is closed.")
    assert run.not_started and not run.session_started and terminal.closed == ""
    run.borrowed, run.start_asked = None, True
    assert not run.owns_the_ids_terminal()


def _typists_lane(monkeypatch):
    """An agent's lane with a typist's terminal live under its id, and a round
    of it at its first step."""
    from core.config import spender
    from core.session import interactive_session
    from services.remote import chat_move
    from services.scheduler import lanes, task_run
    row = doors.chat_row(session_id=SID)
    terminal = doors.Terminal(row["id"], SID, user_sub="user-typist")
    interactive_session._sessions[SID] = terminal
    monkeypatch.setattr(spender, "names_the_round", lambda chat_id, sid: False)
    monkeypatch.setattr(chat_move, "moving_sentence", lambda cid: "")

    async def _settled(*_a):
        return False
    monkeypatch.setattr(lanes, "_settle_prior_lane", _settled)
    run = task_run.TaskRun.__new__(task_run.TaskRun)
    run.session_id, run.chat_id, run.run_id, run.reopened, run.round_opened = SID, row["id"], "r-1", None, False
    run.task = SimpleNamespace(target_chat_id=row["id"], continue_session=SID, created_by="user-typist",
                               role_cap="", judge=False, task_type="delegate")
    run.not_started = run.start_asked = run.session_started = False
    run.borrowed = run.terminal_hold = run.layer = run.agent_cfg = None
    return run, terminal


def test_a_round_meets_a_typists_terminal_and_starts_nothing(monkeypatch):
    """A typist's terminal is live before the round: the round ends at its
    first step with its sentence, holds nothing, and the terminal stays."""
    from core.session import interactive_session
    from services.scheduler import interactive
    run, terminal = _typists_lane(monkeypatch)
    try:
        with pytest.raises(RuntimeError) as told:
            asyncio.run(run._settle_lane())
    finally:
        interactive_session._sessions.pop(SID, None)
    assert str(told.value) == interactive.TERMINAL_HOLDS_LANE
    assert run.not_started and run.borrowed is None and run.terminal_hold is None and terminal.closed == ""
    assert not run.owns_the_ids_terminal()


@pytest.mark.parametrize(("whose", "steered"), [
    ("a person's", False), ("the round's own", True),
    ("the delegator's own, built above the role the round keeps", False),
])
def test_a_follow_up_goes_into_a_terminal_the_running_round_may_drive_alone(monkeypatch, whose, steered):
    """No pump on the agent's chat and a round of the same delegating chat and
    creator running: the follow-up goes into the chat's live terminal only when
    the one answer lets that round drive it. A person's terminal takes none of
    it, and the follow-up queues a round of its own. Nor does the delegator's
    own terminal on their computer, where the round runs as them, when it was
    built at a role above the one the round keeps."""
    from auth.path_policy import SecurityContext
    from core.config import spender
    from core.session import interactive_session, session_state
    from services.scheduler import lane_steer, lanes
    from storage import database as task_store
    row = doors.chat_row(session_id=SID)
    terminal = doors.Terminal(row["id"], SID, user_sub="user-delegator")
    interactive_session._sessions[SID] = terminal
    above = whose.startswith("the delegator's")
    monkeypatch.setattr(spender, "names_the_round", lambda chat_id, sid: steered or above)
    monkeypatch.setitem(session_state._session_security, SID, SecurityContext(
        role="editor", username="delegator", agent=doors.AGENT, is_admin_agent=False))
    task_store.create_dynamic_task("dyn-steer", doors.AGENT, "lane", "work", "cli", "delegate", None, None,
                                   None, 3600, "user-delegator", on_complete_chat_id="c-parent")
    monkeypatch.setattr(lane_steer, "running_delegate_run",
                        lambda cid: {"id": "r-1", "task_id": "dyn-steer", "role_cap": "contributor" if above else ""})
    monkeypatch.setattr(lanes, "prompt_row_meta", lambda *a: {})
    try:
        said = asyncio.run(lane_steer.try_steer_continue(
            task_store.get_chat(row["id"]), "and this too", parent_chat_id="c-parent",
            source_agent=doors.AGENT, created_by="user-delegator"))
    finally:
        interactive_session._sessions.pop(SID, None)
    assert bool(said and said.get("steered")) is steered, whose
    assert ("prompt" in terminal.got) is steered


@pytest.mark.parametrize("end", ["cancelled", "failed"])
@pytest.mark.parametrize("when", ["refused at its first step", "ended before its start"])
def test_a_rounds_end_closes_no_persons_terminal(monkeypatch, end, when):
    """A round stopped, cut or failed before it asked for its own session
    closes nothing under the id: a terminal there is a person's."""
    from core.session import interactive_session
    from services.scheduler import interactive, run_end
    run, terminal = _typists_lane(monkeypatch)
    closed: list[str] = []

    async def _close(sid):
        closed.append(sid)

    async def _ended(*_a, **_kw):
        return None
    monkeypatch.setattr(interactive, "_close_interactive_task_session", _close)
    monkeypatch.setattr(run_end, "end", _ended)
    run.not_started = when.startswith("refused")
    run.row_ended = run.user_stop = run.result_delivered = run.reused_warm = run.seat_released = False
    layer_closed: list[str] = []

    class _Layer:
        async def close_session(self, sid):
            layer_closed.append(sid)
    run.layer = _Layer()
    run.platform_reason, run.start = None, 0.0
    run.task = SimpleNamespace(on_complete_agent="", id="t-1", name="lane", max_retries=0, task_type="delegate")

    async def scenario():
        if end == "cancelled":
            await run.cancelled()
        else:
            with contextlib.suppress(Exception):
                await run.failed(RuntimeError("the build failed"))
    try:
        asyncio.run(scenario())
    finally:
        interactive_session._sessions.pop(SID, None)
    assert closed == [] and terminal.closed == ""
    # The layer's own session under the id is the lane's, never a terminal:
    # a round its gate or a terminal refused leaves it too.
    assert layer_closed == ([] if run.not_started else [SID])
    run.start_asked, run.not_started, run.own_terminal = True, False, None
    assert not run.owns_the_ids_terminal()


@pytest.mark.parametrize("start", ["a terminal", "a headless session"])
def test_a_rounds_start_keeps_the_terminal_it_registered(monkeypatch, start):
    """What the round's own start registered under the id is what its end may
    close: the terminal a terminal start made, nothing for a headless one."""
    from core.session import interactive_session, session_state
    from services.scheduler import task_run
    run = task_run.TaskRun.__new__(task_run.TaskRun)
    run.session_id, run.chat_id, run.reused_warm, run.first_prompt_in_argv = SID, "c-start", False, False
    run.prompt_row_id, run.own_terminal, run.seed_digest = None, None, ""
    run.agent_cfg = SimpleNamespace(resume=False)
    run.task = SimpleNamespace(agent=doors.AGENT, task_type="delegate")
    terminal = doors.Terminal("c-start", SID)

    class _Layer:
        async def start_session(self, sid, cfg):
            if start == "a terminal":
                interactive_session._sessions[sid] = terminal
    run.layer = _Layer()
    monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
    try:
        asyncio.run(run._start_session())
    finally:
        interactive_session._sessions.pop(SID, None)
        session_state._sessions.pop(SID, None)
    assert run.own_terminal is (terminal if start == "a terminal" else None)


@pytest.mark.parametrize("whose", [
    "a person's, opened after the round's turn", "the round's own",
    "a person's, opened after the round's own closed",
])
def test_a_rounds_end_closes_the_terminal_its_own_start_registered_alone(monkeypatch, whose):
    """A round asked for its own session. Its end closes the terminal that
    start registered while it is still the one under the id, and never one a
    person opened there after the round's turn (a headless round registered
    none), nor after the round's own terminal closed."""
    from core.session import interactive_session
    from services.scheduler import interactive, run_end
    run, terminal = _typists_lane(monkeypatch)
    closed: list[str] = []

    async def _close(sid):
        closed.append(sid)

    async def _ended(*_a, **_kw):
        return None
    monkeypatch.setattr(interactive, "_close_interactive_task_session", _close)
    monkeypatch.setattr(run_end, "end", _ended)
    run.start_asked, run.not_started = True, False
    run.own_terminal = {"the round's own": terminal,
                        "a person's, opened after the round's own closed": doors.Terminal(run.chat_id, SID),
                        }.get(whose)
    run.row_ended = run.user_stop = run.result_delivered = run.reused_warm = run.seat_released = False

    class _Layer:
        async def close_session(self, sid):
            pass
    run.layer = _Layer()
    run.platform_reason, run.start = None, 0.0
    run.task = SimpleNamespace(on_complete_agent="", id="t-1", name="lane", max_retries=0, task_type="delegate")
    try:
        asyncio.run(run.cancelled())
    finally:
        interactive_session._sessions.pop(SID, None)
    assert closed == ([SID] if whose == "the round's own" else []), whose


def test_a_local_resume_declined_reads_its_sentence(monkeypatch):
    """A headless start of the chat's id was inserted while the terminal
    started: the person at the machine reads why, never an internal error."""
    from core.session import dead_session, otodock_session, session_manager
    world = doors.install(monkeypatch)
    row = doors.chat_row(session_id=SID)

    class _Layer:
        async def start_session(self, sid, cfg):
            world.put(sid, doors.RUNS)
            raise dead_session.SessionHeld(sid)

    async def _at(*_a, **_kw):
        return SimpleNamespace(execution_target=doors.MACHINE, interactive=False, subscription_id="",
                               sandbox_host_claude_dir="", session_home="")
    monkeypatch.setattr(session_manager, "get_execution_layer", lambda *a, **k: _Layer())
    with pytest.raises(otodock_session.OtodockSessionError) as told:
        asyncio.run(local_command(monkeypatch, world, row, _at))
    assert str(told.value) == "This chat was just started somewhere else. Try again in a moment."
    assert world.holds(SID) and world.slots.released == []


def test_a_wakes_start_is_over_once_its_session_is(monkeypatch):
    """Its turn may run for hours, and a close in it is a close like any other."""
    import inspect

    from services.scheduler import wake_session
    for fn, after in ((wake_session._spawn_wake_session, "await layer.start_session(session_id, oneshot_cfg)"),
                      (wake_session._rewarm_interactive_and_wake, "await layer.start_session(session_id, cfg)")):
        source = inspect.getsource(fn)
        assert f"{after}\n        session_closing.end(opened)" in source


# -- one live record per id ----------------------------------------------------

def _terminal_spine(monkeypatch):
    """What a terminal's registration asks beside its PTY, answered."""
    from core import concurrency
    from core.session import interactive_session
    from services.scheduler import delivery

    async def _none(*_a, **_kw):
        return 0

    async def _rehome(*_a, **_kw):
        return concurrency.Admission(True, "", "")
    monkeypatch.setattr(concurrency, "rehome_slot", _rehome)
    tailer = SimpleNamespace(seek_past_existing=lambda *_a: None, resolve_and_tail=lambda *_a: {"persisted": 0},
                             forget=lambda _sid: None)
    monkeypatch.setattr(interactive_session.InteractiveSession, "_tailer", lambda _s: tailer)
    monkeypatch.setattr(delivery, "hand_stored_wakes_to", _none)


class _Adapter:
    def __init__(self):
        self.closed: list[object] = []

    async def close_state(self, info):
        self.closed.append(info)


def _info(sid: str = SID):
    from core.remote.remote_session_info import RemoteSessionInfo
    return RemoteSessionInfo(session_id=sid, machine_id=doors.MACHINE, agent_name=doors.AGENT,
                             execution_path="claude-code-cli", event_queue=asyncio.Queue())


@pytest.mark.parametrize("order", ["a headless start beside a terminal", "a terminal beside a headless record",
                                   "a headless record while the terminal's machine answers",
                                   "a terminal over a live terminal", "Direct LLM beside a terminal"])
def test_a_record_never_lives_beside_one_of_the_other_kind(monkeypatch, order):
    """Whichever writes second declines, its look the last step before its
    write; what holds the id is left as it was. A terminal that replaces a
    terminal of its id is the same kind and still supersedes."""
    from core.session import dead_session, interactive_session
    from tests import _terminal
    world = doors.install(monkeypatch)
    _terminal_spine(monkeypatch)
    adapter = _Adapter()
    monkeypatch.setattr(type(world.layer), "_adapter", staticmethod(lambda _info: adapter))
    ptys: list = []

    def _pty(**kw):
        ptys.append(_terminal.StandInPty(**kw))
        return ptys[-1]

    async def scenario():
        if order == "a headless start beside a terminal":
            terminal = await _terminal.register(session_id=SID, chat_id="c-1", agent_name=doors.AGENT, pty=_pty)
            declined = _info()
            with pytest.raises(dead_session.SessionHeld):
                await world.layer._insert_session(declined)
            assert SID not in world.layer._sessions and adapter.closed == [declined]
            assert interactive_session.get(SID) is terminal and terminal.alive
        elif order == "a terminal beside a headless record":
            held = world.put(SID, doors.RUNS)
            with pytest.raises(dead_session.SessionHeld):
                await _terminal.register(session_id=SID, chat_id="c-1", agent_name=doors.AGENT, pty=_pty)
            assert interactive_session.get(SID) is None and ptys[0].closed
            assert world.layer._sessions[SID] is held and world.slots.released == []
        elif order == "a headless record while the terminal's machine answers":
            answered, asked = asyncio.Event(), asyncio.Event()

            async def _answers(s):
                asked.set()
                await answered.wait()
                return _pty(on_output=s._fanout_output, on_exit=s._on_pty_exit)
            session = interactive_session.InteractiveSession(target="m-stand-in", session_id=SID, chat_id="c-1", agent_name=doors.AGENT)
            start = asyncio.create_task(interactive_session._register_session(session, pty_factory=_answers))
            await asyncio.wait_for(asked.wait(), 5)
            inserted = _info()
            await world.layer._insert_session(inserted)          # written inside the terminal's await
            answered.set()
            with pytest.raises(dead_session.SessionHeld):
                await start
            assert interactive_session.get(SID) is None and ptys[0].closed
            assert world.layer._sessions[SID] is inserted
        elif order == "a terminal over a live terminal":
            first = await _terminal.register(session_id=SID, chat_id="c-1", agent_name=doors.AGENT, pty=_pty)
            second = await _terminal.register(session_id=SID, chat_id="c-1", agent_name=doors.AGENT, pty=_pty)
            assert interactive_session.get(SID) is second and not first.alive and ptys[0].closed
            await second.close(reason="closed")
        else:
            from core.layers.direct import session as direct_session
            closed: list[str] = []

            class _Manager:
                servers: dict = {}

                def get_tools(self):
                    return []
            servers_up, starting = asyncio.Event(), asyncio.Event()

            async def _get_or_create(_sid, _agent, **_kw):
                starting.set()
                await servers_up.wait()
                return _Manager()

            async def _close(sid):
                closed.append(sid)
            monkeypatch.setattr(direct_session.mcp_pool, "get_or_create", _get_or_create)
            monkeypatch.setattr(direct_session.mcp_pool, "close_session", _close)
            start = asyncio.create_task(direct_session.create_direct_session(SID, doors.AGENT, system_prompt="P"))
            await asyncio.wait_for(starting.wait(), 5)
            terminal = await _terminal.register(session_id=SID, chat_id="c-1", agent_name=doors.AGENT, pty=_pty)
            servers_up.set()                                     # written inside Direct LLM's await
            with pytest.raises(dead_session.SessionHeld):
                await start
            assert SID not in direct_session._direct_sessions and closed == [SID]
            assert interactive_session.get(SID) is terminal
    async def run():
        try:
            await scenario()
        finally:
            # The id's queues are this loop's.
            if (left := interactive_session.get(SID)) is not None:
                await left.close(reason="closed")
            hook_state._permission_emitters.pop(SID, None)
    from core.session.state import hook_state
    asyncio.run(run())


# -- a local resume over a reply that still runs ---------------------------------

class _Reply:
    """A reply that streams on the chat: its pump."""

    def __init__(self, chat_id: str):
        self.chat_id, self.session_id, self.is_done = chat_id, SID, False
        self.source_type, self._return_upto = "chat", None

    def end(self):
        from core.events import input_queue
        from core.events.stream_pump import _active_pumps
        self.is_done = True
        _active_pumps.pop(self.chat_id, None)
        input_queue.on_pump_end(self.chat_id, return_upto=None, viewers=False)


class _Resume:
    """The pieces a local resume meets: the chat with its headless session,
    the reply, the layer its terminal starts on, the queue's delivery and
    what goes back to its authors."""

    def __init__(self, monkeypatch):
        from core.events import input_queue
        from core.events.stream_pump import _active_pumps
        from core.session import otodock_session, session_manager
        self.mp, self.world = monkeypatch, doors.install(monkeypatch)
        self.row = doors.chat_row(session_id=SID)
        self.world.put(SID, doors.RUNS)
        self.started: list[str] = []
        self.delivery_found: list[bool] = []
        self.returned: list[str] = []
        outer = self

        class _Layer:
            async def start_session(self, sid, cfg):
                outer.started.append(sid)
        monkeypatch.setattr(session_manager, "get_execution_layer", lambda *a, **k: _Layer())

        async def _after_end(chat_id, **_kw):
            # The queue's delivery: it takes the chat when nobody holds it.
            q = input_queue.get(chat_id)
            token = q.try_claim("someone")
            outer.delivery_found.append(token is None)
            q.release(token, rearm=False)

        async def _return_all(chat_id, reason, **_kw):
            outer.returned.append(reason)
            return []
        monkeypatch.setattr(input_queue, "_after_pump_end", _after_end)
        monkeypatch.setattr(input_queue, "return_all", _return_all)
        monkeypatch.setattr(otodock_session, "RESUME_HOLD_S", 60.0)
        self.reply = _Reply(self.row["id"])
        _active_pumps[self.row["id"]] = self.reply

    async def ask(self, *, wait: bool = True, role: str = "manager"):
        async def _at(*_a, **_kw):
            return SimpleNamespace(execution_target=doors.MACHINE, interactive=False, subscription_id="",
                                   sandbox_host_claude_dir="", session_home="")
        return await local_command(self.mp, self.world, self.row, _at, wait=wait, role=role)

    def held(self) -> bool:
        from core.events import input_queue
        return input_queue.get(self.row["id"]).claimed

    def done(self):
        from core.events import input_queue
        from core.events.stream_pump import _active_pumps
        from core.session import otodock_session
        _active_pumps.pop(self.row["id"], None)
        input_queue._end_claims.clear()
        for timer in otodock_session._resume_holds.values():
            timer.cancel()
        otodock_session._resume_holds.clear()
        otodock_session._told_of_work.clear()


@pytest.mark.parametrize("order", ["the reply ends between two asks", "an ask while the reply runs, then its end"])
def test_a_resume_waits_for_the_reply_and_takes_the_chat_at_its_end(monkeypatch, order):
    """Nobody's turn is stopped. The reply's end takes the chat for the
    command before a queued turn can start, and the command's next ask
    opens it. What waited in the queue goes back to its authors."""
    from core.session import otodock_session
    r = _Resume(monkeypatch)

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning) as told:
            await r.ask()
        assert str(told.value) == ("This chat is still answering in the dashboard. "
                                   "It can open here once the reply is done.")
        assert told.value.wait_s > 0 and r.started == [] and not r.held()
        if order != "the reply ends between two asks":
            with pytest.raises(otodock_session.TurnRunning):
                await r.ask()
        r.reply.end()
        await asyncio.sleep(0)
        assert r.held() and r.delivery_found == [True]      # the queue's delivery found it taken
        opened = await r.ask()
        assert opened["session_id"] == SID and r.started == [SID]
        assert r.returned == ["drive_refused"] and not r.held()
        assert not r.world.holds(SID)                        # its headless session closed first
    try:
        asyncio.run(scenario())
    finally:
        r.done()


def test_a_turn_that_starts_during_the_wait_is_waited_for_too(monkeypatch):
    """Another starter took the chat at the reply's end, before the command
    asked again: the next turn runs, and the command waits for it as well."""
    from core.events import input_queue
    from core.events.stream_pump import _active_pumps
    from core.session import otodock_session
    r = _Resume(monkeypatch)

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        input_queue._end_claims.clear()                     # the next turn's starter came first
        r.reply.end()
        nxt = _Reply(r.row["id"])
        _active_pumps[r.row["id"]] = nxt
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        nxt.end()
        await asyncio.sleep(0)
        assert (await r.ask())["session_id"] == SID
    try:
        asyncio.run(scenario())
    finally:
        r.done()


@pytest.mark.parametrize("when", ["while the reply runs", "after the reply's end"])
def test_a_command_that_stops_asking_leaves_the_chat_as_it_was(monkeypatch, when):
    """Ctrl-C at the computer: its hold lets go within ``RESUME_HOLD_S``,
    and what waits in the queue goes out as the next turn."""
    from core.events import input_queue
    from core.session import otodock_session
    r = _Resume(monkeypatch)
    monkeypatch.setattr(otodock_session, "RESUME_HOLD_S", 0.05)
    released: list[bool] = []
    real = input_queue.ChatInputQueue.release

    def _release(q, token, *, rearm=True):
        if token is not None and q.holds(token):
            released.append(rearm)
        real(q, token, rearm=rearm)
    monkeypatch.setattr(input_queue.ChatInputQueue, "release", _release)

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        if when == "after the reply's end":
            r.reply.end()
            await asyncio.sleep(0)
            assert r.held()
        await asyncio.sleep(0.2)
        assert not r.held() and input_queue._end_claims == {} and r.started == []
        assert released == ([True] if when == "after the reply's end" else [])
        assert r.world.holds(SID)
    try:
        asyncio.run(scenario())
    finally:
        r.done()


def test_a_resume_whose_start_fails_lets_the_waiting_message_go_out(monkeypatch):
    """The reply's end took the chat for the command, whose open then failed:
    a message typed in the dashboard meanwhile goes out as the next turn."""
    from core.events import input_queue
    from core.events.input_queue import QueuedInput, TurnInput
    from core.session import otodock_session, session_manager
    r = _Resume(monkeypatch)
    armed: list[str] = []
    monkeypatch.setattr(input_queue, "arm", armed.append)

    class _Refused:
        async def start_session(self, sid, cfg):
            raise RuntimeError("no slot for this chat")

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        r.reply.end()
        await asyncio.sleep(0)
        assert r.held()
        input_queue.get(r.row["id"]).items.append(QueuedInput(
            queue_id="q-typed", chat_id=r.row["id"], author_sub=doors.OWNER,
            item=TurnInput("typed while it answered", chat_id=r.row["id"])))
        monkeypatch.setattr(session_manager, "get_execution_layer", lambda *a, **k: _Refused())
        with pytest.raises(Exception):  # noqa: B017  # the open's own failure, whatever its type
            await r.ask()
        assert not r.held() and armed == [r.row["id"]]
    try:
        asyncio.run(scenario())
    finally:
        input_queue.get(r.row["id"]).items.clear()
        r.done()


def test_an_ask_that_does_not_wait_leaves_nothing_waiting(monkeypatch):
    """An ask that waits, then one of the same command that does not: the
    reply's end takes no claim for it, and nothing holds the chat after."""
    from core.events import input_queue
    from core.session import otodock_session
    r = _Resume(monkeypatch)
    monkeypatch.setattr(otodock_session, "RESUME_HOLD_S", 0.05)

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask(wait=False)
        assert input_queue._end_claims == {} and otodock_session._resume_holds == {}
        r.reply.end()
        await asyncio.sleep(0.2)
        assert not r.held() and r.delivery_found == [False]
    try:
        asyncio.run(scenario())
    finally:
        r.done()


@pytest.mark.parametrize("order", ["both wait, then the reply ends", "one waits, the reply ends, the other waits"])
def test_two_people_waiting_on_one_chat_leave_no_hold_behind(monkeypatch, order):
    """The later waiter replaces the earlier one. Whatever the order, once
    neither asks again nothing holds the chat."""
    from core.events import input_queue
    from core.session import otodock_session
    r = _Resume(monkeypatch)
    monkeypatch.setattr(otodock_session, "RESUME_HOLD_S", 0.05)

    async def _no_rule(*_a, **_kw):
        return None
    monkeypatch.setattr(otodock_session, "_work_rule", _no_rule)

    async def ask(person):
        with pytest.raises(otodock_session.TurnRunning):
            await otodock_session._take_for_resume(doors.MACHINE, r.row, person, "manager", waits=True)

    async def scenario():
        await ask("person-one")
        if order.startswith("both"):
            await ask("person-two")
            assert input_queue._end_claims[r.row["id"]].person == "person-two"
            r.reply.end()
        else:
            r.reply.end()
            await asyncio.sleep(0)
            await ask("person-two")
        await asyncio.sleep(0.2)
        assert not r.held() and input_queue._end_claims == {} and otodock_session._resume_holds == {}
    try:
        asyncio.run(scenario())
    finally:
        r.done()


def test_a_resume_closes_no_session_a_turn_slipped_onto(monkeypatch):
    """The command took the chat at the reply's end, and a turn that takes no
    claim opened on the session meanwhile: the command reads that a reply
    runs, and the session stays."""
    from core.session import chat_rebuild, otodock_session
    r = _Resume(monkeypatch)

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        r.reply.end()
        await asyncio.sleep(0)
        assert r.held()
        monkeypatch.setattr(chat_rebuild, "turn_open_while_held", lambda chat: True)
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        assert r.world.holds(SID) and r.started == []
    try:
        asyncio.run(scenario())
    finally:
        r.done()


def test_an_older_command_is_told_and_stops(monkeypatch):
    """A computer whose program does not wait: the named answer, and nothing
    is kept for it."""
    from core.events import input_queue
    from core.session import otodock_session
    r = _Resume(monkeypatch)

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask(wait=False)
        assert input_queue._end_claims == {} and otodock_session._resume_holds == {}
        r.reply.end()
        await asyncio.sleep(0)
        assert not r.held() and r.delivery_found == [False]
    try:
        asyncio.run(scenario())
    finally:
        r.done()


@pytest.mark.parametrize("may_stop", [False, True])
def test_another_persons_background_work_keeps_the_first_halfs_rule(monkeypatch, may_stop):
    """No reply streams, and the idle session runs another person's work:
    who may not end it waits, who may is warned once and runs the command
    again, which ends it."""
    from core.events.stream_pump import _active_pumps
    from core.session import otodock_session, turn_holder
    r = _Resume(monkeypatch)
    _active_pumps.pop(r.row["id"], None)
    work = turn_holder.Live(SID, None, False, ("work", SID, ("job-1",)))
    ana = turn_holder.Holder("user-ana", "Ana")
    monkeypatch.setattr(turn_holder, "background_work", lambda chat: work)
    monkeypatch.setattr(turn_holder, "holder_of", lambda chat, now: ana)
    role = "manager" if may_stop else "member"

    async def scenario():
        from core.config import spender
        monkeypatch.setattr(spender, "session_serves", lambda *a, **k: False)
        with pytest.raises(otodock_session.OtodockSessionError) as told:
            await r.ask(role=role)
        if not may_stop:
            assert str(told.value) == ("Ana is working in this chat. Please wait until the agent has finished, "
                                       "then resume.")
            with pytest.raises(otodock_session.OtodockSessionError):
                await r.ask(role=role)
            assert r.started == [] and r.world.holds(SID)
            return
        assert str(told.value) == "Ana is working in this chat. Run the command again to stop that work and go on."
        assert (await r.ask(role=role))["session_id"] == SID and not r.world.holds(SID)
    try:
        asyncio.run(scenario())
    finally:
        r.done()


def test_a_turn_that_takes_no_claim_after_the_reply_is_waited_for_too(monkeypatch):
    """The reply's end took the chat, and a turn that takes no claim (a wake's
    one-shot) started before the command asked again: the command gives the
    chat back and waits for that turn as well."""
    from core.session import otodock_session, session_delivery
    r = _Resume(monkeypatch)

    async def scenario():
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        r.reply.end()
        await asyncio.sleep(0)
        assert r.held()
        monkeypatch.setattr(session_delivery, "oneshot_inflight", lambda cid: asyncio.Event())
        with pytest.raises(otodock_session.TurnRunning):
            await r.ask()
        assert not r.held() and r.started == [] and r.world.holds(SID)
        assert r.row["id"] in input_queue._end_claims       # kept for that turn's end
    from core.events import input_queue
    try:
        asyncio.run(scenario())
    finally:
        r.done()


@pytest.mark.parametrize("answer", ["a turn runs", "a refusal"])
def test_the_resumes_answers_on_the_wire(monkeypatch, answer):
    """A turn that runs is a named answer with how long a command may wait;
    every other refusal stays its reason alone, as an older command reads it."""
    from core.remote.connection import commands
    from core.session import otodock_session
    sent: list[dict] = []

    async def _send(_machine, frame):
        sent.append(frame)

    async def _open(_machine, _msg):
        if answer == "a turn runs":
            raise otodock_session.TurnRunning()
        raise otodock_session.OtodockSessionError("that chat was not found")
    monkeypatch.setattr(otodock_session, "open_local_session", _open)
    host = SimpleNamespace(send_fire_and_forget=_send)
    asyncio.run(commands.SatelliteCommandsMixin._handle_local_session_open(
        host, doors.MACHINE, {"request_id": "r-1", "resume_chat_id": "c-1", "wait": True}))
    if answer == "a turn runs":
        assert sent == [{"type": "local_session_error", "request_id": "r-1", "code": "turn_running",
                         "reason": otodock_session.TURN_RUNNING, "wait_s": sent[0]["wait_s"]}]
        assert sent[0]["wait_s"] > 0
    else:
        assert sent == [{"type": "local_session_error", "request_id": "r-1", "reason": "that chat was not found"}]


@pytest.mark.parametrize("pairing", ["user", "admin"])
def test_a_local_resume_of_a_chat_the_agent_started_is_refused_on_a_persons_computer(monkeypatch, pairing):
    """It never runs on a person's own computer,
    and an admin's computer of the agent builds it."""
    from core.session import otodock_session, visibility
    from storage import database as task_store
    world = doors.install(monkeypatch)
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, visibility.shared_chat_owner(doors.AGENT), doors.AGENT, origin="delegated")
    task_store.update_chat(cid, session_id=SID)
    row = task_store.get_chat(cid)
    run_id = str(uuid.uuid4())
    # A delegation with no person records the delegating agent's name.
    task_store.create_run(run_id, f"t-{run_id}", doors.AGENT, "delegate", None, "go", task_type="delegate",
                          scope="agent", created_by=doors.AGENT)
    task_store.update_run(run_id, chat_id=row["id"], started_at="2026-11-26T05:00:00+00:00")

    async def _owner(_machine):
        return {"pairing_scope": pairing}, doors.OWNER, {"username": "admin"}

    class _Built(Exception):
        pass

    async def _at(*_a, **_kw):
        raise _Built
    if pairing == "user":
        with pytest.raises(otodock_session.OtodockSessionError, match="This chat works as the agent, so it runs"):
            asyncio.run(local_command(monkeypatch, world, row, _at, owner=_owner))
    else:
        with pytest.raises(_Built):
            asyncio.run(local_command(monkeypatch, world, row, _at, owner=_owner))


def test_a_model_change_over_a_typists_terminal_keeps_its_refusal(monkeypatch):
    """The delegation's model change of a lane whose typist's terminal is
    live: the terminal is there whoever holds it, so the change is refused and
    the row keeps its model."""
    from fastapi import HTTPException

    from api.tasks import delegation
    from core.session import interactive_session
    from services.delegation import spawn_authz
    from storage import database as task_store
    run, _terminal = _typists_lane(monkeypatch)

    async def _idle(_cid):
        return False
    monkeypatch.setattr(delegation, "_worker_mid_turn", _idle)
    monkeypatch.setattr(spawn_authz, "validate_spawn_overrides", lambda *a, **k: None)
    monkeypatch.setattr(delegation, "_provider_change_blocker", lambda *a: "")
    chat = task_store.get_chat(run.chat_id)
    try:
        with pytest.raises(HTTPException) as refused:
            asyncio.run(delegation._continue_model_change(chat, "another-model", SID))
    finally:
        interactive_session._sessions.pop(SID, None)
    assert refused.value.status_code == 409 and "live terminal open" in refused.value.detail
    assert task_store.get_chat(run.chat_id)["model"] == "test-model"


@pytest.mark.parametrize("alive", [True, False])
def test_only_a_live_record_of_the_other_kind_declines_an_insert(monkeypatch, alive):
    """A headless record or a terminal that died is no record of the id: the
    other kind's insert goes on over it."""
    from core.session import interactive_registry, session_manager
    from core.session.state import liveness

    class _Layer:
        def owns_session(self, sid):
            return sid == SID

        def record_of(self, sid):
            return SimpleNamespace(alive=alive)
    monkeypatch.setattr(session_manager, "holding_layers", lambda: [_Layer()])
    monkeypatch.setattr(liveness, "_headless_live", set())
    monkeypatch.setattr(interactive_registry, "get", lambda sid: SimpleNamespace(alive=alive))
    assert session_closing.headless_holds(SID) is alive
    assert session_closing.terminal_holds(SID) is alive
