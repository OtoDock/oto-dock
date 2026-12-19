"""A machine that cannot serve a session yet: one its version keeps out, and
one still in its update (``services/remote/machine_away``). A start waits a
bounded time for a machine in its update, its restart included, and starts
as if nothing happened once it is done; past the bound it is refused with
the one sentence, and no session is built there with tools left out."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core import placement
from core.remote import satellite_connection, satellite_link
from services.remote import machine_away
from storage import remote_store

FINISHING = "Laptop is finishing its update. Try again in a minute."


def _laptop(why: str = "", *, port: int = 41111, ok: bool = True) -> placement.PlacementCapabilities:
    return placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m-1", label="Laptop",
                                           satellite_version="0.5.196", exit_port=port, exit_ok=ok, exit_why=why)


def _installing() -> placement.PlacementCapabilities:
    return _laptop("installing", port=0, ok=False)


class _Machine:
    """The connection manager as machine_away reads it: the links, the
    connection and the exit's report, set by the test step by step."""

    def __init__(self, *, connected: bool = True, why: str = "") -> None:
        self.links = satellite_link.MachineLinks(None)
        self.connected = connected
        self.why = why

    def is_connected(self, mid: str) -> bool:
        return self.connected

    def exit_report(self, mid: str) -> dict:
        return {"why": self.why}


@pytest.fixture
def machine(monkeypatch):
    m = _Machine()
    monkeypatch.setattr(satellite_connection, "get_connection_manager", lambda: m)
    return m


def _reads(monkeypatch, *placements: placement.PlacementCapabilities) -> list[tuple]:
    """``placement_of`` answers ``placements`` in turn (the last one again)."""
    queue, asked = list(placements), []

    def read(target, user_sub, agent, **kw):
        asked.append((target, user_sub, agent, kw))
        return queue.pop(0) if len(queue) > 1 else queue[0]
    monkeypatch.setattr(remote_store, "placement_of", read)
    return asked


def test_a_placement_that_is_not_in_its_update_comes_back_at_once(machine, monkeypatch):
    for where in (placement.LOCAL_PLACEMENT, _laptop(), _laptop("packages", port=0, ok=False)):
        asked = _reads(monkeypatch, where)
        got = asyncio.run(machine_away.settled_placement("m-1", "u-1", "agent", compute={"id": "c"}, step=0))
        assert got is where and asked == [("m-1", "u-1", "agent", {"compute": {"id": "c"}})]


def test_a_start_holds_its_machine_so_a_waiting_update_waits(machine, monkeypatch):
    _reads(monkeypatch, _laptop())
    asyncio.run(machine_away.settled_placement("m-1", "u-1", "agent", step=0))
    assert machine.links.starting("m-1")
    _reads(monkeypatch, placement.LOCAL_PLACEMENT)
    asyncio.run(machine_away.settled_placement("local", "u-1", "agent", step=0))
    assert not machine.links.starting("local")


def test_the_start_waits_for_the_exit_and_builds_on_the_placement_read_again(machine, monkeypatch):
    machine.why = "installing"
    asked = _reads(monkeypatch, _installing(), _laptop())
    steps = []

    async def sleep(_s):
        steps.append(1)
        if len(steps) == 3:
            machine.why = ""
    monkeypatch.setattr(machine_away.asyncio, "sleep", sleep)
    got = asyncio.run(machine_away.settled_placement("m-1", "u-1", "agent", step=0))
    assert (got.exit_port, got.exit_ok, got.exit_why) == (41111, True, "") and len(asked) == 2


def test_the_start_waits_out_the_restart_of_an_update_sent_to_the_machine(machine, monkeypatch):
    """The update was sent: the machine still answers, drops off for its
    restart and signs in on the new version. The start goes on then."""
    machine.links.update_sent("m-1", "9.9.9")
    asked = _reads(monkeypatch, _laptop(), _laptop())
    steps = []

    async def sleep(_s):
        steps.append(1)
        if len(steps) == 1:
            machine.connected = False
        if len(steps) == 4:
            machine.connected = True
            machine.links.update_sent("m-1", "")
    monkeypatch.setattr(machine_away.asyncio, "sleep", sleep)
    got = asyncio.run(machine_away.settled_placement("m-1", "u-1", "agent", step=0))
    assert got.exit_ok and len(steps) == 4 and len(asked) == 2


def test_past_the_bound_the_start_is_refused_with_the_one_sentence(machine, monkeypatch):
    machine.why = "installing"
    _reads(monkeypatch, _installing())
    with pytest.raises(machine_away.MachineAway) as refused:
        asyncio.run(machine_away.settled_placement("m-1", "u-1", "agent", bound=0.05, step=0.01))
    assert str(refused.value) == FINISHING
    assert isinstance(refused.value, placement.PlacementRefused)


def test_a_chats_pinned_machine_in_its_restart_is_waited_for_then_read(machine, monkeypatch):
    from services.remote import chat_targets
    monkeypatch.setattr(chat_targets, "label_of", lambda target, machine=None: "Laptop")
    asyncio.run(machine_away.update_done("m-1", step=0))
    machine.links.update_sent("m-1", "9.9.9")
    machine.connected = False
    with pytest.raises(machine_away.MachineAway) as refused:
        asyncio.run(machine_away.update_done("m-1", bound=0.05, step=0.01))
    assert str(refused.value) == FINISHING and machine.links.starting("m-1")
    steps = []

    async def sleep(_s):
        steps.append(1)
        machine.connected = True
        machine.links.update_sent("m-1", "")
    monkeypatch.setattr(machine_away.asyncio, "sleep", sleep)
    asyncio.run(machine_away.update_done("m-1", step=0))
    assert steps == [1]


def test_a_machine_in_its_update_reads_the_one_sentence_at_every_door(machine):
    assert machine_away.away_sentence("m-1", "Laptop", "Laptop is offline.") == "Laptop is offline."
    machine.links.update_sent("m-1", "9.9.9")
    assert machine_away.away_sentence("m-1", "Laptop", "Laptop is offline.") == FINISHING
    assert machine_away.away_sentence("m-1", "", "") == "This computer is finishing its update. Try again in a minute."
    machine.links.update_sent("m-1", "")
    machine.why = "installing"
    assert machine_away.finishing_update("m-1") and machine_away.held_out("m-1")
    machine.connected = False
    assert not machine_away.finishing_update("m-1")
    assert machine_away.away_sentence("m-1", "Laptop", "Laptop is offline.") == "Laptop is offline."


def test_a_machine_with_no_name_reads_this_computer_inside_a_sentence():
    assert machine_away.label_at_start("") == "This computer" and machine_away.label_inside("") == "this computer"
    assert machine_away.label_at_start("Desk") == machine_away.label_inside("Desk") == "Desk"


def test_a_door_gives_the_update_sentence_for_a_machine_its_version_keeps_out():
    """One sentence for every door: an admin updates the machine, or on a
    plaintext link the installer does; any other machine keeps the door's
    own sentence."""
    try:
        assert machine_away.away_sentence("m-1", "Laptop", "Laptop is offline.") == "Laptop is offline."
        machine_away.note_refused("m-1", "0.5.180", plaintext=False)
        assert machine_away.refused_version("m-1") == ("0.5.180", False)
        assert machine_away.away_sentence("m-1", "Laptop", "Laptop is offline.") == (
            "Laptop needs an update. Ask an admin to update it, then try again.")
        machine_away.note_refused("m-1", "0.5.180", plaintext=True)
        assert machine_away.away_sentence("m-1", "", "") == (
            "This computer needs an update. Run the OtoDock installer on it again, then try again.")
        assert machine_away.away_sentence("m-2", "Desk", "Desk is offline.") == "Desk is offline."
    finally:
        machine_away.clear_refused("m-1")
    assert machine_away.refused_version("m-1") is None


def test_the_offline_doors_read_the_one_sentence(monkeypatch):
    """The chat's targets list says why it cannot run there, with the update
    sentence for a machine its version keeps out."""
    import inspect

    from core.remote import remote_session_start
    from services.apps import app_steps
    from services.remote import chat_move, chat_reload, chat_targets
    from services.scheduler import task_run
    from ws import (
        dashboard_chat_send,
        dashboard_warmup_spawn,
        dashboard_warmup_tail,
        duplex_attach,
    )
    for module in (chat_targets, chat_move, task_run, app_steps, dashboard_warmup_spawn, remote_session_start):
        assert "machine_away.away_sentence" in inspect.getsource(module), module.__name__
    # The doors that hold a chat's row ask for its machine's sentence.
    for module in (chat_reload, duplex_attach, dashboard_chat_send, dashboard_warmup_tail):
        assert "machine_away.sentence_for_chat" in inspect.getsource(module), module.__name__


def test_every_session_build_reads_its_placement_through_the_one_wait():
    """The chat's, the task's, the delivery's, the wake's and a meeting's builds: none
    reads a placement past the wait, so none builds on a machine in its
    update."""
    import inspect

    from core.config import config_builder, task_config_builder
    from services.meetings import meeting_context
    from services.scheduler import wake_session
    for module, count in ((config_builder, 1), (task_config_builder, 2), (wake_session, 1), (meeting_context, 1)):
        source = inspect.getsource(module)
        assert source.count("machine_away.settled_placement(") == count, module.__name__
        assert "remote_store.placement_of" not in source and "exit_settled" not in source, module.__name__
    assert "machine_away.update_done(" in inspect.getsource(config_builder)


def test_a_start_built_before_the_update_was_sent_is_refused_with_the_one_sentence(machine):
    """An update pushed by hand (Update now) while a start's session was
    being built: the remote start refuses before it asks the machine
    anything, with the update's sentence, and counts no start left over."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from auth.path_policy import SecurityContext
    from core.execution_layer import AgentConfig
    from core.remote.remote_execution import RemoteExecutionLayer
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    cm = MagicMock()
    cm.links = machine.links
    cm.is_connected.return_value = True
    cm.satellite_name.return_value = "Laptop"
    cm.send_command = AsyncMock()
    layer._cm, layer._sessions, layer._spawning = cm, {}, set()
    layer._evict_idle_on_machine = AsyncMock()
    machine.links.update_sent("m-1", "9.9.9")
    config = AgentConfig(agent_name="agent-1", execution_target="m-1", execution_path="claude-code-cli",
                         security_context=SecurityContext(role="manager", username="", agent="agent-1",
                                                          is_admin_agent=False, session_scope="agent"))
    with patch("core.remote.remote_session_start.placement_refuses", return_value=False), \
         pytest.raises(machine_away.MachineAway) as refused:
        asyncio.run(layer.start_session("s-1", config))
    assert str(refused.value) == FINISHING
    cm.send_command.assert_not_awaited()
    assert machine.links.get("m-1").starts == 0


def test_a_chats_sentence_names_its_machine_only_when_its_version_keeps_it_out(monkeypatch):
    from services.remote import chat_targets
    monkeypatch.setattr(chat_targets, "label_of", lambda target, machine=None: "Laptop")
    row = {"execution_target": "m-refused"}
    assert machine_away.sentence_for_chat(row, "Its own words.") == "Its own words."
    machine_away.note_refused("m-refused", "0.5.168", plaintext=False)
    try:
        assert machine_away.sentence_for_chat(row, "Its own words.") == (
            "Laptop needs an update. Ask an admin to update it, then try again.")
        assert machine_away.sentence_for_chat(row, "x", label="Desk") == (
            "Desk needs an update. Ask an admin to update it, then try again.")
        assert machine_away.sentence_for_chat({"execution_target": "local"}, "Its own words.") == "Its own words."
        assert machine_away.sentence_for_chat(None, "Its own words.") == "Its own words."
    finally:
        machine_away.clear_refused("m-refused")


def test_a_removed_machine_leaves_no_refusal_behind(temp_db):
    """The admin's removal and the machine's own uninstall both clear the
    version record, so nothing of a removed machine stays in memory."""
    import uuid

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.remote import remote_machines
    from storage import remote_store
    made = remote_store.create_remote_machine(
        machine_id=f"m-{uuid.uuid4().hex[:12]}", name="laptop", registered_by="sub-admin",
        pairing_scope=placement.PAIRING_ADMIN, paired=True)
    secret = remote_store.exchange_pairing_token(made["id"], made["pairing_token"])
    machine_away.note_refused(made["id"], "0.5.168", plaintext=False)
    app = FastAPI()
    app.include_router(remote_machines.router)
    r = TestClient(app).delete(f"/v1/satellite/{made['id']}/self-uninstall", headers={"X-Machine-Secret": secret})
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert machine_away.refused_version(made["id"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["the person", "an admin"])
async def test_a_computer_removed_from_its_page_leaves_no_refusal_behind(temp_db, monkeypatch, who):
    """A person who removes their computer in Settings, and an admin who
    removes one from the admin page, clear its version record too."""
    import uuid

    from api.remote import remote_machines
    from auth.providers import UserContext
    from storage import remote_store
    person = UserContext(sub="sub-ann", email="ann@test.com", name="Ann", role="member")
    admin = UserContext(sub="sub-admin", email="admin@test.com", name="Admin", role="admin")
    made = remote_store.create_remote_machine(
        machine_id=f"m-{uuid.uuid4().hex[:12]}", name="laptop",
        registered_by=person.sub if who == "the person" else admin.sub,
        pairing_scope=placement.PAIRING_USER if who == "the person" else placement.PAIRING_ADMIN, paired=True)

    async def no_uninstall(_mid):
        return None
    monkeypatch.setattr(remote_machines, "_trigger_self_uninstall", no_uninstall)
    machine_away.note_refused(made["id"], "0.5.168", plaintext=False, own=who == "the person")
    try:
        if who == "the person":
            await remote_machines.delete_my_machine(made["id"], user=person)
        else:
            await remote_machines.delete_machine(made["id"], user=admin)
        assert machine_away.refused_version(made["id"]) is None
    finally:
        machine_away.clear_refused(made["id"])


@pytest.mark.parametrize("error", [RuntimeError("Satellite m-1 not connected"),
                                   machine_away.MachineAway(FINISHING)], ids=["dropped-off", "refused"])
def test_a_chat_whose_machine_is_in_its_update_ends_its_start_with_the_one_sentence(machine, monkeypatch, error):
    """The warm-up's card for a start that met the machine in its update:
    the machine dropped off for its restart, or the remote start refused it.
    The card reads the update's sentence, as a machine that is away."""
    from unittest.mock import AsyncMock

    import ws.dashboard  # noqa: F401  (the tail's modules load through it)
    from core.session import warmup_registry
    from services.remote import chat_targets
    from ws import dashboard_warmup_tail as tail
    emitted: list[dict] = []
    monkeypatch.setattr(warmup_registry, "emit", AsyncMock(side_effect=lambda cid, frame: emitted.append(frame)))
    monkeypatch.setattr(chat_targets, "label_of", lambda target, machine=None: "Laptop")
    machine.links.update_sent("m-1", "9.9.9")
    w = SimpleNamespace(wcid="c-1", w_pinned="m-1", w_place="", msg={"type": "warmup"})
    asyncio.run(tail.WarmupTail._tail_failed(None, w, tail._TailRun(), "spawn", error))
    assert emitted == [{"type": "warmup_failed", "chat_id": "c-1", "error": FINISHING,
                        "reason": "target_unavailable"}]


# -- the doors that pick a session's place ---------------------------------------------------------


@pytest.fixture
def doors(monkeypatch):
    """An agent whose default is ``m-1`` and a person whose own machine is
    ``m-own``: neither connected, and the test says which is in its update."""
    from core.session import session_manager
    from services.remote import remote_status
    from storage import database
    from storage.agents import agent_store
    updating: set[str] = set()
    monkeypatch.setattr(agent_store, "get_agent",
                        lambda slug: {"execution_path": "claude-code-cli", "execution_target": "m-1"})
    monkeypatch.setattr(session_manager, "get_layer_capabilities", lambda path: None)
    monkeypatch.setattr(database, "get_platform_setting", lambda key: None)
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda mid: {"id": mid, "pairing_scope": "admin"})
    monkeypatch.setattr(remote_store, "get_user_remote_target",
                        lambda sub, agent: {"machine_id": "m-own"} if sub == "u-own" else None)
    monkeypatch.setattr(remote_status, "is_reachable", lambda mid: False)
    monkeypatch.setattr(machine_away, "finishing_update", lambda mid: mid in updating)
    return updating


def test_a_machine_in_its_update_stands_as_a_new_chats_place(doors):
    """A session's build takes the agent's machine in its update as its place,
    and its ``settled_placement`` waits for it. Without the build's word the
    machine reads away as before."""
    from auth import roles
    from services.remote import remote_status
    doors.add("m-1")
    assert remote_status.resolve_execution_target("agent", None, roles.MANAGER, updating_stands=True) == ("m-1", None)
    assert remote_status.resolve_execution_target("agent", None, roles.MANAGER)[0] == placement.offline_sentinel("m-1")


def test_a_persons_own_machine_in_its_update_is_not_passed_over(doors):
    """A person's own machine in its update stays their place: it is not
    passed over for the agent's default."""
    from auth import roles
    from services.remote import remote_status
    doors.add("m-own")
    assert remote_status.resolve_execution_target("agent", "u-own", roles.MANAGER,
                                                  updating_stands=True) == ("m-own", None)
    assert remote_status.resolve_execution_target("agent", "u-own", roles.MANAGER)[0] == placement.offline_sentinel("m-1")


def test_a_tasks_machine_in_its_update_is_waited_for(doors, monkeypatch):
    """A task whose machine is in its update runs there once it is back; its
    build waits for it. A machine away for another reason gives way as before."""
    from auth import roles
    from core.config import task_config_builder as tcb
    monkeypatch.setattr(tcb, "_guard_passes", lambda *a, **k: True)
    task = SimpleNamespace(agent="agent", task_type="scheduled", target_machine="m-1", target_chat_id="",
                           continue_session=None, created_by="u-1", id="t-1")
    identity = tcb.TaskIdentity(username="", role=roles.MANAGER, scope="agent", creds_user_sub=None)
    assert tcb.task_target(task, identity).fallback_reason == tcb.FALLBACK_TASK_MACHINE
    doors.add("m-1")
    assert tcb.task_target(task, identity) == tcb.TaskTarget("m-1", None, "")


def test_a_task_that_follows_the_agents_place_waits_for_its_machine(doors, monkeypatch):
    """A task with no machine of its own takes the agent's default: in its
    update, that machine is its place and its build waits for it."""
    from auth import roles
    from core.config import task_config_builder as tcb
    task = SimpleNamespace(agent="agent", task_type="scheduled", target_machine="", target_chat_id="",
                           continue_session=None, created_by="u-1", id="t-1")
    identity = tcb.TaskIdentity(username="", role=roles.MANAGER, scope="agent", creds_user_sub=None)
    assert tcb.task_target(task, identity).target == placement.offline_sentinel("m-1")
    doors.add("m-1")
    assert tcb.task_target(task, identity) == tcb.TaskTarget("m-1", None, "")


class _Stop(Exception):
    pass


def test_a_meeting_waits_for_its_participants_machine(doors, monkeypatch):
    """A participant whose machine is in its update is placed there, and the
    build waits for it (``settled_placement``)."""
    from auth import roles
    from core.config import task_config_builder as tcb
    from core.session import visibility
    from services.meetings import meeting_context
    from services.remote import remote_status
    from storage.agents import agent_store
    monkeypatch.setattr(tcb, "resolve_task_identity", lambda *a, **k: tcb.TaskIdentity(
        username="", role=roles.MANAGER, scope="agent", creds_user_sub=None))
    monkeypatch.setattr(visibility, "resolve_visibility", lambda *a, **k: SimpleNamespace(mount_scope="agent"))
    monkeypatch.setattr(visibility, "is_shared_only", lambda agent: False)
    monkeypatch.setattr(agent_store, "get_delegation_targets", lambda agent: [])
    monkeypatch.setattr(agent_store, "is_admin_only", lambda agent: False)
    monkeypatch.setattr(remote_status, "compute_row_for", lambda *a, **k: None)
    placed: list = []

    async def _settled(target, *a, **k):
        placed.append(target)
        raise _Stop
    monkeypatch.setattr(machine_away, "settled_placement", _settled)
    doors.add("m-1")
    with pytest.raises(_Stop):
        asyncio.run(meeting_context.build_meeting_agent_config("agent", {"scope": "agent"}, "s-meet"))
    assert placed == ["m-1"]


def test_a_call_starts_at_once_while_its_machine_updates(doors, monkeypatch, temp_db):
    """A person on the phone does not wait for a computer in its update: the
    call's own door and its build both read today's reachability, so its
    layer, its slot and its build name the same place at once."""
    from auth import roles
    from core.config import config_builder, phone_config_builder
    from services.remote import remote_status
    doors.add("m-1")
    assert phone_config_builder.resolve_phone_execution_target("agent", role=roles.MANAGER) == \
        placement.offline_sentinel("m-1")
    asked: list = []

    def _resolve(agent_name, sub, role, *, own_override=True, updating_stands=False):
        asked.append(updating_stands)
        raise _Stop
    monkeypatch.setattr(remote_status, "resolve_execution_target", _resolve)
    user = {"username": "ana", "role": "manager"}
    for phone_mode in (True, False):
        with pytest.raises(_Stop):
            asyncio.run(config_builder.build_agent_config("agent", user, "u-ana", "manager", phone_mode=phone_mode))
    assert asked == [False, True]


def test_a_wake_waits_for_its_chats_machine_in_its_update(doors):
    """A wake's chat pinned to a computer in its update keeps that pin, for a
    task run's chat and for a person's own chat alike: the wake's build waits
    for the computer (``settled_placement``), it never runs elsewhere. A
    computer away for another reason reads offline as before."""
    from services.scheduler import wake_session
    task_chat = {"id": "task-run-r1", "agent": "agent", "execution_target": "m-1"}
    own_chat = {"id": "c-own", "agent": "agent", "user_sub": "u-own", "execution_target": "m-own"}
    assert wake_session._chat_pin(task_chat, None) == placement.offline_sentinel("m-1")
    assert wake_session._chat_pin(own_chat, "u-own") == placement.offline_sentinel("m-own")
    doors.update({"m-1", "m-own"})
    assert wake_session._chat_pin(task_chat, None) == "m-1"
    assert wake_session._chat_pin(own_chat, "u-own") == "m-own"


def test_a_wakes_resolution_takes_a_machine_in_its_update(doors, monkeypatch, temp_db):
    """A wake with no pin resolves its place, and so does its build again
    after its slot's wait when the person's role moved: both take a computer
    in its update as the place (``updating_stands``), as a chat's start does."""
    from auth import roles
    from services.remote import remote_status
    from services.scheduler import delivery, delivery_identity, wake_session
    asked: list = []

    def _resolve(agent_name, sub, role, *, own_override=True, updating_stands=False):
        asked.append(updating_stands)
        raise _Stop
    monkeypatch.setattr(remote_status, "resolve_execution_target", _resolve)
    with pytest.raises(_Stop):
        asyncio.run(delivery._deliver_via_oneshot(
            "s-wake", "agent", "a result", user_sub="u-1", role=roles.MANAGER,
            permission_mode="auto", client_type="", build="wake"))
    monkeypatch.setattr(wake_session, "wake_role", lambda record, chat: delivery_identity.WakeRole(
        person="u-1", role=roles.EDITOR, shared=False, refused=False, standing=roles.EDITOR))
    with pytest.raises(_Stop):
        asyncio.run(wake_session._role_after_wait("agent", "u-1", roles.MANAGER, "m-1", "s-wake"))
    assert asked == [True, True]


# ── A computer below the platform's floor that cannot update by itself ──────


def _computer(mid: str, *, version: str = "0.9.0", scope: str = placement.PAIRING_ADMIN, owner: str = "user-admin",
              auto: bool = True, pending: bool = False, caps: dict | None = None, rolled_back: int = 0) -> dict:
    return {"id": mid, "name": mid.title(), "satellite_version": version, "pairing_scope": scope,
            "registered_by": owner, "auto_update_enabled": auto, "pending_update": pending,
            "capabilities": caps or {}, "update_rollback_count": rolled_back,
            "update_rollback_target": "1.0.0" if rolled_back else None}


@pytest.fixture
def below_floor(monkeypatch):
    """The platform at program 1.0.0 with its floor there, the rows the test
    sets, the told mark in memory and every notice recorded."""
    from api.remote import machine_update
    from services.notifications import notification_manager
    from storage import db_settings
    from ws import satellite as sat_ws
    monkeypatch.setattr(machine_update, "_named_at_start", False)
    monkeypatch.setattr(sat_ws, "MIN_SATELLITE_VERSION", "1.0.0")
    monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", "1.0.0")
    world = SimpleNamespace(rows=[], notices=[], settings={})
    monkeypatch.setattr(remote_store, "get_all_remote_machines", lambda: list(world.rows))
    monkeypatch.setattr(db_settings, "get_platform_setting", lambda key: world.settings.get(key, ""))
    monkeypatch.setattr(db_settings, "set_platform_setting", world.settings.__setitem__)

    async def _fire(**kw):
        world.notices.append(kw)
        return []
    monkeypatch.setattr(notification_manager, "fire_notification", _fire)
    machine_away._refused.clear()
    yield world
    machine_away._refused.clear()


def test_a_machine_below_the_floor_reads_as_needing_an_update_after_a_restart(below_floor):
    from api.remote import machine_update
    below_floor.rows = [_computer("desk", auto=False), _computer("laptop", scope=placement.PAIRING_USER,
                                                                  owner="user-ann", auto=False),
                        _computer("lab", caps={"insecure_transport": True})]
    assert machine_update.load_refused() == 3
    assert machine_away.away_sentence("desk", "Desk", "x") == machine_away.NEEDS_ADMIN.format(label="Desk")
    assert machine_away.away_sentence("laptop", "Laptop", "x") == machine_away.NEEDS_OWNER.format(label="Laptop")
    assert machine_away.away_sentence("lab", "Lab", "x") == machine_away.NEEDS_INSTALLER.format(label="Lab")


def test_a_row_the_start_cannot_read_leaves_the_others_and_the_start(below_floor, caplog):
    from api.remote import machine_update
    broken = {**_computer("broken"), "update_rollback_target": "1.0.0", "update_rollback_count": "many"}
    below_floor.rows = [_computer("desk", auto=False), broken, _computer("lab", caps={"insecure_transport": True})]
    with caplog.at_level("WARNING", logger="otodock.remote-machines"):
        assert machine_update.load_refused() == 2
    assert machine_away.away_sentence("lab", "Lab", "x") == machine_away.NEEDS_INSTALLER.format(label="Lab")
    assert [r.getMessage() for r in caplog.records] == [
        "Paired computer broken: its row could not be read at the start; its sign-in decides"]


def test_a_computer_that_updates_itself_is_not_named(below_floor):
    from api.remote import machine_update
    for row in (_computer("auto"), _computer("queued", auto=False, pending=True),
                _computer("current", version="1.0.0", auto=False),
                _computer("compute", scope=placement.PAIRING_COMPUTE, auto=False)):
        assert machine_update.stuck_kind(row) == "", row["id"]
    assert machine_update.stuck_kind(_computer("paused", rolled_back=2)) == machine_update.UPDATES_PAUSED


def test_a_computer_that_never_signed_in_is_not_named(below_floor):
    from api.remote import machine_update
    assert machine_update.stuck_kind(_computer("new", version="", auto=False)) == ""


@pytest.mark.asyncio
async def test_the_admins_and_the_owner_are_told_once_per_computer_and_floor(below_floor):
    """One notice to the admins names each computer with its kind's step, and
    the owner of a person's computer gets one about their own. A second call,
    a restart's boot step, tells nobody again."""
    from api.remote import machine_update
    below_floor.rows = [_computer("desk", auto=False), _computer("lab", caps={"insecure_transport": True}),
                        _computer("rack", rolled_back=2),
                        _computer("laptop", scope=placement.PAIRING_USER, owner="user-ann", auto=False),
                        _computer("pad", scope=placement.PAIRING_USER, owner="user-bo", rolled_back=2),
                        _computer("book", scope=placement.PAIRING_USER, owner="user-cy",
                                  caps={"insecure_transport": True})]
    assert await machine_update.tell_below_floor()
    admins = [n for n in below_floor.notices if n["scope"] == "admin"]
    owners = [n for n in below_floor.notices if n["scope"] == "user"]
    assert len(admins) == 1 and admins[0]["title"] == "Computers that need an update"
    assert admins[0]["body"].split("\n") == [
        "Desk: automatic updates are off. Press Update now on its card.",
        "Lab: its link is not encrypted. Run the OtoDock installer on it again.",
        "Rack: its update failed twice. Press Update now on its card. If it fails again, run the OtoDock installer "
        "on it again.",
        "Laptop: automatic updates are off. The user who paired it can press Update now in their Settings, under "
        "Remote Machines.",
        "Pad: its update failed twice. The user who paired it can press Update now in their Settings, under Remote "
        "Machines. If it fails again, they can run the OtoDock installer on it again.",
        "Book: its link is not encrypted. The user who paired it can run the OtoDock installer on it again.",
    ]
    assert [(n["target"], n["title"], n["body"]) for n in owners] == [
        ("user-ann", "Your computer needs an update",
         "Laptop: automatic updates are off. Press Update now in Settings, under Remote Machines."),
        ("user-bo", "Your computer needs an update",
         "Pad: its update failed twice. Press Update now in Settings, under Remote Machines. If it fails again, "
         "run the OtoDock installer on it again."),
        ("user-cy", "Your computer needs an update",
         "Book: its link is not encrypted. Run the OtoDock installer on it again.")]
    below_floor.notices.clear()
    assert await machine_update.tell_below_floor() is None
    assert below_floor.notices == []


@pytest.mark.asyncio
async def test_a_computer_that_meets_the_rule_later_is_told_then(below_floor):
    from api.remote import machine_update
    below_floor.rows = [_computer("desk", auto=False)]
    await machine_update.tell_below_floor()
    below_floor.notices.clear()
    # Its switch was turned off later, and its sign-in is refused.
    await machine_update.tell_below_floor([_computer("rack", auto=False)])
    assert [n["body"] for n in below_floor.notices] == [
        "Rack: automatic updates are off. Press Update now on its card."]


@pytest.mark.asyncio
async def test_a_boot_and_a_refused_sign_in_at_once_name_each_computer_once(below_floor):
    from api.remote import machine_update
    await machine_update.tell_below_floor()
    below_floor.rows = [_computer("desk", auto=False)]
    await asyncio.gather(machine_update.tell_below_floor(), machine_update.tell_below_floor([below_floor.rows[0]]))
    assert len(below_floor.notices) == 1


@pytest.mark.asyncio
async def test_the_start_names_every_computer_below_the_floor_in_one_list(below_floor):
    """The computers that sign in within the start's first seconds are refused
    before its step runs: they name nothing then, and the step names all of
    them in one notice to the admins. A sign-in refused after it tells at once."""
    from api.remote import machine_update
    below_floor.rows = [_computer("desk", auto=False), _computer("rack", auto=False), _computer("lab", auto=False)]
    for row in below_floor.rows[:2]:
        assert await machine_update.tell_below_floor([row]) is None
    assert below_floor.notices == []
    await machine_update.tell_below_floor()
    admins = [n for n in below_floor.notices if n["scope"] == "admin"]
    assert len(admins) == 1 and len(admins[0]["body"].split("\n")) == 3
    await machine_update.tell_below_floor([_computer("bay", auto=False)])
    assert len(below_floor.notices) == 2


@pytest.mark.asyncio
async def test_a_new_floor_names_the_computers_again(below_floor, monkeypatch):
    from api.remote import machine_update
    from ws import satellite as sat_ws
    below_floor.rows = [_computer("desk", auto=False)]
    await machine_update.tell_below_floor()
    monkeypatch.setattr(sat_ws, "MIN_SATELLITE_VERSION", "1.1.0")
    monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", "1.1.0")
    await machine_update.tell_below_floor()
    assert len(below_floor.notices) == 2


@pytest.mark.asyncio
async def test_a_fresh_install_and_one_with_no_such_computer_tell_nobody(below_floor):
    from api.remote import machine_update
    assert await machine_update.tell_below_floor() is None
    below_floor.rows = [_computer("auto")]
    assert await machine_update.tell_below_floor() is None
    assert below_floor.notices == [] and below_floor.settings == {}


def test_the_owners_sentence_names_their_settings():
    machine_away._refused.clear()
    try:
        machine_away.note_refused("own", "0.9.0", plaintext=False, own=True)
        machine_away.note_refused("own-plain", "0.9.0", plaintext=True, own=True)
        assert machine_away.away_sentence("own", "Laptop", "x") == (
            "Laptop needs an update. Update it in Settings, under Remote Machines, then try again.")
        assert machine_away.away_sentence("own-plain", "Laptop", "x") == machine_away.NEEDS_INSTALLER.format(
            label="Laptop")
    finally:
        machine_away._refused.clear()
