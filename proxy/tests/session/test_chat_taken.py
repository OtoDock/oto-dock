"""Who holds a chat right now, at every door that asks.

A chat is held by a turn that runs or starts there (``turn_holder.live``), and
by more: a claim that starts no turn, a warm-up, a message that waits, a
terminal, its deletion. Which of them count differs from door to door, on
purpose: a key joins nobody's queue, a move's own resume must not give way to
itself, a lane's idle terminal is quiet. Each door names its own to
``turn_holder.taken``.

``HOLDS`` is that decision written down: each fact, and the doors it holds
shut. Every cell is read, the blank ones too.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from types import SimpleNamespace

import pytest

from core.events import input_queue, stream_pump
from core.session import (
    interactive_session,
    key_rows,
    session_delivery,
    session_state,
    warmup_registry,
)
from tests import _session_doors as doors

SID = "sid-taken"
PERSON = "local:taken-ana"


class _Terminal:
    """A live terminal and what it is doing."""

    def __init__(self, chat_id, session_id=SID, **doing):
        self.chat_id, self.session_id = chat_id, session_id
        self.alive, self.created_at, self.target = True, time.time(), "m-stand-in"
        self.turn_open = self._turn_open = doing.get("turn_open", False)
        self.question_parked = doing.get("question_parked", False)
        self.submit_settling = doing.get("submit_settling", False)
        self._background_reported = doing.get("background", False)
        self._prompt_queue = list(doing.get("prompts", ()))
        self.idle_seconds, self.token_expires_at = 0.0, time.time() + 86400
        self.closing = self.has_viewer = self.otodock_attached = False


# -- the facts -------------------------------------------------------------------------

@contextlib.contextmanager
def _pump(mp, row, *, done):
    mp.setitem(stream_pump._active_pumps, row["id"], SimpleNamespace(
        is_done=done, session_id=SID, chat_id=row["id"], source_type="chat", message_queue=[],
        _permission_active=None))
    yield


@contextlib.contextmanager
def _oneshot(mp, row):
    mp.setitem(session_delivery._oneshot_inflight, row["id"], asyncio.Event())
    yield


@contextlib.contextmanager
def _card(mp, row):
    mp.setitem(session_state._session_permission_requests, SID, {"req-taken"})
    mp.setitem(session_state._permission_events, "req-taken", asyncio.Event())
    yield


@contextlib.contextmanager
def _delivering(mp, row):
    with session_delivery.delivering(row["id"], PERSON):
        yield


@contextlib.contextmanager
def _first(mp, row):
    mp.setitem(input_queue._first_turns, row["id"], (time.monotonic(), PERSON))
    yield


@contextlib.contextmanager
def _key(mp, row):
    # Another task's key turn: its own context variable is not this one's.
    mp.setitem(key_rows._in_flight, row["id"], "req-key")
    mp.setitem(key_rows._in_flight_person, row["id"], PERSON)
    yield


@contextlib.contextmanager
def _limit(mp, row):
    from services.engines import pool_limits
    mp.setattr(pool_limits, "limit_waiter_person", lambda cid: PERSON if cid == row["id"] else None)
    yield


@contextlib.contextmanager
def _claim(mp, row, *, person=None):
    q = input_queue.get(row["id"])
    claim = q.try_claim(person)
    assert claim is not None
    try:
        yield
    finally:
        q.release(claim, rearm=False)


@contextlib.contextmanager
def _warming(mp, row, *, message=False):
    mp.setitem(warmup_registry._inflight, row["id"], warmup_registry.InflightWarmup(
        chat_id=row["id"], user_sub=PERSON, agent=doors.AGENT, prompt_for=PERSON if message else ""))
    yield


@contextlib.contextmanager
def _waiting(mp, row, *, deliverable=True):
    """A message in the chat's queue; ``deliverable``: its author has a
    connection a delivery runs it as."""
    q = input_queue.get(row["id"])
    q.items.append(input_queue.QueuedInput(
        queue_id="q1", chat_id=row["id"], author_sub=PERSON,
        item=input_queue.TurnInput("later", chat_id=row["id"]),
        conn=SimpleNamespace(_closed_by_revalidation=False) if deliverable else None))
    try:
        yield
    finally:
        q.items.clear()


@contextlib.contextmanager
def _terminal(mp, row, *, chat_id=None, **doing):
    mp.setitem(interactive_session._sessions, SID, _Terminal(chat_id or row["id"], **doing))
    if doing.get("background"):
        mp.setitem(session_state._session_hook_activity, SID, time.monotonic())
    yield


@contextlib.contextmanager
def _deleting(mp, row):
    mp.setitem(input_queue._deleting, row["id"], math.inf)
    yield


@contextlib.contextmanager
def _nothing(mp, row):
    yield


FACTS = {
    "nothing": _nothing,
    "a pump that runs": lambda mp, row: _pump(mp, row, done=False),
    "a pump that is done": lambda mp, row: _pump(mp, row, done=True),
    "a one-shot": _oneshot,
    "a card": _card,
    "a delivery bringing a turn up": _delivering,
    "a first turn held": _first,
    "a key's turn": _key,
    "a continuation after a limit": _limit,
    "a claim": _claim,
    "a claim for a person's turn": lambda mp, row: _claim(mp, row, person=PERSON),
    "a warm-up": _warming,
    "a warm-up with a message": lambda mp, row: _warming(mp, row, message=True),
    "a message that waits": _waiting,
    "a message no connection can deliver": lambda mp, row: _waiting(mp, row, deliverable=False),
    "an idle terminal": _terminal,
    "a terminal's turn": lambda mp, row: _terminal(mp, row, turn_open=True),
    "a terminal's question": lambda mp, row: _terminal(mp, row, question_parked=True),
    "a message just sent in a terminal": lambda mp, row: _terminal(mp, row, submit_settling=True),
    "a terminal's background work": lambda mp, row: _terminal(mp, row, background=True),
    "a terminal's waiting prompt": lambda mp, row: _terminal(mp, row, prompts=[{"text": "x"}]),
    "another chat's terminal under the id": lambda mp, row: _terminal(mp, row, chat_id="chat-other"),
    "its deletion": _deleting,
}


# -- the doors --------------------------------------------------------------------------

def _live(row, mp):
    from core.session import turn_holder
    return turn_holder.live(row) is not None


def _key_taken(row, mp):
    from api.public import key_turns
    return key_turns._taken(row)


def _move(row, mp):
    from services.remote import chat_move
    return chat_move.open_turn(row)


def _move_resume(row, mp):
    from services.remote import chat_move
    return chat_move._turn_holds_chat(row["id"])


def _person_took(row, mp):
    from services.remote import chat_move
    return chat_move._person_took_chat(row["id"])


def _wake(row, mp):
    from services.scheduler import wake_session
    return wake_session._wake_superseded(SID, row["id"])


def _oneshot_blocked(row, mp):
    return session_delivery._oneshot_blocked(SID, row["id"])


def _cold_send(row, mp):
    from ws.dashboard_warmup import WarmupController
    return WarmupController._chat_in_progress(row)


async def _lane_busy(row, mp):
    from services.scheduler import lanes
    return await lanes.lane_busy(row["id"])


async def _lane_quiet(row, mp):
    """A lane's collection waits: the gate at its ceiling tells a busy lane."""
    from services.scheduler import lanes
    mp.setattr(lanes, "_lane_turn_wedged", lambda cid: False)
    try:
        await lanes._await_lane_quiescence(row["id"], ceiling_seconds=0.0, ends_at_ceiling=True)
    except lanes.LaneNotStarted:
        return True
    return False


async def _delete(row, mp):
    from fastapi import HTTPException

    from api.agents import chats
    from services.agents import chat_removal

    async def _removed(_chat, **_kw):
        return True
    mp.setattr(chat_removal, "remove_chat", _removed)
    mp.setattr(chats, "_mutable_chat", lambda u, cid, verb: row)
    user = SimpleNamespace(sub=doors.OWNER, acting_sub=doors.OWNER, acting_role=lambda agent: "admin")
    mp.setattr(chats, "require_auth", lambda u: u)
    try:
        await chats.delete_chat(row["id"], user=user)
    except HTTPException as e:
        assert e.status_code == 409
        return True
    return False


def _switch_past_its_checks(mp) -> None:
    """The switch's checks of the engine and the model pass: what holds the
    chat is asked once they did (``dashboard_turn_lock.switch_hold``)."""
    from core.config import spender
    from services.engines import engine_resolution
    from storage.agents import agent_store
    from storage.billing import subscription_store
    mp.setattr("core.session.visibility.drive_refusal", lambda *a, **k: "")
    mp.setattr(agent_store, "_get_execution_paths", lambda rec: ["claude-code-cli", "codex-cli"])
    mp.setattr(spender, "can_run", lambda *a, **k: True)
    mp.setattr(subscription_store, "list_models", lambda *a, **k: [{"model_id": "m", "enabled": True}])
    mp.setattr(engine_resolution, "model_allowed_on", lambda *a, **k: True)


class _SwitchGoesOn(Exception):
    pass


async def _switch_engine(row, mp):
    """The engine switch's refusals once its checks passed, before it closes
    anything: what holds the chat."""
    from ws import dashboard_turn_lock

    async def _closes(_chat):
        raise _SwitchGoesOn
    conn = doors.socket(None, chat_id=row["id"], session_id=None)
    _switch_past_its_checks(mp)
    mp.setattr(dashboard_turn_lock, "close_for_switch", _closes)
    try:
        await conn._handle_switch_engine({"execution_path": "codex-cli", "model": "m"})
    except _SwitchGoesOn:
        return False
    return any(f.get("type") == "switch_engine_denied" for f in conn.sent)


def _history_sweep(row, mp):
    """The deletion of old chats, which reads the live pumps and sessions in one go."""
    from services.infra import history_retention
    return bool(history_retention._registry_busy([row]))


DOORS = {
    "turn": _live,
    "key": _key_taken,
    "move": _move,
    "move's resume": _move_resume,
    "person took it": _person_took,
    "wake": _wake,
    "one-shot": _oneshot_blocked,
    "cold send": _cold_send,
    "follow-up": _lane_busy,
    "lane's collection": _lane_quiet,
    "delete": _delete,
    "engine switch": _switch_engine,
    "history sweep": _history_sweep,
}


def test_a_switch_that_meets_a_starter_says_the_chat_is_getting_ready(world, monkeypatch):
    """The sentence of a warm-up for each starter, and a running turn's own
    for a turn, whatever else holds the chat."""
    async def said(*facts):
        row = doors.chat_row(session_id=SID)
        with monkeypatch.context() as mp, contextlib.ExitStack() as held:
            for fact in facts:
                held.enter_context(FACTS[fact](mp, row))
            conn = doors.socket(None, chat_id=row["id"], session_id=None)
            _switch_past_its_checks(mp)
            await conn._handle_switch_engine({"execution_path": "codex-cli", "model": "m"})
            return doors.frame(conn, "switch_engine_denied")["message"]

    for fact in ("a warm-up", "a one-shot", "a first turn held", "a key's turn", "a claim",
                 "a claim for a person's turn", "its deletion"):
        assert asyncio.run(said(fact)) == "The chat is still getting ready. Try again in a moment."
    for facts in (("a pump that runs",), ("a key's turn", "a pump that runs"), ("a claim", "a pump that runs")):
        assert asyncio.run(said(*facts)) == "Finish or stop the current turn before switching engines."


async def _ask(door, row, mp) -> bool:
    got = DOORS[door](row, mp)
    return bool(await got if asyncio.iscoroutine(got) else got)


@pytest.fixture
def world(monkeypatch):
    return doors.install(monkeypatch)


@pytest.fixture
def agents():
    from storage.agents import agent_store
    agent_store.create_agent("taken-own", "Desk")
    agent_store.create_agent("taken-shared", "Desk", default_scope="agent", collaborative=False)
    return {False: "taken-own", True: "taken-shared"}


#: Each fact and the doors it holds, on a person's own chat.
HOLDS: dict[str, str] = {
    "nothing": "",
    "a pump that runs": "turn, key, move, move's resume, person took it, wake, cold send, follow-up, "
                        "lane's collection, engine switch, history sweep",
    "a pump that is done": "cold send, history sweep",
    "a one-shot": "turn, key, move, cold send, delete, engine switch, history sweep",
    "a card": "turn, key, move, cold send",
    "a delivery bringing a turn up": "turn, key, move, cold send",
    "a first turn held": "turn, key, move, cold send, delete, engine switch, history sweep",
    "a key's turn": "turn, move, wake, cold send, engine switch",
    "a continuation after a limit": "turn, key, move, cold send",
    "a claim": "key, move's resume, person took it, wake, cold send, lane's collection, engine switch",
    "a claim for a person's turn": "turn, key, move, move's resume, person took it, wake, cold send, "
                                   "lane's collection, engine switch",
    "a warm-up": "key, move, move's resume, person took it, wake, one-shot, cold send, delete, engine switch, "
                 "history sweep",
    "a warm-up with a message": "turn, key, move, move's resume, person took it, wake, one-shot, cold send, "
                                "delete, engine switch, history sweep",
    "a message that waits": "key, person took it, lane's collection",
    "a message no connection can deliver": "key, person took it",
    "an idle terminal": "key, move's resume, person took it, wake, one-shot, engine switch, history sweep",
    "a terminal's turn": "turn, key, move, move's resume, person took it, wake, one-shot, cold send, "
                         "lane's collection, engine switch, history sweep",
    "a terminal's question": "turn, key, move, move's resume, person took it, wake, one-shot, cold send, "
                             "engine switch, history sweep",
    "a message just sent in a terminal": "turn, key, move, move's resume, person took it, wake, one-shot, "
                                         "cold send, engine switch, history sweep",
    "a terminal's background work": "turn, key, move, move's resume, person took it, wake, one-shot, cold send, "
                                    "engine switch, history sweep",
    "a terminal's waiting prompt": "key, move's resume, person took it, wake, one-shot, lane's collection, "
                                   "engine switch, history sweep",
    "another chat's terminal under the id": "wake, one-shot",
    "its deletion": "key, wake, engine switch",
}

#: On a shared chat a follow-up waits for a turn in any state, so the two lane
#: doors are held by every fact of ``turn`` but a limit's own waiter.
SHARED_LANE_TOO = {fact for fact, held in HOLDS.items() if held.startswith("turn")} - {"a continuation after a limit"}


def _expected(fact: str, *, shared: bool) -> set[str]:
    held = {d.strip() for d in HOLDS[fact].split(",") if d.strip()}
    if shared and fact in SHARED_LANE_TOO:
        held |= {"follow-up", "lane's collection"}
    return held


def test_the_table_names_every_fact_and_no_other_door():
    assert set(HOLDS) == set(FACTS)
    assert {d for fact in HOLDS for d in _expected(fact, shared=True)} <= set(DOORS)


@pytest.mark.parametrize("shared", [False, True], ids=["own chat", "shared chat"])
@pytest.mark.parametrize("fact", FACTS)
def test_what_holds_a_chat_at_each_door(world, agents, monkeypatch, fact, shared):
    from core.session.visibility import shared_chat_owner
    agent = agents[shared]

    async def ask(door) -> bool:
        # A chat of its own for each door: no door's stand-in meets another's.
        row = doors.chat_row(session_id=SID, agent=agent,
                             user_sub=shared_chat_owner(agent) if shared else doors.OWNER)
        with monkeypatch.context() as mp, FACTS[fact](mp, row):
            return await _ask(door, row, mp)

    held = {door for door in DOORS if asyncio.run(ask(door))}
    assert held == _expected(fact, shared=shared)


def test_a_door_is_told_the_first_of_its_own_facts(world, monkeypatch):
    """In the order it names them, and none it does not name."""
    from core.session import turn_holder as th
    row = doors.chat_row(session_id=SID)
    with _warming(monkeypatch, row), _pump(monkeypatch, row, done=False):
        assert th.taken(row, (th.WARMING, th.PUMP_RUNS)) == th.WARMING
        assert th.taken(row, (th.PUMP_RUNS, th.WARMING)) == th.PUMP_RUNS
        assert th.taken(row, (th.ONESHOT, th.CLAIM)) == "" == th.taken(row, ())
        assert th.taken({"id": ""}, (th.WARMING, th.PUMP_RUNS, th.CLAIM, th.KEY, th.DELETING)) == ""
    with pytest.raises(ValueError, match="row"):
        th.taken({"id": row["id"]}, (th.TURN,))


@pytest.mark.parametrize("fact", FACTS)
def test_the_move_asks_from_a_worker_thread_too(world, monkeypatch, fact):
    """The reload, the engine's leftovers and the account's pick ask it on the
    store's executor."""
    row = doors.chat_row(session_id=SID)

    async def scenario():
        with FACTS[fact](monkeypatch, row):
            return await asyncio.to_thread(_move, row, monkeypatch)

    assert asyncio.run(scenario()) is ("move" in _expected(fact, shared=False))


def test_a_keys_own_hold_is_left_out_and_its_second_message_is_not(world, monkeypatch):
    from api.public import key_turns
    row = doors.chat_row(session_id=SID)
    with _key(monkeypatch, row):
        assert not key_turns._taken(row)
        assert not key_turns.busy(row)
        monkeypatch.setattr(key_turns, "_held_chats", {row["id"]})
        assert key_turns.busy(row)


def test_a_wake_of_a_judged_chat_starts_nothing_beside_a_session_that_came_alive(world):
    from services.scheduler import wake_session
    row = doors.chat_row(session_id=SID)
    world.put("sid-alive", doors.RUNS)
    assert not wake_session._wake_superseded(SID, row["id"])
    assert wake_session._wake_superseded(SID, row["id"], live_ids=("", "sid-alive"))
    assert not wake_session._wake_superseded(SID, row["id"], live_ids=("sid-gone",))


def test_a_keys_own_start_does_not_stand_back_from_itself(world):
    from services.scheduler import wake_session
    row = doors.chat_row(session_id=SID)

    async def scenario():
        key_rows.hold(row["id"], "req-own", PERSON)
        try:
            return wake_session._wake_superseded(SID, row["id"])
        finally:
            key_rows.release(row["id"], "req-own")

    assert asyncio.run(scenario()) is False


def test_a_one_shot_whose_turn_runs_no_longer_keeps_a_chat_from_its_deletion(world, monkeypatch):
    """Its session is in its layer by then, and the removal ends it."""
    row = doors.chat_row(session_id=SID)

    async def scenario():
        with _oneshot(monkeypatch, row), _pump(monkeypatch, row, done=False):
            return await _delete(row, monkeypatch)

    assert asyncio.run(scenario()) is False


def test_a_running_meeting_keeps_its_chat(world, monkeypatch):
    from core.session import session_kind
    row = doors.chat_row(session_id=SID)

    async def scenario():
        with _pump(monkeypatch, row, done=False):
            stream_pump._active_pumps[row["id"]].source_type = session_kind.MEETING.source_type
            return await _delete(row, monkeypatch)

    assert asyncio.run(scenario()) is True


def test_a_moves_own_facts_are_passed_over_by_the_one_who_names_them(world, monkeypatch):
    from services.remote import chat_move
    row = doors.chat_row(session_id=SID)
    with _first(monkeypatch, row):
        assert chat_move.open_turn(row)
        assert not chat_move.open_turn(row, leave_out={("first", PERSON)})
        assert chat_move.open_turn(row, leave_out={("first", "someone-else")})
