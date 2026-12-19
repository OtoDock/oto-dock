"""A sub-agent's paid call on Claude Code: in a turn, beside the main agent's,
and answered between two turns, where no translator reads the line."""

from __future__ import annotations

import asyncio
import json

import pytest
import pytest_asyncio

from core.events import chat_writer, tool_fees
from core.events.stream_pump import _active_pumps
from core.session import background_frames, transcript_tailer
from core.session.session_state import _subagent_registries, get_subagent_registry
from services.mcp import mcp_cost_engine
from services.mcp.mcp_registry import _parse_costs_block
from storage import database as task_store
from storage.pg import get_conn
from tests._terminal import close_all
from tests.session import _claude_frames as cf
from tests.session.test_tool_fees_pump import (  # noqa: F401  # an autouse fixture
    TOOL,
    Claude,
    ended,
    fee_rows,
    fees,
    make_pump,
    priced,
    total,
)

AGENT_CALL = "toolu_agent"


@pytest.fixture
def chat(temp_db):
    """A chat whose session had a turn: the registry knows the chat."""
    sid = "s-sub"
    task_store.create_chat("tf-sub", "user-admin", "a1")
    get_subagent_registry(sid).chat_id = "tf-sub"
    yield "tf-sub", sid
    _subagent_registries.pop(sid, None)
    _active_pumps.pop("tf-sub", None)


async def _between(sid: str, *lines) -> None:
    for line in lines:
        background_frames.resolve_background_frame(sid, line)
    assert await chat_writer.drain("tf-sub", timeout=5)


def _sub_call(call_id: str, args: dict, text: str = "Made.", *, failed: bool | None = None) -> list[dict]:
    return [cf.called(call_id, TOOL, args, parent=AGENT_CALL),
            cf.answer(call_id, text, failed=failed, parent=AGENT_CALL)]


@pytest.mark.asyncio
async def test_a_sub_agents_call_counts_beside_the_main_agents(temp_db):
    c = Claude(make_pump("tf-in"))
    await c.feed(*cf.step("t1", TOOL, {}), cf.called("s1", TOOL, {"kind": "fine", "count": 2}, parent=AGENT_CALL),
                 cf.answer("t1", "Made."), cf.answer("s1", "Made.", parent=AGENT_CALL),
                 *_sub_call("s2", {"kind": "fine"}, "Refused.", failed=True))
    await ended(c.pump)
    assert [r["cost_usd"] for r in fee_rows("tf-in")] == [1.0, 4.0]


@pytest.mark.asyncio
async def test_a_sub_agents_call_is_no_step_of_the_chat(temp_db):
    c = Claude(make_pump("tf-nostep"))
    await c.feed(*_sub_call("s1", {}))
    assert [f["event"]["type"] for f in c.sent() if f["pump_type"] == "ws_event"] == ["mcp_cost"]
    assert [b["type"] for b in c.pump._turn_blocks] == ["mcp_cost"]
    c.pump.producer.cancel()


@pytest.mark.asyncio
async def test_a_call_answered_between_turns_is_counted_once(chat, monkeypatch):
    """Its line comes when no pump lives, and is read twice."""
    chat_id, sid = chat
    pushed = []
    monkeypatch.setattr("core.events.fees_between_turns._push_to_chat", lambda c, f: pushed.append((c, f["cost_usd"])))
    await _between(sid, *_sub_call("s1", {"kind": "fine"}), *_sub_call("s1", {"kind": "fine"}))
    assert [r["cost_usd"] for r in fees(chat_id)] == [2.0]
    assert [r["cost_usd"] for r in fee_rows(chat_id)] == [2.0]
    assert task_store.get_chat(chat_id)["total_cost"] == pytest.approx(2.0)
    assert pushed == [(chat_id, 2.0)]


@pytest.mark.asyncio
async def test_a_call_opened_in_a_turn_and_answered_after_it(chat):
    chat_id, sid = chat
    c = Claude(make_pump(chat_id, session_id=sid))
    await c.feed(cf.called("s1", TOOL, {"kind": "fine"}, parent=AGENT_CALL))
    await ended(c.pump)
    await _between(sid, cf.answer("s1", "Made.", parent=AGENT_CALL))
    assert [r["cost_usd"] for r in fees(chat_id)] == [2.0]


@pytest.mark.asyncio
async def test_a_late_answer_of_the_main_agent_is_counted_too(chat, caplog):
    """The reply's line says no answer had come when it ended, the answer's
    line that it is counted: both name the tool's MCP and neither its words."""
    caplog.set_level("INFO", logger="otodock")
    chat_id, sid = chat
    c = Claude(make_pump(chat_id, session_id=sid))
    await c.feed(*cf.step("t1", TOOL, {"kind": "the-words-of-the-call"}))
    c.pump._tell_unanswered()
    await ended(c.pump)
    await _between(sid, cf.answer("t1", "the-words-of-the-answer"))
    assert total(chat_id) == pytest.approx(1.0)
    assert [r.getMessage() for r in caplog.records if "paid tool call" in r.getMessage()] == [
        "chat=tf-sub: paid tool calls had no answer when the reply ended: walk-cost",
        "chat=tf-sub: a paid tool call answered between turns is counted: walk-cost"]
    assert "the-words-of" not in caplog.text


def _told(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "no answer" in r.getMessage()]


@pytest.mark.asyncio
async def test_a_sub_agents_call_with_no_answer_is_named_once(chat, caplog):
    """A Stop or the session's end in the middle of it. A later reply of the
    session does not name it again, and its late answer is counted."""
    chat_id, sid = chat
    c = Claude(make_pump(chat_id, session_id=sid))
    await c.feed(cf.called("s1", TOOL, {"kind": "the-words-of-the-call"}, parent=AGENT_CALL),
                 *_sub_call("s2", {}), cf.called("s3", "mcp__other__thing", {}, parent=AGENT_CALL))
    c.pump._tell_unanswered()
    await ended(c.pump)
    again = Claude(make_pump(chat_id, session_id=sid))
    again.pump._tell_unanswered()
    again.pump.producer.cancel()
    assert _told(caplog) == ["chat=tf-sub: paid tool calls had no answer when the reply ended: walk-cost"]
    await _between(sid, cf.answer("s1", "Made.", parent=AGENT_CALL))
    assert [r["cost_usd"] for r in fee_rows(chat_id)] == [1.0, 1.0] and "the-words-of" not in caplog.text
    # A new call of the same session is named by its own reply.
    last = Claude(make_pump(chat_id, session_id=sid))
    await last.feed(cf.called("s4", TOOL, {}, parent=AGENT_CALL))
    last.pump._tell_unanswered()
    last.pump.producer.cancel()
    assert len(_told(caplog)) == 2


@pytest.mark.asyncio
async def test_a_counted_call_of_a_sub_agent_is_never_named(chat, caplog):
    chat_id, sid = chat
    c = Claude(make_pump(chat_id, session_id=sid))
    await c.feed(*cf.step("t1", TOOL, {}), *_sub_call("s1", {"kind": "fine"}), cf.answer("t1", "Made."),
                 *_sub_call("s2", {}, "Refused.", failed=True))
    c.pump._tell_unanswered()
    await ended(c.pump)
    assert total(chat_id) == pytest.approx(3.0) and _told(caplog) == []


@pytest.mark.asyncio
async def test_a_failed_call_between_turns_costs_nothing(chat):
    chat_id, sid = chat
    await _between(sid, *_sub_call("s1", {"kind": "fine"}, "Refused.", failed=True))
    assert fees(chat_id) == [] and fee_rows(chat_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mine", [True, False])
async def test_a_running_pump_of_the_session_takes_the_answer(chat, mine):
    """The turn's own drains read such a line while its pump lives: the fee
    ends with that turn (a replay of it counts it again, once). A pump of
    another session of the chat takes nothing."""
    chat_id, sid = chat
    pump = make_pump(chat_id, session_id=sid if mine else "s-other")
    _active_pumps[chat_id] = pump
    await _between(sid, *_sub_call("s1", {"kind": "fine"}))
    assert [r["cost_usd"] for r in fees(chat_id)] == ([] if mine else [2.0])
    while not pump.event_queue.empty():
        await pump._process_event(pump.event_queue.get_nowait())
    await ended(pump)
    assert [r["cost_usd"] for r in fees(chat_id)] == [2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("over", ["the producer", "the pump"])
async def test_a_pump_that_reads_no_more_takes_nothing(chat, over):
    """The fee is counted here. A pump still ending is the turn the call
    answers, so its own rule names the person (``turn_holder.call_person``:
    here the typist of the lane its run is); one that ended names nobody,
    and the fee is the chat owner's."""
    chat_id, sid = chat
    pump = make_pump(chat_id, session_id=sid)
    pump.fee_person = "sub-t"
    _active_pumps[chat_id] = pump
    if over == "the pump":
        pump._done = True
    else:
        pump.producer.cancel()
        await asyncio.wait({pump.producer})
    await _between(sid, *_sub_call("s1", {"kind": "fine"}))
    assert pump.event_queue.empty() and [r["cost_usd"] for r in fees(chat_id)] == [2.0]
    assert [o[0] for o in _fee_owners(chat_id)] == ["sub-t" if over == "the producer" else "user-admin"]
    pump.producer.cancel()


@pytest.mark.asyncio
async def test_a_session_with_no_chat_is_said_and_not_counted(temp_db, caplog):
    await _between("s-nobody", *_sub_call("s1", {}))
    for _ in range(100):            # its record is read off the loop
        if "no chat known is not counted" in caplog.text:
            break
        await asyncio.sleep(0.05)
    assert "no chat known is not counted" in caplog.text


def test_a_fee_names_no_subscription():
    """A tool's fee is no use of a seat: it counts in no account's window."""
    from core.events.pump_rows import fee_row
    assert "source_key" not in fee_row({}, "walk", "", 1.0)


@pytest.mark.asyncio
async def test_a_reader_that_fails_to_count_goes_on(chat, monkeypatch, caplog):
    def boom(*a):
        raise RuntimeError("store down")
    monkeypatch.setattr(tool_fees, "claude_answers", boom)
    assert background_frames.resolve_background_frame("s-sub", _sub_call("s1", {})[1]) == "background"
    assert "was not counted" in caplog.text


# --- the book ------------------------------------------------------------------


def test_the_book_holds_priced_calls_alone_and_its_bounds(monkeypatch):
    tool_fees.claude_answers("s-free", cf.called("t1", "mcp__other__thing", {"big": "x" * 100}))
    tool_fees.claude_answers("s-free", cf.called("t2", "Bash", {"command": "ls"}))
    assert "s-free" not in tool_fees._books
    monkeypatch.setattr(tool_fees, "_BOOKS_MAX", 2)
    tool_fees.claude_answers("s-long", cf.called("t1", TOOL, {"kind": "fine"}))
    for n in range(5):
        tool_fees.claude_answers(f"s{n}", cf.called("t1", TOOL, {}))
        tool_fees.claude_answers(f"s{n}", cf.answer("t1", "Made."))
    # A call that runs long keeps its book however many sessions pass.
    assert "s-long" in tool_fees._books and len(tool_fees._books) == 2
    assert [a["tool_input"] for a in tool_fees.claude_answers("s-long", cf.answer("t1", "Made."))] == [{"kind": "fine"}]


def test_the_book_bounds_what_one_session_writes(monkeypatch):
    monkeypatch.setattr(tool_fees, "_OPEN_MAX", 3)
    monkeypatch.setattr(tool_fees, "_ANSWERED_MAX", 2)
    book = tool_fees.CallBook()
    for n in range(6):
        book.opened(f"t{n}", TOOL, {})
    assert list(book._open) == ["t3", "t4", "t5"] and book.answered("t0") is None
    for n in (3, 4, 5):
        assert book.answered(f"t{n}") == (TOOL, {})
    assert list(book._answered) == ["t4", "t5"]


def _answered_call(args: dict) -> dict:
    tool_fees._books.clear()
    tool_fees.claude_answers("s-kept", cf.called("t1", TOOL, args))
    return tool_fees.claude_answers("s-kept", cf.answer("t1", "Made."))[0]["tool_input"]


@pytest.mark.parametrize("args", [
    {"kind": "fine", "count": 3, "prompt": "x" * 3_000_000},
    {"kind": "fine", "count": "2", "picture": {"data": "x" * 3_000_000}, "more": ["y"] * 100_000},
    {"kind": " " * 2_000_000 + "FINE" + " " * 2_000_000, "count": 2},
    {"kind": "fine" + " " * 2_000_000 + "x"},
    {"kind": "fine" * 600_000}, {"kind": ["fine"] * 100_000}, {"kind": {"fine": "x" * 2_000_000}}, {"kind": ""},
    {"kind": " " * 2_000_000},
    {"kind": "fine", "count": "0" * 4000 + "7"}, {"kind": "fine", "count": " " * 2_000_000 + "7"},
    {"kind": "fine", "count": "-" + "0" * 4000 + "7"}, {"kind": "fine", "count": "1_" * 700 + "1"},
    {"kind": "fine", "count": "9" * 4200}, {"kind": "fine", "count": "9" * 2_000_000},
    {"kind": "fine", "count": "0" * 2_000_000 + "7"}, {"kind": "fine", "count": "0" * 900 + "7.5"},
    {"kind": "fine", "count": [4] * 100_000}, {"kind": "fine", "count": {"n": 4}},
    {"kind": "fine", "count": True}, {"kind": "fine", "count": None}, {"kind": "fine", "count": 2.7},
    {"kind": 5}, {"kind": None}, {},
])
def test_a_book_keeps_what_a_price_reads_and_no_more(args):
    """A call costs what its whole arguments cost, however large they are."""
    kept = _answered_call(args)
    assert set(kept) <= {"kind", "count"}
    assert len(json.dumps(kept, default=repr)) < 10_000
    assert tool_fees.fee_of(TOOL, kept, "Made.") == tool_fees.fee_of(TOOL, args, "Made.")


@pytest.mark.parametrize("wanted", ["w" * 2000, "İ" * 2000])
def test_a_rules_long_value_is_never_cut(monkeypatch, wanted):
    block = _parse_costs_block({"currency": "USD", "provider": "walk", "rules": [
        {"tool": "other", "match": {"elsewhere": "x"}, "amount": 9.0},
        {"tool": "*", "match": {"kind": ["plain", "7", wanted]}, "amount": 3.0}, {"tool": "make", "amount": 1.0}]}, "walk-cost")
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool", lambda name: ("walk-cost", "make", block))
    for given, price in ((wanted, 3.0), (wanted.lower(), 3.0), (wanted + "x", 1.0), (wanted + " x", 1.0),
                         (wanted + "  ", 3.0), ("plain", 3.0), ("7", 3.0), ("0" * 4200 + "7", 1.0)):
        kept = _answered_call({"kind": given, "elsewhere": "x"})
        assert set(kept) == {"kind"}
        assert tool_fees.fee_of(TOOL, kept, "Made.").amount == price


def test_a_call_with_no_engines_id_or_name_is_not_kept():
    for line in (cf.called("t" * 1000, TOOL, {}), cf.called("t1", TOOL + "x" * 1000, {})):
        tool_fees.claude_answers("s-long-id", line)
    assert "s-long-id" not in tool_fees._books


def test_a_block_nobody_can_read_costs_no_other_call_its_answer(caplog):
    for n in (1, 2):
        tool_fees.claude_answers("s-bad", cf.called(f"t{n}", TOOL, {"kind": "fine"}))
    line = cf.answer("t1", "Made.")
    line["message"]["content"][0]["content"] = [{"type": "text", "text": 5}]
    line["message"]["content"] += cf.answer("t2", "Made.")["message"]["content"]
    assert [a["tool_id"] for a in tool_fees.claude_answers("s-bad", line)] == ["t2"]
    assert "could not be read" in caplog.text


@pytest.mark.parametrize("given", [None, "words", ["fine"]])
def test_a_call_whose_arguments_are_no_object_has_no_price(caplog, given):
    with caplog.at_level("DEBUG", logger="otodock"):
        assert tool_fees.fee_of(TOOL, given, "Made.") is None
    assert [r.levelname for r in caplog.records if "no object" in r.getMessage()] == ["DEBUG"]
    assert tool_fees.fee_of("Bash", given, "Made.") is None


def test_a_call_whose_price_cannot_be_looked_up_costs_no_other_call(monkeypatch, caplog):
    real = mcp_cost_engine.find_costs_block_for_tool

    def find(name):
        if name.endswith("broken"):
            raise RuntimeError("no manifest")
        return real(name)
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool", find)
    line = cf.called("t1", "mcp__walk-cost__broken", {})
    line["message"]["content"] += cf.called("t2", TOOL, {"kind": "fine"})["message"]["content"]
    tool_fees.claude_answers("s-lookup", line)
    assert [a["tool_id"] for a in tool_fees.claude_answers("s-lookup", cf.answer("t2", "Made."))] == ["t2"]
    assert "could not be read" in caplog.text


@pytest.mark.parametrize("line", [
    None, [], {}, {"type": "assistant"}, {"type": "user", "message": {"content": "words"}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "", "name": TOOL, "input": {}}]}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": TOOL, "input": "x"}]}},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": None, "input": {}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": None}]}},
])
def test_a_line_of_another_shape_is_no_answer(line):
    assert tool_fees.claude_answers("s-shape", line) == [] and "s-shape" not in tool_fees._books


@pytest.mark.asyncio
async def test_a_jobs_fee_is_counted_on_the_owner_its_caller_holds(chat, monkeypatch):
    """A tool's job hands the owner written when it opened: the usage row is
    that owner's, never one read from the session at the count."""
    from core.events import fees_between_turns
    from storage.pg import get_conn
    chat_id, _sid = chat
    pushed = []
    monkeypatch.setattr("core.events.fees_between_turns._push_to_chat", lambda c, f: pushed.append((c, f["cost_usd"])))
    owner = {"user_sub": "ana", "agent": "a1", "scope": "user", "source_type": "chat", "source_id": chat_id}
    fee = tool_fees.Fee(amount=1.5, provider="walk", model="seedance", tool="generate_video", mcp="walk-mcp")
    await fees_between_turns.count(chat_id, fee, owner)
    assert [r["cost_usd"] for r in fees(chat_id)] == [1.5] and [r["cost_usd"] for r in fee_rows(chat_id)] == [1.5]
    with get_conn() as conn:
        assert conn.execute("SELECT user_sub FROM usage_records WHERE source_id=%s AND provider='walk'",
                            (chat_id,)).fetchone()["user_sub"] == "ana"
    assert task_store.get_chat(chat_id)["total_cost"] == pytest.approx(1.5)
    assert pushed == [(chat_id, 1.5)]


# -- a Codex sub-agent's completed call, counted once by its key --------------

def _codex_child(thread: str, call: str = "c1", *, failed: bool = False, sid: str = "s-sub") -> dict:
    return {"tool_id": f"{thread}:{call}", "once": True, "name": TOOL, "is_error": failed,
            "tool_input": {"kind": "fine"}, "answer": "Made.", "call_key": f"{sid}:{thread}:{call}"}


async def _count(sid: str, *answers, chat_id: str = "tf-sub") -> None:
    from core.events import fees_between_turns
    for answer in answers:
        fees_between_turns.count_answer(sid, answer)
    assert await chat_writer.drain(chat_id, timeout=5)


@pytest.mark.asyncio
async def test_a_fee_booked_twice_for_one_call_is_one(chat, monkeypatch):
    """Read again (a restart, a second reader): one fee, one row, one push."""
    chat_id, sid = chat
    pushed = []
    monkeypatch.setattr("core.events.fees_between_turns._push_to_chat", lambda c, f: pushed.append(c))
    await _count(sid, _codex_child("thr-a"), _codex_child("thr-a"))
    await asyncio.sleep(0)
    assert [r["cost_usd"] for r in fees(chat_id)] == [2.0]
    assert [r["cost_usd"] for r in fee_rows(chat_id)] == [2.0]
    assert task_store.get_chat(chat_id)["total_cost"] == pytest.approx(2.0)
    assert pushed == [chat_id]


@pytest.mark.asyncio
async def test_the_same_call_id_on_another_thread_is_its_own_call(chat):
    chat_id, sid = chat
    await _count(sid, _codex_child("thr-a"), _codex_child("thr-b"))
    assert [r["cost_usd"] for r in fees(chat_id)] == [2.0, 2.0]


@pytest.mark.asyncio
async def test_a_failed_sub_agent_call_costs_nothing(chat):
    chat_id, sid = chat
    await _count(sid, _codex_child("thr-a", failed=True))
    assert fees(chat_id) == []


@pytest.mark.asyncio
async def test_a_fee_with_no_registry_finds_its_chat_by_session(temp_db, monkeypatch):
    """A session taken back idle after a restart: no registry yet, its chat
    is the one its record names, read off the event loop."""
    import threading
    task_store.create_chat("tf-norec", "user-admin", "a1")
    task_store.update_chat("tf-norec", session_id="s-norec")
    on_loop: list[bool] = []
    real = task_store.get_chat_by_session

    def _read(sid):
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real(sid)
    monkeypatch.setattr(task_store, "get_chat_by_session", _read)
    from core.events import fees_between_turns
    fees_between_turns.count_answer("s-norec", _codex_child("thr-a", sid="s-norec"))
    for _ in range(100):
        if fees("tf-norec"):
            break
        await asyncio.sleep(0.05)
    assert await chat_writer.drain("tf-norec", timeout=5)
    assert [r["cost_usd"] for r in fees("tf-norec")] == [2.0]
    assert on_loop == [False]


@pytest.mark.asyncio
async def test_the_guard_and_the_fee_land_together(chat, monkeypatch):
    """A failure inside the booking writes nothing, its guard included: the
    call is counted when it is read again."""
    from storage.chat import db_chats
    chat_id, sid = chat
    real = db_chats.add_chat_message_on

    def _broken(*a, **k):
        raise RuntimeError("the row failed")
    monkeypatch.setattr(db_chats, "add_chat_message_on", _broken)
    await _count(sid, _codex_child("thr-a"))
    assert fees(chat_id) == [] and fee_rows(chat_id) == []
    assert not task_store.get_chat(chat_id).get("total_cost")
    monkeypatch.setattr(db_chats, "add_chat_message_on", real)
    await _count(sid, _codex_child("thr-a"))
    assert [r["cost_usd"] for r in fees(chat_id)] == [2.0]


# -- a Claude Code terminal's own paid calls ------------------------------------

@pytest_asyncio.fixture
async def terminal(chat):
    """The chat's session as a terminal: its transcript's batches fold on the
    event loop as every tail path's do (``_fold_tail_result``). As a real
    terminal's, its registry knows no chat (only a pump tells it one) and the
    chat's row names the session."""
    from core import concurrency
    from core.session import interactive_session
    from tests._terminal import register
    chat_id, sid = chat
    get_subagent_registry(sid).chat_id = ""
    task_store.update_chat(chat_id, session_id=sid)
    concurrency.init()
    interactive_session._lock = None
    real_live = concurrency._live_available_mb
    concurrency._live_available_mb = lambda: 32768
    term = await register(session_id=sid, chat_id=chat_id, agent_name="agent")
    yield term
    concurrency._live_available_mb = real_live
    await close_all(reason="test-teardown")
    interactive_session._sessions.clear()
    transcript_tailer._tool_events.pop(sid, None)


async def _terminal_reads(term, *frames, sidechain: bool = False) -> None:
    lines = [json.dumps({**f, "isSidechain": True} if sidechain else f) for f in frames]
    term._fold_tail_result(await asyncio.to_thread(transcript_tailer.tail_lines, term.session_id, term.chat_id, lines))
    assert await chat_writer.drain(term.chat_id, timeout=5)


def _terminal_call(call_id: str, args: dict, text: str = "Made.", *, failed: bool | None = None) -> list[dict]:
    return [cf.called(call_id, TOOL, args), cf.answer(call_id, text, failed=failed)]


@pytest.mark.asyncio
async def test_a_terminals_paid_call_is_counted_once(terminal):
    await _terminal_reads(terminal, *_terminal_call("t1", {"kind": "fine", "count": 2}))
    assert [r["cost_usd"] for r in fees(terminal.chat_id)] == [4.0]
    assert [r["call_key"] for r in fee_rows(terminal.chat_id)] == [f"{terminal.session_id}:terminal:t1"]


@pytest.mark.asyncio
async def test_lines_sent_again_count_nothing(terminal):
    """A transcript read again from its start (a shrunk file, a restart)."""
    await _terminal_reads(terminal, *_terminal_call("t1", {}))
    transcript_tailer._tool_events.pop(terminal.session_id, None)
    await _terminal_reads(terminal, *_terminal_call("t1", {}))
    assert [r["cost_usd"] for r in fees(terminal.chat_id)] == [1.0]


@pytest.mark.asyncio
async def test_lines_the_tailer_skips_count_nothing(terminal):
    """A helper agent's lines are not the terminal's own."""
    await _terminal_reads(terminal, *_terminal_call("t1", {}), sidechain=True)
    assert fees(terminal.chat_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("text, failed", [
    ("Refused.", True),
    ("Still running as a job.\nThe job's id is j-1.", None),
])
async def test_a_terminal_call_that_failed_or_became_a_job_costs_nothing_here(terminal, text, failed):
    await _terminal_reads(terminal, *_terminal_call("t1", {"kind": "fine"}, text, failed=failed))
    assert fees(terminal.chat_id) == []


@pytest.mark.asyncio
async def test_whose_call_it_was_is_read_when_the_answer_is_counted(terminal, monkeypatch):
    """The fee's job runs later on the chat's lane: who typed the line and
    the accounts the session's tools ran on are read on the loop at the
    count, so a terminal that closed, its bundles gone or another person
    typing since changes nothing the job reads."""
    from core.credentials import mcp_broker
    from core.events import fees_between_turns
    seen: list = []
    real = fees_between_turns._write

    def _recorded(*args, **kwargs):
        seen.append(args[-1])
        return real(*args, **kwargs)
    monkeypatch.setattr(fees_between_turns, "_write", _recorded)
    terminal.typed_by = "sub-p"
    mcp_broker.provision(terminal.session_id, {"walk-cost": mcp_broker.SecretBundle(account="sub-p|Work")})
    try:
        lines = [json.dumps(f) for f in _terminal_call("t1", {"kind": "fine"})]
        result = await asyncio.to_thread(transcript_tailer.tail_lines, terminal.session_id, terminal.chat_id, lines)
        terminal._fold_tail_result(result)
        # Before the lane runs the job: another person types, the bundles go.
        terminal.typed_by = "sub-q"
        mcp_broker.purge_session(terminal.session_id)
        assert await chat_writer.drain(terminal.chat_id, timeout=5)
    finally:
        mcp_broker.purge_session(terminal.session_id)
    assert seen == [fees_between_turns.CallFacts(person="sub-p", account="sub-p")]
    assert [r["cost_usd"] for r in fees(terminal.chat_id)] == [2.0]


@pytest.mark.asyncio
async def test_a_call_in_a_closing_terminals_last_lines_keeps_its_typist(terminal, monkeypatch):
    """The close reads the terminal's last lines once its program ended,
    when ``turn_holder.typist`` no longer answers for it, right before it
    lets the tools' accounts go: a paid call answered there is counted once,
    as the person who typed its line, on the account its tool ran on, read
    as the terminal folds it. Its count never waits on a read of the chat's
    record, however slow that read would be."""
    import time

    from core.credentials import mcp_broker
    from core.events import fees_between_turns
    seen: list = []
    real = fees_between_turns._write

    def _recorded(*args, **kwargs):
        seen.append(args[-1])
        return real(*args, **kwargs)
    monkeypatch.setattr(fees_between_turns, "_write", _recorded)
    real_read = task_store.get_chat_by_session

    def _slow_read(sid):
        time.sleep(0.3)
        return real_read(sid)
    monkeypatch.setattr(task_store, "get_chat_by_session", _slow_read)
    by_record: list[str] = []
    real_road = fees_between_turns._count_by_record

    async def _road(sid, answer):
        by_record.append(sid)
        await real_road(sid, answer)
    monkeypatch.setattr(fees_between_turns, "_count_by_record", _road)
    lines = [json.dumps(f) for f in _terminal_call("t1", {"kind": "fine"})]
    monkeypatch.setattr(transcript_tailer, "resolve_and_tail",
                        lambda sid, chat_id: transcript_tailer.tail_lines(sid, chat_id, lines))
    chat_id = terminal.chat_id
    terminal.typed_by = "sub-p"
    mcp_broker.provision(terminal.session_id, {"walk-cost": mcp_broker.SecretBundle(account="sub-p|Work")})
    try:
        await terminal.close(reason="test")
        for _ in range(20):           # a count spawned on the record's road would land in this time
            if fees(chat_id):
                break
            await asyncio.sleep(0.05)
        assert await chat_writer.drain(chat_id, timeout=5)
    finally:
        mcp_broker.purge_session(terminal.session_id)
    assert seen == [fees_between_turns.CallFacts(person="sub-p", account="sub-p")]
    assert [r["cost_usd"] for r in fees(chat_id)] == [2.0]
    assert _fee_owners(chat_id) == [("sub-p", "user", task_store.TOOL_OWN)] and by_record == []


def _fee_owners(chat_id: str) -> list[tuple]:
    with get_conn() as conn:
        return [(r["user_sub"], r["scope"], r["source_key"]) for r in conn.execute(
            "SELECT user_sub, scope, source_key FROM usage_records WHERE source_id=%s AND provider='walk' "
            "ORDER BY id", (chat_id,)).fetchall()]


def _in_limit(sub: str) -> float:
    from storage.billing import db_usage
    return float(db_usage.get_usage_aggregated(user_sub=sub, basis="platform")["total_cost"] or 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("typist, account, owner, counted", [
    ("sub-p", "sub-p|Work", ("sub-p", "user", task_store.TOOL_OWN), 0.0),      # the typist's own account
    ("sub-p", "sub-q|Other", ("sub-p", "user", task_store.TOOL_LENT), 2.0),    # another person's account
    ("sub-p", "", ("sub-p", "user", task_store.TOOL_LENT), 2.0),               # the platform's key
    ("", "", ("user-admin", "user", task_store.TOOL_LENT), 2.0),               # the platform typed last
])
async def test_a_terminals_fee_is_the_typists_on_whose_account_it_ran(terminal, typist, account, owner, counted):
    """A shared terminal's priced call is booked as the person who typed its
    line, in their limit unless their own account paid; with nobody typing
    it stays the chat owner's. The facts are the count's: another person
    typing and the bundles going before the lane runs change nothing, and
    the same lines read again book nothing and move no owner."""
    from core.credentials import mcp_broker
    terminal.typed_by = typist
    if account:
        mcp_broker.provision(terminal.session_id, {"walk-cost": mcp_broker.SecretBundle(account=account)})
    try:
        lines = [json.dumps(f) for f in _terminal_call("t1", {"kind": "fine"})]
        result = await asyncio.to_thread(transcript_tailer.tail_lines, terminal.session_id, terminal.chat_id, lines)
        terminal._fold_tail_result(result)
        terminal.typed_by = "sub-z"
        mcp_broker.purge_session(terminal.session_id)
        assert await chat_writer.drain(terminal.chat_id, timeout=5)
        transcript_tailer._tool_events.pop(terminal.session_id, None)
        await _terminal_reads(terminal, *_terminal_call("t1", {"kind": "fine"}))
    finally:
        mcp_broker.purge_session(terminal.session_id)
    assert _fee_owners(terminal.chat_id) == [owner]
    assert _in_limit(owner[0]) == counted and _in_limit("sub-z") == 0.0


@pytest.mark.asyncio
async def test_a_paid_call_the_sweep_reads_is_counted_once(terminal):
    """The 60 s sweep reads new lines through the tailer's cursor and folds
    them with no effects: a line it read is never read by the tail again,
    so its paid call is counted there, once."""
    lines = [json.dumps(f) for f in _terminal_call("t1", {"kind": "fine", "count": 2})]
    result = await asyncio.to_thread(transcript_tailer.tail_lines, terminal.session_id, terminal.chat_id, lines)
    terminal._fold_tail_result(result, effects=False)
    assert await chat_writer.drain(terminal.chat_id, timeout=5)
    assert [r["cost_usd"] for r in fees(terminal.chat_id)] == [4.0]
