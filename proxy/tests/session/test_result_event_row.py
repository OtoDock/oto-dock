"""A delegate result's row has one writer: its send's transaction
(``services/scheduler/delivery._do_deliver`` over ``db_tasks.report_sent``).

Whichever rung takes the wake (a terminal, the page's socket and its
handler, a running pump, the live session, a session started for it) or
none does, the delegating chat holds exactly one ``delegate_result`` row,
carrying the run's id, and no rung and no socket writes another.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core.session import interactive_session
from services.scheduler import delivery, shared
from storage import database as task_store
from tests.tasks._run_rows import owed_run
from ws.dashboard_server_events import ServerNotificationController

AGENT = "pa"


def _rows(chat_id: str) -> list[dict]:
    return [json.loads(m["event_data"]) for m in task_store.get_chat_messages(chat_id)
            if m.get("event_type") == "delegate_result"]


@contextmanager
def _alive_session(sid):
    from core.layers.direct import session as _direct
    _direct._direct_sessions[sid] = SimpleNamespace(mcp_manager=None)
    try:
        yield
    finally:
        _direct._direct_sessions.pop(sid, None)


class _Terminal:
    def __init__(self, chat_id: str):
        self.session_id, self.chat_id, self.alive = f"s-{chat_id}", chat_id, True
        self.created_at = time.monotonic()
        self.payer = None

    def queue_prompt(self, text, source, **context):
        return True


class _Socket(ServerNotificationController):
    """The page's socket: it runs the result's turn on the chat it shows."""

    user_sub = "user-admin"
    layer = object()

    def __init__(self, chat_id: str):
        self.chat_id, self.session_id = chat_id, f"s-{chat_id}"
        self.sent: list[dict] = []

    async def _send(self, data: dict):
        self.sent.append(data)

    async def _run_server_turn(self, prompt, **target):
        return object()


async def _none(*a, **k):
    return None


async def _echo(*a, **k):
    return ""


@pytest.mark.parametrize("rung", ["pty", "ws", "pump", "persistent", "oneshot", "none"])
def test_every_rung_leaves_one_row_with_its_run(temp_db, monkeypatch, rung):
    from core.config import spender
    from core.session import session_state
    chat_id = f"c-row-{rung}"
    sid = f"s-{chat_id}"
    task_store.create_chat(chat_id, "user-admin", AGENT)
    task_store.update_chat(chat_id, session_id=sid)
    task = shared.TaskDefinition(id=f"dyn-{rung}", name="lane", agent="worker", prompt="p")
    run_id = owed_run(task)
    monkeypatch.setattr(delivery, "_deliver_via_persistent", _echo if rung == "persistent" else _none)
    monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _echo if rung == "persistent" else _none)
    monkeypatch.setattr(delivery, "_deliver_via_oneshot", _echo if rung == "oneshot" else _none)
    if rung == "pty":
        monkeypatch.setattr(spender, "serves_lane", lambda *a, **k: True)
        monkeypatch.setitem(interactive_session._sessions, sid, _Terminal(chat_id))
    if rung == "pump":
        monkeypatch.setattr(session_state, "queue_pump_prompt", lambda cid, text, system=False: True)
    queue: asyncio.Queue = asyncio.Queue()
    if rung == "ws":
        monkeypatch.setitem(session_state._dashboard_notify_queues, sid, queue)

    async def _scene():
        with _alive_session(sid) if rung == "ws" else _nothing():
            await delivery._do_deliver(sid, AGENT, "report: done", task, chat_id=chat_id,
                                       output_text="done", run_id=run_id)
        socket = _Socket(chat_id)
        while not queue.empty():
            await socket._handle_server_notification(queue.get_nowait())
        return socket
    socket = asyncio.run(_scene())
    rows = _rows(chat_id)
    assert len(rows) == 1 and rows[0]["run_id"] == run_id, rung
    if rung == "ws":
        # The socket forwarded the send's card, and wrote and sent nothing more.
        assert [f["type"] for f in socket.sent] == ["delegate_result"]
    if rung == "none":
        (back,) = task_store.claim_pending_wake_records(chat_id)
        assert back["run_id"] == run_id


@contextmanager
def _nothing():
    yield
