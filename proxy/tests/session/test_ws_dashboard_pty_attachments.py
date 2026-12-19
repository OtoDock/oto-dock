"""A composer message with photos or files typed into a live terminal
(``ClientMessageDispatcher._on_pty_attachments``): the page's own time line
goes, the attachments are saved, and the one owner of a person's message in a
terminal types it, so the person's row carries the attachments. A refusal is
answered with its sentence and nothing is typed. A terminal that has ended
answers as the text path does: the chat's live terminal takes the message,
else the person is told it was not sent. A photo alone that does not decode is
refused as the idle send refuses it: no row, nothing typed."""

import asyncio
import base64
import io
import json

import pytest

from tests.session.test_ws_dashboard_resume_controls import (
    _bare_connection,
    _FakeTerminal,
)


def _attach(monkeypatch, *, refuse: str = ""):
    from core.session import interactive_session
    from ws.dashboard_chat_support import AttachmentsRefused

    live = _FakeTerminal("chat-pa", "sid-pa", user_sub="user-admin")
    monkeypatch.setattr(interactive_session, "get", lambda _sid: live)
    conn = _bare_connection("chat-pa", "sid-pa", user_sub="user-admin", agent="agent")
    seen: dict = {}

    async def process(text, images, files, **_kw):
        seen["text"] = text
        if refuse:
            raise AttachmentsRefused(refuse)
        return text + "\n[Image: /workspace/a.png]", [], [{"path": "a.png"}], [{"path": "b.txt", "name": "b.txt"}]

    async def type_in(isess, chat_id, text, cli_text, event_meta, **_kw):
        seen["typed"] = (isess, chat_id, text, cli_text, event_meta)

    async def may_drive(_isess):
        return True

    conn._process_attachments = process
    conn._type_into_terminal = type_in
    conn._may_drive_terminal = may_drive
    asyncio.run(conn._on_pty_attachments({
        "text": "[Current time: 2026-11-24 09:00 (Europe/Athens)]\nlook at this",
        "images": [{"name": "a.png", "data": "eA=="}], "files": [{"path": "b.txt", "name": "b.txt"}],
    }))
    return live, conn, seen


def test_the_photo_is_typed_by_the_owner_with_its_row_meta(temp_db, monkeypatch):
    live, conn, seen = _attach(monkeypatch)
    assert seen["text"] == "look at this"
    isess, chat_id, text, cli_text, meta = seen["typed"]
    assert (isess, chat_id, text) == (live, "chat-pa", "look at this")
    assert cli_text.endswith("[Image: /workspace/a.png]")
    assert meta == {"images": [{"path": "a.png"}], "files": [{"path": "b.txt", "name": "b.txt"}]}
    assert conn.sent == []


def test_a_refusal_is_answered_and_nothing_is_typed(temp_db, monkeypatch):
    live, conn, seen = _attach(monkeypatch, refuse="A viewer cannot add photos to this chat.")
    assert "typed" not in seen
    assert live.inputs == []
    assert conn.sent == [{"type": "error", "message": "A viewer cannot add photos to this chat."}]


def _ended(monkeypatch, live):
    from core.session import interactive_session
    gone = _FakeTerminal("chat-pe", "sid-pe", user_sub="user-admin")
    gone.alive = False
    monkeypatch.setattr(interactive_session, "get", lambda _sid: gone)
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda _cid: live)
    conn = _bare_connection("chat-pe", "sid-pe", user_sub="user-admin", agent="agent")
    typed: list = []

    async def process(text, images, files, **_kw):
        return text, [], [{"path": "a.png"}], []

    async def type_in(isess, chat_id, text, cli_text, event_meta, **_kw):
        typed.append(isess)

    conn._process_attachments = process
    conn._type_into_terminal = type_in
    asyncio.run(conn._on_pty_attachments({"text": "look", "images": [{"name": "a.png", "data": "eA=="}]}))
    return conn, typed


def test_a_photo_for_an_ended_terminal_is_answered_as_a_message_is(temp_db, monkeypatch):
    conn, typed = _ended(monkeypatch, None)
    assert typed == []
    assert conn.sent == [
        {"type": "pty_exit", "chat_id": "chat-pe", "session_id": "sid-pe", "reason": "ended"},
        {"type": "error",
         "message": "The terminal of this chat had stopped. Your message was not sent. Send it again."}]


def test_a_photo_for_an_ended_terminal_goes_to_the_chats_live_one(temp_db, monkeypatch):
    live = _FakeTerminal("chat-pe", "sid-newer", user_sub="user-admin")
    conn, typed = _ended(monkeypatch, live)
    assert typed == [live] and conn.sent == []


def test_a_photo_alone_that_does_not_decode_is_refused_with_no_row_and_nothing_typed(
        temp_db, monkeypatch, tmp_path):
    """The real save drops a photo it cannot decode without a word: with no
    text and no file, nothing reached the agent."""
    import config
    from core.session import interactive_session
    from storage import database as task_store
    from ws import wire_events as wire

    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    (tmp_path / "agent" / "users" / "viewer" / "workspace").mkdir(parents=True)
    temp_db.create_chat("chat-pd", "user-admin", "agent")
    live = _FakeTerminal("chat-pd", "sid-pd", user_sub="user-admin")
    monkeypatch.setattr(interactive_session, "get", lambda _sid: live)
    conn = _bare_connection("chat-pd", "sid-pd", user_sub="user-admin", agent="agent")
    photo = "data:image/png;base64," + base64.b64encode(b"not a picture").decode()
    asyncio.run(conn._on_pty_attachments({
        "text": "[Current time: 2026-11-24 09:00 (Europe/Athens)]\n",
        "images": [{"name": "bad.png", "data": photo}]}))
    assert conn.sent == [{"type": "error", "message": wire.NOTHING_REACHED_THE_AGENT}]
    assert live.inputs == []
    assert [r for r in task_store.get_chat_messages("chat-pd") if r["role"] == "user"] == []
    # With words the rest still goes: the words are typed, the photo is not.
    asyncio.run(conn._on_pty_attachments({"text": "what is this", "images": [{"name": "bad.png", "data": photo}]}))
    assert len(live.inputs) == 1 and "what is this" in live.inputs[0].decode()


def test_a_photo_is_saved_and_typed_by_the_real_save_and_the_real_owner(temp_db, monkeypatch, tmp_path):
    """No stand-in for the save or the typing: the photo lands in the person's
    workspace, their row names it, and the terminal gets its path."""
    from PIL import Image

    import config
    from core.session import interactive_session
    from storage import database as task_store

    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    agent_dir = tmp_path / "agent"
    (agent_dir / "users" / "viewer" / "workspace").mkdir(parents=True)   # the person's own workspace
    temp_db.create_chat("chat-pr", "user-admin", "agent")
    live = _FakeTerminal("chat-pr", "sid-pr", user_sub="user-admin")
    monkeypatch.setattr(interactive_session, "get", lambda _sid: live)
    conn = _bare_connection("chat-pr", "sid-pr", user_sub="user-admin", agent="agent")
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (200, 30, 30)).save(buf, format="PNG")
    photo = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    asyncio.run(conn._on_pty_attachments({"text": "what is this", "images": [{"name": "red.png", "data": photo}]}))
    assert conn.sent == []
    person = [r for r in task_store.get_chat_messages("chat-pr") if r["role"] == "user"][-1]
    assert person["content"] == "what is this"
    saved = json.loads(person["event_data"])["images"][0]["path"]
    assert saved.startswith("users/viewer/workspace/uploads/photos/")
    assert (agent_dir / saved).is_file()
    typed = live.inputs[-1].decode()
    assert typed.startswith("\x1b[200~") and typed.endswith("\x1b[201~\r")
    assert "what is this" in typed and "/" + saved in typed


def test_a_photo_that_did_not_attach_is_said_on_the_terminal(temp_db, monkeypatch, tmp_path):
    """Words with a photo that does not decode: the words are typed, and the
    notice row follows the person's row before anything reaches the
    terminal, as the idle send says it."""
    import config
    from core.session import interactive_session
    from storage import database as task_store
    from ws import wire_events as wire

    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    (tmp_path / "agent" / "users" / "viewer" / "workspace").mkdir(parents=True)
    temp_db.create_chat("chat-pn", "user-admin", "agent")
    live = _FakeTerminal("chat-pn", "sid-pn", user_sub="user-admin")
    monkeypatch.setattr(interactive_session, "get", lambda _sid: live)
    conn = _bare_connection("chat-pn", "sid-pn", user_sub="user-admin", agent="agent")
    photo = "data:image/png;base64," + base64.b64encode(b"not a picture").decode()
    asyncio.run(conn._on_pty_attachments({"text": "what is this", "images": [{"name": "bad.png", "data": photo}]}))
    rows = task_store.get_chat_messages("chat-pn")
    assert [(r["role"], r["content"] or json.loads(r["event_data"])["message"]) for r in rows] == [
        ("user", "what is this"), ("event", wire.PHOTOS_NOT_ATTACHED_ONE)]
    assert conn.sent == [{**wire.photos_not_attached_block(1), "chat_id": "chat-pn"}]
    assert len(live.inputs) == 1 and "what is this" in live.inputs[0].decode()


def test_a_photo_that_did_not_attach_is_said_when_its_queued_message_is_typed(temp_db, monkeypatch):
    """A queued message that lost a photo, delivered into its author's own
    live terminal: the one row of the batch, then its notice, before
    anything reaches the terminal."""
    from core.events.input_queue import QueuedInput, TurnInput
    from core.session import interactive_session
    from storage import database as task_store
    from ws import wire_events as wire

    temp_db.create_chat("chat-pq", "user-admin", "agent")
    live = _FakeTerminal("chat-pq", "sid-pq", user_sub="user-admin")
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda _cid: live)
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda *a, **k: True)
    conn = _bare_connection("chat-pq", "sid-pq", user_sub="user-admin", agent="agent")

    async def _none(*_a, **_kw):
        return ""
    conn._deny_task_continue = conn._sender_refusal = _none
    conn._revalidate_session, conn._viewer_context = (lambda: True), (lambda: None)
    status, _why = asyncio.run(conn._deliver_queued("chat-pq", [QueuedInput(
        queue_id="q-pq", chat_id="chat-pq", author_sub="user-admin",
        item=TurnInput("this one", photos_dropped=1))]))
    assert status == "sent"
    rows = task_store.get_chat_messages("chat-pq")
    assert [(r["role"], r["content"] or json.loads(r["event_data"])["message"]) for r in rows] == [
        ("user", "this one"), ("event", wire.PHOTOS_NOT_ATTACHED_ONE)]
    assert len(live.inputs) == 1


# -- a whole message for a terminal whose computer is away ---------------------------------------

def _away_road(monkeypatch):
    """The chat's live terminal, its computer away: every road that types a
    person's message into it queues the message instead, and types nothing."""
    from types import SimpleNamespace

    from core.session import interactive_session
    live = _FakeTerminal("chat-aw", "sid-aw", user_sub="user-admin")
    live.waits_for_machine = True
    monkeypatch.setattr(interactive_session, "get", lambda _sid: live)
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda _cid, **_kw: live)
    conn = _bare_connection("chat-aw", "sid-aw", user_sub="user-admin", agent="agent")
    seen: dict = {"queued": [], "typed": []}

    async def prepare(text, images, files, **_kw):
        return SimpleNamespace(text=text, images=images, files=files)

    async def queue(cid, item, queue_id=None, *, waiting="", name_refusal=False):
        seen["queued"].append((cid, item.text, item.images, item.files, waiting))

    async def type_in(*a, **_kw):
        seen["typed"].append(a)

    async def may_drive(_isess):
        return True

    async def no_upload(*_a, **_kw):
        raise AssertionError("nothing is uploaded or typed while the computer is away")
    conn._prepare_turn_input, conn._queue_for_next_turn = prepare, queue
    conn._type_into_terminal, conn._may_drive_terminal = type_in, may_drive
    conn._process_attachments = no_upload
    return live, conn, seen


def test_a_composer_send_to_a_terminal_whose_computer_is_away_waits_in_the_chats_queue(temp_db, monkeypatch):
    from core.events import input_queue
    live, conn, seen = _away_road(monkeypatch)
    sent = "\x1b[200~[Current time: 2026-11-30 10:00 (Europe/Athens)]\nalso update the changelog\x1b[201~\r"
    asyncio.run(conn._on_pty_input({"composer": True, "data": base64.b64encode(sent.encode()).decode()}))
    assert seen["queued"] == [("chat-aw", "also update the changelog", [], [], input_queue.WAITING_RECONNECT)]
    assert live.inputs == [] and seen["typed"] == []


def test_a_send_with_photos_to_a_terminal_whose_computer_is_away_waits_in_the_chats_queue(temp_db, monkeypatch):
    from core.events import input_queue
    live, conn, seen = _away_road(monkeypatch)
    image, file = {"name": "a.png", "data": "eA=="}, {"path": "b.txt", "name": "b.txt"}
    asyncio.run(conn._on_pty_attachments({
        "text": "[Current time: 2026-11-30 10:00 (Europe/Athens)]\nlook at this",
        "images": [image], "files": [file]}))
    assert seen["queued"] == [("chat-aw", "look at this", [image], [file], input_queue.WAITING_RECONNECT)]
    assert seen["typed"] == []


def test_a_chat_frame_for_a_terminal_whose_computer_is_away_waits_in_the_chats_queue(temp_db, monkeypatch):
    from core.events import input_queue
    from ws.dashboard_chat_text import LIVE_TERMINAL_TYPED
    live, conn, seen = _away_road(monkeypatch)
    assert asyncio.run(conn._deliver_chat_to_live_interactive({"text": "hello again"})) == LIVE_TERMINAL_TYPED
    assert seen["queued"] == [("chat-aw", "hello again", [], [], input_queue.WAITING_RECONNECT)]
    assert seen["typed"] == []


@pytest.mark.parametrize("kind", ["_server_kick", "_artifact_framed"])
def test_a_kick_or_a_press_for_a_terminal_whose_computer_is_away_says_it_was_not_sent(
        temp_db, monkeypatch, kind):
    """A first message the platform kicks, or an app's press, has its row
    already, so it cannot wait in the chat's queue: the person gets the line
    the headless road says, and nothing is typed into a terminal whose
    computer is away."""
    from ws.dashboard_chat_text import LIVE_TERMINAL_TYPED
    live, conn, seen = _away_road(monkeypatch)
    lines: list[str] = []

    async def _line(cid):
        lines.append(cid)
    conn._send_reconnecting_line = _line
    msg = {"text": "the first message", kind: True}
    assert asyncio.run(conn._deliver_chat_to_live_interactive(msg)) == LIVE_TERMINAL_TYPED
    assert lines == ["chat-aw"] and seen["typed"] == [] and seen["queued"] == []


def _delivering(monkeypatch, chat_id: str, *, execution_mode: str = ""):
    """A socket whose queued message the delivery takes, its door open."""
    from storage import database as task_store
    task_store.create_chat(chat_id, "user-admin", "agent")
    if execution_mode:
        task_store.update_chat(chat_id, execution_mode=execution_mode)
    conn = _bare_connection(chat_id, "sid-dq", user_sub="user-admin", agent="agent")

    async def _may(*_a, **_kw):
        return ""
    conn._revalidate_session, conn._viewer_context = (lambda: True), (lambda: None)
    conn._closed_by_revalidation, conn._held_gate = False, False
    conn._deny_task_continue = conn._sender_refusal = _may
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda *a, **k: True)
    return conn


def _queued(chat_id: str, photo: dict | None = None):
    from core.events.input_queue import QueuedInput, TurnInput
    item = TurnInput("the message", chat_id=chat_id, image_meta=[photo] if photo else [])
    return QueuedInput(queue_id="q1", chat_id=chat_id, author_sub="user-admin", item=item)


def test_a_queued_message_for_a_returning_terminal_waits_for_the_look(temp_db, monkeypatch):
    from core.events import input_queue
    from core.session import interactive_session
    live = _FakeTerminal("chat-dq1", "sid-dq", user_sub="user-admin")
    live.waits_for_machine = True
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda _cid, **_kw: live)
    conn = _delivering(monkeypatch, "chat-dq1")
    typed: list = []

    async def type_in(*a, **_kw):
        typed.append(a)
    conn._type_into_terminal = type_in
    qi = _queued("chat-dq1")
    status, _why = asyncio.run(conn._deliver_queued("chat-dq1", [qi]))
    assert status == input_queue.DELIVERY_DEFERRED and qi.waiting == input_queue.WAITING_RECONNECT
    assert typed == []


def test_a_photo_sent_while_the_computer_is_away_reaches_it_before_the_line_goes_in(temp_db, monkeypatch):
    from core.session import interactive_session
    live = _FakeTerminal("chat-dq2", "sid-dq", user_sub="user-admin")
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda _cid, **_kw: live)
    conn = _delivering(monkeypatch, "chat-dq2")
    order: list[str] = []

    async def push(agent, batch, session_id):
        order.append(f"pushed {len(batch.image_meta)} to {session_id}")

    async def type_in(*a, **_kw):
        order.append("typed")
    conn._push_batch_attachments, conn._type_into_terminal = push, type_in
    asyncio.run(conn._deliver_queued("chat-dq2", [_queued("chat-dq2", {"path": "a.png"})]))
    assert order == ["pushed 1 to sid-dq", "typed"]


def test_a_queued_message_for_a_terminal_chat_whose_computer_is_away_starts_no_session(temp_db, monkeypatch):
    from core.events import input_queue
    from core.session import interactive_session
    from services.remote import away_day
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda _cid, **_kw: None)
    monkeypatch.setattr(away_day, "chat_away", lambda chat: object())
    conn = _delivering(monkeypatch, "chat-dq3", execution_mode="interactive")

    async def no_layer(*_a, **_kw):
        raise AssertionError("no session starts elsewhere for a terminal whose computer is away")
    conn._resolve_layer_for_chat_async = no_layer
    qi = _queued("chat-dq3")
    status, _why = asyncio.run(conn._deliver_queued("chat-dq3", [qi]))
    assert status == input_queue.DELIVERY_DEFERRED and qi.waiting == input_queue.WAITING_RECONNECT


def test_a_queued_message_of_a_person_who_lost_the_chat_goes_back_to_them(temp_db, monkeypatch):
    """The queue's door holds at its delivery for a terminal chat as for any:
    a person who may no longer open the chat has the message back on its
    card, never typed into the terminal when its computer returns."""
    from core.events import input_queue
    from core.session import interactive_session
    live = _FakeTerminal("chat-dq4", "sid-dq", user_sub="user-admin")
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda _cid, **_kw: live)
    conn = _delivering(monkeypatch, "chat-dq4")
    monkeypatch.setattr("core.session.visibility.can_access_chat", lambda *a, **k: False)
    typed: list = []

    async def type_in(*a, **_kw):
        typed.append(a)
    conn._type_into_terminal = type_in
    status, why = asyncio.run(conn._deliver_queued("chat-dq4", [_queued("chat-dq4")]))
    assert status == input_queue.DELIVERY_GATED and "no longer open" in why and typed == []
