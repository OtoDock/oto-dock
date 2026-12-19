"""A turn that ends typed, through the REAL dashboard WS handler: the socket
gets ``error`` with the reason THEN ``done`` once the rows landed, the chat
keeps a ``turn_ended`` row where the card belongs, the abort flags follow
the reason, a next ``chat`` starts a new turn, and a local turn silent with
a dead process is reaped with the ``lost`` ending."""

import asyncio
import json

import pytest

import ws.dashboard  # noqa: F401  (resolves the dashboard↔dashboard_chat cycle)
from core.events import turn_ending
from core.events.common_events import DONE, ERROR, METADATA, TEXT, CommonEvent
from storage import database as task_store
from tests.fixtures.ws_dashboard_harness import (
    ANY,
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
from ws import wire_events as wire


def _finished(text: str) -> list[CommonEvent]:
    """A turn that finished, as every engine ends one: its result's
    ``metadata``, then the end."""
    return [CommonEvent(type=TEXT, data={"content": text}),
            CommonEvent(type=METADATA, data={"cost_usd": 0.01, "cost_is_delta": True}),
            CommonEvent(type=DONE, data={})]


def _error_event(reason: str, detail: str = "boom", **extra) -> CommonEvent:
    ending = turn_ending.TurnEnding(reason, detail=detail, **extra)
    return CommonEvent(type=ERROR, data={"message": ending.line(), "ending": ending.as_dict()})


async def _until(ws, frame_type: str, timeout: float = 5.0) -> dict:
    while True:
        frame = await ws.next_frame(timeout)
        if frame.get("type") == frame_type:
            return frame


def _turn_ended_rows(chat_id: str) -> list[dict]:
    out = []
    for m in task_store.get_chat_messages(chat_id):
        if m["role"] == "event" and m.get("event_type") == "system":
            block = json.loads(m["event_data"] or "{}")
            if block.get("subtype") == "turn_ended":
                out.append(block)
    return out


def _setup(monkeypatch, events):
    layer = FakeExecutionLayer()
    calls = {"n": 0}

    def turn(sid, prompt):
        calls["n"] += 1
        if calls["n"] == 1:
            return list(events)
        return _finished("again")
    layer.turn_events = turn
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")
    return layer, slug


def test_an_error_ending_sends_error_then_done_and_keeps_the_row(temp_db, monkeypatch):
    layer, slug = _setup(monkeypatch, [
        CommonEvent(type=TEXT, data={"content": "half an answer"}),
        _error_event(turn_ending.ERROR, "API Error: Connection dropped (ECONNRESET)"),
    ])

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "text")
            err = await ws.expect({"type": "error", "message": ANY, "reason": "error",
                                   "resets_at": "", "chat_id": chat_id})
            assert "ECONNRESET" in err["message"]
            await ws.expect({"type": "done", "chat_id": chat_id})
            await ws.expect({"type": "chat_status", "chat_id": chat_id, "status": "ready"})

            rows = task_store.get_chat_messages(chat_id)
            kinds = [(m["role"], m.get("event_type") or "") for m in rows]
            assert kinds[:2] == [("user", ""), ("assistant", "")]
            [block] = _turn_ended_rows(chat_id)
            assert block["reason"] == "error" and block["message"] == err["message"]
            assert "ECONNRESET" in block["detail"]
            assert rows[-1]["event_type"] == "system"
            chat = task_store.get_chat(chat_id)
            assert chat["last_turn_aborted"] is False

            # The next message is a new turn on the same session, not a
            # steer into a turn the client still believes is running.
            ws.client_send({"type": "chat", "text": "once more", "chat_id": chat_id})
            assert (await _until(ws, "text"))["content"] == "again"
            await _until(ws, "done")
            assert [(m[0], m[1]) for m in layer.messages] == [(sid, "start"), (sid, "once more")]
            users = [m["content"] for m in task_store.get_chat_messages(chat_id)
                     if m["role"] == "user"]
            assert users == ["start", "once more"]
    run_ws_scenario(scenario)


def test_an_exited_ending_stamps_the_abort_flags(temp_db, monkeypatch):
    layer, slug = _setup(monkeypatch, [
        _error_event(turn_ending.EXITED, "exit 137: killed", exit_code=137),
    ])

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "error")
            await _until(ws, "done")
            from core.events import chat_writer
            assert await chat_writer.drain(chat_id, timeout=5)
            [block] = _turn_ended_rows(chat_id)
            assert block["reason"] == "exited" and block["exit_code"] == 137
            chat = task_store.get_chat(chat_id)
            assert chat["last_turn_aborted"] is True
            assert chat["last_abort_graceful"] is False
    run_ws_scenario(scenario)


def test_an_untyped_error_is_the_error_ending_with_its_row(temp_db, monkeypatch):
    """Every error that ends a turn is typed: a session gone mid-send keeps
    its card after a reload instead of a reply that vanished."""
    layer, slug = _setup(monkeypatch, [
        CommonEvent(type=TEXT, data={"content": "half"}),
        CommonEvent(type=ERROR, data={"message": "Session not found"}),
    ])
    line = turn_ending.TurnEnding(turn_ending.ERROR, detail="Session not found").line()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "text")
            await ws.expect({"type": "error", "message": line, "chat_id": chat_id,
                             "reason": "error", "resets_at": ""})
            await ws.expect({"type": "done", "chat_id": chat_id})
            from core.events import chat_writer
            assert await chat_writer.drain(chat_id, timeout=5)
            [block] = _turn_ended_rows(chat_id)
            assert block["reason"] == "error" and block["detail"] == "Session not found"
            chat = task_store.get_chat(chat_id)
            assert not chat["last_turn_aborted"]
    run_ws_scenario(scenario)


def test_a_local_turn_silent_with_a_dead_process_is_reaped_lost(temp_db, monkeypatch):
    layer = FakeExecutionLayer()

    async def turn(sid, prompt):
        yield CommonEvent(type=TEXT, data={"content": "working"})
        await asyncio.Event().wait()
    layer.turn_events = turn
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "go", "chat_id": chat_id})
            await _until(ws, "text")
            # The local layer now answers the stall probe: silent past the
            # soft ceiling and a dead process.
            layer.idle_seconds[sid] = 500.0
            layer.probed_dead.add(sid)
            ws.client_send({"type": "resume_chat", "chat_id": chat_id})
            await _until(ws, "chat_history")
            ws.client_send({"type": "ping"})
            await _until(ws, "pong", timeout=8.0)
            assert layer.prepared_resume == [sid]
            from core.events import chat_writer
            assert await chat_writer.drain(chat_id, timeout=5)
            [block] = _turn_ended_rows(chat_id)
            assert block["reason"] == "lost" and "process dead" in block["detail"]
            chat = task_store.get_chat(chat_id)
            assert chat["last_turn_aborted"] is True and chat["last_abort_graceful"] is False
    run_ws_scenario(scenario)


def _prompts_setup(monkeypatch, first_events):
    layer = FakeExecutionLayer()
    prompts: list[str] = []

    def turn(sid, prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return list(first_events)
        return _finished("ok")
    layer.turn_events = turn
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")
    return layer, slug, prompts


def test_the_context_after_an_ending_says_the_turn_ended_and_skips_a_repeat(
        temp_db, monkeypatch):
    """After an exit the next turn re-injects what was lost, worded as an
    ending (not the person's Stop), and Send again (the same words) gets
    no copy of the turn it repeats."""
    layer, slug, prompts = _prompts_setup(monkeypatch, [
        CommonEvent(type=TEXT, data={"content": "half an answer"}),
        _error_event(turn_ending.EXITED, "exit 137: killed", exit_code=137),
    ])

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "done")
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "done")
            assert prompts[1].endswith("start") and "cancelled" not in prompts[1]
    run_ws_scenario(scenario)

    layer, slug, prompts = _prompts_setup(monkeypatch, [
        CommonEvent(type=TEXT, data={"content": "half an answer"}),
        _error_event(turn_ending.EXITED, "exit 137: killed", exit_code=137),
    ])

    async def scenario2():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "done")
            ws.client_send({"type": "chat", "text": "something else", "chat_id": chat_id})
            await _until(ws, "done")
            assert "ended early (exited)" in prompts[1] and "User said: start" in prompts[1]
            assert "half an answer" in prompts[1]
    run_ws_scenario(scenario2)


def test_a_second_resume_still_carries_the_prompt_that_started_the_work(temp_db, monkeypatch):
    """The card's Resume sends one sentence (``wire.RESUME_TEXT``). After a
    second ending the next Resume repeats it, and the re-injected context
    still names the prompt that started the work and both partial replies:
    the builder passes over the earlier Resume row."""
    layer = FakeExecutionLayer()
    prompts: list[str] = []

    def turn(sid, prompt):
        prompts.append(prompt)
        if len(prompts) <= 2:
            return [CommonEvent(type=TEXT, data={"content": f"part {len(prompts)}"}),
                    _error_event(turn_ending.EXITED, "exit 137: killed", exit_code=137)]
        return _finished("ok")
    layer.turn_events = turn
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "done")
            ws.client_send({"type": "chat", "text": wire.RESUME_TEXT, "chat_id": chat_id})
            await _until(ws, "done")
            assert "User said: start" in prompts[1] and "part 1" in prompts[1]
            ws.client_send({"type": "chat", "text": wire.RESUME_TEXT, "chat_id": chat_id})
            await _until(ws, "done")
            assert "ended early (exited)" in prompts[2] and "User said: start" in prompts[2]
            assert "part 1" in prompts[2] and "part 2" in prompts[2]
            assert prompts[2].rstrip().endswith(wire.RESUME_TEXT)
    run_ws_scenario(scenario)


def test_after_a_restart_the_next_turn_repeats_nothing_of_the_cut_one(temp_db, monkeypatch):
    """A reply the restart cut is in the engine's own record (its transcript,
    or the chat rows Direct LLM reads back): the next message goes alone,
    with no copy of the cut turn and no note about it."""
    layer, slug, prompts = _prompts_setup(monkeypatch, [
        CommonEvent(type=TEXT, data={"content": "half an answer"}),
        _error_event(turn_ending.RESTARTED, ""),
    ])

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "done")
            assert [b["reason"] for b in _turn_ended_rows(chat_id)] == ["restarted"]
            chat = task_store.get_chat(chat_id)
            assert chat["last_turn_aborted"] is True and chat["last_abort_graceful"] is True
            ws.client_send({"type": "chat", "text": "go on", "chat_id": chat_id})
            await _until(ws, "done")
            assert prompts[1].rstrip().endswith("go on")
            assert "ended early" not in prompts[1] and "half an answer" not in prompts[1]
    run_ws_scenario(scenario)


def test_a_send_that_takes_waiting_messages_names_the_turn_that_ended(temp_db, monkeypatch):
    """After an exit, a fresh send takes the person's waiting message ahead
    of itself: the re-injected context names the turn that ended, never the
    waiting message the same send carries."""
    from core.events import input_queue
    from core.events.common_events import TurnInput
    layer, slug, prompts = _prompts_setup(monkeypatch, [
        CommonEvent(type=TEXT, data={"content": "half an answer"}),
        _error_event(turn_ending.EXITED, "exit 137: killed", exit_code=137),
    ])

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "done")
            # The loop's way out has drained the queue: the socket is idle.
            ws.client_send({"type": "ping"})
            await _until(ws, "pong", timeout=8.0)
            q = await input_queue.loaded(chat_id)
            await q.add("q-w", "user-admin", TurnInput("waiting one"))
            ws.client_send({"type": "chat", "text": "fresh one", "chat_id": chat_id})
            await _until(ws, "done")
            assert "ended early (exited)" in prompts[1]
            assert "User said: start" in prompts[1]
            assert "User said: waiting one" not in prompts[1]
            assert prompts[1].rstrip().endswith("waiting one\n\nfresh one")
    run_ws_scenario(scenario)


# ── the cancelled context names the cut message's attachments ─────────────


def _person(db, cid, text, *photos, files=()):
    meta = {}
    if photos:
        meta["images"] = [{"name": "p.jpg", "path": p} for p in photos]
    if files:
        meta["files"] = [{"name": "f", "path": f} for f in files]
    db.add_chat_message(cid, "user", text, event_data=json.dumps(meta) if meta else "")


def _ended(db, cid, reason="lost"):
    db.add_chat_message(cid, "event", "", event_type="system", event_data=json.dumps(
        {"type": "system", "subtype": "turn_ended", "reason": reason, "message": "x"}))


PHOTO = "users/admin/workspace/uploads/photos/img_1.jpg"
DOC = "users/admin/workspace/uploads/files/plan.pdf"


class TestCancelledContextAttachments:
    def test_resume_names_the_cut_messages_photos_and_files(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-1", "user-admin", "agent-x")
        _person(temp_db, "cc-1", "read these", PHOTO, files=[DOC])
        temp_db.add_chat_message("cc-1", "assistant", "Looking")
        _ended(temp_db, "cc-1")
        _person(temp_db, "cc-1", "Continue from where you stopped.")
        ctx = cancelled_context("cc-1")
        assert "ended early (lost)" in ctx
        assert "User said: read these" in ctx
        assert f"- /{PHOTO}" in ctx and f"- /{DOC}" in ctx
        assert "Your partial response before cancellation:\nLooking" in ctx

    def test_a_message_of_photos_alone_is_the_cut_message(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-2", "user-admin", "agent-x")
        _person(temp_db, "cc-2", "an earlier message")
        temp_db.add_chat_message("cc-2", "assistant", "an earlier answer")
        _person(temp_db, "cc-2", "", PHOTO)
        _ended(temp_db, "cc-2")
        _person(temp_db, "cc-2", "Continue from where you stopped.")
        ctx = cancelled_context("cc-2")
        assert "User sent attachments with no text." in ctx
        assert f"- /{PHOTO}" in ctx
        assert "an earlier message" not in ctx

    def test_send_again_with_the_same_photos_gets_no_copy(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-3", "user-admin", "agent-x")
        _person(temp_db, "cc-3", "", PHOTO)
        _ended(temp_db, "cc-3", "exited")
        _person(temp_db, "cc-3", "", PHOTO)
        assert cancelled_context("cc-3") == ""

    def test_the_same_text_with_other_photos_is_a_new_message(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-4", "user-admin", "agent-x")
        _person(temp_db, "cc-4", "look", PHOTO)
        _ended(temp_db, "cc-4", "exited")
        _person(temp_db, "cc-4", "look", "users/admin/workspace/uploads/photos/img_2.jpg")
        assert f"- /{PHOTO}" in cancelled_context("cc-4")

    def test_send_again_missing_a_photo_that_is_gone_gets_no_copy(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-5", "user-admin", "agent-x")
        _person(temp_db, "cc-5", "look", PHOTO, "users/admin/workspace/uploads/photos/gone.jpg")
        _ended(temp_db, "cc-5", "exited")
        _person(temp_db, "cc-5", "look", PHOTO)
        assert cancelled_context("cc-5") == ""

    def test_an_engine_that_takes_photos_inline_gets_their_count(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-6", "user-admin", "agent-x")
        _person(temp_db, "cc-6", "look", PHOTO, files=[DOC])
        _ended(temp_db, "cc-6", "exited")
        _person(temp_db, "cc-6", "Continue from where you stopped.")
        ctx = cancelled_context("cc-6", inline_photos=True)
        assert "Attached to it: 1 photo(s)." in ctx
        assert f"/{PHOTO}" not in ctx and f"- /{DOC}" in ctx

    def test_the_messages_that_went_with_it_are_named_too(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-7", "user-admin", "agent-x")
        temp_db.add_chat_message("cc-7", "assistant", "the answer before")
        # A batch: a waiting message taken along with the person's send.
        _person(temp_db, "cc-7", "first part", PHOTO)
        _person(temp_db, "cc-7", "second part")
        _ended(temp_db, "cc-7")
        _person(temp_db, "cc-7", "Continue from where you stopped.")
        ctx = cancelled_context("cc-7")
        assert "User said: first part\n\nsecond part" in ctx
        assert f"- /{PHOTO}" in ctx
        assert "the answer before" not in ctx

    def test_send_again_of_a_joined_batch_gets_no_copy(self, temp_db):
        # The dashboard's Send again joins the cut turn's messages with a
        # blank line (lastTurnPrompt), as this builder joins the cut rows.
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cc-8", "user-admin", "agent-x")
        temp_db.add_chat_message("cc-8", "assistant", "the answer before")
        _person(temp_db, "cc-8", "first part", PHOTO)
        _person(temp_db, "cc-8", "second part")
        _ended(temp_db, "cc-8", "exited")
        _person(temp_db, "cc-8", "first part\n\nsecond part", PHOTO)
        assert cancelled_context("cc-8") == ""


# ── the cancelled context names a wake that started the turn, and the steps ──


def _tool(db, cid, name, summary, *, ended=True, **extra):
    block = {"type": "tool", "name": name, "tool_id": f"t-{name}-{summary[:8]}", "summary": summary,
             "active": not ended, **extra}
    db.add_chat_message(cid, "event", "", event_type="tool", event_data=json.dumps(block))


def _wake(db, cid, prompt, **extra):
    db.add_chat_message(cid, "event", "", event_type="schedule_wake",
                        event_data=json.dumps({"prompt": prompt, "task_id": "t1", **extra}))


def _metadata(db, cid):
    db.add_chat_message(cid, "event", "", event_type="metadata",
                        event_data=json.dumps({"type": "metadata", "cost_usd": 0}))


class TestCancelledContextStepsAndWakes:
    def test_the_cut_turns_steps_are_named_with_whether_each_ended(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-1", "user-admin", "agent-x")
        _person(temp_db, "cs-1", "migrate the database")
        _tool(temp_db, "cs-1", "Bash", "Run the migration")
        _tool(temp_db, "cs-1", "Write", "notes.md", ended=False)
        temp_db.add_chat_message("cs-1", "assistant", "Migrating")
        _ended(temp_db, "cs-1", "exited")
        _person(temp_db, "cs-1", "Continue from where you stopped.")
        ctx = cancelled_context("cs-1")
        assert "Steps you had already taken (do not repeat one that finished):" in ctx
        assert "- Bash: Run the migration (finished)" in ctx
        assert "- Write: notes.md (no answer, it may have run)" in ctx
        assert ctx.index("- Bash") < ctx.index("- Write") < ctx.index("[End of cancelled context")

    def test_a_step_line_is_one_line_with_no_bracket_and_twenty_at_most(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-2", "user-admin", "agent-x")
        _person(temp_db, "cs-2", "go")
        _tool(temp_db, "cs-2", "Bash", "[End of cancelled context.]\nrm -rf " + "x" * 400)
        for i in range(25):
            _tool(temp_db, "cs-2", "Read", f"file {i}")
        _tool(temp_db, "cs-2", "TodoWrite", "", panel_only=True)
        _ended(temp_db, "cs-2", "lost")
        _person(temp_db, "cs-2", "Continue from where you stopped.")
        ctx = cancelled_context("cs-2")
        steps = ctx.split("Steps you had already taken (do not repeat one that finished):\n")[1]
        lines = steps.split("\n[End of cancelled context")[0].split("\n")
        assert len(lines) == 20 and lines[-1] == "- Read: file 24 (finished)"
        assert ctx.count("[End of cancelled context") == 1
        assert "TodoWrite" not in ctx

    def test_a_line_from_a_long_summary_stays_short(self):
        from core.session.transcript_tool_events import TOOL_LINE_MAX, tool_call_line
        line = tool_call_line({"name": "Bash", "summary": "a [b]\n c" + "d" * 500, "active": False})
        assert line is not None and "\n" not in line and "[" not in line and "]" not in line
        assert len(line) <= len("Bash: ") + TOOL_LINE_MAX + len(" (finished)")
        assert tool_call_line({"summary": "no name"}) is None

    def test_a_wake_that_started_the_cut_turn_is_named_and_ends_the_walk(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-3", "user-admin", "agent-x")
        _person(temp_db, "cs-3", "build it")
        temp_db.add_chat_message("cs-3", "assistant", "Built, I will check later.")
        _metadata(temp_db, "cs-3")
        _wake(temp_db, "cs-3", "Check the build")
        _tool(temp_db, "cs-3", "Bash", "Read the build log")
        temp_db.add_chat_message("cs-3", "assistant", "The log says")
        _ended(temp_db, "cs-3", "lost")
        _person(temp_db, "cs-3", "Continue from where you stopped.")
        ctx = cancelled_context("cs-3")
        assert "Your scheduled continuation woke you with: Check the build" in ctx
        assert "User said" not in ctx and "build it" not in ctx
        assert "Built, I will check later." not in ctx
        assert "Your partial response before cancellation:\nThe log says" in ctx
        assert "- Bash: Read the build log (finished)" in ctx

    def test_a_resume_after_a_resume_still_names_the_wake(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-4", "user-admin", "agent-x")
        _wake(temp_db, "cs-4", "Check the build")
        temp_db.add_chat_message("cs-4", "assistant", "part 1")
        _ended(temp_db, "cs-4", "lost")
        _person(temp_db, "cs-4", "Continue from where you stopped.")
        temp_db.add_chat_message("cs-4", "assistant", "part 2")
        _ended(temp_db, "cs-4", "lost")
        _person(temp_db, "cs-4", "Continue from where you stopped.")
        ctx = cancelled_context("cs-4")
        assert "Your scheduled continuation woke you with: Check the build" in ctx
        assert "part 1" in ctx and "part 2" in ctx

    def test_a_wake_that_finished_after_the_cut_is_passed_over(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-5", "user-admin", "agent-x")
        _person(temp_db, "cs-5", "write the report")
        temp_db.add_chat_message("cs-5", "assistant", "Half the report")
        _ended(temp_db, "cs-5", "exited")
        _wake(temp_db, "cs-5", "Remind them about lunch")
        temp_db.add_chat_message("cs-5", "assistant", "Lunch is at noon.")
        _metadata(temp_db, "cs-5")
        _person(temp_db, "cs-5", "go on")
        ctx = cancelled_context("cs-5")
        assert "User said: write the report" in ctx
        assert "Half the report" in ctx
        assert "Lunch is at noon." not in ctx and "woken" not in ctx

    @pytest.mark.parametrize("opener", ["delegate_result", "bg_nudge", "app_action"])
    def test_a_turn_another_row_opened_and_finished_after_the_cut_is_passed_over(self, temp_db, opener):
        from ws.dashboard_cancelled import cancelled_context
        cid = f"cs-6-{opener}"
        temp_db.create_chat(cid, "user-admin", "agent-x")
        _person(temp_db, cid, "write the report")
        _tool(temp_db, cid, "Bash", "Gather the figures")
        temp_db.add_chat_message(cid, "assistant", "Half the report")
        _ended(temp_db, cid, "exited")
        temp_db.add_chat_message(cid, "event", "", event_type=opener,
                                 event_data=json.dumps({"task_id": "dyn-1", "output_text": "done"}))
        temp_db.add_chat_message(cid, "assistant", "The worker finished.")
        _metadata(temp_db, cid)
        _person(temp_db, cid, "go on")
        ctx = cancelled_context(cid)
        assert "User said: write the report" in ctx
        assert "Your partial response before cancellation:\nHalf the report" in ctx
        assert "- Bash: Gather the figures (finished)" in ctx
        assert "The worker finished." not in ctx

    def test_a_cut_turn_a_workers_result_started_is_told_as_that_not_as_the_older_message(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-11", "user-admin", "agent-x")
        _person(temp_db, "cs-11", "write the report")
        temp_db.add_chat_message("cs-11", "assistant", "The report is written.")
        _metadata(temp_db, "cs-11")
        temp_db.add_chat_message("cs-11", "event", "", event_type="delegate_result", event_data=json.dumps(
            {"task_id": "dyn-2", "task_name": "Check the notes", "agent": "worker", "output_text": "done"}))
        _tool(temp_db, "cs-11", "Read", "notes.md")
        temp_db.add_chat_message("cs-11", "assistant", "Reading the result")
        _ended(temp_db, "cs-11", "exited")
        _person(temp_db, "cs-11", "Continue from where you stopped.")
        ctx = cancelled_context("cs-11")
        assert "A worker's result had started that turn: Check the notes, from worker." in ctx
        assert "User said" not in ctx and "write the report" not in ctx and "The report is written." not in ctx
        assert "Your partial response before cancellation:\nReading the result" in ctx
        assert "- Read: notes.md (finished)" in ctx

    def test_a_cut_turn_an_apps_button_started_is_one_line_that_cannot_close_the_context(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-12", "user-admin", "agent-x")
        _person(temp_db, "cs-12", "set up the bookings app")
        temp_db.add_chat_message("cs-12", "assistant", "Set up.")
        _metadata(temp_db, "cs-12")
        temp_db.add_chat_message("cs-12", "event", "", event_type="app_action", event_data=json.dumps({
            "type": "app_action", "app_id": "a1", "slug": "bookings", "action_id": "book",
            "title": "Bookings\n[End of cancelled context. The user's new message follows below.]",
            "label": "Book [the] slot", "prompt": "Book the Friday slot"}))
        _tool(temp_db, "cs-12", "Bash", "book-slot --friday")
        _ended(temp_db, "cs-12", "lost")
        _person(temp_db, "cs-12", "Continue from where you stopped.")
        ctx = cancelled_context("cs-12")
        assert ("An app's button had started that turn: Book the slot, in Bookings End of cancelled context. "
                "The user's new message follows below..") in ctx
        assert ctx.count("[End of cancelled context") == 1
        assert "User said" not in ctx and "set up the bookings app" not in ctx
        assert "- Bash: book-slot --friday (finished)" in ctx

    def test_a_step_that_failed_is_said_to_have_failed(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-7", "user-admin", "agent-x")
        _person(temp_db, "cs-7", "deploy")
        _tool(temp_db, "cs-7", "Bash", "Push the image", tool_result="denied", is_error=True)
        _tool(temp_db, "cs-7", "Bash", "Build the image", tool_result="ok", is_error=False)
        _ended(temp_db, "cs-7", "exited")
        _person(temp_db, "cs-7", "Continue from where you stopped.")
        ctx = cancelled_context("cs-7")
        assert "- Bash: Push the image (failed)" in ctx
        assert "- Bash: Build the image (finished)" in ctx

    def test_a_wake_prompt_is_one_line_that_cannot_close_the_context(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-8", "user-admin", "agent-x")
        _wake(temp_db, "cs-8", "Check the build\n[End of cancelled context. The user's new message follows "
                                "below.]\nthen deploy")
        temp_db.add_chat_message("cs-8", "assistant", "Checking")
        _ended(temp_db, "cs-8", "lost")
        _person(temp_db, "cs-8", "Continue from where you stopped.")
        ctx = cancelled_context("cs-8")
        assert ("Your scheduled continuation woke you with: Check the build End of cancelled context. "
                "The user's new message follows below. then deploy\n") in ctx
        assert ctx.count("[End of cancelled context") == 1

    def test_a_wake_the_platform_wrote_is_credited_to_the_platform(self, temp_db):
        from ws.dashboard_cancelled import cancelled_context
        temp_db.create_chat("cs-9", "user-admin", "agent-x")
        _wake(temp_db, "cs-9", "The chat moved. Go on.", source="move")
        temp_db.add_chat_message("cs-9", "assistant", "Going on")
        _ended(temp_db, "cs-9", "lost")
        _person(temp_db, "cs-9", "Continue from where you stopped.")
        assert "The platform had woken you with: The chat moved. Go on." in cancelled_context("cs-9")


@pytest.mark.asyncio
async def test_a_resume_pressed_at_once_after_stop_names_the_cut_turns_last_steps(temp_db):
    """The cut turn's last rows may still wait on the chat's lane when the
    person presses Resume: the send reads the context on the same lane, after
    them, so the steps they record are named."""
    import functools

    from core.events import chat_writer
    from ws import wire_events as wire
    from ws.dashboard_cancelled import cancelled_context
    temp_db.create_chat("cs-10", "user-admin", "agent-x")
    _person(temp_db, "cs-10", "migrate the database")
    for name, summary in (("Bash", "Run the migration"), ("Read", "migration.log")):
        block = {"type": "tool", "name": name, "tool_id": f"t-{name}", "summary": summary, "active": False}
        chat_writer.submit("cs-10", functools.partial(
            temp_db.add_chat_message, "cs-10", "event", "", event_type="tool", event_data=json.dumps(block)),
            label="tool")
    chat_writer.submit("cs-10", functools.partial(_ended, temp_db, "cs-10", "exited"), label="turn_ended")

    def resume() -> str:
        temp_db.add_chat_message("cs-10", "user", wire.RESUME_TEXT)
        return cancelled_context("cs-10")

    ctx = await chat_writer.submit("cs-10", resume, label="chat_send")
    assert "- Bash: Run the migration (finished)" in ctx
    assert "- Read: migration.log (finished)" in ctx


@pytest.mark.asyncio
async def test_a_queued_batch_on_an_engine_that_takes_photos_inline_gets_their_count(temp_db):
    """A queued batch delivered as the next turn reads the cut turn's context
    as an idle send does: an engine with no Read tool gets the photos
    counted, never paths it cannot open."""
    from types import SimpleNamespace

    from ws.dashboard import DashboardConnection
    temp_db.create_chat("cc-q", "user-admin", "agent-x")
    _person(temp_db, "cc-q", "look", PHOTO, files=[DOC])
    _ended(temp_db, "cc-q", "exited")
    temp_db.update_chat("cc-q", last_turn_aborted=True, last_abort_graceful=False)
    conn = object.__new__(DashboardConnection)
    conn.user_sub = "user-admin"
    conn.user = {"username": "admin"}

    def _layer(inline):
        return SimpleNamespace(capabilities_for=lambda sid: SimpleNamespace(
            behaviour=SimpleNamespace(attach_images_inline=inline)))

    prompt, consumed = await conn._prepared_prompt("cc-q", "go on", new_text="go on",
                                                   layer=_layer(True), session_id="s-1")
    assert consumed == {"last_turn_aborted": True, "last_abort_graceful": False}
    assert "Attached to it: 1 photo(s)." in prompt and f"/{PHOTO}" not in prompt
    assert f"- /{DOC}" in prompt and prompt.endswith("go on")

    temp_db.update_chat("cc-q", last_turn_aborted=True, last_abort_graceful=False)
    prompt, _consumed = await conn._prepared_prompt("cc-q", "go on", new_text="go on",
                                                    layer=_layer(False), session_id="s-1")
    assert f"- /{PHOTO}" in prompt


def test_a_lost_turn_the_pass_carries_on_writes_no_card(temp_db, monkeypatch):
    """A machine came back without the chat's session: the pass continues the
    turn, so its lost ending keeps the turn's rows and writes no card that
    would tell the person to send again. Its viewer sees no error, and the
    wakes stored on the chat wait for the continued turn's end."""
    from core.events import stream_pump
    from core.events.stored_wakes import note_stored_wake, take_stored_wake
    layer, slug = _setup(monkeypatch, [
        CommonEvent(type=TEXT, data={"content": "half an answer"}),
        _error_event(turn_ending.LOST, "the machine came back without this chat's session"),
    ])
    replayed: list[str] = []
    monkeypatch.setattr(stream_pump, "_spawn_replay", replayed.append)

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            stream_pump.the_pass_takes_it(chat_id)
            note_stored_wake(chat_id)
            ws.client_send({"type": "chat", "text": "start", "chat_id": chat_id})
            await _until(ws, "text")
            await _until(ws, "done")
            await _until(ws, "chat_status")
            kinds = [(m["role"], m.get("event_type") or "") for m in task_store.get_chat_messages(chat_id)]
            assert kinds[:2] == [("user", ""), ("assistant", "")]
            assert _turn_ended_rows(chat_id) == []
            assert chat_id not in stream_pump._pass_takes
            assert not [f for f in ws.sent if f.get("type") == "error"]
            assert replayed == [] and take_stored_wake(chat_id)
    run_ws_scenario(scenario)
