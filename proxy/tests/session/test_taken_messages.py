"""A message the chat's queue gave a turn is never lost on the way: until the
turn writes its row it is the queue's, whatever ends the producer or the pump
meanwhile, and a message put back twice waits once."""

import asyncio
import json

import pytest

import ws.dashboard  # noqa: F401  (resolves the dashboard↔dashboard_chat cycle)
from core import drain
from core.events import chat_writer, input_queue
from core.events.common_events import (
    DONE,
    QUEUE_TURN,
    TEXT,
    CommonEvent,
    TurnInput,
)
from core.events.pump_queue import PumpQueueMixin
from core.events.stream_pump import ChatStreamPump, _active_pumps
from core.session.session_state import _chat_streaming_state
from storage import database as task_store
from tests.fixtures.ws_dashboard_harness import (
    FakeExecutionLayer,
    dashboard_connection,
    drain_startup,
    make_test_agent,
    run_ws_scenario,
    session_cookie,
    set_username,
    stub_dashboard_seams,
    warm_new_chat,
)


@pytest.fixture(autouse=True)
def _fresh_queue(monkeypatch):
    input_queue._registry.clear()
    monkeypatch.setattr(drain, "_stopping", False)
    monkeypatch.setattr(input_queue, "VIEWER_GRACE_S", 0.2)
    yield
    input_queue._registry.clear()


def _gated_turns(gate: asyncio.Event, calls: dict):
    """Turn 1 streams t1 then parks on ``gate``; later turns finish at once."""

    def turn(sid, prompt):
        calls["n"] += 1
        n = calls["n"]

        async def gen():
            yield CommonEvent(type=TEXT, data={"content": f"t{n}"})
            if n == 1:
                await gate.wait()
            yield CommonEvent(type=DONE, data={})
        return gen()
    return turn


async def _until(ws, frame_type: str, timeout: float = 5.0) -> dict:
    while True:
        frame = await ws.next_frame(timeout)
        if frame.get("type") == frame_type:
            return frame


async def _wait_for(cond, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


def _user_rows(chat_id: str) -> list[str]:
    return [m["content"] for m in task_store.get_chat_messages(chat_id) if m["role"] == "user"]


def _held_accept(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """The pump's accept of a drained batch parks before it runs: ``entered``
    is set when it parks, ``release`` lets it run."""
    entered, release = asyncio.Event(), asyncio.Event()
    real = PumpQueueMixin._accept_queue_turn

    async def held(self, data):
        entered.set()
        await release.wait()
        await real(self, data)
    monkeypatch.setattr(PumpQueueMixin, "_accept_queue_turn", held)
    return entered, release


def test_a_message_a_producer_took_is_kept_when_its_turn_is_cancelled(temp_db, monkeypatch):
    """The producer took a waiting message for its next engine turn and is
    cancelled before the turn wrote the message's row: the message is the
    chat's again at once, no row is written for the batch it left, and it
    goes out as the next turn, once."""
    gate = asyncio.Event()
    calls = {"n": 0}
    layer = FakeExecutionLayer()
    layer.turn_events = _gated_turns(gate, calls)
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")
    entered, release = _held_accept(monkeypatch)

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            assert (await _until(ws, "text"))["content"] == "t1"
            ws.client_send({"type": "chat", "text": "later", "chat_id": chat_id})
            await _until(ws, "queued")
            gate.set()
            await asyncio.wait_for(entered.wait(), 5)
            pump = _active_pumps[chat_id]
            pump.producer.cancel()
            await _wait_for(pump.producer.done)
            assert [qi.item.text for qi in input_queue.peek(chat_id)] == ["later"]
            release.set()
            await _wait_for(lambda: "later" in [m[1] for m in layer.messages])
            await _until(ws, "done")
            await chat_writer.drain(chat_id, timeout=5)
            assert _user_rows(chat_id) == ["start", "later"]
            assert task_store.list_chat_input_queue(chat_id) == []
    run_ws_scenario(scenario)


def _bare_pump(chat_id: str) -> ChatStreamPump:
    producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    pump = ChatStreamPump(chat_id=chat_id, session_id=f"sid-{chat_id}", producer=producer,
                          event_queue=asyncio.Queue(), perm_queue=None)
    pump._init_live_state()
    return pump


def _forget(pump: ChatStreamPump) -> None:
    pump.producer.cancel()
    _active_pumps.pop(pump.chat_id, None)
    _chat_streaming_state.pop(pump.chat_id, None)


async def _waiting(chat_id: str, *texts: str) -> list[input_queue.QueuedInput]:
    """A chat whose queue holds ``texts``, all taken out for a turn."""
    task_store.create_chat(chat_id, "user-x", "agent-x", title="t")
    q = await input_queue.loaded(chat_id)
    for i, text in enumerate(texts):
        await q.add(f"q-{i}", "user-x", TurnInput(text))
    return q.take("user-x")


@pytest.mark.asyncio
async def test_a_batch_its_pump_never_took_waits_again(temp_db):
    """A drained batch still on the pump's queue when the pump ends (a
    meeting round's, which no producer waits on) is the chat's again."""
    taken = await _waiting("tk-tail", "left")
    pump = _bare_pump("tk-tail")
    try:
        pump.event_queue.put_nowait(CommonEvent(type=QUEUE_TURN, data={"inputs": taken}))
        await pump._persist_tail()
        await chat_writer.drain("tk-tail", timeout=5)
        assert [qi.item.text for qi in input_queue.peek("tk-tail")] == ["left"]
        assert _user_rows("tk-tail") == []
    finally:
        _forget(pump)


@pytest.mark.asyncio
async def test_a_message_put_back_twice_waits_once(temp_db):
    taken = await _waiting("tk-twice", "once")
    q = input_queue.get("tk-twice")
    q.put_back(taken)
    q.put_back(taken)
    assert [qi.item.text for qi in q.items] == ["once"]


@pytest.mark.asyncio
async def test_a_batch_whose_write_failed_waits_again_with_its_producer_gone(temp_db, monkeypatch):
    """The pump wrote the batch's rows and the write failed after the
    producer that handed it was cancelled: nobody waits on the batch, and its
    messages are the chat's again."""
    taken = await _waiting("tk-failed", "kept")
    pump = _bare_pump("tk-failed")
    started, fail = asyncio.Event(), asyncio.Event()

    def accept_that_fails(self, inputs, **kw):
        fut = asyncio.get_running_loop().create_future()
        started.set()

        async def later():
            await fail.wait()
            fut.set_exception(RuntimeError("db down"))
        asyncio.get_running_loop().create_task(later())
        return fut
    monkeypatch.setattr(input_queue.ChatInputQueue, "accept_job", accept_that_fails)
    try:
        producer = asyncio.get_running_loop().create_task(pump.hand_batch(taken, []))
        event = await asyncio.wait_for(pump.event_queue.get(), 5)
        accept = asyncio.get_running_loop().create_task(pump._accept_queue_turn(event.data))
        await asyncio.wait_for(started.wait(), 5)
        producer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await producer
        fail.set()
        with pytest.raises(RuntimeError):
            await accept
        assert [qi.item.text for qi in input_queue.peek("tk-failed")] == ["kept"]
    finally:
        _forget(pump)


@pytest.mark.asyncio
async def test_a_batch_whose_turn_raised_before_its_write_waits_again(temp_db, monkeypatch):
    """The pump's accept raised before the batch's write went on the lane
    (here at the engine turn's begin): no row was written, so the producer's
    end gives the batch back and its message waits again."""
    taken = await _waiting("tk-raised", "kept")
    pump = _bare_pump("tk-raised")

    def raises():
        raise RuntimeError("the begin failed")
    monkeypatch.setattr(pump, "_engine_turn_begins", raises)
    try:
        producer = asyncio.get_running_loop().create_task(pump.hand_batch(taken, []))
        event = await asyncio.wait_for(pump.event_queue.get(), 5)
        with pytest.raises(RuntimeError):
            await pump._accept_queue_turn(event.data)
        producer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await producer
        await chat_writer.drain("tk-raised", timeout=5)
        assert [qi.item.text for qi in input_queue.peek("tk-raised")] == ["kept"]
        assert _user_rows("tk-raised") == []
    finally:
        _forget(pump)


@pytest.mark.asyncio
async def test_a_batch_whose_write_is_on_the_lane_is_the_turns(temp_db):
    """The batch's write is on the lane, held behind an earlier job, when
    its producer is cancelled: the batch is the turn's, so its row lands
    once and nothing waits again."""
    import functools
    import threading
    taken = await _waiting("tk-onlane", "once")
    pump = _bare_pump("tk-onlane")
    hold = threading.Event()
    chat_writer.submit("tk-onlane", functools.partial(hold.wait, 10), label="held")
    try:
        producer = asyncio.get_running_loop().create_task(pump.hand_batch(taken, []))
        event = await asyncio.wait_for(pump.event_queue.get(), 5)
        accept = asyncio.get_running_loop().create_task(pump._accept_queue_turn(event.data))
        await _wait_for(lambda: pump.accepts_in_flight == 1)
        producer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await producer
        hold.set()
        await asyncio.wait_for(accept, 5)
        await chat_writer.drain("tk-onlane", timeout=5)
        assert _user_rows("tk-onlane") == ["once"]
        assert input_queue.peek("tk-onlane") == [] and task_store.list_chat_input_queue("tk-onlane") == []
    finally:
        hold.set()
        _forget(pump)


def _cards(chat_id: str) -> list[dict]:
    out = []
    for m in task_store.get_chat_messages(chat_id):
        if m["role"] == "event" and m.get("event_type") == "system":
            block = json.loads(m["event_data"] or "{}")
            if block.get("subtype") == "undelivered_input":
                out.append(block)
    return out


@pytest.mark.parametrize("start", ["none", "raises"])
def test_a_send_whose_turn_never_started_keeps_its_messages(temp_db, monkeypatch, start):
    """A send took the person's waiting message ahead of itself and wrote
    both rows, and its turn did not start (no session came up, or the start
    raised): nothing reached the engine, so one card keeps both messages for
    a re-send."""
    from ws.dashboard_chat_stream import ChatStreamMixin
    gate = asyncio.Event()
    gate.set()
    layer = FakeExecutionLayer()
    layer.turn_events = _gated_turns(gate, {"n": 0})
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")

    async def no_start(self, *a, **kw):
        if start == "raises":
            raise RuntimeError("the start failed")
        return None

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            monkeypatch.setattr(ChatStreamMixin, "_start_new_stream", no_start)
            q = await input_queue.loaded(chat_id)
            await q.add("q-early", "user-admin", TurnInput("early"))
            ws.client_send({"type": "chat", "text": "typed", "chat_id": chat_id})
            await _wait_for(lambda: bool(_cards(chat_id)))
            await chat_writer.drain(chat_id, timeout=5)
            assert layer.messages == []
            [card] = _cards(chat_id)
            assert "early" in card["message"] and "typed" in card["message"]
    run_ws_scenario(scenario)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["heal", "no_session", "no_pump"])
async def test_the_plans_implement_message_waits_when_the_drain_starts_no_turn(
        temp_db, monkeypatch, where):
    """The socket's drain took the plan's implement message for the chat's
    next turn and started none (the heal left no session to send on, the
    connection holds no session, no pump came up): the message waits on the
    connection for the next drain."""
    from tests import _session_doors as doors
    from ws.dashboard_chat_text import HEAL_ANSWERED, HEAL_READY
    world = doors.install(monkeypatch)
    chat = doors.chat_row("tk-implement", session_id="sid-implement")
    conn = doors.socket(world, chat_id=chat["id"], session_id=None if where == "no_session" else "sid-implement")
    implement = TurnInput("Implement the plan.", chat_id=chat["id"])
    conn.implement_queue = [implement]

    async def holds(*a, **kw):
        return True

    async def nothing(*a, **kw):
        return ""

    async def heal(msg):
        return HEAL_ANSWERED if where == "heal" else HEAL_READY

    async def prepared(cid, text, **kw):
        return text, None

    async def no_pump(*a, **kw):
        return None
    monkeypatch.setattr(conn, "_session_still_holds", holds)
    monkeypatch.setattr(conn, "_deny_task_continue", nothing)
    monkeypatch.setattr(conn, "_sender_refusal", nothing)
    monkeypatch.setattr(conn, "_heal_viewed_session", heal)
    monkeypatch.setattr(conn, "_prepared_prompt", prepared)
    monkeypatch.setattr(conn, "_start_new_stream", no_pump)
    assert await conn._drain_input_queue() is False
    assert conn.implement_queue == [implement]


def _steered_then(ending: str, *, after: bool, priced: bool = False):
    """Turn 1 streams t1, parks on the gate, then (``after``) streams one more
    word and ends with ``ending``, (``priced``) its calls' cost first, as the
    Codex layer puts it ahead of an ending; later turns finish at once."""
    from core.events import turn_ending
    from core.events.common_events import ERROR, METADATA

    def turns(gate: asyncio.Event, calls: dict):
        def turn(sid, prompt):
            calls["n"] += 1
            n = calls["n"]

            async def gen():
                yield CommonEvent(type=TEXT, data={"content": f"t{n}"})
                if n == 1:
                    await gate.wait()
                    if after:
                        yield CommonEvent(type=TEXT, data={"content": "went on"})
                    if priced:
                        yield CommonEvent(type=METADATA, data={
                            "cost_usd": 0.07, "cost_is_delta": True, "cost_only": True,
                            "input_tokens": 500, "output_tokens": 20, "cache_read": 1_100,
                            "cache_write": 0})
                    yield CommonEvent(type=ERROR, data={
                        "message": "the engine is gone",
                        "ending": turn_ending.TurnEnding(reason=ending, detail="gone").as_dict()})
                    return
                yield CommonEvent(type=DONE, data={})
            return gen()
        return turn
    return turns


@pytest.mark.parametrize(("ending", "after", "carded", "priced"), [
    ("lost", False, True, False), ("exited", False, True, False), ("silent", False, True, False),
    ("lost", True, False, False), ("error", False, False, False),
    ("lost", False, True, True), ("silent", False, True, True),
])
def test_a_steer_the_engine_never_went_on_with_comes_back_as_a_card(
        temp_db, monkeypatch, ending, after, carded, priced):
    """A message steered into a turn that then ends lost, exited or silent
    with nothing from the engine after it comes back to its author as a card
    with its text, its row left as it is. A turn the engine went on in after
    the steer, or one that ended on the engine's own error, gives none. The
    cost of the calls the turn made, put ahead of the ending, is nothing the
    engine said: the card comes back, and the cost reaches the turn's row."""
    gate = asyncio.Event()
    layer = FakeExecutionLayer()
    layer.turn_events = _steered_then(ending, after=after, priced=priced)(gate, {"n": 0})
    layer.steer_accepts = True
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            assert (await _until(ws, "text"))["content"] == "t1"
            ws.client_send({"type": "chat", "text": "steer me", "chat_id": chat_id,
                            "queue_id": "q-s"})
            await _until(ws, "steered")
            gate.set()
            await _until(ws, "done")
            await chat_writer.drain(chat_id, timeout=5)
            assert _user_rows(chat_id) == ["start", "steer me"]
            cards = [c for c in _cards(chat_id) if c.get("reason") == "not_read"]
            assert [c["message"] for c in cards] == (["steer me"] if carded else [])
            if priced:
                assert _priced_rows(chat_id) == [(0.07, 500, 20, 1_100, 1)]
    run_ws_scenario(scenario)


def _priced_rows(chat_id: str) -> list[tuple]:
    """The chat's usage rows with a cost: (cost, input, output, cache read, messages)."""
    from storage.pg import get_conn
    with get_conn() as conn:
        return [(round(float(r["cost_usd"]), 6), r["input_tokens"], r["output_tokens"], r["cache_read"],
                 r["message_count"]) for r in conn.execute(
            "SELECT cost_usd, input_tokens, output_tokens, cache_read, message_count FROM usage_records"
            " WHERE source_id=%s AND cost_usd > 0 ORDER BY id", (chat_id,)).fetchall()]


@pytest.mark.asyncio
async def test_a_steer_in_a_turn_the_platform_goes_on_with_gives_no_card(temp_db):
    """A turn its machine's return carries on, and one the platform's own
    stop cut, are taken up again: a steer left in them is no lost message."""
    from core.events import turn_ending
    task_store.create_chat("tk-carried", "user-x", "agent-x", title="t")
    for flag in ("cut_by_machine", "cut_by_platform"):
        pump = _bare_pump("tk-carried")
        try:
            setattr(pump, flag, True)
            pump._steers_unread.append(input_queue.QueuedInput(
                queue_id="q-s", chat_id="tk-carried", author_sub="user-x", item=TurnInput("steered")))
            await pump.show_card(turn_ending.TurnEnding(reason="lost", detail="gone"),
                                 {"type": "error"})
            assert pump._steers_lost == []
        finally:
            _forget(pump)

def _steer(chat_id: str, text: str) -> input_queue.QueuedInput:
    return input_queue.QueuedInput(queue_id="q-s", chat_id=chat_id, author_sub="user-x", item=TurnInput(text))


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "carded"), [("exited", True), ("error", False)])
async def test_a_steer_accepted_as_its_turn_ends_keeps_the_endings_verdict(temp_db, reason, carded):
    """A steer recorded while its turn's ending is shown is accepted by the
    tail: one user row, and the card when the ending leaves it unread."""
    from core.events import turn_ending
    task_store.create_chat("tk-late", "user-x", "agent-x", title="t")
    pump = _bare_pump("tk-late")
    try:
        assert pump.record_steer(_steer("tk-late", "steered late"))
        await pump.show_card(turn_ending.TurnEnding(reason=reason, detail="gone"), {"type": "error"})
        await pump._persist_tail()
        await chat_writer.drain("tk-late", timeout=5)
        assert _user_rows("tk-late") == ["steered late"]
        cards = [c["message"] for c in _cards("tk-late") if c.get("reason") == "not_read"]
        assert cards == (["steered late"] if carded else [])
    finally:
        _forget(pump)


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "carded"), [("lost", True), ("error", False)])
async def test_a_steer_written_after_its_pump_is_done_keeps_the_endings_verdict(temp_db, reason, carded):
    """The engine took the steer as the pump finished: its row is written
    late, and the card follows when the ending leaves it unread."""
    from core.events import turn_ending
    task_store.create_chat("tk-after", "user-x", "agent-x", title="t")
    pump = _bare_pump("tk-after")
    try:
        await pump.show_card(turn_ending.TurnEnding(reason=reason, detail="gone"), {"type": "error"})
        await pump._persist_tail()
        qi = _steer("tk-after", "steered after")
        assert not pump.record_steer(qi)
        await input_queue.record_steer_late("tk-after", qi, pump)
        await chat_writer.drain("tk-after", timeout=5)
        assert _user_rows("tk-after") == ["steered after"]
        cards = [c["message"] for c in _cards("tk-after") if c.get("reason") == "not_read"]
        assert cards == (["steered after"] if carded else [])
    finally:
        _forget(pump)
