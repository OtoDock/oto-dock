"""Duplex bridge lifecycle — dial-back claims, teardown anchor rule, budget.

Handler-level tests with duck-typed WebSockets (the pattern of
``tests/phone/test_ws_phone_turns.py``): no real sockets, no daemon. These
pin the LIFECYCLE — every exit path funnels through one idempotent
``_teardown`` that kills the budget timer, leaves an in-flight attached
turn running, lets the conversation hand over the words it received, and
unregisters — because leaks in a duplex system live exactly here.
"""

import asyncio
import json

import pytest

import ws.duplex as ws_duplex
import ws.duplex_attach as duplex_attach
from tests.fixtures.wake_defaults import bare


class FakeWebSocket:
    def __init__(self, key="test-key"):
        self.headers = {"authorization": f"Bearer {key}"}
        self.sent: list = []
        self.closed_code = None
        self.accepted = False
        self._incoming: asyncio.Queue = asyncio.Queue()

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000, reason=""):
        self.closed_code = code

    async def send_json(self, payload):
        self.sent.append(payload)

    async def send_bytes(self, data):
        self.sent.append(data)

    async def receive(self):
        return await self._incoming.get()

    async def receive_text(self):
        msg = await self._incoming.get()
        return msg["text"]

    def push_json(self, payload):
        self._incoming.put_nowait({"type": "websocket.receive",
                                   "text": json.dumps(payload)})

    def push_bytes(self, data):
        self._incoming.put_nowait({"type": "websocket.receive", "bytes": data})

    def disconnect(self):
        self._incoming.put_nowait({"type": "websocket.disconnect"})


@pytest.fixture(autouse=True)
def _clean_registries(monkeypatch):
    ws_duplex._pending.clear()
    ws_duplex._active.clear()
    duplex_attach._states.clear()
    monkeypatch.setattr("config.is_master_key", lambda k: k == "test-key")
    yield
    ws_duplex._pending.clear()
    ws_duplex._active.clear()
    duplex_attach._states.clear()


def _bridge(**kw):
    kwargs = dict(duplex_id="dx-1", sub="user-a", chat_id="chat-1",
                  max_seconds=1800, browser_ws=FakeWebSocket())
    kwargs.update(kw)
    return ws_duplex.DuplexBridge(**kwargs)


def _a_person(sub: str = "user-a", agent: str = "agent-a") -> None:
    """The speaker as the door reads them at each utterance: a person who
    may open the agent's chats (the chat's own owner, or its editor)."""
    from storage import database as task_store
    from storage.agents import agent_store
    if not agent_store.get_agent(agent):
        agent_store.create_agent(agent, agent, default_scope="user", collaborative=True)
    task_store.upsert_user(sub, f"{sub}@test.com", sub, "member")
    task_store.add_user_agent(sub, agent, "editor", "test")


# --- dial-back claims -------------------------------------------------------

@pytest.mark.asyncio
async def test_engine_orphan_dialback_refused():
    ws = FakeWebSocket()
    await ws_duplex.ws_duplex_engine_handler(ws, "unknown-id")
    assert ws.closed_code == 4404
    assert not ws.accepted


@pytest.mark.asyncio
async def test_engine_bad_key_refused():
    ws = FakeWebSocket(key="wrong")
    await ws_duplex.ws_duplex_engine_handler(ws, "dx-1")
    assert ws.closed_code == 4001


@pytest.mark.asyncio
async def test_engine_duplicate_dialback_refused():
    bridge = _bridge()
    bridge.engine_ws = FakeWebSocket()  # already claimed
    ws_duplex._pending["dx-1"] = bridge
    dup = FakeWebSocket()
    await ws_duplex.ws_duplex_engine_handler(dup, "dx-1")
    assert dup.closed_code == 4409


@pytest.mark.asyncio
async def test_engine_claim_moves_pending_to_active_and_wakes_browser():
    bridge = _bridge()
    ws_duplex._pending["dx-1"] = bridge
    engine = FakeWebSocket()
    task = asyncio.create_task(ws_duplex.ws_duplex_engine_handler(engine, "dx-1"))
    await asyncio.wait_for(bridge.engine_ready.wait(), timeout=2)
    assert bridge.engine_ws is engine
    assert "dx-1" in ws_duplex._active and "dx-1" not in ws_duplex._pending
    engine.disconnect()
    await asyncio.wait_for(task, timeout=2)
    assert bridge.closed  # engine death tears the whole session down


# --- open_failed ------------------------------------------------------------

@pytest.mark.asyncio
async def test_open_failed_wakes_waiter_with_reason():
    bridge = _bridge()
    ws_duplex._pending["dx-1"] = bridge
    ws_duplex.on_open_failed("dx-1", "no capacity")
    assert bridge.open_failed_reason == "no capacity"
    assert bridge.engine_ready.is_set()


# --- teardown anchor rule ---------------------------------------------------

@pytest.mark.asyncio
async def test_teardown_is_idempotent_and_resumes_inflight():
    """Exiting spoken mode is NOT Stop: an in-flight attached turn keeps
    producing into the chat — teardown queues a mode-exit system note
    instead of aborting, exactly once."""
    from types import SimpleNamespace

    bridge = _bridge()
    ws_duplex._active["dx-1"] = bridge
    bridge.budget_task = asyncio.create_task(asyncio.sleep(60))
    st = duplex_attach._AttachState()
    st.pump = SimpleNamespace(system_queue=[])
    duplex_attach._states["dx-1"] = st

    await ws_duplex._teardown(bridge, "test")
    await ws_duplex._teardown(bridge, "again")  # second call: no-op

    assert len(st.pump.system_queue) == 1  # the turn left running, the mode-exit note queued
    assert "exited spoken phone mode" in st.pump.system_queue[0]
    assert "dx-1" not in ws_duplex._active
    assert "dx-1" not in duplex_attach._states
    assert bridge.closed
    # end frames reached both sides exactly once
    ends = [f for f in bridge.browser_ws.sent
            if isinstance(f, dict) and f.get("type") == "end"]
    assert len(ends) == 1 and ends[0]["reason"] == "test"


@pytest.mark.asyncio
async def test_budget_expiry_tears_down():
    bridge = _bridge(max_seconds=1)
    ws_duplex._active["dx-1"] = bridge
    bridge.budget_task = asyncio.create_task(ws_duplex._budget_loop(bridge))
    await asyncio.sleep(1.2)
    assert bridge.closed
    ends = [f for f in bridge.browser_ws.sent
            if isinstance(f, dict) and f.get("type") == "end"]
    assert ends and ends[0]["reason"] == "budget"


# --- audio pass-through -----------------------------------------------------

@pytest.mark.asyncio
async def test_engine_binary_frames_reach_browser():
    bridge = _bridge()
    ws_duplex._pending["dx-1"] = bridge
    engine = FakeWebSocket()
    task = asyncio.create_task(ws_duplex.ws_duplex_engine_handler(engine, "dx-1"))
    await asyncio.wait_for(bridge.engine_ready.wait(), timeout=2)
    engine.push_bytes(b"\x01\x02")
    engine.push_json({"type": "state", "state": "speaking"})
    engine.disconnect()
    await asyncio.wait_for(task, timeout=2)
    assert b"\x01\x02" in bridge.browser_ws.sent
    assert {"type": "state", "state": "speaking"} in [
        f for f in bridge.browser_ws.sent if isinstance(f, dict)]


@pytest.mark.asyncio
async def test_engine_caption_frames_reach_browser():
    """All three caption channels pass the relay whitelist: `interim`
    (overlay partial), `interim_final` (accumulate chunk — R4.6), and
    `final` (dispatched utterance). Unknown engine frames are dropped."""
    bridge = _bridge()
    ws_duplex._pending["dx-1"] = bridge
    engine = FakeWebSocket()
    task = asyncio.create_task(ws_duplex.ws_duplex_engine_handler(engine, "dx-1"))
    await asyncio.wait_for(bridge.engine_ready.wait(), timeout=2)
    engine.push_json({"type": "interim", "text": "hey do"})
    engine.push_json({"type": "interim_final", "text": "hey, do you copy?"})
    engine.push_json({"type": "final", "text": "hey, do you copy? over"})
    engine.push_json({"type": "bogus", "text": "never forwarded"})
    engine.disconnect()
    await asyncio.wait_for(task, timeout=2)
    frames = [f for f in bridge.browser_ws.sent if isinstance(f, dict)]
    assert {"type": "interim", "text": "hey do"} in frames
    assert {"type": "interim_final", "text": "hey, do you copy?"} in frames
    assert {"type": "final", "text": "hey, do you copy? over"} in frames
    assert not any(f.get("type") == "bogus" for f in frames)


@pytest.mark.asyncio
async def test_engine_flush_frame_reaches_browser():
    """The barge-in flush frame passes the relay whitelist — without it the
    browser plays out its whole scheduled lead (250 ms–1 s) after a
    VAD-detected barge-in."""
    bridge = _bridge()
    ws_duplex._pending["dx-1"] = bridge
    engine = FakeWebSocket()
    task = asyncio.create_task(ws_duplex.ws_duplex_engine_handler(engine, "dx-1"))
    await asyncio.wait_for(bridge.engine_ready.wait(), timeout=2)
    engine.push_json({"type": "flush"})
    engine.disconnect()
    await asyncio.wait_for(task, timeout=2)
    frames = [f for f in bridge.browser_ws.sent if isinstance(f, dict)]
    assert {"type": "flush"} in frames


# --- attach prompt building -------------------------------------------------

def test_prompt_context_injected_once(temp_db):
    from storage import database as task_store
    task_store.set_platform_setting("chat_duplex_context", "SPOKEN RULES")
    st = duplex_attach._AttachState(execution_path="claude-code-cli")
    first = duplex_attach._build_prompt(st, "hello", None)
    assert first.startswith("<system-reminder>\nSPOKEN RULES\n</system-reminder>")
    assert first.endswith("hello")
    second = duplex_attach._build_prompt(st, "again", None)
    assert second == "again"


def test_prompt_interruption_note_only_for_non_direct(temp_db):
    st = duplex_attach._AttachState(execution_path="claude-code-cli",
                                    context_injected=True)
    st.interrupted_last_turn = True
    p = duplex_attach._build_prompt(st, "next", 42)
    assert "heard only the first 42 characters" in p
    assert st.interrupted_last_turn is False

    st2 = duplex_attach._AttachState(execution_path="direct-llm",
                                     context_injected=True)
    st2.interrupted_last_turn = True
    p2 = duplex_attach._build_prompt(st2, "next", 42)
    # direct annotates its own history via the barge_in_chars kwarg
    assert "characters" not in p2 and p2 == "next"


# --- interactive row feed ---------------------------------------------------

@pytest.mark.asyncio
async def test_interactive_feed_speaks_new_assistant_rows(temp_db):
    from storage import database as task_store
    task_store.create_chat("chat-i", "user-a", "agent-a", "auto")
    old_id = task_store.add_chat_message("chat-i", "assistant", "old reply")

    bridge = _bridge(chat_id="chat-i")
    bridge.engine_ws = FakeWebSocket()
    st = duplex_attach._AttachState(
        chat_id="chat-i", interactive=True, row_cursor=old_id, active_turn=3)
    duplex_attach._states["dx-1"] = st
    duplex_attach._interactive_feeds["chat-i"] = bridge

    task_store.add_chat_message("chat-i", "user", "spoken words")
    task_store.add_chat_message("chat-i", "assistant", "fresh reply")
    task_store.add_chat_message("chat-i", "assistant", "", event_type="tool_use")

    duplex_attach.on_interactive_batch("chat-i", persisted=3, turn_open=True)
    await asyncio.sleep(0.2)
    texts = [f for f in bridge.engine_ws.sent
             if isinstance(f, dict) and f.get("type") == "text"]
    assert len(texts) == 1  # user + empty tool rows filtered, old row skipped
    assert texts[0]["data"]["content"].startswith("fresh reply")
    assert texts[0]["turn"] == 3
    assert st.active_turn == 3  # turn still open — no done yet

    # Turn close (even with nothing persisted) → done frame, turn cleared.
    duplex_attach.on_interactive_batch("chat-i", persisted=0, turn_open=False)
    await asyncio.sleep(0.2)
    dones = [f for f in bridge.engine_ws.sent
             if isinstance(f, dict) and f.get("type") == "done"]
    assert dones and dones[0]["turn"] == 3
    assert st.active_turn is None

    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_interactive_feed_forwards_tool_rows_as_tool_end(temp_db):
    """A persisted tool row (event_type='tool'/'task_spawn') = the tool
    already completed — the feed must forward a tool_end boundary so the
    engine finalizes the pre-tool TTS segment instead of holding it until
    the turn closes (pre-tool sentence sat silent for 27 s while a web
    search ran)."""
    from storage import database as task_store
    _a_person()
    task_store.create_chat("chat-t", "user-a", "agent-a", "auto")
    bridge = _bridge(chat_id="chat-t")
    bridge.engine_ws = FakeWebSocket()
    st = duplex_attach._AttachState(
        chat_id="chat-t", interactive=True, row_cursor=0, active_turn=5)
    duplex_attach._states["dx-1"] = st
    duplex_attach._interactive_feeds["chat-t"] = bridge

    task_store.add_chat_message("chat-t", "assistant", "One moment.")
    task_store.add_chat_message(
        "chat-t", "assistant", "", event_type="tool",
        event_data='{"type": "tool", "name": "WebSearch"}')
    task_store.add_chat_message("chat-t", "assistant", "It will be sunny.")

    duplex_attach.on_interactive_batch("chat-t", persisted=3, turn_open=True)
    await asyncio.sleep(0.2)
    frames = [(f.get("type"), f.get("turn")) for f in bridge.engine_ws.sent
              if isinstance(f, dict)]
    assert frames == [("text", 5), ("tool_end", 5), ("text", 5)]

    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_a_talk_over_ends_the_cut_reply_for_the_phone_service(monkeypatch):
    """The voice's talk-over: the open turn gets its ``done`` at once and
    once, on a terminal chat too, with no Escape and the interruption noted
    for the next words; a stale turn id gets nothing."""
    from core.session import interactive_session

    class FakeIsess:
        esc_sent = 0

        def interrupt_turn(self):
            self.esc_sent += 1
            return True

    isess = FakeIsess()
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid: isess)
    bridge = _bridge(chat_id="chat-a")
    bridge.engine_ws = FakeWebSocket()
    bridge.open_turn = 4
    st = duplex_attach._AttachState(chat_id="chat-a", interactive=True, active_turn=4)
    duplex_attach._states[bridge.duplex_id] = st

    await duplex_attach.abort_turn(bridge, {"type": "abort_turn", "turn": 3})
    assert bridge.engine_ws.sent == [] and st.interrupted_last_turn is False
    await duplex_attach.abort_turn(bridge, {"type": "abort_turn", "turn": 4})
    await duplex_attach.abort_turn(bridge, {"type": "abort_turn", "turn": 4})
    assert bridge.engine_ws.sent == [{"type": "done", "turn": 4, "data": {}}]
    assert isess.esc_sent == 0 and st.interrupted_last_turn is True and st.active_turn is None
    duplex_attach._states.clear()


@pytest.mark.asyncio
async def test_interactive_feed_noop_without_active_turn(temp_db):
    from storage import database as task_store
    task_store.create_chat("chat-j", "user-a", "agent-a", "auto")
    bridge = _bridge(chat_id="chat-j")
    bridge.engine_ws = FakeWebSocket()
    st = duplex_attach._AttachState(chat_id="chat-j", interactive=True)
    duplex_attach._states["dx-1"] = st
    duplex_attach._interactive_feeds["chat-j"] = bridge
    duplex_attach.on_interactive_batch("chat-j", persisted=2, turn_open=True)
    await asyncio.sleep(0.1)
    assert bridge.engine_ws.sent == []  # no utterance in flight — screen-only
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_teardown_unregisters_interactive_feed():
    bridge = _bridge(chat_id="chat-k")
    st = duplex_attach._AttachState(chat_id="chat-k", interactive=True)
    duplex_attach._states["dx-1"] = st
    duplex_attach._interactive_feeds["chat-k"] = bridge
    await ws_duplex._teardown(bridge, "test")
    assert "chat-k" not in duplex_attach._interactive_feeds


@pytest.mark.asyncio
async def test_interactive_state_resolves_once(temp_db, monkeypatch):
    """The duplex context must ride the FIRST utterance only — a fresh state
    per utterance re-injected the whole spoken-mode prompt into the terminal
    on every turn."""
    from storage import database as task_store
    _a_person()
    task_store.create_chat("chat-r", "user-a", "agent-a", "auto")
    task_store.update_chat("chat-r", session_id="sid-r1")
    task_store.set_platform_setting("chat_duplex_context", "SPOKEN RULES")

    bridge = _bridge(chat_id="chat-r")
    bridge.engine_ws = FakeWebSocket()

    class _FakeIsess:
        target = "m-stand-in"
        prompts: list = []

        def limit_ending(self):
            return None

        def may_drive(self, sender_sub):
            return True

        def queue_prompt(self, text, source, **ctx):
            self.prompts.append(text)
            return True

    isess = _FakeIsess()
    monkeypatch.setattr(
        "core.session.interactive_session.find_live_for_chat",
        lambda chat_id, **kw: isess)

    await duplex_attach.run_utterance(bridge, {"turn": 1, "text": "first words"})
    st1 = duplex_attach._states.get("dx-1")
    await duplex_attach.run_utterance(bridge, {"turn": 2, "text": "second words"})
    st2 = duplex_attach._states.get("dx-1")

    assert st1 is st2  # same attach state across utterances
    assert len(isess.prompts) == 2
    assert "SPOKEN RULES" in isess.prompts[0]
    assert "SPOKEN RULES" not in isess.prompts[1]  # context injected ONCE
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("pin, serves, said", [
    ("local", False, "OtoDock's compute machine is not connected, so this cannot run now. Try again in a few minutes."),
    ("local", True, "The machine running this chat is not connected. Try again in a few minutes."),
    ("m-paired", False, "The machine running this chat is not connected. Try again in a few minutes."),
])
async def test_a_voice_turn_on_a_terminal_whose_machine_is_away_hears_a_sentence_and_types_nothing(
        temp_db, monkeypatch, pin, serves, said):
    """A terminal whose machine is away stays live for the machine's return.
    Words queued in it would be typed in then, however late: a spoken turn
    is refused in words instead, and nothing is queued."""
    from types import SimpleNamespace

    from core.remote import satellite_connection, satellite_link
    from storage import database as task_store
    from tests._compute import serve, serve_none
    _a_person()
    task_store.create_chat("chat-t", "user-a", "agent-a", "auto")
    task_store.update_chat("chat-t", session_id="sid-t1", execution_target=pin)
    bridge = _bridge(chat_id="chat-t")
    bridge.engine_ws = FakeWebSocket()

    class _AwayTerminal:
        target = "c-1" if pin == "local" else pin
        prompts: list = []

        def limit_ending(self):
            return None

        def may_drive(self, sender_sub):
            return True

        def queue_prompt(self, text, source, **ctx):
            self.prompts.append(text)
            return True

    isess = _AwayTerminal()
    monkeypatch.setattr("core.session.interactive_session.find_live_for_chat", lambda chat_id, **kw: isess)
    away = {"is": True}
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: SimpleNamespace(
        is_pty_in_grace=lambda mid: away["is"] and mid == isess.target, is_compute=lambda mid: False,
        is_connected=lambda mid: False, exit_state=lambda mid: (0, False), exit_report=lambda mid: {},
        links=satellite_link.MachineLinks(None)))
    (serve if serves else serve_none)(monkeypatch)

    await duplex_attach.run_utterance(bridge, {"turn": 3, "text": "are you there"})

    assert isess.prompts == []
    assert bridge.engine_ws.sent == [{"type": "error", "turn": 3, "data": {"message": said, "say": said}}]
    assert duplex_attach._states["dx-1"].active_turn is None
    # The machine is back: the same terminal takes the next words.
    away["is"] = False
    await duplex_attach.run_utterance(bridge, {"turn": 4, "text": "and now"})
    assert len(isess.prompts) == 1 and "and now" in isess.prompts[0]
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_a_voice_turn_into_a_terminal_at_its_limit_is_refused_at_once(temp_db, monkeypatch):
    """A terminal whose turn ended at its usage limit holds the words the
    server queues until its reset. A spoken turn never waits in a queue: it
    hears the limit's sentence at once, and nothing is queued. Once the
    reset has passed, the same terminal takes the next words."""
    import time

    from core.events import turn_ending
    from core.session.interactive_queue import InteractiveQueueMixin
    from core.session.interactive_turn import LimitMark
    from storage import database as task_store
    _a_person()
    task_store.create_chat("chat-l", "user-a", "agent-a", "auto")
    task_store.update_chat("chat-l", session_id="sid-l1")
    bridge = _bridge(chat_id="chat-l")
    bridge.engine_ws = FakeWebSocket()

    class _TerminalAtLimit:
        target = "m-stand-in"
        session_id = "sid-l1"
        _served_at = 0.0
        prompts: list = []
        limit_mark = LimitMark.of(turn_ending.TurnEnding(
            reason=turn_ending.LIMIT, resets_at="2099-01-01T00:00:00+00:00"))
        limit_ending = InteractiveQueueMixin.limit_ending

        def clear_limit_mark(self, why):
            self.limit_mark = None

        def may_drive(self, sender_sub):
            return True

        def queue_prompt(self, text, source, **ctx):
            self.prompts.append(text)
            return True

    isess = _TerminalAtLimit()
    monkeypatch.setattr("core.session.interactive_session.find_live_for_chat", lambda chat_id, **kw: isess)

    await duplex_attach.run_utterance(bridge, {"turn": 5, "text": "carry on"})

    said = "This chat's AI account has reached its usage limit. Try again after it resets, or type in the chat."
    assert isess.prompts == []
    assert bridge.engine_ws.sent == [{"type": "error", "turn": 5, "data": {"message": said, "say": said}}]
    assert duplex_attach._states["dx-1"].active_turn is None
    # Its reset passed: the mark no longer holds, and the words are queued.
    isess.limit_mark.until = time.time() - 1
    await duplex_attach.run_utterance(bridge, {"turn": 6, "text": "and now"})
    assert len(isess.prompts) == 1 and "and now" in isess.prompts[0]
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_a_voice_turn_into_a_terminal_whose_account_rests_is_refused_at_once(temp_db, monkeypatch):
    """A terminal with no limit of its own whose account rests on a window
    (another chat filled it, or the server restarted and the rest was
    loaded): its server prompts wait, so a spoken turn is refused at once
    by the session's one reading of its limit (``limit_ending``). A plain
    cooldown on the account refuses nothing."""
    import time

    from core.session.interactive_queue import InteractiveQueueMixin
    from services.engines import pool_rests, subscription_pool
    from storage import database as task_store
    _a_person()
    task_store.create_chat("chat-r", "user-a", "agent-a", "auto")
    task_store.update_chat("chat-r", session_id="sid-r1")
    bridge = _bridge(chat_id="chat-r")
    bridge.engine_ws = FakeWebSocket()

    class _TerminalOnARestingAccount:
        target = "m-stand-in"
        session_id = "sid-r1"
        limit_mark = None
        _served_at = 0.0
        prompts: list = []
        limit_ending = InteractiveQueueMixin.limit_ending

        def clear_limit_mark(self, why):
            self.limit_mark = None

        def may_drive(self, sender_sub):
            return True

        def queue_prompt(self, text, source, **ctx):
            self.prompts.append(text)
            return True

    isess = _TerminalOnARestingAccount()
    monkeypatch.setattr("core.session.interactive_session.find_live_for_chat", lambda chat_id, **kw: isess)
    monkeypatch.setitem(subscription_pool._session_subscriptions, "sid-r1", "sub-r")
    monkeypatch.setitem(pool_rests._throttled_until, "sub-r", time.time() + 3600)
    monkeypatch.setattr(pool_rests, "_throttled_hard", {"sub-r"})
    monkeypatch.setitem(pool_rests._window_rests, "sub-r", ("seven_day", time.time()))

    await duplex_attach.run_utterance(bridge, {"turn": 7, "text": "carry on"})

    said = duplex_attach.LIMIT_SENTENCE
    assert isess.prompts == []
    assert bridge.engine_ws.sent == [{"type": "error", "turn": 7, "data": {"message": said, "say": said}}]
    assert duplex_attach._states["dx-1"].active_turn is None
    # A plain cooldown (no window behind the rest): the words are queued.
    pool_rests._window_rests.pop("sub-r")
    await duplex_attach.run_utterance(bridge, {"turn": 8, "text": "and now"})
    assert len(isess.prompts) == 1 and "and now" in isess.prompts[0]
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_interactive_feed_ignores_preopen_close_edge(temp_db):
    """Cold-PTY race: the injected duplex prompt's own echoed USER row
    persists seconds BEFORE the CLI opens the turn, in a batch reporting
    turn_open=False. Closing on that edge sent an empty `done` (daemon: "TTS
    playback done: 0 chunks") and the real reply rows that followed were
    never forwarded — silent turn. The close edge must only count once the
    turn was seen open or output was forwarded."""
    from storage import database as task_store
    task_store.create_chat("chat-p", "user-a", "agent-a", "auto")

    bridge = _bridge(chat_id="chat-p")
    bridge.engine_ws = FakeWebSocket()
    st = duplex_attach._AttachState(
        chat_id="chat-p", interactive=True, row_cursor=0, active_turn=1)
    duplex_attach._states["dx-1"] = st
    duplex_attach._interactive_feeds["chat-p"] = bridge

    # Batch 1: the echoed user row, turn NOT open yet — must not close.
    task_store.add_chat_message("chat-p", "user", "spoken words + context")
    duplex_attach.on_interactive_batch("chat-p", persisted=1, turn_open=False)
    await asyncio.sleep(0.2)
    assert st.active_turn == 1
    assert bridge.engine_ws.sent == []  # no done, no frames

    # Batch 2: the reply streams with the turn open — forwarded normally.
    task_store.add_chat_message("chat-p", "assistant", "Sunny tomorrow.")
    duplex_attach.on_interactive_batch("chat-p", persisted=1, turn_open=True)
    await asyncio.sleep(0.2)
    texts = [f for f in bridge.engine_ws.sent
             if isinstance(f, dict) and f.get("type") == "text"]
    assert len(texts) == 1 and texts[0]["turn"] == 1

    # Batch 3: the REAL close edge → done + turn cleared.
    duplex_attach.on_interactive_batch("chat-p", persisted=0, turn_open=False)
    await asyncio.sleep(0.2)
    dones = [f for f in bridge.engine_ws.sent
             if isinstance(f, dict) and f.get("type") == "done"]
    assert dones and dones[0]["turn"] == 1
    assert st.active_turn is None
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_interactive_feed_single_batch_turn_still_closes(temp_db):
    """A turn whose reply rows AND close edge arrive in one batch (fast
    turn, chunky tailer) must still forward the text and close — the
    pre-open guard keys on forwarded output, not only on a seen open."""
    from storage import database as task_store
    task_store.create_chat("chat-q", "user-a", "agent-a", "auto")

    bridge = _bridge(chat_id="chat-q")
    bridge.engine_ws = FakeWebSocket()
    st = duplex_attach._AttachState(
        chat_id="chat-q", interactive=True, row_cursor=0, active_turn=2)
    duplex_attach._states["dx-1"] = st
    duplex_attach._interactive_feeds["chat-q"] = bridge

    task_store.add_chat_message("chat-q", "assistant", "Done already.")
    duplex_attach.on_interactive_batch("chat-q", persisted=1, turn_open=False)
    await asyncio.sleep(0.2)
    kinds = [f.get("type") for f in bridge.engine_ws.sent if isinstance(f, dict)]
    assert kinds == ["text", "done"]
    assert st.active_turn is None
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_a_voice_never_speaks_into_a_colleagues_terminal(temp_db, monkeypatch):
    """A live terminal runs as whoever warmed it: an utterance from someone
    who may not drive it is refused, nothing is queued."""
    from storage import database as task_store
    task_store.create_chat("chat-c", "agent::agent-a", "agent-a", "auto")
    task_store.update_chat("chat-c", session_id="sid-c")
    # An editor of the agent: the pool chat's tier passes, so the terminal's
    # own identity rule is what refuses.
    task_store.upsert_user("user-a", "a@test.com", "A", "member")
    task_store.add_user_agent("user-a", "agent-a", "editor", "test")

    class _ColleaguesTerminal:
        target = "m-stand-in"
        prompts: list = []
        turn_open = question_parked = submit_settling = _background_reported = False
        session_id = "s-colleague"

        def may_drive(self, sender_sub):
            return sender_sub == "user-owner"

        def queue_prompt(self, text, source, **ctx):
            self.prompts.append(text)
            return True

    isess = _ColleaguesTerminal()
    monkeypatch.setattr(
        "core.session.interactive_session.find_live_for_chat",
        lambda chat_id, **kw: isess)
    bridge = _bridge(chat_id="chat-c", sub="user-a")
    bridge.engine_ws = FakeWebSocket()
    await duplex_attach.run_utterance(bridge, {"turn": 1, "text": "delete it all"})
    assert isess.prompts == []
    assert any(f.get("data", {}).get("message") == "access_denied"
               for f in bridge.engine_ws.sent if isinstance(f, dict))
    duplex_attach._interactive_feeds.clear()


@pytest.mark.asyncio
async def test_a_failed_voice_turn_sends_nothing_more_into_its_session(temp_db, monkeypatch):
    """After a turn that yielded an ERROR (a typed ending ends the process)
    the voice producer sends nothing more into the session: what was queued
    is left to a dashboard viewer's drain, which heals the session first, and
    with no viewer attached at the close it is kept in the chat as a "not
    sent" card."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from core.events import stream_pump
    from core.events.common_events import ERROR, CommonEvent, TurnInput
    from core.events.stream_pump import _active_pumps

    sent: list[str] = []

    class FakeLayer:
        def capabilities_for(self, _sid):
            return SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=True))

        @asynccontextmanager
        async def session_lock(self, _sid):
            yield

        async def record_waiting_turns(self, _sid):
            return None

        async def send_message(self, _sid, text, **_kw):
            sent.append(text)
            _active_pumps["chat-f"].queue_message(TurnInput("typed meanwhile"))
            yield CommonEvent(type=ERROR, data={"message": "declined", "ending": {"reason": "declined"}})

    async def _no_focus(_bridge):
        return ""

    monkeypatch.setattr(duplex_attach, "_focus_for", _no_focus)
    monkeypatch.setattr(duplex_attach.task_store, "add_chat_message", lambda *a, **k: None)
    monkeypatch.setattr(duplex_attach, "_start_forward", lambda *a, **k: None)
    kept: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(stream_pump, "shelve_undelivered",
                        lambda cid, items: kept.append((cid, [q.text for q in items])))
    bridge = _bridge(chat_id="chat-f")
    st = duplex_attach._AttachState(chat_id="chat-f", session_id="s-f", layer=FakeLayer())
    st.context_injected = True
    try:
        await duplex_attach._run_new_turn(bridge, st, 1, "say it", None)
        await asyncio.wait_for(st.pump._task, timeout=5)
        assert len(sent) == 1
        assert kept == [("chat-f", ["typed meanwhile"])]
    finally:
        _active_pumps.pop("chat-f", None)


@pytest.mark.asyncio
async def test_every_turn_of_a_spoken_reply_says_it_is_spoken(temp_db, monkeypatch):
    """The words, a message typed meanwhile and a delegated result: the line
    waits for each, so a layer caps its tool calls."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from core.events import chat_writer
    from core.events.common_events import DONE, CommonEvent, TurnInput
    from core.events.stream_pump import _active_pumps
    from storage import database as task_store

    asked: list[tuple[str, dict]] = []

    class FakeLayer:
        def capabilities_for(self, _sid):
            return SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=True))

        @asynccontextmanager
        async def session_lock(self, _sid):
            yield

        async def record_waiting_turns(self, _sid):
            return None

        async def send_message(self, _sid, text, **kw):
            asked.append((text, kw))
            if len(asked) == 1:
                _active_pumps["chat-sp"].queue_message(TurnInput("typed meanwhile"))
                _active_pumps["chat-sp"].system_queue.append("a result came")
            yield CommonEvent(type=DONE, data={})

    async def _no_focus(_bridge):
        return ""

    task_store.create_chat("chat-sp", "user-admin", "a1")
    monkeypatch.setattr(duplex_attach, "_focus_for", _no_focus)
    monkeypatch.setattr(duplex_attach, "_start_forward", lambda *a, **k: None)
    bridge = _bridge(chat_id="chat-sp")
    st = duplex_attach._AttachState(chat_id="chat-sp", session_id="s-sp", layer=FakeLayer())
    st.context_injected = True
    try:
        await duplex_attach._run_new_turn(bridge, st, 1, "say it", 7)
        await asyncio.wait_for(st.pump._task, timeout=5)
        await chat_writer.drain("chat-sp", timeout=5)
        assert len(asked) == 3 and "typed meanwhile" in asked[1][0] and "a result came" in asked[2][0]
        assert [kw.get("spoken") for _text, kw in asked] == [True, True, True]
    finally:
        _active_pumps.pop("chat-sp", None)


@pytest.mark.asyncio
async def test_spoken_words_that_wait_behind_the_voice_turn_reach_the_engine(temp_db, monkeypatch):
    """Words said while the voice conversation's own turn runs wait in its
    queue, and its drain hands them to the engine as one more spoken turn."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from core.events import chat_writer
    from core.events.common_events import DONE, CommonEvent, TurnInput
    from core.events.stream_pump import _active_pumps
    from storage import database as task_store

    asked: list[tuple[str, dict]] = []

    class FakeLayer:
        def capabilities_for(self, _sid):
            return SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=True))

        @asynccontextmanager
        async def session_lock(self, _sid):
            yield

        async def record_waiting_turns(self, _sid):
            return None

        async def send_message(self, _sid, text, **kw):
            asked.append((text, kw))
            if len(asked) == 1:
                _active_pumps["chat-sw"].queue_message(TurnInput("said meanwhile", spoken=True))
            yield CommonEvent(type=DONE, data={})

    async def _no_focus(_bridge):
        return ""

    task_store.create_chat("chat-sw", "user-admin", "a1")
    monkeypatch.setattr(duplex_attach, "_focus_for", _no_focus)
    monkeypatch.setattr(duplex_attach, "_start_forward", lambda *a, **k: None)
    st = duplex_attach._AttachState(chat_id="chat-sw", session_id="s-sw", layer=FakeLayer())
    st.context_injected = True
    try:
        await duplex_attach._run_new_turn(_bridge(chat_id="chat-sw"), st, 1, "say it", None)
        await asyncio.wait_for(st.pump._task, timeout=5)
        await chat_writer.drain("chat-sw", timeout=5)
        assert len(asked) == 2 and "said meanwhile" in asked[1][0]
        assert asked[1][1].get("spoken") is True
    finally:
        _active_pumps.pop("chat-sw", None)


@pytest.mark.asyncio
async def test_a_voice_turn_reads_the_engines_unread_turn_before_the_spoken_words(monkeypatch):
    """A turn the engine ran by itself that nobody read is recorded before
    the spoken words' row, so it lands above them in the chat."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from core.events.common_events import DONE, CommonEvent
    from core.events.stream_pump import _active_pumps

    order: list[str] = []

    class FakeLayer:
        def capabilities_for(self, _sid):
            return SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=True))

        @asynccontextmanager
        async def session_lock(self, _sid):
            yield

        async def record_waiting_turns(self, sid):
            order.append(f"waiting {sid}")

        async def send_message(self, _sid, text, **_kw):
            yield CommonEvent(type=DONE, data={})

    async def _no_focus(_bridge):
        return ""

    monkeypatch.setattr(duplex_attach, "_focus_for", _no_focus)
    monkeypatch.setattr(duplex_attach.task_store, "add_chat_message",
                        lambda cid, role, text, **k: order.append(f"{role} {text}"))
    monkeypatch.setattr(duplex_attach, "_start_forward", lambda *a, **k: None)
    bridge = _bridge(chat_id="chat-o")
    st = duplex_attach._AttachState(chat_id="chat-o", session_id="s-o", layer=FakeLayer())
    st.context_injected = True
    try:
        await duplex_attach._run_new_turn(bridge, st, 1, "say it", None)
        await asyncio.wait_for(st.pump._task, timeout=5)
        assert order[:2] == ["waiting s-o", "user say it"]
    finally:
        _active_pumps.pop("chat-o", None)


@pytest.mark.asyncio
async def test_a_voice_turn_arms_the_monitors_for_the_work_it_leaves(monkeypatch):
    """A spoken turn that leaves a background command running gets its
    monitors when its pump ends, as a typed turn does."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from core.events import pump_bg_monitors
    from core.events.common_events import DONE, CommonEvent
    from core.events.stream_pump import _active_pumps

    armed: list[tuple] = []
    monkeypatch.setattr(pump_bg_monitors, "arm_bg_monitors",
                        lambda layer, sid, cid: armed.append((sid, cid)))

    class FakeLayer:
        def capabilities_for(self, _sid):
            return SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=True))

        @asynccontextmanager
        async def session_lock(self, _sid):
            yield

        async def record_waiting_turns(self, _sid):
            return None

        async def send_message(self, _sid, text, **_kw):
            yield CommonEvent(type=DONE, data={})

    async def _no_focus(_bridge):
        return ""

    monkeypatch.setattr(duplex_attach, "_focus_for", _no_focus)
    monkeypatch.setattr(duplex_attach.task_store, "add_chat_message", lambda *a, **k: None)
    monkeypatch.setattr(duplex_attach, "_start_forward", lambda *a, **k: None)
    bridge = _bridge(chat_id="chat-arm")
    st = duplex_attach._AttachState(chat_id="chat-arm", session_id="s-arm", layer=FakeLayer())
    st.context_injected = True
    try:
        await duplex_attach._run_new_turn(bridge, st, 1, "start the job", None)
        await asyncio.wait_for(st.pump._task, timeout=5)
        for _ in range(50):
            if armed:
                break
            await asyncio.sleep(0.01)
        assert armed == [("s-arm", "chat-arm")]
    finally:
        _active_pumps.pop("chat-arm", None)


@pytest.mark.asyncio
async def test_a_voice_turn_left_wake_is_stored_for_the_bridge_person(temp_db, monkeypatch):
    """A delegated result queued on a voice turn's pump that the producer
    never sends (the turn yielded an ERROR) is stored as the chat's wake for
    the person the bridge runs as."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from core.events import chat_writer
    from core.events.common_events import ERROR, CommonEvent
    from core.events.stream_pump import _active_pumps
    from storage import database as task_store

    class FakeLayer:
        def capabilities_for(self, _sid):
            return SimpleNamespace(behaviour=SimpleNamespace(rebuilds_history_from_db=True))

        @asynccontextmanager
        async def session_lock(self, _sid):
            yield

        async def record_waiting_turns(self, _sid):
            return None

        async def send_message(self, _sid, text, **_kw):
            _active_pumps["chat-w"].system_queue.append("a delegated result")
            yield CommonEvent(type=ERROR, data={"message": "declined", "ending": {"reason": "declined"}})

    async def _no_focus(_bridge):
        return ""

    task_store.create_chat("chat-w", "user-admin", "a1")
    monkeypatch.setattr(duplex_attach, "_focus_for", _no_focus)
    monkeypatch.setattr(duplex_attach.task_store, "add_chat_message", lambda *a, **k: None)
    monkeypatch.setattr(duplex_attach, "_start_forward", lambda *a, **k: None)
    bridge = _bridge(chat_id="chat-w", sub="user-admin")
    st = duplex_attach._AttachState(chat_id="chat-w", session_id="s-w", layer=FakeLayer())
    st.context_injected = True
    try:
        await duplex_attach._run_new_turn(bridge, st, 1, "say it", None)
        await asyncio.wait_for(st.pump._task, timeout=5)
        assert st.pump.wake_person == "user-admin"
        await chat_writer.drain("chat-w", timeout=5)
        assert bare(task_store.claim_pending_wake_records("chat-w")) == [
            {"prompt": "a delegated result", "person": "user-admin", "role": "admin", "by": ""}]
    finally:
        _active_pumps.pop("chat-w", None)


@pytest.mark.asyncio
async def test_a_voice_never_drives_a_chat_locked_on_a_colleagues_computer(temp_db, monkeypatch):
    """The placement lock holds on the voice door as on the typed one: an
    utterance into a chat whose live session sits on another person's
    computer is answered with the lock's sentence, and no turn starts."""
    from services.remote import chat_move
    from storage import database as task_store
    _a_person("user-bob")
    task_store.create_chat("chat-l", "agent::agent-a", "agent-a", "auto")
    sentence = "This chat is running on Ann's computer."
    monkeypatch.setattr(chat_move, "lock_sentence",
                        lambda chat, sub: sentence if sub != "user-ann" else "")

    async def _never(_bridge):
        raise AssertionError("a locked chat must not resolve a session")

    monkeypatch.setattr(duplex_attach, "_resolve", _never)
    bridge = _bridge(chat_id="chat-l", sub="user-bob")
    bridge.engine_ws = FakeWebSocket()
    await duplex_attach.run_utterance(bridge, {"turn": 4, "text": "run the report"})
    assert any(f.get("type") == "error" and f.get("turn") == 4
               and f.get("data", {}).get("message") == sentence
               for f in bridge.engine_ws.sent if isinstance(f, dict))


# --- spoken words are typed words (core/events/chat_steer.py) ---------------

class _VoicePump:
    """A running turn's pump: the steer's record and the fan-out
    subscriptions, which a test feeds."""

    source_type = "chat"

    def __init__(self, chat_id: str, session_id: str):
        self.chat_id, self.session_id = chat_id, session_id
        self.is_done = False
        self.stop_and_send = None
        self.message_queue: list = []
        self.steers: list = []
        self.subs: list[asyncio.Queue] = []

    def record_steer(self, qi) -> bool:
        if self.is_done:
            return False
        self.steers.append(qi)
        return True

    def leaves_steers_unread(self) -> bool:
        return False

    def attach(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self.subs.append(q)
        return q

    def detach(self, q) -> None:
        if q in self.subs:
            self.subs.remove(q)

    def say(self, text: str) -> None:
        for q in self.subs:
            q.put_nowait({"pump_type": "ws_event", "event": {"type": "text", "content": text}})


class _VoiceLayer:
    """Holds the chat's session; records what reached its steer, which a
    gate can hold inside the engine's write."""

    def __init__(self, steers: bool):
        self.steers, self.steered, self.gate = steers, [], None
        self.on_steer = None    # what else happens as the engine takes the words
        self.answer = None      # held: the engine has the words, its answer is on its way
        self.entered = 0        # steers that reached the engine's write

    def owns_session(self, sid):
        return True

    def capabilities_for(self, _sid):
        from types import SimpleNamespace
        return SimpleNamespace(behaviour=SimpleNamespace(
            supports_steer=self.steers, attach_images_inline=False, rebuilds_history_from_db=False))

    async def steer(self, sid, text):
        self.entered += 1
        if self.gate is not None:
            await self.gate.wait()
        self.steered.append((sid, text))
        if self.on_steer is not None:
            self.on_steer()
        if self.answer is not None:
            await self.answer.wait()
        return True


@pytest.fixture
def voice(temp_db, monkeypatch):
    """A voice conversation in Ana's own chat whose turn runs (a pump of a
    typed turn), on a layer that steers unless a test says otherwise."""
    from types import SimpleNamespace

    from core.events import input_queue
    from core.events.stream_pump import _active_pumps
    from storage import database as task_store
    from storage.agents import agent_store
    agent_store.create_agent("agent-v", "Voice Desk", default_scope="user", collaborative=True)
    task_store.upsert_user("user-a", "a@test.com", "Ana", "member")
    task_store.add_user_agent("user-a", "agent-v", "editor", "test")
    task_store.create_chat("chat-v", "user-a", "agent-v", "default")

    async def _focus(_bridge):
        return "[focus: the budget app]"
    monkeypatch.setattr(duplex_attach, "_focus_for", _focus)
    bridge = _bridge(chat_id="chat-v", sub="user-a")
    bridge.engine_ws = FakeWebSocket()
    layer = _VoiceLayer(steers=True)
    st = duplex_attach._AttachState(chat_id="chat-v", session_id="s-v", agent="agent-v",
                                    execution_path="claude-code-cli", layer=layer)
    st.context_injected = True
    duplex_attach._states[bridge.duplex_id] = st
    pump = _VoicePump("chat-v", "s-v")
    _active_pumps["chat-v"] = pump
    yield SimpleNamespace(bridge=bridge, st=st, layer=layer, pump=pump)
    _active_pumps.pop("chat-v", None)
    input_queue._registry.clear()
    input_queue._deleting.clear()


def _frames(bridge, turn) -> list[dict]:
    return [f for f in bridge.engine_ws.sent if isinstance(f, dict) and f.get("turn") == turn]


async def _until(check, tries: int = 200):
    for _ in range(tries):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never got there")


@pytest.mark.asyncio
async def test_spoken_words_steer_into_the_running_turn(voice):
    """Spoken words go into the running turn where typed words would: the
    engine reads them with the focus line, the row holds the words alone,
    and the voice speaks the turn from the steer on under their turn id."""
    from core.events import input_queue
    await duplex_attach.run_utterance(voice.bridge, {"turn": 3, "text": "and the other one"})
    assert voice.layer.steered == [("s-v", "[focus: the budget app]\n\nand the other one")]
    [qi] = voice.pump.steers
    assert (qi.item.text, qi.item.spoken, qi.author_sub) == ("and the other one", True, "user-a")
    assert voice.pump.message_queue == [] and input_queue.get("chat-v").items == []
    assert len(voice.pump.subs) == 1 and voice.st.active_turn == 3
    voice.pump.say("Sure.")
    await _until(lambda: _frames(voice.bridge, 3))
    assert _frames(voice.bridge, 3) == [{"type": "text", "turn": 3, "data": {"content": "Sure."}}]


@pytest.mark.asyncio
async def test_spoken_words_wait_as_typed_words_wait(voice):
    """Not taken into the turn, spoken words wait in the chat's queue with
    the speaker as author and the raw words in the table, the service's
    turn stays open, and the turn that takes them is spoken from the take:
    its forward is attached as the take happens."""
    from core.events import input_queue
    from storage.chat import db_chat_inputs
    voice.layer.steers = False
    await duplex_attach.run_utterance(voice.bridge, {"turn": 3, "text": "count the hidden files too"})
    q = input_queue.get("chat-v")
    [qi] = q.items
    assert (qi.author_sub, qi.item.text, qi.item.spoken) == ("user-a", "count the hidden files too", True)
    assert "[focus: the budget app]" in qi.item.cli_text
    [row] = db_chat_inputs.list_chat_input_queue("chat-v")
    assert row["cli_text"] in ("", "count the hidden files too") and row["text"] == "count the hidden files too"
    assert voice.pump.message_queue == [] and voice.pump.steers == []
    assert _frames(voice.bridge, 3) == []
    taken = q.take("user-a")
    landed = q.accept_job(taken, pump=voice.pump)
    await asyncio.wrap_future(landed) if hasattr(landed, "add_done_callback") and not asyncio.isfuture(landed) \
        else await landed
    assert len(voice.pump.subs) == 1 and voice.st.active_turn == 3
    voice.pump.say("Done, there are four.")
    await _until(lambda: _frames(voice.bridge, 3))
    assert _frames(voice.bridge, 3)[0]["data"]["content"] == "Done, there are four."


async def _waiting(voice):
    from core.events import input_queue
    voice.layer.steers = False
    await duplex_attach.run_utterance(voice.bridge, {"turn": 3, "text": "and one more"})
    q = input_queue.get("chat-v")
    return q, q.items[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["taken by an ended turn", "returned", "cancelled", "dropped",
                                 "the chat deleted", "a late steer"])
async def test_every_end_of_a_waiting_message_ends_the_services_turn(voice, how):
    """Each way waiting spoken words leave the queue ends the service's open
    turn, once, with its ``done`` (a return by its reason: the test below);
    a turn that takes them while it still runs is spoken instead (the test
    above)."""
    from core.events import input_queue
    if how == "a late steer":
        # The engine takes the words as the turn ends: their row is written late.
        voice.layer.on_steer = lambda: setattr(voice.pump, "is_done", True)
        await duplex_attach.run_utterance(voice.bridge, {"turn": 3, "text": "and one more"})
        await _until(lambda: _frames(voice.bridge, 3))
    else:
        q, qi = await _waiting(voice)
        if how == "taken by an ended turn":
            voice.pump.is_done = True
            await q.accept_job(q.take("user-a"), pump=voice.pump)
        elif how == "returned":
            input_queue.end_items(q.take("user-a"), input_queue.RETURNED)
            input_queue.end_items([qi], input_queue.RETURNED)     # never twice
        elif how == "cancelled":
            await q.remove(qi)
        elif how == "dropped":
            await input_queue.drop_where(author_sub="user-a", chat_id="chat-v")
        else:
            input_queue.mark_deleting("chat-v")
        await _until(lambda: _frames(voice.bridge, 3))
    await asyncio.sleep(0.05)
    frames = _frames(voice.bridge, 3)
    assert len(frames) == 1
    assert frames[0]["type"] == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["turn_failed", "stopped", "revoked", "drive_refused", "past_day"])
async def test_a_return_ends_the_services_turn_by_its_reason(voice, reason):
    """S3: waiting spoken words that come back end the service's turn with
    an ``error`` only when a turn that failed was to take them (the service
    apologises); a Stop, a revocation, a refused drive and a computer back
    after its day end it with its ``done``."""
    from core.events import input_queue
    await _waiting(voice)
    await input_queue.return_all("chat-v", reason)
    await _until(lambda: _frames(voice.bridge, 3))
    await asyncio.sleep(0.05)
    [frame] = _frames(voice.bridge, 3)
    assert frame["type"] == ("error" if reason == input_queue.TURN_FAILED else "done")


@pytest.mark.asyncio
async def test_a_spoken_turn_never_runs_on_another_persons_session(voice, monkeypatch):
    """No turn runs and the chat's idle session acts for someone else: the
    words never start a turn on it, they wait and go out as the speaker's
    own turn through the typed send's gates."""
    from core.events import chat_steer, input_queue
    from core.events.stream_pump import _active_pumps
    _active_pumps.pop("chat-v", None)
    started: list = []

    async def _live(_bridge, _st):
        return None

    async def _new_turn(*a):
        started.append(a)

    async def _not_theirs(session_id, chat, hand):
        return False
    monkeypatch.setattr(duplex_attach, "_ensure_live_session", _live)
    monkeypatch.setattr(duplex_attach, "_run_new_turn", _new_turn)
    monkeypatch.setattr(chat_steer, "serves", _not_theirs)
    monkeypatch.setattr(input_queue, "arm", lambda cid, **kw: None)
    await duplex_attach.run_utterance(voice.bridge, {"turn": 3, "text": "what is on today"})
    assert started == []
    assert [(qi.author_sub, qi.item.text) for qi in input_queue.get("chat-v").items] == [
        ("user-a", "what is on today")]


@pytest.mark.asyncio
async def test_a_refusal_is_heard(voice, monkeypatch):
    """Every sentence the door can answer with reaches the service with its
    spoken form (``say``, at most the service's 200 characters), never only
    the written one, which the service would replace with its apology."""
    from core.events import chat_steer
    from core.session import turn_holder
    olga = turn_holder.Holder("user-owner", "Olga")
    refusals = [
        chat_steer.Refusal(chat_steer.DELETED, chat_steer.DELETED),
        chat_steer.Refusal(chat_steer.RUN_NOT_FOUND, chat_steer.SPOKEN_REFUSED),
        chat_steer.Refusal("This chat is running on Ann's computer.", "This chat is running on Ann's computer."),
        chat_steer.Refusal(turn_holder.send_refusal(olga, "user-a"), turn_holder.speak_refusal(olga, "user-a")),
        chat_steer.Refusal(turn_holder.work_warning(olga), turn_holder.work_warning(olga, spoken=True)),
        chat_steer.Refusal("w", turn_holder.work_refusal(olga, "user-a", "member", spoken=True)),
        chat_steer.Refusal(chat_steer.FULL_TYPED, chat_steer.FULL_SPOKEN),
    ]
    for n, refusal in enumerate(refusals, start=10):
        async def _door(chat_id, hand, r=refusal):
            return r
        monkeypatch.setattr(chat_steer, "door", _door)
        await duplex_attach.run_utterance(voice.bridge, {"turn": n, "text": "go"})
        [frame] = _frames(voice.bridge, n)
        assert frame["type"] == "error" and frame["data"]["say"] == refusal.say
        assert 0 < len(frame["data"]["say"]) <= 200
    assert voice.layer.steered == []


@pytest.mark.asyncio
async def test_a_person_who_lost_the_chat_hears_nothing_more(voice, monkeypatch):
    """S3: removed from the chat while its turn speaks to them, the person
    hears the refusal once, nothing more of the running turn reaches them,
    and the conversation closes after the line."""
    from core.events import chat_steer
    from ws import duplex as ws_duplex
    closed: list[str] = []

    async def _close(bridge, reason):
        closed.append(reason)
    monkeypatch.setattr(ws_duplex, "close", _close)
    monkeypatch.setattr(duplex_attach, "_LOST_CHAT_CLOSE_S", 0)
    await duplex_attach.run_utterance(voice.bridge, {"turn": 3, "text": "read it to me"})
    sub = voice.pump.subs[0]
    monkeypatch.setattr(chat_steer, "_may_open", lambda sub, chat: False)
    await duplex_attach.run_utterance(voice.bridge, {"turn": 4, "text": "and the next one"})
    [refused] = _frames(voice.bridge, 4)
    assert refused["data"]["say"] == chat_steer.SPOKEN_REFUSED
    await _until(lambda: closed)
    sub.put_nowait({"pump_type": "ws_event", "event": {"type": "text", "content": "secret figures"}})
    await asyncio.sleep(0.05)
    assert not [f for f in voice.bridge.engine_ws.sent if isinstance(f, dict) and f.get("type") == "text"]
    assert closed == ["access_lost"] and len(voice.layer.steered) == 1


@pytest.mark.asyncio
async def test_a_talk_over_on_words_still_handed_over_is_answered_at_once(voice):
    """M1: a steer held inside the engine's write, new words arrive and are
    talked over before the ordered hand-over reaches them: their ``done``
    goes out at once, and their words still reach the agent."""
    voice.layer.gate = asyncio.Event()
    duplex_attach.receive_utterance(voice.bridge, {"turn": 3, "text": "second"})
    await asyncio.sleep(0.05)
    duplex_attach.receive_utterance(voice.bridge, {"turn": 4, "text": "third"})
    await duplex_attach.abort_turn(voice.bridge, {"turn": 4})
    assert _frames(voice.bridge, 4) == [{"type": "done", "turn": 4, "data": {}}]
    assert voice.layer.steered == []
    voice.layer.gate.set()
    await _until(lambda: len(voice.layer.steered) == 2)
    assert [text.rsplit("\n\n", 1)[-1] for _sid, text in voice.layer.steered] == ["second", "third"]
    voice.pump.say("Both noted.")
    await asyncio.sleep(0.05)
    assert _frames(voice.bridge, 4) == [{"type": "done", "turn": 4, "data": {}}]


@pytest.mark.asyncio
async def test_a_hand_over_never_holds_the_socket(voice):
    """The socket hands the words to the conversation's task and reads on:
    while a steer waits on the engine, a talk-over of those very words is
    answered at once."""
    import inspect
    voice.layer.gate = asyncio.Event()
    handed = ws_duplex._handle_utterance(voice.bridge, {"turn": 3, "text": "second"})
    assert not inspect.isawaitable(handed)
    await asyncio.sleep(0.05)
    await ws_duplex._handle_abort_turn(voice.bridge, {"turn": 3})
    assert _frames(voice.bridge, 3) == [{"type": "done", "turn": 3, "data": {}}]
    assert voice.layer.steered == []
    voice.layer.gate.set()
    await _until(lambda: voice.layer.steered)


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["before the engine has the words", "with the engine's answer on its way"])
async def test_a_closed_conversation_hands_over_what_it_received(voice, held):
    """M1: two utterances received and the conversation closed while the
    first is inside the engine's steer. Both reach the chat as steers with
    their rows, the second as typed, nothing more is spoken, and the
    conversation's state goes once the last is handed over."""
    hold = asyncio.Event()
    if held.startswith("before"):
        voice.layer.gate = hold
    else:
        voice.layer.answer = hold
    duplex_attach.receive_utterance(voice.bridge, {"turn": 3, "text": "email John the report"})
    await _until(lambda: voice.layer.steered if voice.layer.answer is not None else voice.layer.entered)
    duplex_attach.receive_utterance(voice.bridge, {"turn": 4, "text": "and copy Maria"})
    await ws_duplex._teardown(voice.bridge, "browser_closed")
    assert voice.bridge.duplex_id in duplex_attach._states
    hold.set()
    await _until(lambda: len(voice.pump.steers) == 2)
    assert [qi.item.text for qi in voice.pump.steers] == ["email John the report", "and copy Maria"]
    assert voice.layer.steered[1] == ("s-v", "and copy Maria")
    await _until(voice.bridge.utterance_task.done)
    assert voice.bridge.duplex_id not in duplex_attach._states
    voice.pump.say("Sent.")
    await asyncio.sleep(0.05)
    assert _frames(voice.bridge, 3) == [] and _frames(voice.bridge, 4) == []


@pytest.mark.asyncio
async def test_a_closed_conversations_words_wait_as_typed_when_no_turn_runs(voice, monkeypatch):
    """M1: the turn ends while the closed conversation still hands over.
    The words start no voice turn: they wait in the chat's queue as a typed
    message, for the chat's next turn."""
    from core.events import input_queue
    started: list = []
    armed: list = []

    async def _new_turn(*a):
        started.append(a)
    monkeypatch.setattr(duplex_attach, "_run_new_turn", _new_turn)
    monkeypatch.setattr(input_queue, "arm", lambda cid, **kw: armed.append(cid))
    voice.layer.gate = asyncio.Event()
    duplex_attach.receive_utterance(voice.bridge, {"turn": 3, "text": "email John the report"})
    await _until(lambda: voice.layer.entered)
    duplex_attach.receive_utterance(voice.bridge, {"turn": 4, "text": "and copy Maria"})
    await ws_duplex._teardown(voice.bridge, "browser_closed")
    voice.pump.is_done = True
    voice.layer.gate.set()
    await _until(voice.bridge.utterance_task.done)
    assert started == [] and armed == ["chat-v"]
    [qi] = input_queue.get("chat-v").items
    assert (qi.author_sub, qi.item.text, qi.item.cli_text, qi.item.spoken) == (
        "user-a", "and copy Maria", "and copy Maria", False)
    assert _frames(voice.bridge, 3) == [] and _frames(voice.bridge, 4) == []


# --- a conversation ends with the sign-in it was started from ---------------------

def _signed_in_person(sub: str = "user-voice") -> None:
    from storage import database as task_store
    from storage.pg import get_conn
    task_store.upsert_user(sub, f"{sub}@test.com", sub, "member")
    with get_conn() as conn:
        conn.execute("UPDATE users SET created_at='2020-01-01T00:00:00+00:00' WHERE sub=%s", (sub,))
        conn.commit()


def _talking(sign_in: str, *, sub: str = "user-voice", duplex_id: str = "dx-1"):
    import time
    bridge = _bridge(duplex_id=duplex_id, sub=sub, sign_in=sign_in,
                     sign_in_iat=int(time.time()) - 60, token_iat=int(time.time()) - 30)
    ws_duplex._active[duplex_id] = bridge
    return bridge


def _ends(event: str, sub: str = "user-voice") -> None:
    from api.auth import sign_ins
    if event == "a sign-out of that device":
        asyncio.run(sign_ins.end_sign_in(sub, "the phone"))
    elif event == "everywhere else":
        asyncio.run(sign_ins.end_other_sign_ins(sub, "the laptop"))
    else:
        asyncio.run(sign_ins.end_every_sign_in(sub, sub, "signed_out"))


@pytest.mark.parametrize("event", ["a sign-out of that device", "everywhere else", "the admin's act"])
def test_a_voice_conversation_ends_with_its_sign_in(temp_db, event):
    from auth import session_revocation
    session_revocation.reset_for_tests()
    _signed_in_person()
    phone = _talking("the phone")
    laptop = _talking("the laptop", duplex_id="dx-2")
    _ends(event)
    assert phone.closed
    assert {"type": "end", "reason": "signed_out"} in phone.browser_ws.sent
    # The kept sign-in's conversation goes on but for the admin's act.
    assert laptop.closed is (event == "the admin's act")
    session_revocation.reset_for_tests()


def test_a_voice_token_without_a_sign_in_follows_the_epoch(temp_db):
    from auth import session_revocation
    session_revocation.reset_for_tests()
    _signed_in_person()
    no_sign_in = _talking("")
    _ends("everywhere else")
    assert not no_sign_in.closed
    _ends("the admin's act")
    assert no_sign_in.closed
    session_revocation.reset_for_tests()


def test_a_token_from_an_ended_sign_in_opens_no_conversation(temp_db, monkeypatch):
    import time

    from api.auth import sign_ins
    from auth import session_revocation
    from services.media import audio_service, ws_audio_token
    session_revocation.reset_for_tests()
    _signed_in_person()
    monkeypatch.setattr(audio_service, "duplex_capability", lambda: {"available": False})

    def _opened(sign_in: str) -> FakeWebSocket:
        token = ws_audio_token.create_duplex_token(
            "user-voice", chat_id="chat-1", max_seconds=60, sign_in=sign_in,
            sign_in_iat=int(time.time()) - 60)["ws_token"]
        ws = FakeWebSocket()
        ws.push_json({"type": "init", "token": token})
        asyncio.run(ws_duplex.ws_duplex_handler(ws))
        return ws
    ended = _opened("the phone")
    asyncio.run(sign_ins.end_sign_in("user-voice", "the phone"))
    ended = _opened("the phone")
    assert ended.closed_code == 4401
    # A token of a sign-in that holds gets past the check (to the engine's own answer).
    assert _opened("the laptop").closed_code == 4503
    session_revocation.reset_for_tests()


def test_a_conversation_waiting_for_its_engine_ends_with_its_sign_in(temp_db):
    import time

    from auth import session_revocation
    session_revocation.reset_for_tests()
    _signed_in_person()
    waiting = _bridge(duplex_id="dx-w", sub="user-voice", sign_in="the phone",
                      sign_in_iat=int(time.time()) - 60, token_iat=int(time.time()) - 30)
    ws_duplex._pending["dx-w"] = waiting
    _ends("a sign-out of that device")
    assert waiting.closed
    assert "dx-w" not in ws_duplex._pending
    session_revocation.reset_for_tests()


def _opened_with(sign_in: str, *, sub: str = "user-voice", before=None) -> FakeWebSocket:
    import time

    from services.media import ws_audio_token
    token = ws_audio_token.create_duplex_token(
        sub, chat_id="chat-1", max_seconds=60, sign_in=sign_in,
        sign_in_iat=int(time.time()) - 60)["ws_token"]
    if before is not None:
        before()
    ws = FakeWebSocket()
    ws.push_json({"type": "init", "token": token})
    asyncio.run(ws_duplex.ws_duplex_handler(ws))
    return ws


def test_a_token_of_no_sign_in_from_before_an_admins_act_opens_no_conversation(temp_db, monkeypatch):
    import time

    from api.auth import sign_ins
    from auth import session_revocation
    from services.media import audio_service
    session_revocation.reset_for_tests()
    _signed_in_person()
    monkeypatch.setattr(audio_service, "duplex_capability", lambda: {"available": False})

    def _admins_act():
        time.sleep(1.1)
        asyncio.run(sign_ins.end_every_sign_in("user-voice", "user-voice", "signed_out"))
    assert _opened_with("", before=_admins_act).closed_code == 4401
    # One minted after the act gets past the check (to the engine's own answer).
    assert _opened_with("").closed_code == 4503
    session_revocation.reset_for_tests()


def test_a_deleted_persons_token_opens_no_conversation(temp_db, monkeypatch):
    from services.media import audio_service
    from storage.pg import get_conn
    _signed_in_person()
    monkeypatch.setattr(audio_service, "duplex_capability", lambda: {"available": False})

    def _deleted():
        with get_conn() as conn:
            conn.execute("DELETE FROM users WHERE sub=%s", ("user-voice",))
            conn.commit()
    assert _opened_with("the phone", before=_deleted).closed_code == 4401


def test_a_sign_out_while_the_conversation_starts_ends_it(temp_db, monkeypatch):
    import time

    from auth import session_revocation
    from services.media import audio_service, duplex_service
    from services.phone import phone_config
    session_revocation.reset_for_tests()
    _signed_in_person()
    asked: list = []

    def _signed_out_meanwhile():
        # The sign-out lands after the token's check and before the
        # conversation is registered.
        session_revocation.revoke({"jti": "the phone", "exp": int(time.time()) + 3600}, lifetime_s=3600)
        return {"available": True}
    monkeypatch.setattr(audio_service, "duplex_capability", _signed_out_meanwhile)
    monkeypatch.setattr(duplex_service, "chat_access_denied_reason", lambda *_a: None)
    monkeypatch.setattr(phone_config, "pick_duplex_client", lambda: asked.append(1))
    ws = _opened_with("the phone")
    assert {"type": "end", "reason": "signed_out"} in ws.sent
    assert asked == []
    assert not ws_duplex._pending and not ws_duplex._active
    session_revocation.reset_for_tests()
