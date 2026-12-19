"""Sender-pays session recycle on Shared-only chats.

A Shared-only chat's live session is bound to the subscription + identity of
whoever warmed it. When the chat changes hands BETWEEN turns, ``_handle_chat``
must close the live session and re-warm under the new sender — so one user's
turns never spend another user's account — and the first turn after the
change of hands carries a speaker-transition note. A send by the SAME payer
must keep the live session (no churn).

Run: env TEST_DATABASE_URL=... venv/bin/pytest tests/session/test_shared_chat_sender_recycle.py -q
"""

import uuid

import pytest

from core.events.common_events import DONE, TEXT, CommonEvent
from tests.fixtures.wake_defaults import bare
from tests.fixtures.ws_dashboard_harness import (
    FakeExecutionLayer,
    dashboard_connection,
    drain_startup,
    make_test_agent,
    run_ws_scenario,
    session_cookie,
    set_username,
    stub_dashboard_seams,
)


def _make_shared_chat(slug: str, *, session_id: str,
                      messages: tuple[tuple[str, str, str], ...] = ()) -> str:
    """Chat owned by the synthetic ``agent::{slug}``; messages carry the REAL
    author (the (role, content, author_sub) triples)."""
    from storage import database as task_store
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, f"agent::{slug}", slug, "default",
                           model="claude-test-model",
                           execution_path="claude-code-cli")
    task_store.update_chat(cid, session_id=session_id)
    for role, content, author in messages:
        task_store.add_chat_message(cid, role, content, author_sub=author)
    return cid


def _setup(monkeypatch, *, shared_only: bool = True):
    """A shared chat (a Shared-only agent's, or the shared chat of an agent
    that is not Shared-only) + a live session warmed (and paid) by
    user-admin."""
    from core.session.session_state import set_session_mode
    from services.engines import subscription_pool as sp
    from storage import database as task_store

    layer = FakeExecutionLayer()
    layer.turn_events = [
        CommonEvent(type=TEXT, data={"text": "ok"}),
        CommonEvent(type=DONE, data={}),
    ]
    stub_dashboard_seams(monkeypatch, layer)
    slug = (make_test_agent(default_scope="agent", collaborative=False) if shared_only
            else make_test_agent(default_scope="user", collaborative=True))
    set_username("user-admin", "admin")
    set_username("user-manager", "manager")
    task_store.set_user_agents("user-manager", [slug], "user-admin",
                               agent_roles={slug: "manager"})

    live_sid = str(uuid.uuid4())
    layer.alive.add(live_sid)
    set_session_mode(live_sid, "default")
    # Every real warm registers the session's security context, and the
    # recycle reads it to tell WHO the live session is bound to. Register
    # admin's so this fixture matches production; without it the identity is
    # unprovable and the recycle correctly fires for every sender.
    from auth.path_policy import SecurityContext
    from core.session.session_state import set_session_security
    set_session_security(live_sid, SecurityContext(
        role="manager", username="admin", agent=slug, is_admin_agent=False,
    ))
    cid = _make_shared_chat(slug, session_id=live_sid,
                            messages=(("user", "hi", "user-admin"),
                                      ("assistant", "hello", "")))
    sp.bind_session(live_sid, "sub-a", layer="claude-code-cli",
                    user_sub="user-admin")
    return layer, slug, live_sid, cid


def _clear_pool_maps():
    from services.engines import subscription_pool as sp
    with sp._session_maps_lock:
        sp._session_subscriptions.clear()
        sp._session_binding_ctx.clear()
        sp._session_scope_keys.clear()


async def _drain_until(ws, frame_type: str, limit: int = 40) -> list[dict]:
    frames = []
    for _ in range(limit):
        frame = await ws.next_frame()
        frames.append(frame)
        if frame.get("type") == frame_type:
            return frames
    raise AssertionError(f"no {frame_type!r} frame within {limit} frames: "
                         f"{[f.get('type') for f in frames]}")


class TestSenderChangeRecycle:
    def test_new_sender_recycles_session_and_gets_transition_note(
            self, temp_db, monkeypatch):
        layer, slug, live_sid, cid = _setup(monkeypatch)

        async def scenario():
            cookie = session_cookie(sub="user-manager", email="manager@test.com",
                                    name="Manager User", role="creator")
            async with dashboard_connection(cookie) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                # history → warmup_ready (live re-attach) → queue_snapshot
                await _drain_until(ws, "queue_snapshot")

                ws.client_send({"type": "chat", "text": "hello from B"})
                await _drain_until(ws, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

        # The A-paid session was recycled, a fresh one spawned for B …
        assert live_sid in layer.closed_sessions
        new_sids = [sid for sid, _ in layer.started if sid != live_sid]
        assert new_sids, f"no fresh session spawned (started={layer.started})"
        # … and B's turn ran on the NEW session, carrying the transition note.
        assert layer.messages, "turn was never sent to the layer"
        sent_sid, prompt = layer.messages[-1][0], layer.messages[-1][1]
        assert sent_sid == new_sids[-1]
        assert "Manager User" in prompt
        assert "hello from B" in prompt

    def test_pool_paid_handover_still_recycles(self, temp_db, monkeypatch):
        """The payer is empty when the platform/agent pool paid, so the
        billing check alone can't see a handover — the session's identity
        (JWT, OTO_* env, platform role) would silently stay user A's."""
        layer, slug, live_sid, cid = _setup(monkeypatch)
        from services.engines import subscription_pool as sp
        sp.bind_session(live_sid, "sub-pool", layer="claude-code-cli", user_sub="")

        async def scenario():
            cookie = session_cookie(sub="user-manager", email="manager@test.com",
                                    name="Manager User", role="creator")
            async with dashboard_connection(cookie) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                ws.client_send({"type": "chat", "text": "hello from B"})
                await _drain_until(ws, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

        assert sp.get_session_payer_sub(live_sid) == ""
        assert live_sid in layer.closed_sessions
        assert [sid for sid, _ in layer.started if sid != live_sid]

    def test_unprovable_identity_recycles(self, temp_db, monkeypatch):
        """No security context (e.g. a satellite session that outlived a proxy
        restart) means the live session's owner can't be established — fail
        closed: a needless respawn beats running as the previous sender."""
        layer, slug, live_sid, cid = _setup(monkeypatch)
        from core.session import session_state
        session_state._session_security.pop(live_sid, None)
        monkeypatch.setattr(
            session_state, "get_session_security", lambda sid: None,
        )

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:  # user-admin
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                ws.client_send({"type": "chat", "text": "still me"})
                await _drain_until(ws, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

        assert live_sid in layer.closed_sessions

    def test_same_payer_keeps_live_session(self, temp_db, monkeypatch):
        layer, slug, live_sid, cid = _setup(monkeypatch)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:  # user-admin
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")

                ws.client_send({"type": "chat", "text": "still me"})
                await _drain_until(ws, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

        assert layer.closed_sessions == []
        assert layer.started == []  # the live session was reused, no re-warm
        sent_sid, prompt = layer.messages[-1][0], layer.messages[-1][1]
        assert sent_sid == live_sid
        # Same sender → no transition note.
        assert "message is from" not in prompt


class TestRecycleAcrossAReconnect:
    def test_a_queued_turn_after_a_short_reconnect_still_recycles(
            self, temp_db, monkeypatch):
        """A queued message by another sender, delivered while the chat's
        machine reconnects: the delivery waits for the machine ahead of the
        sender check (once; the turn start does not wait again), then the
        check reads the live session and recycles it, so the turn never runs
        on a session warmed for someone else."""
        import asyncio

        from core.events import input_queue
        from core.events.common_events import TurnInput
        layer, slug, live_sid, cid = _setup(monkeypatch)

        async def scenario():
            cookie = session_cookie(sub="user-manager", email="manager@test.com",
                                    name="Manager User", role="creator")
            async with dashboard_connection(cookie) as ws:
                await drain_startup(ws)
                q = await input_queue.loaded(cid)
                await q.add("q-b", "user-manager", TurnInput("from B"))
                layer.alive.discard(live_sid)
                layer.reconnecting[live_sid] = 0.05
                assert await input_queue.deliver(cid)
                for _ in range(250):
                    if layer.messages:
                        break
                    await asyncio.sleep(0.02)

        run_ws_scenario(scenario)
        _clear_pool_maps()

        assert layer.reconnect_waits == [live_sid]
        assert live_sid in layer.closed_sessions
        assert layer.messages and layer.messages[-1][0] != live_sid
        assert "from B" in layer.messages[-1][1]


def _held_first_turn(gate):
    """Turn 1 streams then waits on ``gate`` (a long turn); later turns end
    at once."""
    import asyncio as _asyncio  # noqa: F401  (the gate's loop)
    calls = {"n": 0}

    def turn(sid, prompt):
        calls["n"] += 1
        first = calls["n"] == 1

        async def gen():
            yield CommonEvent(type=TEXT, data={"content": f"t{calls['n']}"})
            if first:
                await gate.wait()
            yield CommonEvent(type=DONE, data={})
        return gen()
    return turn


async def _wait_until(predicate, limit: float = 5.0):
    import asyncio
    for _ in range(int(limit / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the condition never held")


_MANAGER = dict(sub="user-manager", email="manager@test.com", name="Manager User", role="creator")


KINDS = [True, False]
_KIND_IDS = ["shared-only", "shared-chat"]


class TestATurnActsForOnePerson:
    """While one person's turn runs on a shared chat, nobody else sends into
    it or stops it: they read one sentence that names that person."""

    def test_another_persons_message_is_refused_and_comes_back(self, temp_db, monkeypatch):
        import asyncio
        layer, slug, live_sid, cid = _setup(monkeypatch)
        gate = asyncio.Event()
        layer.turn_events = _held_first_turn(gate)
        layer.steer_accepts = True
        layer.interrupt_for_queued_accepts = True
        from core.session import session_events
        cuts: list[str] = []
        monkeypatch.setattr(session_events, "note_user_message", cuts.append)

        async def scenario():
            async with dashboard_connection(session_cookie()) as admin:  # user-admin
                await drain_startup(admin)
                admin.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(admin, "queue_snapshot")
                admin.client_send({"type": "chat", "text": "start", "chat_id": cid})
                await _drain_until(admin, "text")
                async with dashboard_connection(session_cookie(**_MANAGER)) as manager:
                    await _drain_until(manager, "server_info")
                    manager.client_send({"type": "resume_chat", "chat_id": cid})
                    await _drain_until(manager, "queue_snapshot")
                    manager.client_send({"type": "chat", "text": "from B", "chat_id": cid,
                                         "queue_id": "q-b"})
                    refused = (await _drain_until(manager, "error"))[-1]
                    assert refused["queue_id"] == "q-b"
                    assert refused["message"] == (
                        "Admin User is working in this chat. Please wait until the agent has finished.")
                    assert layer.steered == []
                    assert layer.queued_interrupts == []
                    assert cuts == []
                    from core.events import input_queue
                    assert input_queue.get(cid).items == []
                    gate.set()
                await _drain_until(admin, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

        assert not any("from B" in p for _, p, _ in layer.messages)
        assert live_sid not in layer.closed_sessions

    def test_a_page_that_opens_the_chat_mid_turn_learns_whose_turn_runs(
            self, temp_db, monkeypatch):
        import asyncio
        layer, slug, live_sid, cid = _setup(monkeypatch)
        gate = asyncio.Event()
        layer.turn_events = _held_first_turn(gate)

        async def scenario():
            async with dashboard_connection(session_cookie()) as admin:  # user-admin
                await drain_startup(admin)
                admin.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(admin, "queue_snapshot")
                admin.client_send({"type": "chat", "text": "start", "chat_id": cid})
                await _drain_until(admin, "text")
                async with dashboard_connection(session_cookie(**_MANAGER)) as manager:
                    await _drain_until(manager, "server_info")
                    manager.client_send({"type": "resume_chat", "chat_id": cid})
                    history = (await _drain_until(manager, "chat_history"))[-1]
                    assert history["turn_for"] == {
                        "sub": "user-admin", "name": "Admin User", "by": "", "meeting": False,
                        "line": "Admin User is working in this chat. Please wait until the agent has finished."}
                    # The attach's own status names it too: a page that
                    # watches the chat gets the start's broadcast only after.
                    status = (await _drain_until(manager, "chat_status"))[-1]
                    assert status["turn_for"] == history["turn_for"]
                    gate.set()
                await _drain_until(admin, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

    def test_the_persons_own_message_still_steers_their_turn(self, temp_db, monkeypatch):
        import asyncio
        layer, slug, live_sid, cid = _setup(monkeypatch)
        gate = asyncio.Event()
        layer.turn_events = _held_first_turn(gate)
        layer.steer_accepts = True

        async def scenario():
            async with dashboard_connection(session_cookie()) as admin:  # user-admin
                await drain_startup(admin)
                admin.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(admin, "queue_snapshot")
                admin.client_send({"type": "chat", "text": "start", "chat_id": cid})
                await _drain_until(admin, "text")
                admin.client_send({"type": "chat", "text": "and this", "chat_id": cid,
                                   "queue_id": "q-a"})
                await _wait_until(lambda: bool(layer.steered))
                gate.set()
                await _drain_until(admin, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

        assert layer.steered == [(live_sid, "and this")]

    def test_a_turn_with_no_session_to_ask_takes_no_input(self, temp_db, monkeypatch):
        """Nothing proves whom it acts for: nobody's input enters it."""
        import asyncio
        from types import SimpleNamespace
        layer, slug, live_sid, cid = _setup(monkeypatch)
        admin = _conn_class()("user-admin", "admin", "admin", cid, slug, "", layer)
        pump = SimpleNamespace(chat_id=cid, session_id="")
        assert asyncio.run(admin._serves_me(pump)) is False
        pump.session_id = live_sid
        assert asyncio.run(admin._serves_me(pump)) is True
        _clear_pool_maps()

    def test_another_persons_press_during_the_turn_is_not_taken(self, temp_db, monkeypatch):
        import asyncio

        from storage import database as task_store
        layer, slug, live_sid, cid = _setup(monkeypatch)
        gate = asyncio.Event()
        layer.turn_events = _held_first_turn(gate)
        task_store.create_media_token("ui-tok-b", "/nowhere/poll.html", media_kind="ui",
                                      chat_id=cid)

        async def scenario():
            async with dashboard_connection(session_cookie()) as admin:  # user-admin
                await drain_startup(admin)
                admin.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(admin, "queue_snapshot")
                admin.client_send({"type": "chat", "text": "start", "chat_id": cid})
                await _drain_until(admin, "text")
                async with dashboard_connection(session_cookie(**_MANAGER)) as manager:
                    await _drain_until(manager, "server_info")
                    manager.client_send({"type": "resume_chat", "chat_id": cid})
                    await _drain_until(manager, "queue_snapshot")
                    manager.client_send({"type": "artifact_interaction", "chat_id": cid,
                                         "token": "ui-tok-b", "title": "Poll",
                                         "payload": {"vote": 1}})
                    ack = (await _drain_until(manager, "artifact_ack"))[-1]
                    assert ack["status"] == "unavailable"
                    assert ack["reason"] == (
                        "Admin User is working in this chat. Please wait until the agent has finished, then try again.")
                    gate.set()
                await _drain_until(admin, "done")

        run_ws_scenario(scenario)
        _clear_pool_maps()

        assert not any("Poll" in p for _, p, _ in layer.messages)


#: The line of the manager's turn, as the refused pages read it.
MANAGERS_TURN = {"sub": "user-manager", "name": "Manager User", "by": "", "meeting": False,
                 "line": "Manager User is working in this chat. Please wait until the agent has finished."}


def _running(cid: str, sid: str):
    """A turn running on ``sid`` for the person its context names."""
    from types import SimpleNamespace

    from core.events.stream_pump import _active_pumps
    pump = SimpleNamespace(is_done=False, session_id=sid, chat_id=cid, source_type="chat",
                           convener=None, stopped=False)
    _active_pumps[cid] = pump
    return pump


class TestEveryDoorDuringAnotherPersonsTurn:
    """The manager's turn runs. An editor is refused at every door; the
    manager acts; an admin and another manager may stop it and do nothing
    else. On a Shared-only agent's chat and on the shared chat of an agent
    that is not Shared-only alike."""

    @staticmethod
    def _world(monkeypatch, shared_only):
        from storage import database as task_store
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch, shared_only=shared_only)
        task_store.add_user_agent("user-viewer2", slug, "editor", "user-admin")
        set_username("user-viewer2", "eddie")
        _running(cid, live_sid)
        conn = _conn_class()
        people = {
            "own": conn("user-manager", "manager", "creator", cid, slug, live_sid, layer),
            "other": conn("user-viewer2", "eddie", "editor", cid, slug, live_sid, layer),
            "admin": conn("user-admin", "admin", "admin", cid, slug, live_sid, layer),
        }
        return layer, slug, live_sid, cid, people

    @pytest.mark.parametrize("shared_only", KINDS, ids=_KIND_IDS)
    def test_a_card_is_answered_by_the_turns_person_alone(self, temp_db, monkeypatch, shared_only):
        import asyncio
        layer, slug, live_sid, cid, people = self._world(monkeypatch, shared_only)

        async def scenario():
            assert await people["own"]._may_resolve_permission("req-1") is True
            for who in ("other", "admin"):
                assert await people[who]._may_resolve_permission("req-1") is False
                assert people[who].frames[-1] == {
                    "type": "card_refused", "chat_id": cid, "request_id": "req-1",
                    "message": "Manager User is working in this chat. Only Manager User can answer this."}
            assert people["own"].frames == []

        try:
            asyncio.run(scenario())
        finally:
            _end_turns()

    @pytest.mark.parametrize("shared_only", KINDS, ids=_KIND_IDS)
    def test_every_driving_frame_is_refused_to_anyone_else(self, temp_db, monkeypatch, shared_only):
        import asyncio

        from ws import wire_events as wire
        layer, slug, live_sid, cid, people = self._world(monkeypatch, shared_only)
        driving = [name for name, spec in wire.INBOUND.items() if spec.drives
                   and name not in __import__("ws.dashboard_turn_lock", fromlist=["x"]).OWN_RULE]
        assert {wire.IN_MODE_CHANGE, wire.IN_MODEL_CHANGE, wire.IN_EXECUTION_MODE_SWITCH,
                wire.IN_IMPLEMENT_PLAN, wire.IN_PTY_TAKEOVER, wire.IN_COMPACT_CONTEXT} <= set(driving)

        async def scenario():
            for name in driving:
                spec = wire.INBOUND[name]
                for who in ("other", "admin"):
                    assert await people[who]._turn_refused(spec, {"type": name, "chat_id": cid}), name
                assert people["other"].frames[-1] == {
                    "type": "turn_refused", "chat_id": cid, "turn_for": MANAGERS_TURN,
                    "message": "Manager User is working in this chat. Please wait until the agent has finished, then try again."}
                assert not await people["own"]._turn_refused(spec, {"type": name, "chat_id": cid})

        try:
            asyncio.run(scenario())
        finally:
            _end_turns()

    @pytest.mark.parametrize("shared_only", KINDS, ids=_KIND_IDS)
    def test_stop_is_the_persons_and_a_managers(self, temp_db, monkeypatch, shared_only):
        import asyncio

        from ws import dashboard_turn_lock
        layer, slug, live_sid, cid, people = self._world(monkeypatch, shared_only)

        async def scenario():
            own = await dashboard_turn_lock.stop_decision(people["own"], cid)
            admin = await dashboard_turn_lock.stop_decision(people["admin"], cid)
            assert (own.refusal, own.manager) == ("", False)
            assert (admin.refusal, admin.manager) == ("", True)
            said = (await dashboard_turn_lock.stop_decision(people["other"], cid)).refusal
            assert said == ("Manager User is working in this chat. "
                            "Only Manager User or a manager of this agent can stop the agent.")
            await people["other"]._on_abort({"type": "abort"})
            assert people["other"].frames == [
                {"type": "turn_refused", "chat_id": cid, "message": said, "turn_for": MANAGERS_TURN}]
            assert people["other"].errors == []
            assert layer.aborted == []

        try:
            asyncio.run(scenario())
        finally:
            _end_turns()

    @pytest.mark.parametrize("shared_only", KINDS, ids=_KIND_IDS)
    def test_a_send_on_every_path_is_refused(self, temp_db, monkeypatch, shared_only):
        """The idle send, a chat getting ready and the join of a chat in
        progress ask the same rule as the busy send."""
        import asyncio

        from core.events import input_queue
        layer, slug, live_sid, cid, people = self._world(monkeypatch, shared_only)
        other = people["other"]

        async def scenario():
            await other._handle_chat({"text": "hi", "chat_id": cid, "queue_id": "q-1"})
            assert other.frames[-1] == {
                "type": "error", "queue_id": "q-1", "turn_for": MANAGERS_TURN, "turn_chat": cid,
                "message": "Manager User is working in this chat. Please wait until the agent has finished."}
            assert input_queue.get(cid).items == []

        try:
            asyncio.run(scenario())
        finally:
            _end_turns()

    @pytest.mark.parametrize("shared_only", KINDS, ids=_KIND_IDS)
    def test_a_queued_message_of_another_is_not_cancelled_during_the_turn(
            self, temp_db, monkeypatch, shared_only):
        import asyncio

        from core.events import input_queue
        from core.events.common_events import TurnInput
        layer, slug, live_sid, cid, people = self._world(monkeypatch, shared_only)

        async def scenario():
            q = await input_queue.loaded(cid)
            await q.add("q-own", "user-manager", TurnInput("mine"))
            await people["admin"]._on_cancel_queued({"queue_id": "q-own", "chat_id": cid})
            assert [qi.queue_id for qi in q.items] == ["q-own"]
            await people["own"]._on_cancel_queued({"queue_id": "q-own", "chat_id": cid})
            assert q.items == []

        try:
            asyncio.run(scenario())
        finally:
            _end_turns()


def _end_turns():
    from core.events.stream_pump import _active_pumps
    _active_pumps.clear()
    _clear_pool_maps()


def _conn_class():
    from ws.dashboard_chat_send import ChatSendMixin
    from ws.dashboard_chat_support import ChatSupportMixin
    from ws.dashboard_dispatch import ClientMessageDispatcher
    from ws.dashboard_pty import PtyViewerController

    class _Conn(ClientMessageDispatcher, PtyViewerController, ChatSupportMixin, ChatSendMixin):
        """A dashboard connection's person and chat, its frames recorded."""

        def __init__(self, sub, username, role, cid, slug, sid, layer=None):
            from storage import database as task_store
            self.user_sub, self.user_role = sub, role
            # What a real socket reads at its start: the person's own assignments.
            self.agent_roles = task_store.get_user_agent_roles(sub)
            self.user_agents = list(self.agent_roles)
            self.user = {"sub": sub, "username": username, "role": role}
            self.chat_id, self.agent_name, self.session_id = cid, slug, sid
            self.layer, self.streaming = layer, False
            self.notify_connection_id = ""
            self.deferred_mode = self.deferred_for = ""
            self._warmup_task, self._warmup_chat_id, self._warmup_abort_chat = None, "", ""
            self.pending_control_requests: list = []
            self.errors: list[str] = []
            self.frames: list[dict] = []

        async def _deny_task_continue(self, cid, chat=None, *, quiet=False):
            return ""

        async def _send_error(self, text):
            self.errors.append(text)

        async def _send(self, frame):
            self.frames.append(frame)

        async def _send_pty_read_only(self, isess):
            self.frames.append({"type": "read_only"})
    return _Conn


def _the_managers_session(monkeypatch, *, shared_only: bool = True):
    """A shared chat whose live session acts for the manager."""
    from auth.path_policy import SecurityContext
    from core.session.session_state import set_session_security
    from services.engines import subscription_pool as sp
    layer, slug, live_sid, cid = _setup(monkeypatch, shared_only=shared_only)
    set_username("user-editor", "eddie")
    set_session_security(live_sid, SecurityContext(
        role="manager", username="manager", agent=slug, is_admin_agent=False,
        display_name="Mona Manager"))
    sp.bind_session(live_sid, "sub-m", layer="claude-code-cli", user_sub="user-manager")
    return layer, slug, live_sid, cid


class TestBetweenTurns:
    """With no turn running, an idle session of another person keeps its
    own: a pick goes to the chat's row, a compaction is refused."""

    def test_another_persons_mode_pick_leaves_the_live_session_its_mode(
            self, temp_db, monkeypatch):
        import asyncio

        from core.session import session_state
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch)
        conn = _conn_class()

        async def scenario():
            editor = conn("user-editor", "eddie", "member", cid, slug, live_sid, layer)
            manager = conn("user-manager", "manager", "creator", cid, slug, live_sid, layer)
            assert await manager._mode_pick_for_another(live_sid, cid, "dontAsk") is False
            assert await editor._mode_pick_for_another(live_sid, cid, "dontAsk") is True
            assert editor.deferred_mode == ""
            from core.events import chat_writer
            await chat_writer.drain(cid, timeout=5)

        asyncio.run(scenario())
        _clear_pool_maps()

        from storage import database as task_store
        assert session_state.get_session_mode(live_sid) == "default"
        assert task_store.get_chat(cid)["permission_mode"] == "dontAsk"
        assert layer.closed_sessions == []

    def test_an_admins_picks_leave_another_persons_session_as_it_is(
            self, temp_db, monkeypatch):
        """An admin is no exception: their model and mode picks go to the
        chat's row, and the session that acts for the manager keeps its own.
        The manager's own pick reaches the session."""
        import asyncio

        from core.events import chat_writer
        from core.session import session_state
        from storage import database as task_store
        from tests.fixtures.ws_dashboard_harness import TEST_MODEL
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch)
        conn = _conn_class()

        async def scenario():
            admin = conn("user-admin", "admin", "admin", cid, slug, live_sid, layer)
            await admin._handle_model_change({"model": TEST_MODEL, "chat_id": cid})
            assert await admin._mode_pick_for_another(live_sid, cid, "dontAsk") is True
            await chat_writer.drain(cid, timeout=5)
            assert layer.model_changes == [] and layer.mode_changes == []
            assert admin.frames[-2] == {"type": "model_changed", "model": TEST_MODEL, "chat_id": cid}
            manager = conn("user-manager", "manager", "creator", cid, slug, live_sid, layer)
            await manager._handle_model_change({"model": TEST_MODEL, "chat_id": cid})
            assert layer.model_changes == [(live_sid, TEST_MODEL)]

        asyncio.run(scenario())
        _clear_pool_maps()
        assert session_state.get_session_mode(live_sid) == "default"
        row = task_store.get_chat(cid)
        assert (row["model"], row["permission_mode"]) == (TEST_MODEL, "dontAsk")
        assert layer.closed_sessions == []

    def test_another_person_cannot_compact_the_persons_conversation(
            self, temp_db, monkeypatch):
        import asyncio
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch)
        conn = _conn_class()

        async def scenario():
            editor = conn("user-editor", "eddie", "member", cid, slug, live_sid, layer)
            await editor._handle_compact_context()
            assert editor.frames[-1]["message"] == (
                "This conversation runs as Mona Manager now. Send a message first, then compact.")

        asyncio.run(scenario())
        _clear_pool_maps()


class TestAServerTurnActsForItsPerson:
    def test_a_wake_for_another_person_runs_only_on_their_live_session(
            self, temp_db, monkeypatch):
        import asyncio

        from storage import database as task_store
        from ws.dashboard_chat_send import ChatSendMixin
        from ws.dashboard_server_events import ServerNotificationController
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch)

        class _Socket(ServerNotificationController, ChatSendMixin):
            def __init__(self, sub, username):
                self.user_sub, self.user_role = sub, "member"
                self.user = {"sub": sub, "username": username}
                self.chat_id, self.agent_name, self.session_id = cid, slug, live_sid

        async def scenario():
            editor = _Socket("user-editor", "eddie")
            # The manager's own wake on the manager's live session runs here.
            assert await editor._kept_for_its_person(
                {"wake_person": "user-manager"}, cid, live_sid, "result") is False
            # The admin's wake: the live session acts for the manager.
            assert await editor._kept_for_its_person(
                {"wake_person": "user-admin"}, cid, live_sid, "for admin") is True
            # A live record whose process died: kept, never warmed as this socket's.
            layer.dead_processes.add(live_sid)
            assert await editor._kept_for_its_person(
                {"wake_person": "user-manager"}, cid, live_sid, "for manager") is True
            layer.dead_processes.discard(live_sid)
            # The socket's own, and a delivery that names nobody it knows: as before.
            assert await editor._kept_for_its_person(
                {"wake_person": "user-editor"}, cid, live_sid, "x") is False
            assert await editor._kept_for_its_person({}, cid, live_sid, "x") is False

        asyncio.run(scenario())
        _clear_pool_maps()

        assert bare(task_store.claim_pending_wake_records(cid)) == [
            {"prompt": "for admin", "person": "user-admin", "role": "admin", "by": ""},
            {"prompt": "for manager", "person": "user-manager", "role": "manager", "by": ""}]


    def test_a_wake_for_this_sockets_person_never_runs_on_another_persons_session(
            self, temp_db, monkeypatch):
        """The chat's session acts for someone else by the time the wake for
        this socket's person starts: it starts nothing on that session and is
        kept for its own person."""
        import asyncio

        from storage import database as task_store
        from ws import wire_events as wire
        from ws.dashboard import _connections_by_user
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch)
        set_username("user-viewer", "vera")
        task_store.set_user_agents("user-viewer", [slug], "user-admin",
                                   agent_roles={slug: "editor"})

        async def scenario():
            cookie = session_cookie(sub="user-viewer", email="viewer@test.com",
                                    name="Viewer User", role="member")
            async with dashboard_connection(cookie) as ws:
                await drain_startup(ws)
                (conn,) = _connections_by_user.get("user-viewer", ())
                await conn._run_server_turn_or_keep(
                    "for vera", notification={"wake_person": "user-viewer"},
                    target_session_id=live_sid, target_chat_id=cid, target_layer=layer,
                    cause=wire.CAUSE_WAKE)
                # A wake that names nobody, created by this socket's person.
                await conn._run_server_turn_or_keep(
                    "vera's check back", notification={
                        "wake_person": "", "wake_by": "user-viewer", "wake_role": "editor"},
                    target_session_id=live_sid, target_chat_id=cid, target_layer=layer,
                    cause=wire.CAUSE_WAKE)
                await asyncio.sleep(0.05)

        run_ws_scenario(scenario)
        _clear_pool_maps()
        assert [m for m in layer.messages if "vera" in m[1]] == []
        assert [(r["prompt"], r["person"], r["by"], r["role"])
                for r in task_store.claim_pending_wake_records(cid)] == [
            ("for vera", "user-viewer", "", "editor"),
            ("vera's check back", "", "user-viewer", "editor")]


class TestWhatATurnCarries:
    def test_a_typed_turn_carries_only_its_persons_notes(self, temp_db, monkeypatch):
        """And the agent's own: a meeting the agent convened is context for
        the chat's next typed turn, whoever types."""
        import asyncio

        from storage import database as task_store
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch)
        task_store.append_pending_delegate_wake(cid, "ADMIN NOTE", person="user-admin",
                                                role="admin", note=True)
        task_store.append_pending_delegate_wake(cid, "AGENT NOTE", note=True)
        task_store.append_pending_delegate_wake(cid, "MANAGER NOTE", person="user-manager",
                                                role="manager", note=True)
        manager = _conn_class()("user-manager", "manager", "creator", cid, slug, live_sid, layer)
        text = asyncio.run(manager._with_pending_notes(cid, "hi"))
        _clear_pool_maps()
        assert text == "AGENT NOTE\n\nMANAGER NOTE\n\nhi"
        assert task_store.claim_pending_notes(cid) == ["ADMIN NOTE"]

    def test_a_terminals_handed_back_prompt_never_joins_a_running_turn(self, monkeypatch):
        import asyncio

        from core.session import chat_rebuild, interactive_session, session_delivery
        seen: list[dict] = []

        async def _ladder(chat_id, text, **kw):
            seen.append(kw)
            return session_delivery.DeliveryOutcome("none", chat_id=chat_id)
        monkeypatch.setattr(session_delivery, "deliver_prompt", _ladder)
        for judged in (True, False):
            monkeypatch.setattr(chat_rebuild, "judged_chat", lambda cid, j=judged: j)
            sess = type("S", (), {"session_id": "s-term", "chat_id": "c-pool"})()
            asyncio.run(interactive_session._redeliver_pending(
                sess, [{"chat_id": "c-pool", "text": "a result", "source": "delegate_result"}]))
        assert [kw["allow_live_turn"] for kw in seen] == [False, True]

    def test_a_stored_wake_a_terminal_hands_back_untyped_is_kept_as_it_was(self, monkeypatch):
        """It goes back with its own person and creator, and the chat's
        replay runs once the terminal is gone."""
        import asyncio

        from core.events import stream_pump
        from core.session import chat_rebuild, interactive_session, session_delivery
        from services.scheduler import delivery
        stored: list[tuple] = []
        replays: list[str] = []

        async def _ladder(chat_id, text, **kw):
            return session_delivery.DeliveryOutcome("none", chat_id=chat_id)

        async def _store(chat_id, wakes, **kw):
            stored.append((chat_id, tuple(wakes), kw["person"], kw["role"], kw["by"]))
            return True
        monkeypatch.setattr(session_delivery, "deliver_prompt", _ladder)
        monkeypatch.setattr(delivery, "_store_undelivered_wakes", _store)
        monkeypatch.setattr(stream_pump, "replay_noted_wakes", replays.append)
        monkeypatch.setattr(chat_rebuild, "judged_chat", lambda cid: True)
        sess = type("S", (), {"session_id": "s-term", "chat_id": "c-pool"})()
        record = {"prompt": "a result", "person": "u-p", "role": "editor", "by": ""}
        asyncio.run(interactive_session._redeliver_pending(sess, [
            {"chat_id": "c-pool", "text": "[fenced] a result", "source": "delegate_result_replay",
             "record": record}]))
        assert stored == [("c-pool", ("a result",), "u-p", "editor", "")]
        assert replays == ["c-pool"]


class TestEachDoorReadsTheOneAnswer:
    """The doors this round names, each on the manager's running or starting
    turn, refused to anyone else and taken by its person."""

    @staticmethod
    def _world(monkeypatch, *, running: bool = True, shared_only: bool = True):
        from storage import database as task_store
        layer, slug, live_sid, cid = _the_managers_session(monkeypatch, shared_only=shared_only)
        task_store.add_user_agent("user-viewer2", slug, "editor", "user-admin")
        set_username("user-viewer2", "eddie")
        task_store.upsert_user("user-mgr2", "mgr2@x.test", "Second Manager", "member")
        task_store.add_user_agent("user-mgr2", slug, "manager", "user-admin")
        if running:
            _running(cid, live_sid)
        conn = _conn_class()
        people = {
            "own": conn("user-manager", "manager", "creator", cid, slug, live_sid, layer),
            "other": conn("user-viewer2", "eddie", "editor", cid, slug, live_sid, layer),
            "manager": conn("user-mgr2", "mgr2", "member", cid, slug, live_sid, layer),
            "admin": conn("user-admin", "admin", "admin", cid, slug, live_sid, layer),
        }
        return layer, slug, live_sid, cid, people

    @staticmethod
    def _run(scenario):
        import asyncio
        try:
            asyncio.run(scenario())
        finally:
            _end_turns()
            from core.events import input_queue
            input_queue._registry.clear()

    def test_a_frame_that_acts_on_this_chat_is_judged_on_it_whatever_chat_it_names(
            self, temp_db, monkeypatch):
        from ws import dashboard_turn_lock, wire_events as wire
        layer, slug, live_sid, cid, people = self._world(monkeypatch)

        async def scenario():
            for kind in (wire.IN_IMPLEMENT_PLAN, wire.IN_COMPACT_CONTEXT, wire.IN_SWITCH_ENGINE):
                spec = wire.INBOUND[kind]
                assert await people["other"]._turn_refused(spec, {"type": kind, "chat_id": "c-elsewhere"})
                assert people["other"].frames[-1]["message"] == dashboard_turn_lock.OTHER_CHAT
                if kind == wire.IN_SWITCH_ENGINE:
                    # On its own chat the switch takes its own rule (the Stop's).
                    assert not await people["other"]._turn_refused(spec, {"type": kind, "chat_id": cid})
                    continue
                assert await people["other"]._turn_refused(spec, {"type": kind, "chat_id": cid})
                assert people["other"].frames[-1]["message"].startswith("Manager User is working")
            assert layer.closed_sessions == []

        self._run(scenario)

    def test_the_stream_walk_asks_the_rule_before_any_handler(self, temp_db, monkeypatch):
        import asyncio
        import json

        from ws import wire_events as wire
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        other = people["other"]
        ran = []

        async def _holds():
            return True

        async def _handler(msg, *, stream=None):
            ran.append(msg)
        other._session_still_holds = _holds
        spec = wire.INBOUND[wire.IN_MODE_CHANGE]
        setattr(other, spec.handler, _handler)

        async def scenario():
            task = asyncio.get_running_loop().create_future()
            task.set_result(json.dumps({"type": wire.IN_MODE_CHANGE, "mode": "plan", "chat_id": cid}))
            from core.events.stream_pump import _active_pumps
            from ws.dashboard_chat_stream import ChatStreamMixin
            await ChatStreamMixin._stream_client_message(other, task, _active_pumps[cid], None, None, {})
            assert ran == []
            assert other.frames[-1]["type"] == "turn_refused"

        self._run(scenario)

    @pytest.mark.parametrize("running", [True, False], ids=["during the turn", "between turns"])
    def test_another_persons_mode_pick_never_reaches_the_persons_session(
            self, temp_db, monkeypatch, running):
        """During the manager's turn an editor's pick is refused and stored
        nowhere. Between turns it goes to the chat's row alone: the live
        session keeps its mode, and the chat's next session starts in it."""
        from core.events import chat_writer
        from core.session import session_state
        from storage import database as task_store
        from ws import dashboard_chat_move
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=running)
        session_state.set_session_mode(live_sid, "default")
        before = task_store.get_chat(cid)["permission_mode"]

        async def _here(conn, chat_id):
            return ""          # the chat's session is not on another person's computer
        monkeypatch.setattr(dashboard_chat_move, "drive_refusal", _here)

        async def scenario():
            await people["other"]._dispatch_client_message(
                {"type": "mode_change", "mode": "dontAsk", "chat_id": cid})
            await chat_writer.drain(cid, timeout=5)
            refused = [f for f in people["other"].frames if f["type"] == "turn_refused"]
            assert bool(refused) is running

        self._run(scenario)
        assert session_state.get_session_mode(live_sid) == "default"
        assert layer.mode_changes == [] and layer.closed_sessions == []
        assert task_store.get_chat(cid)["permission_mode"] == (before if running else "dontAsk")

    def test_a_send_between_two_turns_of_a_stream_is_refused(self, temp_db, monkeypatch):
        from core.events import input_queue
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        other = people["other"]
        other.streaming = True

        async def scenario():
            await other._on_chat({"type": "chat", "text": "hi", "chat_id": cid, "queue_id": "q-2"})
            assert other.frames[-1]["turn_for"] == MANAGERS_TURN
            assert input_queue.get(cid).items == []

        self._run(scenario)

    def test_a_join_of_a_chat_in_progress_is_refused(self, temp_db, monkeypatch):
        from core.events import input_queue
        from ws.dashboard_warmup import WarmupController
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        other = people["other"]
        other._view_only = False

        async def _resume(msg):
            other.chat_id = msg["chat_id"]

        other._handle_resume_chat = _resume
        other._register_notify_queue = lambda: None

        async def scenario():
            await WarmupController._join_chat_in_progress(other, cid, {"text": "hi", "queue_id": "q-3"})
            assert other.frames[-1]["queue_id"] == "q-3"
            assert other.frames[-1]["turn_for"] == MANAGERS_TURN
            assert input_queue.get(cid).items == []

        self._run(scenario)

    @pytest.mark.parametrize("state", ["running", "first turn", "delivering", "warm-up with a message"])
    def test_a_warm_up_that_carries_a_message_is_refused_before_its_row(
            self, temp_db, monkeypatch, state):
        """A page with no live session sends its text with its warm-up. On a
        shared chat where another person's turn runs or starts, the page
        joins the chat, the text goes back to its composer and no row of it
        is written."""
        from core.events import input_queue
        from core.session import session_delivery
        from storage import database as task_store
        from ws.dashboard_warmup import WarmupController
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=state == "running")
        other = people["other"]
        other._view_only = False
        other._can_access_agent = lambda agent: True

        async def _resume(msg):
            other.chat_id = msg["chat_id"]

        other._handle_resume_chat = _resume
        other._register_notify_queue = lambda: None
        other._chat_in_progress = WarmupController._chat_in_progress
        other._join_chat_in_progress = lambda cid, msg: WarmupController._join_chat_in_progress(
            other, cid, msg)
        if state == "first turn":
            input_queue.hold_first_turn(cid, "user-manager")
        if state == "delivering":
            session_delivery._delivering[cid] = ("user-manager", "")
        if state == "warm-up with a message":
            from core.session import warmup_registry
            entry = warmup_registry.InflightWarmup(chat_id=cid, user_sub="user-manager", agent=slug)
            entry.prompt_for = "user-manager"
            monkeypatch.setitem(warmup_registry._inflight, cid, entry)
        before = task_store.get_last_chat_message_id(cid)

        async def scenario():
            await WarmupController._handle_warmup(other, {
                "type": "warmup", "agent": slug, "chat_id": cid, "text": "hi", "queue_id": "q-w"})
            assert other.frames[-1]["queue_id"] == "q-w"
            assert other.frames[-1]["turn_for"] == MANAGERS_TURN
            assert input_queue.get(cid).items == []

        try:
            self._run(scenario)
        finally:
            input_queue._first_turns.pop(cid, None)
            session_delivery._delivering.pop(cid, None)
        assert task_store.get_last_chat_message_id(cid) == before

    def test_a_warm_up_that_carries_a_message_is_its_persons_turn_from_its_start(
            self, temp_db, monkeypatch):
        """While its session is built, the one answer names its person. A
        warm-up with no message is no turn."""
        from core.session import turn_holder
        from ws.dashboard_warmup import WarmupController
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)
        own = people["own"]
        own._can_access_agent = lambda agent: True
        own._chat_in_progress = WarmupController._chat_in_progress
        own._warmup_in_flight = False
        seen = []

        async def _do_warmup(agent, msg):
            seen.append(turn_holder.live({"id": cid, "session_id": ""}))
            return "skip"
        own._do_warmup = _do_warmup

        async def scenario():
            await WarmupController._handle_warmup(own, {
                "type": "warmup", "agent": slug, "chat_id": cid, "text": "hi"})
            assert seen[0] is not None and seen[0].person == "user-manager"
            assert turn_holder.live({"id": cid, "session_id": ""}) is None
            seen.clear()
            await WarmupController._handle_warmup(own, {"type": "warmup", "agent": slug, "chat_id": cid})
            assert seen == [None]

        self._run(scenario)

    def test_a_warm_ups_execution_mode_is_left_as_it_is_during_another_persons_turn(
            self, temp_db, monkeypatch):
        from ws.dashboard_warmup import WarmupController
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        seen = []

        async def _do_warmup(agent, msg):
            seen.append(msg.get("execution_mode"))
            return "skip"
        for who in ("own", "other"):
            people[who]._can_access_agent = lambda agent: True
            people[who]._chat_in_progress = WarmupController._chat_in_progress
            people[who]._warmup_in_flight = False
            people[who]._do_warmup = _do_warmup

        async def scenario():
            for who in ("other", "own"):
                await WarmupController._handle_warmup(people[who], {
                    "type": "warmup", "agent": slug, "chat_id": cid, "execution_mode": "interactive"})
            assert seen == ["", "interactive"]

        self._run(scenario)

    def test_a_location_answer_is_refused_to_anyone_else(self, temp_db, monkeypatch):
        from ws import dashboard_prompts
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        other = people["other"]
        other._view_only = False
        answered = []
        monkeypatch.setattr(dashboard_prompts, "resolve_location",
                            lambda rid, data: answered.append(rid) or True)

        async def scenario():
            await dashboard_prompts.PromptController._on_location_response(
                other, {"request_id": "loc-1", "lat": 1, "lng": 2})
            assert answered == []
            assert other.frames[-1]["type"] == "card_refused"

        self._run(scenario)

    def test_a_manager_of_the_agent_interrupts_a_terminal_turn_and_nothing_more(
            self, temp_db, monkeypatch):
        """A manager who is no platform admin stops another person's terminal
        turn on a shared chat. An admin on a person's own chat is the
        terminal's controller's to stop, as before."""
        from types import SimpleNamespace

        from storage import database as task_store
        from ws import dashboard_dispatch
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        interrupted = []
        term = SimpleNamespace(alive=True, chat_id=cid, session_id=live_sid, created_at=0.0, _prompt_queue=[], limit_mark=None, turn_open=True,
                               interrupt_turn=lambda: interrupted.append(live_sid),
                               may_drive=lambda sub: sub == "user-manager")
        monkeypatch.setitem(dashboard_dispatch.interactive_session._sessions, live_sid, term)
        team = make_test_agent(default_scope="user", collaborative=True)
        own_cid = "c-own-of-manager"
        task_store.create_chat(own_cid, "user-manager", team, "default")

        async def scenario():
            await people["manager"]._on_abort({"type": "abort"})
            assert interrupted == [live_sid]
            admin = people["admin"]
            admin.chat_id, admin.agent_name = own_cid, team
            term.chat_id = own_cid
            await admin._on_abort({"type": "abort"})
            assert interrupted == [live_sid]
            assert admin.frames[-1] == {"type": "read_only"}

        self._run(scenario)

    def test_a_send_while_a_turn_is_brought_up_is_refused_and_nothing_waits(
            self, temp_db, monkeypatch):
        from core.events import input_queue
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)

        async def scenario():
            q = await input_queue.loaded(cid)
            assert q.try_claim("user-manager") is not None
            await people["other"]._handle_chat({"text": "hi", "chat_id": cid, "queue_id": "q-4"})
            assert people["other"].frames[-1]["turn_for"] == MANAGERS_TURN
            assert q.items == []

        self._run(scenario)

    def test_a_press_holds_the_chat_for_its_person_before_its_row(self, temp_db, monkeypatch):
        from core.events import input_queue
        from ws import dashboard_turn_lock
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)

        async def scenario():
            held, why = await dashboard_turn_lock.claim_for_press(people["own"], cid)
            assert why == "" and input_queue.claimed_for(cid) == ("user-manager", "")
            refused, said = await dashboard_turn_lock.claim_for_press(people["other"], cid)
            assert refused is None and said.startswith("Manager User is working")
            dashboard_turn_lock.release_framed({"_framed_claim": held})
            assert input_queue.claimed_for(cid) is None

        self._run(scenario)

    def test_a_press_that_fails_under_its_claim_leaves_the_chat_held_by_nobody(self, temp_db, monkeypatch):
        """The rule's read under the claim fails, or the press's row is not
        written: the claim is given back on the way out."""
        from core.events import chat_writer, input_queue
        from ws import dashboard_turn_lock
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)
        own = people["own"]

        async def _fails(*a, **kw):
            raise RuntimeError("the store answers nothing")

        async def _ack(*a, **kw):
            return None

        async def scenario():
            with monkeypatch.context() as m:
                m.setattr(dashboard_turn_lock, "drive_refusal", _fails)
                with pytest.raises(RuntimeError):
                    await dashboard_turn_lock.claim_for_press(own, cid)
            assert input_queue.claimed_for(cid) is None
            held, why = await dashboard_turn_lock.claim_for_press(own, cid)
            assert why == "" and input_queue.claimed_for(cid) == ("user-manager", "")
            with monkeypatch.context() as m:
                m.setattr(chat_writer, "submit", _fails)
                with pytest.raises(RuntimeError):
                    await own._run_framed(_ack, "pressed", cid, held, lambda: None, "artifact_row")
            assert input_queue.claimed_for(cid) is None

        self._run(scenario)

    def test_a_stop_reads_what_runs_again_before_it_acts(self, temp_db, monkeypatch):
        """Allowed with no turn running, the Stop reads again after its first
        await: a turn of another person started meanwhile is not stopped."""
        from core.events import input_queue
        from services.engines import subscription_pool
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)
        other = people["other"]

        async def _continuation(chat_id, person):
            input_queue.get(cid).try_claim("user-manager")
            return False
        monkeypatch.setattr(subscription_pool, "stop_continuation", _continuation)

        async def scenario():
            await other._on_abort({"type": "abort"})
            assert other.frames[-1]["type"] == "turn_refused"
            assert other.frames[-1]["turn_for"]["sub"] == "user-manager"

        self._run(scenario)

    def test_a_server_turn_holds_the_chat_for_its_wakes_person(self, temp_db, monkeypatch):
        from core.events import input_queue
        from ws.dashboard_server_events import ServerNotificationController
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)
        own = people["own"]
        seen = []

        async def _start(prompt, **kw):
            seen.append(input_queue.claimed_for(cid))
            return None
        own._start_new_stream = _start
        own._shows_chat = lambda chat_id: False

        async def scenario():
            await ServerNotificationController._run_server_turn(
                own, "a result", target_session_id=live_sid, target_chat_id=cid, target_layer=layer,
                cause="delegate_result", wake_person="user-manager", wake_by="")
            assert seen == [("user-manager", "")]

        self._run(scenario)

    def test_cancel_all_drops_the_turns_presses_for_its_person_alone(self, temp_db, monkeypatch):
        from types import SimpleNamespace
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        dropped = []
        stream = SimpleNamespace(pump=SimpleNamespace(chat_id=cid, cancel_all_artifacts=lambda: dropped.append(1)))
        for who in ("own", "other"):
            people[who]._cancel_artifacts = lambda chat_id: None

        async def scenario():
            await people["other"]._on_cancel_all_queued({"type": "cancel_all_queued"}, stream=stream)
            assert dropped == []
            await people["own"]._on_cancel_all_queued({"type": "cancel_all_queued"}, stream=stream)
            assert dropped == [1]

        self._run(scenario)

    def test_a_plans_start_holds_the_chat_for_its_person_from_its_first_step(self, temp_db, monkeypatch):
        """It closes the chat's session and starts one under the chat's claim
        for its person; a chat another starter holds is refused and nothing
        is closed."""
        from core.events import input_queue
        from core.session import chat_rebuild
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)
        own = people["own"]
        seen = []

        async def _close(chat, **kw):
            seen.append(input_queue.claimed_for(cid))
        monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)

        async def _start(*a, **kw):
            raise RuntimeError("the start is not this test's")
        own._create_or_resume_session = _start

        async def scenario():
            await own._handle_implement_plan({"plan_path": "plans/p.md", "mode": "dontAsk"})
            assert seen == [("user-manager", "")]
            assert input_queue.claimed_for(cid) is None
            q = await input_queue.loaded(cid)
            q.try_claim("user-viewer2")
            seen.clear()
            await own._handle_implement_plan({"plan_path": "plans/p.md", "mode": "dontAsk"})
            assert seen == [] and own.errors

        self._run(scenario)

    def test_between_turns_an_admins_compaction_reaches_no_one_elses_session(self, temp_db, monkeypatch):
        """An admin is no exception: a session that acts for another person is
        not compacted on that person's account, and a pick goes to the row."""
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)
        compacted = []

        async def _compact(sid):
            compacted.append(sid)
            return {"post_tokens": 10}
        layer.compact = _compact
        admin = people["admin"]

        async def scenario():
            assert await admin._acts_for_another(live_sid)
            await admin._handle_compact_context()
            assert compacted == []
            assert admin.frames[-1]["message"].startswith("This conversation runs as ")

        self._run(scenario)

    def test_a_compaction_holds_the_chat_for_its_person(self, temp_db, monkeypatch):
        from core.events import input_queue
        layer, slug, live_sid, cid, people = self._world(monkeypatch, running=False)
        seen = []

        async def _compact(sid):
            seen.append(input_queue.claimed_for(cid))
            return {"post_tokens": 10}
        layer.compact = _compact

        async def scenario():
            await people["own"]._handle_compact_context()
            assert seen == [("user-manager", "")]
            assert input_queue.claimed_for(cid) is None
            q = await input_queue.loaded(cid)
            q.try_claim("user-viewer2")
            await people["own"]._handle_compact_context()
            assert seen == [("user-manager", "")]
            assert people["own"].frames[-1]["message"] == "Cannot compact while the agent is working."

        self._run(scenario)

    def test_a_deferred_pick_lands_on_the_row_alone_during_another_persons_turn(
            self, temp_db, monkeypatch):
        from storage import database as task_store
        from ws.dashboard_warmup_spawn import WarmupSpawn
        layer, slug, live_sid, cid, people = self._world(monkeypatch)
        other = people["other"]
        other.deferred_mode, other.deferred_model, other.deferred_for = "plan", "", cid

        async def _stands(chat_id, bound, column, pick):
            return True
        other._deferred_pick_stands = _stands

        async def scenario():
            await WarmupSpawn._reapply_deferred_after_warmup(other, cid, from_warmup=True)
            assert layer.mode_changes == []
            assert task_store.get_chat(cid)["permission_mode"] == "plan"

        self._run(scenario)
