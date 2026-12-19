"""A machine's replay of a cut turn and the rows the turn saved before the cut.

The rows a checkpoint saved stay, whether the machine kept the whole turn or
only its end: a saved row holds its tool's result, which reached the platform
through a hook the replay does not repeat. The replay writes only what they
do not hold (``core/events/replay_overlap.py``).
"""

from __future__ import annotations

import json

import pytest

from core.events.common_events import DONE, TEXT, TOOL_RESULT, TOOL_USE, CommonEvent
from core.remote.remote_resume import REPLAY_BEGIN
from services.scheduler import cut_turns, run_recovery
from storage import database as task_store
from tests.remote import test_run_recovery as recovery_tests
from tests.remote.test_run_recovery import (  # noqa: F401  (``_clean_parked`` and ``placed`` are fixtures)
    _assistant,
    _clean_parked,
    _mk_remote_run,
    _ScriptedLayer,
    _until,
    placed,
)


def _tools(chat_id: str) -> list[tuple[str, bool]]:
    out = []
    for r in task_store.get_chat_messages(chat_id):
        if r.get("event_type") == "tool":
            block = json.loads(r["event_data"])
            out.append((block.get("tool_id"), "tool_result" in block))
    return out


@pytest.mark.asyncio
async def test_a_whole_replay_keeps_the_rows_saved_before_the_cut(temp_db, monkeypatch, placed):  # noqa: F811
    """The machine kept the whole turn: its start is written again by the
    replay, and the saved copies stand in for it, the held tool with its
    result."""
    run_id, chat_id, sid = _mk_remote_run(temp_db)
    placed(sid)
    held = json.dumps({"type": "tool", "name": "Bash", "tool_id": "t-held", "active": False,
                       "tool_result": "the output a hook brought before the cut"})
    recovery_tests.TestCutTurns._saved_early(chat_id, "tok-cut", sid, [
        ("assistant", "the turn's start", "", ""),
        ("event", "", "tool", held),
        ("assistant", "\n\nReading the diff.", "", ""),
    ])
    cut_turns.record_at_boot(clean_stop=False, catches_up=True)
    run_recovery.defer_orphaned_runs()
    layer = _ScriptedLayer([
        CommonEvent(type=REPLAY_BEGIN, data={"truncated": False}),
        CommonEvent(type=TEXT, data={"content": "the turn's start"}),
        CommonEvent(type=TOOL_USE, data={"name": "Bash", "tool_id": "t-held"}),
        CommonEvent(type=TOOL_RESULT, data={"name": "", "tool_id": "t-held", "result_preview": "ok"}),
        CommonEvent(type=TEXT, data={"content": "Reading the diff."}),
        CommonEvent(type=TOOL_USE, data={"name": "Bash", "tool_id": "t-new"}),
        CommonEvent(type=TOOL_RESULT, data={"name": "", "tool_id": "t-new", "result_preview": "ok"}),
        CommonEvent(type=TEXT, data={"content": "The tests pass."}),
        CommonEvent(type=DONE, data={})])
    import core.session.session_manager as sm
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    await run_recovery.on_sessions_alive("machine-1", [{
        "session_id": sid, "turn_active": True, "command_id": "c1"}])
    await _until(lambda: task_store.get_run(run_id)["status"] != "running")
    assert _assistant(chat_id) == ["the turn's start", "\n\nReading the diff.", "The tests pass."]
    assert _tools(chat_id) == [("t-held", True), ("t-new", False)]


@pytest.mark.asyncio
async def test_a_runs_finished_engine_turn_is_replayed_without_a_row_twice(temp_db, monkeypatch, placed):  # noqa: F811
    """A run's record stays at the boot after its engine turn ended, since the
    run itself was cut: the record still names the rows of that engine turn,
    so the replay of the whole turn writes none of them again."""
    from storage.chat import open_turns
    from storage.pg import get_conn
    run_id, chat_id, sid = _mk_remote_run(temp_db)
    placed(sid)
    open_turns.open_turn(chat_id, "tok-cut", sid, kind="task", run_id=run_id)
    before = task_store.get_last_chat_message_id(chat_id) or 0
    held = json.dumps({"type": "tool", "name": "Bash", "tool_id": "t-1", "active": False,
                       "tool_result": "ok"})
    last = task_store.add_chat_messages_batch(chat_id, [
        ("assistant", "Checking the build.", "", ""),
        ("event", "", "tool", held),
        ("assistant", "\n\nThe build passes.", "", "")])
    with get_conn() as conn:
        open_turns.note_engine_done_in(conn, chat_id, "tok-cut", before, last)
        conn.commit()
    cut_turns.record_at_boot(clean_stop=False, catches_up=True)
    run_recovery.defer_orphaned_runs()
    layer = _ScriptedLayer([
        CommonEvent(type=REPLAY_BEGIN, data={"truncated": False}),
        CommonEvent(type=TEXT, data={"content": "Checking the build."}),
        CommonEvent(type=TOOL_USE, data={"name": "Bash", "tool_id": "t-1"}),
        CommonEvent(type=TOOL_RESULT, data={"name": "", "tool_id": "t-1", "result_preview": "ok"}),
        CommonEvent(type=TEXT, data={"content": "The build passes."}),
        CommonEvent(type=DONE, data={})])
    import core.session.session_manager as sm
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    ended: list[tuple[str, str]] = []
    real_end = open_turns.engine_turn_done
    monkeypatch.setattr(open_turns, "engine_turn_done",
                        lambda cid, token: (ended.append((cid, token)), real_end(cid, token))[1])
    await run_recovery.on_sessions_alive("machine-1", [{
        "session_id": sid, "turn_active": True, "command_id": "c1"}])
    await _until(lambda: task_store.get_run(run_id)["status"] != "running")
    assert _assistant(chat_id) == ["Checking the build.", "\n\nThe build passes."]
    assert _tools(chat_id) == [("t-1", True)]
    # The replay held every row: its record's engine turn still ends.
    assert len(ended) == 1 and ended[0][0] == chat_id and ended[0][1] not in ("", "tok-cut")


@pytest.mark.asyncio
async def test_a_steer_saved_before_a_cut_is_written_once(temp_db, monkeypatch, placed):  # noqa: F811
    """A message steered into the turn before the cut: its save kept the
    blocks before it, and its own row sits outside every range. The whole
    replay, which never makes a person's row, finds the blocks held: the
    chat holds the steer once, in its place."""
    run_id, chat_id, sid = _mk_remote_run(temp_db)
    placed(sid)
    recovery_tests.TestCutTurns._saved_early(chat_id, "tok-cut", sid, [
        ("assistant", "Looking at the build first.", "", "")])
    task_store.accept_chat_inputs(chat_id, [{"queue_id": "q-steer", "text": "check the logs too",
                                             "event_data": "", "author_sub": "user-1"}])
    cut_turns.record_at_boot(clean_stop=False, catches_up=True)
    run_recovery.defer_orphaned_runs()
    layer = _ScriptedLayer([
        CommonEvent(type=REPLAY_BEGIN, data={"truncated": False}),
        CommonEvent(type=TEXT, data={"content": "Looking at the build first."}),
        CommonEvent(type=TOOL_USE, data={"name": "Bash", "tool_id": "t-logs"}),
        CommonEvent(type=TOOL_RESULT, data={"name": "", "tool_id": "t-logs", "result_preview": "ok"}),
        CommonEvent(type=TEXT, data={"content": "The logs are clean."}),
        CommonEvent(type=DONE, data={})])
    import core.session.session_manager as sm
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    await run_recovery.on_sessions_alive("machine-1", [{
        "session_id": sid, "turn_active": True, "command_id": "c1"}])
    await _until(lambda: task_store.get_run(run_id)["status"] != "running")
    assert [(r["role"], r["content"] or r.get("event_type")) for r in task_store.get_chat_messages(chat_id)
            if r.get("event_type") != "system"] == [
        ("assistant", "Looking at the build first."), ("user", "check the logs too"),
        ("event", "tool"), ("assistant", "The logs are clean.")]
