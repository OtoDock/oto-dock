"""A person's text meets the door of new work (``core/work_gate``) wherever it
enters the dashboard socket: a new chat's first message, a message into a chat
with no live session, a message into a live chat, and the server's own kick
of a warmup's text. On a full disk each is refused before a row is written or
a session is started; a warmup with no text still starts its session. On a
hosted install a paused agent's chat refuses each with the pause's sentence,
the kick of a message its warmup admitted included, whose card keeps it.

Run: cd proxy && venv/bin/pytest tests/session/test_warmup_disk.py -v
"""

import asyncio

import pytest

import ws.dashboard  # noqa: F401  (resolves the dashboard↔dashboard_chat cycle)
from core import work_gate
from storage import database as task_store
from storage.files import disk_floor
from tests.fixtures.ws_dashboard_harness import (
    dashboard_connection,
    drain_startup,
    run_ws_scenario,
    session_cookie,
    warm_new_chat,
)
from tests.session.test_ws_dashboard_input_queue import (
    _cards,
    _fresh_queue,  # noqa: F401  (the module's autouse fixture: a fresh queue registry per test)
    _rows,
    _setup,
    _start,
    _TurnEndHold,
    _until,
    _wait_for,
)
from ws import wire_events as wire


@pytest.fixture
def disk(monkeypatch):
    """Whether the disk is full, as a test sets it, and how often it was asked."""
    state = {"full": False, "asked": 0}

    def full(now=None):
        state["asked"] += 1
        return state["full"](state["asked"]) if callable(state["full"]) else state["full"]
    monkeypatch.setattr(disk_floor, "full", full)
    return state


def _chats(slug: str) -> set[str]:
    return {c["id"] for c in task_store.list_chats("user-admin", agent=slug, limit=50)}


def test_a_new_chats_first_message_meets_the_door(temp_db, monkeypatch, disk):
    layer, gate, slug = _setup(monkeypatch)
    gate.set()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            before = _chats(slug)
            disk["full"] = True
            ws.client_send({"type": "warmup", "agent": slug, "text": "hello", "queue_id": "q-new"})
            error = await _until(ws, "error")
            assert (error["message"], error["queue_id"]) == (work_gate.DISK_FULL, "q-new")
            assert _chats(slug) == before
            assert layer.started == [] and layer.messages == []
        # A warmup with no text starts its session: it carries no work.
        async with dashboard_connection(session_cookie()) as tab:
            await drain_startup(tab)
            chat_id, _sid = await warm_new_chat(tab, layer, slug)
            assert chat_id not in before and layer.messages == []
    run_ws_scenario(scenario)


def test_a_cold_send_into_a_chat_meets_the_door(temp_db, monkeypatch, disk):
    layer, gate, slug = _setup(monkeypatch)
    gate.set()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
        rows = _rows(chat_id)
        disk["full"] = True
        async with dashboard_connection(session_cookie()) as tab:
            await drain_startup(tab)
            tab.client_send({"type": "warmup", "agent": slug, "chat_id": chat_id,
                             "text": "sent cold", "queue_id": "q-cold"})
            error = await _until(tab, "error")
            assert (error["message"], error["queue_id"]) == (work_gate.DISK_FULL, "q-cold")
            await asyncio.sleep(0.1)
            assert _rows(chat_id) == rows and layer.messages == []
            assert task_store.list_chat_input_queue(chat_id) == []
    run_ws_scenario(scenario)


def test_a_message_into_a_live_chat_meets_the_door_and_goes_once_there_is_room(temp_db, monkeypatch, disk):
    layer, gate, slug = _setup(monkeypatch)
    gate.set()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            disk["full"] = True
            ws.client_send({"type": "chat", "text": "named", "chat_id": chat_id, "queue_id": "q-live"})
            error = await _until(ws, "error")
            assert (error["message"], error["queue_id"], error["chat_id"]) == (
                work_gate.DISK_FULL, "q-live", chat_id)
            ws.client_send({"type": "chat", "text": "bare", "chat_id": chat_id})
            assert (await _until(ws, "error"))["message"] == work_gate.DISK_FULL
            assert (await _until(ws, wire.DONE))["chat_id"] == chat_id
            assert layer.messages == [] and task_store.list_chat_input_queue(chat_id) == []
            disk["full"] = False
            ws.client_send({"type": "chat", "text": "with room", "chat_id": chat_id})
            await _wait_for(lambda: len(layer.messages) == 1)
            assert layer.messages[0][1] == "with room"
    run_ws_scenario(scenario)


def test_the_servers_kick_of_a_message_its_warmup_admitted_goes_on(temp_db, monkeypatch, disk):
    """The disk fills between the warmup's door and its first turn's kick:
    the kick is the message the door admitted, work under way, and its
    reply starts."""
    layer, gate, slug = _setup(monkeypatch)
    gate.set()
    disk["full"] = lambda asked: asked > 1

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            ws.client_send({"type": "warmup", "agent": slug, "text": "first"})
            await _wait_for(lambda: any("first" in p for _s, p, _k in layer.messages), timeout=8)
            assert disk["asked"] == 1, "the kick asks nothing"
    run_ws_scenario(scenario)


def test_the_headless_kick_of_a_message_its_warmup_admitted_goes_on(temp_db, monkeypatch, disk):
    """The same rule when nobody views the chat: a cold send, a switch to a
    new chat while it gets ready, the disk full meanwhile. The first turn
    runs headless."""
    layer, gate, slug = _setup(monkeypatch)
    gate.set()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            layer.start_gate = asyncio.Event()
            ws.client_send({"type": "warmup", "agent": slug, "text": "first"})
            first_cid = (await _until(ws, "warmup_started"))["chat_id"]
            disk["full"] = True
            ws.client_send({"type": "warmup", "agent": slug})
            assert (await _until(ws, "warmup_started"))["chat_id"] != first_cid
            layer.start_gate.set()
            await _wait_for(lambda: any("first" in p for _s, p, _k in layer.messages), timeout=8)
    run_ws_scenario(scenario)


def test_a_message_that_would_wait_behind_a_first_turn_meets_the_door(temp_db, monkeypatch, disk):
    """The chat is still getting ready (its first turn not started): a
    second message on a full disk is refused and waits in no queue."""
    layer, gate, slug = _setup(monkeypatch)
    gate.set()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            layer.start_gate = asyncio.Event()
            ws.client_send({"type": "warmup", "agent": slug, "text": "first"})
            chat_id = (await _until(ws, "warmup_started"))["chat_id"]
            disk["full"] = True
            ws.client_send({"type": "chat", "text": "second", "chat_id": chat_id,
                            "queue_id": "q-2", "queue_only": True})
            error = await _until(ws, "error")
            assert (error["message"], error["queue_id"]) == (work_gate.DISK_FULL, "q-2")
            assert task_store.list_chat_input_queue(chat_id) == []
            layer.start_gate.set()
            await _wait_for(lambda: any("first" in p for _s, p, _k in layer.messages), timeout=8)
            assert not any("second" in p for _s, p, _k in layer.messages)
    run_ws_scenario(scenario)


def test_a_queued_message_refused_at_its_turn_keeps_the_disks_sentence(temp_db, monkeypatch, disk):
    """A message queued behind a turn, the disk full when that turn ends:
    it goes back with the undelivered card, and the card says why."""
    from core.events import stream_pump
    layer, gate, slug = _setup(monkeypatch)

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await _start(ws, layer, slug)
            hold = _TurnEndHold(stream_pump._active_pumps[chat_id])
            gate.set()
            await hold.entered.wait()
            ws.client_send({"type": "chat", "text": "after the disk filled", "chat_id": chat_id})
            await _until(ws, "queued")
            disk["full"] = True
            hold.release.set()
            await _wait_for(lambda: _cards(chat_id) != [])
            assert [(c["message"], c.get("why")) for c in _cards(chat_id)] == [
                ("after the disk filled", work_gate.DISK_FULL)]
            assert [m[1] for m in layer.messages] == ["start"]
            assert task_store.list_chat_input_queue(chat_id) == []
    run_ws_scenario(scenario)


@pytest.fixture
def pause(monkeypatch):
    """Pauses an agent on the plan: on a hosted install, or with ``hosted``
    False a self-hosted one whose rows carry the pause (an install moved from
    the cloud), where it answers nothing."""
    import config
    from storage.agents import agent_store

    def _pause(slug: str, *, hosted: bool = True) -> None:
        monkeypatch.setattr(config, "OTODOCK_CLOUD", hosted)
        with agent_store._paused_lock:
            agent_store.store_paused({slug})
    yield _pause
    with agent_store._paused_lock:
        agent_store.store_paused(())


def test_a_message_to_a_paused_agents_live_chat_meets_the_pause(temp_db, monkeypatch, pause):
    """The chat's session still lives: a message is refused with the pause's
    sentence and nothing reaches it. Self-hosted, the same message goes."""
    from auth import license
    layer, gate, slug = _setup(monkeypatch)
    gate.set()

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, _sid = await warm_new_chat(ws, layer, slug)
            pause(slug, hosted=False)
            ws.client_send({"type": "chat", "text": "self-hosted", "chat_id": chat_id})
            await _until(ws, wire.DONE)
            assert [m[1] for m in layer.messages] == ["self-hosted"]
            pause(slug)
            ws.client_send({"type": "chat", "text": "named", "chat_id": chat_id, "queue_id": "q-p"})
            error = await _until(ws, "error")
            assert (error["message"], error["queue_id"], error["chat_id"]) == (
                license.AGENT_PAUSED, "q-p", chat_id)
            await asyncio.sleep(0.1)
            assert [m[1] for m in layer.messages] == ["self-hosted"]
            assert task_store.list_chat_input_queue(chat_id) == []
    run_ws_scenario(scenario)


def _paused_at_the_kick(monkeypatch, pause, slug: str, hosted: list[bool]) -> None:
    """The agent is paused once its session started, right before the
    server's kick of the warmup's message runs (viewed or headless)."""
    from ws.dashboard_chat_send import ChatSendMixin
    from ws.dashboard_server_events import ServerNotificationController
    viewed, headless = ChatSendMixin._handle_chat, ServerNotificationController._run_kick_headless_turn

    async def _viewed(self, msg):
        if msg.get("_server_kick"):
            pause(slug, hosted=hosted[0])
        return await viewed(self, msg)

    async def _headless(self, *a, **k):
        pause(slug, hosted=hosted[0])
        return await headless(self, *a, **k)
    monkeypatch.setattr(ChatSendMixin, "_handle_chat", _viewed)
    monkeypatch.setattr(ServerNotificationController, "_run_kick_headless_turn", _headless)


def test_the_kick_of_a_message_its_warmup_admitted_keeps_the_pause_on_its_card(temp_db, monkeypatch, pause):
    """The agent is paused between the warmup's door and its first turn's
    kick: no turn starts, the card under the message says why, and ``done``
    ends the chat's wait. Self-hosted, the kick goes on."""
    from auth import license
    layer, gate, slug = _setup(monkeypatch)
    gate.set()
    hosted_now = [False]
    _paused_at_the_kick(monkeypatch, pause, slug, hosted_now)

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            for hosted, text in ((False, "on a self-hosted install"), (True, "while paused")):
                hosted_now[0] = hosted
                ws.client_send({"type": "warmup", "agent": slug, "text": text})
                chat_id = (await _until(ws, "warmup_started"))["chat_id"]
                if not hosted:
                    await _wait_for(lambda t=text: any(t in p for _s, p, _k in layer.messages), timeout=8)
                    await _until(ws, wire.DONE)
                    assert _cards(chat_id) == []
                    continue
                assert (await _until(ws, wire.DONE, timeout=8))["chat_id"] == chat_id
                assert [(c["message"], c.get("why")) for c in _cards(chat_id)] == [
                    ("while paused", license.AGENT_PAUSED)]
                assert not any("while paused" in p for _s, p, _k in layer.messages)
    run_ws_scenario(scenario)


@pytest.mark.parametrize("hosted", [True, False], ids=["hosted", "self-hosted"])
def test_the_headless_kick_keeps_the_pause_on_its_card(temp_db, monkeypatch, pause, hosted):
    """Nobody views the chat when its kick comes, the agent paused meanwhile:
    the headless kick starts no turn and leaves the same card. Self-hosted,
    it runs."""
    from auth import license
    layer, gate, slug = _setup(monkeypatch)
    gate.set()
    _paused_at_the_kick(monkeypatch, pause, slug, [hosted])

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            layer.start_gate = asyncio.Event()
            ws.client_send({"type": "warmup", "agent": slug, "text": "first"})
            first_cid = (await _until(ws, "warmup_started"))["chat_id"]
            ws.client_send({"type": "warmup", "agent": slug})
            assert (await _until(ws, "warmup_started"))["chat_id"] != first_cid
            layer.start_gate.set()
            if not hosted:
                await _wait_for(lambda: any("first" in p for _s, p, _k in layer.messages), timeout=8)
                assert _cards(first_cid) == []
                return
            await _wait_for(lambda: _cards(first_cid) != [], timeout=8)
            assert [(c["message"], c.get("why")) for c in _cards(first_cid)] == [
                ("first", license.AGENT_PAUSED)]
            assert not any("first" in p for _s, p, _k in layer.messages)
    run_ws_scenario(scenario)
