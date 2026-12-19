"""Notify-drain staleness guard for ``chat_status`` forwards.

The per-user notify queue is only drained BETWEEN the viewed chat's turns, so
a turn-START ``streaming`` broadcast can sit queued for the whole turn and
land right after ``done`` — where the frontend's auto-attach reads it as a
fresh turn and pointlessly re-resumes the chat (a full-history reload flash
at every turn end). The drain must forward a ``streaming`` status only while
the chat still has a live turn (an active pump, or an interactive session
with an open turn); ``ready`` always forwards.
"""

import asyncio

import pytest

from core.events.stream_pump import ChatStreamPump, _active_pumps
from tests._session_state import set_state
from tests.fixtures.wake_defaults import bare
from ws.dashboard_server_events import ServerNotificationController


class _Conn(ServerNotificationController):
    """Bare mixin host — the chat_status branch only touches ``self._send``."""

    def __init__(self):
        self.sent: list[dict] = []

    async def _send(self, data: dict):
        self.sent.append(data)


def _mk_pump(chat_id: str) -> ChatStreamPump:
    producer = asyncio.get_event_loop().create_task(asyncio.sleep(3600))
    return ChatStreamPump(
        chat_id=chat_id,
        session_id=f"sess-{chat_id}",
        producer=producer,
        event_queue=asyncio.Queue(),
        perm_queue=None,
    )


def _status(chat_id: str, status: str) -> dict:
    return {"type": "chat_status", "chat_id": chat_id, "status": status}


@pytest.mark.asyncio
async def test_stale_streaming_status_is_dropped(temp_db):
    conn = _Conn()
    await conn._handle_server_notification(_status("sc-none", "streaming"))
    assert conn.sent == []  # no pump, no interactive turn — stale, dropped


@pytest.mark.asyncio
async def test_live_pump_streaming_status_forwards(temp_db):
    temp_db.create_chat("sc-live", "user-admin", "a1")
    pump = _mk_pump("sc-live")
    _active_pumps["sc-live"] = pump
    try:
        conn = _Conn()
        await conn._handle_server_notification(_status("sc-live", "streaming"))
        assert conn.sent == [_status("sc-live", "streaming")]
    finally:
        _active_pumps.pop("sc-live", None)
        pump.producer.cancel()


@pytest.mark.asyncio
async def test_done_pump_streaming_status_is_dropped(temp_db):
    temp_db.create_chat("sc-done", "user-admin", "a1")
    pump = _mk_pump("sc-done")
    pump._done = True
    _active_pumps["sc-done"] = pump
    try:
        conn = _Conn()
        await conn._handle_server_notification(_status("sc-done", "streaming"))
        assert conn.sent == []
    finally:
        _active_pumps.pop("sc-done", None)
        pump.producer.cancel()


@pytest.mark.asyncio
async def test_interactive_open_turn_streaming_forwards(temp_db, monkeypatch):
    class _Isess:
        turn_open = True

    from core.session import interactive_session

    monkeypatch.setattr(
        interactive_session, "find_live_for_chat", lambda cid: _Isess()
    )
    conn = _Conn()
    await conn._handle_server_notification(_status("sc-pty", "streaming"))
    assert conn.sent == [_status("sc-pty", "streaming")]


@pytest.mark.asyncio
async def test_ready_status_always_forwards(temp_db):
    conn = _Conn()
    await conn._handle_server_notification(_status("sc-ready", "ready"))
    assert conn.sent == [_status("sc-ready", "ready")]


@pytest.mark.asyncio
async def test_the_socket_runs_a_results_turn_and_writes_no_row_and_no_card(temp_db):
    """The dashboard-socket rung of a delegate result: the row and the card
    are the send's transaction's, written and sent before the ladder; the
    socket's handler runs the turn and writes nothing of its own."""
    temp_db.create_chat("sc-deleg", "user-admin", "a1")
    turns: list[dict] = []

    class _Viewer(_Conn):
        chat_id = "sc-deleg"
        session_id = "sess-deleg"
        layer = object()

        async def _run_server_turn(self, prompt, **k):
            turns.append(k)
            return object()

    conn = _Viewer()
    await conn._handle_server_notification({
        "type": "task_result_prompt", "chat_id": "sc-deleg", "session_id": "sess-deleg",
        "task_id": "t-1", "task_name": "lane", "result_prompt": "p", "delegate_agent": "w",
        "output_text": "⚠ declined", "status": "failed", "run_id": "run-1",
        "reason": "declined", "resets_at": "", "verdict": {"check": "answer", "round": 1},
        "files": [{"path": "users/u/workspace/inbox/w/r.md", "bytes": 5}], "files_skipped": [],
    })
    assert [t["target_chat_id"] for t in turns] == ["sc-deleg"]
    assert [f for f in conn.sent if f["type"] == "delegate_result"] == []
    assert [m for m in temp_db.get_chat_messages("sc-deleg")
            if m.get("event_type") == "delegate_result"] == []


@pytest.mark.asyncio
async def test_a_delegate_result_whose_turn_cannot_start_is_stored_for_its_person(temp_db):
    """No turn ran for the result: the prompt is stored as the chat's wake
    for the person its delivery names, at their role on the agent, off the
    loop."""
    from storage.identity import db_users
    temp_db.create_chat("sc-park", "agent::a1", "a1")
    db_users.add_user_agent("user-viewer", "a1", "editor", "user-admin")

    class _Dead(_Conn):
        chat_id = "sc-other"
        session_id = "sess-other"
        user_sub = "user-viewer"

        async def _resolve_layer_for_chat_async(self, cid):
            return object()

        async def _run_server_turn(self, *a, **k):
            return None

    await _Dead()._handle_server_notification({
        "type": "task_result_prompt", "chat_id": "sc-park", "session_id": "sess-park",
        "task_id": "t-2", "task_name": "lane", "result_prompt": "the result",
        "delegate_agent": "w", "output_text": "done", "status": "completed",
        "wake_person": "user-viewer",
    })
    assert bare(temp_db.claim_pending_wake_records("sc-park")) == [
        {"prompt": "the result", "person": "user-viewer", "role": "editor", "by": ""}]


@pytest.mark.asyncio
async def test_a_results_record_whose_turn_cannot_start_goes_back_as_it_was(temp_db):
    """The record the send claimed rides the item: it goes back on the chat
    with its run, ``since`` and tries."""
    temp_db.create_chat("sc-back", "user-admin", "a1")
    record = {"prompt": "the result", "person": "user-admin", "role": "admin", "by": "",
              "run_id": "run-b1", "since": "2026-11-20T08:00:00+00:00", "tries": 2}

    class _Dead(_Conn):
        chat_id = "sc-other"
        session_id = "sess-other"
        user_sub = "user-admin"

        async def _resolve_layer_for_chat_async(self, cid):
            return object()

        async def _run_server_turn(self, *a, **k):
            return None

    await _Dead()._handle_server_notification({
        "type": "task_result_prompt", "chat_id": "sc-back", "session_id": "sess-back",
        "task_id": "t-3", "task_name": "lane", "result_prompt": "the result",
        "delegate_agent": "w", "output_text": "done", "status": "completed",
        "run_id": "run-b1", "record": record,
    })
    assert temp_db.claim_pending_wake_records("sc-back") == [record]


@pytest.mark.asyncio
async def test_every_server_turn_names_its_cause_on_the_viewed_chat(temp_db, monkeypatch):
    """``server_turn_start`` carries what started the turn, one cause per
    caller: the dashboard draws a review's nudge line only on the review's
    own turn, so two causes swapped would label the wrong turn."""
    from types import SimpleNamespace

    from ws import wire_events as wire
    temp_db.create_chat("sc-cause", "user-admin", "a1")
    layer = SimpleNamespace(capabilities_for=lambda sid: SimpleNamespace(
        behaviour=SimpleNamespace(attach_images_inline=False)))

    class _Viewer(_Conn):
        chat_id = "sc-cause"
        session_id = "sess-cause"
        user_sub = "user-admin"
        user = {"username": "admin"}

        def __init__(self):
            super().__init__()
            self.layer = layer
            self.prompts: list[str] = []

        async def _start_new_stream(self, prompt, **kw):
            self.prompts.append(prompt)
            return object()

        async def _enter_pump_loop(self):
            return None

        async def _resolve_layer_for_chat_async(self, cid):
            return layer

        async def _process_attachments(self, text, images, files, **kw):
            return text, [], [], []

    def _causes(conn):
        return [f.get("cause") for f in conn.sent if f["type"] == wire.SERVER_TURN_START]

    base = {"chat_id": "sc-cause", "session_id": "sess-cause"}
    for notification, cause in (
        ({"type": wire.NOTIFY_BG_NUDGE, "count": 1, "labels": [], **base}, wire.CAUSE_BG_REVIEW),
        ({"type": wire.NOTIFY_BG_COMMAND_NUDGE, "count": 2, "labels": [], **base},
         wire.CAUSE_BG_REVIEW),
        ({"type": wire.NOTIFY_TASK_RESULT_PROMPT, "task_id": "t-c", "task_name": "lane",
          "result_prompt": "p", "delegate_agent": "w", "output_text": "done",
          "status": "completed", **base}, wire.CAUSE_DELEGATE_RESULT),
        ({"type": wire.NOTIFY_CONTINUATION_PROMPT, "prompt": "check back", "task_id": "w-1",
          **base}, wire.CAUSE_WAKE),
    ):
        conn = _Viewer()
        await conn._handle_server_notification(notification)
        assert _causes(conn) == [cause], notification["type"]
    # A review of commands while others run on says so on this road too.
    conn = _Viewer()
    await conn._handle_server_notification({"type": wire.NOTIFY_BG_COMMAND_NUDGE, "count": 1,
                                            "labels": ["npm test"], "still_running": 1, **base})
    assert "Note: 1 background job(s) are still running" in conn.prompts[0]
    # Its frame says how many still run, so the page keeps their badges.
    [frame] = [f for f in conn.sent if f["type"] == wire.BG_COMMANDS_COMPLETE]
    assert frame["still_running"] == 1
    # A backgrounded warmup's first turn, when the page is back on its chat.
    conn = _Viewer()
    await conn._run_kick_headless_turn("sc-cause", "sess-cause", "first words", [], [],
                                       force_headless=False)
    assert _causes(conn) == [wire.CAUSE_KICK]
    assert {wire.CAUSE_BG_REVIEW, wire.CAUSE_DELEGATE_RESULT, wire.CAUSE_WAKE,
            wire.CAUSE_KICK} == wire.SERVER_TURN_CAUSES


@pytest.mark.asyncio
async def test_a_continuations_wake_sends_its_card_to_the_viewer_before_the_turn(temp_db, monkeypatch):
    """The dashboard-socket rung of a scheduled wake: the row, then the
    frame to the socket viewing the chat, then the wake turn; the same frame
    to every other viewer of the chat through their queues (this socket's
    queue skipped, or it would draw the card twice); a socket on another
    chat sends itself no frame and still broadcasts."""
    import json

    temp_db.create_chat("sc-wake", "user-admin", "a1")
    order: list[str] = []
    broadcast: list[tuple] = []
    set_state(monkeypatch, "broadcast_chat_frame", lambda cid, frame, skip=None: broadcast.append((cid, frame, skip)))

    class _Viewer(_Conn):
        chat_id = "sc-wake"
        session_id = "sess-wake"
        layer = object()
        notify_queue = object()

        async def _run_server_turn_or_keep(self, prompt, **target):
            order.append("turn")

        async def _send(self, data):
            order.append(data["type"])
            await super()._send(data)

    notification = {
        "type": "continuation_prompt", "chat_id": "sc-wake", "session_id": "sess-wake",
        "task_id": "dyn-1", "task_name": "watch", "prompt": "Check the log.",
    }
    conn = _Viewer()
    await conn._handle_server_notification(dict(notification))
    frame = next(f for f in conn.sent if f["type"] == "schedule_wake")
    assert frame == {"type": "schedule_wake", "chat_id": "sc-wake",
                     "prompt": "Check the log.", "task_id": "dyn-1"}
    assert order == ["schedule_wake", "turn"]
    assert broadcast == [("sc-wake", frame, conn.notify_queue)]
    rows = [m for m in temp_db.get_chat_messages("sc-wake") if m.get("event_type") == "schedule_wake"]
    assert json.loads(rows[-1]["event_data"]) == {"prompt": "Check the log.", "task_id": "dyn-1"}

    class _Elsewhere(_Viewer):
        chat_id = "sc-other"

        async def _resolve_layer_for_chat_async(self, chat_id):
            return object()

    other = _Elsewhere()
    await other._handle_server_notification(dict(notification))
    assert [f["type"] for f in other.sent] == []
    assert broadcast[-1] == ("sc-wake", frame, other.notify_queue)


def _result_item(**over) -> dict:
    from ws import wire_events as wire
    return {"type": wire.NOTIFY_TASK_RESULT_PROMPT, "task_id": "t-r", "task_name": "lane",
            "result_prompt": "the worker reported", "delegate_agent": "worker",
            "output_text": "the worker's report", "status": "completed", **over}


class _ResultViewer(_Conn):
    """A socket on a chat: the server turn is recorded, not run."""
    session_id = "sess-shown"
    user_sub = "user-admin"
    layer = object()

    def __init__(self, chat_id):
        super().__init__()
        self.chat_id = chat_id
        self.turns: list[dict] = []

    async def _run_server_turn(self, prompt, **target):
        self.turns.append(target)
        return object()

    async def _resolve_layer_for_chat_async(self, cid):
        return object()


@pytest.mark.asyncio
async def test_a_result_frame_names_the_delegating_chat(temp_db):
    """The socket that shows the delegating chat gets the result's card (the
    send's broadcast, ahead of its prompt) naming that chat, so the page can
    tell it from every other chat's; the prompt that follows adds none."""
    from ws import wire_events as wire
    temp_db.create_chat("sc-res", "user-admin", "a1")
    conn = _ResultViewer("sc-res")
    await conn._handle_server_notification({
        "type": wire.NOTIFY_CHAT_UI_FRAME, "chat_id": "sc-res",
        "frame": {"type": wire.DELEGATE_RESULT, "task_id": "t-1", "status": "completed"}})
    await conn._handle_server_notification(_result_item(chat_id="sc-res", session_id="sess-res"))
    frames = [f for f in conn.sent if f["type"] == wire.DELEGATE_RESULT]
    assert len(frames) == 1 and frames[0]["chat_id"] == "sc-res"
    assert conn.turns and conn.turns[0]["target_chat_id"] == "sc-res"


@pytest.mark.asyncio
async def test_a_result_that_names_no_chat_never_lands_on_the_chat_on_screen(temp_db):
    """A result item with no chat, whose session has none either, belongs to
    no chat: the chat the socket shows gets no row, no frame and no turn."""
    temp_db.create_chat("sc-shown", "user-admin", "a1")
    conn = _ResultViewer("sc-shown")
    await conn._handle_server_notification(_result_item(session_id="sess-no-chat"))
    assert conn.sent == []
    assert conn.turns == []
    assert [m for m in temp_db.get_chat_messages("sc-shown")
            if m.get("event_type") == "delegate_result"] == []


@pytest.mark.asyncio
async def test_a_result_for_the_chat_left_runs_headless_and_sends_nothing(temp_db):
    """The page left the delegating chat (another chat, or its new-chat view):
    the result's turn runs on the delegating chat, and this socket sends no
    frame of it and writes no row (the row is the send's transaction's)."""
    temp_db.create_chat("sc-left", "user-admin", "a1")
    for shown in ("sc-other", None):
        conn = _ResultViewer(shown)
        await conn._handle_server_notification(_result_item(chat_id="sc-left", session_id="sess-left"))
        assert conn.sent == [], shown
        assert [t["target_chat_id"] for t in conn.turns] == ["sc-left"]
    rows = [m for m in temp_db.get_chat_messages("sc-left") if m.get("event_type") == "delegate_result"]
    assert rows == []
