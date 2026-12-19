"""Tests for core.session.codex_rollout_tailer — interactive Codex rollout → chat_messages.

Uses synthetic rollout JSONL matching the real on-disk shapes (verified against live
``rollout-*.jsonl``): outer ``{type, payload}``; ``session_meta`` carries ``id`` /
``cwd`` / ``originator`` / ``thread_source``; a turn message is ``response_item`` with
``payload.type=="message"``, ``payload.role`` (user|assistant|developer) and
``payload.content[]`` blocks of ``{type: input_text|output_text, text}``. Monkeypatches
the DB so it's DB-free. The rollout reaches the platform as the lines its machine
forwards (``tail_lines``); ``_tail`` hands over a rollout file's lines past those it
handed before, as the machine's byte offset does. Covers filtering, thread-id capture
and the append-only re-tail.
"""
import json
from pathlib import Path

import pytest

from core.session import codex_rollout_tailer as C

# Session id -> how many of its rollout's lines the stand-in machine forwarded.
_handed: dict[str, int] = {}


def _tail(session_id: str, chat_id: str, path) -> dict:
    """The rollout's lines past those already forwarded, handed over as the
    session's machine forwards them."""
    lines = Path(path).read_text().splitlines()
    start = _handed.get(session_id, 0)
    _handed[session_id] = len(lines)
    return C.tail_lines(session_id, chat_id, lines[start:])


def _line(obj: dict) -> str:
    return json.dumps(obj) + "\n"


def _meta(tid: str, cwd: str = "/users/alice", originator: str = "codex-tui",
          thread_source: str = "user") -> str:
    return _line({"type": "session_meta", "payload": {
        "id": tid, "cwd": cwd, "originator": originator, "thread_source": thread_source}})


def _msg(role: str, text: str) -> str:
    block = "output_text" if role == "assistant" else "input_text"
    return _line({"type": "response_item", "payload": {
        "type": "message", "role": role, "content": [{"type": block, "text": text}]}})


# A realistic developer perms message + the synthetic AGENTS.md user injection.
_DEV = _msg("developer", "<permissions instructions>\nFilesystem sandboxing...")
_AGENTS = _msg("user", "# AGENTS.md instructions for /users/alice\n<INSTRUCTIONS>\n...")


class _Captured(list):
    """A list of (role, content) rows that also carries the ``update_chat``
    kwargs list as ``.updates`` — one fixture value exposing both (a plain list
    can't take an attribute). Pump-shaped event rows land in ``.events`` as
    (event_type, parsed event_data); ``.order`` records every row's insert
    order for interleaving assertions."""
    updates: list
    events: list
    order: list
    sync: list       # each message row's sync_search flag
    rebuilds: list   # the chat ids whose search row was rebuilt, in order
    data: list       # each message row's event_data ('{"note": true}' on a note)


@pytest.fixture(autouse=True)
def _capture(monkeypatch):
    rows = _Captured()
    rows.events = []
    rows.order = []
    rows.sync = []
    rows.rebuilds = []
    rows.data = []
    updates = []
    import storage.database as db

    def _add(chat_id, role, content="", event_type="", event_data="", author_sub="", **kw):
        if role == "event":
            rows.events.append((event_type, json.loads(event_data)))
            rows.order.append(("event", event_type))
        else:
            rows.append((role, content))
            rows.order.append((role, content))
            rows.sync.append(kw.get("sync_search", True))
            rows.data.append(event_data)

    monkeypatch.setattr(db, "add_chat_message", _add)
    monkeypatch.setattr(db, "rebuild_chat_search", rows.rebuilds.append)
    monkeypatch.setattr(db, "update_chat", lambda cid, **kw: updates.append(kw))
    monkeypatch.setattr(db, "set_chat_title_if_unset",
                        lambda cid, title: updates.append({"title": title}) or True)
    monkeypatch.setattr(db, "get_chat", lambda cid: {"user_sub": "u", "title": "", "codex_thread_id": ""})
    monkeypatch.setattr(db, "get_chat_messages", lambda cid, limit=500: [])
    _handed.clear()
    C._thread_saved.clear()
    C._tool_events.clear()
    C._usage_models.clear()
    from core.session import transcript_tool_events as _TE
    _TE._sent_prompts.clear()
    rows.updates = updates  # expose both via one fixture value
    return rows


def _evt(ptype: str, **payload) -> str:
    return _line({"type": "event_msg", "payload": {"type": ptype, **payload}})


def _write(tmp_path, *lines: str) -> str:
    p = tmp_path / "rollout-2026-06-15T00-00-00-tid.jsonl"
    p.write_text("".join(lines))
    return str(p)


def test_persists_user_and_assistant_filters_synthetic(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("019ec-tid"),
        _DEV,                       # developer perms — filtered
        _AGENTS,                    # synthetic AGENTS.md user — filtered
        _msg("user", "check my emails"),
        _msg("assistant", "On it."),
        _msg("assistant", "Found 3 unread."),
    )
    stats = _tail("s1", "c1", path)
    assert stats["persisted"] == 3
    assert _capture == [
        ("user", "check my emails"),
        ("assistant", "On it."),
        ("assistant", "Found 3 unread."),
    ]
    # Early-title counters: assistant text only (the user row never counts).
    assert stats["assistant_chars"] == len("On it.") + len("Found 3 unread.")
    assert stats["tool_rows"] == 0
    # Thread id captured from session_meta.id.
    assert {"codex_thread_id": "019ec-tid"} in _capture.updates


def test_turn_complete_signal_from_task_complete(tmp_path, _capture):
    # A finished turn writes event_msg/task_complete with last_agent_message; the
    # tailer reports turn_complete (+ the final text) so interactive_session can
    # fire the interactive-task completion (gated bg-empty + min-time there).
    path = _write(
        tmp_path,
        _meta("tidtc"),
        _msg("user", "do it"),
        _msg("assistant", "All done."),
        _evt("task_complete", last_agent_message="All done."),
    )
    stats = _tail("stc", "ctc", path)
    assert stats["turn_complete"] is True
    assert stats["last_message"] == "All done."
    # The final message is still persisted (task_complete is just the marker).
    assert _capture == [("user", "do it"), ("assistant", "All done.")]


def test_no_turn_complete_mid_turn(tmp_path, _capture):
    # task_started but no task_complete yet → not a turn boundary; the watcher
    # must keep waiting (no false completion during a long turn).
    path = _write(
        tmp_path,
        _meta("tidmid"),
        _evt("task_started"),
        _msg("user", "do it"),
        _msg("assistant", "Working on it…"),
    )
    stats = _tail("smid", "cmid", path)
    assert stats["turn_complete"] is False
    assert stats["last_message"] == ""


def test_turn_aborted_closes_turn_without_completion(tmp_path, _capture):
    # ESC / dashboard Stop: codex ends the turn with event_msg/turn_aborted
    # (no task_complete) plus a synthetic <turn_aborted> user message. The
    # turn must CLOSE (last_signal end_turn) with NO completion signal, and
    # the synthetic message must stay out of chat history.
    path = _write(
        tmp_path,
        _meta("tidab"),
        _evt("task_started"),
        _msg("user", "run the sleeps"),
        _msg("assistant", "2 completed."),
        _msg("user", "<turn_aborted>\nThe user interrupted the previous turn "
                     "on purpose. Any running unified exec processes may "
                     "still be running in the background."),
        _evt("turn_aborted", turn_id="t-1", reason="interrupted"),
    )
    stats = _tail("sab", "cab", path)
    assert stats["last_signal"] == "end_turn"
    assert stats["turn_complete"] is False
    assert _capture == [("user", "run the sleeps"), ("assistant", "2 completed.")]


def test_skips_non_message_items(tmp_path, _capture):
    # Items with nothing to persist: an empty (encrypted-only) reasoning item,
    # event_msg markers, and unknown response_item types.
    path = _write(
        tmp_path,
        _meta("tid2"),
        _line({"type": "response_item", "payload": {"type": "reasoning", "content": []}}),
        _line({"type": "event_msg", "payload": {"type": "task_complete"}}),
        _line({"type": "response_item", "payload": {"type": "ghost_item"}}),
        _msg("user", "hi"),
    )
    _tail("s2", "c2", path)
    assert _capture == [("user", "hi")]
    assert _capture.events == []


def test_idempotent_append_only_retail(tmp_path, _capture):
    p = tmp_path / "r.jsonl"
    p.write_text(_meta("tid3") + _msg("user", "first"))
    assert _tail("s3", "c3", str(p))["persisted"] == 1
    # Re-tail, no new lines → nothing.
    assert _tail("s3", "c3", str(p))["persisted"] == 0
    with open(p, "a") as fh:
        fh.write(_msg("assistant", "second"))
    assert _tail("s3", "c3", str(p))["persisted"] == 1
    assert _capture == [("user", "first"), ("assistant", "second")]


def test_last_signal_batch_boundary_user_after_task_complete(tmp_path, _capture):
    """[task_complete, user new-prompt] in one forwarded batch still reports
    turn_complete=True, but last_signal MUST be "user" — a new turn is opening,
    so turn-open consumers (prompt-injection gates) must not read it as idle."""
    path = _write(
        tmp_path,
        _meta("tidls1"),
        _msg("assistant", "Done."),
        _evt("task_complete", last_agent_message="Done."),
        _msg("user", "next thing please"),
    )
    stats = _tail("sls1", "cls1", path)
    assert stats["turn_complete"] is True
    assert stats["last_signal"] == "user"


def test_last_signal_end_turn_and_mid_turn(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("tidls2"),
        _msg("user", "go"),
        _msg("assistant", "Finished."),
        _evt("task_complete", last_agent_message="Finished."),
    )
    assert _tail("sls2", "cls2", path)["last_signal"] == "end_turn"

    p2 = tmp_path / "r-mid.jsonl"
    p2.write_text(_meta("tidls3") + _msg("user", "go") + _msg("assistant", "Working…"))
    assert _tail("sls3", "cls3", str(p2))["last_signal"] == "tool_use"


def test_the_signal_carries_its_lines_own_time(tmp_path, _capture):
    """``last_signal_at`` is the journal time of the line behind the signal
    (the clock of the host Codex runs on): a terminal parked on a dialog
    compares it with the gate's own stamp."""
    from datetime import datetime
    path = tmp_path / "r-ts.jsonl"
    path.write_text(
        _meta("tidts1")
        + _line({"timestamp": "2026-10-09T01:00:00.000Z", "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "go"}]}})
        + _line({"timestamp": "2026-10-09T01:00:02.500Z", "type": "response_item", "payload": {
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "Working"}]}})
    )
    stats = _tail("sts1", "cts1", str(path))
    assert stats["last_signal"] == "tool_use"
    assert stats["last_signal_at"] == datetime.fromisoformat("2026-10-09T01:00:02.500+00:00").timestamp()


def test_last_signal_none_for_non_turn_batch(tmp_path, _capture):
    # session_meta / reasoning items aren't turn-relevant — last_signal stays None.
    path = _write(
        tmp_path,
        _meta("tidls4"),
        _line({"type": "response_item", "payload": {"type": "reasoning", "content": []}}),
    )
    assert _tail("sls4", "cls4", path)["last_signal"] is None


def test_title_from_prompt_strips_injected_time_prelude():
    # Twin of transcript_tailer: injected stamps never become the title, and a
    # prelude-only prompt returns "" (chat stays untitled for the next prompt).
    stamp = "[Current time: Tuesday, July 07, 2026 19:31 (7:31 PM) Europe/Athens (UTC+03:00)]\n\n"
    assert C._title_from_prompt(stamp + "Fix the flaky login test") == "Fix the flaky login test"
    assert C._title_from_prompt(stamp + stamp + "Fix it") == "Fix it"
    assert C._title_from_prompt(stamp.strip()) == ""


# ---------------------------------------------------------------------------
# Tool-event persistence — pump-shaped rows (headless parity)
# ---------------------------------------------------------------------------

def _fn_call(name: str, call_id: str, args: dict) -> str:
    return _line({"type": "response_item", "payload": {
        "type": "function_call", "name": name, "call_id": call_id,
        "id": "fc_" + call_id, "arguments": json.dumps(args)}})


def _fn_out(call_id: str, output: str) -> str:
    return _line({"type": "response_item", "payload": {
        "type": "function_call_output", "call_id": call_id, "output": output}})


def test_exec_command_pair_persists_bash_row(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("tt1"),
        _msg("user", "list the workspace"),
        _fn_call("exec_command", "call_1", {"cmd": "ls -la /users/alice", "workdir": "/users/alice"}),
        _fn_out("call_1", "total 8\ndrwxr-xr-x notes"),
        _msg("assistant", "Two entries."),
    )
    stats = _tail("st1", "ct1", path)
    assert stats["persisted"] == 3
    assert _capture.order == [
        ("user", "list the workspace"),
        ("event", "tool"),
        ("assistant", "Two entries."),
    ]
    (etype, evt), = _capture.events
    assert evt == {
        "type": "tool", "name": "Bash", "tool_id": "call_1",
        "summary": "ls -la /users/alice", "active": False,
        "tool_input": {"cmd": "ls -la /users/alice", "workdir": "/users/alice"},
        "tool_result": "total 8\ndrwxr-xr-x notes", "result_summary": "2 lines",
        "is_error": False,
    }


def test_a_wrapped_exec_command_row_shows_the_line(tmp_path, _capture):
    # The permission gate hands a Codex line to bash in its wrapper; a
    # record that holds the wrapper shows the line, and any other text as
    # it came.
    from core.layers.codex.codex_start_settings import bash_wrapped
    wrapped = bash_wrapped("/bin/bash", "echo 'a b'")
    path = _write(
        tmp_path, _meta("tt9"),
        _fn_call("exec_command", "call_w", {"cmd": wrapped, "workdir": "/w"}),
        _fn_out("call_w", "a b"),
        _fn_call("exec_command", "call_p", {"cmd": "'/opt/bash' '-c' 'ls'"}),
        _fn_out("call_p", ""),
    )
    _tail("st9", "ct9", path)
    shown = [(evt["summary"], evt["tool_input"]["cmd"]) for _, evt in _capture.events]
    assert shown == [("echo 'a b'", "echo 'a b'"), ("'/opt/bash' '-c' 'ls'", "'/opt/bash' '-c' 'ls'")]


def test_tool_pair_across_batches_and_dedupe(tmp_path, _capture):
    p = tmp_path / "r.jsonl"
    p.write_text(_meta("tt2") + _fn_call("get_goal", "call_g", {}))
    assert _tail("st2", "ct2", str(p))["persisted"] == 0
    with open(p, "a") as fh:
        fh.write(_fn_out("call_g", '{"goal":null}'))
    assert _tail("st2", "ct2", str(p))["persisted"] == 1
    assert _tail("st2", "ct2", str(p))["persisted"] == 0
    assert [e for e, _ in _capture.events] == ["tool"]


def test_update_plan_persists_todowrite_snapshot(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("tt3"),
        _fn_call("update_plan", "call_p", {"plan": [
            {"step": "Inspect workspace", "status": "in_progress"},
            {"step": "Create scaffold", "status": "inProgress"},
            {"step": "Verify", "status": "someday"},
        ]}),
        _fn_out("call_p", "Plan updated"),
    )
    _tail("st3", "ct3", path)
    (etype, evt), = _capture.events  # the output is dropped — one row only
    assert (etype, evt["name"]) == ("tool", "TodoWrite")
    assert evt["tool_input"]["todos"] == [
        {"content": "Inspect workspace", "status": "in_progress"},
        {"content": "Create scaffold", "status": "in_progress"},
        {"content": "Verify", "status": "pending"},
    ]


def test_delegate_call_is_suppressed(tmp_path, _capture):
    # The delegation endpoint persists its own delegate_spawn row — the raw MCP
    # call must not double-render (headless _SKIP_TOOL_PERSIST parity).
    path = _write(
        tmp_path,
        _meta("tt4"),
        _fn_call("delegate", "call_d", {"name": "job", "prompt": "do it"}),
        _fn_out("call_d", "Delegated 'job'"),
    )
    _tail("st4", "ct4", path)
    assert _capture.events == []


def test_custom_tool_call_apply_patch_summary(tmp_path, _capture):
    patch = ("*** Begin Patch\n*** Add File: workspace/notes/README.md\n+# Notes\n"
             "*** Update File: workspace/notes/index.md\n+x\n*** End Patch")
    path = _write(
        tmp_path,
        _meta("tt5"),
        _line({"type": "response_item", "payload": {
            "type": "custom_tool_call", "name": "apply_patch",
            "call_id": "call_ap", "id": "ctc_1", "input": patch}}),
        _line({"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": "call_ap",
            "output": "patch applied"}}),
    )
    _tail("st5", "ct5", path)
    (_, evt), = _capture.events
    assert evt["name"] == "apply_patch"
    assert evt["summary"] == "README.md, index.md"
    assert evt["tool_result"] == "patch applied"


def test_apply_patch_records_its_paths_for_the_checks(tmp_path, _capture):
    # The terminal's post_tool record carries the patch's files the way the
    # headless translator's fileChange paths do (a move keyed by its source),
    # so a check's changed set sees an edit-only turn as a write.
    from core.session import session_events
    patch = ("*** Begin Patch\n*** Add File: notes/new.md\n+x\n"
             "*** Update File: notes/old.md\n*** Move to: notes/moved.md\n@@\n-a\n+b\n"
             "*** Delete File: notes/gone.md\n*** End Patch")
    path = _write(
        tmp_path,
        _meta("tt5p"),
        _line({"type": "response_item", "payload": {
            "type": "custom_tool_call", "name": "apply_patch",
            "call_id": "call_ap", "input": patch}}),
        _line({"type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": "call_ap",
            "output": "patch applied"}}),
    )
    session_events.cleanup_session("st5p")
    try:
        _tail("st5p", "ct5p", path)
        rec, = session_events.tool_records("st5p")
    finally:
        session_events.cleanup_session("st5p")
    assert rec.tool_name == "apply_patch" and rec.source == "tailer"
    assert rec.paths == ("notes/new.md", "notes/old.md", "notes/gone.md")
    # The persisted row keeps the raw input only.
    (_, evt), = _capture.events
    assert evt["tool_input"] == {"input": patch}


def test_tool_result_truncation_mirrors_hook_policy(tmp_path, _capture):
    big = "\n".join(f"line {i}" for i in range(600))
    path = _write(
        tmp_path,
        _meta("tt6"),
        _fn_call("exec_command", "call_big", {"cmd": "cat big"}),
        _fn_out("call_big", big),
    )
    _tail("st6", "ct6", path)
    result = _capture.events[0][1]["tool_result"]
    assert result.endswith("... (100 more lines)")
    assert "line 499" in result and "line 500" not in result


def test_reasoning_summary_persists_as_thinking(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("tt7"),
        _line({"type": "response_item", "payload": {
            "type": "reasoning", "id": "rs_1",
            "summary": [{"type": "summary_text", "text": "I should check the file."}],
            "encrypted_content": "gAAAA..."}}),
        _line({"type": "response_item", "payload": {
            "type": "reasoning", "id": "rs_2", "summary": [],
            "encrypted_content": "gAAAB..."}}),  # nothing readable — skipped
        _msg("assistant", "Checked."),
    )
    stats = _tail("st7", "ct7", path)
    assert stats["persisted"] == 2
    assert _capture.events == [
        ("thinking", {"type": "thinking", "content": "I should check the file."}),
    ]
    assert _capture.order[0] == ("event", "thinking")  # before the text row


def test_tool_search_and_web_search_rows(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("tt8"),
        _line({"type": "response_item", "payload": {
            "type": "tool_search_call", "call_id": "call_ts", "id": "tsc_1",
            "arguments": {"query": "delegation tools", "limit": 5}}}),
        _line({"type": "response_item", "payload": {
            "type": "tool_search_output", "call_id": "call_ts",
            "tools": [{"type": "namespace", "name": "mcp__delegation_mcp"}]}}),
        _line({"type": "response_item", "payload": {
            "type": "web_search_call", "id": "ws_1",
            "action": {"type": "search", "query": "otodock docs"}}}),
    )
    _tail("st8", "ct8", path)
    assert [(e, d["name"]) for e, d in _capture.events] == [
        ("tool", "ToolSearch"), ("tool", "web_search")]
    ts, ws = (d for _, d in _capture.events)
    assert ts["summary"] == "delegation tools"
    assert "mcp__delegation_mcp" in ts["tool_result"]
    assert ws["summary"] == "otodock docs"
    assert "tool_result" not in ws  # server-side tool — no output item exists


def test_orphaned_pending_call_drops_on_forget(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("tt10"),
        _fn_call("exec_command", "call_hang", {"cmd": "sleep 999"}),
    )
    _tail("st10", "ct10", path)
    C.forget("st10")
    assert _capture.events == []
    assert "st10" not in C._tool_events


# ---------------------------------------------------------------------------
# request_user_input — question row + turn park (Claude AskUserQuestion parity)
# ---------------------------------------------------------------------------

_Q_ARGS = {"questions": [{"header": "Preference", "id": "pref",
                          "question": "Which option?",
                          "options": [{"label": "Alpha", "description": "a"},
                                      {"label": "Beta", "description": "b"}]}]}


def test_question_pending_parks_turn(tmp_path, _capture):
    # An unanswered request_user_input at batch end folds to a turn close with
    # question_pending — the TUI is blocked on the picker.
    path = _write(
        tmp_path,
        _meta("tq1"),
        _msg("user", "set it up"),
        _fn_call("request_user_input", "call_q1", _Q_ARGS),
    )
    stats = _tail("sq1", "cq1", path)
    assert stats["question_pending"] is True
    assert stats["last_signal"] == "end_turn"
    assert stats["turn_complete"] is False
    (etype, evt), = _capture.events
    assert etype == "question"
    assert evt == {"type": "question", "tool_name": "request_user_input",
                   "tool_input": _Q_ARGS, "tool_id": "call_q1"}


def test_question_answered_in_batch_no_fold(tmp_path, _capture):
    # Fire + answer + completion in one batch: the question row persists, the
    # answer output attaches nothing, and the turn completes normally.
    path = _write(
        tmp_path,
        _meta("tq2"),
        _msg("user", "set it up"),
        _fn_call("request_user_input", "call_q2", _Q_ARGS),
        _fn_out("call_q2", '{"answers":{"pref":{"answers":["Alpha"]}}}'),
        _msg("assistant", "Alpha it is."),
        _evt("task_complete", last_agent_message="Alpha it is."),
    )
    stats = _tail("sq2", "cq2", path)
    assert stats["question_pending"] is False
    assert stats["turn_complete"] is True
    assert [e for e, _ in _capture.events] == ["question"]
    assert ("assistant", "Alpha it is.") in _capture


def test_question_then_turn_aborted_no_fold(tmp_path, _capture):
    # ESC on the picker: turn_aborted lands after the call — the fold must not
    # override the real close (no "needs your input" ping for a dismissal).
    path = _write(
        tmp_path,
        _meta("tq3"),
        _fn_call("request_user_input", "call_q3", _Q_ARGS),
        _evt("turn_aborted", reason="interrupted"),
    )
    stats = _tail("sq3", "cq3", path)
    assert stats["question_pending"] is False
    assert stats["last_signal"] == "end_turn"
    assert stats["turn_complete"] is False


def test_question_answer_only_batch_keeps_none_signal(tmp_path, _capture):
    # Batch N parks; batch N+1 carries ONLY the answer output — it must not
    # re-park (question_pending False) nor fabricate a turn signal.
    p = tmp_path / "r.jsonl"
    p.write_text(_meta("tq4") + _fn_call("request_user_input", "call_q4", _Q_ARGS))
    stats = _tail("sq4", "cq4", str(p))
    assert stats["question_pending"] is True
    with open(p, "a") as fh:
        fh.write(_fn_out("call_q4", '{"answers":{}}'))
    stats = _tail("sq4", "cq4", str(p))
    assert stats["question_pending"] is False
    assert stats["last_signal"] is None
    assert [e for e, _ in _capture.events] == ["question"]


def _token_count(ts: str, total: int, inp: int, cached: int, out: int) -> str:
    return _line({"timestamp": ts, "type": "event_msg", "payload": {
        "type": "token_count", "info": {
            "total_token_usage": {"input_tokens": total - out, "cached_input_tokens": 0,
                                  "output_tokens": out, "reasoning_output_tokens": 0,
                                  "total_tokens": total},
            "last_token_usage": {"input_tokens": inp, "cached_input_tokens": cached,
                                 "output_tokens": out, "reasoning_output_tokens": 0,
                                 "total_tokens": inp + out},
            "model_context_window": 258400,
        }}})


def _turn_ctx(model: str) -> str:
    return _line({"type": "turn_context", "payload": {"model": model, "cwd": "/x"}})


@pytest.fixture
def _usage_env(monkeypatch):
    """Pin every external the usage path touches — captured rows instead of DB
    writes, a fixed pool binding, deterministic pricing, no agent-config reads."""
    rows: list[dict] = []
    import config
    from core.session import visibility
    from services.billing import usage_service
    from services.engines import subscription_pool

    def _record(batch):
        rows.extend(batch)
        return list(range(len(batch)))

    monkeypatch.setattr(usage_service, "record_turn_usage", _record)
    monkeypatch.setattr(subscription_pool, "get_session_subscription",
                        lambda sid: "sub-codex")
    monkeypatch.setattr(visibility, "is_shared_only", lambda agent: False)
    monkeypatch.setattr("configuration.models.get_model_pricing",
                        lambda m, p="": (10.0, 50.0, 12.5, 1.0))
    monkeypatch.setattr(config, "get_model_provider", lambda m: "openai")
    return rows


def test_usage_sums_last_token_usage_with_cache_split(tmp_path, _capture, _usage_env):
    # Two API calls in one batch: input column = non-cached input, cache_read =
    # cached (headless translator parity), summed across events; model from
    # turn_context. The session was seeked at attach (offset present), so this
    # is a live tail, not the calibrate-only first re-read.
    path = _write(
        tmp_path,
        _turn_ctx("gpt-5.5"),
        _token_count("t1", 14910, 14704, 10112, 206),
        _token_count("t2", 30130, 15097, 14208, 123),
    )
    _handed["su1"] = 0
    stats = _tail("su1", "cu1", path)
    assert stats["usage_rows"] == 1
    (row,) = _usage_env
    assert row["input_tokens"] == (14704 - 10112) + (15097 - 14208)
    assert row["cache_read"] == 10112 + 14208
    assert row["output_tokens"] == 206 + 123
    assert row["cache_write"] == 0
    assert row["model"] == "gpt-5.5" and row["provider"] == "openai"
    assert row["source_key"] == "sub-codex"
    # (5481*10 + 329*50 + 24320*1.0) / 1e6 with the pinned pricing
    assert row["cost_usd"] == pytest.approx(0.09558)


def test_usage_duplicate_event_claims_once(_capture, _usage_env):
    # A re-delivered token_count line (same timestamp + cumulative total) must
    # not double-count — satellite path modeled via tail_lines.
    tc = _token_count("t1", 14910, 14704, 10112, 206)
    s1 = C.tail_lines("su2", "cu2", [tc])
    s2 = C.tail_lines("su2", "cu2", [tc])
    assert s1["usage_rows"] == 1 and s2["usage_rows"] == 0
    assert len(_usage_env) == 1


def test_a_message_line_sent_again_is_one_row(_capture):
    """A machine sends a terminal's lines again at a sign-in when the ack for
    them was lost: the same line,
    by its time, role and words, writes one row. The same words at another
    time are another row."""
    def stamped(role, text, at):
        obj = json.loads(_msg(role, text))
        obj["timestamp"] = at
        return _line(obj)
    turn = [stamped("user", "Hi", "2026-01-01T00:00:01.100Z"),
            stamped("assistant", "Hello.", "2026-01-01T00:00:21.200Z")]
    C.tail_lines("s-again", "c-again", turn)
    C.tail_lines("s-again", "c-again", turn)
    C.tail_lines("s-again", "c-again", [stamped("assistant", "Hello.", "2026-01-01T00:01:00.000Z")])
    assert list(_capture) == [("user", "Hi"), ("assistant", "Hello."), ("assistant", "Hello.")]


def test_usage_model_falls_back_to_chat_row(_capture, _usage_env, monkeypatch):
    # No turn_context seen (e.g. remote session attached mid-turn after a proxy
    # restart): the chat row's model column names the row.
    import storage.database as db
    monkeypatch.setattr(db, "get_chat", lambda cid: {
        "user_sub": "u", "title": "t", "codex_thread_id": "",
        "agent": "dev", "model": "gpt-5-codex", "source_type": "chat"})
    C.tail_lines("su4", "cu4", [_token_count("t1", 100, 80, 0, 20)])
    (row,) = _usage_env
    assert row["model"] == "gpt-5-codex"


def test_usage_each_call_at_its_own_model_and_a_repeat_once(_capture, _usage_env):
    # A /model pick inside one batch: each call is priced at the model its
    # line ran on. Codex sends a report again with a rate-limit update, at a
    # time of its own: still one call.
    C.tail_lines("su-model", "cu-model", [
        _turn_ctx("gpt-6.2-sol"),
        _token_count("t1", 14910, 14704, 10112, 206),
        _token_count("t1-again", 14910, 14704, 10112, 206),
        _turn_ctx("gpt-6.3-astra"),
        _token_count("t2", 30130, 15097, 14208, 123),
    ])
    rows = {r["model"]: r for r in _usage_env}
    assert set(rows) == {"gpt-6.2-sol", "gpt-6.3-astra"}
    assert rows["gpt-6.2-sol"]["output_tokens"] == 206
    assert rows["gpt-6.2-sol"]["cache_read"] == 10112
    assert rows["gpt-6.3-astra"]["output_tokens"] == 123


def test_usage_no_token_count_no_rows(tmp_path, _capture, _usage_env):
    path = _write(
        tmp_path,
        _meta("t-none"),
        _msg("user", "hi"),
        _msg("assistant", "hello"),
        _evt("task_complete", last_agent_message="hello"),
    )
    _handed["su5"] = 0
    stats = _tail("su5", "cu5", path)
    assert stats["usage_rows"] == 0 and _usage_env == []


# Codex reports one model call at a time, in the app-server's
# thread/tokenUsage/updated and in the rollout's token_count line: the same
# report, camelCase in one and snake_case in the other.
_CAMEL = {"input_tokens": "inputTokens", "cached_input_tokens": "cachedInputTokens",
          "cache_write_input_tokens": "cacheWriteInputTokens", "output_tokens": "outputTokens",
          "reasoning_output_tokens": "reasoningOutputTokens", "total_tokens": "totalTokens"}
_RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "characterization" / "codex-rollout.jsonl"
# A terminal reply on GPT-6.3 Astra, one row per call: (uncached input,
# output, cached input). Its rows summed to $0.3461.
_WALK_CALLS = [(16508, 116, 9472), (604, 98, 25984), (201, 60, 26624), (316, 73, 26752),
               (292, 55, 27008), (451, 107, 27264), (3375, 71, 27776), (1183, 92, 30848),
               (149, 111, 32000), (164, 68, 32128), (141, 143, 32256)]
_ASTRA = (8.0, 40.0, 10.0, 0.40)


def _reports(lines: list[str]) -> list[tuple[dict, dict]]:
    """(last, total) of each token_count line, in the rollout's own words."""
    out = []
    for raw in lines:
        obj = json.loads(raw)
        payload = obj.get("payload") or {}
        if obj.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload["info"]
            out.append((info["last_token_usage"], info["total_token_usage"]))
    return out


def _walk_lines() -> list[str]:
    """The reply's eleven calls as the rollout writes them."""
    lines = [_turn_ctx("gpt-6.3-astra")]
    total = 0
    for at, (uncached, out, cached) in enumerate(_WALK_CALLS):
        last = {"input_tokens": uncached + cached, "cached_input_tokens": cached,
                "cache_write_input_tokens": 0, "output_tokens": out,
                "reasoning_output_tokens": 0, "total_tokens": uncached + cached + out}
        total += last["total_tokens"]
        lines.append(_line({"timestamp": f"2026-01-01T00:00:{at:02d}.000Z", "type": "event_msg",
                            "payload": {"type": "token_count", "info": {
                                "last_token_usage": last,
                                "total_token_usage": {**last, "total_tokens": total},
                                "model_context_window": 475_000}}}))
    return lines


def _each_call_priced(model: str, rates: tuple, reports) -> float:
    """What the vendor bills: every call alone, at its own long-prompt line."""
    from configuration.models import price_usage
    cost = 0.0
    for last, _total in reports:
        cached = last.get("cached_input_tokens", 0)
        cost += price_usage(model, input_tokens=last["input_tokens"] - cached,
                            output_tokens=last["output_tokens"], cache_read_tokens=cached,
                            rates=rates)
    return cost


def _headless_cost(model: str, rates: tuple, reports) -> float:
    """The headless reader's price of one reply, its reports sent as the
    app-server sends them, between the reply's start and its end."""
    from core.events.common_events import METADATA
    from core.layers.codex import CodexEvent, CodexEventTranslator
    t = CodexEventTranslator(model=model)
    t.turn_rates = (model, rates)
    thread, turn = "thr-cost", "turn-cost"
    t.translate(CodexEvent(type="turn/started", data={"threadId": thread, "turn": {"id": turn}}))
    for last, total in reports:
        t.translate(CodexEvent(type="thread/tokenUsage/updated", data={
            "threadId": thread, "turnId": turn, "tokenUsage": {
                "last": {_CAMEL[k]: v for k, v in last.items() if k in _CAMEL},
                "total": {_CAMEL[k]: v for k, v in total.items() if k in _CAMEL},
                "modelContextWindow": 475_000}}))
    out = t.translate(CodexEvent(type="turn/completed", data={
        "threadId": thread, "turn": {"id": turn, "status": "completed"}}))
    (meta,) = [e for e in out if e.type == METADATA]
    return meta.data["cost_usd"]


def test_a_report_that_repeats_the_previous_total_is_no_new_request():
    """Codex sends a report again with a rate-limit update (on 0.177.4 the
    reply a compaction runs opens with one), and a compaction's last report
    keeps the total with no tokens. A full context window sets the running
    total to the window's size, below what it was: the calls after it still
    count, which a rule of "above the highest total" would drop."""
    from config import RequestTokens
    from core.layers.codex.usage import CodexReports
    reports = CodexReports()
    call = {"input_tokens": 1300, "cached": 500, "cache_write": 0, "output": 3}
    assert reports.take(total=3609, **call) == RequestTokens(
        input_tokens=800, output_tokens=3, cache_read_tokens=500)
    assert reports.take(total=3609, **call) is None
    assert reports.take(total=5012, **{**call, "input_tokens": 1400}) is not None
    assert reports.take(total=5012, input_tokens=0, cached=0, cache_write=0, output=0) is None

    full = CodexReports()
    assert full.take(total=509_752, input_tokens=29_000, cached=28_000, cache_write=0, output=200)
    assert full.take(total=475_000, input_tokens=0, cached=0, cache_write=0, output=0) == RequestTokens()
    assert full.take(total=504_535, input_tokens=29_335, cached=29_000, cache_write=0, output=200) == (
        RequestTokens(input_tokens=335, output_tokens=200, cache_read_tokens=29_000))

    # Cache writes are a part of the uncached rest; a report with no total
    # is a request.
    split = CodexReports()
    assert split.take(total=None, input_tokens=1000, cached=600, cache_write=900, output=5) == (
        RequestTokens(input_tokens=0, output_tokens=5, cache_write_tokens=400, cache_read_tokens=600))
    assert split.take(total=None, input_tokens=1000, cached=600, cache_write=0, output=5) is not None


def test_a_reply_of_several_requests_costs_the_same_headless_and_in_a_terminal(
        _capture, _usage_env, monkeypatch):
    """A reply of several model calls costs every call, each priced on its
    own, whether it ran headless or in a terminal: one recorded reply and one
    of eleven calls, read by both readers. The eleven calls each stay under
    GPT-6.3 Astra's 272K line while their prompts together pass it."""
    recorded = _RECORDED.read_text().splitlines()
    pin = (10.0, 50.0, 12.5, 1.0)  # _usage_env's rates
    want = _each_call_priced("gpt-6.1-sol", pin, _reports(recorded))
    assert len(_reports(recorded)) == 3
    C.tail_lines("s-cost-a", "c-cost-a", recorded)
    (row,) = _usage_env
    assert row["cost_usd"] == pytest.approx(want, abs=1e-6)
    assert _headless_cost("gpt-6.1-sol", pin, _reports(recorded)) == pytest.approx(want, abs=1e-6)

    monkeypatch.setattr("configuration.models.get_model_pricing", lambda m, p="": _ASTRA)
    walk = _walk_lines()
    want = _each_call_priced("gpt-6.3-astra", _ASTRA, _reports(walk))
    assert want == pytest.approx(0.3461, abs=5e-5)
    C.tail_lines("s-cost-b", "c-cost-b", walk)
    assert _usage_env[1]["cost_usd"] == pytest.approx(want, abs=1e-6)
    assert _headless_cost("gpt-6.3-astra", _ASTRA, _reports(walk)) == pytest.approx(want, abs=1e-6)


# ---------------------------------------------------------------------------
# Code-mode exec (Codex 0.144+) — commands arrive as JS scripts calling
# tools.exec_command({...}) under a custom tool named "exec". Shapes below
# are verbatim from a live 0.144.1 rollout.
# ---------------------------------------------------------------------------


_CODE_MODE_INPUT = ('const r = await tools.exec_command({"cmd":"echo smoke-5-6-ok",'
                    '"workdir":"/users/dev-admin","yield_time_ms":10000,'
                    '"max_output_tokens":1000});\ntext(r.output);\n')


def _custom_call(name: str, call_id: str, inp: str) -> str:
    return _line({"type": "response_item", "payload": {
        "type": "custom_tool_call", "name": name, "call_id": call_id,
        "input": inp}})


def _custom_out(call_id: str, output) -> str:
    return _line({"type": "response_item", "payload": {
        "type": "custom_tool_call_output", "call_id": call_id,
        "output": output}})


def test_code_mode_single_exec_renders_as_bash(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("t-cm"),
        _custom_call("exec", "call_cm1", _CODE_MODE_INPUT),
        _custom_out("call_cm1", [
            {"type": "input_text", "text": "Script completed\nWall time 0.3 seconds\nOutput:\n"},
            {"type": "input_text", "text": "smoke-5-6-ok\n"}]),
    )
    _tail("s-cm1", "c-cm1", path)
    (etype, evt), = _capture.events
    assert (etype, evt["name"]) == ("tool", "Bash")
    assert evt["summary"] == "echo smoke-5-6-ok"


def test_code_mode_multi_call_script_stays_generic_exec(tmp_path, _capture):
    # A script composing several tool calls is NOT one shell command — keep
    # the honest "exec" card with the script as input.
    script = ('const a = await tools.exec_command({"cmd":"ls"});\n'
              'const b = await tools.read_file({"path":"x"});\ntext(a.output);\n')
    path = _write(
        tmp_path,
        _meta("t-cm2"),
        _custom_call("exec", "call_cm2", script),
        _custom_out("call_cm2", "done"),
    )
    _tail("s-cm2", "c-cm2", path)
    (etype, evt), = _capture.events
    assert evt["name"] == "exec"


def test_code_mode_unparseable_script_stays_generic(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("t-cm3"),
        _custom_call("exec", "call_cm3", "await tools.exec_command(buildArgs());"),
        _custom_out("call_cm3", "done"),
    )
    _tail("s-cm3", "c-cm3", path)
    (etype, evt), = _capture.events
    assert evt["name"] == "exec"


def test_multi_agent_spawn_pair_renders_task_card(tmp_path, _capture):
    # Ultra / multi-agent v2: spawn_agent keeps its wire name (it's Codex's
    # own orchestration, not the platform delegate) with the task as summary.
    path = _write(
        tmp_path,
        _meta("t-ma1"),
        _fn_call("spawn_agent", "call_ma1",
                 {"task_name": "fix-flaky-tests",
                  "message": "Find and fix the flaky login test."}),
        _fn_out("call_ma1", '{"task_name":"root/fix-flaky-tests"}'),
    )
    _tail("s-ma1", "c-ma1", path)
    (etype, evt), = _capture.events
    assert (etype, evt["name"]) == ("tool", "spawn_agent")
    assert evt["summary"] == "fix-flaky-tests"


def test_multi_agent_send_message_summarizes_message(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("t-ma2"),
        _fn_call("send_message", "call_ma2",
                 {"recipient": "root/fix-flaky-tests", "message": "status?"}),
        _fn_out("call_ma2", "delivered"),
    )
    _tail("s-ma2", "c-ma2", path)
    (etype, evt), = _capture.events
    assert evt["name"] == "send_message"
    assert evt["summary"] == "status?"


def test_send_persisted_prompt_is_skipped_once_codex(tmp_path, _capture):
    # Codex twin of the Claude tailer's consume — the warmup's send-time row
    # must not be re-inserted when the rollout journals the same prompt.
    from core.session import transcript_tool_events as TE
    prompt = "[Current time: Friday, July 10, 2026 22:30 (10:30 PM) UTC]\n\nsmoke it"
    TE.note_sent_prompt("c-note-cx", prompt)
    path = _write(
        tmp_path,
        _meta("t-note"),
        _msg("user", prompt),
        _msg("assistant", "on it"),
        _evt("task_complete", last_agent_message="on it"),
    )
    stats = _tail("s-note-cx", "c-note-cx", path)
    assert _capture == [("assistant", "on it")]
    assert stats["persisted"] == 1
    # One-shot: a later identical prompt persists normally.
    p2 = tmp_path / "r2.jsonl"
    p2.write_text(_meta("t-note2") + _msg("user", prompt))
    _tail("s-note-cx2", "c-note-cx", str(p2))
    assert ("user", prompt) in _capture


def test_single_lined_argv_echo_is_consumed(tmp_path, _capture):
    # A fresh remote Codex TUI gets its cold prompt SINGLE-LINED on the argv
    # (satellite codex_pty_session: the multi-line composer pre-fill repaints
    # erratically), so the rollout journals the stamp and the text joined by
    # ONE space while the note holds the "\n\n" shape. Whitespace shape must
    # not defeat the consume (the chat would hold the prompt twice).
    from core.session import transcript_tool_events as TE
    noted = "[Current time: Thursday, September 10, 2026 07:24 (7:24 AM) UTC]\n\nReply with PONG."
    journaled = "[Current time: Thursday, September 10, 2026 07:24 (7:24 AM) UTC] Reply with PONG."
    TE.note_sent_prompt("c-note-sl", noted)
    path = _write(
        tmp_path,
        _meta("t-note-sl"),
        _msg("user", journaled),
        _msg("assistant", "PONG"),
        _evt("task_complete", last_agent_message="PONG"),
    )
    stats = _tail("s-note-sl", "c-note-sl", path)
    assert _capture == [("assistant", "PONG")]
    assert stats["persisted"] == 1
    assert stats["last_signal"] == "end_turn"


def test_different_words_still_persist_despite_note(tmp_path, _capture):
    # The loosened compare is whitespace-only: another prompt is never eaten.
    from core.session import transcript_tool_events as TE
    TE.note_sent_prompt("c-note-dw", "[Current time: X]\n\nReply with PONG.")
    path = _write(tmp_path, _meta("t-note-dw"), _msg("user", "[Current time: X] Reply with PING."))
    assert _tail("s-note-dw", "c-note-dw", path)["persisted"] == 1
    assert ("user", "[Current time: X] Reply with PING.") in _capture


# ─────────────────────────── compaction (compacted) ─────────────────────────


def test_compacted_item_flags_and_persists_separator(tmp_path, _capture):
    path = _write(
        tmp_path,
        _meta("t-cmp"),
        _line({"type": "compacted", "payload": {"message": "compacted"}}),
    )
    stats = _tail("s-cmp-cx", "c-cmp-cx", path)
    assert stats["compacted"] is True
    assert stats["persisted"] == 1
    assert _capture.events[0][1]["subtype"] == "context_compressed"
    assert stats["last_signal"] is None


def test_no_compaction_flag_on_plain_batches_codex(tmp_path, _capture):
    path = _write(tmp_path, _meta("t-nc"), _msg("user", "hello"))
    assert _tail("s-nc-cx", "c-nc-cx", path)["compacted"] is False


def test_manual_compact_closes_turn_via_task_complete(tmp_path, _capture):
    # Probed on codex 0.144.1 (2026-07-12): a manual /compact journals
    # task_started → compacted → context_compacted → task_complete. The
    # task_complete folds to end_turn, so a stale-open turn closes through
    # the normal signal path — codex needs no manual-trigger twin of the
    # Claude compact_boundary close.
    path = _write(
        tmp_path,
        _meta("t-mcp"),
        _line({"type": "event_msg", "payload": {"type": "task_started"}}),
        _line({"type": "compacted", "payload": {"message": "compacted"}}),
        _line({"type": "event_msg", "payload": {"type": "context_compacted"}}),
        _line({"type": "event_msg", "payload": {"type": "task_complete"}}),
    )
    stats = _tail("s-mcp-cx", "c-mcp-cx", path)
    assert stats["compacted"] is True
    assert stats["last_signal"] == "end_turn"


# ---------------------------------------------------------------------------
# CLI-reported error events → subscription throttle hook
# ---------------------------------------------------------------------------


def test_a_limit_ends_the_turn_through_its_task_complete(tmp_path, _capture, monkeypatch):
    """Codex 0.166 writes no ``error`` line to the rollout: the turn's failure rides its ``task_complete``
    (``error.codex_error_info`` in snake case). The batch ends the turn with the typed limit, and no
    completion; the reset is the pool's to read (none rides the event)."""
    nudged = []
    monkeypatch.setattr("services.engines.subscription_pool.nudge_from_cli_error",
                        lambda sid, text: nudged.append(text))
    path = _write(
        tmp_path, _meta("t-lim"), _msg("user", "go on"),
        _evt("task_complete", last_agent_message=None,
             error={"message": "You've hit your usage limit. Try again at 3:05 PM.",
                    "codex_error_info": "usage_limit_exceeded"}),
    )
    r = _tail("s-lim-cx", "c-lim-cx", path)
    assert r["ending"] == {"reason": "limit", "resets_at": "", "window": "",
                           "detail": "You've hit your usage limit. Try again at 3:05 PM."}
    assert r["last_signal"] == "end_turn" and r["turn_complete"] is False and nudged == []


def test_a_failed_turn_that_is_no_limit_ends_with_an_error_and_a_clean_one_with_none(tmp_path, _capture):
    path = _write(
        tmp_path, _meta("t-err"), _msg("user", "go on"),
        _evt("task_complete", last_agent_message=None,
             error={"message": "stream disconnected", "codex_error_info": {"response_stream_disconnected": {}}}),
    )
    assert _tail("s-err-cx", "c-err-cx", path)["ending"]["reason"] == "error"
    path = _write(tmp_path, _meta("t-ok"), _msg("user", "go on"),
                  _evt("task_complete", last_agent_message="done"))
    r = _tail("s-ok-cx", "c-ok-cx", path)
    assert "ending" not in r and r["turn_complete"] is True


def test_a_clean_turn_after_a_limit_in_the_same_batch_folds_clean(tmp_path, _capture):
    """One batch holds a limit's ``task_complete`` and then a new turn's clean one: the last turn's end
    decides, so the batch carries no ending and the turn completes."""
    path = _write(
        tmp_path, _meta("t-two"), _msg("user", "go on"),
        _evt("task_complete", last_agent_message=None,
             error={"message": "You've hit your usage limit.", "codex_error_info": "usage_limit_exceeded"}),
        _msg("user", "try again"), _evt("task_complete", last_agent_message="done"),
    )
    r = _tail("s-two-cx", "c-two-cx", path)
    assert "ending" not in r and r["turn_complete"] is True


def test_an_error_event_only_nudges_and_prose_never_ends_a_turn(tmp_path, _capture, monkeypatch):
    nudged = []
    monkeypatch.setattr("services.engines.subscription_pool.nudge_from_cli_error",
                        lambda sid, text: nudged.append(text))
    path = _write(tmp_path, _meta("t-e"), _evt("stream_error", message="Reconnecting... 1/5 (429)"),
                  _msg("assistant", "your usage limit handling code has a bug"))
    r = _tail("s-e-cx", "c-e-cx", path)
    assert "ending" not in r and nudged == ["Reconnecting... 1/5 (429)"]


def test_token_count_rate_limits_recorded_with_the_line_timestamp(tmp_path, _capture):
    """The account's window state rides next to the token counts; the line's
    own timestamp dates the observation and a re-tail never records twice."""
    from unittest.mock import patch
    snapshot = {"limit_name": "codex", "plan_type": "plus",
                "primary": {"used_percent": 3, "window_minutes": 300, "resets_at": 1789114918},
                "secondary": {"used_percent": 50, "window_minutes": 10080, "resets_at": 1789447223}}
    token_count = _line({"timestamp": "2026-09-11T05:00:00.123Z", "type": "event_msg",
                         "payload": {"type": "token_count",
                                     "info": {"last_token_usage": {"input_tokens": 10, "output_tokens": 2},
                                              "total_token_usage": {"total_tokens": 12}},
                                     "rate_limits": snapshot}})
    path = _write(tmp_path, _meta("019ec-tid"), _msg("user", "hi"), token_count)
    with patch("core.layers.codex.usage.record_snapshot") as rec:
        _tail("s1", "c1", path)
        rec.assert_called_once_with("s1", snapshot, "2026-09-11T05:00:00.123Z")
        rec.reset_mock()
        _handed.clear()          # the machine sends every line again: the claim dedups it
        _tail("s1", "c1", path)
        rec.assert_not_called()


# ───────────── the first-tail backstop against raw and stamped rows ─────────────

def test_a_batch_rebuilds_the_search_row_once(tmp_path, _capture):
    """The message rows skip the per-row search rebuild; one rebuild
    closes the batch, and a batch with nothing new rebuilds nothing."""
    path = _write(
        tmp_path,
        _meta("019ec-tid"),
        _msg("user", "one"),
        _msg("assistant", "two"),
        _msg("assistant", "three"),
    )
    _tail("s9", "c9", path)
    assert _capture.sync == [False, False, False]
    assert _capture.rebuilds == ["c9"]
    _tail("s9", "c9", path)
    assert _capture.rebuilds == ["c9"]


# ───────────────── the platform's prompts typed into the terminal ────────────
# Their row is the card the typing site wrote, the note made when the bytes
# went in; the journaled copy (single-lined on a satellite) is skipped, a
# person's own line never.


def test_a_platform_prompt_typed_and_noted_leaves_no_plain_row(tmp_path, _capture):
    from core.session import transcript_tool_events as TE
    TE._sent_prompts.clear()
    typed = "[Current time: Friday, July 10, 2026 22:30 (10:30 PM) UTC]\n\nCheck the upload log."
    TE.note_sent_prompt("c-plat-cx", typed, owner="sid-plat")
    path = _write(
        tmp_path,
        _meta("t-plat"),
        _msg("user", typed.replace("\n\n", " ")),
        _msg("assistant", "clean"),
        _evt("task_complete", last_agent_message="clean"),
    )
    stats = _tail("s-plat-cx", "c-plat-cx", path)
    assert _capture == [("assistant", "clean")]
    assert stats["persisted"] == 1 and stats["last_signal"] == "end_turn"


def test_a_persons_identical_line_after_a_dropped_note_keeps_its_row(tmp_path, _capture):
    from core.session import transcript_tool_events as TE
    TE._sent_prompts.clear()
    TE.note_sent_prompt("c-drop-cx", "go on", owner="sid-d")
    assert TE.drop_sent_prompt("c-drop-cx", "go on", owner="sid-d") is True
    path = _write(tmp_path, _meta("t-drop"), _msg("user", "go on"))
    assert _tail("s-drop-cx", "c-drop-cx", path)["persisted"] == 1
    assert _capture == [("user", "go on")]


def test_two_queued_platform_prompts_give_two_cards_and_no_plain_row(tmp_path, _capture):
    from core.session import transcript_tool_events as TE
    TE._sent_prompts.clear()
    TE.note_sent_prompt("c-two-cx", "first wake", owner="sid-t")
    TE.note_sent_prompt("c-two-cx", "second wake", owner="sid-t")
    path = _write(
        tmp_path,
        _meta("t-two"),
        _msg("user", "first wake"),
        _msg("assistant", "one"),
        _evt("task_complete", last_agent_message="one"),
        _msg("user", "second wake"),
        _msg("assistant", "two"),
        _evt("task_complete", last_agent_message="two"),
    )
    assert _tail("s-two-cx", "c-two-cx", path)["persisted"] == 2
    assert _capture == [("assistant", "one"), ("assistant", "two")]


def test_a_rename_between_the_read_and_the_write_is_kept(monkeypatch):
    # The row read untitled, but a rename landed before the write: the
    # conditional write refuses, so nothing is announced.
    import storage.database as db
    from services.notifications import notification_manager
    sent = []
    monkeypatch.setattr(db, "get_chat", lambda cid: {"user_sub": "u", "title": ""})
    monkeypatch.setattr(db, "set_chat_title_if_unset", lambda cid, title: False)
    monkeypatch.setattr(notification_manager, "broadcast_chat_title", lambda *a, **k: sent.append(a))
    assert C._maybe_backfill_title("s-race", "c-race", "Fix the flaky login test") is False
    assert sent == []


def test_a_photo_alone_leaves_a_terminal_chat_for_its_next_message(tmp_path, _capture, monkeypatch):
    # A photo alone typed into a live Codex terminal, as the rollout keeps it
    # (the stamp, then the platform's attachments block): no backfill write,
    # no frame; the next real message titles the chat.
    import storage.database as db
    from services.notifications import notification_manager
    titles: list = []
    sent: list = []
    monkeypatch.setattr(db, "get_chat", lambda cid: {"user_sub": "u", "title": titles[-1] if titles else "",
                                                     "codex_thread_id": ""})
    monkeypatch.setattr(db, "set_chat_title_if_unset",
                        lambda cid, title: False if titles else (titles.append(title) or True))
    monkeypatch.setattr(notification_manager, "broadcast_chat_title", lambda *a, **k: sent.append(a[2]))
    photo = ("[Current time: Monday, October 26, 2026 20:30 (8:30 PM) UTC (UTC+00:00)] The user has attached 1 image(s). Read and analyze them using the Read tool:\n"
             "- /users/u/workspace/uploads/photos/a.jpg\n")
    p = tmp_path / "r-photo.jsonl"
    p.write_text(_meta("tid-photo") + _msg("user", photo))
    assert _tail("s-cphoto", "c-cphoto", str(p))["title_set"] is False
    assert titles == [] and sent == []
    with open(p, "a") as fh:
        fh.write(_msg("user", "what colours are these?"))
    assert _tail("s-cphoto", "c-cphoto", str(p))["title_set"] is True
    assert titles == sent == ["what colours are these?"]


# ─── Progress notes: a commentary message is the preamble before a step ───

_NOTE = json.dumps({"note": True})


def _phased(text: str, phase) -> str:
    payload = {"type": "message", "role": "assistant",
               "content": [{"type": "output_text", "text": text}]}
    if phase is not None:
        payload["phase"] = phase
    return _line({"type": "response_item", "payload": payload})


@pytest.mark.parametrize(("phase", "data"), [
    ("commentary", _NOTE), ("final_answer", ""), ("partial_answer", ""), (None, ""), ("later", ""),
])
def test_only_a_commentary_message_is_a_note(_capture, phase, data):
    C.tail_lines("s-ph", "c-ph", [_meta("tph"), _phased("Words.", phase)])
    assert _capture == [("assistant", "Words.")]
    assert _capture.data == [data]


def test_a_commentary_turn_keeps_its_signal_and_last_message(_capture):
    stats = C.tail_lines("s-ct", "c-ct", [
        _meta("tct"),
        _msg("user", "three steps"),
        _phased("I'll list the files.\n", "commentary"),
        _fn_call("exec_command", "call_l", {"cmd": "ls"}),
        _line({"type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "call_l", "output": "a"}}),
        _phased("One file.", "final_answer"),
        _evt("task_complete", last_agent_message="One file."),
    ])
    assert _capture.order == [("user", "three steps"), ("assistant", "I'll list the files.\n"),
                              ("event", "tool"), ("assistant", "One file.")]
    assert _capture.data == ["", _NOTE, ""]
    assert stats["turn_complete"] is True and stats["last_message"] == "One file."
    assert stats["last_signal"] == "end_turn"


def _main_turn(model: str, mode: str = "default", turn: str = "t", root: str | None = None) -> str:
    return _line({"type": "turn_context", "payload": {
        "turn_id": turn, "root_turn_id": turn if root is None else root, "model": model, "cwd": "/x",
        "collaboration_mode": {"mode": mode, "settings": {"model": model}}}})


def test_a_main_turn_on_another_model_in_the_same_mode_is_a_pick(_capture):
    C.forget("cx1")
    # The session's first turn is the model it started on.
    assert "model_chosen" not in C.tail_lines("cx1", "ccx1", [_main_turn("gpt-6.1-sol", turn="a")])
    assert "model_chosen" not in C.tail_lines("cx1", "ccx1", [_main_turn("gpt-6.1-sol", turn="b")])
    got = C.tail_lines("cx1", "ccx1", [_main_turn("gpt-6-astra", turn="c")])
    assert got["model_chosen"] == "gpt-6-astra"


def test_a_mode_toggle_and_a_sub_turn_are_no_pick(_capture):
    C.forget("cx2")
    C.tail_lines("cx2", "ccx2", [_main_turn("gpt-6.1-sol", turn="a")])
    # Plan mode carries its own model.
    assert "model_chosen" not in C.tail_lines("cx2", "ccx2", [_main_turn("gpt-6-astra", mode="plan", turn="b")])
    # A turn inside another turn (a review, a sub-turn) is not the person's.
    assert "model_chosen" not in C.tail_lines("cx2", "ccx2", [
        _main_turn("gpt-6-luna", mode="plan", turn="c", root="b")])
    assert C.tail_lines("cx2", "ccx2", [_main_turn("gpt-6.1-terra", mode="plan", turn="d")])[
        "model_chosen"] == "gpt-6.1-terra"


def test_forget_drops_the_last_turn(_capture):
    C.forget("cx3")
    C.tail_lines("cx3", "ccx3", [_main_turn("gpt-6.1-sol", turn="a")])
    C.forget("cx3")
    assert "model_chosen" not in C.tail_lines("cx3", "ccx3", [_main_turn("gpt-6.1-sol", turn="d")])
