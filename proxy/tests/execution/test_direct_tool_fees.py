"""Direct LLM's paid calls: what the MCP client says of a call and the one road
it takes to the pump."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData, ImageContent, TextContent

from core.events import tool_fees
from core.events.common_events import TOOL_ANSWER, TOOL_RESULT, TOOL_USE
from core.layers.direct import mcp as mcpmod, session as sess
from core.layers.direct.layer import direct_event_to_common
from core.layers.providers.base import (
    ProviderAdapter,
    ProviderStreamEvent,
    ProviderUsage,
)
from core.layers.providers.registry import register_adapter
from core.session.session_state import set_session_mode, set_session_security
from tests.session.test_tool_fees_pump import (  # noqa: F401  # an autouse fixture
    Claude,
    ended,
    fee_rows,
    make_pump,
    priced,
)

TOOL = "mcp__walk-cost__make"
_PROVIDER = "stub-direct-fees"


def _text(text: str, *, failed: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=failed)


class _Server:
    """The MCP client's session of one server: answers by the call's ``say``."""

    def __init__(self):
        self.asked: list[dict] = []

    async def call_tool(self, name, arguments):
        self.asked.append(arguments)
        say = arguments.get("say", "worked")
        if say == "refuse":
            return _text("Refused: at most 4.", failed=True)
        if say == "rpc":
            raise McpError(ErrorData(code=-32603, message="rpc failure"))
        if say == "break":
            raise RuntimeError("")
        if say == "slow":
            await asyncio.sleep(30)
        if say == "cancelled":
            raise asyncio.CancelledError
        if say == "picture":
            return CallToolResult(content=[ImageContent(type="image", data="AAAA", mimeType="image/png")])
        return _text(say if say != "worked" else "Made.")


def _manager(server=None, *, cap: int = 300) -> mcpmod.AgentMCPManager:
    mgr = mcpmod.AgentMCPManager("agent-x", session_id="s-fees", tool_timeout=cap)
    conn = mcpmod.MCPServerConnection("walk-cost", {"type": "stdio", "command": "x"}, tool_timeout=cap)
    conn.session = server or _Server()
    conn.tools = [{"name": TOOL, "_original_name": "make", "description": "", "input_schema": {}}]
    mgr.servers["walk-cost"] = conn
    mgr._tool_index[TOOL] = conn
    return mgr


def _call(call_id: str, **args) -> dict:
    return {"id": call_id, "name": TOOL, "input": args}


# --- what the MCP client says --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("say", "failed"), [
    ("worked", False), ("Error: none, all fine", False), ("picture", False),
    ("refuse", True), ("rpc", True), ("break", True), ("cancelled", True),
])
async def test_a_calls_flag_is_the_servers_word_and_never_the_texts(say, failed):
    [result] = await _manager().execute_tools([_call("c1", say=say)])
    assert result["is_error"] is failed and isinstance(result["content"], str)


@pytest.mark.asyncio
async def test_a_tool_that_is_not_there_and_a_server_that_is_gone_fail():
    mgr = _manager()
    [unknown] = await mgr.execute_tools([{"id": "c1", "name": "mcp__walk-cost__other", "input": {}}])
    mgr.servers["walk-cost"].session = None
    [gone] = await mgr.execute_tools([_call("c2")])
    assert unknown["is_error"] and gone["is_error"]


@pytest.mark.asyncio
async def test_a_refused_start_fails(monkeypatch):
    mgr = _manager()
    conn = mgr.servers["walk-cost"]
    conn.pending = True

    async def refused():
        return "The machine has not built this tool yet."
    monkeypatch.setattr(conn, "ensure_started", refused)
    [result] = await mgr.execute_tools([_call("c1")])
    assert result["is_error"] and result["content"] == "The machine has not built this tool yet."


@pytest.mark.asyncio
async def test_the_sentence_at_the_limit():
    mgr = _manager(cap=1)
    mgr.servers["walk-cost"].tool_timeout = 0.05
    [result] = await mgr.execute_tools([_call("c1", say="slow")])
    assert result["is_error"] and result["timed_out"]
    assert result["content"] == ("Error: the tool 'make' did not finish within 0.05 seconds, so the platform "
                                 "stopped waiting. It may still be working.")


# --- the one road to the pump --------------------------------------------------


class _Adapter(ProviderAdapter):
    scripts: list = []

    @property
    def provider_name(self) -> str:
        return _PROVIDER

    async def stream_response(self, **kwargs):
        calls = self.scripts.pop(0) if self.scripts else []
        for call_id, name, args in calls:
            yield ProviderStreamEvent(type="tool_start", tool_name=name, tool_id=call_id)
            yield ProviderStreamEvent(type="tool_stop", tool_name=name, tool_id=call_id,
                                      tool_input_json=json.dumps(args))
        yield ProviderStreamEvent(type="usage", usage=ProviderUsage(input_tokens=1, output_tokens=1))
        yield ProviderStreamEvent(type="content", raw_content="(calls)" if calls else "done")
        yield ProviderStreamEvent(type="stop", stop_reason="tool_use" if calls else "end_turn")

    def format_tool_results(self, results):
        self.sent = [dict(r) for r in results]
        return [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r["tool_use_id"], "content": r["content"]} for r in results]}]

    def serialize_assistant_content(self, raw_content):
        return raw_content


_ADAPTER = _Adapter()
register_adapter(_ADAPTER)


@pytest.fixture
def direct(monkeypatch):
    from auth.path_policy import SecurityContext
    monkeypatch.setattr("core.layers.direct.session.config.get_agent_model", lambda agent: "")
    session = sess.DirectSession(session_id=f"fees-{uuid.uuid4().hex[:8]}", agent_name="pa",
                                 system_prompt="P", provider=_PROVIDER)
    session.model = "test-model"
    session.api_key = "stub"
    session.mcp_manager = _manager()
    set_session_security(session.session_id, SecurityContext(
        role="manager", username="alice", agent="pa", is_admin_agent=False))
    set_session_mode(session.session_id, "dontAsk")
    _ADAPTER.scripts = []
    return session


async def _turn(session, *batches) -> list:
    _ADAPTER.scripts = [list(b) for b in batches]
    out = []
    async for ev in sess.run_direct_stream(session, "hi"):
        event = direct_event_to_common(ev)
        if event is not None:
            out.append(event)
    return out


async def _counted(chat_id: str, session, *batches) -> list[float]:
    pump = make_pump(chat_id, session_id=session.session_id)
    c = Claude(pump)
    for event in await _turn(session, *batches):
        await pump._process_event(event)
    frames = json.dumps(c.sent(), default=str)
    rows = json.dumps(pump._turn_blocks, default=str)
    assert "the-words-of-the-answer" not in frames + rows
    await ended(pump)
    return [r["cost_usd"] for r in fee_rows(chat_id)]


@pytest.mark.asyncio
async def test_what_worked_is_counted_and_nothing_else(temp_db, direct):
    got = await _counted("df-mix", direct, [
        ("a", TOOL, {"kind": "fine", "count": 2}), ("b", TOOL, {"kind": "fine", "say": "refuse"}),
        ("c", TOOL, {"say": "rpc"}), ("d", TOOL, {"say": "Made one with Quick. Saved."}),
        # Past the 200 characters of the step's own preview.
        ("e", TOOL, {"say": "x" * 250 + "the-words-of-the-answer"})])
    assert got == [4.0, 0.25, 1.0]


@pytest.mark.asyncio
async def test_a_failed_call_and_its_retry_with_the_same_id_and_arguments(temp_db, direct):
    """A model server that numbers its calls from the start again at each
    request: the retry that worked is a call of its own."""
    server = direct.mcp_manager.servers["walk-cost"].session
    answers = [_text("Refused.", failed=True), _text("Made.")]

    async def call_tool(name, arguments):
        return answers.pop(0)
    server.call_tool = call_tool
    assert await _counted("df-retry", direct, [("call_0", TOOL, {})], [("call_0", TOOL, {})]) == [1.0]


@pytest.mark.asyncio
async def test_two_identical_calls_are_two(temp_db, direct):
    assert await _counted("df-same", direct, [("call_0", TOOL, {})], [("call_0", TOOL, {})]) == [1.0, 1.0]


@pytest.mark.asyncio
async def test_two_calls_with_no_id_in_one_batch_keep_their_own(temp_db, direct):
    assert await _counted("df-noid", direct, [("", TOOL, {"kind": "fine"}), ("", TOOL, {})]) == [2.0, 1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [("a", "b"), ("", ""), ("", "b")])
async def test_no_counted_call_is_named_unanswered(temp_db, direct, caplog, ids):
    """Also where the model server gives its calls no id."""
    pump = make_pump("df-named", session_id=direct.session_id)
    for event in await _turn(direct, [(ids[0], TOOL, {"kind": "fine"}), (ids[1], TOOL, {"say": "refuse"})]):
        await pump._process_event(event)
    pump._tell_unanswered()
    assert await ended(pump) and "no answer" not in caplog.text


@pytest.mark.asyncio
async def test_a_denied_call_costs_nothing_and_is_not_left_open(temp_db, direct, monkeypatch, caplog):
    from core.session import session_events

    async def deny(session_id, name, args):
        return {"decision": "deny", "reason": "Not allowed here."}
    monkeypatch.setattr(session_events, "pre_tool", deny)
    assert await _counted("df-deny", direct, [("a", TOOL, {})]) == []
    assert direct.mcp_manager.servers["walk-cost"].session.asked == []


@pytest.mark.asyncio
async def test_the_answer_is_the_tools_own_words(temp_db, direct, monkeypatch):
    """The text as the server said it: the line about kept files replaces
    what the model reads, never what a price reads."""
    from services.mcp import result_files

    async def keep_blocks(*a, **kw):
        return SimpleNamespace(line="Saved out/cat.png", vision=[])
    monkeypatch.setattr(result_files, "keep_blocks", keep_blocks)
    events = await _turn(direct, [("a", TOOL, {"say": "picture"})])
    [answer] = [e for e in events if e.type == TOOL_ANSWER]
    assert answer.data["answer"] == "[binary data: image/png]"
    assert "Saved out/cat.png" in direct.messages[-2]["content"][0]["content"]


@pytest.mark.asyncio
async def test_the_frames_name_the_tool_and_hold_no_argument(direct):
    events = await _turn(direct, [("a", TOOL, {"say": "secret-argument"})])
    assert [(e.type, e.data["name"]) for e in events if e.type in (TOOL_USE, TOOL_RESULT, TOOL_ANSWER)] == [
        (TOOL_USE, TOOL), (TOOL_RESULT, TOOL), (TOOL_ANSWER, TOOL)]
    [end] = [e for e in events if e.type == TOOL_RESULT]
    assert set(end.data) == {"name", "tool_id", "result_preview"}
    # The provider's message gets neither the call nor its answer again.
    assert not {"call", "answer"} & set(_ADAPTER.sent[0])


@pytest.mark.asyncio
async def test_a_builtin_gives_no_answer(direct, monkeypatch):
    from core.layers.direct import builtins as direct_builtins

    async def execute(session, name, args):
        return "Error: no such file"
    monkeypatch.setattr(direct_builtins, "execute", execute)
    monkeypatch.setattr(sess, "_gate_tool_calls", _gate_as_builtin)
    events = await _turn(direct, [("a", "Read", {"file_path": "/workspace/x"})])
    assert [e.type for e in events if e.type in (TOOL_RESULT, TOOL_ANSWER)] == [TOOL_RESULT]


@pytest.mark.asyncio
async def test_a_call_the_limit_cut_is_not_counted_and_is_named(temp_db, direct, caplog):
    """The platform stopped waiting and the tool may still work, so the vendor
    may bill it. The call that answered beside it is counted and not named."""
    direct.mcp_manager = _manager(cap=0.2)
    pump = make_pump("df-cut", session_id=direct.session_id)
    for event in await _turn(direct, [("a", TOOL, {"say": "slow", "kind": "fine"}), ("b", TOOL, {"kind": "fine"})]):
        await pump._process_event(event)
    pump._tell_unanswered()
    await ended(pump)
    assert [r["cost_usd"] for r in fee_rows("df-cut")] == [2.0]
    assert [r.getMessage() for r in caplog.records if "no answer" in r.getMessage()] == [
        "chat=df-cut: paid tool calls had no answer when the reply ended: walk-cost"]


@pytest.mark.asyncio
async def test_a_refused_call_is_no_cut_call(temp_db, direct, caplog):
    pump = make_pump("df-refused", session_id=direct.session_id)
    for event in await _turn(direct, [("a", TOOL, {"say": "refuse"}), ("b", TOOL, {"say": "break"})]):
        await pump._process_event(event)
    pump._tell_unanswered()
    await ended(pump)
    assert fee_rows("df-refused") == [] and "no answer" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["File", "boom", "Nope"])
async def test_a_builtins_failure_is_its_mark_and_never_its_text(direct, monkeypatch, name):
    """A builtin that refuses, that breaks and that is not there failed. One
    whose text begins as a failure's does, did not."""
    from core.layers.direct import builtins as direct_builtins
    from core.layers.direct.files import FileToolError
    from core.session import session_events
    recorded = []
    monkeypatch.setattr(session_events, "post_tool",
                        lambda sid, n, **kw: recorded.append((kw["tool_use_id"], kw["is_error"])))

    async def handler(session, args):
        if name == "File":
            raise FileToolError("no such file")
        raise RuntimeError("broken")

    async def said(session, args):
        return "Error: is the title of this page"
    if name != "Nope":
        monkeypatch.setitem(direct_builtins._REGISTRY, name, SimpleNamespace(handler=handler))
    monkeypatch.setitem(direct_builtins._REGISTRY, "said", SimpleNamespace(handler=said))
    monkeypatch.setattr(sess, "_gate_tool_calls", _gate_as_builtin)
    await _turn(direct, [("a", name, {}), ("b", "said", {})])
    assert recorded == [("a", True), ("b", False)]


async def _gate_as_builtin(session, calls, mode):
    return [], list(calls), []


async def _gate_as_mcp(session, calls, mode):
    return list(calls), [], []


@pytest.mark.asyncio
async def test_a_call_with_no_tool_manager_failed(direct, monkeypatch):
    from core.session import session_events
    recorded = []
    monkeypatch.setattr(session_events, "post_tool",
                        lambda sid, name, **kw: recorded.append((kw["tool_use_id"], kw["is_error"])))
    monkeypatch.setattr(sess, "_gate_tool_calls", _gate_as_mcp)
    direct.mcp_manager = None
    events = await _turn(direct, [("a", TOOL, {"kind": "fine"})])
    assert recorded == [("a", True)]
    assert [e.data["is_error"] for e in events if e.type == TOOL_ANSWER] == [True]


@pytest.mark.asyncio
async def test_the_record_and_the_files_take_the_flag(direct, monkeypatch):
    from core.session import session_events
    from services.mcp import result_files
    recorded, kept = [], []
    monkeypatch.setattr(session_events, "post_tool",
                        lambda sid, name, **kw: recorded.append((kw["tool_use_id"], kw["is_error"])))

    async def keep_blocks(session_id, name, blocks, text, *, is_error):
        kept.append((name, is_error))
    monkeypatch.setattr(result_files, "keep_blocks", keep_blocks)
    await _turn(direct, [("a", TOOL, {"say": "Error: is the title of the film"}), ("b", TOOL, {"say": "refuse"}),
                         ("c", TOOL, {"say": "picture"})])
    assert recorded == [("a", False), ("b", True), ("c", False)]
    assert kept == [(TOOL, False)]


# --- what else reads the tool's name -------------------------------------------


@pytest.mark.asyncio
async def test_a_meeting_speaker_on_direct_llm_is_read_as_the_others_are():
    """The meeting's tracker reads a routing call by its name: the text after
    it is the transcript's echo and is dropped, as on the other engines."""
    from core.events.common_events import TEXT, CommonEvent
    from services.meetings.meeting_turns import _TurnTracker
    tracker = _TurnTracker("pa", "sid", False)
    end = direct_event_to_common({"type": "tool_end", "data": {
        "name": "mcp__meetings-mcp__direct_to", "tool_use_id": "u1", "result_preview": "ok"}})
    other = direct_event_to_common({"type": "tool_end", "data": {
        "name": TOOL, "tool_use_id": "u0", "result_preview": "ok"}})
    seen = [tracker.observe(CommonEvent(TEXT, {"content": "Draft."})), tracker.observe(other)]
    assert tracker.tail_text == 0
    seen += [tracker.observe(CommonEvent(TEXT, {"content": "The report."})), tracker.observe(end),
             tracker.observe(CommonEvent(TEXT, {"content": "echo"}))]
    assert tracker.meeting_tool_done and tracker.tail_text and seen == [True, True, True, True, False]
    # A speaker's answer reaches the meeting's pump, also after a routing call.
    assert tracker.observe(CommonEvent(TOOL_ANSWER, {"name": TOOL, "is_error": False})) is True


@pytest.mark.asyncio
async def test_a_browser_tools_files_move_by_the_name_its_answer_says(temp_db, direct, monkeypatch):
    from services.mcp import mcp_output_relocation, mcp_registry
    moved = []

    async def relocate(session_id, mcp, tool, result_text=None):
        moved.append((mcp, tool, result_text))
    monkeypatch.setattr(mcp_output_relocation, "relocate_and_push_for_tool", relocate)
    monkeypatch.setattr(sess, "_gate_tool_calls", _gate_as_mcp)
    tool = SimpleNamespace(name="walk-cost", server_name="", outputs=[SimpleNamespace(source="x")])
    monkeypatch.setattr(mcp_registry, "get_manifest_by_config_key", lambda key: tool if key == "walk-cost" else None)
    pump = make_pump("df-move", session_id=direct.session_id)
    far = "Read the page. " * 20 + "Saved screenshots/page-1.png and screenshots/page-2.png"
    for event in await _turn(direct, [("a", TOOL, {"say": far}), ("b", TOOL, {"say": "refuse"})]):
        await pump._process_event(event)
    pump.producer.cancel()
    # Each call once, by its own words, whole: the step's preview ends before the names.
    assert moved == [("walk-cost", "make", far), ("walk-cost", "make", "Refused: at most 4.")]
    assert mcp_output_relocation._parse_output_names(moved[0][2], "screenshots") == ["page-1.png", "page-2.png"]


@pytest.mark.asyncio
async def test_the_book_is_claude_codes_alone(direct):
    await _turn(direct, [("a", TOOL, {})])
    assert tool_fees._books == {}


@pytest.mark.asyncio
async def test_a_stop_keeps_the_answers_that_came_back(temp_db, direct, monkeypatch):
    """A Stop while one call of a batch still runs: the call that answered
    is in the turn's record and its fee is counted; the one cut is not."""
    import threading

    from core.session import session_events
    mgr = direct.mcp_manager
    answered = threading.Event()
    real = mgr.execute_tool_blocks

    async def blocks(name, arguments, call_cap=None, **kw):
        out = await real(name, arguments, call_cap, **kw)
        answered.set()
        return out
    monkeypatch.setattr(mgr, "execute_tool_blocks", blocks)
    recorded: list[str] = []
    monkeypatch.setattr(session_events, "post_tool",
                        lambda session_id, name, *, tool_use_id, **kw: recorded.append(tool_use_id))
    _ADAPTER.scripts = [[("a", TOOL, {"kind": "fine"}), ("b", TOOL, {"say": "slow"})]]
    events: list = []

    async def turn():
        async for ev in sess.run_direct_stream(direct, "hi"):
            event = direct_event_to_common(ev)
            if event is not None:
                events.append(event)
    task = asyncio.create_task(turn())
    assert await asyncio.to_thread(answered.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [e.data.get("tool_id") for e in events if e.type == TOOL_RESULT] == ["a"]
    assert recorded == ["a"]
    pump = make_pump("df-stop", session_id=direct.session_id)
    for event in events:
        await pump._process_event(event)
    await ended(pump)
    assert [r["cost_usd"] for r in fee_rows("df-stop")] == [2.0]
