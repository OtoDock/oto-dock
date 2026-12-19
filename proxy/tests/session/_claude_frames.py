"""Claude Code's lines for one MCP call, in the shapes of the recorded turns
(``tests/fixtures/characterization/claude-tools.jsonl``): the step's stream
events, the ``assistant`` line with the parsed input and the ``user`` line
with the answer, the main agent's or a sub-agent's."""

from __future__ import annotations

import json

SID = "0e0f0a0b-1111-4222-8333-444455556666"


def step(call_id: str, name: str, args: dict, *, index: int = 0) -> list[dict]:
    """The partial frames of a call's block, and its ``assistant`` line."""
    return [
        {"type": "stream_event", "session_id": SID, "event": {
            "type": "content_block_start", "index": index,
            "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}}}},
        {"type": "stream_event", "session_id": SID, "event": {
            "type": "content_block_delta", "index": index,
            "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)}}},
        called(call_id, name, args),
        {"type": "stream_event", "session_id": SID, "event": {
            "type": "content_block_stop", "index": index}},
    ]


def called(call_id: str, name: str, args: dict, *, parent: str | None = None) -> dict:
    return {"type": "assistant", "session_id": SID, "parent_tool_use_id": parent,
            "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": call_id, "name": name, "input": args}]}}


def answer(call_id: str, text: str, *, failed: bool | None = None, parent: str | None = None) -> dict:
    """The ``user`` line: ``is_error`` is absent on most answers that worked."""
    block: dict = {"tool_use_id": call_id, "type": "tool_result",
                   "content": [{"type": "text", "text": text}]}
    if failed is not None:
        block["is_error"] = failed
    return {"type": "user", "session_id": SID, "parent_tool_use_id": parent,
            "message": {"role": "user", "content": [block]}}


def text_block(index: int = 0) -> dict:
    """The next block of the message or of the turn: it ends the open step."""
    return {"type": "stream_event", "session_id": SID, "event": {
        "type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}}}


def result() -> dict:
    return {"type": "result", "subtype": "success", "session_id": SID, "is_error": False,
            "result": "done", "total_cost_usd": 0.0, "usage": {"input_tokens": 3, "output_tokens": 2},
            "modelUsage": {}, "duration_ms": 5, "num_turns": 1}
