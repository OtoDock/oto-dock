"""The layer a chat's session runs on, for every place a chat can be pinned to
and every place its session can be held.

``session_manager.layer_for_chat`` is the one reading of a chat's pin. The
table is the proof that the doors below it need no second reading: for an
engine with a process the answer is the one remote layer in every row, a
machine that is reconnecting included, so the layer read before a wait is the
layer after it.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core import placement
from core.session import session_manager, session_state
from tests import _compute, _session_doors as doors
from tests._session_doors import (
    AWAY,
    COMPUTE,
    DIRECT,
    ENDED,
    GRACE,
    MACHINE,
    NOBODY,
    RUNS,
)

SID = "sid-layer-table"

#: Where the chat's session is held: the place, the machine, and whether the
#: session's own record names that machine.
HOLDERS = {
    "nobody": (NOBODY, "", False),
    "compute": (RUNS, COMPUTE, True),
    "compute, its process gone": (ENDED, COMPUTE, True),
    "compute, reconnecting": (GRACE, COMPUTE, True),
    "compute, reconnecting, no record": (GRACE, COMPUTE, False),
    "compute, away": (AWAY, COMPUTE, True),
    "paired": (RUNS, MACHINE, True),
    "paired, reconnecting": (GRACE, MACHINE, True),
    "proxy": (DIRECT, "", False),
}


@pytest.fixture
def world(monkeypatch):
    world = doors.install(monkeypatch)
    world.links.linked.add(COMPUTE)
    world.links.computes.add(COMPUTE)
    from storage import remote_store
    rows = {MACHINE: {"id": MACHINE, "name": "Office", "pairing_scope": "admin", "registered_by": "user-admin"},
            COMPUTE: {"id": COMPUTE, "name": "Compute", "pairing_scope": "compute", "registered_by": ""}}
    monkeypatch.setattr(remote_store, "get_remote_machine", rows.get)
    return world


def _hold(world, monkeypatch, name: str) -> None:
    place, machine, recorded = HOLDERS[name]
    world.put(SID, place, **({"machine": machine} if machine else {}))
    contexts = {}
    if recorded:
        kind = placement.KIND_COMPUTE if machine == COMPUTE else placement.KIND_ADMIN_REMOTE
        contexts[SID] = SimpleNamespace(placement=placement.from_machine(kind, {
            "id": machine, "pairing_scope": "compute" if machine == COMPUTE else "admin"}))
    monkeypatch.setattr(session_state, "get_session_security", contexts.get)


def _read(chat) -> object:
    return session_manager.layer_for_chat("agent-a", chat, user_sub="user-admin", role="manager")


@pytest.mark.parametrize("serves", [True, False])
@pytest.mark.parametrize("pin", ["local", MACHINE])
@pytest.mark.parametrize("engine", ["claude-code-cli", "codex-cli"])
@pytest.mark.parametrize("holder", [h for h in HOLDERS if h != "proxy"])
def test_an_engine_with_a_process_is_always_the_remote_layers(world, monkeypatch, holder, engine, pin, serves):
    """Whoever holds it, whether or not a compute machine serves now: one
    layer, one object, so nothing is read a second time after a wait."""
    if serves:
        _compute.serve(monkeypatch, {**_compute.COMPUTE, "id": COMPUTE})
    else:
        _compute.serve_none(monkeypatch)
    _hold(world, monkeypatch, holder)
    assert _read({"session_id": SID, "execution_target": pin, "execution_path": engine}) is world.layer


@pytest.mark.parametrize("serves", [True, False])
@pytest.mark.parametrize("pin", ["local", MACHINE])
@pytest.mark.parametrize("holder", ["nobody", "proxy"])
def test_direct_llm_is_always_the_proxys_own(world, monkeypatch, holder, pin, serves):
    if serves:
        _compute.serve(monkeypatch, {**_compute.COMPUTE, "id": COMPUTE})
    else:
        _compute.serve_none(monkeypatch)
    _hold(world, monkeypatch, holder)
    assert _read({"session_id": SID, "execution_target": pin, "execution_path": "direct-llm"}) is world.direct.layer


@pytest.mark.parametrize(("holder", "of_holder"), [
    ("compute", True), ("compute, reconnecting", True), ("compute, away", False), ("paired", False)])
def test_a_chat_of_the_platforms_place_follows_what_a_compute_machine_holds(world, monkeypatch, holder, of_holder):
    """The row names one engine, the live session another (a switch under
    way): the holder of a live session on the platform's place answers."""
    _compute.serve(monkeypatch, {**_compute.COMPUTE, "id": COMPUTE})
    _hold(world, monkeypatch, holder)
    got = _read({"session_id": SID, "execution_target": "local", "execution_path": "direct-llm"})
    assert got is (world.layer if of_holder else world.direct.layer)


def test_a_machine_pin_never_follows_the_holder(world, monkeypatch):
    """After a move whose close failed the old process is not the chat's."""
    _compute.serve(monkeypatch, {**_compute.COMPUTE, "id": COMPUTE})
    _hold(world, monkeypatch, "compute")
    assert _read({"session_id": SID, "execution_target": MACHINE, "execution_path": "direct-llm"}) \
        is world.direct.layer


def test_a_session_of_nobody_never_lands_on_a_persons_own_computer(world, monkeypatch):
    from storage import remote_store
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda mid: {"id": mid, "pairing_scope": "user", "registered_by": "user-admin"})
    with pytest.raises(RuntimeError, match="no user identity"):
        session_manager.layer_for_chat("agent-a", {"execution_target": MACHINE, "execution_path": "claude-code-cli"},
                                       user_sub="", role="manager")


# -- the doors that read it twice -------------------------------------------------------

@pytest.mark.parametrize(("place", "back", "answers", "waits"), [
    (NOBODY, False, False, 0),
    (RUNS, False, True, 0),
    (ENDED, False, False, 1),
    (GRACE, True, True, 1),
    (GRACE, False, False, 1),
    (AWAY, False, False, 1),
])
def test_a_call_inside_a_chat_finds_the_chats_layer(world, monkeypatch, place, back, answers, waits):
    from ws import phone_attach
    _compute.serve(monkeypatch, {**_compute.COMPUTE, "id": COMPUTE})
    row = doors.chat_row(session_id=SID)
    world.put(SID, place, machine=COMPUTE)
    world.back = back
    got = asyncio.run(phone_attach._live_layer(row, doors.OWNER, doors.AGENT, SID))
    assert got is (world.layer if answers else None)
    assert len(world.waits) == waits


@pytest.mark.parametrize(("place", "back", "alive"), [
    (NOBODY, False, False), (RUNS, False, True), (ENDED, False, False),
    (GRACE, True, True), (GRACE, False, False), (AWAY, False, False)])
def test_a_call_whose_turn_failed_asks_once_more(world, place, back, alive):
    from ws import phone_attach
    world.put(SID, place)
    world.back = back
    assert asyncio.run(phone_attach._session_alive(world.layer, SID)) is alive
    # The call's own layer answers: never for a session another one holds.
    assert asyncio.run(phone_attach._session_alive(world.direct.layer, SID)) is False


@pytest.mark.parametrize(("place", "does"), [(RUNS, "rides"), (ENDED, "heals"), (GRACE, "heals")])
def test_a_spoken_turn_takes_the_session_the_chat_names_now(world, monkeypatch, place, does):
    """The dashboard replaced the session meanwhile, and another layer holds
    it: the chat's layer is read again once, and asked before anything is
    healed."""
    from core.events import chat_steer
    from ws import duplex_attach, headless_resume
    _compute.serve(monkeypatch, {**_compute.COMPUTE, "id": COMPUTE})
    row = doors.chat_row(session_id="sid-new")
    world.put("sid-new", place, machine=COMPUTE)
    healed: list[tuple] = []

    async def _heal(chat_id, sid, layer, *, user_sub):
        healed.append((sid, layer))
        raise doors.Reached

    async def _rides(_sid, _chat, _hand):
        return True

    async def _layer(_bridge, _chat):
        return world.layer
    monkeypatch.setattr(headless_resume, "resume_dead_session_headless", _heal)
    monkeypatch.setattr(chat_steer, "serves", _rides)
    monkeypatch.setattr(duplex_attach, "_chat_layer", _layer)
    monkeypatch.setattr(session_manager, "no_compute_for", lambda chat, **k: False)
    monkeypatch.setattr("core.session.session_state.runs_for_nobody", lambda *a, **k: False)
    bridge = SimpleNamespace(duplex_id="dx-1", chat_id=row["id"], sub=doors.OWNER)
    st = duplex_attach._AttachState(chat_id=row["id"], session_id="sid-old", agent=doors.AGENT,
                                    layer=world.direct.layer)

    async def scenario():
        try:
            await duplex_attach._ensure_live_session(bridge, st)
        except doors.Reached:
            return "heals"
        return "rides"

    assert asyncio.run(scenario()) == does
    assert st.session_id == "sid-new" and st.layer is world.layer
    assert healed == ([] if does == "rides" else [("sid-new", world.layer)])
