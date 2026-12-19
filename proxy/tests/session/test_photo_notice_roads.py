"""A photo a send could not attach is said on every road a message takes
through the chat's queue: the notice row right after the message's own row,
and the person told after the message's own frame. The dashboard harness and
its fixtures are the queue's module's (``test_ws_dashboard_input_queue``)."""

import asyncio
import json

import pytest

import ws.dashboard  # noqa: F401  (resolves the dashboard↔dashboard_chat cycle)
from core.events import chat_writer, input_queue, stream_pump
from core.events.common_events import PRODUCER_DONE, TEXT, CommonEvent, TurnInput
from storage import database as task_store
from tests.fixtures.ws_dashboard_harness import (
    dashboard_connection,
    drain_startup,
    run_ws_scenario,
    session_cookie,
    warm_new_chat,
)
from tests.session.test_ws_dashboard_input_queue import (  # noqa: F401  (``_fresh_queue`` is a fixture)
    _fresh_queue,
    _setup,
    _start,
    _until,
    _wait_for,
)

_GONE_PHOTO = {"path": "users/admin/workspace/uploads/photos/gone.png", "name": "gone.png"}


def _notices(chat_id: str) -> list[tuple[str, str]]:
    """The person's rows and the photo notices, in the chat's order."""
    out = []
    for m in task_store.get_chat_messages(chat_id):
        if m["role"] == "user":
            out.append(("user", m["content"]))
        elif m.get("event_type") == "system" and "photos_not_attached" in (m["event_data"] or ""):
            out.append(("notice", json.loads(m["event_data"])["message"]))
    return out


def test_a_photo_that_did_not_attach_is_said_on_the_queues_roads(temp_db, monkeypatch):
    """A message sent while the agent works gets the notice row right after
    its own row when its turn takes it, and the person hears it after the
    message's bubble: a photo that did not reach the agent is said whichever
    road the message takes."""
    from ws import wire_events as wire
    layer, gate, slug = _setup(monkeypatch)

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await _start(ws, layer, slug)
            ws.client_send({"type": "chat", "text": "look", "chat_id": chat_id,
                            "queue_id": "q-busy", "images": [_GONE_PHOTO]})
            await _until(ws, "queued")
            gate.set()
            await _until(ws, "queue_sent")
            told = await _until(ws, "system")
            assert (told["subtype"], told["message"]) == ("photos_not_attached",
                                                          wire.PHOTOS_NOT_ATTACHED_ONE)
            await _until(ws, "done")
            await _wait_for(lambda: stream_pump._active_pumps.get(chat_id) is None)
            await chat_writer.drain(chat_id, timeout=5)
            assert _notices(chat_id) == [("user", "start"), ("user", "look"),
                                         ("notice", wire.PHOTOS_NOT_ATTACHED_ONE)]
    run_ws_scenario(scenario)


def test_a_photo_that_did_not_attach_is_said_when_a_fresh_send_takes_its_message(
        temp_db, monkeypatch):
    """A message left waiting with a photo it lost keeps the count through a
    reload of the chat's queue (a restart), and the fresh send that takes
    it writes the notice right after its row."""
    from ws import wire_events as wire
    layer, gate, slug = _setup(monkeypatch)
    gate.set()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            q = await input_queue.loaded(chat_id)
            await q.add("q-old", "user-admin", TurnInput("waiting", photos_dropped=1))
            input_queue._registry.clear()
            q = await input_queue.loaded(chat_id)
            assert [qi.item.photos_dropped for qi in q.items] == [1]
            ws.client_send({"type": "chat", "text": "fresh", "chat_id": chat_id})
            await _until(ws, "queue_sent")
            told = await _until(ws, "system")
            assert told["subtype"] == "photos_not_attached"
            await _until(ws, "done")
            await chat_writer.drain(chat_id, timeout=5)
            assert _notices(chat_id) == [("user", "waiting"),
                                         ("notice", wire.PHOTOS_NOT_ATTACHED_ONE),
                                         ("user", "fresh")]
    run_ws_scenario(scenario)


@pytest.mark.asyncio
async def test_a_photo_that_did_not_attach_is_said_after_a_steer(temp_db):
    """A message steered into the running turn: its notice row follows its
    row, inside the turn's blocks."""
    from core.events.stream_pump import ChatStreamPump
    from ws import wire_events as wire
    cid = "chat-steer-photo"
    temp_db.create_chat(cid, "user-admin", "agent-a", "default")
    events: asyncio.Queue = asyncio.Queue()
    pump = ChatStreamPump(chat_id=cid, session_id="sess-steer-photo",
                          producer=asyncio.get_running_loop().create_task(asyncio.sleep(3600)),
                          event_queue=events, perm_queue=None)
    stream_pump._active_pumps[cid] = pump
    qi = input_queue.QueuedInput(queue_id="q-p", chat_id=cid, author_sub="user-admin",
                                 item=TurnInput("this one", photos_dropped=2))
    await events.put(CommonEvent(type=TEXT, data={"content": "before "}))
    assert pump.record_steer(qi) is True
    await events.put(CommonEvent(type=TEXT, data={"content": "after"}))
    await events.put(CommonEvent(type=PRODUCER_DONE, data={}))
    try:
        pump.start()
        await asyncio.wait_for(pump._task, 5)
    finally:
        stream_pump._active_pumps.pop(cid, None)
        pump.producer.cancel()
    await chat_writer.drain(cid, timeout=5)
    assert [(m["role"], m["content"] or json.loads(m["event_data"] or "{}").get("message"))
            for m in task_store.get_chat_messages(cid)] == [
        ("assistant", "before "), ("user", "this one"),
        ("event", wire.PHOTOS_NOT_ATTACHED_MANY), ("assistant", "after")]
