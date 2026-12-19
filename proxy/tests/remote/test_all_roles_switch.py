"""An admin machine's "Every role of its agents runs here": the column and
its forward migration, the store, and the admin route. The placement it
decides is tested beside the resolver
(``tests/execution/test_resolve_execution_target_role.py``) and the guard
(``tests/remote/test_placement.py``)."""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from storage import remote_store
from storage.pg import get_conn


def test_the_column_is_added_forward_and_an_existing_machine_is_off(temp_db):
    """An install upgraded from 1.9.0 has no ``all_roles_run_here``: the
    start's migration adds it off on every existing machine, and a run on a
    database that has it keeps an admin's choice."""
    from storage import pg
    from storage.remote_schema import migrate_remote
    machine = remote_store.create_remote_machine(
        machine_id=str(uuid.uuid4()), name=f"rack-{uuid.uuid4().hex[:6]}",
        registered_by="user-sub-admin")
    try:
        with get_conn() as conn:
            conn.execute("ALTER TABLE remote_machines DROP COLUMN IF EXISTS all_roles_run_here")
            migrate_remote(conn)
            conn.commit()
        # The DROP and the ADD moved the column to the row's end: every pooled
        # session's cached plan of a SELECT * is stale, so the pools close.
        pg.close_pool(timeout=2.0)
        assert remote_store.get_remote_machine(machine["id"])["all_roles_run_here"] is False
        remote_store.set_all_roles_run_here(machine["id"], True)
        with get_conn() as conn:
            migrate_remote(conn)
            conn.commit()
        assert remote_store.get_remote_machine(machine["id"])["all_roles_run_here"] is True
        assert next(m for m in remote_store.get_all_remote_machines()
                    if m["id"] == machine["id"])["all_roles_run_here"] is True
        remote_store.set_all_roles_run_here(machine["id"], False)
        assert remote_store.get_remote_machine(machine["id"])["all_roles_run_here"] is False
    finally:
        pg.close_pool(timeout=2.0)


def _app(monkeypatch, *, role, machine):
    from api.remote import remote_machines as rm
    from auth.providers import UserContext, get_current_user

    user = UserContext(sub="user-sub-x", email="x@test.com", name="X", role=role,
                       agents=[], agent_roles={})

    async def _stub_user():
        return user

    from services.remote import machine_sessions
    writes: list = []
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda mid: dict(machine) if mid == machine["id"] else None)
    monkeypatch.setattr(remote_store, "set_all_roles_run_here",
                        lambda mid, on: writes.append((mid, on)))

    async def _stopped(mid):
        writes.append((mid, "stop"))
        return 0
    monkeypatch.setattr(machine_sessions, "every_role_switched_off", _stopped)
    app = FastAPI()
    app.include_router(rm.router)
    app.dependency_overrides[get_current_user] = _stub_user
    return TestClient(app), writes


_RACK = {"id": "m-1", "name": "rack", "pairing_scope": "admin", "registered_by": "user-sub-x"}
_URL = "/v1/admin/remote-machines/{}/all-roles"


def test_an_admin_turns_it_on_and_off(monkeypatch):
    client, writes = _app(monkeypatch, role="admin", machine=_RACK)
    r = client.put(_URL.format("m-1"), json={"enabled": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "all_roles_run_here": True}
    r = client.put(_URL.format("m-1"), json={"enabled": False})
    assert r.status_code == 200 and r.json() == {"ok": True, "all_roles_run_here": False}
    # Off, after the row is written, the sessions the guard now refuses stop.
    assert writes == [("m-1", True), ("m-1", False), ("m-1", "stop")]


def test_a_personal_machine_a_missing_one_and_a_non_admin_are_refused(monkeypatch):
    mine = dict(_RACK, pairing_scope="user")
    client, writes = _app(monkeypatch, role="admin", machine=mine)
    r = client.put(_URL.format("m-1"), json={"enabled": True})
    assert r.status_code == 403
    assert r.json()["detail"] == ("This setting is for the machines an admin paired for the "
                                  "platform. A person's own computer runs only their chats.")
    assert client.put(_URL.format("m-gone"), json={"enabled": True}).status_code == 404
    creator, creator_writes = _app(monkeypatch, role="creator", machine=_RACK)
    assert creator.put(_URL.format("m-1"), json={"enabled": True}).status_code == 403
    assert writes == [] and creator_writes == []


# -- the switch turned off stops the sessions it no longer admits --------------------

_OFFICE = "m-office-0123456789"


def _office_world(monkeypatch, *, shared_only: bool = False):
    """An admin machine with the switch on, an agent whose default it is, a
    member (contributor) and a manager on it, and the sessions they hold
    there as the platform's stop reads them. The stop itself records what it
    was handed and runs each session's own follow-up."""
    from types import SimpleNamespace

    from core.session import session_state
    from services.agents import offboarding_sessions as closer
    from storage import database as db
    from storage.identity import db_users
    from tests.fixtures.ws_dashboard_harness import make_test_agent
    with get_conn() as conn:
        conn.execute("INSERT INTO remote_machines (id, name, registered_by, pairing_scope, created_at) "
                     "VALUES (%s, 'Office PC', 'user-admin', 'admin', '2026-12-01T00:00:00+00:00')", (_OFFICE,))
        conn.commit()
    remote_store.set_all_roles_run_here(_OFFICE, True)
    slug = make_test_agent(**({"default_scope": "agent", "collaborative": False} if shared_only else {}))
    from storage.agents import agent_store
    agent_store.update_agent(slug, execution_target=_OFFICE)
    db_users.add_user_agent("user-viewer", slug, "contributor", "user-admin")
    db_users.add_user_agent("user-manager", slug, "manager", "user-admin")
    from core.session.visibility import shared_chat_owner
    owner_of_member_chat = shared_chat_owner(slug) if shared_only else "user-viewer"
    places = {"s-member": _OFFICE, "s-owner": _OFFICE, "s-pre": _OFFICE, "s-elsewhere": "local",
              "s-run": _OFFICE}
    db.create_chat("c-member", owner_of_member_chat, slug)
    db.update_chat("c-member", session_id="s-member", execution_target=_OFFICE)
    db.create_chat("c-owner", "user-manager", slug)
    db.update_chat("c-owner", session_id="s-owner", execution_target=_OFFICE)
    live = [closer.Live("s-member", slug, closer.POOL, "contributor", "user-viewer", ""),
            closer.Live("s-owner", slug, closer.POOL, "manager", "user-manager", ""),
            closer.Live("s-pre", slug, closer.PREWARM, "contributor", "user-viewer", ""),
            closer.Live("s-elsewhere", slug, closer.POOL, "contributor", "user-viewer", ""),
            closer.Live("s-run", slug, closer.WORKER, "contributor", "user-viewer", "")]
    monkeypatch.setattr(closer, "live_sessions", lambda: live)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: SimpleNamespace(
        placement=SimpleNamespace(machine_id=places[sid] if places.get(sid) != "local" else ""))
        if sid in places else None)
    stopped: dict = {}

    async def _close_sessions(victims, why, *, reason, revoked, after=None):
        stopped.update(victims=[v.session_id for v in victims], reason=reason, revoked=revoked)
        for v in victims:
            await after(v)
    monkeypatch.setattr(closer, "close_sessions", _close_sessions)
    remote_store.set_all_roles_run_here(_OFFICE, False)
    return slug, stopped


def _lines(chat_id: str) -> list[str]:
    import json

    from storage import database as db
    return [json.loads(m["event_data"]).get("message") for m in db.get_chat_messages(chat_id)
            if m.get("event_type") == "system"]


@pytest.mark.parametrize("shared_only", [False, True], ids=["a person's own chat", "a shared chat"])
def test_turning_the_switch_off_stops_the_sessions_it_no_longer_admits(temp_db, monkeypatch, shared_only):
    """The member's chat session and pre-warm on the machine stop at once
    through the platform's one stop, and the chat says so in one line, with
    the background work that ended. The owner's session, a session elsewhere
    and a task's run go on. A start that read the switch on is refused at its
    registration."""
    import asyncio

    from core.events.bg_command_state import (
        get_bg_command_registry,
        reset_bg_command_registry,
    )
    from core.session import session_state
    from services.remote import machine_sessions
    slug, stopped = _office_world(monkeypatch, shared_only=shared_only)
    get_bg_command_registry("s-member").register_spawn("b-1", "toolu_1", description="build site")
    try:
        assert asyncio.run(machine_sessions.every_role_switched_off(_OFFICE)) == 2
    finally:
        reset_bg_command_registry("s-member")
    assert stopped == {"victims": ["s-member", "s-pre"], "reason": machine_sessions.ROLES_OFF, "revoked": False}
    whom = "people below Manager" if shared_only else "your role"
    assert _lines("c-member") == [
        f"Office PC no longer runs this agent for {whom}. This chat was stopped there. "
        'Your next message continues it in its default place. This ended background work: "build site".']
    assert _lines("c-owner") == []
    assert slug in session_state._setup_changes


def test_turning_the_switch_on_stops_nothing(temp_db, monkeypatch):
    import asyncio

    from services.remote import machine_sessions
    _slug, stopped = _office_world(monkeypatch)
    remote_store.set_all_roles_run_here(_OFFICE, True)
    assert asyncio.run(machine_sessions.every_role_switched_off(_OFFICE)) == 0
    assert stopped["victims"] == [] and _lines("c-member") == []


class _Terminal:
    """A member's terminal as the platform's list and a round typing into it
    read it: whose and where, alive or not, the prompt queue (the paste lands
    at once) and the turn's end waiters."""

    def __init__(self, sid, chat_id, agent, *, lane):
        self.session_id, self.chat_id, self.agent_name, self.target = sid, chat_id, agent, _OFFICE
        self.user_sub, self.username, self.role = "user-viewer", "viewer", "contributor"
        self.chat_is_lane, self.alive, self.had_viewer = lane, True, True
        self.waiters: list = []

    def limit_ending(self):
        return None

    def queue_prompt(self, text, source, **context):
        context["on_injected"]()
        return {"text": text, **context}

    def cancel_prompt(self, item):
        return True

    def add_turn_end_waiter(self, cb):
        self.waiters.append(cb)

    def remove_turn_end_waiter(self, cb):
        if cb in self.waiters:
            self.waiters.remove(cb)


@pytest.mark.parametrize("adopted", [False, True], ids=["as its round started it", "adopted after a restart"])
def test_the_switch_leaves_only_the_terminal_a_round_started_for_itself(temp_db, monkeypatch, adopted):
    """The platform's own list of live sessions, three terminals of a member
    on the admin computer: in their own chat, in a worker's chat they opened
    themselves, and the one a worker's round started for itself, marked as
    the round marks it. The first two stop, the worker's chat reads its own
    line, and a round typed into the person's terminal reads its ending. The
    round's own terminal runs to its end, its chat told nothing, also once a
    restart adopted it again (its session recorded as the dashboard's)."""
    import asyncio
    from types import SimpleNamespace

    from core.session import interactive_registry, session_kind, session_state
    from services.agents import offboarding_sessions as closer
    from services.remote import machine_sessions
    from services.scheduler import interactive
    from storage import database as db
    listed = closer.live_sessions
    slug, stopped = _office_world(monkeypatch)
    monkeypatch.setattr(closer, "live_sessions", listed)
    db.create_chat("c-boss", "user-viewer", slug)
    terminals = {}
    for sid, chat_id, lane in (("s-term", "c-term", False), ("s-own", "c-own", True), ("s-round", "c-round", True)):
        db.create_chat(chat_id, "user-viewer", slug, origin="delegated" if lane else "dashboard",
                       parent_chat_id="c-boss" if lane else "")
        db.update_chat(chat_id, session_id=sid, execution_target=_OFFICE)
        terminals[sid] = _Terminal(sid, chat_id, slug, lane=lane)
        monkeypatch.setitem(interactive_registry._sessions, sid, terminals[sid])
        monkeypatch.setitem(session_state._sessions, sid, {"created": True, "message_count": 1,
                                                          "client_type": session_kind.DASHBOARD.name})
    session_state._sessions["s-round"].update(
        is_task=True, client_type=(session_kind.DASHBOARD if adopted else session_kind.TASK).name)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: SimpleNamespace(
        placement=SimpleNamespace(machine_id=_OFFICE)) if sid in terminals else None)
    recorded = closer.close_sessions

    async def _close(victims, why, **kw):
        for v in victims:
            terminals[v.session_id].alive = False
        await recorded(victims, why, **kw)
    monkeypatch.setattr(closer, "close_sessions", _close)

    async def go():
        typed = asyncio.create_task(interactive._run_borrowed_terminal_turn(terminals["s-own"], "follow up"))
        await asyncio.sleep(0)
        assert terminals["s-own"].waiters
        assert await machine_sessions.every_role_switched_off(_OFFICE) == 2
        with pytest.raises(interactive._InteractiveSessionDied, match="closed before the follow-up's turn ended"):
            await asyncio.wait_for(typed, 10)
    asyncio.run(go())
    assert sorted(stopped["victims"]) == ["s-own", "s-term"]
    assert _lines("c-term") == ["Office PC no longer runs this agent for your role. This chat was stopped there. "
                                "Your next message continues it in its default place."]
    assert _lines("c-own") == ["Office PC no longer runs this agent for your role. This chat was stopped there. "
                               "Move it from the Runs on menu to continue it."]
    assert _lines("c-round") == [] and terminals["s-round"].alive


@pytest.mark.parametrize("placed", [False, True], ids=["a new chat", "a chat placed there"])
def test_a_start_whose_build_read_the_switch_on_is_refused_once_it_went_off(temp_db, monkeypatch, placed):
    """The build takes its read time before it reads the place: a member's
    chat whose build read the switch on, the switch turned off right after
    that read, is refused at its registration with the stale start's
    sentence, a terminal's and a headless one's (both ask the same look)."""
    import asyncio

    from core.config import config_builder as cb
    from core.session import session_kind, session_state
    from services.remote import machine_sessions, remote_status
    from tests.fixtures.ws_dashboard_harness import (
        FakeExecutionLayer,
        stub_dashboard_seams,
    )
    slug, _stopped = _office_world(monkeypatch)
    remote_store.set_all_roles_run_here(_OFFICE, True)
    stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
    monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **k: (_OFFICE, None))
    monkeypatch.setattr(remote_status, "is_reachable", lambda target: True)

    def _tools(agent_name, sub, *, session_id="", read_at=None, **_kw):
        # Production's tools builder records the build's read time
        # (``mcp_session_config.build_session_mcp_config``).
        session_state.note_built_agent_accounts(session_id, agent_name, (), read_at=read_at)
        return None, {}, {}, {}, set()
    monkeypatch.setattr(cb.mcp_registry, "build_session_mcp_config", _tools)
    guard, loop, read = cb._placement_refusal, {}, []

    def _guard_then_switch_off(*args, **kwargs):
        refusal = guard(*args, **kwargs)
        read.append(refusal)

        async def _off():
            remote_store.set_all_roles_run_here(_OFFICE, False)
            await machine_sessions.every_role_switched_off(_OFFICE)
        asyncio.run_coroutine_threadsafe(_off(), loop["it"]).result(timeout=60)
        return refusal
    monkeypatch.setattr(cb, "_placement_refusal", _guard_then_switch_off)

    async def _build():
        loop["it"] = asyncio.get_running_loop()
        await cb.build_agent_config(slug, {"username": "viewer", "role": "member"}, "user-viewer",
                                    "contributor", chat_id="c-new", session_id="s-new",
                                    pinned_target=_OFFICE if placed else "")
    asyncio.run(_build())
    assert read == [""], "the guard read the switch on"
    dashboard = session_kind.DASHBOARD.name
    assert session_state.starts_stale("s-new", dashboard)
    with pytest.raises(session_state.StaleBuild, match="changed while this chat was starting"):
        session_state.refuse_stale("s-new", dashboard)
