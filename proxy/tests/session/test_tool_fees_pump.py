"""A paid call is counted once, when the engine's own answer is there and it
worked (``core/events/tool_fees``): through the real translator, the pump and
the turn's cost job, read back from the usage rows."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from core import drain
from core.events import chat_writer, stream_pump, tool_fees
from core.events.common_events import (
    DONE,
    ERROR,
    TOOL_ANSWER,
    CommonEvent,
)
from core.events.stream_pump import ChatStreamPump, _active_pumps
from core.layers.cli.layer import cli_chunk_to_events
from core.layers.cli.translator import ClaudeCLIEventTranslator
from core.layers.codex.events import CodexEvent
from core.layers.codex.translator import CodexEventTranslator
from services.mcp import mcp_cost_engine
from services.mcp.mcp_registry import _parse_costs_block
from storage import database as task_store
from storage.pg import get_conn
from tests.session import _claude_frames as cf
from ws import wire_events as wire

TOOL = "mcp__walk-cost__make"
# 2.00 for each of a named kind, 0.25 when the answer names the quick model, else 1.00.
BLOCK = _parse_costs_block({"currency": "USD", "provider": "walk", "rules": [
    {"tool": "make", "match": {"kind": "fine"}, "amount": 2.0, "multiply_by": "count"},
    {"tool": "make", "result_has": "with Quick.", "amount": 0.25},
    {"tool": "make", "amount": 1.0},
]}, "walk-cost")


@pytest.fixture(autouse=True)
def priced(monkeypatch):
    tool_fees._books.clear()
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool", lambda name: (
        ("walk-cost", name.split("__", 2)[2], BLOCK) if name.startswith("mcp__walk-cost__") else None))


def make_pump(chat_id: str, *, session_id: str = "", hooks: bool = True, **kw) -> ChatStreamPump:
    if task_store.get_chat(chat_id) is None:
        task_store.create_chat(chat_id, "user-admin", "a1")
    producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    return ChatStreamPump(chat_id=chat_id, session_id=session_id or f"sess-{chat_id}", producer=producer,
                          event_queue=asyncio.Queue(), perm_queue=asyncio.Queue() if hooks else None, **kw)


class Claude:
    """A pump fed by Claude Code's lines, as the adapter feeds it."""

    def __init__(self, pump: ChatStreamPump):
        self.pump = pump
        self.translator = ClaudeCLIEventTranslator(pump.session_id)
        self.frames = pump.attach()

    async def feed(self, *lines) -> None:
        for line in lines:
            for chunk in self.translator.feed(line):
                for event in cli_chunk_to_events(chunk):
                    await self.pump._process_event(event)

    async def hook(self, call_id: str, text: str, *, failed: bool = False) -> None:
        await self.pump._handle_perm_event({
            "event_type": wire.ITEM_TOOL_RESULT, "tool_name": TOOL, "tool_use_id": call_id,
            "summary": "ok", "result_content": text, "is_error": failed})

    def sent(self) -> list[dict]:
        out = []
        while not self.frames.empty():
            out.append(self.frames.get_nowait())
        return out


async def ended(pump: ChatStreamPump) -> list[dict]:
    """The turn's end: its rows and its cost job, then the fees stored."""
    pump._save_turn_blocks()
    pump._submit_cost_job()
    assert await chat_writer.drain(pump.chat_id, timeout=5)
    pump.producer.cancel()
    return fees(pump.chat_id)


def fees(chat_id: str) -> list[dict]:
    with get_conn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT provider, model, cost_usd FROM usage_records WHERE source_id=%s AND provider='walk' "
            "ORDER BY id", (chat_id,)).fetchall()]


def total(chat_id: str) -> float:
    return sum(r["cost_usd"] for r in fees(chat_id))


def fee_rows(chat_id: str) -> list[dict]:
    return [json.loads(r["event_data"]) for r in task_store.get_chat_messages(chat_id)
            if r["role"] == "event" and r["event_type"] == "mcp_cost"]


async def _order(c: Claude, order: str, call_id: str, args: dict, text: str, *, failed: bool) -> None:
    """One call, its step's end before its answer, after it, or never."""
    await c.feed(*cf.step(call_id, TOOL, args))
    if order == "end first":
        await c.feed(cf.text_block(1))
    await c.feed(cf.answer(call_id, text, failed=True if failed else None))
    if order == "answer first":
        await c.feed(cf.text_block(1))


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["end first", "answer first", "no end"])
async def test_the_price_is_the_same_in_every_order(temp_db, order):
    c = Claude(make_pump(f"tf-{order[:3]}"))
    await _order(c, order, "t1", {"kind": "fine", "count": 3}, "Made 3 with Fine.", failed=False)
    await _order(c, order, "t2", {}, "Made one with Quick. Saved.", failed=False)
    assert c.pump._mcp_cost_by_key == {("walk", "", "", ""): 6.25}
    await ended(c.pump)
    assert total(c.pump.chat_id) == pytest.approx(6.25)
    assert [r["cost_usd"] for r in fee_rows(c.pump.chat_id)] == [6.0, 0.25]
    assert task_store.get_chat(c.pump.chat_id)["total_cost"] == pytest.approx(6.25)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["end first", "answer first", "no end"])
async def test_a_call_that_failed_costs_nothing_in_every_order(temp_db, order):
    c = Claude(make_pump(f"tf-f{order[:3]}"))
    await _order(c, order, "t1", {"kind": "fine", "count": 900}, "Refused: at most 4.", failed=True)
    await _order(c, order, "t2", {}, "Made one with Quick. Saved.", failed=True)
    await ended(c.pump)
    assert fees(c.pump.chat_id) == [] and fee_rows(c.pump.chat_id) == []


@pytest.mark.asyncio
async def test_the_fee_goes_out_when_the_answer_comes(temp_db):
    c = Claude(make_pump("tf-live"))
    await c.feed(*cf.step("t1", TOOL, {}), cf.text_block(1))
    assert not [f for f in c.sent() if f.get("event", {}).get("type") == "mcp_cost"]
    await c.feed(cf.answer("t1", "Made."))
    assert [f["event"] for f in c.sent() if f.get("event", {}).get("type") == "mcp_cost"] == [{
        "type": "mcp_cost", "cost_usd": 1.0, "cost_billed": True, "provider": "walk", "model": "",
        "tool": "make", "mcp": "walk-cost"}]
    c.pump.producer.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ["Error-free: saved terror.mp4", "error: none", "Error"])
async def test_a_word_of_the_text_decides_nothing(temp_db, words):
    c = Claude(make_pump(f"tf-w{len(words)}"))
    await _order(c, "end first", "t1", {}, words, failed=False)
    await ended(c.pump)
    assert total(c.pump.chat_id) == pytest.approx(1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "after", "both"])
async def test_the_hooks_item_decides_no_figure(temp_db, when):
    """What a session posts to the hook's route is for the page: another
    flag, another text or a post for a call nobody made changes nothing."""
    c = Claude(make_pump(f"tf-h{when}"))
    await c.feed(*cf.step("t1", TOOL, {}), cf.text_block(1))
    if when != "after":
        await c.hook("t1", "Made one with Quick. Saved.", failed=True)
        await c.hook("t-none", "Made.", failed=False)
    await c.feed(cf.answer("t1", "Made."))
    if when != "before":
        await c.hook("t1", "Made one with Quick. Saved.", failed=True)
    await ended(c.pump)
    assert total(c.pump.chat_id) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_a_hook_item_alone_counts_nothing(temp_db):
    c = Claude(make_pump("tf-honly"))
    await c.feed(*cf.step("t1", TOOL, {}), cf.text_block(1))
    await c.hook("t1", "Made.")
    await ended(c.pump)
    assert fees(c.pump.chat_id) == []


@pytest.mark.asyncio
async def test_a_block_saved_before_its_answer_came_is_counted(temp_db):
    """Two calls at once: the first step's block closes at the second's
    start, and a save takes it long before its answer."""
    c = Claude(make_pump("tf-save"))
    await c.feed(*cf.step("t1", TOOL, {"kind": "fine"}), *cf.step("t2", TOOL, {}, index=1))
    c.pump._save_turn_blocks()
    assert await chat_writer.drain("tf-save", timeout=5)
    await c.feed(cf.answer("t1", "Made."), cf.answer("t2", "Made."))
    await ended(c.pump)
    assert total("tf-save") == pytest.approx(3.0)


@pytest.mark.asyncio
async def test_two_calls_at_once_keep_their_own_arguments(temp_db):
    c = Claude(make_pump("tf-two"))
    await c.feed(*cf.step("t1", TOOL, {"kind": "fine", "count": 2}), *cf.step("t2", TOOL, {}, index=1))
    await c.feed(cf.answer("t2", "Made one with Quick. Saved."), cf.answer("t1", "Made."))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-two")] == [0.25, 4.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("hooks", [True, False])
async def test_the_same_frames_again_are_one_call(temp_db, hooks):
    """The whole call fed twice into one pump (a frame sent again after a
    reconnect), then into a second pump of the same process."""
    chat = f"tf-again{hooks}"
    c = Claude(make_pump(chat, session_id="s-again", hooks=hooks))
    call = [*cf.step("t1", TOOL, {"kind": "fine"}), cf.text_block(1), cf.answer("t1", "Made.")]
    await c.feed(*call, *call, cf.answer("t1", "Made."))
    await ended(c.pump)
    second = Claude(make_pump(chat, session_id="s-again", hooks=hooks))
    await second.feed(*call)
    await ended(second.pump)
    assert [r["cost_usd"] for r in fees(chat)] == [2.0]


@pytest.mark.asyncio
async def test_a_pump_counts_an_answer_once_whatever_reads_it(temp_db):
    """The pump's own mark, without the book: the event twice."""
    c = Claude(make_pump("tf-mark"))
    event = {"tool_id": "t1", "once": True, "name": TOOL, "tool_input": {}, "is_error": False, "answer": "Made."}
    for _ in range(2):
        await c.pump._process_event(CommonEvent(TOOL_ANSWER, dict(event)))
    await ended(c.pump)
    assert total("tf-mark") == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_a_restart_counts_the_turn_once(temp_db):
    """The first pump ends under a shutdown whose turn is taken back: it
    writes no cost. After the restart (a new process: no book) the replay's
    pump reads the stream alone, no hook item."""
    call = [*cf.step("t1", TOOL, {"kind": "fine"}), cf.text_block(1), cf.answer("t1", "Made.")]
    first = Claude(make_pump("tf-restart", session_id="s-restart"))
    await first.feed(*call)
    stream_pump.suppress_recovery_flush("tf-restart")
    try:
        assert await ended(first.pump) == []
    finally:
        stream_pump._recovery_suppress_flush.discard("tf-restart")
    tool_fees._books.clear()
    second = Claude(make_pump("tf-restart", session_id="s-restart", hooks=True))
    await second.feed(*call, cf.result())
    await ended(second.pump)
    assert [r["cost_usd"] for r in fees("tf-restart")] == [2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["phone", "chat"])
async def test_a_pump_that_reads_no_hook_item_counts(temp_db, source):
    """A phone call's pump and a captured wake's read no hook items."""
    c = Claude(make_pump(f"tf-nohook-{source}", hooks=False, source_type=source))
    await _order(c, "end first", "t1", {}, "Made.", failed=False)
    await ended(c.pump)
    assert total(c.pump.chat_id) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_an_answer_read_in_the_next_turn_is_counted_once(temp_db):
    """A stale line of the last turn: its call was opened by the last turn's
    translator, its answer is fed to the next one's, and then read again."""
    first = Claude(make_pump("tf-stale", session_id="s-stale"))
    await first.feed(*cf.step("t1", TOOL, {"kind": "fine"}), cf.text_block(1))
    await ended(first.pump)
    second = Claude(make_pump("tf-stale", session_id="s-stale"))
    await second.feed(cf.answer("t1", "Made."), cf.answer("t1", "Made."))
    await ended(second.pump)
    assert [r["cost_usd"] for r in fees("tf-stale")] == [2.0]


@pytest.mark.asyncio
async def test_an_answer_whose_call_was_never_seen_counts_nothing(temp_db):
    """A truncated replay starts after the call: no arguments, no price."""
    c = Claude(make_pump("tf-trunc"))
    await c.feed(cf.answer("t1", "Made."))
    await ended(c.pump)
    assert fees("tf-trunc") == []


@pytest.mark.asyncio
async def test_a_stop_counts_what_was_answered_and_nothing_else(temp_db, caplog):
    c = Claude(make_pump("tf-stop"))
    await c.feed(*cf.step("t1", TOOL, {}), *cf.step("t2", TOOL, {"kind": "fine"}, index=1))
    await c.feed(cf.answer("t1", "Made."))
    c.pump._task = asyncio.current_task()
    with caplog.at_level(logging.WARNING, logger="otodock"):
        await c.pump._persist_tail()
    assert await chat_writer.drain("tf-stop", timeout=5)
    assert total("tf-stop") == pytest.approx(1.0)
    said = [r.getMessage() for r in caplog.records if "no answer" in r.getMessage()]
    assert said == ["chat=tf-stop: paid tool calls had no answer when the reply ended: walk-cost"]


@pytest.mark.asyncio
async def test_a_turn_left_to_its_replay_says_nothing(temp_db, caplog):
    c = Claude(make_pump("tf-kept"))
    await c.feed(*cf.step("t1", TOOL, {}))
    stream_pump.suppress_recovery_flush("tf-kept")
    try:
        with caplog.at_level(logging.WARNING, logger="otodock"):
            c.pump._tell_unanswered()
    finally:
        stream_pump._recovery_suppress_flush.discard("tf-kept")
        c.pump.producer.cancel()
    assert not [r for r in caplog.records if "no answer" in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [False, True])
async def test_the_platforms_stop_names_what_nothing_reads_again(temp_db, monkeypatch, caplog, marked):
    """A turn the platform's stop cut is read again only where its chat is
    marked for a replay: a Direct LLM turn and one the engine started by
    itself are not."""
    monkeypatch.setattr(drain, "_stopping", True)
    c = Claude(make_pump("tf-ending"))
    await c.feed(*cf.step("t1", TOOL, {}), cf.called("s1", TOOL, {}, parent="toolu_agent"))
    assert c.pump._keeps_open_turn()
    if marked:
        stream_pump.suppress_recovery_flush("tf-ending")
    try:
        c.pump._tell_unanswered()
    finally:
        stream_pump._recovery_suppress_flush.discard("tf-ending")
        c.pump.producer.cancel()
    assert len([r for r in caplog.records if "no answer" in r.getMessage()]) == (0 if marked else 1)
    # What a mark left unnamed is named when its chat is not marked.
    if marked:
        c.pump._tell_unanswered()
        assert "had no answer when the reply ended: walk-cost" in caplog.text


@pytest.mark.asyncio
async def test_a_tool_with_no_price_is_not_named_at_the_end(temp_db, caplog):
    c = Claude(make_pump("tf-free"))
    await c.feed(*cf.step("t1", "mcp__other__thing", {}))
    with caplog.at_level(logging.WARNING, logger="otodock"):
        c.pump._tell_unanswered()
    c.pump.producer.cancel()
    assert not [r for r in caplog.records if "no answer" in r.getMessage()]


@pytest.mark.asyncio
async def test_an_error_after_the_answer_keeps_the_count(temp_db):
    """The whole loop: the answer, then the engine's ERROR ends the turn."""
    pump = make_pump("tf-error")
    c = Claude(pump)
    _active_pumps["tf-error"] = pump
    for line in (*cf.step("t1", TOOL, {"kind": "fine"}), cf.text_block(1), cf.answer("t1", "Made.")):
        for chunk in c.translator.feed(line):
            for event in cli_chunk_to_events(chunk):
                await pump.event_queue.put(event)
    await pump.event_queue.put(CommonEvent(ERROR, {"message": "the engine died"}))
    try:
        await asyncio.wait_for(pump.start(), timeout=10)
        assert await chat_writer.drain("tf-error", timeout=5)
    finally:
        _active_pumps.pop("tf-error", None)
        pump.producer.cancel()
    assert total("tf-error") == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_a_steer_and_a_second_turn_stay_one_book(temp_db):
    """An answer after a DONE, in the next engine turn of the same pump."""
    c = Claude(make_pump("tf-turns"))
    await c.feed(*cf.step("t1", TOOL, {"kind": "fine"}), cf.text_block(1))
    await c.pump._process_event(CommonEvent(DONE, {}))
    await c.feed(cf.answer("t1", "Made."))
    await ended(c.pump)
    assert total("tf-turns") == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_a_large_answer_is_priced_by_its_arguments(temp_db):
    """Claude Code replaces a large result's text, and it is no error: a row
    on the arguments prices it, and a ``result_has`` row does not see it."""
    c = Claude(make_pump("tf-large"))
    await _order(c, "end first", "t1", {"kind": "fine"},
                 "Error: result (90,000 characters) exceeds maximum allowed tokens. Output has been saved to /x",
                 failed=False)
    await ended(c.pump)
    assert total("tf-large") == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_an_answer_with_no_text_counts(temp_db):
    c = Claude(make_pump("tf-notext"))
    await c.feed(*cf.step("t1", TOOL, {}))
    line = cf.answer("t1", "")
    line["message"]["content"][0]["content"] = [{"type": "image", "source": {"type": "base64", "data": "x"}}]
    await c.feed(line)
    await ended(c.pump)
    assert total("tf-notext") == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_the_answer_reaches_no_frame_no_row_and_no_log(temp_db, caplog):
    c = Claude(make_pump("tf-quiet"))
    with caplog.at_level(logging.DEBUG):
        await c.feed(*cf.step("t1", TOOL, {}), cf.text_block(1), cf.answer("t1", "the-words-of-the-answer"))
        await ended(c.pump)
    rows = json.dumps([dict(r) for r in task_store.get_chat_messages("tf-quiet")], default=str)
    assert "the-words-of-the-answer" not in json.dumps(c.sent(), default=str) + rows + caplog.text
    assert TOOL_ANSWER not in wire.WIRE_OF_EVENT


@pytest.mark.asyncio
async def test_a_line_nobody_can_read_ends_no_turn(temp_db, caplog):
    c = Claude(make_pump("tf-odd"))
    await c.feed(*cf.step("t1", TOOL, {}))
    line = cf.answer("t1", "")
    line["message"]["content"][0]["content"] = [{"type": "text", "text": None}]
    await c.feed(line, cf.text_block(1))
    assert "could not be read" in caplog.text
    await ended(c.pump)
    assert fees("tf-odd") == []


# --- Codex: the completed item is the answer -----------------------------------


class Codex:
    """A pump fed by Codex's item notifications, as the adapter feeds it."""

    def __init__(self, pump: ChatStreamPump):
        self.pump = pump
        self.translator = CodexEventTranslator(session_id=pump.session_id)
        self.frames = pump.attach()

    async def _note(self, method: str, item: dict) -> None:
        for event in self.translator.translate(CodexEvent(type=method, data={"threadId": "t-main", "item": item})):
            await self.pump._process_event(event)

    async def start(self, call_id: str, args: dict | None) -> None:
        await self._note("item/started", _item(call_id, args, status="inProgress"))

    async def end(self, call_id: str, args: dict | None, *blocks, status: str = "completed", error: dict | None = None,
                  **result) -> None:
        await self._note("item/completed", _item(
            call_id, args, status=status, error=error,
            result=None if error else {"content": list(blocks), **result}))

    async def call(self, call_id: str, args: dict | None, *blocks, **kw) -> None:
        await self.start(call_id, args)
        await self.end(call_id, args, *blocks, **kw)


def _item(call_id: str, args, **kw) -> dict:
    return {"type": "mcpToolCall", "id": call_id, "server": "walk-cost", "tool": "make", "arguments": args, **kw}


def _said(text: str) -> dict:
    return {"type": "text", "text": text}


PICTURE = {"type": "image", "data": "AAAA", "mimeType": "image/png"}


@pytest.mark.asyncio
async def test_codex_counts_what_worked_and_nothing_that_failed(temp_db):
    c = Codex(make_pump("tf-codex"))
    await c.call("c1", {"kind": "fine"}, _said("Made."))
    await c.call("c2", {"kind": "fine"}, _said("Refused."), isError=True)
    await c.call("c3", {"kind": "fine"}, _said("Refused."), status="failed")
    await c.call("c4", {"kind": "fine"}, status="failed", error={"message": "rpc failure"})
    await c.call("c5", {"kind": "fine"}, error={"code": -32603})
    await c.call("c6", {"kind": "fine"}, PICTURE, isError=True)
    await c.call("c7", {}, _said("Made one with Quick. Saved."))
    await c.call("c8", {}, _said("Error-free: made terror.mp4"))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codex")] == [2.0, 0.25, 1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocks", [(), (_said(""),), (PICTURE,), ({"type": "resource", "resource": {"uri": "x"}},)])
async def test_a_codex_call_that_worked_counts_whatever_it_answered(temp_db, monkeypatch, caplog, blocks):
    """No text and no picture too. Each is an answer, so none is named as one without."""
    from services.mcp import result_files

    async def keep_blocks(*a, **kw):
        return None
    monkeypatch.setattr(result_files, "keep_blocks", keep_blocks)
    c = Codex(make_pump("tf-codexpic"))
    await c.call("c1", {"kind": "fine"}, *blocks)
    c.pump._tell_unanswered()
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codexpic")] == [2.0] and "no answer" not in caplog.text


@pytest.mark.asyncio
async def test_a_codex_call_that_failed_with_no_text_is_answered_and_free(temp_db, caplog):
    c = Codex(make_pump("tf-codexfail"))
    await c.call("c1", {"kind": "fine"}, status="failed")
    c.pump._tell_unanswered()
    await ended(c.pump)
    assert fee_rows("tf-codexfail") == [] and "no answer" not in caplog.text


@pytest.mark.asyncio
async def test_a_price_of_zero_is_no_fee(temp_db, monkeypatch):
    """No frame, no row of its own and no usage row."""
    free = _parse_costs_block({"currency": "USD", "provider": "walk", "rules": [
        {"tool": "make", "amount": 0.0}]}, "walk-cost")
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool", lambda name: ("walk-cost", "make", free))
    c = Claude(make_pump("tf-zero"))
    await c.feed(*cf.step("t1", TOOL, {}), cf.answer("t1", "Made."))
    assert not [f for f in c.sent() if f.get("event", {}).get("type") == "mcp_cost"]
    await ended(c.pump)
    assert fee_rows("tf-zero") == [] and fees("tf-zero") == []


@pytest.mark.asyncio
async def test_a_codex_answer_fed_again_is_one(temp_db):
    """A completion that comes again has no start of its own."""
    c = Codex(make_pump("tf-codex2"))
    await c.call("c1", {}, _said("Made."))
    await c.end("c1", {}, _said("Made."))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codex2")] == [1.0]


@pytest.mark.asyncio
async def test_a_codex_call_that_starts_under_an_answered_id_is_another_call(temp_db):
    """A model server that numbers its calls from the start again."""
    c = Codex(make_pump("tf-codex4"))
    await c.call("call_1", {}, _said("Made."))
    await c.call("call_1", {"kind": "fine"}, _said("Made."))
    await c.call("call_1", {"kind": "fine"}, _said("Refused."), isError=True)
    await c.end("call_1", {"kind": "fine"}, _said("Made."))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codex4")] == [1.0, 2.0]


@pytest.mark.asyncio
async def test_a_codex_answer_after_its_turn_ended_counts_by_its_own_arguments(temp_db):
    """The next turn's pump saw no start of the call."""
    c = Codex(make_pump("tf-codex5"))
    await c.end("c1", {"kind": "fine", "count": 3}, _said("Made."))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codex5")] == [6.0]


@pytest.mark.asyncio
async def test_two_codex_calls_of_one_tool_at_once_keep_their_own_arguments(temp_db):
    """Both start before either ends, and the second ends first."""
    c = Codex(make_pump("tf-codex3"))
    calls = {"c1": {"kind": "fine", "count": 2}, "c2": {}}
    for call_id, args in calls.items():
        await c.start(call_id, args)
    assert [t["tool_input"] for t in c.pump._active_tools.values()] == [{"kind": "fine", "count": 2}, {}]
    for call_id in ("c2", "c1"):
        await c.end(call_id, calls[call_id], _said("Made."))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codex3")] == [1.0, 4.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("args", "price"), [(None, [1.0]), ({}, [1.0]), ("words", []), ([1], [])])
async def test_a_codex_calls_arguments_are_its_items_own(temp_db, args, price):
    c = Codex(make_pump("tf-codex6"))
    await c.call("c1", args, _said("Made."))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codex6")] == price


@pytest.mark.asyncio
async def test_a_codex_answer_reaches_no_frame_and_no_row(temp_db):
    c = Codex(make_pump("tf-codex7"))
    await c.call("c1", {"kind": "fine", "prompt": "the-words-of-the-call"}, _said("the-words-of-the-answer"))
    sent = []
    while not c.frames.empty():
        sent.append(c.frames.get_nowait())
    assert "tool_answer" not in json.dumps(sent, default=str) + json.dumps(c.pump._turn_blocks, default=str)
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-codex7")] == [2.0]


# --- the failure flag on the frame a page reads --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [True, False])
async def test_the_frame_a_page_reads_carries_the_flag(temp_db, failed):
    c = Claude(make_pump(f"tf-flag{failed}"))
    await c.feed(*cf.step("t1", TOOL, {}))
    await c.hook("t1", "words", failed=failed)
    codex = Codex(make_pump(f"tf-flagc{failed}"))
    await codex.call("c1", {}, _said("words"), isError=failed)
    sent = c.sent()
    while not codex.frames.empty():
        sent.append(codex.frames.get_nowait())
    got = [f["event"] for f in sent if f.get("event", {}).get("type") == wire.TOOL_RESULT]
    assert [g["is_error"] for g in got] == [failed, failed]
    assert got[1]["summary"] == ("error: words" if failed else "ok")
    c.pump.producer.cancel()
    codex.pump.producer.cancel()
