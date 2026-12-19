"""A move and the agent's background work (rule M3): a person's move is refused while
the agent runs work in the chat, at both looks, the agent's own move waits for it, a
hand-over names it, and a terminal chat the agent moved goes on or says it waits. The
helpers and the ``online`` fixture are ``test_chat_move``'s."""

import asyncio
import contextlib
import json
import uuid

import pytest

from services.remote import chat_move, chat_targets
from storage import move_schema
from tests.remote.test_chat_move import (  # noqa: F401  (``online`` is a fixture)
    _agent,
    _asker,
    _chat,
    _FakeFiles,
    _frames,
    _machine,
    _settled,
    _user,
    _waiting_move,
    online,
)

_NAMED_WORK = ('The agent is still running background work in this chat: "build site". '
               "Move the chat when it has finished, or ask the agent to stop it.")
_UNNAMED_WORK = ("The agent is still running background work in this chat. "
                 "Move the chat when it has finished, or ask the agent to stop it.")


@contextlib.contextmanager
def _works(monkeypatch, kind: str, sid: str):
    """The chat's agent runs background work: a terminal whose last Stop
    reported it while no turn of it runs, or an idle headless session with a
    running command named "build site". Yields the sentence a person's move
    reads; ``state["on"] = False`` ends the work."""
    from types import SimpleNamespace

    from core.events.bg_command_state import (
        get_bg_command_registry,
        reset_bg_command_registry,
    )
    from core.session import interactive_registry, interactive_session, turn_holder
    state = {"on": True}
    if kind == "terminal":
        term = SimpleNamespace(turn_open=False, question_parked=False, submit_settling=False,
                               session_id=sid, runs_for_nobody=False, sole_driver="u-ann")
        monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid: term)
        monkeypatch.setattr(interactive_registry, "background_reported", lambda isess: state["on"])
        sentence = _UNNAMED_WORK
    else:
        get_bg_command_registry(sid).register_spawn("b-1", "toolu_1", description="build site")
        monkeypatch.setattr(turn_holder, "background_work", lambda chat: turn_holder.Live(
            sid, None, False, ("work", sid, frozenset())) if state["on"] else None)
        sentence = _NAMED_WORK
    try:
        yield sentence, state
    finally:
        reset_bg_command_registry(sid)


@pytest.mark.parametrize("kind", ["terminal", "headless"])
def test_a_persons_move_over_the_agents_background_work_is_refused_at_both_looks(temp_db, online,  # noqa: F811
                                                                                 monkeypatch, kind):
    """The move never ends background work the platform counts, for a
    terminal and a headless chat alike: a person's move is refused with the
    sentence at the first look and at the second, and nothing is closed."""
    from core.events import input_queue
    from core.session import chat_rebuild
    from storage import database as db
    _user("u-ann")
    _machine("m-ann", "Ann laptop", owner="u-ann")
    online.add("m-ann")
    sid = str(uuid.uuid4())
    cid = _chat(_agent(), "u-ann", sid=sid)
    closed: list = []

    async def _close(*a, **kw):
        closed.append(kw)
        return True
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)
    asker = _asker("u-ann", "manager")
    chat = db.get_chat(cid)
    hit, person = chat_move._validate(chat, "m-ann", asker, expect_from=None, check_turn=False)
    with _works(monkeypatch, kind, sid) as (sentence, _state):
        with pytest.raises(chat_move.WorkRuns) as e:
            chat_move._validate(chat, "m-ann", asker, expect_from=None, check_turn=True)
        assert str(e.value) == sentence

        async def second_look():
            q = await input_queue.loaded(cid)
            with pytest.raises(chat_move.WorkRuns) as e2:
                await chat_move._start(chat, hit, person, asker=asker,
                                       origin=move_schema.ORIGIN_TOOL, claim=q.try_claim())
            assert str(e2.value) == sentence and cid not in chat_move._running
        asyncio.run(second_look())
    assert closed == [] and db.get_chat(cid)["execution_target"] == "local"


def test_a_hand_over_over_background_work_names_it(temp_db, online, monkeypatch):  # noqa: F811
    """A message that would move a shared chat to its sender's default first
    is answered with the busy sentence that names the work, and nothing
    moves."""
    from core.session import background_leash
    from core.session.visibility import shared_chat_owner
    _user("u-ann", name="Ann"); _user("u-bob")
    _machine("m-ann", "Ann laptop", owner="u-ann")
    slug = _agent(default_scope="agent", collaborative=False)
    sid = str(uuid.uuid4())
    cid = _chat(slug, shared_chat_owner(slug), pin="m-ann", sid=sid)
    monkeypatch.setattr(chat_move, "_session_live", lambda chat: False)

    async def request_move(*a, **kw):
        raise chat_move.WorkRuns(_NAMED_WORK)
    monkeypatch.setattr(chat_move, "request_move", request_move)
    with _works(monkeypatch, "headless", sid):
        with pytest.raises(chat_move.MoveRefused) as e:
            asyncio.run(chat_move.hand_over(cid, asker=_asker("u-bob", "editor")))
    place = chat_targets.place_phrase("m-ann", "Ann laptop")
    assert str(e.value) == background_leash.handover_busy(place, '"build site"')
    assert str(e.value) == (f'This chat is busy on {place}: the agent is still running background work '
                            '("build site"). Send your message again when it has finished.')


@pytest.mark.parametrize("ends", [True, False])
def test_the_agents_own_move_waits_for_its_background_work(temp_db, online, monkeypatch, ends):  # noqa: F811
    """The agent's own move waits while its background work runs and moves
    once it ended; a wait that runs out says the work did not finish."""
    from storage import database as db
    started, cid = _waiting_move(monkeypatch, online)
    sid = db.get_chat(cid)["session_id"]
    with _works(monkeypatch, "headless", sid) as (_sentence, state):
        polls = {"n": 0}
        from core.session import turn_holder
        real = turn_holder.work_named

        def _named(chat):
            polls["n"] += 1
            if ends and polls["n"] > 2:
                state["on"] = False
            return real(chat)
        monkeypatch.setattr(turn_holder, "work_named", _named)
        asyncio.run(chat_move._wait_and_move(cid, "m-ann", _asker("u-ann", "manager"), resume=True,
                                             wait_s=0.3))
    lines = [json.loads(m["event_data"]).get("message") for m in db.get_chat_messages(cid)
             if m.get("event_type") == "system"]
    if ends:
        assert started == [True] and lines == []
    else:
        assert started == [] and lines == [
            "The move to Ann laptop did not happen: the agent's background work did not finish in time."]


@pytest.mark.parametrize("past_ceiling", [True, False])
def test_a_move_over_work_the_platform_no_longer_counts_says_what_ended(temp_db, online, monkeypatch,  # noqa: F811
                                                                        past_ceiling):
    """Work the platform no longer counts (no live session holds it, or it ran
    past its ceiling) does not hold the move: the chat reads what ended before
    the move's notice. A move with no background work writes no such line."""
    from core.events.bg_command_state import (
        get_bg_command_registry,
        reset_bg_command_registry,
    )
    from storage import database as db
    _user("u-ann")
    _machine("m-ann", "Ann laptop", owner="u-ann")
    online.add("m-ann")
    sid = str(uuid.uuid4())
    cid = _chat(_agent(), "u-ann", sid=sid)
    _FakeFiles(monkeypatch)
    _frames(monkeypatch)
    if past_ceiling:
        get_bg_command_registry(sid).register_spawn("b-1", "toolu_1", description="build site")
    try:
        async def go():
            await chat_move.request_move(cid, "m-ann", asker=_asker("u-ann", "manager"), expect_from="local")
            await _settled(cid)
        asyncio.run(go())
    finally:
        reset_bg_command_registry(sid)
    lines = [json.loads(m["event_data"]).get("message") for m in db.get_chat_messages(cid)
             if m.get("event_type") == "system"]
    ended = 'This ended background work: "build site".'
    assert (ended in lines) is past_ceiling
    if past_ceiling:
        assert lines.index(ended) < next(i for i, x in enumerate(lines) if x.startswith("This chat moved"))


@pytest.mark.parametrize("continues", [True, False])
def test_a_terminal_chat_the_agent_moved_by_summary_goes_on_once_or_says_it_waits(temp_db, online, monkeypatch,  # noqa: F811
                                                                                 continues):
    """Row 48: the move closed the chat's terminal and carried a summary. The
    agent's resume reaches the one-shot rung (no terminal rides it): the chat
    continues once on the new place, or, when nothing could start there, the
    chat says the agent did not continue on its own."""
    from services.scheduler import delivery
    from storage import database as db
    _user("u-ann")
    cid = _chat(_agent(), "u-ann", sid=str(uuid.uuid4()), pin="m-ann")
    db.update_chat(cid, execution_mode="interactive")
    job = chat_move._Job("mv-1", cid, "Ann laptop", "m-ann")
    sent: list = []

    async def _persistent(*a, **kw):
        return None                         # no live session: the terminal went with the move

    async def _oneshot(session_id, agent, text, **kw):
        sent.append(text)
        return "continued" if continues else None
    monkeypatch.setattr(delivery, "_deliver_via_persistent", _persistent)
    monkeypatch.setattr(delivery, "_deliver_via_oneshot", _oneshot)
    asyncio.run(chat_move._deliver_resume(db.get_chat(cid), job, _asker("u-ann", "manager")))
    assert sent == [chat_move.resume_nudge("m-ann", "Ann laptop")]
    cards = [m["event_data"] for m in db.get_chat_messages(cid) if m.get("event_type") == "system"]
    if continues:
        assert cards == []
    else:
        assert len(cards) == 1 and "did not continue on Ann laptop on its own" in cards[0]


def test_after_a_restart_the_agents_waiting_move_goes_on_over_work_it_no_longer_knows(temp_db, online,  # noqa: F811
                                                                                      monkeypatch):
    """A headless session's background work is this process's memory: the
    agent's move that waited for it and was cut by a clean stop is armed
    again at the next boot, knows no work and moves, and its chat reads no
    line about work (the leash names none)."""
    from core import drain
    from services.scheduler import continue_pass
    from storage import database as db
    from storage.chat import pending_rebuilds
    from tests.remote.test_chat_move import _a_move_waits_then_the_stop_cuts_it
    started, cid = _waiting_move(monkeypatch, online)
    sid = db.get_chat(cid)["session_id"]
    with _works(monkeypatch, "headless", sid) as (_sentence, state):
        asyncio.run(_a_move_waits_then_the_stop_cuts_it(cid))
        assert started == [] and len(pending_rebuilds.listed()) == 1
        state["on"] = False                       # the restart: the work is no longer known

    async def boot():
        drain.reset_for_tests()
        await continue_pass.settle_waiters()
        await asyncio.wait_for(chat_move._waiters[cid], 5)
    asyncio.run(boot())
    assert started == [True] and pending_rebuilds.listed() == []
    lines = [json.loads(m["event_data"]).get("message") or "" for m in db.get_chat_messages(cid)
             if m.get("event_type") == "system"]
    assert not [line for line in lines if "background work" in line]
