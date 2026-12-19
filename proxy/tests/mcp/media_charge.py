"""What the platform counts for an answer of a paid tool, by its own steps:
the answer as each engine gives it (Claude Code's two lines, Codex's completed
item, Direct LLM's client), then the pump's count of it with the tool's own
costs block. The three engines must say the same."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from mcp.types import CallToolResult

from tests._paths import CUSTOM_MCPS


def text_of(result) -> str:
    """The answer's text, from a list of blocks or an error result."""
    return getattr(result, "content", result)[0].text


def charge(monkeypatch, mcp: str, tool: str, args: dict, result) -> tuple[bool, float]:
    """Whether the platform takes ``result`` (a handler's answer) as a failed
    call, and what it counts for it."""
    from core.events import tool_fees
    from services.mcp import mcp_cost_engine
    from services.mcp.mcp_registry import _parse_costs_block

    manifest = json.loads((CUSTOM_MCPS / mcp / "manifest.json").read_text())
    block = _parse_costs_block(manifest.get("costs"), mcp)
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool",
                        lambda name: (mcp, name.split("__", 2)[2], block) if block else None)
    tool_fees._books.clear()
    name = f"mcp__{mcp}__{tool}"
    call = result if isinstance(result, CallToolResult) else CallToolResult(content=result, isError=False)
    said = {engine: ask(name, args, call) for engine, ask in
            (("Claude Code", _claude), ("Codex", _codex), ("Direct LLM", _direct))}
    failed = bool(call.isError)
    # A tool with no price has no answer on Claude Code: its book keeps priced calls alone.
    assert {engine: a["is_error"] for engine, a in said.items() if a is not None} \
        == {engine: failed for engine, a in said.items() if a is not None}
    counted = {engine: _counted(a) for engine, a in said.items()}
    assert len(set(counted.values())) == 1, counted
    return failed, counted["Codex"]


def _claude(name: str, args: dict, call: CallToolResult) -> dict | None:
    from core.events import tool_fees
    from tests.session import _claude_frames as cf
    tool_fees.claude_answers("s-charge", cf.called("t1", name, args))
    line = cf.answer("t1", "", failed=True if call.isError else None)
    line["message"]["content"][0]["content"] = _blocks(call)
    return next(iter(tool_fees.claude_answers("s-charge", line)), None)


def _codex(name: str, args: dict, call: CallToolResult) -> dict:
    from core.events.common_events import TOOL_ANSWER
    from core.layers.codex.events import CodexEvent
    from core.layers.codex.translator import CodexEventTranslator
    _mcp, server, tool = name.split("__", 2)
    item = {"type": "mcpToolCall", "id": "t1", "server": server, "tool": tool, "arguments": args,
            "status": "completed", "result": {"content": _blocks(call), "isError": call.isError}}
    events = CodexEventTranslator().translate(CodexEvent("item/completed", {"threadId": "t-main", "item": item}))
    [answer] = [e.data for e in events if e.type == TOOL_ANSWER]
    return answer


def _direct(name: str, args: dict, call: CallToolResult) -> dict:
    from core.layers.direct import mcp as client

    class _Server:
        async def call_tool(self, _name, _arguments):
            return call
    conn = client.MCPServerConnection("x", {"type": "stdio", "command": "x"}, tool_timeout=300)
    conn.session = _Server()
    conn.tools = [{"name": name, "_original_name": name}]
    manager = client.AgentMCPManager("a")
    manager._tool_index[name] = conn
    [got] = asyncio.run(manager._execute_tools_impl([{"id": "t1", "name": name, "input": args}]))
    return {"tool_id": "t1", "name": name, "tool_input": args, "is_error": got["is_error"], "answer": got["content"]}


def _blocks(call: CallToolResult) -> list[dict]:
    return [b.model_dump(mode="json", by_alias=True, exclude_none=True) for b in call.content]


def _counted(answer: dict | None) -> float:
    """What the pump adds for an answer, by its own step."""
    from core.events.pump_event_handlers import PumpEventHandlers
    if answer is None:
        return 0.0

    async def forward(_frame):
        return None
    pump = SimpleNamespace(_total_cost_delta=0.0, _mcp_cost_by_key={}, _turn_blocks=[], _open_calls={},
                           _cut_calls=[], _answered_calls=set(), _forward=forward, _flush_pending_text=lambda: None,
                           session_id="", typed_by="", fee_person="")
    pump._charge_mcp_tool = lambda *a, **k: PumpEventHandlers._charge_mcp_tool(pump, *a, **k)
    asyncio.run(PumpEventHandlers._on_tool_answer(pump, answer, None))
    return pump._total_cost_delta
