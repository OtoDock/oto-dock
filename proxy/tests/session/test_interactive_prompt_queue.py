"""Server-prompt injection queue on InteractiveSession (delegate results …).

Exercises the quiescence gates one by one against sessions on a stand-in PTY
that prints back what it reads (``tests/_terminal.py``, same harness as
test_interactive_session.py): a queued prompt is injected ONLY when the CLI
is idle — turn closed (transcript-derived), composer clean, output quiet, no
pending cold-submit / permission — and close() hands undelivered items back
to the delivery ladder with the PTY/WS rungs excluded.

Run individually (conftest DB-pool gotcha):
    venv/bin/python -m pytest tests/session/test_interactive_prompt_queue.py -q
"""
import asyncio
import time

import pytest
import pytest_asyncio

import config  # noqa: F401  (ensures conftest path/env setup ran)
from core import concurrency
from core.session import interactive_queue, interactive_session as isess
from core.session.session_delivery import DeliveryOutcome
from tests._terminal import close_all, register


async def _register(session_id, *, chat_id="chat-q"):
    return await register(
        session_id=session_id, chat_id=chat_id, agent_name="agent",
    )


def _make_idle(s):
    """Force the session into the injectable state: ready, mature, quiet."""
    s._mark_ready()
    s.created_at = time.monotonic() - 60          # past MIN_TURN_S
    s.last_activity = time.monotonic() - 10       # output quiet
    s._cancel_deferred_submit()                   # _mark_ready flush may arm it


async def _settle_echo(s):
    """Let pending PTY echo land, then re-open the quiet + submit gates —
    the echo of a prior write counts as output activity (correctly resets
    the quiet clock in production; here we fast-forward past it), and a first
    submit legitimately arms the deferred Enter (cancel it so each test
    isolates ITS gate)."""
    await asyncio.sleep(0.3)
    s._cancel_deferred_submit()
    s.last_activity = time.monotonic() - 10


async def _drain_and_settle(s):
    await s._try_drain_prompt_queue()
    await asyncio.sleep(0.25)                     # let the PTY echo


@pytest_asyncio.fixture(autouse=True)
async def _clean_registry():
    concurrency.init()
    isess._lock = None
    isess._sessions.clear()
    concurrency._sessions.clear()
    concurrency._session_added_at.clear()
    real_live = concurrency._live_available_mb
    concurrency._live_available_mb = lambda: 32768
    yield
    concurrency._live_available_mb = real_live
    await close_all(reason="test-teardown")
    isess._sessions.clear()
    concurrency._sessions.clear()
    concurrency._session_added_at.clear()


@pytest.mark.asyncio
class TestPromptQueueGates:
    async def test_injects_when_idle(self):
        s = await _register("sid-inj")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        item = s.queue_prompt("run the report", "delegate_result")
        assert item and item["text"] == "run the report"
        await _drain_and_settle(s)
        assert b"run the report" in bytes(received)   # pasted into the PTY
        assert s._turn_open is True                    # injection opened a turn
        assert not s._prompt_queue

    async def test_turn_open_holds_until_end_turn(self):
        s = await _register("sid-open")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        s.queue_prompt("held prompt", "delegate_result")
        await _drain_and_settle(s)
        assert b"held prompt" not in bytes(received)
        assert len(s._prompt_queue) == 1
        # The turn closes (tailer end_turn) → the drain fires and injects.
        s._apply_turn_signal("end_turn")
        s.last_activity = time.monotonic() - 10
        await _drain_and_settle(s)
        assert b"held prompt" in bytes(received)

    async def test_one_item_per_turn(self):
        s = await _register("sid-fifo")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s.queue_prompt("first item", "delegate_result")
        s.queue_prompt("second item", "delegate_result")
        await _drain_and_settle(s)
        assert b"first item" in bytes(received)
        assert b"second item" not in bytes(received)   # waits for the turn to close
        assert len(s._prompt_queue) == 1
        s._apply_turn_signal("end_turn")
        await _settle_echo(s)                          # injection #1's echo + Enter
        await _drain_and_settle(s)
        assert b"second item" in bytes(received)

    async def test_composer_dirty_holds_submit_clears(self):
        s = await _register("sid-dirty")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s.write_input(b"partial user tex")             # typing, no CR
        assert s._composer_dirty is True
        s.queue_prompt("blocked by composer", "delegate_result")
        s.last_activity = time.monotonic() - 10        # quiet, but still dirty
        await _drain_and_settle(s)
        assert b"blocked by composer" not in bytes(received)
        # The user submits → composer clears → next drain injects (after the
        # submit's own echo + deferred Enter settle, which legitimately hold).
        s.write_input(b"t\r")
        assert s._composer_dirty is False
        await _settle_echo(s)
        await _drain_and_settle(s)
        assert b"blocked by composer" in bytes(received)

    async def test_replies_and_mouse_do_not_dirty(self):
        s = await _register("sid-replies")
        _make_idle(s)
        s.write_input(b"\x1b[<35;70;68M")              # SGR mouse move
        assert s._composer_dirty is False
        s.write_input(b"\x1b[27;5R")                   # CPR reply (stripped whole)
        assert s._composer_dirty is False
        s.write_input(b"\x1b[?1;2c")                   # Primary DA reply
        assert s._composer_dirty is False

    async def test_ctrl_c_clears_dirty(self):
        s = await _register("sid-ctrlc")
        _make_idle(s)
        s.write_input(b"abandoned draft")
        assert s._composer_dirty is True
        s.write_input(b"\x03")
        assert s._composer_dirty is False

    async def test_stale_dirty_expires_and_injects(self):
        # Wheel scroll on a TUI alt-screen arrives as arrow keys — "typing"
        # with no Enter ever coming. Without the TTL this wedged queued
        # delegate results forever.
        s = await _register("sid-dirty-ttl")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s.write_input(b"\x1b[A\x1b[A")
        assert s._composer_dirty is True
        s.queue_prompt("after ttl", "delegate_result")
        s.last_activity = time.monotonic() - 10
        await _drain_and_settle(s)
        assert b"after ttl" not in bytes(received)     # fresh dirty holds
        await _settle_echo(s)                          # scroll echo ≠ quiet reset here
        s._composer_dirty_at = time.monotonic() - 200  # past the 180s TTL
        await _drain_and_settle(s)
        assert b"after ttl" in bytes(received)

    async def test_cold_submit_pending_holds(self):
        s = await _register("sid-cold")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        # A pending cold-submit Enter (the user's first prompt in flight) —
        # injecting now would cancel it and merge the prompts.
        s._submit_settle_handle = s._loop.call_later(60, lambda: None)
        s.queue_prompt("too early", "delegate_result")
        await _drain_and_settle(s)
        assert b"too early" not in bytes(received)
        s._cancel_deferred_submit()
        await _drain_and_settle(s)
        assert b"too early" in bytes(received)

    async def test_pending_permission_holds(self):
        from core.session.session_state import _session_permission_requests
        s = await _register("sid-perm")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        _session_permission_requests["sid-perm"] = {"req-1"}
        try:
            s.queue_prompt("would answer the dialog", "delegate_result")
            await _drain_and_settle(s)
            assert b"would answer the dialog" not in bytes(received)
        finally:
            _session_permission_requests.pop("sid-perm", None)
        await _drain_and_settle(s)
        assert b"would answer the dialog" in bytes(received)

    async def test_otodock_attached_holds_proxy_side(self):
        s = await _register("sid-otodock")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s.otodock_attached = True
        s.queue_prompt("terminal owned", "delegate_result")
        await _drain_and_settle(s)
        assert b"terminal owned" not in bytes(received)
        # The local terminal detaches → the proxy path takes over the queue.
        s.otodock_attached = False
        await _drain_and_settle(s)
        assert b"terminal owned" in bytes(received)

    async def test_queue_prompt_on_closed_session_returns_none(self):
        s = await _register("sid-deadq")
        await s.close()
        assert s.queue_prompt("late", "delegate_result") is None

    async def test_turn_close_kicks_queue_without_backstop(self, monkeypatch):
        # A queued prompt lands right after the turn closes (the turn-end
        # effects schedule a drain past the quiet window) — NOT on the 5s
        # backstop cadence. Backstop pushed out of reach to prove the kick
        # is what delivers.
        monkeypatch.setattr(interactive_queue, "_INJECT_QUIET_S", 0.05)
        monkeypatch.setattr(interactive_queue, "_INJECT_BACKSTOP_S", 60.0)
        s = await _register("sid-kick")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        s.queue_prompt("kicked prompt", "delegate_result")
        await asyncio.sleep(0.1)
        assert b"kicked prompt" not in bytes(received)  # held by the open turn
        s.last_activity = time.monotonic() - 10
        s._apply_turn_signal("end_turn")
        await asyncio.sleep(0.6)
        assert b"kicked prompt" in bytes(received)


@pytest.mark.asyncio
class TestWhoTypedTheTerminalsTurn:
    """A terminal names the person who sent a line into it since the
    platform last typed into it: a chat lane its turn delegates is attended
    only by them."""

    async def test_a_line_its_person_sends_names_them_and_a_wake_after_it_names_nobody(self):
        s = await register(session_id="sid-typist", chat_id="chat-typist", agent_name="agent")
        _make_idle(s)
        assert s.typed_by == ""
        s.deliver_dashboard_input(b"look at the log", sender_sub="user-ana")
        assert s.typed_by == ""                        # a draft, no Enter yet
        s.deliver_dashboard_input(b"\r", sender_sub="user-ana")
        assert s.typed_by == "user-ana"
        await _settle_echo(s)
        s._apply_turn_signal("end_turn")
        s.last_activity = time.monotonic() - 10
        s.queue_prompt("a worker's result", "delegate_result")
        await _drain_and_settle(s)
        assert not s._prompt_queue and s.typed_by == ""

    async def test_a_result_steered_into_the_persons_open_turn_leaves_it_theirs(self):
        s = await register(session_id="sid-steer-typist", chat_id="chat-steer-typist",
                           agent_name="agent")
        _make_idle(s)
        s.deliver_dashboard_input(b"go through the logs\r", sender_sub="user-ana")
        assert s.typed_by == "user-ana"
        await _settle_echo(s)
        s._turn_open = True
        s.queue_prompt("a worker's result", "delegate_result", steer=True)
        await _drain_and_settle(s)
        assert not s._prompt_queue and s.typed_by == "user-ana"

    async def test_a_persons_first_message_names_the_sessions_person(self):
        s = await register(session_id="sid-first", chat_id="chat-first", agent_name="agent",
                           user_sub="user-ben")
        s.submit_prompt("hello there", typed=True)
        assert s.typed_by == "user-ben"


@pytest.mark.asyncio
class TestCloseHandback:
    async def test_close_hands_pending_back_without_pty_ws(self, monkeypatch):
        calls = []
        outcomes = []

        async def _fake_deliver(chat_id, text, **kw):
            calls.append({"chat_id": chat_id, "text": text, **kw})
            return DeliveryOutcome("pump", chat_id=chat_id)

        from core.session import session_delivery
        monkeypatch.setattr(session_delivery, "deliver_prompt", _fake_deliver)

        s = await _register("sid-handback", chat_id="chat-hb")
        s._turn_open = True                            # never injectable
        s.queue_prompt(
            "undelivered result", "delegate_result",
            chat_id="chat-hb", agent="pa", role="manager", hops=0,
            on_outcome=outcomes.append,
        )
        await s.close()
        await asyncio.sleep(0.1)                       # handback task runs

        assert len(calls) == 1
        call = calls[0]
        assert call["chat_id"] == "chat-hb"
        assert call["text"] == "undelivered result"
        assert call["allow_pty"] is False and call["allow_ws"] is False
        assert call["hops"] == 1
        assert outcomes and outcomes[0].path == "pump"  # on_outcome completed
        assert not s._prompt_queue

    async def test_a_prompt_its_machine_may_have_typed_is_not_handed_back(self, monkeypatch):
        """The close comes while the machine types the head prompt into an
        attached terminal: that one may be in the terminal already, so only
        the others go back to the ladder, and nothing runs twice."""
        calls = []

        async def _fake_deliver(chat_id, text, **kw):
            calls.append(text)
            return DeliveryOutcome("pump", chat_id=chat_id)

        from core.session import session_delivery
        monkeypatch.setattr(session_delivery, "deliver_prompt", _fake_deliver)
        s = await _register("sid-typing", chat_id="chat-typing")
        s._turn_open = True
        head = s.queue_prompt("the result", "delegate_result", chat_id="chat-typing", hops=0)
        s.queue_prompt("the next one", "delegate_result", chat_id="chat-typing", hops=0)
        s._satellite_inject = {"inject_id": "inj-1", "sent_at": time.monotonic(), "item": head}
        await s.close()
        await asyncio.sleep(0.1)
        assert calls == ["the next one"]

    async def test_a_prompt_a_gate_holds_for_good_leaves_the_session_to_the_reaper(
            self, monkeypatch):
        """A gate that never clears (a draft left in the input box with no
        time on it) holds the prompt, never the session: queueing it and the
        backstop's tries are no activity, so the idle reaper's close takes
        the session and hands the prompt back once."""
        calls = []

        async def _fake_deliver(chat_id, text, **kw):
            calls.append(text)
            return DeliveryOutcome("pump", chat_id=chat_id)

        from core.session import session_delivery
        monkeypatch.setattr(session_delivery, "deliver_prompt", _fake_deliver)
        s = await _register("sid-starve", chat_id="chat-starve")
        _make_idle(s)
        s._composer_dirty, s._composer_dirty_at = True, 0.0
        idle_before = s.idle_seconds
        s.queue_prompt("a held result", "delegate_result", chat_id="chat-starve", hops=0)
        for _ in range(3):
            await s._try_drain_prompt_queue()
        assert len(s._prompt_queue) == 1 and s._last_held_reason == "composer_dirty"
        assert s.idle_seconds >= idle_before
        await s.close(reason="idle")
        await asyncio.sleep(0.1)
        assert calls == ["a held result"]

    async def test_handback_hops_cap_drops_item(self, monkeypatch):
        calls = []

        async def _fake_deliver(chat_id, text, **kw):
            calls.append(text)
            return DeliveryOutcome("none")

        from core.session import session_delivery
        monkeypatch.setattr(session_delivery, "deliver_prompt", _fake_deliver)

        s = await _register("sid-hops", chat_id="chat-hops")
        s._turn_open = True
        s.queue_prompt("looping item", "delegate_result", chat_id="chat-hops", hops=2)
        await s.close()
        await asyncio.sleep(0.1)
        assert calls == []                             # dropped at the cap


@pytest.mark.asyncio
async def test_close_session_drop_queued_hands_nothing_back(monkeypatch):
    """The offboarding closer ends a session through the public argument:
    its queued server prompts are dropped, never handed back to the ladder."""
    calls = []

    async def _fake_deliver(chat_id, text, **kw):
        calls.append(text)
        return DeliveryOutcome("pump", chat_id=chat_id)

    from core.session import session_delivery
    monkeypatch.setattr(session_delivery, "deliver_prompt", _fake_deliver)

    s = await _register("sid-dropq", chat_id="chat-dropq")
    s._turn_open = True
    s.queue_prompt("queued result", "delegate_result", chat_id="chat-dropq", hops=0)
    assert await isess.close_session("sid-dropq", reason="offboarded", drop_queued=True)
    await asyncio.sleep(0.1)
    assert calls == []
    assert not s._prompt_queue


@pytest.mark.asyncio
class TestTheStopsGiveBack:
    """The platform stops and does not close a terminal (one left open on its
    computer, one whose close the stop's bound cut): what its queue holds
    goes back to the store, never to another rung, and it takes nothing
    more. A stored wake's replay goes back as it was, a hook hears "none", a
    person's held message gets its row, and a lane's steer is its run's."""

    @staticmethod
    def _spy(monkeypatch) -> dict:
        from core.session import session_delivery, transcript_tool_events
        from services.scheduler import delivery
        seen: dict = {"back": [], "rows": [], "ladder": []}

        def _put_back(chat_id, records, *, noted=False):
            seen["back"].append((chat_id, [r["run_id"] for r in records]))
            return True

        def _row(store, chat_id, block):
            seen["rows"].append((chat_id, block["subtype"], block["message"]))

        async def _ladder(*a, **k):
            seen["ladder"].append(a)
            return DeliveryOutcome("pump")
        monkeypatch.setattr(delivery, "put_back_claimed", _put_back)
        monkeypatch.setattr(transcript_tool_events, "persist_event", _row)
        monkeypatch.setattr(session_delivery, "deliver_prompt", _ladder)
        return seen

    @staticmethod
    def _fill(s, chat_id: str, told: list) -> dict:
        s._turn_open = True                                  # nothing is typed meanwhile
        replay = s.queue_prompt("the stored report", "delegate_result_replay", chat_id=chat_id,
                                note=True, record={"prompt": "the stored report", "run_id": "run-a"})
        s.queue_prompt("a lane's result", "delegate_result", chat_id=chat_id, role="manager",
                       on_outcome=lambda out: told.append(("result", out.path)))
        s.queue_prompt("check back", "continuation", chat_id=chat_id, role="manager",
                       on_outcome=lambda out: told.append(("echo", out.path)))
        s.queue_prompt("", interactive_queue.DASHBOARD_SOURCE, chat_id=chat_id, steer=True,
                       raw=b"my question for you")
        s.queue_prompt("a lane's steer", "lane_round", chat_id=chat_id, steer=True)
        return replay

    async def test_a_stop_gives_back_what_a_terminal_on_a_computer_holds(self, monkeypatch):
        import logging

        import startup_shutdown
        seen, told = self._spy(monkeypatch), []
        s = await _register("sid-stop", chat_id="chat-stop")
        self._fill(s, "chat-stop", told)
        await startup_shutdown._give_back_terminals(logging.getLogger("test"))
        await asyncio.sleep(0.05)
        assert seen["back"] == [("chat-stop", ["run-a"])]
        assert sorted(told) == [("echo", "none"), ("result", "none")]
        assert seen["rows"] == [("chat-stop", "undelivered_input", "my question for you")]
        assert seen["ladder"] == [] and not s._prompt_queue
        # Stored again meanwhile, a result does not come straight back here.
        assert s.queue_prompt("stored again", "delegate_result_replay", chat_id="chat-stop") is None

    async def test_the_give_back_runs_when_a_close_stalls_past_the_bound(self, monkeypatch):
        """A close the sessions' bound cut has not taken its queue yet: the
        stop's step gives it back; a terminal its close ended is its own."""
        import logging

        import startup_shutdown
        seen, told = self._spy(monkeypatch), []
        stalled = await _register("sid-stalled", chat_id="chat-stalled")
        self._fill(stalled, "chat-stalled", told)
        stalled._closing = True
        closed = await _register("sid-closed", chat_id="chat-closed")
        closed.queue_prompt("its close's", "delegate_result_replay", chat_id="chat-closed",
                            record={"prompt": "its close's", "run_id": "run-z"})
        closed._closed = True
        await startup_shutdown._give_back_terminals(logging.getLogger("test"))
        assert seen["back"] == [("chat-stalled", ["run-a"])] and len(told) == 2
        closed._closed = False                       # the teardown closes it

    async def test_the_item_a_computer_is_typing_is_not_given_back_at_the_stop(self, monkeypatch):
        seen, told = self._spy(monkeypatch), []
        s = await _register("sid-typing-stop", chat_id="chat-typing-stop")
        head = self._fill(s, "chat-typing-stop", told)
        s._satellite_inject = {"inject_id": "inj-1", "sent_at": time.monotonic(), "item": head}
        assert await s.give_back_at_stop() == 3
        assert seen["back"] == [] and len(told) == 2


class _FakeConnMgr:
    def __init__(self):
        self.sent: list[dict] = []

    def is_compute(self, machine_id):
        return False

    def machine_memory_report(self, machine_id):
        return None

    def is_pty_in_grace(self, machine_id):
        return False

    async def send_fire_and_forget(self, machine_id, msg):
        self.sent.append(msg)


@pytest.mark.asyncio
class TestSatelliteInjectPath:
    async def _attached_session(self, monkeypatch):
        mgr = _FakeConnMgr()
        import core.remote.satellite_connection as sc
        monkeypatch.setattr(sc, "get_connection_manager", lambda: mgr)
        s = await _register("sid-sat", chat_id="chat-sat")
        _make_idle(s)
        s.target = "machine-1"
        s.otodock_attached = True
        return s, mgr

    async def test_sends_pty_inject_and_pops_on_ack(self, monkeypatch):
        s, mgr = await self._attached_session(monkeypatch)
        s.queue_prompt("the result", "delegate_result", chat_id="chat-sat")
        await asyncio.sleep(0.05)                     # queue_prompt's drain task
        assert len(mgr.sent) == 1
        frame = mgr.sent[0]
        assert frame["type"] == "pty_inject"
        assert frame["text"] == "the result"
        assert len(s._prompt_queue) == 1              # head stays until the ACK
        s.handle_inject_result(frame["inject_id"], True)
        assert not s._prompt_queue
        assert s._turn_open is True                   # injection opened a turn

    async def test_no_injection_is_sent_while_the_computer_is_away(self, monkeypatch):
        """The computer of an attached terminal dropped: nothing is sent for
        it to type, and the item waits in the queue for the return."""
        s, mgr = await self._attached_session(monkeypatch)
        mgr.is_pty_in_grace = lambda machine_id: True
        s.queue_prompt("the result", "delegate_result", chat_id="chat-sat")
        await asyncio.sleep(0.05)
        assert mgr.sent == [] and len(s._prompt_queue) == 1
        assert s._prompt_gates_blocked(for_satellite=True) == "machine_away"

    async def test_nack_keeps_item_queued(self, monkeypatch):
        s, mgr = await self._attached_session(monkeypatch)
        s.queue_prompt("held result", "delegate_result", chat_id="chat-sat")
        await asyncio.sleep(0.05)
        frame = mgr.sent[0]
        s.handle_inject_result(frame["inject_id"], False, "busy")
        assert len(s._prompt_queue) == 1              # retried on the backstop
        assert s._satellite_inject is None            # slot freed for the retry

    async def test_stale_result_ignored(self, monkeypatch):
        s, mgr = await self._attached_session(monkeypatch)
        s.queue_prompt("the result", "delegate_result", chat_id="chat-sat")
        await asyncio.sleep(0.05)
        s.handle_inject_result("not-the-inflight-id", True)
        assert len(s._prompt_queue) == 1              # unknown id → no pop

    @pytest.mark.parametrize("source, typist", [
        ("delegate_result", ""), (interactive_queue.DASHBOARD_SOURCE, "user-ana")])
    async def test_a_platform_prompt_the_machine_types_opens_a_turn_nobody_typed(
            self, monkeypatch, source, typist):
        """The person's line named them; the machine then types a result
        into the terminal: the turn that opens is nobody's, and a chat lane
        it delegates is unattended. A person's own held line stays theirs."""
        s, mgr = await self._attached_session(monkeypatch)
        s.typed_by = "user-ana"
        s.queue_prompt("the result", source, chat_id="chat-sat")
        await asyncio.sleep(0.05)
        s.handle_inject_result(mgr.sent[0]["inject_id"], True)
        assert s._turn_open is True and s.typed_by == typist


@pytest.mark.asyncio
class TestSteerItems:
    """steer=True items (deliver_prompt rung 1 marks all of them): with an
    OPEN turn, on a terminal no local ``otodock`` command holds, they inject
    mid-turn — both TUIs consume typed input between tool calls — bypassing
    turn_open/not_quiet/bg_pending while every safety gate (dialog, dirty
    composer, cold submit) still holds. With the turn closed the flag is
    inert (ordinary quiescence inject)."""

    async def test_steer_injects_into_open_turn(self):
        s = await _register("sid-steer")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        s.last_activity = time.monotonic()            # streaming: never quiet
        assert s.queue_prompt("steer this in", "delegate_result", steer=True)
        await _drain_and_settle(s)
        assert b"steer this in" in bytes(received)
        assert s._turn_open is True                   # the turn stays open

    async def test_steer_flag_inert_between_turns(self):
        s = await _register("sid-steer-idle")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s.last_activity = time.monotonic()            # turn CLOSED, not quiet
        s.queue_prompt("wait for quiet", "delegate_result", steer=True)
        await _drain_and_settle(s)
        assert b"wait for quiet" not in bytes(received)   # ordinary inject rules
        s.last_activity = time.monotonic() - 10
        await _drain_and_settle(s)
        assert b"wait for quiet" in bytes(received)

    async def test_steer_still_blocked_by_permission_dialog(self):
        from core.session.session_state import _session_permission_requests
        s = await _register("sid-steer-perm")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        _session_permission_requests["sid-steer-perm"] = {"req-1"}
        try:
            s.queue_prompt("would answer dialog", "delegate_result", steer=True)
            await _drain_and_settle(s)
            assert b"would answer dialog" not in bytes(received)
        finally:
            _session_permission_requests.pop("sid-steer-perm", None)
        await _drain_and_settle(s)                    # dialog resolved → steers
        assert b"would answer dialog" in bytes(received)

    async def test_steer_still_blocked_by_composer_dirty(self):
        s = await _register("sid-steer-dirty")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        s._composer_dirty = True
        s.queue_prompt("typed-over", "delegate_result", steer=True)
        await _drain_and_settle(s)
        assert b"typed-over" not in bytes(received)
        assert len(s._prompt_queue) == 1

    async def test_steer_never_jumps_a_non_steer_head(self):
        # FIFO is never reordered: a steer item behind a normal one waits with
        # it (head eligibility decides the gate run).
        s = await _register("sid-steer-mixed")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        s.queue_prompt("normal first", "delegate_result")
        s.queue_prompt("steer second", "delegate_result", steer=True)
        await _drain_and_settle(s)
        assert b"normal first" not in bytes(received)
        assert b"steer second" not in bytes(received)
        assert len(s._prompt_queue) == 2


@pytest.mark.asyncio
class TestInjectionHooks:
    """The hooks a borrowed-terminal delegate round drives: ``on_injected``
    fires once the prompt is in the terminal (local paste or satellite ACK),
    the one-shot turn-end waiters fire at the task callback's point with its
    gates, and a queued item can be dropped by its handle."""

    async def test_on_injected_fires_after_the_paste(self):
        s = await _register("sid-hook")
        _make_idle(s)
        fired: list[str] = []
        item = s.queue_prompt("go", "delegate_continue", on_injected=lambda: fired.append("in"))
        assert item and fired == []                      # queued, not yet pasted
        await _drain_and_settle(s)
        assert fired == ["in"] and not s._prompt_queue

    async def test_cancel_prompt_drops_only_a_queued_item(self):
        s = await _register("sid-cancel")
        _make_idle(s)
        s._turn_open = True                              # held: never injected
        item = s.queue_prompt("later", "delegate_continue")
        await _drain_and_settle(s)
        assert len(s._prompt_queue) == 1
        assert s.cancel_prompt(item) is True
        assert not s._prompt_queue
        assert s.cancel_prompt(item) is False            # already gone

    async def test_turn_end_waiters_fire_once_with_the_gates(self):
        s = await _register("sid-waiter")
        _make_idle(s)
        s._title_armed = False
        seen: list[str] = []
        s.add_turn_end_waiter(seen.append)
        # A question park is not a turn end for a waiter.
        s._maybe_fire_turn_complete("", persisted=1, question=True)
        assert seen == [] and len(s._turn_end_waiters) == 1
        s._maybe_fire_turn_complete("the answer", persisted=1)
        assert seen == ["the answer"] and s._turn_end_waiters == []
        s._maybe_fire_turn_complete("another turn", persisted=1)
        assert seen == ["the answer"]                    # one-shot
        s.add_turn_end_waiter(seen.append)
        s.remove_turn_end_waiter(seen.append)
        s._maybe_fire_turn_complete("removed", persisted=1)
        assert seen == ["the answer"]

    async def test_satellite_ack_fires_on_injected(self, monkeypatch):
        mgr = _FakeConnMgr()
        import core.remote.satellite_connection as sc
        monkeypatch.setattr(sc, "get_connection_manager", lambda: mgr)
        s = await _register("sid-hook-sat", chat_id="chat-hook-sat")
        _make_idle(s)
        s.target = "machine-1"
        s.otodock_attached = True
        fired: list[str] = []
        s.queue_prompt("remote go", "delegate_continue", chat_id="chat-hook-sat",
                       on_injected=lambda: fired.append("in"))
        await asyncio.sleep(0.05)
        frame = mgr.sent[0]
        assert fired == []                               # sent, not yet in the terminal
        s.handle_inject_result(frame["inject_id"], True)
        assert fired == ["in"] and not s._prompt_queue

    async def test_cancel_in_flight_satellite_inject_never_pops_another_item(self, monkeypatch):
        # A borrowed-terminal round is cancelled while the satellite types its
        # prompt: the ACK must not take the NEXT item off the queue and report
        # it injected — that item was never sent.
        mgr = _FakeConnMgr()
        import core.remote.satellite_connection as sc
        monkeypatch.setattr(sc, "get_connection_manager", lambda: mgr)
        s = await _register("sid-hook-sat-cancel", chat_id="chat-hook-sat-cancel")
        _make_idle(s)
        s.target = "machine-1"
        s.otodock_attached = True
        fired: list[str] = []
        first = s.queue_prompt("round prompt", "delegate_continue",
                               on_injected=lambda: fired.append("first"))
        s.queue_prompt("next prompt", "delegate_result",
                       on_injected=lambda: fired.append("next"))
        await asyncio.sleep(0.05)
        frame, = mgr.sent
        assert frame["text"] == "round prompt"
        cancelled = s.cancel_prompt(first)
        s.handle_inject_result(frame["inject_id"], True)
        assert fired == []
        assert [q["text"] for q in s._prompt_queue] == ["next prompt"]
        assert s._turn_open is True                      # the typed prompt opened a turn
        assert cancelled is False                        # it was on its way into the terminal

    async def test_cancelled_in_flight_item_is_never_re_sent(self, monkeypatch):
        # The result frame is lost after the cancel: the retry sends the next
        # item under a fresh id (a re-used id would be ACKed by the
        # satellite's dedupe without typing it).
        mgr = _FakeConnMgr()
        import core.remote.satellite_connection as sc
        monkeypatch.setattr(sc, "get_connection_manager", lambda: mgr)
        s = await _register("sid-hook-sat-lost", chat_id="chat-hook-sat-lost")
        _make_idle(s)
        s.target = "machine-1"
        s.otodock_attached = True
        first = s.queue_prompt("round prompt", "delegate_continue")
        s.queue_prompt("next prompt", "delegate_result")
        await asyncio.sleep(0.05)
        s.cancel_prompt(first)
        s._satellite_inject["sent_at"] -= 3600           # the result never came
        await s._try_satellite_inject()
        old, retry = mgr.sent
        assert retry["text"] == "next prompt" and retry["inject_id"] != old["inject_id"]
        s.handle_inject_result(retry["inject_id"], True)
        assert not s._prompt_queue

    async def test_cancel_during_the_freshness_tail_re_reads_steer_eligibility(self, monkeypatch):
        # The steer head is cancelled while the drain's pre-inject tail runs:
        # the item behind it is an ordinary one and must wait for the turn to
        # close instead of riding the old head's steer pass into it.
        from core.session import transcript_tailer
        s = await _register("sid-steer-cancel")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        s.last_activity = time.monotonic()               # streaming: never quiet
        head = s.queue_prompt("steer head", "delegate_continue", steer=True)
        s.queue_prompt("ordinary next", "delegate_result")

        def _tail(sid, cid):
            s.cancel_prompt(head)
            return {"persisted": 0, "last_signal": "user"}

        monkeypatch.setattr(transcript_tailer, "resolve_and_tail", _tail)
        await _drain_and_settle(s)
        assert b"ordinary next" not in bytes(received)
        assert [q["text"] for q in s._prompt_queue] == ["ordinary next"]

    async def test_waiter_skips_an_end_whose_batch_opens_the_next_turn(self, monkeypatch):
        # A follow-up steered in while the person's turn wrote its final text
        # runs as the next turn: the batch carrying the person's end AND that
        # prompt must not answer the waiter with the person's reply.
        from core.session import transcript_tailer
        s = await _register("sid-waiter-reopen")
        _make_idle(s)
        s._title_armed = False
        seen: list[str] = []
        s.add_turn_end_waiter(seen.append)
        batches = iter([
            {"persisted": 2, "turn_complete": True, "last_signal": "user",
             "last_message": "the person's reply"},
            {"persisted": 1, "turn_complete": True, "last_signal": "end_turn",
             "last_message": "the follow-up's answer"},
        ])
        monkeypatch.setattr(transcript_tailer, "resolve_and_tail",
                            lambda sid, cid: next(batches))
        await s._tail_and_maybe_complete()
        assert seen == [] and s._turn_open is True
        await s._tail_and_maybe_complete()
        assert seen == ["the follow-up's answer"]

def _record_writes(s):
    """Every write the session makes to its PTY, in order."""
    writes: list[bytes] = []
    real = s.pty.write

    def _write(data):
        writes.append(bytes(data))
        return real(data)

    s.pty.write = _write
    return writes


def _park(s):
    """The fold of a question the CLI shows (the hook park sets the same flag)."""
    s._apply_turn_signal("end_turn", question_pending=True)


PASTE = b"\x1b[200~hello\nworld\x1b[201~\r"


@pytest.mark.asyncio
class TestHeldComposerSend:
    """A composer send that lands while a question shows is held (typed in,
    it would answer the dialog) as a steer carrying the page's own bytes: the
    answer that unparks the turn types it into the running turn at once, as
    the page sent it, never at the turn's end. Keys that answer the dialog
    leave the composer flag as the park found it, and no Enter is pressed
    into a dialog that opened after its text."""

    async def test_the_answer_reopening_the_turn_types_the_held_send_at_once(self):
        s = await _register("sid-held-steer")
        _make_idle(s)
        s._submitted_once = False            # a session driven by typed keys only
        s._turn_open = True
        _park(s)
        s.deliver_dashboard_input(PASTE, composer=True)
        (item,) = s._prompt_queue
        assert item["steer"] is True and item["raw"] == PASTE
        writes = _record_writes(s)
        await _drain_and_settle(s)
        assert writes == [] and len(s._prompt_queue) == 1     # parked: held
        s.last_activity = time.monotonic()                    # the turn streams
        s._apply_turn_signal("tool_use")                      # the answer
        await asyncio.sleep(0.4)
        assert not s._prompt_queue and s._turn_open is True
        # The page's bracketed paste, then the warm Enter (not the 12 s settle).
        assert writes[:2] == [PASTE[:-1], b"\r"]

    async def test_a_question_dismissed_with_esc_delivers_it_as_the_next_prompt(self):
        s = await _register("sid-held-esc")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        _park(s)
        s.deliver_dashboard_input(PASTE, composer=True)
        s.write_input(b"\x1b")                                # Esc on the dialog
        assert s._composer_dirty is False
        s._apply_turn_signal("end_turn")                      # the interrupt marker
        await asyncio.sleep(0.3)                              # the unpark's own drain ran
        assert s._last_held_reason == "not_quiet"             # the Esc was just typed
        s.last_activity = time.monotonic() - 10
        await _drain_and_settle(s)
        assert not s._prompt_queue and b"hello" in bytes(received)

    async def test_dialog_keys_keep_the_flag_and_a_draft_still_holds_the_send(self):
        s = await _register("sid-held-dirty")
        _make_idle(s)
        s._turn_open = True
        s.write_input(b"draft")                               # in the TUI's box
        assert s._composer_dirty is True
        _park(s)
        s.deliver_dashboard_input(PASTE, composer=True)
        s.write_input(b"\x1b[B")
        s.write_input(b"2")
        s.write_input(b"\r")                                  # the dialog's Enter
        assert s._composer_dirty is True                      # the draft is still there
        s._apply_turn_signal("tool_use")
        await _drain_and_settle(s)
        assert len(s._prompt_queue) == 1                      # not pasted onto the draft

    async def test_free_text_answered_with_enter_does_not_hold_the_send(self):
        s = await _register("sid-held-free")
        received = bytearray()
        s.add_output_listener(received.extend)
        _make_idle(s)
        s._turn_open = True
        _park(s)
        s.deliver_dashboard_input(PASTE, composer=True)
        s.write_input(b"green")                               # the dialog's free text
        assert s._composer_dirty is True
        s.write_input(b"\r")
        assert s._composer_dirty is False                     # it went to the dialog
        s.write_input(b"new")                                 # typed after the answer
        assert s._composer_dirty is True                      # may be a draft: kept
        s._apply_turn_signal("tool_use")
        await _drain_and_settle(s)
        assert len(s._prompt_queue) == 1

    async def test_no_enter_goes_into_a_dialog_that_opened_after_its_text(self):
        s = await _register("sid-held-enter")
        _make_idle(s)
        s._submitted_once = True
        s._turn_open = True
        writes = _record_writes(s)
        s.write_input(b"steer this\r")
        _park(s)                                              # within the Enter's gap
        await asyncio.sleep(0.3)
        assert writes == [b"steer this"]
        assert s._composer_dirty is True                      # the text sits in the box
        s.queue_prompt("a delegate result", "delegate_result", steer=True)
        s.write_input(b"\x1b[B")                             # the person answers the dialog
        s.write_input(b"\r")
        assert s._composer_dirty is True                      # still the held text
        answered = len(writes)                                # the text and the person's keys
        s._apply_turn_signal("tool_use")                      # the answer reopens
        await asyncio.sleep(0.4)
        assert writes[answered] == b"\r"                      # the held Enter, pressed
        assert b"a delegate result" in b"".join(writes[answered + 1:])

    async def test_a_dialog_already_open_keeps_the_enter_of_its_own_answer(self):
        s = await _register("sid-held-own")
        _make_idle(s)
        s._submitted_once = True
        _park(s)
        writes = _record_writes(s)
        s.write_input(b"my answer\r")
        _park(s)                                              # a fold re-asserting it
        await asyncio.sleep(0.3)
        assert writes == [b"my answer", b"\r"]

    async def test_the_settle_enter_is_held_too(self):
        s = await _register("sid-held-settle")
        _make_idle(s)
        s._submitted_once = True
        s._turn_open = True
        writes = _record_writes(s)
        s.submit_prompt("a delegate's long result", settle=True)
        _park(s)
        s._fire_submit()
        assert b"\r" not in writes
        s.write_input(b"\r")                                 # the person answers the dialog
        assert writes[-1] == b"\r" and len(writes) == 2      # their own Enter only
        s._apply_turn_signal("tool_use")
        assert writes[-1] == b"\r" and len(writes) == 3      # the held Enter, pressed


@pytest.mark.asyncio
class TestNotedPrompts:
    """A queued item whose row exists (``note=True``) is noted for the
    transcript tailer once its bytes are in the terminal, and only then: a
    refused write keeps the item at the head with the turn closed and no
    note; the satellite's ACK notes too, a cancelled item's included; a
    close drops what this session noted and keeps the dashboard's."""

    async def test_the_note_is_made_after_the_paste(self):
        from core.session import transcript_tool_events as TE
        TE._sent_prompts.clear()
        s = await _register("sid-note", chat_id="chat-note")
        _make_idle(s)
        s.queue_prompt("go on", "delegate_result", chat_id="chat-note", note=True)
        assert TE.consume_sent_prompt("chat-note", "go on") is False   # queued, not typed
        await _drain_and_settle(s)
        assert not s._prompt_queue
        assert TE.consume_sent_prompt("chat-note", "go on") is True
        assert TE.consume_sent_prompt("chat-note", "go on") is False   # once

    async def test_an_item_without_the_flag_is_never_noted(self):
        from core.session import transcript_tool_events as TE
        TE._sent_prompts.clear()
        s = await _register("sid-plain", chat_id="chat-plain")
        _make_idle(s)
        s.queue_prompt("spoken", "duplex", chat_id="chat-plain")
        await _drain_and_settle(s)
        assert not s._prompt_queue
        assert TE.consume_sent_prompt("chat-plain", "spoken") is False

    async def test_a_refused_write_keeps_the_item_and_the_turn_closed(self, monkeypatch):
        from core.session import transcript_tool_events as TE
        TE._sent_prompts.clear()
        s = await _register("sid-refuse", chat_id="chat-refuse")
        _make_idle(s)
        monkeypatch.setattr(s, "submit_prompt", lambda *a, **k: False)
        fired: list[int] = []
        item = s.queue_prompt("later", "delegate_result", chat_id="chat-refuse", note=True,
                              on_injected=lambda: fired.append(1))
        await _drain_and_settle(s)
        assert s._prompt_queue[0] is item
        assert s._turn_open is False and fired == []
        assert TE.consume_sent_prompt("chat-refuse", "later") is False

    async def test_a_satellite_ack_leaves_a_cancelled_items_row_to_the_tailer(self, monkeypatch):
        # The item's row is its hook's (a borrowed turn): the round that was
        # cancelled never writes it, so the typed copy the tailer journals
        # must stay the one record. No note, no hook.
        from core.session import transcript_tool_events as TE
        TE._sent_prompts.clear()
        mgr = _FakeConnMgr()
        import core.remote.satellite_connection as sc
        monkeypatch.setattr(sc, "get_connection_manager", lambda: mgr)
        s = await _register("sid-ack-note", chat_id="chat-ack-note")
        _make_idle(s)
        s.target = "machine-1"
        s.otodock_attached = True
        fired: list[int] = []
        item = s.queue_prompt("remote go", "delegate_continue", chat_id="chat-ack-note",
                              note=True, on_injected=lambda: fired.append(1))
        await asyncio.sleep(0.05)
        frame = mgr.sent[0]
        assert TE.consume_sent_prompt("chat-ack-note", "remote go") is False   # sent, not typed
        assert s.cancel_prompt(item) is False                                 # in flight
        s.handle_inject_result(frame["inject_id"], True)
        assert fired == []                                                    # its round is gone
        assert TE.consume_sent_prompt("chat-ack-note", "remote go") is False  # the tailer's row

    async def test_a_satellite_ack_notes_a_cancelled_item_whose_row_exists(self, monkeypatch):
        # No hook: the row was the queuer's (a result, a wake), so the typed
        # copy is a duplicate and the note skips it.
        from core.session import transcript_tool_events as TE
        TE._sent_prompts.clear()
        mgr = _FakeConnMgr()
        import core.remote.satellite_connection as sc
        monkeypatch.setattr(sc, "get_connection_manager", lambda: mgr)
        s = await _register("sid-ack-row", chat_id="chat-ack-row")
        _make_idle(s)
        s.target = "machine-1"
        s.otodock_attached = True
        item = s.queue_prompt("the report", "delegate_result", chat_id="chat-ack-row", note=True)
        await asyncio.sleep(0.05)
        frame = mgr.sent[0]
        assert s.cancel_prompt(item) is False
        s.handle_inject_result(frame["inject_id"], True)
        assert TE.consume_sent_prompt("chat-ack-row", "the report") is True

    async def test_a_close_drops_the_sessions_notes_and_keeps_the_dashboards(self):
        from core.session import transcript_tool_events as TE
        TE._sent_prompts.clear()
        s = await _register("sid-close-note", chat_id="chat-close-note")
        _make_idle(s)
        TE.note_sent_prompt("chat-close-note", "the person's send")
        s.queue_prompt("typed", "delegate_result", chat_id="chat-close-note", note=True)
        await _drain_and_settle(s)
        await s.close(reason="test")
        assert TE.consume_sent_prompt("chat-close-note", "typed") is False
        assert TE.consume_sent_prompt("chat-close-note", "the person's send") is True
