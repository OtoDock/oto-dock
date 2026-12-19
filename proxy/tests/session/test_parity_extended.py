"""Extended CLI / Codex / Direct-LLM feature parity audit.

The satellite is a strict dumb pipe. The shared translators
(`ClaudeCLIEventTranslator`, `CodexEventTranslator`, `SettleController`)
guarantee that every event a local execution layer emits also reaches
the proxy via the satellite path with identical `CommonEvent` shape.

`test_remote_translator_parity.py` covers the canonical mixed turn.
This module extends coverage to:

  * Plan-mode events (CLI)
  * Context-compaction lifecycle (CLI)
  * Permission requests (CLI native control_request)
  * Codex translator parity (text, tool calls, update_plan, METADATA)
  * Codex effort xhigh+max collapse onto xhigh
  * Direct LLM refuses-remote by design (routing returns local layer
    regardless of execution_target)
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from core.layers.cli.layer import cli_chunk_to_events
from core.layers.cli.translator import ClaudeCLIEventTranslator


def _run(events: list[dict]) -> list[tuple]:
    t = ClaudeCLIEventTranslator("sid")
    out = []
    for e in events:
        for c in t.feed(e):
            for ev in cli_chunk_to_events(c):
                out.append((ev.type, dict(ev.data or {})))
    return out


# ---------------------------------------------------------------------------
# CLI: plan mode round-trip
# ---------------------------------------------------------------------------


def test_plan_mode_round_trip():
    """ExitPlanMode tool call surfaces as PLAN_MODE event with the plan body."""
    events = [
        {"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
            "content_block": {"type": "tool_use", "id": "tu1", "name": "ExitPlanMode"}}},
        {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta",
                      "partial_json": '{"plan":"# My plan\\n- step 1"}'}}},
        {"type": "stream_event", "event": {"type": "content_block_stop", "index": 0}},
    ]
    stream = _run(events)
    types = [e[0] for e in stream]
    # PLAN_MODE is derived in cli_chunk_to_events for ExitPlanMode tool.
    assert "plan_mode" in types, f"got types: {types}"
    # Plan body must round-trip
    plan_event = next(e for e in stream if e[0] == "plan_mode")
    assert "step 1" in str(plan_event[1])


# ---------------------------------------------------------------------------
# CLI: context compaction events
# ---------------------------------------------------------------------------


def test_context_compact_started_and_completed():
    """The translator surfaces both phases of auto-compaction so the pump
    can render the right UX (started → spinner, completed → fresh gauge)."""
    events = [
        {"type": "system", "subtype": "compact_boundary",
         "compact_metadata": {"trigger": "auto",
                              "pre_tokens": 150000, "post_tokens": 80000}},
    ]
    stream = _run(events)
    types = [e[0] for e in stream]
    assert "context_compact" in types, f"got types: {types}"


# ---------------------------------------------------------------------------
# CLI: native permission request (control_request.can_use_tool)
# ---------------------------------------------------------------------------


def test_permission_request_round_trip():
    """control_request.can_use_tool → PERMISSION_REQUEST CommonEvent."""
    events = [
        {"type": "control_request", "request_id": "req-1", "request": {
            "subtype": "can_use_tool",
            "tool_name": "Bash",
            "input": {"command": "ls"},
        }},
    ]
    stream = _run(events)
    types = [e[0] for e in stream]
    assert "permission_request" in types, f"got types: {types}"


# ---------------------------------------------------------------------------
# Codex translator parity
# ---------------------------------------------------------------------------


def test_codex_translator_text_delta():
    """app-server `item/agentMessage/delta` notifications → incremental TEXT.

    Shapes as of codex 0.120.0: userMessage items are suppressed (we persist the
    user turn ourselves), text streams as incremental `delta`s.
    """
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator(model="gpt-5.4")
    out = []
    for method, params in [
        ("turn/started", {}),
        ("item/started", {"item": {"id": "u0", "type": "userMessage", "content": []}}),
        ("item/started", {"item": {"id": "i1", "type": "agentMessage"}}),
        ("item/agentMessage/delta", {"itemId": "i1", "delta": "Hello"}),
        ("item/agentMessage/delta", {"itemId": "i1", "delta": " world"}),
        ("item/completed", {"item": {"id": "i1", "type": "agentMessage", "text": "Hello world"}}),
    ]:
        out.extend(t.translate(CodexEvent(type=method, data=params)))

    texts = [e.data.get("content") for e in out if e.type == "text"]
    assert "".join(texts) == "Hello world", f"got {texts}"
    # The userMessage item must NOT produce a tool/text event.
    assert all(e.type == "text" for e in out), [e.type for e in out]
    # codex_thread_id comes from the thread/start RESPONSE, emitted once.
    meta = t.thread_id_metadata("th-1")
    assert any(e.type == "metadata" and e.data.get("codex_thread_id") == "th-1" for e in meta)
    assert t.thread_id_metadata("th-1") == []  # only emitted once


def test_codex_translator_reasoning_to_thinking():
    """`reasoning` items frame THINKING; `item/reasoning/textDelta` streams it."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = []
    for method, params in [
        ("item/started", {"item": {"id": "r1", "type": "reasoning"}}),
        ("item/reasoning/textDelta", {"itemId": "r1", "delta": "thinking..."}),
        ("item/completed", {"item": {"id": "r1", "type": "reasoning"}}),
    ]:
        out.extend(t.translate(CodexEvent(type=method, data=params)))
    phases = [e.data.get("phase") for e in out if e.type == "thinking"]
    assert phases == ["start", "delta", "end"], phases


def test_codex_translator_command_execution_normalized_to_bash():
    """app-server `commandExecution` items → TOOL_USE name='Bash' (CLI parity)."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/started", data={
        "item": {"id": "c1", "type": "commandExecution", "command": "ls -la", "cwd": "/x"},
    }))
    tool_events = [e for e in out if e.type == "tool_use"]
    assert len(tool_events) == 1
    assert tool_events[0].data.get("name") == "Bash"


def test_codex_translator_mcp_tool_call_namespaced():
    """`mcpToolCall` items → TOOL_USE mcp__{server}__{tool} (server+tool split)."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/started", data={
        "item": {"id": "m1", "type": "mcpToolCall", "server": "display", "tool": "display_images"},
    }))
    tool = [e for e in out if e.type == "tool_use"][0]
    assert tool.data["name"] == "mcp__display__display_images"


def test_codex_translator_completed_command_carries_output():
    """`commandExecution` completion → TOOL_RESULT with the command output.

    Field names verified against a LIVE app-server probe (codex 0.142.5):
    ``aggregatedOutput`` (stdout+stderr interleaved), ``exitCode``, ``status``.
    Headless Codex chats previously dropped the body entirely — the dashboard
    pill had no Output section while interactive transcripts (rollout tailer)
    showed it."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "c1", "type": "commandExecution",
                 "command": "printf 'alpha\\nbeta\\n'",
                 "aggregatedOutput": "alpha\nbeta\n",
                 "exitCode": 0, "status": "completed"},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["name"] == "Bash"
    assert res.data["result_content"] == "alpha\nbeta\n"
    assert res.data["is_error"] is False


def test_codex_translator_failed_command_flags_error():
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "c2", "type": "commandExecution", "command": "boom",
                 "aggregatedOutput": "oops\n", "exitCode": 3, "status": "failed"},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["result_content"] == "oops\n"
    assert res.data["is_error"] is True
    # Failed with NO captured output still shows the exit code.
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "c3", "type": "commandExecution", "command": "boom",
                 "aggregatedOutput": "", "exitCode": 3, "status": "failed"},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["result_content"] == "(exit 3)"


def test_codex_translator_file_change_output_is_the_patch():
    """`fileChange` completion → TOOL_RESULT body = per-change kind+path+diff
    (probe-verified shape: changes[{path, kind.type, diff}])."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "f1", "type": "fileChange", "status": "completed",
                 "changes": [{"path": "/x/probe.txt",
                              "kind": {"type": "add"}, "diff": "PROBE-OK\n"}]},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["name"] == "apply_patch"
    assert res.data["result_content"] == "add /x/probe.txt\nPROBE-OK\n"
    assert res.data["is_error"] is False


def test_codex_translator_mcp_result_and_error_bodies():
    """`mcpToolCall` completion: result.content text blocks join as the body;
    error.message rides as an error body (codex-rs v2 McpToolCallResult:
    content: Vec<content block>, error: {message})."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "m1", "type": "mcpToolCall", "server": "s", "tool": "t",
                 "status": "completed",
                 "result": {"content": [
                     {"type": "text", "text": "hello"},
                     {"type": "image", "data": "…"},
                     {"type": "text", "text": "world"},
                 ]}},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["result_content"] == "hello\nworld"
    assert res.data["is_error"] is False

    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "m2", "type": "mcpToolCall", "server": "s", "tool": "t",
                 "status": "failed", "error": {"message": "server exploded"}},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["result_content"] == "server exploded"
    assert res.data["is_error"] is True

    # A tool's own refusal: a completed call whose result carries the MCP error
    # flag failed, so it is never charged.
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "m4", "type": "mcpToolCall", "server": "s", "tool": "t",
                 "status": "completed",
                 "result": {"isError": True, "content": [{"type": "text", "text": "Error: no."}]}},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["result_content"] == "Error: no."
    assert res.data["is_error"] is True

    # The flag counts with no text too.
    for result in ({"isError": True, "content": []}, {"isError": True}):
        out = t.translate(CodexEvent(type="item/completed", data={
            "item": {"id": "m5", "type": "mcpToolCall", "server": "s", "tool": "t",
                     "status": "completed", "result": result},
        }))
        res = [e for e in out if e.type == "tool_result"][0]
        assert res.data["result_content"] == "(failed)"
        assert res.data["is_error"] is True

    # No result/error → no body keys (a bare completion stays shape-stable).
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "m3", "type": "mcpToolCall", "server": "s", "tool": "t",
                 "status": "completed"},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert "result_content" not in res.data
    assert "result_blocks" not in res.data


def test_codex_translator_mcp_result_carries_its_pictures_and_blobs():
    """A completed `mcpToolCall`'s image blocks and embedded resources ride
    as `result_blocks` (the pump hands them to the result-files service and
    pops them); a failed call carries none."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    image = {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}
    blob = {"type": "resource", "resource": {"uri": "gdrive://f.pdf", "mimeType": "application/pdf",
                                             "blob": "JVBERg=="}}
    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "m4", "type": "mcpToolCall", "server": "maps", "tool": "static_map",
                 "status": "completed",
                 "result": {"content": [image, {"type": "text", "text": "Route"}, blob]}},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert res.data["result_blocks"] == [image, blob]
    assert res.data["result_content"] == "Route"

    out = t.translate(CodexEvent(type="item/completed", data={
        "item": {"id": "m5", "type": "mcpToolCall", "server": "maps", "tool": "static_map",
                 "status": "failed", "error": {"message": "no"},
                 "result": {"content": [image]}},
    }))
    res = [e for e in out if e.type == "tool_result"][0]
    assert "result_blocks" not in res.data


def test_codex_translator_plan_updated_to_todo_update():
    """app-server `turn/plan/updated` → TODO_UPDATE (status mapped to platform)."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="turn/plan/updated", data={
        "explanation": None,
        "plan": [{"step": "do thing", "status": "inProgress"}],
    }))
    todos = [e for e in out if e.type == "todo_update"]
    assert len(todos) == 1
    assert todos[0].data["todos"][0] == {"content": "do thing", "status": "in_progress"}


def test_codex_translator_goal_updated_to_goal_update():
    """app-server `thread/goal/updated` → GOAL_UPDATE (snake_cased ThreadGoal).

    Wire shape as of 0.142.5 (thread/goal/set RPC): params {threadId,
    turnId, goal} with ThreadGoal {threadId, objective, status,
    tokenBudget, tokensUsed, timeUsedSeconds, createdAt, updatedAt}."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="thread/goal/updated", data={
        "threadId": "th-1", "turnId": "turn-1",
        "goal": {"threadId": "th-1", "objective": "Ship the release",
                 "status": "active", "tokenBudget": 500000,
                 "tokensUsed": 12345, "timeUsedSeconds": 61,
                 "createdAt": 1783433303, "updatedAt": 1783433311},
    }))
    assert [e.type for e in out] == ["goal_update"]
    assert out[0].data == {
        "objective": "Ship the release", "status": "active",
        "token_budget": 500000, "tokens_used": 12345,
        "time_used_seconds": 61, "cleared": False,
    }
    # A model "mark complete" arrives as an update with status "complete"
    # — NOT as thread/goal/cleared. The panel hides on it.
    out = t.translate(CodexEvent(type="thread/goal/updated", data={
        "threadId": "th-1", "turnId": "turn-1",
        "goal": {"objective": "Ship the release", "status": "complete",
                 "tokenBudget": 500000, "tokensUsed": 20000,
                 "timeUsedSeconds": 90},
    }))
    assert out[0].data["status"] == "complete"
    # Null budget stays None (the panel hides its progress bar); flat params
    # (no `goal` wrapper) are tolerated; a missing status defaults to active.
    out = t.translate(CodexEvent(type="thread/goal/updated", data={
        "objective": "No budget", "tokenBudget": None, "tokensUsed": 1,
        "timeUsedSeconds": 2,
    }))
    assert out[0].data["token_budget"] is None
    assert out[0].data["objective"] == "No budget"
    assert out[0].data["status"] == "active"


def test_codex_translator_goal_cleared():
    """`thread/goal/cleared` → GOAL_UPDATE {cleared: True} (no goal fields)."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="thread/goal/cleared", data={"threadId": "th-1"}))
    assert [e.type for e in out] == ["goal_update"]
    assert out[0].data == {"cleared": True}


def test_codex_translator_goal_junk_shapes_ignored():
    """Malformed goal payloads are dropped without breaking the stream."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    for junk in [
        {},                                             # no goal at all
        {"goal": {"tokenBudget": 5}},                   # missing objective
        {"goal": {"objective": ""}},                    # empty objective
        {"goal": {"objective": "x", "tokensUsed": "a lot"}},  # non-numeric
        {"goal": "not-a-dict"},                         # wrong container type
    ]:
        assert t.translate(CodexEvent(type="thread/goal/updated", data=junk)) == []
    # The stream is unaffected: a valid update still translates afterwards.
    out = t.translate(CodexEvent(type="thread/goal/updated", data={
        "goal": {"objective": "recovered", "tokensUsed": 3, "timeUsedSeconds": 4},
    }))
    assert out[0].data["objective"] == "recovered"


def test_codex_translator_goal_subagent_thread_suppressed():
    """A sub-agent thread's goal notifications never reach the main stream."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    t.translate(CodexEvent(type="turn/started", data={"threadId": "main"}))
    assert t.translate(CodexEvent(type="thread/goal/updated", data={
        "threadId": "sub-1", "goal": {"objective": "sub goal"},
    })) == []
    out = t.translate(CodexEvent(type="thread/goal/updated", data={
        "threadId": "main", "goal": {"objective": "main goal"},
    }))
    assert out[0].data["objective"] == "main goal"


def test_codex_translator_read_state_notice_is_quiet(caplog):
    """Codex 0.163 sends ``thread/readState/changed`` (experimental, every
    turn, the main thread's id) to a client that declared ``experimentalApi``:
    a known method with nothing for the chat, not an unhandled one."""
    import logging

    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    with caplog.at_level(logging.DEBUG, logger="codex-layer"):
        out = t.translate(CodexEvent(type="thread/readState/changed", data={
            "threadId": "main",
            "readState": {"firstUnread": {"type": "turn", "turnId": "t-1"}, "revision": "r-1"},
        }))
    assert out == []
    assert "unhandled notification" not in caplog.text


def test_codex_translator_turn_completed_metadata_and_done():
    """tokenUsage.last drives per-turn cost; turn/completed → METADATA + DONE.

    Numbers mirror the live-validated turn: per-turn `last` breakdown, non-cached
    input split for pricing, and the context gauge populated from inputTokens +
    modelContextWindow (a gain over exec mode, which hid it)."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator(model="gpt-5.4")
    t.translate(CodexEvent(type="thread/tokenUsage/updated", data={
        "tokenUsage": {
            "last": {"totalTokens": 11566, "inputTokens": 11551,
                     "cachedInputTokens": 3456, "outputTokens": 15},
            "modelContextWindow": 258400,
        },
    }))
    out = t.translate(CodexEvent(type="turn/completed", data={
        "turn": {"status": "completed", "durationMs": 1234},
    }))
    types = [e.type for e in out]
    assert types == ["metadata", "done"], types
    md = out[0].data
    assert md["cost_is_delta"] is True
    assert md["input_tokens"] == 11551 - 3456  # non-cached
    assert md["cache_read"] == 3456
    assert md["output_tokens"] == 15
    assert md["context_used"] == 11551 and md["context_max"] == 258400
    assert md["duration_ms"] == 1234


def test_codex_translator_prices_a_prompt_past_272k_at_the_tier():
    """A Codex turn is priced through the registry's long-context tier: OpenAI
    bills the whole request at 2x input / 1.5x output once its input passes
    272K, which a 500K live window reaches with no platform override."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    def cost_of(input_tokens: int, cached: int) -> float:
        t = CodexEventTranslator(model="gpt-6.1-sol")
        t.translate(CodexEvent(type="thread/tokenUsage/updated", data={
            "tokenUsage": {
                "last": {"inputTokens": input_tokens, "cachedInputTokens": cached,
                         "outputTokens": 1_000},
                "modelContextWindow": 475_000,
            },
        }))
        out = t.translate(CodexEvent(type="turn/completed", data={
            "turn": {"status": "completed"},
        }))
        return out[0].data["cost_usd"]

    # Sol: $2 / $10 / $2.50 / $0.10 per 1M. Under the line the base rates.
    under = (150_000 * 2.0 + 50_000 * 0.10 + 1_000 * 10.0) / 1_000_000
    assert abs(cost_of(200_000, 50_000) - under) < 1e-12
    # Past it (300K input, cached included) every rate at its multiplier.
    over = (250_000 * 4.0 + 50_000 * 0.20 + 1_000 * 15.0) / 1_000_000
    assert abs(cost_of(300_000, 50_000) - over) < 1e-12


# A Codex reply's usage reports, one per model call, as the app-server sends
# them (``last`` the call, ``total`` the thread's running sum), and its cost
# at GPT-6.1 Sol's tuple ($2 / $10 / $2.50 / $0.10 per 1M).
_SOL = (2.0, 10.0, 2.5, 0.10)


def _sol(*calls: tuple[int, int, int]) -> float:
    """(prompt, cached, output) of each call, each priced alone."""
    return sum(((p - c) * 2.0 + c * 0.10 + o * 10.0) / 1_000_000 for p, c, o in calls)


def _report(total: int, prompt: int, cached: int = 0, output: int = 10, *, turn: str = "turn-1",
            last_total: int | None = None):
    from core.layers.codex import CodexEvent
    return CodexEvent(type="thread/tokenUsage/updated", data={
        "threadId": "thr-1", "turnId": turn, "tokenUsage": {
            "last": {"inputTokens": prompt, "cachedInputTokens": cached, "outputTokens": output,
                     "totalTokens": prompt + output if last_total is None else last_total},
            "total": {"totalTokens": total}, "modelContextWindow": 475_000}})


def _sol_translator():
    from core.layers.codex import CodexEventTranslator
    t = CodexEventTranslator(model="gpt-6.1-sol")
    t.turn_rates = ("gpt-6.1-sol", _SOL)
    return t


def _started(t, turn: str = "turn-1") -> None:
    from core.layers.codex import CodexEvent
    t.translate(CodexEvent(type="turn/started", data={"threadId": "thr-1", "turn": {"id": turn}}))


def _ended(t, status: str = "completed", turn: str = "turn-1") -> list:
    from core.layers.codex import CodexEvent
    return t.translate(CodexEvent(type="turn/completed", data={
        "threadId": "thr-1", "turn": {"id": turn, "status": status}}))


def _metas(events: list) -> list:
    return [e for e in events if e.type == "metadata"]


def test_codex_reply_costs_each_call_and_a_repeated_report_once():
    """Codex sends a report again with a rate-limit update: one call."""
    t = _sol_translator()
    _started(t)
    t.translate(_report(1_010, 1_000, 500))
    t.translate(_report(1_010, 1_000, 500))
    t.translate(_report(2_120, 1_100, 600))
    (meta,) = _metas(_ended(t))
    assert meta.data["cost_usd"] == pytest.approx(_sol((1_000, 500, 10), (1_100, 600, 10)))
    assert meta.data["input_tokens"] == 500 + 500 and meta.data["cache_read"] == 1_100
    assert meta.data["output_tokens"] == 20 and meta.data["cache_write"] == 0
    assert meta.data["context_used"] == 1_100 and meta.data["context_max"] == 475_000


def test_codex_a_resumed_process_repeat_is_not_the_next_reply_s_call():
    """A resumed Codex process sends the thread's last report again, with the
    previous reply's id, before the next reply starts: on the translator that
    saw it first, and on a fresh one (a session re-adopted after a restart).
    The next reply costs its own two calls, never the repeat."""
    kept = _sol_translator()
    _started(kept)
    kept.translate(_report(1_010, 1_000, 500))
    _ended(kept)
    fresh = _sol_translator()
    for t in (kept, fresh):
        t.translate(_report(1_010, 1_000, 500))
        _started(t, "turn-2")
        t.translate(_report(2_120, 1_100, 600, turn="turn-2"))
        t.translate(_report(3_330, 1_200, 700, turn="turn-2"))
        (meta,) = _metas(_ended(t, turn="turn-2"))
        assert meta.data["cost_usd"] == pytest.approx(_sol((1_100, 600, 10), (1_200, 700, 10)))


def test_codex_a_replay_with_no_reply_start_counts_from_the_translator_start():
    """A re-adopted session's replay can lose its head, the reply's start
    with it: the reports it replays are the reply's calls."""
    t = _sol_translator()
    t.translate(_report(1_010, 1_000, 500))
    t.translate(_report(2_120, 1_100, 600))
    (meta,) = _metas(_ended(t))
    assert meta.data["cost_usd"] == pytest.approx(_sol((1_000, 500, 10), (1_100, 600, 10)))


def test_codex_a_reply_with_no_report_costs_nothing():
    """The previous reply's last call is never priced again."""
    t = _sol_translator()
    _started(t)
    t.translate(_report(1_010, 1_000, 500))
    _ended(t)
    _started(t, "turn-2")
    (meta,) = _metas(_ended(t, turn="turn-2"))
    assert meta.data["cost_usd"] == 0.0
    assert (meta.data["input_tokens"], meta.data["output_tokens"], meta.data["cache_read"]) == (0, 0, 0)


def test_codex_a_compaction_s_last_report_and_a_full_window_add_nothing():
    """A compaction's last report keeps the running total with no tokens: no
    call. A full context window sets the total to the window's size with no
    tokens: a call of nothing, and the calls after it count."""
    t = _sol_translator()
    _started(t)
    t.translate(_report(1_010, 1_000, 500))
    t.translate(_report(1_010, 0, 0, 0, last_total=6_882))
    t.translate(_report(475_000, 0, 0, 0, last_total=473_990))
    t.translate(_report(476_110, 1_100, 600))
    (meta,) = _metas(_ended(t))
    assert meta.data["cost_usd"] == pytest.approx(_sol((1_000, 500, 10), (1_100, 600, 10)))
    assert meta.data["output_tokens"] == 20


def test_codex_a_failed_or_stopped_reply_costs_its_calls_once():
    """Codex sends the final error ahead of the failed turn/completed, and the
    pump ends at the first ERROR: the calls ride one METADATA marked
    cost_only ahead of it, and the failed turn/completed adds none. A failed
    reply with no error before it, and a Stop, cost their calls the same way.
    A reply that made no call ends with no METADATA."""
    from core.layers.codex import CodexEvent
    one_call = _sol((1_000, 500, 10))
    t = _sol_translator()
    _started(t)
    t.translate(_report(1_010, 1_000, 500))
    first = t.translate(CodexEvent(type="error", data={
        "threadId": "thr-1", "turnId": "turn-1", "willRetry": False, "error": {"message": "boom"}}))
    assert [e.type for e in first] == ["metadata", "error"]
    assert first[0].data["cost_only"] is True
    assert first[0].data["cost_usd"] == pytest.approx(one_call)
    assert first[0].data["cache_read"] == 500 and first[0].data["output_tokens"] == 10
    assert [e.type for e in _ended(t, "failed")] == ["error", "done"]

    for status, kinds in (("failed", ["metadata", "error", "done"]), ("interrupted", ["metadata", "done"])):
        t = _sol_translator()
        _started(t)
        t.translate(_report(1_010, 1_000, 500))
        out = _ended(t, status)
        assert [e.type for e in out] == kinds, status
        assert out[0].data["cost_only"] is True and out[0].data["cost_usd"] == pytest.approx(one_call)

    t = _sol_translator()
    _started(t)
    assert [e.type for e in _ended(t, "interrupted")] == ["done"]
    assert t.unpriced_cost() == []


def test_codex_translator_turn_failed_to_error():
    """turn/completed with status=failed → ERROR + DONE (no turn/failed method)."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="turn/completed", data={
        "turn": {"status": "failed", "error": {"message": "boom"}},
    }))
    assert [e.type for e in out] == ["error", "done"]
    from core.events import turn_ending
    ending = turn_ending.from_dict(out[0].data["ending"])
    assert ending.reason == turn_ending.ERROR and ending.detail == "boom"
    assert out[0].data["message"] == ending.line()


def test_codex_usage_limit_and_policy_declines_are_typed_endings():
    """``codexErrorInfo`` names the reason (app-server 0.156.1): a usage limit
    ends with its reset from the last rate-limit snapshot's reached window,
    a cyber, biology or misalignment policy block ends as a decline; any
    other failure stays a plain error."""
    from core.events import turn_ending
    from core.layers.codex import CodexEvent, CodexEventTranslator
    from core.layers.codex.translator import task_complete_ending

    t = CodexEventTranslator()
    t.translate(CodexEvent(type="account/rateLimits/updated", data={"rateLimits": {
        "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1790000000},
        "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1790500000},
    }}))
    out = t.translate(CodexEvent(type="turn/completed", data={"turn": {
        "status": "failed", "error": {"message": "You've hit your usage limit.",
                                      "codexErrorInfo": "usageLimitExceeded"}}}))
    assert [e.type for e in out] == ["error", "done"]
    ending = turn_ending.from_dict(out[0].data["ending"])
    assert ending.reason == turn_ending.LIMIT
    assert ending.resets_at == turn_ending.epoch_to_iso(1790000000)
    assert ending.detail == "You've hit your usage limit."
    assert ending.window == "five_hour"  # both Codex windows are account-wide
    assert out[0].data["message"] == ending.line()

    # Both windows reached: the account frees when the later one resets, the
    # weekly window here; a window of no declared length names none.
    for primary, secondary, window, at in (
            ({"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1790000000},
             {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1790500000},
             "seven_day", 1790500000),
            ({"usedPercent": 100, "resetsAt": 1790000000},
             {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1790500000},
             "", 1790000000)):
        t = CodexEventTranslator()
        t.translate(CodexEvent(type="account/rateLimits/updated", data={"rateLimits": {
            "primary": primary, "secondary": secondary}}))
        out = t.translate(CodexEvent(type="turn/completed", data={"turn": {
            "status": "failed", "error": {"message": "You've hit your usage limit.",
                                          "codexErrorInfo": "usageLimitExceeded"}}}))
        ending = turn_ending.from_dict(out[0].data["ending"])
        assert (ending.window, ending.resets_at) == (window, turn_ending.epoch_to_iso(at))

    for info, detail in (("cyberPolicy", "cyber"), ("bioPolicy", "bio"),
                         ("misalignmentPolicyViolation", "policy"),
                         ("tooManyDenials", turn_ending.DENIALS)):
        out = CodexEventTranslator().translate(CodexEvent(type="error", data={
            "error": {"message": "blocked", "codexErrorInfo": info},
            "threadId": "t", "turnId": "u", "willRetry": False}))
        ending = turn_ending.from_dict(out[0].data["ending"])
        assert (ending.reason, ending.detail) == (turn_ending.DECLINED, detail)
    # Codex 0.171's biology policy reads as the cyber one does, in a chat's
    # turn and in a terminal's rollout (snake case there).
    bio = CodexEventTranslator().translate(CodexEvent(type="turn/completed", data={"turn": {
        "status": "failed", "error": {"message": "blocked", "codexErrorInfo": "bioPolicy"}}}))
    assert turn_ending.from_dict(bio[0].data["ending"]) == turn_ending.TurnEnding(
        reason=turn_ending.DECLINED, detail="bio")
    assert task_complete_ending({"error": {"message": "blocked", "codex_error_info": "bio_policy"}}) == (
        turn_ending.TurnEnding(reason=turn_ending.DECLINED, detail="bio"))
    assert bio[0].data["message"] == ("⚠ The model's safety classifier declined this turn (bio), so it "
                                      "ended here. Rephrase the request, or continue on another model.")
    # Codex 0.160's Guardian circuit breaker: not the model's classifier, so
    # the ending says what happened and does not offer a model change.
    denials = turn_ending.TurnEnding(reason=turn_ending.DECLINED, detail=turn_ending.DENIALS)
    assert denials.line().startswith("⚠ Codex stopped this turn after too many of its actions were denied")
    assert "classifier" not in denials.line() and "another model" not in denials.line()
    assert denials.summary() == "Stopped after too many of its actions were denied."
    assert "permission mode" in denials.callback_note("w") and "classifier" not in denials.callback_note("w")
    # flexUnavailable (0.158) is no named reason: the ``error`` ending, the
    # daemon warm, Codex's words as the detail.
    out = CodexEventTranslator().translate(CodexEvent(type="turn/completed", data={"turn": {
        "status": "failed", "error": {"message": "flex", "codexErrorInfo": "flexUnavailable"}}}))
    flex = turn_ending.from_dict(out[0].data["ending"])
    assert (flex.reason, flex.detail) == (turn_ending.ERROR, "flex")

    out = CodexEventTranslator().translate(CodexEvent(type="turn/completed", data={"turn": {
        "status": "failed", "error": {"message": "boom", "codexErrorInfo": "internalServerError"}}}))
    assert turn_ending.from_dict(out[0].data["ending"]).reason == turn_ending.ERROR


@pytest.mark.parametrize("info, scope", [
    ("apiKeySpendLimitExceeded", "key"),
    ("projectSpendLimitExceeded", "project"),
    ("organizationSpendLimitExceeded", "organization"),
])
def test_codex_api_spend_limits_are_limits_that_name_their_scope(info, scope):
    """An OpenAI API spend limit (Codex 0.172) is a limit, not an engine
    error: its detail is Codex's own words, which name the scope, and it
    names no window and no reset. The same in a chat's turn and in a
    terminal's rollout (snake case there)."""
    import re

    from core.events import turn_ending
    from core.layers.codex import CodexEvent, CodexEventTranslator
    from core.layers.codex.translator import task_complete_ending

    words = f"Your API {scope} has reached its spend limit."
    out = CodexEventTranslator().translate(CodexEvent(type="turn/completed", data={"turn": {
        "status": "failed", "error": {"message": words, "codexErrorInfo": info}}}))
    assert [e.type for e in out] == ["error", "done"]
    ending = turn_ending.from_dict(out[0].data["ending"])
    assert ending == turn_ending.TurnEnding(reason=turn_ending.LIMIT, detail=words)
    assert out[0].data["message"] == f"⚠ Usage limit reached. {words}"
    snake = re.sub(r"([A-Z])", lambda m: "_" + m.group(1).lower(), info)
    assert task_complete_ending({"error": {"message": words, "codex_error_info": snake}}) == ending


def test_codex_error_codex_retries_does_not_end_the_turn():
    """``willRetry`` sits at the params' top level (0.156.1); a retried error
    is not the turn's end."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    retried = {"error": {"message": "stream disconnected"}, "threadId": "t", "turnId": "u",
               "willRetry": True}
    assert CodexEventTranslator().translate(CodexEvent(type="error", data=retried)) == []
    nested = {"error": {"message": "stream disconnected", "willRetry": True}}
    assert CodexEventTranslator().translate(CodexEvent(type="error", data=nested)) == []
    final = {**retried, "willRetry": False}
    assert [e.type for e in CodexEventTranslator().translate(CodexEvent(type="error", data=final))] == ["error"]


# ---------------------------------------------------------------------------
# Codex collab sub-agents (0.5) — collabAgentToolCall → SUBAGENT_START/END.
# Frames mirror a real gpt-5.4 multi_agent turn captured live.
# ---------------------------------------------------------------------------


def test_codex_translator_subagent_spawn_and_wait():
    """spawnAgent/completed → SUBAGENT_START keyed by the agent thread id
    (description from the spawn prompt); wait/completed → SUBAGENT_END for the
    agent whose agentsStates went terminal. Diffed from the authoritative
    agentsStates snapshot, so completions are per-agent (not coarse)."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    a1 = "019e8618-a5cb-7c13-bde2-97a5fec4caf8"
    a2 = "019e8618-a6a2-7681-b196-66f384f5a0ac"
    t = CodexEventTranslator(model="gpt-5.4")

    def completed(item):
        return t.translate(CodexEvent(type="item/completed", data={"item": item}))

    out = completed({
        "type": "collabAgentToolCall", "id": "c1", "tool": "spawnAgent",
        "status": "completed", "receiverThreadIds": [a1],
        "prompt": "Write exactly one 3-word phrase about the ocean. Return only the phrase.",
        "agentsStates": {a1: {"status": "pendingInit", "message": None}},
    })
    starts = [e for e in out if e.type == "subagent_start"]
    assert len(starts) == 1
    assert starts[0].data["tool_use_id"] == a1
    assert "ocean" in starts[0].data["description"]
    # Every Codex sub-agent is marked background: it runs on its own thread and
    # may outlive the main turn (clears on its own per-agent SUBAGENT_END).
    assert starts[0].data["run_in_background"] is True

    completed({
        "type": "collabAgentToolCall", "id": "c2", "tool": "spawnAgent",
        "status": "completed", "receiverThreadIds": [a2],
        "prompt": "Write exactly one 3-word phrase about mountains. Return only the phrase.",
        "agentsStates": {a2: {"status": "pendingInit", "message": None}},
    })

    out = completed({
        "type": "collabAgentToolCall", "id": "c3", "tool": "wait",
        "status": "completed", "receiverThreadIds": [a1],
        "agentsStates": {a1: {"status": "completed", "message": "Endless blue horizon"}},
    })
    assert [e.data["tool_use_id"] for e in out if e.type == "subagent_end"] == [a1]
    assert not [e for e in out if e.type == "subagent_start"]  # no duplicate START

    out = completed({
        "type": "collabAgentToolCall", "id": "c4", "tool": "wait",
        "status": "completed", "receiverThreadIds": [a2],
        "agentsStates": {a2: {"status": "completed", "message": "Silent alpine peaks"}},
    })
    assert [e.data["tool_use_id"] for e in out if e.type == "subagent_end"] == [a2]


def test_codex_translator_subagent_turn_end_sweep():
    """A sub-agent still active at turn end is swept to SUBAGENT_END (safety net),
    and the per-turn tracker resets so the next turn starts clean."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    a1 = "agent-thread-1"
    t = CodexEventTranslator(model="gpt-5.4")
    t.translate(CodexEvent(type="item/completed", data={"item": {
        "type": "collabAgentToolCall", "id": "c1", "tool": "spawnAgent",
        "status": "completed", "receiverThreadIds": [a1], "prompt": "do x",
        "agentsStates": {a1: {"status": "running", "message": None}},
    }}))
    out = t.translate(CodexEvent(type="turn/completed", data={"turn": {"status": "completed"}}))
    types = [e.type for e in out]
    assert types[0] == "subagent_end" and out[0].data["tool_use_id"] == a1
    assert types[-2:] == ["metadata", "done"]
    # Reset: a second turn doesn't re-end the (already-swept) agent.
    out2 = t.translate(CodexEvent(type="turn/completed", data={"turn": {"status": "completed"}}))
    assert not [e for e in out2 if e.type == "subagent_end"]


def test_codex_translator_subagent_terminal_without_prior_start():
    """Robustness: a first agentsStates sighting that is ALREADY terminal (a
    spawn we never saw active) emits START then END so the widget renders +
    clears rather than being dropped."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    a1 = "agent-thread-9"
    t = CodexEventTranslator()
    out = t.translate(CodexEvent(type="item/completed", data={"item": {
        "type": "collabAgentToolCall", "id": "c1", "tool": "wait",
        "status": "completed", "receiverThreadIds": [a1],
        "agentsStates": {a1: {"status": "completed", "message": "done"}},
    }}))
    assert [e.type for e in out] == ["subagent_start", "subagent_end"]
    assert out[0].data["tool_use_id"] == a1 and out[1].data["tool_use_id"] == a1


def test_codex_translator_suppresses_subagent_thread_notifications():
    """Multi-agent thread demux (live-validated): the daemon multiplexes each
    spawned sub-agent thread onto the one connection. Only the MAIN thread's
    stream surfaces — a sub-agent's own agentMessage / turn-completion must NOT
    leak as the main agent's text or emit a premature DONE/METADATA. The main
    thread id is captured from its first turn/started; everything tagged with a
    different threadId is dropped."""
    from core.layers.codex import CodexEvent, CodexEventTranslator

    MAIN, SUB = "main-thread", "sub-thread"
    t = CodexEventTranslator(model="gpt-5.4")

    # First turn/started captures the main thread id (its output is suppressed).
    assert t.translate(CodexEvent(type="turn/started", data={"threadId": MAIN, "turn": {}})) == []
    # Main-thread agent text → surfaces.
    out = t.translate(CodexEvent(type="item/agentMessage/delta",
                                 data={"threadId": MAIN, "itemId": "m1", "delta": "main text"}))
    assert [e.type for e in out] == ["text"] and out[0].data["content"] == "main text"
    # Sub-agent thread's own text → SUPPRESSED (no leak into the main chat).
    assert t.translate(CodexEvent(type="item/agentMessage/delta",
                                  data={"threadId": SUB, "itemId": "s1", "delta": "secret subagent text"})) == []
    assert t.translate(CodexEvent(type="item/completed", data={
        "item": {"type": "agentMessage", "id": "s1", "text": "secret subagent text"}, "threadId": SUB})) == []
    # Sub-agent thread's turn/completed → SUPPRESSED (no premature DONE/METADATA).
    assert t.translate(CodexEvent(type="turn/completed",
                                  data={"threadId": SUB, "turn": {"status": "completed"}})) == []
    # Main thread's turn/completed → the ONE METADATA + DONE.
    out = t.translate(CodexEvent(type="turn/completed",
                                 data={"threadId": MAIN, "turn": {"status": "completed"}}))
    assert [e.type for e in out] == ["metadata", "done"]


# ---------------------------------------------------------------------------
# Codex effort xhigh + max collapse
# ---------------------------------------------------------------------------


def test_codex_effort_collapses_xhigh_and_max():
    """Platform max collapses onto Codex 'xhigh' for pre-5.6 models (their
    scale tops there) and passes through as wire 'max' on the gpt-5.6 family
    — same mapping used by both local and remote paths."""
    from core.layers.codex.helpers import map_effort_to_codex

    assert map_effort_to_codex("low") == "low"
    assert map_effort_to_codex("medium") == "medium"
    assert map_effort_to_codex("high") == "high"
    assert map_effort_to_codex("xhigh") == "xhigh"
    assert map_effort_to_codex("max") == "xhigh"  # pre-5.6 collapse
    assert map_effort_to_codex("max", "gpt-5.6-sol") == "max"  # 5.6 unlock
    assert map_effort_to_codex("ultra", "gpt-5.6-sol") == "ultra"  # Sol/Terra/Astra
    assert map_effort_to_codex("ultra", "gpt-5.6-luna") == "max"  # Luna ceiling


# ---------------------------------------------------------------------------
# Direct LLM: refuses-remote by design
# ---------------------------------------------------------------------------


def test_direct_llm_always_returns_local_layer_even_with_remote_target():
    """Direct LLM has no satellite path. SessionManager must return the
    DirectLLMExecutionLayer regardless of execution_target — Direct LLM
    sessions can't be migrated to a satellite."""
    from core.session.session_manager import _direct_layer, get_execution_layer

    with patch("core.session.session_manager.agent_store") as mock_store:
        mock_store.get_agent.return_value = {
            "execution_path": "direct-llm",
            "execution_target": "some-remote-machine-id",  # ignored
        }
        layer = get_execution_layer("test-agent")
        assert layer is _direct_layer


def test_direct_llm_local_target_returns_local():
    """The expected local case for Direct LLM also returns the direct layer."""
    from core.session.session_manager import _direct_layer, get_execution_layer

    with patch("core.session.session_manager.agent_store") as mock_store:
        mock_store.get_agent.return_value = {
            "execution_path": "direct-llm",
            "execution_target": "local",
        }
        layer = get_execution_layer("test-agent")
        assert layer is _direct_layer


def test_codex_translator_rate_limits_recorded_not_emitted():
    """``account/rateLimits/updated`` feeds the pool's window samples on a side
    channel and never becomes a CommonEvent (a pool account's usage is not
    the chatting user's business)."""
    from unittest.mock import patch

    from core.layers.codex import CodexEvent, CodexEventTranslator

    snapshot = {"limitName": "codex", "planType": "plus",
                "primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 1789114918},
                "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 1789447223}}
    with patch("core.layers.codex.usage.record_snapshot_async") as rec:
        t = CodexEventTranslator(session_id="sess-1")
        assert t.translate(CodexEvent(type="account/rateLimits/updated",
                                      data={"rateLimits": snapshot})) == []
        rec.assert_called_once_with("sess-1", snapshot)
        # Params that ARE the snapshot (no wrapper) work too.
        rec.reset_mock()
        assert t.translate(CodexEvent(type="account/rateLimits/updated", data=snapshot)) == []
        rec.assert_called_once_with("sess-1", snapshot)
        # No session id (back-compat construction): nothing to attribute to.
        rec.reset_mock()
        assert CodexEventTranslator().translate(
            CodexEvent(type="account/rateLimits/updated", data={"rateLimits": snapshot})) == []
        rec.assert_not_called()


@pytest.mark.parametrize("message,level", [
    ("`--dangerously-bypass-hook-trust` is enabled. Enabled hooks may run without review for this invocation.",
     "DEBUG"),
    ("Falling back from WebSockets to HTTPS transport. unexpected status 401", "INFO"),
    ("failed to parse hooks config /x/.codex/hooks.json: expected value", "WARNING"),
])
def test_codex_warning_is_logged_by_kind_and_never_shown(caplog, message, level):
    """A ``warning`` (0.163 to 0.166): the platform's own hook-trust flag, a
    fallback Codex recovers from, or the operator's (a hooks file that did
    not load) by its log level; none is chat content."""
    import logging

    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    with caplog.at_level(logging.DEBUG, logger="codex-layer"):
        out = t.translate(CodexEvent(type="warning", data={"threadId": "main", "message": message}))
    assert out == []
    [rec] = [r for r in caplog.records if r.getMessage().startswith("Codex warning:")]
    assert rec.levelname == level
    assert "unhandled notification" not in caplog.text


@pytest.mark.parametrize("method", ["thread/settings/updated", "remoteControl/status/changed",
                                    "model/verification"])
def test_codex_housekeeping_notifications_are_quiet(caplog, method):
    import logging

    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    with caplog.at_level(logging.DEBUG, logger="codex-layer"):
        assert t.translate(CodexEvent(type=method, data={"threadId": "main"})) == []
    assert "unhandled notification" not in caplog.text


@pytest.mark.parametrize("method,params,level,text", [
    ("guardianWarning", {"threadId": "main", "message": "Automatic approval review timed out"},
     "INFO", "Automatic approval review timed out"),
    ("windows/worldWritableWarning", {"samplePaths": ["C:\\Temp"], "extraCount": 2, "failedScan": False},
     "WARNING", "C:\\Temp"),
])
def test_codex_operator_notices_are_logged_not_shown(caplog, method, params, level, text):
    """Auto's reviewer message and a Windows machine's unprotectable folders
    leave a log line for the operator; neither is chat content."""
    import logging

    from core.layers.codex import CodexEvent, CodexEventTranslator

    t = CodexEventTranslator()
    with caplog.at_level(logging.DEBUG, logger="codex-layer"):
        assert t.translate(CodexEvent(type=method, data=params)) == []
    [rec] = [r for r in caplog.records if text in r.getMessage()]
    assert rec.levelname == level
