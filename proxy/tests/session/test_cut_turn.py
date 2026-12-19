"""Which turn was cut (``core/session/cut_turn.py``), read by the context the
next message carries and by Direct LLM's rebuilt conversation, in six row
shapes, each with the rows as their real writers write them: the pump's
serialiser, the dashboard socket's handler, the delivery ladder."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.events import turn_ending
from core.session import cut_turn
from storage import database as task_store
from ws import wire_events as wire
from ws.dashboard_cancelled import cancelled_context

USER = "user-admin"


# -- the rows' real writers ---------------------------------------------------

def _person(cid: str, text: str) -> None:
    task_store.add_chat_message(cid, "user", text)


def _pump_rows(cid: str, *blocks: dict) -> None:
    """A turn's blocks as the pump saves them (``_save_turn_blocks``)."""
    from core.events.stream_pump import _serialize_turn_rows
    rows = _serialize_turn_rows(list(blocks))
    task_store.add_chat_messages_batch(cid, [
        ("assistant", content, "", data) if role == "assistant" else ("event", "", kind, data)
        for role, content, kind, data in rows])


def _text(content: str, **extra) -> dict:
    return {"type": wire.LIVE_TEXT, "content": content, **extra}


def _tool(name: str, summary: str, *, done: bool = True) -> dict:
    block = {"type": wire.PERSISTED_TOOL, "name": name, "tool_id": f"{name}-{summary}", "summary": summary,
             "active": not done}
    return {**block, "tool_result": "ok", "result_summary": "ok"} if done else block


METADATA = {"type": wire.METADATA, "cost_usd": 0.01, "cost_billed": False}


def _ended(reason: str = turn_ending.LOST) -> dict:
    from core.events.stream_pump import turn_ended_block
    return turn_ended_block(turn_ending.TurnEnding(reason=reason, detail="the machine went away"))


RESULT = {"task_id": "dyn-1", "task_name": "Check the notes", "delegate_agent": "worker",
          "output_text": "the notes are fine", "status": "completed"}


def _result_row() -> dict:
    """What every writer of the worker's result stores."""
    from ws.dashboard_server_events import result_event_from_notify
    return result_event_from_notify(RESULT)


def _socket_result(cid: str) -> None:
    """A result the dashboard socket's rung took and whose turn did not
    start: the row its send's transaction wrote, then the socket's handler
    (``NOTIFY_TASK_RESULT_PROMPT``), which keeps the prompt as a wake."""
    from ws.dashboard_server_events import ServerNotificationController
    _result(cid)

    class _Conn(ServerNotificationController):
        chat_id = cid
        session_id = f"sess-{cid}"
        user_sub = USER
        layer = object()

        async def _send(self, data):
            pass

        async def _run_server_turn(self, *_a, **_kw):
            return None

        async def _item_chat(self, notification):
            return cid, f"sess-{cid}"

    asyncio.run(_Conn()._handle_server_notification({
        "type": wire.NOTIFY_TASK_RESULT_PROMPT, "chat_id": cid, "session_id": f"sess-{cid}",
        "result_prompt": "the worker reported", "wake_person": USER, **RESULT}))


def _ladder_steer(cid: str, monkeypatch) -> None:
    """The delivery ladder's rung 3a: the row is written, then the prompt
    goes into the turn that runs on the chat."""
    from core.events import stream_pump
    from core.session import session_delivery, sibling_awareness

    class _Layer:
        async def steer(self, _sid, _text):
            return True

    async def _layer(_chat):
        return _Layer()

    monkeypatch.setattr(session_delivery, "chat_layer", _layer)
    stream_pump._active_pumps[cid] = SimpleNamespace(session_id="sid-x", is_done=False, source_type="chat")
    data = json.dumps(_result_row())
    try:
        outcome = asyncio.run(session_delivery.deliver_prompt(
            cid, "the result", source="delegate_result", session_id="sid-x", agent="pa", role="manager",
            persist_event=lambda c: task_store.add_chat_message(
                c, "event", "", event_type=wire.DELEGATE_RESULT, event_data=data)))
        assert outcome.path == "steer"
    finally:
        stream_pump._active_pumps.pop(cid, None)
        sibling_awareness._snapshot = {"ts": 0.0, "lanes": {}, "tasks": []}


def _result(cid: str) -> None:
    """The row alone, as the ladder writes it before a turn it starts."""
    task_store.add_chat_message(cid, "event", "", event_type=wire.DELEGATE_RESULT,
                                event_data=json.dumps(_result_row()))


# -- the six shapes -----------------------------------------------------------

OLD_Q, OLD_A = "the old question", "the old answer"
ASKED, PARTIAL = "migrate the database", "Migrating now"
ARRIVED = "A worker's result arrived: Check the notes, from worker."
STARTED = "A worker's result had started that turn: Check the notes, from worker."


def _finished_exchange(cid: str) -> None:
    """The exchange before the cut turn: the person's question, answered."""
    _person(cid, OLD_Q)
    _pump_rows(cid, _text(OLD_A), METADATA)


def _person_turn(cid: str, *, ended: dict | None = None) -> None:
    _person(cid, ASKED)
    _pump_rows(cid, _tool("Bash", "Run the migration"), _text(PARTIAL), *([ended] if ended else []))


def _shape_1(cid, _mp):
    _person_turn(cid)


def _shape_2(cid, _mp):
    _person_turn(cid)
    _socket_result(cid)
    _pump_rows(cid, _text("The worker says the notes are fine"), METADATA)


def _shape_3(cid, _mp):
    _result(cid)
    _pump_rows(cid, _tool("Read", "notes.md"), _text("Reading the result"))


def _shape_4(cid, _mp):
    _person_turn(cid, ended=_ended())
    _socket_result(cid)


def _shape_5(cid, mp):
    """Steered in while the turn ran; its step after it was saved later."""
    _person(cid, ASKED)
    _pump_rows(cid, _tool("Bash", "Run the migration"))
    _ladder_steer(cid, mp)
    _pump_rows(cid, _tool("Read", "migration.log"), _text(PARTIAL))


def _shape_5_unsaved(cid, mp):
    """The same, its first step still unsaved when the row was written."""
    _person(cid, ASKED)
    _ladder_steer(cid, mp)
    _pump_rows(cid, _tool("Bash", "Run the migration"), _tool("Read", "migration.log"), _text(PARTIAL))


# shape, the context's lines, what it never holds, the exchanges Direct LLM
# keeps of the rest
SHAPES = {
    "a person's turn cut": (
        _shape_1, [f"User said: {ASKED}", PARTIAL, "- Bash: Run the migration (finished)"],
        [OLD_Q, OLD_A, "arrived", "had started"], [OLD_Q, OLD_A]),
    "a worker's result opened a turn that finished after the cut": (
        _shape_2, [f"User said: {ASKED}", PARTIAL, "- Bash: Run the migration (finished)"],
        [OLD_Q, OLD_A, "arrived", "had started", "The worker says"],
        [OLD_Q, OLD_A, "The worker says the notes are fine"]),
    "a worker's result opened the cut turn": (
        _shape_3, [STARTED, "Reading the result", "- Read: notes.md (finished)"],
        [OLD_Q, OLD_A, "User said", "arrived"], [OLD_Q, OLD_A]),
    "a person's turn lost, a result arrived and started no turn": (
        _shape_4, [f"User said: {ASKED}", PARTIAL, "- Bash: Run the migration (finished)", f"- {ARRIVED}",
                   "[Your previous turn ended early (lost)"],
        [OLD_Q, OLD_A, "had started"], [OLD_Q, OLD_A]),
    "a result steered into the turn, then the turn cut": (
        _shape_5, [f"User said: {ASKED}", PARTIAL, "- Bash: Run the migration (finished)",
                   f"- {ARRIVED}", "- Read: migration.log (finished)"],
        [OLD_Q, OLD_A, "had started"], [OLD_Q, OLD_A]),
    "a result steered in before the first step was saved": (
        _shape_5_unsaved, [f"User said: {ASKED}", PARTIAL, "- Bash: Run the migration (finished)",
                           f"- {ARRIVED}", "- Read: migration.log (finished)"],
        [OLD_Q, OLD_A, "had started"], [OLD_Q, OLD_A]),
}


@pytest.mark.parametrize("shape", SHAPES)
def test_the_context_names_what_started_the_cut_turn(temp_db, monkeypatch, shape):
    write, said, never, _kept = SHAPES[shape]
    cid = "cut-" + str(list(SHAPES).index(shape))
    temp_db.create_chat(cid, USER, "agent-x")
    _finished_exchange(cid)
    write(cid, monkeypatch)
    _person(cid, wire.RESUME_TEXT)
    context = cancelled_context(cid)
    for line in said:
        assert line in context, line
    for line in never:
        assert line not in context, line
    assert context.endswith("[End of cancelled context. The user's new message follows below.]")


@pytest.mark.parametrize("shape", SHAPES)
def test_direct_llm_drops_exactly_what_the_context_tells(temp_db, monkeypatch, shape):
    """What the rebuilt conversation drops is told again by the context, and
    what it keeps is told by nobody else."""
    from core.layers.direct import layer
    write, _said, _never, kept = SHAPES[shape]
    cid = "cutd-" + str(list(SHAPES).index(shape))
    temp_db.create_chat(cid, USER, "agent-x")
    task_store.update_chat(cid, last_turn_aborted=True)
    _finished_exchange(cid)
    write(cid, monkeypatch)
    monkeypatch.setattr("core.layers.direct.layer.app_config.get_model_context_window", lambda _m: 100_000)
    session = SimpleNamespace(model="m", messages=[], tools=[], catalog=None)
    layer._rebuild_history_from_db(session, "s", chat_id=cid)
    texts = [m["content"] for m in session.messages]
    assert texts == kept
    # The agreement itself: what is dropped is told again, what stays is not.
    _person(cid, wire.RESUME_TEXT)
    context = cancelled_context(cid)
    for dropped in (t for t in _all_texts(cid) if t not in texts and t != wire.RESUME_TEXT):
        assert dropped in context, dropped
    for stays in texts:
        assert stays not in context, stays


def _all_texts(cid: str) -> list[str]:
    return [m["content"] for m in task_store.get_chat_messages(cid) if m["role"] in ("user", "assistant")]


# -- where the rule bites beyond the six --------------------------------------

def _context(cid: str) -> str:
    _person(cid, wire.RESUME_TEXT)
    return cancelled_context(cid)


def test_the_arrival_stands_between_the_steps_it_came_between(temp_db, monkeypatch):
    temp_db.create_chat("cut-order", USER, "agent-x")
    _finished_exchange("cut-order")
    _shape_5("cut-order", monkeypatch)
    context = _context("cut-order")
    assert context.index("Run the migration") < context.index(ARRIVED) < context.index("migration.log")
    assert "Steps you had already taken, with what arrived meanwhile (do not repeat a step that finished):" in context


def test_a_verdict_and_a_note_between_the_turns_leave_the_row_the_starter(temp_db):
    """A check's card, a moved line and a compaction stand after a finished
    turn: the row below them still opened the cut turn."""
    temp_db.create_chat("cut-notes", USER, "agent-x")
    _finished_exchange("cut-notes")
    task_store.add_chat_message("cut-notes", "event", "", event_type=wire.CHECK_VERDICT, event_data="{}")
    task_store.add_chat_message("cut-notes", "event", "", event_type=wire.CONTEXT_COMPACT, event_data="{}")
    task_store.add_chat_message("cut-notes", "event", "", event_type=wire.SYSTEM, event_data=json.dumps(
        {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_CHAT_MOVED, "message": "moved"}))
    _pump_rows("cut-notes", _tool("Bash", "still open", done=False))
    _shape_3("cut-notes", None)
    context = _context("cut-notes")
    assert STARTED in context and "User said" not in context and OLD_Q not in context


def test_two_rows_of_one_batch_open_the_turn_together(temp_db):
    """A review writes one row per kind in one transaction: the first opened
    the turn, the second is told as what arrived."""
    temp_db.create_chat("cut-two", USER, "agent-x")
    _finished_exchange("cut-two")
    task_store.add_chat_messages_batch("cut-two", [
        ("event", "", wire.PERSISTED_BG_NUDGE, json.dumps({"count": 1, "labels": ["sweep"]})),
        ("event", "", wire.PERSISTED_BG_COMMAND_NUDGE, json.dumps({"count": 1, "labels": ["tail"]}))])
    _pump_rows("cut-two", _tool("Read", "report.md"), _text("Reading"))
    context = _context("cut-two")
    assert "The results of your background work had started that turn: sweep." in context
    assert "- The results of your background work arrived: tail." in context
    assert "User said" not in context


def test_a_row_steered_into_a_turn_the_platform_opened_is_told_as_arrived(temp_db, monkeypatch):
    temp_db.create_chat("cut-both", USER, "agent-x")
    _finished_exchange("cut-both")
    task_store.add_chat_message("cut-both", "event", "", event_type=wire.PERSISTED_SCHEDULE_WAKE,
                                event_data=json.dumps({"prompt": "Check the build", "task_id": "t"}))
    _pump_rows("cut-both", _tool("Bash", "make"))
    _ladder_steer("cut-both", monkeypatch)
    _pump_rows("cut-both", _text("Built"))
    context = _context("cut-both")
    assert "Your scheduled continuation woke you with: Check the build" in context
    assert f"- {ARRIVED}" in context and "User said" not in context


def test_work_below_a_finished_turn_with_no_row_of_its_own_is_the_platforms(temp_db, monkeypatch):
    """A prompt queued behind the running turn is written before that turn
    ends: its own turn has no row in front of it, and the older message is
    never told as the one that was cut."""
    from core.layers.direct import layer
    temp_db.create_chat("cut-queued", USER, "agent-x")
    task_store.update_chat("cut-queued", last_turn_aborted=True)
    _person("cut-queued", ASKED)
    _pump_rows("cut-queued", _tool("Bash", "Run the migration"))
    _result("cut-queued")
    _pump_rows("cut-queued", _text("Migrated"), METADATA)
    _pump_rows("cut-queued", _tool("Read", "notes.md"), _text("Reading the result"))
    monkeypatch.setattr("core.layers.direct.layer.app_config.get_model_context_window", lambda _m: 100_000)
    session = SimpleNamespace(model="m", messages=[], tools=[], catalog=None)
    layer._rebuild_history_from_db(session, "s", chat_id="cut-queued")
    assert [m["content"] for m in session.messages] == [ASKED, "Migrated"]
    context = _context("cut-queued")
    assert "The platform had started that turn itself." in context
    assert "User said" not in context and "Run the migration" not in context
    assert "- Read: notes.md (finished)" in context and "Reading the result" in context


def test_a_meetings_speaker_rows_never_end_what_the_person_asked(temp_db):
    """Each speaker of a meeting writes a ``metadata`` row of its own."""
    temp_db.create_chat("cut-meeting", USER, "agent-x")
    _person("cut-meeting", ASKED)
    _pump_rows("cut-meeting", _text("First speaker", _meeting_agent="alpha"), METADATA,
               _text("Second speaker", _meeting_agent="beta"))
    context = _context("cut-meeting")
    assert f"User said: {ASKED}" in context and "Second speaker" in context


def test_a_lost_turn_and_its_resume_are_one_turn(temp_db):
    temp_db.create_chat("cut-resume", USER, "agent-x")
    _finished_exchange("cut-resume")
    _person_turn("cut-resume", ended=_ended())
    _person("cut-resume", wire.RESUME_TEXT)
    _result("cut-resume")
    _pump_rows("cut-resume", _tool("Read", "after.md"), _ended())
    context = _context("cut-resume")
    assert f"User said: {ASKED}" in context and f"- {ARRIVED}" in context and "after.md" in context
    assert OLD_Q not in context


def test_a_steered_result_never_hides_the_message_after_a_stop(temp_db, monkeypatch):
    """A lost turn, then a result kept for its person, then Resume."""
    temp_db.create_chat("cut-c1", USER, "agent-x")
    _person_turn("cut-c1", ended=_ended())
    _result("cut-c1")
    turn = cut_turn.read([m for m in task_store.get_chat_messages("cut-c1")])
    assert turn.said and turn.said[0][0] == ASKED
    assert turn.opener is None and not turn.unnamed and turn.ended == turn_ending.LOST
    assert [type(e).__name__ for e in turn.entries] == ["Step", "OpenerRow"]


def test_nothing_cut_is_nothing_told(temp_db):
    temp_db.create_chat("cut-none", USER, "agent-x")
    assert cut_turn.read([]) == cut_turn.CutTurn()
    assert cut_turn.rows_untold([]) == []
    task_store.add_chat_message("cut-none", "assistant", "hello")
    rows = task_store.get_chat_messages("cut-none")
    assert cut_turn.rows_untold(rows) == rows


def test_a_rebuilt_conversation_never_starts_with_a_reply(temp_db):
    """The cut message was the chat's first: the finished turn after it
    would leave a reply with no question before it."""
    temp_db.create_chat("cut-first", USER, "agent-x")
    _person("cut-first", ASKED)
    _pump_rows("cut-first", _text(PARTIAL))
    _result("cut-first")
    _pump_rows("cut-first", _text("The worker says the notes are fine"), METADATA)
    kept = cut_turn.rows_untold(task_store.get_chat_messages("cut-first"))
    assert [m["content"] for m in kept if m["role"] in ("user", "assistant")] == []


@pytest.mark.parametrize("row", ["turn_ended", "bg_wake"])
def test_a_row_below_a_turn_that_did_not_end_properly_is_told_as_arrived(temp_db, row):
    """A turn's end that is not ``metadata`` (its ``turn_ended`` row, the
    engine's own turn that the marker opens) stands above the opener: it
    started no turn the context names, and the older message is never told."""
    temp_db.create_chat(f"cut-un-{row}", USER, "agent-x")
    _finished_exchange(f"cut-un-{row}")
    if row == "turn_ended":
        _pump_rows(f"cut-un-{row}", _ended(turn_ending.EXITED))
    else:
        _pump_rows(f"cut-un-{row}", {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_BG_WAKE, "message": "review"})
    _shape_3(f"cut-un-{row}", None)
    context = _context(f"cut-un-{row}")
    assert f"- {ARRIVED}" in context and "had started that turn" not in context.replace("The platform had started that turn itself.", "")
    assert "The platform had started that turn itself." in context
    assert "User said" not in context and OLD_Q not in context


def test_a_tool_left_open_by_a_finished_turn_is_not_the_cut_turns_work(temp_db):
    """It is saved behind the turn's end: the message before it was cut is
    still the one told."""
    temp_db.create_chat("cut-open", USER, "agent-x")
    _person_turn("cut-open")
    _result("cut-open")
    _pump_rows("cut-open", _text("The worker says the notes are fine"), METADATA, _tool("Bash", "tail the log", done=False))
    context = _context("cut-open")
    assert f"User said: {ASKED}" in context and PARTIAL in context
    assert "had started" not in context


def test_an_arrival_with_no_step_has_its_own_heading(temp_db):
    temp_db.create_chat("cut-alone", USER, "agent-x")
    _person("cut-alone", ASKED)
    _pump_rows("cut-alone", _ended())
    _result("cut-alone")
    context = _context("cut-alone")
    assert f"What arrived while it ran or after it was cut:\n- {ARRIVED}" in context
    assert "Steps you had already taken" not in context


@pytest.mark.parametrize("graceful", [True, False])
def test_direct_llm_keeps_the_rows_of_a_turn_no_context_tells(temp_db, monkeypatch, graceful):
    """A restart's abort is graceful: the next send is told nothing of it, so
    the rows that hold the turn stay. Any other abort is told again."""
    from core.layers.direct import layer
    cid = f"cut-g-{graceful}"
    temp_db.create_chat(cid, USER, "agent-x")
    _finished_exchange(cid)
    _person_turn(cid)
    task_store.update_chat(cid, last_turn_aborted=True, last_abort_graceful=graceful)
    monkeypatch.setattr("core.layers.direct.layer.app_config.get_model_context_window", lambda _m: 100_000)
    session = SimpleNamespace(model="m", messages=[], tools=[], catalog=None)
    layer._rebuild_history_from_db(session, "s", chat_id=cid)
    texts = [m["content"] for m in session.messages]
    assert texts == ([OLD_Q, OLD_A, ASKED, PARTIAL] if graceful else [OLD_Q, OLD_A])
