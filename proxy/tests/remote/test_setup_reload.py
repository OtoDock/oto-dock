"""The close a team account's switch waits to make
(``services/remote/setup_reload``): made under the chat's claim once the
answer open at the switch ends, before the queue's delivery; a terminal that
holds typed text, an away computer, a continuation in place and a waiting
command; the wait after a restart; a start that read before the switch."""

import asyncio
import contextlib
import uuid

import pytest

from core.events import chat_writer
from core.session import chat_rebuild
from services.remote import chat_move, chat_reload
from tests.remote.test_chat_reload import (  # noqa: F401  (``world`` is a fixture)
    _asker,
    _live,
    _notes,
    world,
)


@pytest.fixture
def switch(world, monkeypatch):  # noqa: F811
    """The world with an answer running on ``s-live``: the switch's close,
    the queue's delivery recorded as the sessions closed when its turn went
    out, the queue's grace short."""
    from types import SimpleNamespace

    from core.events import input_queue, stream_pump
    from services.agents import offboarding_sessions as closer
    from services.remote import setup_reload
    monkeypatch.setattr(closer, "live_sessions", lambda: _live(world, "s-live"))
    monkeypatch.setattr(setup_reload, "_waiters", {})
    monkeypatch.setattr(input_queue, "_end_closes", {})
    monkeypatch.setattr(input_queue, "_end_claims", {})
    monkeypatch.setattr(input_queue, "VIEWER_GRACE_S", 0.05)
    monkeypatch.setattr(input_queue.arm, "__kwdefaults__", {"delay": 0.05})
    world.turns = []

    async def deliver(chat_id):
        q = input_queue.get(chat_id)
        if not q.items:
            return False
        claim = q.try_claim("u-ann")
        if claim is None:
            return False
        world.turns.append(list(world.layer.closed_sessions))
        q.items.clear()
        q.release(claim, rearm=False)
        return True
    monkeypatch.setattr(input_queue, "deliver", deliver)

    def answer_runs():
        stream_pump._active_pumps[world.cid] = SimpleNamespace(
            is_done=False, session_id="s-live", run_id="", source_type="dashboard", chat_id=world.cid)

    def answer_ends(*, viewers=False):
        stream_pump._active_pumps.pop(world.cid, None)
        input_queue.on_pump_end(world.cid, return_upto=None, viewers=viewers)
        stream_pump.replay_noted_wakes(world.cid)
    world.answer_runs, world.answer_ends = answer_runs, answer_ends
    answer_runs()
    yield world
    stream_pump._active_pumps.pop(world.cid, None)


async def _until(cond, s: float = 10.0) -> bool:
    """Wait for the state an assertion reads: true as soon as it holds, the
    bound only for a test that fails."""
    for _ in range(int(s / 0.01)):
        if cond():
            return True
        await asyncio.sleep(0.01)
    return cond()


def _setup_rows(cid):
    from storage.chat import pending_rebuilds
    return [r for r in pending_rebuilds.listed(pending_rebuilds.SETUP_SLOT) if r["chat_id"] == cid]


async def _queue(cid, text="are you there"):
    from core.events import input_queue
    from core.events.common_events import TurnInput
    q = await input_queue.loaded(cid)
    await q.add(f"q-{uuid.uuid4().hex[:6]}", "u-ann", TurnInput(text))


@pytest.mark.parametrize("viewers", [False, True], ids=["no-viewer", "a-viewer"])
def test_a_message_queued_at_the_switch_is_answered_by_a_session_built_after_it(switch, viewers):
    """Once the answer open at the switch ends, the message that waited
    behind it goes out only after the session was closed: its turn starts a
    session built on the accounts the chat has now."""
    from services.remote import setup_reload

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await _queue(switch.cid)
        assert switch.layer.closed_sessions == [] and len(_setup_rows(switch.cid)) == 1
        switch.answer_ends(viewers=viewers)
        assert await _until(lambda: switch.turns)
        assert switch.turns == [["s-live"]]
        assert await _until(lambda: not setup_reload.waits(switch.cid) and _setup_rows(switch.cid) == [])
    asyncio.run(go())


def test_a_wake_held_at_the_switch_starts_after_the_close(switch, monkeypatch):
    from core.events import input_queue, stream_pump
    from services.scheduler import delivery
    woke: list = []

    async def redeliver(chat):
        claim = input_queue.get(chat["id"]).try_claim()
        if claim is None:
            stream_pump.note_stored_wake(chat["id"])   # stored again for the next end
            return
        woke.append(list(switch.layer.closed_sessions))
        input_queue.get(chat["id"]).release(claim, rearm=False)
    monkeypatch.setattr(delivery, "_redeliver_chat", redeliver)

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        stream_pump.note_stored_wake(switch.cid)
        switch.answer_ends()
        assert await _until(lambda: woke)
        assert woke == [["s-live"]]
    asyncio.run(go())


@pytest.mark.parametrize("idle", [False, True], ids=["at-the-answers-end", "idle"])
def test_a_terminal_holding_unsent_text_keeps_its_session_and_the_claim_goes_back(switch, monkeypatch, idle):
    """The switch asks the terminal's hold with the held terminal's line as
    the notice, on the idle path too; while it holds, the claim is free again
    within a poll and the row stays; once the text is gone the session
    closes."""
    from core.events import input_queue
    from services.engines import pool_moves
    from services.remote import setup_reload
    holds = {"text": True}
    asked: list = []

    def terminal_hold(cid, notice, **_):
        asked.append((cid, notice))
        return lambda: holds["text"]
    monkeypatch.setattr(pool_moves, "terminal_hold", terminal_hold)

    async def go():
        if idle:
            switch.answer_ends()
        await chat_reload.team_account_changed(switch.agent, lends=True)
        assert asked == [(switch.cid, setup_reload.TERMINAL_HELD)]
        if not idle:
            switch.answer_ends()
        await asyncio.sleep(0.1)
        assert await _until(lambda: not input_queue.is_claimed(switch.cid))
        assert switch.layer.closed_sessions == [] and len(_setup_rows(switch.cid)) == 1
        holds["text"] = False
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
        assert await _until(lambda: _setup_rows(switch.cid) == [])
    asyncio.run(go())


def test_a_terminal_held_over_two_switches_and_a_restart_is_told_its_chat_follows_the_setting(
        switch, monkeypatch):
    """Switched on, then off, while the answer runs, then the platform
    restarts: the one waiter's hold, and the one after the restart's settle,
    tell the terminal the sentence that stays true, never a switch's line."""
    from services.engines import pool_moves
    from services.remote import setup_reload
    from services.scheduler import continue_pass
    asked: list = []

    def terminal_hold(cid, notice, **_):
        asked.append(notice)
        return lambda: True
    monkeypatch.setattr(pool_moves, "terminal_hold", terminal_hold)

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await chat_reload.team_account_changed(switch.agent, lends=False)
        await _restart(switch.cid, monkeypatch)
        await continue_pass.settle_waiters()
        assert setup_reload.waits(switch.cid)
        assert asked and set(asked) == {setup_reload.TERMINAL_HELD}
        assert [r["reason"] for r in _setup_rows(switch.cid)] == [setup_reload.TERMINAL_HELD]
    asyncio.run(go())


def test_an_away_computer_at_the_answers_end_lets_the_claim_go_and_keeps_the_wait(switch, monkeypatch):
    """Away: the claim is free again within a poll, a move of the chat still
    gets it, the row stays. A close that closed nothing (its computer dropped
    in it) is no end of the wait either. Back: the session closes before the
    message that waited goes out."""
    from core.events import input_queue
    from core.session import chat_rebuild
    from services.remote import setup_reload
    away = {"name": "Laptop"}
    monkeypatch.setattr(chat_reload, "_away_machine", lambda chat: away["name"])

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        switch.answer_ends()
        assert await _until(lambda: not input_queue.is_claimed(switch.cid))
        move = input_queue.get(switch.cid).try_claim()
        assert move is not None
        input_queue.get(switch.cid).release(move, rearm=False)
        real_close = chat_rebuild.close_chat_session

        async def dropped_in_it(chat, **kw):
            return False
        monkeypatch.setattr(chat_rebuild, "close_chat_session", dropped_in_it)
        away["name"] = ""
        await asyncio.sleep(0.2)
        assert switch.layer.closed_sessions == [] and len(_setup_rows(switch.cid)) == 1
        # Away again, then back: its return arms the queue after a grace, and
        # the waiting close is woken first.
        away["name"] = "Laptop"
        monkeypatch.setattr(chat_rebuild, "close_chat_session", real_close)
        monkeypatch.setattr(chat_move, "TURN_POLL_S", 5.0)
        await asyncio.sleep(0.2)
        away["name"] = ""
        await _queue(switch.cid)
        setup_reload.look_again(switch.cid)
        input_queue.arm(switch.cid, delay=0.5)
        assert await _until(lambda: switch.turns)
        assert switch.turns == [["s-live"]]
        assert await _until(lambda: _setup_rows(switch.cid) == [])
    asyncio.run(go())


def test_a_waiter_cancelled_while_it_holds_the_claim_gives_it_back(switch):
    from core.events import input_queue
    from services.remote import setup_reload

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        waiter, _life = setup_reload._waiters[switch.cid]
        switch.answer_ends()
        assert input_queue.is_claimed(switch.cid)     # the pump's end took it for the close
        waiter.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await waiter
        assert not input_queue.is_claimed(switch.cid)
    asyncio.run(go())


@pytest.mark.parametrize("first", ["the-command", "the-switch"])
def test_a_waiting_otodock_command_and_the_switch_in_either_order(switch, first):
    """The person's command keeps its place: the answer's end takes the claim
    for it, and it closes the old session itself before its own session is
    built. The switch's wait ends with that close, its row gone."""
    from core.events import input_queue
    from services.remote import setup_reload

    async def go():
        if first == "the-command":
            input_queue.claim_at_pump_end(switch.cid, "u-ann")
        await chat_reload.team_account_changed(switch.agent, lends=True)
        if first == "the-switch":
            input_queue.claim_at_pump_end(switch.cid, "u-ann")
        switch.answer_ends()
        token = input_queue.take_end_claim(switch.cid, "u-ann")
        assert token is not None
        await asyncio.sleep(0.1)
        assert switch.layer.closed_sessions == [] and setup_reload.waits(switch.cid)
        await chat_rebuild.close_chat_session({"id": switch.cid, "session_id": "s-live"},
                                              reason="superseded", require_idle=True, lock=False)
        input_queue.get(switch.cid).release(token, rearm=False)
        assert await _until(lambda: not setup_reload.waits(switch.cid) and _setup_rows(switch.cid) == [])
        assert switch.layer.closed_sessions == ["s-live"]
    asyncio.run(go())


def test_a_command_that_stops_waiting_leaves_the_chat_to_the_switchs_close_first(switch):
    from core.events import input_queue

    async def go():
        input_queue.claim_at_pump_end(switch.cid, "u-ann")
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await _queue(switch.cid)
        switch.answer_ends()
        input_queue.give_up_end_claim(switch.cid, "u-ann")
        assert await _until(lambda: switch.turns)
        assert switch.turns == [["s-live"]]
    asyncio.run(go())


def test_a_reload_then_the_switch_builds_one_session_on_the_new_accounts(switch):
    """No restart: one answer's end, one close, the reload's note told and
    one session started, the setup row gone."""
    from storage import database as db

    async def go():
        mark = chat_reload._mark(db.get_chat(switch.cid) or {})
        reload = asyncio.ensure_future(chat_reload._wait_and_reload(
            switch.cid, _asker(), "the Notion tool was enabled", {}, mark, None))
        await chat_reload.team_account_changed(switch.agent, lends=True)
        switch.answer_ends()
        await asyncio.wait_for(reload, 5)
        assert await chat_writer.drain(switch.cid, 5)
        assert switch.layer.closed_sessions == ["s-live"]
        assert len(switch.asked) == 1
        assert _notes(switch.cid)[-1] == ("The session was reloaded: the Notion tool was enabled.", "")
        assert await _until(lambda: _setup_rows(switch.cid) == [])
    asyncio.run(go())


def test_a_continuation_in_place_then_the_switch_closes_after_the_continued_answer(switch, monkeypatch):
    """A continuation after a limit that waits keeps the session for its
    continued answer; the close follows that answer's end, no restart."""

    async def go():
        continuing = {"on": True}
        monkeypatch.setattr(chat_reload, "continuation_waits", lambda cid: continuing["on"])
        await chat_reload.team_account_changed(switch.agent, lends=True)
        switch.answer_ends()                       # the cut answer
        await asyncio.sleep(0.1)
        assert switch.layer.closed_sessions == []
        continuing["on"] = False
        switch.answer_runs()                       # the continued answer, on the same session
        await asyncio.sleep(0.1)
        assert switch.layer.closed_sessions == []
        switch.answer_ends()
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
        assert await _until(lambda: _setup_rows(switch.cid) == [])
    asyncio.run(go())


def test_the_pools_close_after_the_switchs_is_one_close_and_the_row_goes(switch):
    """Neither replaces the other: the message that waited still goes out
    after the close, the pool's line is told, one close, the row gone."""
    from services.remote import setup_reload
    told: list = []

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await _queue(switch.cid)

        async def after():
            told.append(switch.cid)
        chat_reload.close_when_idle(switch.cid, reason="account", on_close=after)
        switch.answer_ends()
        assert await _until(lambda: switch.turns and told)
        assert switch.turns == [["s-live"]]
        assert await _until(lambda: not setup_reload.waits(switch.cid) and not chat_reload._idle_closes
                            and _setup_rows(switch.cid) == [])
        assert switch.layer.closed_sessions == ["s-live"]
    asyncio.run(go())


def test_a_chat_that_continues_delegated_work_gets_its_wait_and_is_told(switch, monkeypatch):
    from ws import wire_events as wire
    monkeypatch.setattr(chat_move, "_continues_delegated_work", lambda chat: True)

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=False)
        assert await chat_writer.drain(switch.cid, 5)
        assert _notes(switch.cid) == [(chat_reload.TEAM_OFF, wire.MOVED_ACCOUNT_CHANGED)]
        assert len(_setup_rows(switch.cid)) == 1 and switch.layer.closed_sessions == []
        switch.answer_ends()
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
    asyncio.run(go())


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "at-the-answers-end"])
def test_a_try_at_the_close_that_fails_is_tried_again(switch, monkeypatch, busy):
    """One try raises (a store or a layer error): the switch still writes the
    row and starts the waiter, and the next poll closes the session."""
    from services.remote import setup_reload
    real = chat_rebuild.close_chat_session
    tries: list = []

    async def fails_once(chat, **kw):
        tries.append(chat["id"])
        if len(tries) == 1:
            raise RuntimeError("the layer could not close it")
        return await real(chat, **kw)
    monkeypatch.setattr(chat_rebuild, "close_chat_session", fails_once)

    async def go():
        if not busy:
            switch.answer_ends()
        await chat_reload.team_account_changed(switch.agent, lends=True)
        if busy:
            switch.answer_ends()
        assert await _until(lambda: len(tries) >= 1)
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
        assert await _until(lambda: not setup_reload.waits(switch.cid) and _setup_rows(switch.cid) == [])
    asyncio.run(go())


def test_an_away_computer_gives_the_claim_back_with_no_delivery_armed(switch, monkeypatch):
    """Nothing was closed: the message that waited is not armed at every
    poll; the computer's return arms it."""
    from core.events import input_queue
    armed: list = []
    monkeypatch.setattr(chat_reload, "_away_machine", lambda chat: "Laptop")
    monkeypatch.setattr(input_queue, "arm", lambda chat_id, delay=0.0: armed.append(chat_id))

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await _queue(switch.cid)
        switch.answer_ends()
        await asyncio.sleep(0.2)
        assert await _until(lambda: not input_queue.is_claimed(switch.cid))
        assert len(_setup_rows(switch.cid)) == 1
        assert armed == [] and switch.turns == []
    asyncio.run(go())


def test_the_close_tells_the_chat_the_background_work_it_ended(switch, monkeypatch):
    from core.session import session_state
    from services.remote import setup_reload
    from tests.remote.test_chat_reload import _work_of
    from ws import wire_events as wire
    cmds, _subs = _work_of(monkeypatch, "s-live")
    cmds.register_spawn("b1", "tu-1", label="b1 - npm test", description="Run the tests")
    real = switch.layer.close_session

    async def close_forgets(sid):
        await real(sid)
        session_state.forget_gathered(sid)
    monkeypatch.setattr(switch.layer, "close_session", close_forgets)

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        switch.answer_ends()
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
        assert await _until(lambda: not setup_reload.waits(switch.cid))
        assert await chat_writer.drain(switch.cid, 5)
        assert _notes(switch.cid) == [
            (chat_reload.TEAM_ON, wire.MOVED_ACCOUNT_CHANGED),
            (f'{setup_reload.CLOSED_OVER_WORK} This ended background work: "Run the tests".',
             wire.MOVED_ACCOUNT_CHANGED)]
    asyncio.run(go())


def test_an_answer_that_ends_while_the_switch_picks_its_chats_leaves_the_chat_to_the_close(
        switch, monkeypatch):
    """The answer ends after the switch began and before its waiter exists:
    the close registered before the switch's first await takes the claim and
    the waiter takes it over, so the message that waited starts after the
    close, even when a delivery would go at once."""
    from core.events import input_queue
    from services.remote import account_closing
    monkeypatch.setattr(input_queue.arm, "__kwdefaults__", {"delay": 0.0})
    real = account_closing._sessions_to_close

    async def ends_meanwhile(*a, **kw):
        switch.answer_ends()
        await asyncio.sleep(0.1)
        return await real(*a, **kw)
    monkeypatch.setattr(account_closing, "_sessions_to_close", ends_meanwhile)

    async def go():
        await _queue(switch.cid)
        await chat_reload.team_account_changed(switch.agent, lends=True)
        assert await _until(lambda: switch.turns)
        assert switch.turns == [["s-live"]]
    asyncio.run(go())


def test_a_chat_whose_answer_ends_during_another_chats_close_waits_for_its_own(switch, monkeypatch):
    """Two chats of the switch: one idle, one whose answer starts while the
    switch picks its chats and ends while the first chat's session closes.
    Its close was registered before the first close: the message that waited
    there starts after its own close."""
    from types import SimpleNamespace

    from core.events import input_queue, stream_pump
    from services.agents import offboarding_sessions as closer
    from services.remote import account_closing
    from tests.remote.test_chat_reload import _chat
    switch.layer.alive.add("s-two")
    two = _chat(switch.agent, "u-ann", sid="s-two")
    monkeypatch.setattr(closer, "live_sessions", lambda: _live(switch, "s-live", "s-two"))
    real_pick, real_close = account_closing._sessions_to_close, switch.layer.close_session

    async def starts_meanwhile(*a, **kw):
        stream_pump._active_pumps[two] = SimpleNamespace(
            is_done=False, session_id="s-two", run_id="", source_type="dashboard", chat_id=two)
        return await real_pick(*a, **kw)

    async def ends_during_the_first_close(sid):
        if sid == "s-live":
            stream_pump._active_pumps.pop(two, None)
            input_queue.on_pump_end(two, return_upto=None, viewers=False)
        await real_close(sid)
    monkeypatch.setattr(account_closing, "_sessions_to_close", starts_meanwhile)
    monkeypatch.setattr(switch.layer, "close_session", ends_during_the_first_close)

    async def go():
        switch.answer_ends()
        await _queue(two)
        await chat_reload.team_account_changed(switch.agent, lends=True)
        assert await _until(lambda: switch.turns)
        assert switch.turns == [["s-live", "s-two"]]
    asyncio.run(go())


def test_a_call_the_answer_placed_runs_to_its_end_before_the_switchs_close(switch, monkeypatch):
    """The answer open at the switch placed a phone call that runs inside
    the chat: the call's first words wait for that answer's end and then get
    the chat, on the session the call was placed from; the close follows
    the call's end."""
    from services.phone import in_session_calls
    from services.remote import setup_reload
    from ws import phone_attach
    in_session_calls.reset()
    phone_attach.reset()
    grant = in_session_calls.mint(session_id="s-live", chat_id=switch.cid, agent=switch.agent,
                                  user_sub="u-ann")
    assert in_session_calls.claim(grant, agent=switch.agent, session_id="s-live") is not None
    heard: list = []

    async def send(frame):
        heard.append(frame)
    attach = phone_attach.CallAttach(grant=grant, chat_id=switch.cid, session_id="s-live",
                                     agent=switch.agent, sub="u-ann", number="", layer=switch.layer,
                                     send=send)
    phone_attach._attaches[switch.cid] = attach

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await phone_attach.utterance(attach, {"prompt": "the opening", "turn": 1, "system": True})
        await asyncio.sleep(0.2)                       # its first words wait for the answer's end
        assert switch.layer.messages == []
        switch.answer_ends()
        assert await _until(lambda: switch.layer.messages)
        assert [m[0] for m in switch.layer.messages] == ["s-live"]
        assert switch.layer.closed_sessions == [] and not attach.dead
        await phone_attach.utterance(attach, {"prompt": "[The call ended]", "turn": 2, "system": True,
                                              "resume": True})
        phone_attach.end(attach)
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
        assert len(switch.layer.messages) == 2 and not attach.dead
        assert await _until(lambda: not setup_reload.waits(switch.cid))
    try:
        asyncio.run(go())
    finally:
        in_session_calls.reset()
        phone_attach.reset()


@pytest.mark.parametrize("ttl", [120.0, 0.0], ids=["dialling", "never-attached"])
def test_a_call_still_dialling_holds_the_close_until_its_grant_runs_out(switch, monkeypatch, ttl):
    """The answer placed the call and ended before the call attached: the
    close waits for the call while its grant lives, and not after."""
    from services.phone import in_session_calls
    in_session_calls.reset()
    monkeypatch.setattr(in_session_calls, "GRANT_TTL_S", ttl)
    in_session_calls.mint(session_id="s-live", chat_id=switch.cid, agent=switch.agent, user_sub="u-ann")

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        switch.answer_ends()
        if ttl:
            await asyncio.sleep(0.2)
            assert switch.layer.closed_sessions == []
        else:
            assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
    try:
        asyncio.run(go())
    finally:
        in_session_calls.reset()


def test_a_session_whose_computer_was_away_at_the_switch_is_closed_when_it_is_back(switch, monkeypatch):
    """The platform holds no session for the chat (its computer is away, or
    has not reported since a restart): the switch still writes its wait and
    arms its waiter, the computer's report of the idle session does not take
    it back, and the wait ends with that session."""
    from auth.path_policy import SecurityContext
    from core import placement
    from core.session import session_state
    from services.remote import setup_reload
    from services.scheduler import run_readopt, run_recovery
    from storage import database as db
    from tests.remote.test_chat_reload import _chat
    away = _chat(switch.agent, "u-ann", sid="s-away", pin="m-away")
    session_state.set_session_security("s-away", SecurityContext(
        role="manager", username=db.get_username_by_sub("u-ann") or "u-ann", agent=switch.agent,
        is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, machine_id="m-away")))
    session_state._record_session_use("s-away", client_type="dashboard", agent=switch.agent)
    monkeypatch.setattr(chat_reload, "_away_machine", lambda chat: "Laptop" if chat["id"] == away else "")

    async def go():
        try:
            await chat_reload.team_account_changed(switch.agent, lends=True)
            assert setup_reload.waits(away) and [setup_reload._Life.from_target(r["target"]).session_id
                                                 for r in _setup_rows(away)] == ["s-away"]
            assert run_recovery.lost_standing("m-away", {"s-away": {}}, starts=False) == {
                "s-away": run_readopt.LOST_SETUP}
            session_state.cleanup_session_permission_state("s-away")    # its report declined it
            # Its return wakes the waiting close, which may sit in its pause
            # between two looks (``AWAY_LOOK_S``).
            setup_reload.look_again(away)
            assert await _until(lambda: not setup_reload.waits(away) and _setup_rows(away) == [])
        finally:
            session_state.cleanup_session_permission_state("s-away")
    asyncio.run(go())


async def _restart(cid, monkeypatch):
    """The platform's stop cuts the switch's waiter: its row stays for the boot."""
    from core import drain
    from services.remote import setup_reload
    task, _life = setup_reload._waiters.pop(cid)
    with monkeypatch.context() as m:
        m.setattr(drain, "stopping", lambda: True)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def test_a_reload_refused_at_its_end_then_a_restart_keeps_the_setup_wait(switch, monkeypatch):
    """Two waits in one chat: the reload's row goes with its refusal, the
    switch's stays, and the boot's settle arms it again while its session
    runs."""
    from services.remote import setup_reload
    from services.scheduler import continue_pass
    from storage.chat import pending_rebuilds

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        pending_rebuilds.save(switch.cid, pending_rebuilds.RELOAD, person="u-ann", wait_s=600)
        pending_rebuilds.clear(switch.cid, pending_rebuilds.RELOAD)   # the refused reload's end
        assert len(_setup_rows(switch.cid)) == 1
        await _restart(switch.cid, monkeypatch)
        await continue_pass.settle_waiters()
        assert setup_reload.waits(switch.cid) and len(_setup_rows(switch.cid)) == 1
        switch.answer_ends()
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
    asyncio.run(go())


def test_a_session_taken_back_with_its_answer_running_closes_after_it(switch, monkeypatch):
    """A computer's report with the answer still running: the answer is not
    stopped, and the switch's close that waits for that session follows it."""
    from services.remote import setup_reload

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await _restart(switch.cid, monkeypatch)
        await setup_reload.taken_back(switch.cid, "s-live")
        await asyncio.sleep(0.1)
        assert switch.layer.closed_sessions == [] and setup_reload.waits(switch.cid)
        switch.answer_ends()
        assert await _until(lambda: switch.layer.closed_sessions == ["s-live"])
    asyncio.run(go())


@pytest.mark.parametrize("path", ["the-cut-turn", "the-continue-pass"])
def test_the_switchs_row_is_settled_with_the_chats_cut_turn(switch, monkeypatch, path):
    """The cut turn's record settles both of the chat's rows: its machine
    kept the session, so the close waits again; the pass continues the chat
    on a start of now, which ends the wait."""
    from services.remote import setup_reload
    from services.scheduler import continue_pass, cut_turns

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await _restart(switch.cid, monkeypatch)
        if path == "the-cut-turn":
            await cut_turns._settle_waiter(switch.cid, lives_on=True)
            assert setup_reload.waits(switch.cid) and len(_setup_rows(switch.cid)) == 1
        else:
            await continue_pass._settle_waiter({"chat_id": switch.cid}, continued=True)
            assert not setup_reload.waits(switch.cid) and _setup_rows(switch.cid) == []
    asyncio.run(go())


def test_a_waiter_that_ends_clears_only_its_own_row(switch, monkeypatch):
    """The chat moved on to another session and a second switch waits for
    that one: the first waiter's end leaves the second's row."""
    from types import SimpleNamespace

    from core.events import stream_pump
    from services.agents import offboarding_sessions as closer
    from services.remote import setup_reload
    from storage import database as db

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        switch.layer.alive.add("s-new")
        db.update_chat(switch.cid, session_id="s-new")
        stream_pump._active_pumps[switch.cid] = SimpleNamespace(
            is_done=False, session_id="s-new", run_id="", source_type="dashboard", chat_id=switch.cid)
        monkeypatch.setattr(closer, "live_sessions", lambda: _live(switch, "s-new"))
        await chat_reload.team_account_changed(switch.agent, lends=False)
        await asyncio.sleep(0.2)
        assert [setup_reload._Life.from_target(r["target"]).session_id
                for r in _setup_rows(switch.cid)] == ["s-new"]
        assert setup_reload.waits(switch.cid)
    asyncio.run(go())


def test_the_switch_notes_its_change_before_its_first_close(switch, monkeypatch):
    """A build that read before the switch is refused its start from the
    switch's first step on, before any of its closes."""
    import time

    from core.session import session_state
    from services.remote import account_closing
    session_state.note_built_agent_accounts("s-raced", switch.agent, (), read_at=time.monotonic())
    seen: list = []
    real = account_closing._sessions_to_close

    async def picks(*a, **kw):
        seen.append(session_state.built_before_change("s-raced"))
        return await real(*a, **kw)
    monkeypatch.setattr(account_closing, "_sessions_to_close", picks)
    try:
        asyncio.run(chat_reload.team_account_changed(switch.agent, lends=True))
        assert seen == [True]
    finally:
        session_state._setup_changes.pop(switch.agent, None)
        session_state.drop_waiting_build("s-raced")


def test_the_switch_notes_its_time_so_a_start_that_read_before_it_is_refused(world, monkeypatch):  # noqa: F811
    import time

    from core.session import session_state
    from services.agents import offboarding_sessions as closer
    monkeypatch.setattr(closer, "live_sessions", lambda: [])
    session_state.note_built_agent_accounts("s-raced", world.agent, (), read_at=time.monotonic())
    asyncio.run(chat_reload.team_account_changed(world.agent, lends=None))
    session_state.note_built_agent_accounts("s-after", world.agent, (), read_at=time.monotonic())
    try:
        with pytest.raises(session_state.StaleBuild) as refused:
            session_state.refuse_stale("s-raced", "dashboard")
        assert str(refused.value) == session_state.STALE_START
        session_state.refuse_stale("s-after", "dashboard")
    finally:
        session_state._setup_changes.pop(world.agent, None)
        for sid in ("s-raced", "s-after"):
            session_state.drop_waiting_build(sid)


# -- the chat's real producer ------------------------------------------------------------

def _producer_world(monkeypatch, **agent):
    """The real dashboard handler and producer on a fake engine whose first
    turn waits for ``gate``; each engine turn is recorded with the sessions
    closed and the starts made before it. ``agent``: the agent's row
    (``create_agent``'s words)."""
    from core import drain
    from core.events import input_queue
    from core.events.common_events import DONE, TEXT, CommonEvent
    from tests.fixtures.ws_dashboard_harness import (
        FakeExecutionLayer,
        make_test_agent,
        set_username,
        stub_dashboard_seams,
    )
    input_queue._registry.clear()
    monkeypatch.setattr(drain, "_stopping", False)
    monkeypatch.setattr(input_queue, "VIEWER_GRACE_S", 0.2)
    monkeypatch.setattr(input_queue, "_end_closes", {})
    monkeypatch.setattr(input_queue, "_end_claims", {})
    from services.remote import setup_reload
    monkeypatch.setattr(setup_reload, "_waiters", {})
    gate, sent = asyncio.Event(), []
    layer = FakeExecutionLayer()

    def turn(sid, prompt):
        sent.append((prompt, sid, list(layer.closed_sessions), len(layer.started)))

        async def gen():
            yield CommonEvent(type=TEXT, data={"content": f"t{len(sent)}"})
            if len(sent) == 1:
                await gate.wait()
            yield CommonEvent(type=DONE, data={})
        return gen()
    layer.turn_events = turn
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent(**agent)
    set_username("user-admin", "admin")
    return layer, gate, sent, slug


def _switch_finds(monkeypatch, slug, sid):
    from services.agents import offboarding_sessions as closer
    monkeypatch.setattr(closer, "live_sessions", lambda: [
        closer.Live(sid, slug, closer.POOL, "admin", "user-admin", "user-admin")])


def test_what_arrives_during_the_answer_starts_after_the_switchs_close(temp_db, monkeypatch):
    """The real producer: a switch during the engine's first turn, then a
    typed message, an artifact's press and a prompt queued on the pump.
    None goes into the old session: the pump ends, the close is made, and
    each starts on the session built after it."""
    from core.events import stream_pump
    from storage import database as task_store
    from tests.fixtures.ws_dashboard_harness import (
        dashboard_connection,
        drain_startup,
        run_ws_scenario,
        session_cookie,
        warm_new_chat,
    )
    layer, gate, sent, slug = _producer_world(monkeypatch)

    async def frame(ws, kind):
        while (f := await ws.next_frame(5.0)).get("type") != kind:
            pass
        return f

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, sid = await warm_new_chat(ws, layer, slug)
            started = len(layer.started)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            assert await _until(lambda: len(sent) == 1)
            _switch_finds(monkeypatch, slug, sid)
            await chat_reload.team_account_changed(slug, lends=True)
            assert layer.closed_sessions == []                  # the answer runs on
            ws.client_send({"type": "chat", "text": "one more", "chat_id": chat_id, "queue_id": "q-1"})
            await frame(ws, "queued")
            task_store.create_media_token("ui-tok-1", "/nowhere/poll.html", media_kind="ui", chat_id=chat_id)
            ws.client_send({"type": "artifact_interaction", "chat_id": chat_id, "token": "ui-tok-1",
                            "title": "Poll", "payload": {"vote": 1}})
            assert (await frame(ws, "artifact_ack"))["status"] == "queued"
            stream_pump._active_pumps[chat_id].system_queue.append("a result arrived")
            gate.set()
            later = ("one more", '"vote":1', "a result arrived")
            # The state the next lines read, bounded by the scenario's own 30 s.
            assert await _until(lambda: all(any(t in s[0] for s in sent[1:]) for t in later), 25.0), sent
            assert [s[0] for s in sent[:1]] == ["start"]
            for prompt, on, closed, starts in sent[1:]:
                assert closed == [sid] and starts > started, (prompt, on, closed, starts)
    run_ws_scenario(scenario, timeout=30.0)


def test_a_message_typed_while_the_close_waits_is_not_steered_into_the_answer(temp_db, monkeypatch):
    """An engine that takes a steer and a graceful stop: while a switch's
    close waits for the answer, a typed message neither goes into the answer
    nor ends it early; it waits in the chat's queue for the answer's end and
    starts the session built after the close."""
    from tests.fixtures.ws_dashboard_harness import (
        dashboard_connection,
        drain_startup,
        run_ws_scenario,
        session_cookie,
        warm_new_chat,
    )
    layer, gate, sent, slug = _producer_world(monkeypatch)
    layer.steer_accepts = layer.interrupt_for_queued_accepts = True

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            assert await _until(lambda: len(sent) == 1)
            _switch_finds(monkeypatch, slug, sid)
            await chat_reload.team_account_changed(slug, lends=True)
            ws.client_send({"type": "chat", "text": "one more", "chat_id": chat_id, "queue_id": "q-1"})
            while (await ws.next_frame(5.0)).get("type") != "queued":
                pass
            await asyncio.sleep(0.2)
            assert layer.steered == [] and layer.queued_interrupts == []
            gate.set()
            assert await _until(lambda: len(sent) == 2, 25.0), sent
            assert sent[1][0].endswith("one more") and sent[1][2] == [sid]
    run_ws_scenario(scenario, timeout=30.0)


@pytest.mark.parametrize("case", ["viewed", "unviewed", "self-hosted"])
def test_a_message_waiting_at_a_switch_on_a_paused_agent_goes_back_once_after_the_close(
        temp_db, monkeypatch, case):
    """The real producer: a switch during the engine's first turn, a message
    typed then, and the agent paused on the plan before the answer ends,
    with the page open or closed by then. The switch's close is made first.
    The message then meets the gate: on a hosted install the pause refuses
    it, it goes back to its author once with the pause's sentence on its
    card, nothing tries it again and no session starts. Self-hosted, a pause
    the rows carry answers nothing: the message starts on the session built
    after the close."""
    import config
    from auth import license
    from core.events import input_queue
    from storage.agents import agent_store
    from tests.fixtures.ws_dashboard_harness import (
        dashboard_connection,
        drain_startup,
        run_ws_scenario,
        session_cookie,
        warm_new_chat,
    )
    from tests.session.test_taken_messages import _cards
    hosted = case != "self-hosted"
    layer, gate, sent, slug = _producer_world(monkeypatch)
    if case == "unviewed":
        # The harness's closed socket keeps no cookie to read again: the
        # person's sign-in still holds.
        from ws.dashboard import DashboardConnection
        monkeypatch.setattr(DashboardConnection, "_revalidate_session", lambda self: True)
    delivered: list = []
    deliver = input_queue.deliver

    async def _counted(chat_id):
        delivered.append(chat_id)
        return await deliver(chat_id)
    monkeypatch.setattr(input_queue, "deliver", _counted)

    async def after(chat_id, sid, started):
        if not hosted:
            assert await _until(lambda: len(sent) == 2, 25.0), sent
            assert sent[1][0].endswith("one more") and sent[1][2] == [sid] and sent[1][3] > started
            assert _cards(chat_id) == []
            return
        assert await _until(lambda: [(c["message"], c.get("why")) for c in _cards(chat_id)] == [
            ("one more", license.AGENT_PAUSED)], 25.0)
        await asyncio.sleep(0.5)
        tries = len(delivered)
        await asyncio.sleep(1.0)
        assert len(delivered) == tries, delivered
        assert [(c["message"], c.get("why")) for c in _cards(chat_id)] == [
            ("one more", license.AGENT_PAUSED)]
        # Only the old session was closed (the fake keeps owning a closed
        # session, which a real close drops, so its waiter may close it once
        # more), and none started.
        assert layer.closed_sessions[:1] == [sid] and set(layer.closed_sessions) == {sid}
        assert len(sent) == 1 and len(layer.started) == started
        assert (await input_queue.loaded(chat_id)).items == []

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, sid = await warm_new_chat(ws, layer, slug)
            started = len(layer.started)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            assert await _until(lambda: len(sent) == 1)
            _switch_finds(monkeypatch, slug, sid)
            await chat_reload.team_account_changed(slug, lends=True)
            ws.client_send({"type": "chat", "text": "one more", "chat_id": chat_id, "queue_id": "q-1"})
            while (await ws.next_frame(5.0)).get("type") != "queued":
                pass
            monkeypatch.setattr(config, "OTODOCK_CLOUD", hosted)
            with agent_store._paused_lock:
                agent_store.store_paused({slug})
            if case != "unviewed":
                gate.set()
                await after(chat_id, sid, started)
                return
        gate.set()
        await after(chat_id, sid, started)
    try:
        run_ws_scenario(scenario, timeout=30.0)
    finally:
        with agent_store._paused_lock:
            agent_store.store_paused(())


def test_a_message_waits_while_a_call_keeps_the_session_and_starts_after_the_close(switch, monkeypatch):
    """The answer open at the switch placed a call that still dials when the
    answer ends: the message that waited behind the answer is not answered
    by the old session meanwhile. Once the call is over, the close comes
    first and the message starts a session built after it."""
    from services.phone import in_session_calls
    in_session_calls.reset()
    monkeypatch.setattr(in_session_calls, "GRANT_TTL_S", 120.0)
    monkeypatch.setattr(chat_move, "TURN_POLL_S", 0.05)
    in_session_calls.mint(session_id="s-live", chat_id=switch.cid, agent=switch.agent, user_sub="u-ann")

    async def go():
        await chat_reload.team_account_changed(switch.agent, lends=True)
        await _queue(switch.cid)
        switch.answer_ends()
        await asyncio.sleep(0.4)
        assert switch.turns == [] and switch.layer.closed_sessions == []
        in_session_calls.reset()
        assert await _until(lambda: switch.turns)
        assert switch.turns == [["s-live"]]
    try:
        asyncio.run(go())
    finally:
        in_session_calls.reset()


def _on_a_computer(switch, sid, machine, **chat_fields):
    """A chat whose session ``sid`` a computer ``machine`` keeps and nothing
    on the platform holds (away, or not reported since a restart)."""
    from auth.path_policy import SecurityContext
    from core import placement
    from core.session import session_state
    from storage import database as db
    from tests.remote.test_chat_reload import _chat
    cid = _chat(switch.agent, "u-ann", sid=sid, pin=machine, **chat_fields)
    session_state.set_session_security(sid, SecurityContext(
        role="manager", username=db.get_username_by_sub("u-ann") or "u-ann", agent=switch.agent,
        is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, machine_id=machine)))
    return cid


def test_a_workers_session_a_restart_found_keeps_its_accounts_at_the_switch(switch, monkeypatch):
    """After a restart, a session a computer keeps for a chat that continues
    delegated work has no kind on record: the switch neither closes it nor
    waits for it, while a person's own chat on that computer waits."""
    from core.session import session_state
    from services.remote import setup_reload
    worker = _on_a_computer(switch, "s-worker", "m-away", parent_chat_id=switch.cid)
    own = _on_a_computer(switch, "s-own", "m-away")
    monkeypatch.setattr(chat_reload, "_away_machine", lambda chat: "Laptop" if chat["id"] in (worker, own) else "")

    async def go():
        try:
            await chat_reload.team_account_changed(switch.agent, lends=True)
            assert setup_reload.waits(own) and not setup_reload.waits(worker)
            assert _setup_rows(worker) == [] and "s-worker" not in switch.layer.closed_sessions
        finally:
            for sid in ("s-worker", "s-own"):
                session_state.cleanup_session_permission_state(sid)
    asyncio.run(go())


def test_a_close_whose_computer_is_away_waits_for_its_return_not_the_poll(switch, monkeypatch):
    """The close finds the chat's computer away: it does not look again at
    every poll, and the computer's return wakes it at once."""
    from core.session import session_state
    from services.remote import setup_reload
    away = _on_a_computer(switch, "s-away", "m-away")
    looked: list[str] = []

    def away_machine(chat):
        if chat["id"] != away:
            return ""
        looked.append(chat["id"])
        return "Laptop"
    monkeypatch.setattr(chat_reload, "_away_machine", away_machine)
    monkeypatch.setattr(chat_move, "TURN_POLL_S", 0.05)

    async def go():
        try:
            await chat_reload.team_account_changed(switch.agent, lends=True)
            assert await _until(lambda: looked)
            await asyncio.sleep(0.5)
            seen = len(looked)
            assert seen <= 2 and setup_reload.waits(away)
            setup_reload.look_again_on("m-other")
            await asyncio.sleep(0.2)
            assert len(looked) == seen
            setup_reload.look_again(away)
            assert await _until(lambda: len(looked) > seen, 1.0)
        finally:
            session_state.cleanup_session_permission_state("s-away")
    asyncio.run(go())
