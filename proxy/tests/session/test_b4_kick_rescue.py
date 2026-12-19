"""Server-kick rescue at WS close (ws/dashboard._extract_server_kicks).

A chat's server-owned first turn rides the per-connection notify queue; the
queue dies with the connection, so a kick waiting behind a streaming turn was
silently lost on refresh/blip ("my first message never got answered"). The
close handler now drains the queue through this helper and runs every rescued
kick headless. These tests lock the extraction semantics: only `_server_kick`
items are kept (in order), everything else is dropped, the queue ends empty.

The helper is async since 2026-09-04: the queue drain itself is still one
synchronous step, only the delegate-result parking writes await the DB
executor (storage/pg.py's event-loop rule).
"""

import asyncio

import pytest

from tests.fixtures.wake_defaults import bare
from ws.dashboard import _extract_server_kicks


def _kick(cid: str) -> dict:
    return {"type": "_server_kick", "chat_id": cid, "session_id": f"s-{cid}",
            "text": "hello", "images": [], "files": []}


@pytest.mark.asyncio
async def test_extracts_only_kicks_in_order():
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait({"type": "notification", "data": {}})
    q.put_nowait(_kick("c1"))
    q.put_nowait({"type": "bg_nudge", "chat_id": "x"})
    q.put_nowait(_kick("c2"))
    q.put_nowait("garbage-non-dict")

    kicks = await _extract_server_kicks(q)

    assert [k["chat_id"] for k in kicks] == ["c1", "c2"]
    assert all(k["type"] == "_server_kick" for k in kicks)
    assert q.empty()  # non-kick items dropped, exactly as a dead queue did


@pytest.mark.asyncio
async def test_empty_queue():
    q: asyncio.Queue = asyncio.Queue()
    assert await _extract_server_kicks(q) == []
    assert q.empty()


@pytest.mark.asyncio
async def test_kick_payload_preserved():
    q: asyncio.Queue = asyncio.Queue()
    payload = {"type": "_server_kick", "chat_id": "c9", "session_id": "s9",
               "text": "first prompt", "images": [{"x": 1}], "files": [{"f": 2}]}
    q.put_nowait(payload)
    kicks = await _extract_server_kicks(q)
    assert kicks == [payload]


def _result(cid: str) -> dict:
    return {"type": "task_result_prompt", "chat_id": cid,
            "result_prompt": "result!", "task_id": "t", "task_name": "n",
            "delegate_agent": "a", "output_text": "o", "status": "completed"}


@pytest.mark.asyncio
async def test_task_result_prompt_is_parked_off_loop(monkeypatch):
    """An undrained delegate result's wake is stored through the DB
    executor, never on the loop thread, and no row is written (the row is
    the send's transaction's); the wake names the closing socket's person
    at their role on the chat's agent, read there too."""
    import threading

    from auth import providers
    from storage import database as task_store

    loop_ident = threading.get_ident()
    seen: dict[str, object] = {}

    def _add(cid, role, text, **kw):
        seen["add_thread"] = threading.get_ident()
        seen["event_type"] = kw.get("event_type")
        return 1

    def _chat(cid):
        seen["chat_thread"] = threading.get_ident()
        return {"id": cid, "agent": "a1"}

    def _role(sub, agent, **kw):
        seen["role_thread"] = threading.get_ident()
        return "editor" if (sub, agent) == ("user-ann", "a1") else "viewer"

    def _park(cid, prompt, **kw):
        seen["park_thread"] = threading.get_ident()
        seen["park"] = (cid, prompt, kw)
        return True

    monkeypatch.setattr(task_store, "add_chat_message", _add)
    monkeypatch.setattr(task_store, "get_chat", _chat)
    monkeypatch.setattr(providers, "acting_role_of", _role)
    monkeypatch.setattr(task_store, "append_pending_delegate_wake", _park)

    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(_result("c1"))
    q.put_nowait(_kick("c2"))

    kicks = await _extract_server_kicks(q, kept_for=_as("user-ann"))

    assert [k["chat_id"] for k in kicks] == ["c2"]
    assert "event_type" not in seen
    assert seen["park"] == ("c1", "result!", {"person": "user-ann", "role": "editor", "by": ""})
    for key in ("chat_thread", "role_thread", "park_thread"):
        assert seen[key] != loop_ident, key


@pytest.mark.asyncio
async def test_a_parked_result_with_no_person_stores_none(monkeypatch):
    from storage import database as task_store
    parked: list = []
    monkeypatch.setattr(task_store, "add_chat_message", lambda *a, **kw: 1)
    monkeypatch.setattr(task_store, "append_pending_delegate_wake",
                        lambda cid, prompt, **kw: parked.append((cid, prompt, kw)) or True)
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(_result("c1"))
    assert await _extract_server_kicks(q) == []
    assert parked == [("c1", "result!", {"person": "", "role": "", "by": ""})]


@pytest.mark.asyncio
async def test_a_parked_result_is_stored_as_its_person(temp_db):
    """The stored record carries the person and their role on the agent, so
    the redelivery sweep runs the result as them."""
    from storage.identity import db_users
    temp_db.create_chat("c-ann", "agent::a1", "a1")
    db_users.add_user_agent("user-viewer", "a1", "editor", "user-admin")
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait(_result("c-ann"))
    await _extract_server_kicks(q, kept_for=_as("user-viewer"))
    assert bare(temp_db.claim_pending_wake_records("c-ann")) == [
        {"prompt": "result!", "person": "user-viewer", "role": "editor", "by": ""}]


@pytest.mark.asyncio
async def test_a_parked_result_puts_its_record_back_and_writes_no_row(temp_db):
    """The wake an undrained result carries was claimed from the store: it
    goes back as it was (its run, ``since`` and tries), and the close writes
    no row, which is the send's transaction's."""
    temp_db.create_chat("c-files", "user-ann", "a1")
    record = {"prompt": "result!", "person": "user-ann", "role": "editor", "by": "",
              "run_id": "run-r1", "since": "2026-11-20T08:00:00+00:00", "tries": 1}
    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait({**_result("c-files"), "run_id": "run-r1", "record": record})
    await _extract_server_kicks(q, kept_for=_as("user-viewer"))
    assert [m for m in temp_db.get_chat_messages("c-files") if m.get("event_type") == "delegate_result"] == []
    assert temp_db.claim_pending_wake_records("c-files") == [record]


def _as(person: str):
    async def _kept_for(item: dict) -> dict:
        return {"person": person, "by": "", "role": ""}
    return _kept_for


@pytest.mark.asyncio
async def test_a_closing_socket_parks_a_result_for_the_person_it_is_for(temp_db, monkeypatch):
    """A result routed through another person's socket on a shared chat is
    parked for the person its delivery named, never the socket's."""
    from storage.identity import db_users
    from ws.dashboard_chat_send import ChatSendMixin
    from ws.dashboard_chat_stream import ChatStreamMixin
    from ws.dashboard_server_events import ServerNotificationController
    temp_db.create_chat("c-pool", "agent::a1", "a1")
    db_users.add_user_agent("user-viewer", "a1", "editor", "user-admin")

    class _Socket(ServerNotificationController, ChatStreamMixin, ChatSendMixin):
        user_sub, agent_name = "user-admin", "a1"
        user = {"sub": "user-admin", "username": "admin"}

    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait({**_result("c-pool"), "wake_person": "user-viewer"})
    await _extract_server_kicks(q, kept_for=_Socket()._kept_item_for)
    assert [r["person"] for r in temp_db.claim_pending_wake_records("c-pool")] == ["user-viewer"]


@pytest.mark.asyncio
async def test_a_closing_socket_keeps_a_wake_of_nobody_with_its_creator_and_role(temp_db):
    """A result that names nobody keeps who created it and the role it runs
    at, so its creator's turn or the sweep still runs it."""
    from ws.dashboard_chat_send import ChatSendMixin
    from ws.dashboard_chat_stream import ChatStreamMixin
    from ws.dashboard_server_events import ServerNotificationController
    temp_db.create_chat("c-own", "agent::a1", "a1")

    class _Socket(ServerNotificationController, ChatStreamMixin, ChatSendMixin):
        user_sub, agent_name = "user-admin", "a1"
        user = {"sub": "user-admin", "username": "admin"}

    q: asyncio.Queue = asyncio.Queue()
    q.put_nowait({**_result("c-own"), "wake_person": "", "wake_by": "user-viewer",
                  "wake_role": "editor"})
    await _extract_server_kicks(q, kept_for=_Socket()._kept_item_for)
    assert bare(temp_db.claim_pending_wake_records("c-own")) == [
        {"prompt": "result!", "person": "", "role": "editor", "by": "user-viewer"}]


@pytest.mark.asyncio
async def test_a_prompt_that_names_nobody_is_kept_for_its_sessions_person_or_role(
        temp_db, monkeypatch):
    """A job's review with no person named is kept for the person the
    session's context names; on the agent's own session, at the role it was
    built with, so the sweep can still run it."""
    from auth.path_policy import SecurityContext
    from core.session import session_state
    from ws.dashboard_chat_send import ChatSendMixin
    from ws.dashboard_chat_stream import ChatStreamMixin
    from ws.dashboard_server_events import ServerNotificationController
    temp_db.create_chat("c-rev", "agent::a1", "a1")

    class _Socket(ServerNotificationController, ChatStreamMixin, ChatSendMixin):
        user_sub, agent_name = "user-admin", "a1"
        user = {"sub": "user-admin", "username": "admin"}

    for sid, username, kept in (
            ("s-own", "", {"person": "", "by": "", "role": "manager"}),
            ("s-viewer", "viewer", {"person": "user-viewer", "by": "", "role": ""})):
        monkeypatch.setitem(session_state._session_security, sid, SecurityContext(
            role="manager", username=username, agent="a1", is_admin_agent=False))
        if username:
            monkeypatch.setattr(temp_db, "get_user_sub_by_username",
                                lambda name: "user-viewer" if name == "viewer" else None)
        assert await _Socket()._wake_for({}, "c-rev", sid) == kept, sid
