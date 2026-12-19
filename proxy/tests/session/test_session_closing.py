"""A session's close and the next start of its id never overlap
(``core/session/session_closing.py``)."""

from __future__ import annotations

import asyncio
import inspect
import time
from unittest.mock import MagicMock

import pytest

from core.session import session_closing, session_state


@pytest.fixture(autouse=True)
def _no_holds():
    session_closing.reset()
    yield
    session_closing.reset()


class TestTheHold:
    @pytest.mark.asyncio
    async def test_a_start_with_no_close_in_flight_goes_at_once(self):
        began = time.monotonic()
        await session_closing.wait_closed("sid-none")
        assert time.monotonic() - began < 0.5

    @pytest.mark.asyncio
    async def test_a_start_waits_until_the_close_ends(self):
        order: list[str] = []
        release = asyncio.Event()

        async def _close() -> None:
            with session_closing.closing("sid-1"):
                order.append("close begins")
                await release.wait()
                order.append("close ends")

        async def _start() -> None:
            await session_closing.wait_closed("sid-1")
            order.append("start")

        close = asyncio.create_task(_close())
        await asyncio.sleep(0)
        start = asyncio.create_task(_start())
        await asyncio.sleep(0.15)
        assert order == ["close begins"]
        release.set()
        await asyncio.gather(close, start)
        assert order == ["close begins", "close ends", "start"]

    @pytest.mark.asyncio
    async def test_two_closes_of_one_id_both_hold(self):
        with session_closing.closing("sid-2"):
            with session_closing.closing("sid-2"):
                assert session_closing.is_closing("sid-2")
            assert session_closing.is_closing("sid-2")
        assert not session_closing.is_closing("sid-2")
        assert "sid-2" not in session_closing._holds

    @pytest.mark.asyncio
    async def test_a_close_that_raises_lets_go(self):
        with pytest.raises(RuntimeError):
            with session_closing.closing("sid-3"):
                raise RuntimeError("the machine did not answer")
        assert not session_closing.is_closing("sid-3")

    @pytest.mark.asyncio
    async def test_another_ids_close_holds_nothing(self):
        with session_closing.closing("sid-4"):
            await session_closing.wait_closed("sid-other")

    @pytest.mark.asyncio
    async def test_a_close_that_hangs_holds_only_for_the_bound(self, monkeypatch):
        monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.2)
        with session_closing.closing("sid-5"):
            began = time.monotonic()
            await session_closing.wait_closed("sid-5")
            assert 0.15 <= time.monotonic() - began < 2.0


    @pytest.mark.asyncio
    async def test_closes_that_keep_beginning_hold_a_start_only_for_the_bound(self, monkeypatch):
        """Each close of the id holds for the bound alone: a start waits for
        them all together no longer than that."""
        from types import SimpleNamespace

        from core import file_commit
        now = [0.0]
        monkeypatch.setattr(session_closing, "time", SimpleNamespace(monotonic=lambda: now[0]))
        monkeypatch.setattr(session_closing, "_POLL_S", 0)

        async def _settled(_sid, _timeout):
            return True
        monkeypatch.setattr(file_commit, "settled", _settled)
        stop = asyncio.Event()

        async def _churn() -> None:
            while not stop.is_set():
                with session_closing.closing("sid-6"):
                    now[0] += 1.0                   # a second of the test's clock per close
                    await asyncio.sleep(0)
        churn = asyncio.create_task(_churn())
        await asyncio.sleep(0)
        assert await asyncio.wait_for(session_closing.wait_closed("sid-6"), 5) is True
        stop.set()
        await churn
        assert now[0] <= session_closing.HOLD_MAX_S + 2

def _remote_layer(tmp_path, ack: asyncio.Event):
    """A real remote layer over a link whose close ack waits for ``ack``."""
    from core.remote import remote_execution as re_mod

    cm = MagicMock()
    cm.is_connected.return_value = True

    async def _send(machine_id, frame, timeout=30.0):
        await ack.wait()
        return {"ok": True}

    cm.send_command = _send
    layer = re_mod.RemoteExecutionLayer(cm)
    prompt = tmp_path / "system-prompt-abc.json"
    prompt.write_text("old")
    info = re_mod.RemoteSessionInfo(
        session_id="sess-overlap", machine_id="m-1", agent_name="agent-x",
        execution_path="claude-code-cli", event_queue=asyncio.Queue(),
    )
    info.prompt_file = str(prompt)
    layer._sessions["sess-overlap"] = info
    return layer, prompt


class TestTheRemoteLayer:
    @pytest.mark.asyncio
    async def test_a_start_inside_a_running_close_keeps_its_file_and_its_state(
            self, tmp_path, monkeypatch):
        """The walk's case: the reaper closes a session, the chat starts
        again under the same id before the machine acked the close. Before
        the hold the close's tail removed the new start's prompt file and
        cleared its state."""
        from core.remote import remote_session_start as start_mod
        ack = asyncio.Event()
        layer, prompt = _remote_layer(tmp_path, ack)

        async def _impl(self, session_id, config, registered):
            # What a start puts under the id: its prompt file and its mode.
            prompt.write_text("new")
            session_state._session_modes[session_id] = "ask"
            registered.append(True)

        monkeypatch.setattr(start_mod.RemoteSessionStartMixin, "_start_session_impl", _impl)
        close = asyncio.create_task(layer.close_session("sess-overlap"))
        await asyncio.sleep(0.05)          # the close waits for the machine's ack
        start = asyncio.create_task(layer.start_session("sess-overlap", MagicMock()))
        await asyncio.sleep(0.2)
        assert not start.done(), "the start ran inside the close"
        ack.set()
        await asyncio.gather(close, start)
        try:
            assert prompt.read_text() == "new"
            assert session_state._session_modes.get("sess-overlap") == "ask"
        finally:
            session_state._session_modes.pop("sess-overlap", None)

    @pytest.mark.asyncio
    async def test_a_close_of_an_id_the_layer_does_not_hold_takes_no_hold(self, tmp_path):
        layer, _prompt = _remote_layer(tmp_path, asyncio.Event())
        await layer.close_session("sess-unknown")
        assert not session_closing.is_closing("sess-unknown")

    @pytest.mark.asyncio
    async def test_an_adoption_waits_for_the_close_too(self, tmp_path):
        ack = asyncio.Event()
        layer, _prompt = _remote_layer(tmp_path, ack)
        close = asyncio.create_task(layer.close_session("sess-overlap"))
        await asyncio.sleep(0.05)
        adopt = asyncio.create_task(layer.adopt_idle_session(
            machine_id="m-1", session_id="sess-overlap", agent_name="agent-x",
            execution_path="no-such-engine"))
        await asyncio.sleep(0.2)
        assert not adopt.done(), "the adoption ran inside the close"
        ack.set()
        await close
        adopt.cancel()
        await asyncio.gather(adopt, return_exceptions=True)


class TestTheLayerInTheProxy:
    """Direct LLM's sessions run in the proxy. Its close that finds no
    session while a start of the id is in flight clears nothing: what is
    under the id is the start's."""

    @pytest.mark.asyncio
    async def test_a_close_during_a_start_keeps_the_starts_state(self):
        from core.layers.direct.layer import DirectLLMExecutionLayer
        layer = DirectLLMExecutionLayer()
        sid = "sess-starting-direct"
        session_state.mark_starting(sid, 30)
        session_state._session_modes[sid] = "ask"
        try:
            await layer.close_session(sid)
            assert session_state._session_modes.get(sid) == "ask"
        finally:
            session_state.clear_starting(sid)
            session_state._session_modes.pop(sid, None)

    @pytest.mark.asyncio
    async def test_a_close_with_no_start_in_flight_clears_as_before(self):
        from core.layers.direct.layer import DirectLLMExecutionLayer
        sid = "sess-not-starting"
        session_state._session_modes[sid] = "ask"
        await DirectLLMExecutionLayer().close_session(sid)
        assert sid not in session_state._session_modes


def _layers():
    """The layers that hold sessions: a machine's and Direct LLM's."""
    from core.layers.direct.layer import DirectLLMExecutionLayer
    from core.remote.remote_execution import RemoteExecutionLayer
    return [DirectLLMExecutionLayer, RemoteExecutionLayer]


@pytest.mark.parametrize("layer", _layers(), ids=lambda c: c.__name__)
def test_every_layer_waits_at_its_start_and_holds_at_its_close(layer):
    """A new engine layer, or a rewrite of one, keeps both lines."""
    start = inspect.getsource(layer.start_session)
    assert "session_closing.wait_closed(session_id)" in start, f"{layer.__name__}.start_session"
    close = inspect.getsource(layer.close_session)
    assert "session_closing.closing(session_id)" in close, f"{layer.__name__}.close_session"


class _Record:
    """A record a layer holds, of a life."""

    def __init__(self, life=None):
        self.life = life


@pytest.fixture
def held(monkeypatch):
    """Records under an id: ``held(sid, layer=..., terminal=...)``."""
    from types import SimpleNamespace

    from core.session import interactive_registry, session_manager
    layers: dict[str, object] = {}
    terminals: dict[str, object] = {}
    monkeypatch.setattr(session_manager, "holding_layers",
                        lambda: [SimpleNamespace(record_of=layers.get, owns_session=layers.__contains__)])
    monkeypatch.setattr(interactive_registry, "get", terminals.get)

    def _hold(sid, *, layer=None, terminal=None):
        for table, rec in ((layers, layer), (terminals, terminal)):
            if rec is None:
                table.pop(sid, None)
            else:
                table[sid] = rec
    yield _hold
    from core.session.state import liveness
    liveness.reset_liveness_for_tests()


class TestWhoOwns:
    """What is kept by an id is a start's in flight, else the record's."""

    def test_with_nobody_there_it_is_free_and_alone(self, held):
        assert session_closing.free("sid-closing") and session_closing.alone("sid-closing")
        assert session_closing.records("sid-closing") == [] and session_closing.records("") == []

    @pytest.mark.parametrize("where", ["layer", "terminal"])
    def test_a_record_owns_until_it_is_the_askers(self, held, where):
        rec = _Record()
        held("sid-closing", **{where: rec})
        assert not session_closing.free("sid-closing") and not session_closing.alone("sid-closing")
        assert session_closing.free("sid-closing", rec) and session_closing.alone("sid-closing", rec)
        assert not session_closing.free("sid-closing", _Record())

    def test_the_headless_pools_id_is_a_record_of_its_own(self, held):
        session_state.mark_headless_live("sid-closing")
        assert not session_closing.free("sid-closing") and not session_closing.alone("sid-closing")
        assert session_closing.free("sid-closing", session_closing.HEADLESS_POOL)

    def test_a_start_in_flight_owns_what_a_start_registers_alone(self, held):
        with session_closing.starting("sid-closing") as start:
            assert session_closing.start_in_flight("sid-closing") and session_state.is_starting("sid-closing")
            assert not session_closing.free("sid-closing") and session_closing.alone("sid-closing")
            assert session_closing.free("sid-closing", start=start)
        assert session_closing.free("sid-closing") and not session_state.is_starting("sid-closing")

    def test_the_mark_of_an_awaited_report_is_counted_and_no_start(self, held):
        session_state.mark_starting("sid-closing", 60)
        assert not session_closing.free("sid-closing") and session_closing.alone("sid-closing")
        assert not session_closing.start_in_flight("sid-closing") and session_state.is_starting("sid-closing")
        session_state.clear_starting("sid-closing")
        assert session_closing.free("sid-closing")

    def test_two_starts_never_clear_each_other(self, held):
        with session_closing.starting("sid-closing") as second:
            with session_closing.starting("sid-closing") as first:
                assert not session_closing.free("sid-closing", start=first)
            assert session_state.is_starting("sid-closing") and session_closing.free("sid-closing", start=second)
        assert "sid-closing" not in session_closing._starts

    def test_a_start_that_raises_lets_go(self, held):
        with pytest.raises(RuntimeError):
            with session_closing.starting("sid-closing"):
                raise RuntimeError("no machine")
        assert session_closing.free("sid-closing")

    @pytest.mark.parametrize("last", ["layer", "terminal"])
    def test_of_two_records_the_one_whose_life_it_is_owns(self, held, last):
        lives = {"layer": session_closing.new_life("sid-closing")}
        lives["terminal"] = session_closing.new_life("sid-closing")
        if last == "layer":
            lives["layer"] = session_closing.new_life("sid-closing")
        recs = {k: _Record(v) for k, v in lives.items()}
        held("sid-closing", **recs)
        other = {"layer": "terminal", "terminal": "layer"}[last]
        assert session_closing.owns("sid-closing", recs[last]) and not session_closing.owns("sid-closing", recs[other])
        # The one that does not own leaves it. The owner's close clears it and
        # finds the other to end.
        assert not session_closing.free("sid-closing", recs[other]) and not session_closing.alone("sid-closing", recs[other])
        assert session_closing.free("sid-closing", recs[last]) and session_closing.alone("sid-closing", recs[last])
        assert session_closing.strangers("sid-closing", recs[last]) == [recs[other]]
        assert session_closing.strangers("sid-closing", recs[other]) == []

    def test_a_record_with_no_life_of_its_own_owns(self, held):
        session_closing.new_life("sid-closing")
        rec = _Record()
        held("sid-closing", layer=rec)
        assert session_closing.owns("sid-closing", rec) and session_closing.strangers("sid-closing") == []

    def test_a_registration_makes_a_life_and_a_live_refresh_does_not(self):
        sid = "sid-closing-life"
        try:
            session_state.register_session_state(sid, "ask", None, token_minted_at=1)
            first = session_closing.life_of(sid)
            session_state.refresh_target_allow_full_fs("machine", True)
            assert first is not None and session_closing.life_of(sid) is first
            session_state.restore_session_state(sid, "ask", 1)
            assert session_closing.life_of(sid) not in (None, first)
        finally:
            session_state.cleanup_session_permission_state(sid)
        assert session_closing.life_of(sid) is None


class TestWhatIsLeft:
    """A close that leaves what a start registered marks the starts in
    flight. One that comes to nothing gives it back."""

    @pytest.fixture
    def given(self, monkeypatch):
        back: list[str] = []
        monkeypatch.setattr(session_closing, "_give_back", back.append)
        return back

    def test_a_start_that_owes_and_comes_to_nothing_gives_it_back(self, held, given):
        with session_closing.starting("sid-closing"):
            session_closing.leave_to_starts("sid-closing")
        assert given == ["sid-closing"]

    def test_a_start_that_owes_and_inserts_keeps_it(self, held, given):
        with session_closing.starting("sid-closing"):
            session_closing.leave_to_starts("sid-closing")
            held("sid-closing", layer=_Record())
        assert given == []

    def test_a_start_nothing_was_left_to_gives_nothing_back(self, held, given):
        with session_closing.starting("sid-closing"):
            pass
        assert given == []

    def test_what_is_owed_passes_to_the_start_still_in_flight(self, held, given):
        """Whichever ends first, and also when the second has registered nothing."""
        with session_closing.starting("sid-closing") as second:
            with session_closing.starting("sid-closing"):
                second.owes = False
                session_closing._starts["sid-closing"][1].owes = True
            assert second.owes and given == []
        assert given == ["sid-closing"]

    def test_the_hub_gives_back_the_state_the_seat_and_the_slot(self, monkeypatch):
        from core import concurrency
        from services.engines import subscription_pool
        released = []
        monkeypatch.setattr(concurrency, "release_chat_slot", lambda sid: released.append(("slot", sid)))
        monkeypatch.setattr(subscription_pool, "release_subscription", lambda sid: released.append(("seat", sid)))
        session_state._session_modes["sid-closing-back"] = "ask"
        session_closing.give_back("sid-closing-back")
        assert "sid-closing-back" not in session_state._session_modes
        assert released == [("seat", "sid-closing-back"), ("slot", "sid-closing-back")]
        with session_closing.starting("sid-closing-back"):
            session_state._session_modes["sid-closing-back"] = "ask"
            session_closing.give_back("sid-closing-back")
            assert session_state._session_modes.pop("sid-closing-back") == "ask"


class TestTheDoor:
    """A door that builds for an id that lived before: the close first, then
    one start in flight over its build, its admission and its start."""

    @pytest.mark.asyncio
    async def test_it_waits_for_the_close_and_holds_with_nothing_between(self, held):
        order: list[str] = []
        release, opened = asyncio.Event(), asyncio.Event()

        async def _close() -> None:
            with session_closing.closing("sid-closing"):
                await release.wait()
                order.append(f"close ends, free {session_closing.free('sid-closing')}")

        async def _door() -> None:
            async with session_closing.opening("sid-closing"):
                order.append(f"door, free {session_closing.free('sid-closing')}")
                opened.set()

        close = asyncio.create_task(_close())
        await asyncio.sleep(0)
        door = asyncio.create_task(_door())
        for _ in range(20):
            await asyncio.sleep(0)
        assert order == []
        release.set()
        await asyncio.gather(close, door)
        assert order == ["close ends, free True", "door, free False"]

    @pytest.mark.asyncio
    async def test_it_makes_nothing_live(self, held):
        async with session_closing.opening("sid-closing"):
            assert not session_state.is_starting("sid-closing") and not session_state.session_is_live("sid-closing")
            assert not session_closing.start_in_flight("sid-closing") and not session_closing.free("sid-closing")

    @pytest.mark.asyncio
    async def test_a_close_past_its_bound_leaves_what_the_door_builds(self, held, monkeypatch):
        back: list[str] = []
        monkeypatch.setattr(session_closing, "_give_back", back.append)
        monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
        with session_closing.closing("sid-closing"):
            async with session_closing.opening("sid-closing"):
                assert not session_closing.free("sid-closing")      # what the close reads
                session_closing.leave_to_starts("sid-closing")
            assert back == ["sid-closing"]                          # a door that started nothing

    @pytest.mark.asyncio
    async def test_the_wait_says_when_it_went_on_beside_a_close(self, monkeypatch):
        assert await session_closing.wait_closed("sid-closing") is False
        monkeypatch.setattr(session_closing, "HOLD_MAX_S", 0.0)
        with session_closing.closing("sid-closing"):
            assert await session_closing.wait_closed("sid-closing") is True and session_closing.close_runs("sid-closing")

    @pytest.mark.asyncio
    async def test_a_close_that_begins_inside_the_waits_disk_work_is_waited_for(self, monkeypatch):
        from core import file_commit
        order: list[str] = []
        began, release = asyncio.Event(), asyncio.Event()

        async def _close() -> None:
            with session_closing.closing("sid-closing"):
                began.set()
                await release.wait()
                order.append("close ends")

        async def _settled(_sid, _timeout):
            if not began.is_set():
                tasks.append(asyncio.create_task(_close()))
                await began.wait()
            return True
        tasks: list[asyncio.Task] = []
        monkeypatch.setattr(file_commit, "settled", _settled)
        wait = asyncio.create_task(session_closing.wait_closed("sid-closing"))
        await began.wait()
        for _ in range(20):
            await asyncio.sleep(0)
        assert not wait.done()
        release.set()
        await wait
        assert order == ["close ends"]
        await asyncio.gather(*tasks)


@pytest.mark.parametrize("lived", [True, False])
@pytest.mark.parametrize("again", [False, True])
def test_a_start_over_a_session_that_is_held_and_fails_gives_the_id_back(lived, again):
    """What is kept is the held session's again, by the life it has, and stays
    another start's once that one registered."""
    from types import SimpleNamespace
    sid = "sid-life-back"
    held = SimpleNamespace(life=session_closing.new_life(sid) if lived else None)
    with session_closing.starting(sid) as start:
        prior = session_closing.life_of(sid)
        session_closing.new_life(sid)
        session_closing.registered(start, prior)
        assert session_closing.owns(sid, held) is not lived
        later = session_closing.new_life(sid) if again else None
        session_state.forget_failed_start(start, held=True)
    assert session_closing.life_of(sid) is (later if again else prior)
    assert session_closing.owns(sid, held) is not (lived and again)


def test_the_two_parts_are_the_whole(monkeypatch):
    """``forget_gathered`` and ``forget_started`` share nothing and leave nothing."""
    from tests._kept_by_id import GATHERED, STARTED, STATE, Kept
    kept = Kept(monkeypatch)
    sid = "sid-parts"
    kept.plant(sid, "x", *STATE)
    session_state.forget_gathered(sid)
    assert kept.left(sid, "x") == set(STARTED)
    kept.plant(sid, "y", *STATE)
    assert session_state.forget_started(sid) is True
    assert kept.left(sid, "y") == set(GATHERED)
    kept.drop_all(sid)
