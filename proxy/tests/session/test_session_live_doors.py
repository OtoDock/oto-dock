"""Whether a session is live, at every door that asks.

Each door is run over every place a session can be (``tests/_session_doors``):
nobody holds it, its machine answers, its machine said the process is gone, a
reconnect grace holds it, its machine is away for good, the proxy holds it. The
tables state one answer per place, so a door that moves to another lookup
keeps what it says here, or the change of a row is its own commit.

A door asks one thing of a machine that is coming back: that its session is
neither dropped nor started a second time.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tests import _session_doors as doors
from tests._session_doors import AWAY, DIRECT, ENDED, GRACE, NOBODY, PLACES, RUNS

SID = "sid-live-doors"


@pytest.fixture
def world(monkeypatch):
    return doors.install(monkeypatch)


@pytest.fixture
def row(world):
    return doors.chat_row(session_id=SID)


def _layer_of(world, place):
    return world.direct.layer if place == DIRECT else world.layer


# -- the lookup itself ---------------------------------------------------------

@pytest.mark.parametrize(("place", "held", "linked", "grace"), [
    (NOBODY, False, None, None),
    (RUNS, True, True, False),
    (ENDED, True, True, False),
    (GRACE, True, False, True),
    (AWAY, True, False, False),
    (DIRECT, True, True, False),
])
def test_the_lookup(world, place, held, linked, grace):
    from core.session import session_manager
    world.put(SID, place)
    live = session_manager.live_session(SID)
    assert (live is not None) is held
    if live is not None:
        assert (live.linked, live.grace) == (linked, grace)
        assert live.layer is _layer_of(world, place)


@pytest.mark.parametrize("place", PLACES)
def test_whether_it_is_reconnecting(world, place):
    from core.session import session_manager
    world.put(SID, place)
    assert session_manager.reconnecting(SID) is (place == GRACE)


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("back", [True, False])
def test_the_wait_for_a_reconnect(world, place, back):
    """On the holder, so never for an id nobody holds."""
    from core.session import session_manager
    world.put(SID, place)
    world.back = back
    assert asyncio.run(session_manager.wait_reconnect(SID)) is (place == GRACE and back)
    assert world.waits == ([SID] if place not in (NOBODY, DIRECT) else [])


@pytest.mark.parametrize("place", PLACES)
def test_the_layer_to_act_through(world, place):
    from core.session import session_manager
    world.put(SID, place)
    layer = asyncio.run(session_manager.alive_holder(SID))
    assert layer is (_layer_of(world, place) if place in (RUNS, DIRECT) else None)


# -- the planned stop ----------------------------------------------------------

@pytest.mark.parametrize("place", PLACES)
def test_a_planned_stop_waits_for_no_turn_whose_machine_is_away(world, place):
    """Only a reconnecting machine's turn is left out of the count: its
    return continues it."""
    import startup_drain
    world.put(SID, place)
    assert startup_drain._waits_for_its_machine(SID) is (place == GRACE)


# -- a visit ---------------------------------------------------------------------

async def _visit(world, row, *, layer):
    conn = doors.socket(world, chat_id=row["id"], session_id=None, layer=layer)
    answered = await conn._resume_session(row, SID)
    return conn, answered


@pytest.mark.parametrize(("place", "kept"), [
    (NOBODY, False), (RUNS, True), (ENDED, False), (GRACE, True), (AWAY, False), (DIRECT, True)])
def test_a_visit_keeps_a_live_or_reconnecting_session(world, row, place, kept):
    world.put(SID, place)
    conn, answered = asyncio.run(_visit(world, row, layer=_layer_of(world, place)))
    assert answered is kept and (conn.session_id == SID) is kept
    assert world.waits == [], "a visit waits for no machine"
    assert ("warmup_ready" in doors.types(conn)) is kept


@pytest.mark.parametrize(("place", "kept"), [
    (RUNS, False), (GRACE, True), (AWAY, False)])
def test_a_visit_whose_own_layer_is_another_asks_the_holder_for_the_grace_alone(world, row, place, kept):
    """Whether the session runs is the chat's own layer's word (the pin
    decides it), whether its machine is coming back is the holder's."""
    world.put(SID, place)
    _conn, answered = asyncio.run(_visit(world, row, layer=world.direct.layer))
    assert answered is kept


# -- a send ------------------------------------------------------------------------

async def _heal(world, row, monkeypatch, *, layer, waited=False):
    from core.session import warmup_registry
    from services.remote import compute_bootstrap
    from storage import database as task_store
    monkeypatch.setattr(compute_bootstrap, "chat_waits", lambda chat, person=None: False)
    conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=layer)

    async def _no_terminal(_msg):
        return ""

    async def _not_shared(_cid):
        return None
    conn._deliver_chat_to_live_interactive, conn._shared_chat_row = _no_terminal, _not_shared
    assert warmup_registry.get(row["id"]) is None
    assert task_store.get_chat(row["id"])
    said = await conn._heal_viewed_session({"_reconnect_waited": True} if waited else {})
    return conn, said


@pytest.mark.parametrize(("place", "back", "said", "warms"), [
    (NOBODY, False, "ready", True),
    (RUNS, False, "ready", False),
    (ENDED, False, "ready", True),
    (GRACE, True, "ready", False),
    (GRACE, False, "reconnecting", False),
    (AWAY, False, "ready", True),
    (DIRECT, False, "ready", False),
])
def test_a_send_heals_a_dead_session_and_waits_for_a_reconnecting_one(
        world, row, monkeypatch, place, back, said, warms):
    world.put(SID, place)
    world.back = back
    conn, answer = asyncio.run(_heal(world, row, monkeypatch, layer=_layer_of(world, place)))
    assert answer == said and bool(conn.warmups) is warms
    if place == GRACE:
        assert world.waits == [SID] and world.prepared == [] and world.slots.released == []
        assert world.holds(SID), "nothing of a reconnecting session is touched"


@pytest.mark.parametrize("serves", [True, False])
@pytest.mark.parametrize("branch", ["no session", "died", "runs", "a key left it"])
def test_a_shared_chats_check_is_made_on_the_session_the_heal_ends_on(world, row, monkeypatch, branch, serves):
    """Once, whichever branch brought it: a warm-up may hand back a session
    that runs for someone else."""
    world.put(SID, ENDED if branch == "died" else RUNS)
    judged, recycled = [], []

    async def scenario():
        from services.remote import compute_bootstrap
        monkeypatch.setattr(compute_bootstrap, "chat_waits", lambda chat, person=None: False)
        conn = doors.socket(world, chat_id=row["id"], session_id=None if branch == "no session" else SID,
                            layer=world.layer)

        async def _row(_cid):
            return row

        async def _facts(sid):
            return sid

        async def _none(_msg):
            return ""

        async def _warm(msg, *, background=True):
            conn.session_id = "sid-warmed"

        async def _recycle(why):
            recycled.append((conn.session_id, "key" in why))
            conn.session_id = "sid-recycled"

        def _serves(sid, facts, _chat):
            judged.append((sid, facts))
            return serves
        conn._shared_chat_row, conn._serving_facts, conn._deliver_chat_to_live_interactive = _row, _facts, _none
        conn._handle_warmup, conn._recycle_session, conn._session_serves_sender = _warm, _recycle, _serves
        conn._a_key_left_the_session = lambda: branch == "a key left it"
        assert await conn._heal_viewed_session({}) == "ready"

    asyncio.run(scenario())
    ends_on = {"no session": "sid-warmed", "died": "sid-warmed", "runs": SID, "a key left it": "sid-recycled"}[branch]
    assert judged == [(ends_on, ends_on)]
    assert recycled == [(SID, True)] * (branch == "a key left it") + [(ends_on, False)] * (not serves)


@pytest.mark.parametrize("who", ["the chat's person", "a colleague"])
def test_a_send_asks_whose_chat_it_is_before_it_closes_what_a_key_left(world, row, monkeypatch, who):
    """A key's turn left the session idle. The chat's person gets a session
    of their own. A colleague who may not start the chat again closes
    nothing, and their message comes back to them."""
    from core.session import key_rows
    world.put(SID, RUNS)
    key_rows.mark_session(SID)
    recycled: list[str] = []

    async def scenario():
        from services.remote import compute_bootstrap
        monkeypatch.setattr(compute_bootstrap, "chat_waits", lambda chat, person=None: False)
        conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=world.layer,
                            user_sub=doors.OWNER if who == "the chat's person" else "user-colleague")

        async def _none(_msg):
            return ""

        async def _recycle(why):
            recycled.append(why)
            conn.session_id = "sid-recycled"

        async def _judged(_queue_id=""):
            return "ready"
        conn._deliver_chat_to_live_interactive, conn._recycle_session = _none, _recycle
        conn._judge_the_healed_session = _judged
        return conn, await conn._heal_viewed_session({"queue_id": "q-1"})
    try:
        conn, said = asyncio.run(scenario())
    finally:
        key_rows.forget_session(SID)
    if who == "the chat's person":
        assert said == "ready" and recycled == ["a key's turn left this session idle"]
        return
    assert said == "refused" and recycled == [] and conn.session_id == SID
    assert {"type": "error", "message": "Only the person whose chat it is can do this.",
            "queue_id": "q-1"} in conn.sent
    assert world.holds(SID)


@pytest.mark.parametrize("who", ["the chat's person", "an admin"])
def test_the_judge_asks_whose_chat_it_is_before_it_closes_an_idle_session(world, row, monkeypatch, who):
    """A person's lane the agent works in as itself is judged as a shared
    chat: its person's turn gets a session of their own, and an admin, who
    may open it, may not start it again, so the idle session stays."""
    from ws import dashboard_turn_lock
    world.put(SID, RUNS)
    recycled: list[str] = []

    async def scenario():
        conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=world.layer,
                            user_sub=doors.OWNER if who == "the chat's person" else "user-another-admin")

        async def _shared(_cid):
            return row

        async def _facts(_sid):
            return SimpleNamespace(username="", payer=None)

        async def _recycle(why):
            recycled.append(why)

        async def _no_work(*_a, **_kw):
            return ""
        monkeypatch.setattr(dashboard_turn_lock, "work_line", _no_work)
        conn._shared_chat_row, conn._serving_facts, conn._recycle_session = _shared, _facts, _recycle
        conn._session_serves_sender = lambda *_a: False
        return conn, await conn._judge_the_healed_session("q-1")
    conn, said = asyncio.run(scenario())
    if who == "the chat's person":
        assert said == "ready" and len(recycled) == 1
        return
    assert said == "refused" and recycled == [] and world.holds(SID)
    assert {"type": "error", "message": "Only the person whose chat it is can do this.",
            "queue_id": "q-1"} in conn.sent


def test_an_admins_queued_message_leaves_the_owners_idle_session(world, row, monkeypatch):
    """The queued road of the same rule: the admin's message goes back to
    them with the words, and the owner's idle session stays."""
    from core.events import input_queue
    from core.events.input_queue import QueuedInput, TurnInput
    from core.session import visibility
    from ws import dashboard_chat_send
    world.put(SID, RUNS)

    async def scenario():
        conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=world.layer,
                            user_sub="user-another-admin")

        async def _may(*_a, **_kw):
            return ""

        async def _layer(_cid):
            return world.layer

        async def _facts(_sid):
            return SimpleNamespace(username="", payer=None)
        conn._revalidate_session, conn._viewer_context = (lambda: True), (lambda: None)
        conn._deny_task_continue = conn._sender_refusal = _may
        conn._resolve_layer_for_chat_async, conn._serving_facts = _layer, _facts
        conn._session_serves_sender = lambda *a: False
        monkeypatch.setattr(visibility, "can_access_chat", lambda *a, **k: True)
        monkeypatch.setattr(dashboard_chat_send._vis, "hands_over", lambda chat: True)
        return await conn._deliver_queued(row["id"], [QueuedInput(
            queue_id="q1", chat_id=row["id"], author_sub="user-another-admin",
            item=TurnInput("hi", chat_id=row["id"]))])
    assert asyncio.run(scenario()) == (input_queue.DELIVERY_GATED, "Only the person whose chat it is can do this.")
    assert world.holds(SID) and world.links.closes() == []


@pytest.mark.parametrize("queue_id", ["q-7", ""])
def test_a_send_the_drive_rule_refuses_names_its_message(world, row, queue_id):
    """A send below the role the chat takes is refused with the rule's own
    sentence. Naming the message, the refusal is the page's card on the chat
    with the text handed back, and no turn's end repaints it away; a send
    that names none gets the error and its end."""
    said = "This chat works as the agent. Typing into it takes the editor role or above on this agent."

    async def scenario():
        conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=world.layer,
                            user_sub="user-contributor")

        async def _refused(*_a, quiet=False, **_kw):
            assert quiet
            return said
        conn._deny_task_continue = _refused
        await conn._handle_chat({"type": "chat", "text": "hi", "chat_id": row["id"], "queue_id": queue_id})
        return conn
    conn = asyncio.run(scenario())
    sent = [f for f in conn.sent if f["type"] in ("error", "done")]
    if queue_id:
        assert sent == [{"type": "error", "message": said, "queue_id": queue_id, "chat_id": row["id"]}]
    else:
        assert sent == [{"type": "error", "message": said}, {"type": "done", "chat_id": row["id"]}]


def test_a_warm_up_the_drive_rule_refuses_is_a_failed_start_with_its_words(world, row, monkeypatch):
    """A message that warms a chat whose session ended meets the same rule:
    the page draws the failed start with the rule's own sentence."""
    from ws import dashboard_warmup
    said = "This chat runs as the agent itself, which takes the editor role or above."

    class _Layer:
        capabilities = SimpleNamespace(runtime=SimpleNamespace(supports_remote_execution=True))
    monkeypatch.setattr(dashboard_warmup, "acting_role_of", lambda *a, **k: "contributor")
    monkeypatch.setattr(dashboard_warmup, "resolve_execution_path", lambda *a, **k: "claude-code-cli")
    monkeypatch.setattr(dashboard_warmup, "get_execution_layer", lambda *a, **k: _Layer())
    monkeypatch.setattr("core.session.session_manager.compute_placement_for", lambda *a, **k: None)

    async def scenario():
        conn = doors.socket(world, chat_id=row["id"], session_id=None, layer=world.layer,
                            user_sub="user-contributor")

        async def _refused(*_a, quiet=False, **_kw):
            assert quiet
            return said
        conn._deny_task_continue = _refused
        verdict = await conn._do_warmup(doors.AGENT, {"chat_id": row["id"], "text": "hi", "queue_id": "q-8"})
        return conn, verdict
    conn, verdict = asyncio.run(scenario())
    assert verdict == "skip"
    assert [f for f in conn.sent if f["type"] in ("error", "warmup_failed")] == [
        {"type": "warmup_failed", "chat_id": row["id"], "error": said, "reason": "session_error"}]


def test_a_send_that_waited_already_does_not_wait_again(world, row, monkeypatch):
    """The warm-up that kicked this send waited out the same machine."""
    world.put(SID, GRACE)
    conn, answer = asyncio.run(_heal(world, row, monkeypatch, layer=world.layer, waited=True))
    assert answer == "reconnecting" and world.waits == [] and conn.warmups == []


def test_a_dead_session_is_left_for_the_warm_up_to_ask_about(world, row, monkeypatch):
    """The probe comes before its record and its slot go, and a machine that
    does not answer leaves both."""
    world.put(SID, ENDED)
    conn, _said = asyncio.run(_heal(world, row, monkeypatch, layer=world.layer))
    assert world.prepared == [] and world.slots.released == [] and world.holds(SID)
    assert conn.session_id is None and len(conn.warmups) == 1


@pytest.mark.parametrize("place", [NOBODY, ENDED])
def test_an_id_the_chat_left_gives_back_what_nobody_holds(world, row, monkeypatch, place):
    """The socket's own, not the row's: no warm-up asks about it."""
    from storage import database as task_store
    world.put(SID, place)
    task_store.update_chat(row["id"], session_id="sid-of-the-row")
    conn, _said = asyncio.run(_heal(world, row, monkeypatch, layer=world.layer))
    assert world.slots.released == ([SID] if place == NOBODY else [])
    assert conn.session_id is None and len(conn.warmups) == 1


@pytest.mark.parametrize("place", PLACES)
def test_a_message_behind_another_starter_says_when_its_machine_is_reconnecting(
        world, row, monkeypatch, place):
    from core.events import input_queue
    from ws import dashboard_turn_lock
    world.put(SID, place)
    queued: list[str] = []

    async def scenario():
        conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=_layer_of(world, place))

        async def _may(*_a, **_kw):
            return ""

        async def _free(*_a, **_kw):
            return False

        async def _item(*_a, **_kw):
            return SimpleNamespace(text="hello")

        async def _queue(_cid, _item, _qid, *, waiting="", **_kw):
            queued.append(waiting)

        async def _none(*_a, **_kw):
            return None
        monkeypatch.setattr(dashboard_turn_lock, "refuse_send", _free)
        conn._deny_task_continue, conn._prepare_turn_input = _may, _item
        conn._queue_for_next_turn, conn._enter_pump_loop, conn._drain_live_queue = _queue, _none, _none
        q = await input_queue.loaded(row["id"])
        claim = q.try_claim()
        try:
            await conn._handle_chat({"text": "hello", "chat_id": row["id"]})
        finally:
            q.release(claim, rearm=False)

    asyncio.run(scenario())
    assert queued == [input_queue.WAITING_RECONNECT if place == GRACE else ""]


# -- a turn's start -----------------------------------------------------------------

async def _turn(world, row, *, layer, waited=False):
    """What a turn's start does with the session: ``turn`` (it reaches the
    engine), ``warm`` (it starts one), ``defer`` (it waits for the machine)."""
    from ws.dashboard_chat_text import TurnDeferred
    conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=layer)
    warmed: list[str] = []

    async def _person(_cid, _sid):
        return conn.user_sub, conn.user_sub, None

    async def _warm(sid, _cid, _layer, _viewed):
        warmed.append(sid)

    conn._turn_person, conn._warm_dead_target, conn._refresh_turn_token = _person, _warm, doors.areached
    try:
        await conn._start_new_stream("hi", target_session_id=SID, target_chat_id=row["id"],
                                     target_layer=layer, reconnect_waited=waited, typed=True)
    except TurnDeferred as deferred:
        assert deferred.session_id == SID and not deferred.unanswered
        return "defer"
    except doors.Reached:
        return "turn"
    return "warm" if warmed else "nothing"


@pytest.mark.parametrize(("place", "back", "does"), [
    (NOBODY, False, "warm"),
    (RUNS, False, "turn"),
    (ENDED, False, "warm"),
    (GRACE, True, "turn"),
    (GRACE, False, "defer"),
    (AWAY, False, "warm"),
    (DIRECT, False, "turn"),
])
def test_a_turns_start(world, row, place, back, does):
    world.put(SID, place)
    world.back = back
    assert asyncio.run(_turn(world, row, layer=_layer_of(world, place))) == does
    if place == GRACE:
        assert world.waits == [SID] and world.holds(SID)


def test_a_turns_start_whose_caller_waited_already_does_not_wait_again(world, row):
    world.put(SID, GRACE)
    assert asyncio.run(_turn(world, row, layer=world.layer, waited=True)) == "defer"
    assert world.waits == []


@pytest.mark.parametrize(("place", "back", "does"), [
    (RUNS, False, "warm"), (GRACE, False, "defer"), (GRACE, True, "turn"), (AWAY, False, "warm")])
def test_a_turns_start_with_another_layer_in_hand(world, row, place, back, does):
    """The layer in hand does not hold the session: whether it runs is that
    layer's word, whether its machine is coming back is the holder's."""
    world.put(SID, place)
    world.back = back
    assert asyncio.run(_turn(world, row, layer=world.direct.layer)) == does


# -- the warm-up ------------------------------------------------------------------------

def _plan(row, **kw):
    from ws.dashboard_warmup import _WarmupPlan
    return _WarmupPlan(agent=doors.AGENT, msg={"agent": doors.AGENT, "chat_id": row["id"]}, requested_model="",
                       requested_exec_mode="", requested_theme="", warmup_role="admin",
                       effective_exec_path="claude-code-cli", permission_mode="ask", cid=row["id"], pw_task=None, **kw)


async def _warm(world, row, monkeypatch, *, layer):
    from core.session import session_manager
    from ws import dashboard, dashboard_warmup
    monkeypatch.setattr(dashboard, "_rewarm_chat_allowed", lambda *a, **k: True)
    monkeypatch.setattr(session_manager, "no_compute_for", lambda chat, **k: False)
    monkeypatch.setattr(dashboard_warmup, "layer_for_chat", lambda *a, **k: layer)
    conn = doors.socket(world, chat_id=None, session_id=None, layer=layer)

    async def _row_written(_cid, _msg):
        return None
    conn._persist_first_prompt = _row_written
    return conn, await conn._warm_existing_chat(_plan(row))


@pytest.mark.parametrize(("place", "back", "verdict"), [
    (NOBODY, False, None),
    (RUNS, False, "inline"),
    (ENDED, False, None),
    (GRACE, True, "inline"),
    (GRACE, False, "inline"),
    (AWAY, False, None),
    (DIRECT, False, "inline"),
])
def test_a_warm_up_reuses_a_live_or_reconnecting_session(world, row, monkeypatch, place, back, verdict):
    world.put(SID, place)
    world.back = back
    conn, said = asyncio.run(_warm(world, row, monkeypatch, layer=_layer_of(world, place)))
    assert said == verdict
    assert conn.session_id == (SID if verdict else None)
    assert world.waits == ([SID] if place in (ENDED, GRACE, AWAY) else [])
    assert world.prepared == [] and (world.holds(SID) or place == NOBODY)


@pytest.mark.parametrize("place", PLACES)
def test_the_kick_of_a_reused_session_says_whether_the_wait_is_over(world, row, monkeypatch, place):
    """A first message rides the reuse as a kick. It carries that the
    machine's reconnect was waited for already, when it still reconnects."""
    from core.events import input_queue
    world.put(SID, place)
    seen: list[bool] = []

    async def scenario():
        from storage.agents import agent_store
        from ws.dashboard_warmup import WarmupController
        monkeypatch.setattr(agent_store, "agent_exists", lambda slug: True)
        conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=_layer_of(world, place))

        async def _inline(_agent, _msg):
            return "inline"

        async def _none(*_a, **_kw):
            return None

        async def _chat(msg):
            seen.append(msg["_reconnect_waited"])
        conn._do_warmup, conn._handle_chat = _inline, _chat
        conn._reapply_deferred_after_warmup = _none
        conn._can_access_agent = lambda _a: True
        conn._chat_in_progress = lambda _c: False
        try:
            await WarmupController._handle_warmup(
                conn, {"agent": doors.AGENT, "chat_id": row["id"], "text": "hi"})
        finally:
            input_queue.first_turn_not_run(row["id"])

    asyncio.run(scenario())
    assert seen == [place == GRACE]


# -- a queued message ----------------------------------------------------------------------

@pytest.mark.parametrize(("place", "shared", "waits", "said"), [
    (RUNS, True, [], False),
    (GRACE, True, [SID], True),
    (NOBODY, True, [], True),
    (GRACE, False, [], False),
])
def test_a_queued_message_waits_once_on_a_shared_chat(world, row, monkeypatch, place, shared, waits, said):
    """The sender's check reads the live session, so a shared chat's
    reconnecting session is waited for ahead of it, and the turn's start is
    told (``reconnect_waited``). Any other chat leaves the wait to the start."""
    from core.session import visibility
    from ws import dashboard_chat_send
    world.put(SID, place)
    told: list[bool] = []

    async def scenario():
        conn = doors.socket(world, chat_id=None, session_id=None)

        async def _may(*_a, **_kw):
            return ""

        async def _layer(_cid):
            return world.layer

        async def _facts(_sid):
            return None

        async def _prompt(*_a, **_kw):
            return "hi", None

        async def _start(*_a, reconnect_waited=False, **_kw):
            told.append(reconnect_waited)

        async def _none(*_a, **_kw):
            return None
        conn._revalidate_session = lambda: True
        conn._viewer_context = lambda: None
        conn._deny_task_continue = conn._sender_refusal = _may
        conn._resolve_layer_for_chat_async, conn._serving_facts = _layer, _facts
        conn._push_batch_attachments, conn._prepared_prompt = _none, _prompt
        conn._start_new_stream, conn._restore_abort_flags = _start, lambda *_a: None
        monkeypatch.setattr(visibility, "can_access_chat", lambda *a, **k: True)
        monkeypatch.setattr(dashboard_chat_send._vis, "hands_over", lambda chat: shared)
        from core.events.input_queue import QueuedInput, TurnInput
        await conn._deliver_queued(row["id"], [QueuedInput(
            queue_id="q1", chat_id=row["id"], author_sub=doors.OWNER, item=TurnInput("hi", chat_id=row["id"]))])

    asyncio.run(scenario())
    assert world.waits == waits and told == [said]


# -- a call, a meeting, a voice turn -----------------------------------------------------------

@pytest.mark.parametrize(("place", "back", "heals"), [
    (NOBODY, False, True),
    (RUNS, False, False),
    (ENDED, False, True),
    (GRACE, True, False),
    (GRACE, False, False),
    (AWAY, False, True),
    (DIRECT, False, False),
])
def test_a_call_starts_its_engine_again_only_when_it_is_gone(world, monkeypatch, place, back, heals):
    from ws import phone
    world.put(SID, place)
    world.back = back

    async def scenario():
        call = phone._PhoneCall.__new__(phone._PhoneCall)
        call.session_id, call.layer = SID, _layer_of(world, place)
        call.model_name, call.route_identity, call.chat_id = doors.AGENT, None, "chat"
        monkeypatch.setattr(phone.dead_session, "settle_dead", doors.areached)
        try:
            return await call._heal_dead_process("hi")
        except doors.Reached:
            return "heals"

    assert (asyncio.run(scenario()) == "heals") is heals
    assert world.waits == ([SID] if place == GRACE else [])


@pytest.mark.parametrize(("place", "back", "restarts"), [
    (NOBODY, False, True),
    (RUNS, False, False),
    (ENDED, False, True),
    (GRACE, True, False),
    (GRACE, False, False),
    (AWAY, False, True),
])
def test_a_meetings_turn_starts_a_participant_again_only_when_it_is_gone(world, monkeypatch, place, back, restarts):
    from services.meetings import meeting_sessions
    world.put(SID, place)
    world.back = back
    monkeypatch.setitem(meeting_sessions._meeting_session_layers, SID, world.layer)
    monkeypatch.setattr(meeting_sessions, "_restart_participant", doors.areached)

    async def scenario():
        try:
            return await meeting_sessions._ready_for_turn({"id": "m"}, doors.AGENT, SID)
        except doors.Reached:
            return "restarts"

    got = asyncio.run(scenario())
    assert (got == "restarts") is restarts
    assert restarts or got is world.layer
    assert world.waits == ([SID] if place == GRACE else [])


@pytest.mark.parametrize(("place", "recent", "back", "does"), [
    (NOBODY, True, False, "heals"),
    (RUNS, True, False, "rides"),
    (ENDED, True, False, "heals"),
    (GRACE, True, True, "rides"),
    (GRACE, True, False, "refuses"),
    (GRACE, False, False, "refuses"),
    (AWAY, True, False, "heals"),
])
def test_a_spoken_turn(world, row, monkeypatch, place, recent, back, does):
    """A spoken turn must answer, so a machine away for longer than a moment
    is not waited for, and a session it still holds is never healed."""
    from core.events import chat_steer
    from core.session import session_manager
    from ws import duplex_attach, headless_resume
    world.put(SID, place)
    world.back = back
    monkeypatch.setattr(world.links, "machine_dropped_recently", lambda mid: recent)
    monkeypatch.setattr(session_manager, "no_compute_for", lambda chat, **k: False)
    monkeypatch.setattr(headless_resume, "resume_dead_session_headless", doors.areached)

    async def _refuse(_bridge):
        raise LookupError("away")
    monkeypatch.setattr(duplex_attach, "_refuse_away", _refuse)
    monkeypatch.setattr("core.session.session_state.runs_for_nobody", lambda *a, **k: False)
    bridge = SimpleNamespace(duplex_id="dx-1", chat_id=row["id"], sub=doors.OWNER)

    async def scenario():
        st = duplex_attach._AttachState(chat_id=row["id"], session_id=SID, agent=doors.AGENT, layer=world.layer)
        monkeypatch.setattr(chat_steer, "serves", _yes)
        try:
            await duplex_attach._ensure_live_session(bridge, st)
        except doors.Reached:
            return "heals"
        except LookupError:
            return "refuses"
        return "rides"

    async def _yes(_sid, _chat, _hand):
        return True

    assert asyncio.run(scenario()) == does
    if place == GRACE:
        assert world.waits == [SID] and world.holds(SID)


# -- a pick, a wake for another person: the session is acted on through its holder -------------------

def _takes(world, monkeypatch, place):
    """What the session's engine is told, on whichever layer."""
    told = []
    for name, layer in (("machine", world.layer), ("proxy", world.direct.layer)):
        async def _mode(sid, mode, name=name):
            told.append((name, sid, mode))

        async def _model(sid, model, name=name):
            told.append((name, sid, model))
        monkeypatch.setattr(layer, "change_mode", _mode)
        monkeypatch.setattr(layer, "change_model", _model)
    return told


HELD_BY = {RUNS: "machine", DIRECT: "proxy"}
OTHER = pytest.mark.parametrize("own", [True, False], ids=["its layer in hand", "another layer in hand"])


def _hand(world, place, own):
    """The layer the socket has in hand."""
    layer = _layer_of(world, place)
    other = world.layer if layer is world.direct.layer else world.direct.layer
    return layer if own else other


@pytest.mark.parametrize("place", PLACES)
@OTHER
def test_a_picked_mode_reaches_the_session_where_it_runs(world, row, monkeypatch, place, own):
    """Else the pick waits for the chat's next start."""
    world.put(SID, place)
    told = _takes(world, monkeypatch, place)
    path = "direct-llm" if place == DIRECT else "claude-code-cli"
    conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=_hand(world, place, own))

    async def _no(*_a, **_kw):
        return False
    conn._run_keeps_its_mode = conn._mode_pick_for_another = _no
    from storage import database as task_store
    task_store.update_chat(row["id"], execution_path=path)
    asyncio.run(conn._handle_mode_change({"mode": "plan", "chat_id": row["id"]}))
    deferred = conn.deferred_mode
    asyncio.run(doors.forget(SID))
    if place == DIRECT or (place == NOBODY and not own):
        # Direct LLM has no Plan: its modes are the session's, or the layer's in hand for one nobody holds.
        assert told == [] and deferred == "" and "error" in doors.types(conn)
        return
    assert told == ([(HELD_BY[place], SID, "plan")] if place == RUNS else [])
    assert deferred == ("" if place == RUNS else "plan")


@pytest.mark.parametrize("place", PLACES)
@OTHER
def test_a_picked_model_reaches_the_session_where_it_runs(world, row, monkeypatch, place, own):
    from ws import dashboard
    monkeypatch.setattr(dashboard, "_model_allowed_for_path", lambda model, path: True)
    world.put(SID, place)
    told = _takes(world, monkeypatch, place)
    conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=_hand(world, place, own))

    async def _no(*_a, **_kw):
        return False
    conn._acts_for_another = _no
    asyncio.run(conn._handle_model_change({"model": "another-model", "chat_id": row["id"]}))
    assert told == ([(HELD_BY[place], SID, "another-model")] if place in HELD_BY else [])
    assert conn.deferred_model == ("" if place in HELD_BY else "another-model")


@pytest.mark.parametrize("place", PLACES)
@OTHER
def test_a_pick_that_waited_reaches_the_session_where_it_runs(world, row, monkeypatch, place, own):
    """It stays the socket's until the session answers."""
    from ws import dashboard, dashboard_turn_lock
    monkeypatch.setattr(dashboard, "_model_allowed_for_path", lambda model, path: True)

    async def _nobody(*_a, **_kw):
        return ""
    monkeypatch.setattr(dashboard_turn_lock, "drive_refusal", _nobody)
    world.put(SID, place)
    told = _takes(world, monkeypatch, place)
    conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=_hand(world, place, own))

    async def _no(*_a, **_kw):
        return False
    conn._acts_for_another = _no
    conn.deferred_model, conn.deferred_for = "another-model", row["id"]
    # The pick wrote the chat's row when it was made (a later choice there would win).
    from storage import database as task_store
    task_store.update_chat(row["id"], model="another-model")
    asyncio.run(conn._reapply_deferred_after_warmup(row["id"]))
    assert told == ([(HELD_BY[place], SID, "another-model")] if place in HELD_BY else [])
    assert conn.deferred_model == ("" if place in HELD_BY else "another-model")


@pytest.mark.parametrize("place", PLACES)
def test_a_wake_for_another_person_runs_on_a_session_that_answers(world, row, monkeypatch, place):
    from core.session import chat_rebuild
    from ws import dashboard_server_events
    world.put(SID, place)
    monkeypatch.setattr(chat_rebuild, "carries_wake_on", lambda *a: True)
    kept = []
    monkeypatch.setattr("core.events.stream_pump.store_chat_wake", lambda cid, prompt, **kw: kept.append(prompt))
    conn = doors.socket(world, chat_id=row["id"], session_id=SID, layer=None)

    async def _row(_cid):
        return row

    async def _for(*_a):
        return {"by": ""}
    conn._judged_chat_row, conn._wake_for = _row, _for
    was = asyncio.run(dashboard_server_events.ServerNotificationController._kept_for_its_person(
        conn, {"wake_person": "another"}, row["id"], SID, "result"))
    assert was is (place not in HELD_BY) and kept == ([] if place in HELD_BY else ["result"])


# -- who else asks ---------------------------------------------------------------------------------

@pytest.mark.parametrize(("place", "alive"), [
    (NOBODY, False), (RUNS, True), (ENDED, False), (GRACE, True), (AWAY, False), (DIRECT, False)])
def test_the_page_is_told_a_process_is_alive(world, row, place, alive):
    """A Direct LLM session has no process: its chat is never locked to its
    engine by one."""
    from ws.dashboard_chat_state import chat_process_alive
    world.put(SID, place)
    path = "direct-llm" if place == DIRECT else "claude-code-cli"
    assert asyncio.run(chat_process_alive({**row, "execution_path": path})) is alive


@pytest.mark.parametrize(("place", "closes"), [
    (NOBODY, False), (RUNS, True), (ENDED, True), (GRACE, False), (AWAY, False), (DIRECT, True)])
def test_the_closer_sends_nothing_to_a_machine_that_is_not_there(world, row, place, closes):
    from core.session import chat_rebuild
    world.put(SID, place)
    was = asyncio.run(chat_rebuild.close_chat_session(row, reason="test", require_idle=False, lock=False))
    assert was is closes
    assert (world.links.closes() == [SID]) is (place in (RUNS, ENDED))
    assert (world.direct.closed == [SID]) is (place == DIRECT)
