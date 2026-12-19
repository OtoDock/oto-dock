"""A chat the agent works in as itself while a person's own turn has its
session: every door that keeps two people apart on a shared chat keeps them
apart there too (``visibility.judged``). While the session is the agent's own
round's, the doors read as on any lane, by role. The agent's shared chat, with
the same people, is the control.

Each test runs the three worlds: Mona, a manager, has the session; Eddie, an
editor, comes to the chat.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from tests.session import test_shared_chat_sender_recycle as shared

PERSONS = "a person's turn in the agent's lane"
ROUNDS = "the agent's own round in its lane"
CONTROL = "the agent's shared chat"
WORLDS = [PERSONS, ROUNDS, CONTROL]
#: Whether the world keeps Eddie apart from the session.
APART = {PERSONS: True, ROUNDS: False, CONTROL: True}


def _world(monkeypatch, kind: str):
    """The chat, its live session and Eddie's connection."""
    from auth.path_policy import SecurityContext
    from core.session.session_state import set_session_security
    from services.engines import subscription_pool as sp
    from storage import database as task_store
    from storage.pg import get_conn
    layer, slug, sid, cid = shared._setup(monkeypatch, shared_only=False)
    task_store.add_user_agent("user-viewer2", slug, "editor", "user-admin")
    shared.set_username("user-viewer2", "eddie")
    if kind != CONTROL:
        with get_conn() as conn:
            conn.execute("UPDATE chats SET origin = 'delegated' WHERE id = %s", (cid,))
        run_id = str(uuid.uuid4())
        task_store.create_run(run_id, f"t-{run_id}", slug, "delegate", None, "go", task_type="delegate",
                              scope="agent", created_by=slug)
        task_store.update_run(run_id, chat_id=cid, started_at="2026-11-26T05:00:00+00:00")
    person = kind != ROUNDS
    set_session_security(sid, SecurityContext(
        role="manager", username="manager" if person else "", agent=slug, is_admin_agent=False,
        display_name="Mona Manager" if person else ""))
    sp.bind_session(sid, "sub-m", layer="claude-code-cli", user_sub="user-manager" if person else "")
    eddie = shared._conn_class()("user-viewer2", "eddie", "editor", cid, slug, sid, layer)
    return SimpleNamespace(layer=layer, slug=slug, sid=sid, cid=cid, eddie=eddie)


@pytest.fixture
def ended():
    yield
    shared._end_turns()


@pytest.mark.parametrize("kind", WORLDS)
def test_a_message_is_never_steered_into_another_persons_turn(temp_db, monkeypatch, ended, kind):
    w = _world(monkeypatch, kind)
    pump = shared._running(w.cid, w.sid)
    assert asyncio.run(w.eddie._serves_me(pump)) is not APART[kind]


@pytest.mark.parametrize("kind", WORLDS)
def test_a_card_is_answered_by_the_turns_person_alone(temp_db, monkeypatch, ended, kind):
    from ws import dashboard_turn_lock
    w = _world(monkeypatch, kind)
    shared._running(w.cid, w.sid)
    assert bool(asyncio.run(dashboard_turn_lock.card_refusal(w.eddie, w.cid))) is APART[kind]


@pytest.mark.parametrize("kind", WORLDS)
def test_a_pick_or_a_compaction_never_reaches_another_persons_session(temp_db, monkeypatch, ended, kind):
    w = _world(monkeypatch, kind)
    assert asyncio.run(w.eddie._acts_for_another(w.sid)) is APART[kind]


@pytest.mark.parametrize("kind", WORLDS)
def test_a_typed_turn_carries_no_result_of_the_agents_own_work(temp_db, monkeypatch, ended, kind):
    """A result nobody typed, stored on the chat while the session lives:
    a person's turn never carries it, the agent's own round does."""
    from core.session import chat_rebuild
    w = _world(monkeypatch, kind)
    take = chat_rebuild.wake_taker(w.cid, w.sid)
    assert take({"prompt": "the agent's own result", "person": "", "role": "manager", "by": ""}) \
        is not APART[kind]


@pytest.mark.parametrize("kind", WORLDS)
def test_a_spoken_turn_never_runs_on_another_persons_session(temp_db, monkeypatch, ended, kind):
    from core.events import chat_steer
    from storage import database as task_store
    w = _world(monkeypatch, kind)
    hand = chat_steer.Hand(sub="user-viewer2", spoken=True)
    assert asyncio.run(chat_steer.serves(w.sid, task_store.get_chat(w.cid), hand)) is not APART[kind]


@pytest.mark.parametrize("kind", WORLDS)
def test_a_turn_never_rides_another_persons_session_that_came_back(temp_db, monkeypatch, ended, kind):
    from ws.dashboard_warmup_spawn import WarmupSpawn
    w = _world(monkeypatch, kind)
    assert asyncio.run(WarmupSpawn._may_ride(w.eddie, w.sid, w.cid)) is not APART[kind]


@pytest.mark.parametrize("order", ["the round first, then the person", "the person first, then the round"])
def test_the_rule_follows_whose_session_the_row_names(temp_db, monkeypatch, ended, order):
    """The agent's round and a person's turn take the chat's session in turn:
    the doors keep people apart while the person's is the one there."""
    from auth.path_policy import SecurityContext
    from core.session import visibility
    from core.session.session_state import set_session_security
    from storage import database as task_store
    w = _world(monkeypatch, PERSONS)
    sessions = [("", False), ("manager", True)]
    for username, apart in sessions if order.startswith("the round") else sessions[::-1]:
        set_session_security(w.sid, SecurityContext(role="manager", username=username, agent=w.slug,
                                                    is_admin_agent=False))
        assert visibility.judged(task_store.get_chat(w.cid)) is apart
        assert asyncio.run(w.eddie._acts_for_another(w.sid)) is apart
