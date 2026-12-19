"""A fresh start for a woken chat whose turn did not take it after all
(``wake_fresh.run_echo``): the chat goes back to what it named, and the
card that said it continued on a fresh session goes with it, so the turn
that does start it writes the only one."""

from __future__ import annotations

import asyncio
import json

import pytest

from core.events import input_queue
from core.session import dead_session, history_seed
from services.scheduler import lanes, wake_fresh
from storage import database as task_store
from ws import wire_events as wire

_SID = "11111111-2222-3333-4444-555555555555"


class _Layer:
    def __init__(self):
        self.closed: list[str] = []

    async def prepare_resume(self, sid):
        return None

    async def close_session(self, sid):
        self.closed.append(sid)


def _cards(chat_id: str) -> list[dict]:
    out = []
    for row in task_store.get_chat_messages(chat_id):
        block = json.loads(row.get("event_data") or "{}") if row.get("event_data") else {}
        if row["role"] == "event" and block.get("subtype") == wire.SUBTYPE_SESSION_RESEEDED:
            out.append(block)
    return out


@pytest.fixture
def chat(temp_db):
    from storage.agents import agent_store
    agent_store.create_agent("pa", "PA", collaborative=True, default_scope="user")
    task_store.create_chat("chat-c1", "user-1", "pa")
    task_store.update_chat("chat-c1", session_id=_SID)
    task_store.add_chat_message("chat-c1", "user", "plan the launch")
    task_store.add_chat_message("chat-c1", "assistant", "here is the plan")
    yield "chat-c1"
    input_queue._registry.pop("chat-c1", None)


def _echo(monkeypatch, out):
    ran: list[str] = []

    async def _turn(layer, session_id, chat_id, agent, prompt, *, person="", claim=None, **kw):
        input_queue.get(chat_id).release(claim)
        ran.append(prompt)
        return out
    monkeypatch.setattr(lanes, "_run_echo_turn_pumped", _turn)
    return ran


def _wake(chat_id: str, new_sid: str):
    return asyncio.run(wake_fresh.run_echo(
        _Layer(), new_sid, dead_session.Settled(_SID, dead_session.Outcome.FRESH), chat_id, "pa",
        "THE WAKE", person=""))


@pytest.mark.parametrize("seed", ["", "moved:move-1"])
def test_a_fresh_wake_its_turn_did_not_take_leaves_no_card(chat, monkeypatch, seed):
    if seed:
        task_store.update_chat(chat, session_id=_SID, pending_history_seed=seed)
    ran = _echo(monkeypatch, None)
    assert _wake(chat, "new-sid-c1") is None
    assert len(ran) == 1 and "plan the launch" in ran[0]
    assert _cards(chat) == []
    row = task_store.get_chat(chat)
    assert row["session_id"] == _SID and (row["pending_history_seed"] or "") == seed


def test_the_turn_that_takes_it_writes_the_one_card(chat, monkeypatch):
    _echo(monkeypatch, None)
    assert _wake(chat, "new-sid-c2") is None
    _echo(monkeypatch, "")
    assert _wake(chat, "new-sid-c3") == ""
    assert len(_cards(chat)) == 1
    assert task_store.get_chat(chat)["session_id"] == "new-sid-c3"


def test_a_card_taken_back_leaves_every_other_row(chat):
    task_store.update_chat(chat, pending_history_seed=wire.SEED_RESUME_FAILED)
    prompt, card = history_seed.consume_pending_seed_card(chat, "next")
    assert prompt.endswith("next") and card
    task_store.add_chat_message(chat, "assistant", "a later row")
    history_seed.take_back_card(chat, card)
    assert _cards(chat) == []
    assert [r["content"] for r in task_store.get_chat_messages(chat)] == [
        "plan the launch", "here is the plan", "a later row"]
    assert history_seed.consume_pending_seed_card(chat, "again") == ("again", 0)
