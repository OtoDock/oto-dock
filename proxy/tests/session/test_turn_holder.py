"""Whose turn runs on a shared chat, and who may act on it while it runs
(``core/session/turn_holder.py``).

Every cell is asked on both kinds of shared chat: a Shared-only agent's chat,
and the shared chat of an agent that is not Shared-only. A person's own chat,
a task run's and a delegated lane's are not shared: nothing holds them here.
"""

import asyncio
from types import SimpleNamespace

import pytest

from auth import roles
from auth.path_policy import SecurityContext
from core.events import input_queue
from core.events.stream_pump import _active_pumps
from core.session import (
    key_rows,
    session_delivery,
    session_kind,
    session_state,
    turn_holder,
)
from core.session.visibility import shared_chat_owner
from services.notifications import chat_broadcasts, connections, file_updates
from storage import database as task_store
from storage.agents import agent_store

SHARED, COLLAB = "th-shared", "th-collab"
ANA, BEN, MIA, ROOT = "local:th-ana", "local:th-ben", "local:th-mia", "local:th-root"


@pytest.fixture
def people(temp_db):
    agent_store.create_agent(SHARED, "Shared Desk", default_scope="agent", collaborative=False)
    agent_store.create_agent(COLLAB, "Team Desk", default_scope="user", collaborative=True)
    task_store.upsert_user(ANA, "ana@x.test", "Ana", "member")
    task_store.upsert_user(BEN, "ben@x.test", "Ben", "member")
    task_store.upsert_user(MIA, "mia@x.test", "Mia", "member")
    task_store.upsert_user(ROOT, "root@x.test", "Root", "admin")
    for agent in (SHARED, COLLAB):
        task_store.add_user_agent(ANA, agent, roles.EDITOR, ROOT)
        task_store.add_user_agent(BEN, agent, roles.EDITOR, ROOT)
        task_store.add_user_agent(MIA, agent, roles.MANAGER, ROOT)
    yield
    _active_pumps.clear()
    input_queue._first_turns.clear()
    session_delivery._oneshot_inflight.clear()
    session_delivery._delivering.clear()
    input_queue._registry.clear()
    key_rows._in_flight.clear()
    key_rows._in_flight_person.clear()


def _chat(agent: str, cid: str, sid: str = "") -> dict:
    return {"id": cid, "agent": agent, "user_sub": shared_chat_owner(agent), "session_id": sid}


def _session(sid: str, sub: str, agent: str) -> None:
    username = task_store.get_username_by_sub(sub) or "" if sub else ""
    session_state.set_session_mode(sid, "default")
    session_state.set_session_security(sid, SecurityContext(
        role=roles.EDITOR, username=username, agent=agent, is_admin_agent=False))


def _pump(cid: str, sid: str, *, meeting_by: str | None = None) -> SimpleNamespace:
    pump = SimpleNamespace(
        is_done=False, session_id=sid, chat_id=cid,
        source_type=session_kind.MEETING.source_type if meeting_by is not None else "chat",
        convener=meeting_by)
    _active_pumps[cid] = pump
    return pump


def _holder(chat: dict):
    return asyncio.run(turn_holder.holder(chat))


AGENTS = [SHARED, COLLAB]


@pytest.mark.parametrize("agent", AGENTS)
def test_a_typed_turn_is_the_person_its_session_names(people, agent):
    chat = _chat(agent, f"c-typed-{agent}", f"s-typed-{agent}")
    _session(chat["session_id"], ANA, agent)
    _pump(chat["id"], chat["session_id"])
    h = _holder(chat)
    assert (h.sub, h.name, h.by, h.meeting) == (ANA, "Ana", "", False)
    assert turn_holder.line(h) == {"sub": ANA, "name": "Ana", "by": "", "meeting": False,
                                   "line": "Ana is working in this chat. Please wait until the agent has finished."}


@pytest.mark.parametrize("agent", AGENTS)
def test_nothing_running_holds_nothing(people, agent):
    assert _holder(_chat(agent, f"c-idle-{agent}")) is None


def test_a_chat_that_is_not_shared_is_held_by_nobody_here(people):
    """A person's own chat, a task run's and a delegated lane's keep their
    own rules."""
    agent_store.create_agent("th-own", "Own", default_scope="user", collaborative=False)
    own = {"id": "c-own", "agent": "th-own", "user_sub": ANA, "session_id": "s-own"}
    lane = {**_chat(SHARED, "c-lane", "s-lane"), "origin": "delegated"}
    run = _chat(SHARED, session_kind.task_chat_id("run-th"), "s-run")
    for chat in (own, lane, run):
        _session(chat["session_id"], ANA, chat["agent"])
        _pump(chat["id"], chat["session_id"])
        assert _holder(chat) is None, chat["id"]


@pytest.mark.parametrize("agent", AGENTS)
def test_a_turn_of_no_person_names_the_agent_and_who_set_it_up(people, agent):
    chat = _chat(agent, f"c-nobody-{agent}", f"s-nobody-{agent}")
    _session(chat["session_id"], "", agent)
    session_state.note_built_for(chat["session_id"], BEN)
    _pump(chat["id"], chat["session_id"])
    try:
        h = _holder(chat)
    finally:
        session_state._built_for.pop(chat["session_id"], None)
    assert (h.sub, h.by) == ("", BEN)
    assert h.name == ("Shared Desk" if agent == SHARED else "Team Desk")


@pytest.mark.parametrize("agent", AGENTS)
def test_an_identity_that_cannot_be_read_is_no_persons(people, agent):
    chat = _chat(agent, f"c-unknown-{agent}", "s-unknown-no-context")
    _pump(chat["id"], chat["session_id"])
    h = _holder(chat)
    assert (h.sub, h.by) == ("", "")


@pytest.mark.parametrize("agent", AGENTS)
def test_a_meeting_is_its_conveners(people, agent):
    chat = _chat(agent, f"c-meet-{agent}", f"s-meet-{agent}")
    _pump(chat["id"], "meeting-1", meeting_by=ANA)
    h = _holder(chat)
    assert (h.sub, h.meeting) == (ANA, True)
    assert turn_holder.send_refusal(h, BEN) == (
        "Ana is running a meeting in this chat. Please wait until the meeting has ended.")


@pytest.mark.parametrize("agent", AGENTS)
@pytest.mark.parametrize("fact", ["first turn", "one-shot", "key turn", "terminal", "ride",
                                  "claim", "warm-up with a message"])
def test_a_starting_turn_is_the_person_it_starts_for(people, agent, fact, monkeypatch):
    chat = _chat(agent, f"c-start-{agent}-{fact}")
    if fact == "first turn":
        input_queue.hold_first_turn(chat["id"], ANA)
    elif fact == "one-shot":
        session_delivery._oneshot_inflight[chat["id"]] = asyncio.Event()
        session_delivery._delivering[chat["id"]] = (ANA, "")
    elif fact == "ride":
        session_delivery._delivering[chat["id"]] = (ANA, "")
    elif fact == "claim":
        assert input_queue.get(chat["id"]).try_claim(ANA) is not None
    elif fact == "key turn":
        key_rows.hold(chat["id"], "req-th", ANA)
    elif fact == "warm-up with a message":
        from core.session import warmup_registry
        entry = warmup_registry.InflightWarmup(chat_id=chat["id"], user_sub=ANA, agent=agent)
        entry.prompt_for = ANA
        monkeypatch.setitem(warmup_registry._inflight, chat["id"], entry)
    else:
        from core.session import interactive_session
        term = SimpleNamespace(session_id="s-term", turn_open=True, question_parked=False,
                               submit_settling=False, runs_for_nobody=False, sole_driver=ANA)
        monkeypatch.setattr(interactive_session, "find_live_for_chat",
                            lambda cid: term if cid == chat["id"] else None)
        from core.session import interactive_registry
        monkeypatch.setattr(interactive_registry, "background_reported", lambda s: False)
    h = _holder(chat)
    assert h is not None and h.sub == ANA, fact


def test_a_limit_continuation_waiting_is_its_persons_turn(people, monkeypatch):
    from services.engines import pool_limits
    chat = _chat(SHARED, "c-limit")
    monkeypatch.setattr(pool_limits, "limit_waiter_person",
                        lambda cid: ANA if cid == "c-limit" else None)
    assert _holder(chat).sub == ANA


def test_a_bare_warm_up_is_no_turn(people):
    """A restart or a terminal's start warms the chat with no message: it
    holds nobody back."""
    from core.session import warmup_registry
    chat = _chat(SHARED, "c-bare")
    asyncio.run(warmup_registry.register(chat["id"], ANA, SHARED))
    try:
        assert _holder(chat) is None
    finally:
        asyncio.run(warmup_registry.unregister(chat["id"]))


def test_what_runs_is_read_again_after_the_names(people, monkeypatch):
    """A turn that ended while the names were read holds nothing; one that
    another turn replaced is that turn's."""
    chat = _chat(SHARED, "c-swap", "s-ana")
    _session("s-ana", ANA, SHARED)
    _session("s-ben", BEN, SHARED)
    _pump(chat["id"], "s-ana")
    real = turn_holder.holder_of

    def swap(c, now):
        found = real(c, now)
        if now.session_id == "s-ana":
            _pump(chat["id"], "s-ben")
        return found
    monkeypatch.setattr(turn_holder, "holder_of", swap)
    assert _holder(chat).sub == BEN

    def end(c, now):
        found = real(c, now)
        _active_pumps.pop(chat["id"], None)
        return found
    monkeypatch.setattr(turn_holder, "holder_of", end)
    assert _holder(chat) is None


ANAS = turn_holder.Holder(ANA, "Ana")
NOBODYS = turn_holder.Holder("", "Shared Desk", by=BEN, by_name="Ben")
AGENTS_OWN = turn_holder.Holder("", "Shared Desk")

# (door, holder, who, their role, refused)
_CELLS = [
    ("send", ANAS, ANA, roles.EDITOR, False),
    ("send", ANAS, BEN, roles.EDITOR, True),
    ("send", ANAS, MIA, roles.MANAGER, True),
    ("send", ANAS, ROOT, roles.ADMIN, True),
    ("send", NOBODYS, BEN, roles.EDITOR, False),
    ("send", NOBODYS, ANA, roles.EDITOR, True),
    ("card", ANAS, ANA, roles.EDITOR, False),
    ("card", ANAS, BEN, roles.EDITOR, True),
    ("card", ANAS, MIA, roles.MANAGER, True),
    ("card", ANAS, ROOT, roles.ADMIN, True),
    ("card", NOBODYS, BEN, roles.EDITOR, False),
    ("card", NOBODYS, ANA, roles.EDITOR, True),
    ("card", AGENTS_OWN, MIA, roles.MANAGER, False),
    ("card", AGENTS_OWN, ANA, roles.EDITOR, True),
    ("drive", ANAS, ANA, roles.EDITOR, False),
    ("drive", ANAS, BEN, roles.EDITOR, True),
    ("drive", ANAS, MIA, roles.MANAGER, True),
    ("drive", ANAS, ROOT, roles.ADMIN, True),
    ("drive", NOBODYS, BEN, roles.EDITOR, True),
    ("stop", ANAS, ANA, roles.EDITOR, False),
    ("stop", ANAS, BEN, roles.EDITOR, True),
    ("stop", ANAS, MIA, roles.MANAGER, False),
    ("stop", ANAS, ROOT, roles.ADMIN, False),
    ("stop", NOBODYS, BEN, roles.EDITOR, False),
    ("stop", NOBODYS, ANA, roles.EDITOR, True),
]


@pytest.mark.parametrize("door,h,who,role,refused", _CELLS,
                         ids=[f"{d}-{h.sub or 'nobody'}-{w}" for d, h, w, _r, _x in _CELLS])
def test_who_may_act_on_a_running_turn(door, h, who, role, refused):
    said = {
        "send": lambda: turn_holder.send_refusal(h, who),
        "card": lambda: turn_holder.card_refusal(h, who, role),
        "drive": lambda: turn_holder.drive_refusal(h, who),
        "stop": lambda: turn_holder.stop_refusal(h, who, role),
    }[door]()
    assert bool(said) is refused
    if refused:
        assert said.startswith(f"{h.name} is working in this chat. ")


def test_the_sentences(people):
    assert turn_holder.send_refusal(ANAS, BEN) == (
        "Ana is working in this chat. Please wait until the agent has finished.")
    assert turn_holder.speak_refusal(ANAS, BEN) == (
        "Ana is working in this chat. Please wait until the agent has finished, then say it again.")
    assert turn_holder.key_refusal(ANAS, BEN) == (
        "Ana is working in this chat. Please wait until the agent has finished, then send it again.")
    assert turn_holder.card_refusal(ANAS, BEN) == "Ana is working in this chat. Only Ana can answer this."
    assert turn_holder.drive_refusal(ANAS, BEN) == (
        "Ana is working in this chat. Please wait until the agent has finished, then try again.")
    assert turn_holder.stop_refusal(ANAS, BEN, roles.EDITOR) == (
        "Ana is working in this chat. Only Ana or a manager of this agent can stop the agent.")
    assert turn_holder.delete_refusal(ANAS, BEN, roles.EDITOR) == (
        "Ana is working in this chat. You can delete the chat when the agent has finished.")


def test_the_sentences_of_a_turn_of_no_person(people):
    """They name who may act: the person who set the work up, else a
    manager of the agent."""
    assert turn_holder.stop_refusal(NOBODYS, ANA, roles.EDITOR) == (
        "Shared Desk is working in this chat. Only Ben or a manager of this agent can stop it.")
    assert turn_holder.card_refusal(NOBODYS, ANA, roles.EDITOR) == (
        "Shared Desk is working in this chat. Only Ben can answer this.")
    assert turn_holder.stop_refusal(AGENTS_OWN, ANA, roles.EDITOR) == (
        "Shared Desk is working in this chat. Only a manager of this agent can stop it.")
    assert turn_holder.card_refusal(AGENTS_OWN, ANA, roles.EDITOR) == (
        "Shared Desk is working in this chat. Only a manager of this agent can answer this.")
    assert turn_holder.delete_refusal(NOBODYS, BEN, roles.EDITOR) == ""
    meeting = turn_holder.Holder(ANA, "Ana", meeting=True)
    assert turn_holder.line(meeting) == {"sub": ANA, "name": "Ana", "by": "", "meeting": True,
                                         "line": "Ana is running a meeting in this chat. "
                                                 "Please wait until the meeting has ended."}


def test_nothing_running_refuses_nobody():
    for refusal in (turn_holder.send_refusal, turn_holder.card_refusal, turn_holder.drive_refusal):
        assert refusal(None, BEN) == ""
    assert turn_holder.stop_refusal(None, BEN, roles.VIEWER) == ""
    assert turn_holder.line(None) is None


def test_a_person_with_no_sub_is_never_the_turns_person():
    assert turn_holder.send_refusal(turn_holder.Holder("", "Shared Desk"), "")
    assert turn_holder.stop_refusal(turn_holder.Holder("", "Shared Desk"), "", roles.EDITOR)


def test_the_person_whose_wake_built_a_session_survives_a_restart(tmp_path, monkeypatch):
    """A session a wake of nobody started for a person keeps that person
    across a platform restart (its entry of the security index), so their
    results ride it then too once its kept process is re-adopted; the first
    new process under the id forgets it, and an index written before has
    none."""
    import json
    import time
    index = tmp_path / "security_index.json"
    monkeypatch.setattr(session_state, "_SECURITY_INDEX", index)
    sid = "s-built-for"
    session_state.set_session_security(sid, SecurityContext(
        role=roles.EDITOR, username="", agent=SHARED, is_admin_agent=False))
    session_state.note_built_for(sid, BEN)
    entry = json.loads(session_state._encode_session_security())[sid]
    assert entry["_built_for"] == BEN
    session_state._built_for.pop(sid, None)
    session_state._session_security.pop(sid, None)
    index.write_text(json.dumps({sid: {**entry, "_saved_at": time.time()}}))
    old = dict(entry)
    old.pop("_built_for")
    index_old = {"s-old-index": {**old, "_saved_at": time.time()}}
    try:
        session_state.load_session_security()
        assert session_state.built_for(sid) == BEN
        # The kept process re-adopted after the restart keeps it.
        session_state.restore_session_state(sid, "auto", 0)
        assert session_state.built_for(sid) == BEN
        # A new process under the id, the first after the restart included,
        # forgets it.
        session_state.load_session_security()
        assert session_state.built_for(sid) == BEN
        session_state.register_session_state(sid, "auto", None)
        assert session_state.built_for(sid) == ""
        index.write_text(json.dumps(index_old))
        session_state.load_session_security()
        assert session_state.built_for("s-old-index") == ""
    finally:
        for s in (sid, "s-old-index"):
            session_state._built_for.pop(s, None)
            session_state._session_security.pop(s, None)
            session_state._reloaded_state.pop(s, None)


@pytest.mark.parametrize("agent", AGENTS)
def test_a_one_shot_of_no_person_is_the_work_of_who_set_it_up(people, agent):
    """Their message waits for its end and they may stop it; another person
    is refused both."""
    chat = _chat(agent, f"c-oneshot-{agent}")
    session_delivery._oneshot_inflight[chat["id"]] = asyncio.Event()
    session_delivery._delivering[chat["id"]] = ("", BEN)
    h = _holder(chat)
    assert (h.sub, h.by, h.by_name) == ("", BEN, "Ben")
    assert turn_holder.send_refusal(h, BEN) == ""
    assert turn_holder.stop_refusal(h, BEN, roles.EDITOR) == ""
    assert turn_holder.send_refusal(h, ANA)
    assert turn_holder.stop_refusal(h, ANA, roles.EDITOR)


@pytest.mark.parametrize("agent", AGENTS)
def test_the_turn_a_delivery_starts_for_nobody_names_who_set_it_up(people, agent):
    chat = _chat(agent, f"c-delivered-{agent}", f"s-delivered-{agent}")
    _session(chat["session_id"], "", agent)
    session_delivery._delivering[chat["id"]] = ("", BEN)
    pump = _pump(chat["id"], chat["session_id"])
    assert (_holder(chat).sub, _holder(chat).by) == ("", BEN)
    # The line the pump's start announces names the same person.
    assert turn_holder.line_on(chat, turn_holder.live_of_pump(pump))["by"] == BEN


def test_what_keeps_changing_under_the_reads_is_no_persons_turn(people, monkeypatch):
    """Nobody but a manager acts on it until it settles."""
    chat = _chat(SHARED, "c-churn")
    _session("s-churn", ANA, SHARED)
    ticks = iter(range(100))
    monkeypatch.setattr(turn_holder, "live", lambda c: turn_holder.Live(
        "s-churn", None, False, ("tick", next(ticks))))
    h = _holder(chat)
    assert (h.sub, h.by, h.name) == ("", "", "Shared Desk")
    assert turn_holder.send_refusal(h, ANA)
    assert turn_holder.stop_refusal(h, MIA, roles.MANAGER) == ""


def test_every_door_reads_the_one_answer_of_a_turn_that_is_starting(people, monkeypatch):
    """A warm-up's join, a key's turn, the move and a wake of another person
    all see a first turn that is starting as a turn."""
    from api.public import key_turns
    from core.session import chat_rebuild, interactive_session, session_manager
    from services.remote import chat_move
    from ws.dashboard_warmup import WarmupController
    chat = _chat(SHARED, "c-first", "s-first")
    _session("s-first", ANA, SHARED)
    monkeypatch.setattr(session_manager, "live_session",
                        lambda sid: object() if sid == "s-first" else None)
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid, **_kw: None)
    assert asyncio.run(chat_rebuild._wake_place(chat, BEN, spawns=True)) == chat_rebuild.RECYCLE
    input_queue.hold_first_turn(chat["id"], ANA)
    assert WarmupController._chat_in_progress(chat)
    assert key_turns.busy(chat)
    assert chat_move.open_turn(chat)
    assert asyncio.run(chat_rebuild._wake_place(chat, BEN, spawns=True)) == chat_rebuild.KEEP


def test_the_join_and_a_key_see_a_card_that_waits_with_no_pump(people, monkeypatch):
    """A card the chat's session waits on is a turn at the warm-up's join and at
    a key's door, read from the chat's row."""
    from api.public import key_turns
    from core.session import interactive_session
    from ws.dashboard_warmup import WarmupController
    chat = _chat(SHARED, "c-card", "s-card")
    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid, **_kw: None)
    assert not WarmupController._chat_in_progress(chat) and not key_turns.busy(chat)
    monkeypatch.setitem(session_state._session_permission_requests, "s-card", {"r-card"})
    monkeypatch.setitem(session_state._permission_events, "r-card", asyncio.Event())
    assert WarmupController._chat_in_progress(chat)
    assert key_turns.busy(chat)


def test_the_one_answer_reads_a_chats_row_alone(people):
    """A card that waits is read from the chat's session: an id alone is refused."""
    with pytest.raises(ValueError):
        turn_holder.live({"id": "c-bare-id"})


def test_the_askers_own_facts_are_passed_over_and_the_rest_still_read(people, monkeypatch):
    """A key's own hold is left out, and another person's limit waiter behind it
    is still a turn."""
    from services.engines import pool_limits
    chat = _chat(SHARED, "c-own")
    key_rows.hold(chat["id"], "req-own", ANA)
    try:
        assert turn_holder.live(chat, leave_out={("key", ANA)}) is None
        monkeypatch.setattr(pool_limits, "limit_waiter_person",
                            lambda cid: BEN if cid == "c-own" else None)
        found = turn_holder.live(chat, leave_out={("key", ANA)})
        assert found is not None and found.token == ("limit", BEN)
    finally:
        key_rows.release(chat["id"], "req-own")


def test_an_askers_own_facts_are_its_person_s_alone(people, monkeypatch):
    """A limit's waiter leaves out its own waiting and the first turn it
    holds, never another person's first turn of the same kind."""
    from core.events import input_queue
    from services.engines import pool_limits
    chat = _chat(SHARED, "c-two")
    monkeypatch.setattr(pool_limits, "limit_waiter_person", lambda cid: ANA if cid == "c-two" else None)
    own = {("limit", ANA), ("first", ANA)}
    try:
        input_queue.hold_first_turn("c-two", ANA)
        assert turn_holder.live(chat, leave_out=own) is None
        input_queue.hold_first_turn("c-two", BEN)
        found = turn_holder.live(chat, leave_out=own)
        assert found is not None and found.token == ("first", BEN)
    finally:
        input_queue._first_turns.pop("c-two", None)


def test_a_session_built_for_a_person_lowered_since_carries_their_wakes_no_more(people):
    """The role is compared when the session is ridden, not only when it was
    noted."""
    from core.session import chat_rebuild
    session_state.set_session_security("s-noted", SecurityContext(
        role=roles.EDITOR, username="", agent=SHARED, is_admin_agent=False))
    session_state.note_built_for("s-noted", BEN)
    try:
        assert chat_rebuild.built_for_now("s-noted", SHARED) == BEN
        task_store.set_user_agents(BEN, [SHARED, COLLAB], ROOT,
                                   agent_roles={SHARED: roles.VIEWER, COLLAB: roles.EDITOR})
        assert chat_rebuild.built_for_now("s-noted", SHARED) == ""
    finally:
        session_state._built_for.pop("s-noted", None)
        session_state._session_security.pop("s-noted", None)


def test_a_sockets_turn_reads_the_noted_persons_role_when_it_takes_their_wakes(people):
    """The socket's own turn on a session of no person carries the stored
    wakes of the person it was built for only while their role still reaches
    the session's."""
    from ws.dashboard_chat_stream import ChatStreamMixin
    chat = _chat(SHARED, "c-noted", "s-noted")
    session_state.set_session_security("s-noted", SecurityContext(
        role=roles.EDITOR, username="", agent=SHARED, is_admin_agent=False))
    session_state.note_built_for("s-noted", BEN)

    class _Socket(ChatStreamMixin):
        user_sub = ANA

        async def _judged_chat_row(self, chat_id):
            return chat

    def _takes_bens_wake() -> bool:
        take = asyncio.run(_Socket()._turn_person("c-noted", "s-noted"))[2]
        return take({"person": BEN, "prompt": "the budget"})
    try:
        assert _takes_bens_wake()
        task_store.set_user_agents(BEN, [SHARED, COLLAB], ROOT,
                                   agent_roles={SHARED: roles.VIEWER, COLLAB: roles.EDITOR})
        assert not _takes_bens_wake()
    finally:
        session_state._built_for.pop("s-noted", None)
        session_state._session_security.pop("s-noted", None)


def test_a_session_is_noted_for_its_creator_only_within_their_role(people):
    """Their own wakes ride a session built for them, never one built above
    their role there."""
    from core.session import chat_rebuild
    for sid, built in (("s-mgr", roles.MANAGER), ("s-ed", roles.EDITOR)):
        session_state.set_session_security(sid, SecurityContext(
            role=built, username="", agent=SHARED, is_admin_agent=False))
    try:
        chat_rebuild.note_built_for_creator("s-mgr", BEN, SHARED)
        chat_rebuild.note_built_for_creator("s-ed", BEN, SHARED)
        assert session_state.built_for("s-mgr") == ""
        assert session_state.built_for("s-ed") == BEN
    finally:
        for sid in ("s-mgr", "s-ed"):
            session_state._built_for.pop(sid, None)
            session_state._session_security.pop(sid, None)


@pytest.mark.parametrize("agent", AGENTS)
def test_whose_turn_runs_reaches_the_people_of_the_chat_alone(people, agent, monkeypatch):
    """Every person who may open the shared chat learns whose turn runs, and
    that it is over when no ready follows; nobody else hears the name."""
    task_store.upsert_user("local:th-out", "out@x.test", "Out", "member")
    got: dict[str, list] = {}

    def conn(sub):
        # The audience decides here, not the person's place: every agent.
        return SimpleNamespace(queue=SimpleNamespace(put_nowait=lambda f: got.setdefault(sub, []).append(f)),
                               agents=frozenset(), every_agent=True)
    _user_connections = {sub: [conn(sub)] for sub in (ANA, BEN, MIA, "local:th-out")}
    monkeypatch.setattr(connections, "_user_connections", _user_connections)
    monkeypatch.setattr(chat_broadcasts, "_user_connections", _user_connections)
    monkeypatch.setattr(file_updates, "_user_connections", _user_connections)
    chat = _chat(agent, f"c-audience-{agent}", f"s-audience-{agent}")
    _session(chat["session_id"], ANA, agent)
    pump = _pump(chat["id"], chat["session_id"])
    turn_holder.announce(chat, turn_holder.line(_holder(chat)), pump)
    turn_holder.announce_over(chat)
    for sub in (ANA, BEN, MIA):
        frames = [f for f in got[sub] if f.get("chat_id") == chat["id"]]
        assert frames[0]["turn_for"]["sub"] == ANA
        assert frames[1]["turn_for"] is None
    assert "local:th-out" not in got


@pytest.mark.parametrize("agent", AGENTS)
def test_a_page_that_attaches_to_a_meeting_learns_it_runs_a_meeting(people, agent):
    """Its own status on attach carries the meeting's line; a person's own
    chat carries none."""
    from ws import dashboard_turn_lock
    chat = _chat(agent, f"c-attach-meet-{agent}", f"s-attach-meet-{agent}")
    task_store.create_chat(chat["id"], chat["user_sub"], agent)
    pump = _pump(chat["id"], "meeting-attach", meeting_by=ANA)
    line = asyncio.run(dashboard_turn_lock.line_of_pump(pump))["turn_for"]
    assert (line["sub"], line["meeting"]) == (ANA, True)
    task_store.create_chat(f"c-attach-own-{agent}", ANA, COLLAB)
    own = _pump(f"c-attach-own-{agent}", "s-attach-own")
    assert asyncio.run(dashboard_turn_lock.line_of_pump(own)) == {}
