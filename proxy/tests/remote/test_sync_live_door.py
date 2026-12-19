"""What the platform does with a machine's live reports, as it stands: a write
and a delete a scan sent, against every state the platform's copy can be in.

A test whose docstring starts with "Loses a copy" states an answer that loses or
replaces a copy somebody made. It changes with that answer.
"""

import asyncio
import os
import time
from types import SimpleNamespace

import pytest

import config
from core.remote import (
    file_sync,
    remote_file_cache,
    remote_file_flow,
    satellite_file_transfer,
)
from core.remote.sync import keep, landing
from storage.files import (
    file_author_store,
    file_tombstones_store,
    recover_bin_store,
    sync_state_store,
)
from tests.remote.sync_rig import (
    AGENT,
    MACHINE,
    OTHER,
    REL,
    forget_what_a_restart_forgets,
    sha,
    until,
)

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"
BIG = b"b" * (keep.SMALL_BYTES + 1)
# How much older a save the machine never got is than the write reported over it:
# past the clocks' margin, so the write is the newer and lands.
UNSEEN_AGE = 60.0


async def _in_step(world, data=V1, *, rel=REL, **kw):
    """One machine with one session of alice's, both sides at ``data``."""
    m = await world.machine()
    world.hold("s-1")
    world.in_step(m, rel, data, **kw)
    m.begin("s-1")
    return m


async def _report(world, m, sid="s-1"):
    changes = await m.scan(sid)
    await world.quiet()
    return changes


def _people(monkeypatch) -> None:
    """A person's notice finds its person."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")


# -- a write -----------------------------------------------------------------------------


async def test_a_write_over_the_common_copy_lands_and_keeps_nothing(sync_world):
    m = await _in_step(sync_world)
    m.put(REL, V2, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert sync_world.author(REL) == "alice" and not sync_world.binned()


async def test_a_write_over_another_persons_unseen_save_keeps_it_and_tells_them(sync_world, monkeypatch):
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V3
    assert sync_world.binned() == [(REL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-bob"]


def _shared_machine(world, monkeypatch, which) -> str:
    """The kind of a session on a machine several people share."""
    from core import placement
    from storage import remote_store
    if which == "an admin's, attached by the admin":
        monkeypatch.setattr(remote_store, "get_remote_machine", lambda machine_id: {"pairing_scope": "admin"})
        return placement.KIND_USER_REMOTE
    return {"an admin's": placement.KIND_ADMIN_REMOTE, "a compute machine": placement.KIND_COMPUTE}[which]


SHARED_MACHINE = pytest.mark.parametrize("which", ["an admin's", "a compute machine",
                                                   "an admin's, attached by the admin"])


@SHARED_MACHINE
async def test_a_write_on_a_machine_several_people_share_names_nobody(sync_world, monkeypatch, which):
    m = await sync_world.machine()
    sync_world.hold("s-1", kind=_shared_machine(sync_world, monkeypatch, which))
    sync_world.in_step(m, REL, V1)
    m.begin("s-1")
    m.put(REL, V2, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V2 and sync_world.author(REL) is None and not sync_world.binned()


@SHARED_MACHINE
@pytest.mark.parametrize("author", ["alice", "bob"])
async def test_a_write_there_over_an_unseen_save_keeps_it_whoever_saved(sync_world, monkeypatch, which, author):
    """Whose session reported it says nothing of who wrote it. The save's author
    is told, the session's own person of their own save too."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await sync_world.machine()
    sync_world.hold("s-1", kind=_shared_machine(sync_world, monkeypatch, which))
    sync_world.in_step(m, REL, V1)
    m.begin("s-1")
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, author)
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == [f"sub-{author}"]
    assert sync_world.author(REL) is None


async def test_a_large_unseen_save_is_kept_and_its_author_told(sync_world, monkeypatch):
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _in_step(sync_world)
    sync_world.write(REL, BIG, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", BIG)]
    assert [n["target"] for n in sync_world.notices] == ["sub-bob"]


@pytest.mark.parametrize("why", ["past the bin's size", "the bin did not take it"])
async def test_an_unseen_save_the_bin_cannot_keep_is_not_replaced(sync_world, monkeypatch, caplog, why):
    """The computer's write does not land over a save it never saw when the bin
    cannot keep the save: both stay, and the path waits."""
    from core.remote.sync import told
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    if why == "past the bin's size":
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    else:
        monkeypatch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V2 and m.holds(REL) == V3 and not sync_world.binned()
    assert told.waiting(MACHINE, AGENT)[REL]["people"] == ["alice", "bob"]
    assert REL in caplog.text and "could not keep" in caplog.text


async def test_a_large_write_that_does_not_come_leaves_the_save_and_nothing_in_the_bin(sync_world):
    """The save is kept before the pull that would replace it. The pull fails."""
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    m.put(REL, b"z" * (1200 * 1024), age=0)
    changes = await m.look("s-1")
    m.remove(REL)
    await m.tell("s-1", changes)
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2 and not sync_world.binned() and not sync_world.notices
    assert sync_world.base(REL) == sha(V1) and sync_world.author(REL) == "bob"


def _a_full_bin(monkeypatch, data) -> tuple:
    """One older entry that fills the bin."""
    older = ("workspace/older.md", "deleted", b"o" * 64)
    assert recover_bin_store.capture(AGENT, older[0], older[2], older[1]) is not None
    monkeypatch.setattr("storage.files.recover_bin_store.agent_cap", lambda: 64 + len(data) - 1)
    return older


@pytest.mark.parametrize("why", ["its bytes do not come", "the disk is full", "the landing breaks"])
async def test_a_write_that_does_not_land_leaves_the_bin_as_it_was(sync_world, monkeypatch, why):
    """Over another person's unseen save, at a full bin: no older entry goes for a copy
    of a file that stands."""
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    older = _a_full_bin(monkeypatch, V2)
    if why == "its bytes do not come":
        m.remove(REL)
        await m.enqueue_send({"type": "file_changed", "session_id": "s-1", "agent_slug": AGENT, "action": "write",
                              "path": REL, "size": 5_000_000, "hash": sha(b"never sent")})
        await sync_world.quiet()
    else:
        def broken(*a, **kw):
            raise (OSError(28, "No space left on device") if why == "the disk is full" else RuntimeError("broke"))
        monkeypatch.setattr(file_sync, "apply_incoming_file", broken)
        m.put(REL, V3, age=0)
        await _report(sync_world, m)
    assert sync_world.holds(REL) == V2 and sync_world.binned() == [older] and not sync_world.notices


async def test_a_write_that_lands_takes_an_older_entrys_place_then(sync_world, monkeypatch):
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    _a_full_bin(monkeypatch, V2)
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]


async def test_a_landing_whose_steps_break_leaves_the_replaced_copy_in_the_bin(sync_world, monkeypatch):
    """The bytes are there, so the loser is nowhere else."""
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")

    def broken(*a, **kw):
        raise RuntimeError("the steps broke")

    monkeypatch.setattr(landing, "file_mtime", broken)
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]


@pytest.mark.parametrize("why", ["the store refuses its record", "the name refuses", "it was saved meanwhile"])
async def test_a_delete_that_removes_nothing_leaves_the_bin_as_it_was(sync_world, monkeypatch, why):
    import psycopg
    m = await _in_step(sync_world)
    older = _a_full_bin(monkeypatch, V1)

    def broken(*a, **kw):
        raise (OSError(13, "Permission denied") if why == "the name refuses" else psycopg.OperationalError("away"))

    with monkeypatch.context() as patch:
        if why == "it was saved meanwhile":
            go_on = await _delete_paused(sync_world, m, monkeypatch, (landing, "_remove_file"))
            sync_world.write(REL, V2)
            go_on.set()
        elif why == "the name refuses":
            patch.setattr(file_sync, "apply_incoming_file", broken)
            m.remove(REL)
            await m.scan("s-1")
        else:
            patch.setattr(file_tombstones_store, "record", broken)
            m.remove(REL)
            await m.scan("s-1")
        await sync_world.quiet()
    assert sync_world.holds(REL) == (V2 if "saved" in why else V1) and sync_world.binned() == [older]


async def test_the_save_is_in_the_bin_before_the_write_replaces_it(sync_world, monkeypatch):
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    seen = []
    real = recover_bin_store.capture

    def capture(*a, **kw):
        seen.append(sync_world.holds(REL))
        return real(*a, **kw)

    monkeypatch.setattr(recover_bin_store, "capture", capture)
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert seen == [V2] and sync_world.holds(REL) == V3


async def test_a_capture_waits_with_no_fleet_slot(sync_world, monkeypatch):
    """What waits for the recover bin holds no other machine's frames up."""
    monkeypatch.setattr(keep, "_PLACES", 1)
    monkeypatch.setattr(keep, "_places", None)
    sync_world.cm._fc_global_sem = asyncio.Semaphore(1)
    m, m2 = await _in_step(sync_world), await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    m2.begin("s-2")
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.record(AGENT, REL, "bob")
    async with keep._place():
        m.put(REL, V3, age=0)
        await m.scan("s-1")
        await until(lambda: keep._places[1]._waiters)
        m2.put("workspace/other.md", V1, age=0)
        await m2.scan("s-2")
        await until(lambda: sync_world.holds("workspace/other.md") == V1)
        assert sync_world.holds(REL) == V2
    await sync_world.quiet()
    assert sync_world.holds(REL) == V3 and sync_world.binned(REL) == [(REL, "conflict", V2)]


async def test_a_persons_own_unseen_save_is_kept_and_they_are_told(sync_world, monkeypatch):
    """One person on both sides: the machine's newer write stands, and the save
    it replaces, which the machine never got, is kept and its person told."""
    _people(monkeypatch)
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]


async def test_an_unseen_save_of_nobody_known_is_kept_and_the_managers_are_told(sync_world):
    m = await _in_step(sync_world)
    sync_world.write(REL, V2, age=UNSEEN_AGE)
    file_author_store.clear(AGENT, REL)
    m.put(REL, V3, age=0)
    await _report(sync_world, m)
    await sync_world.told()
    assert sync_world.binned() == [(REL, "conflict", V2)]
    assert [(n["scope"], n["target"]) for n in sync_world.notices] == [("agent", AGENT)]


@pytest.mark.parametrize("large", [False, True])
async def test_a_write_of_the_bytes_the_platform_holds_changes_nothing_but_the_base(sync_world, large):
    data = b"z" * (1200 * 1024) if large else V2
    m = await _in_step(sync_world)
    m2 = await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    m2.put(REL, V1)
    sync_world.write(REL, data)
    file_author_store.record(AGENT, REL, "bob")
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    m.put(REL, data, age=0)
    await _report(sync_world, m)
    assert sync_world.base(REL) == sha(data) and not sync_world.binned()
    assert sync_world.tombstone(REL) is None and not remote_file_cache._merge_left
    assert sync_world.author(REL) == "bob" and sync_world.refreshed == []
    assert not m2.pushes(REL) and not m.bulk


@pytest.mark.parametrize("author", ["alice", "bob", None])
async def test_an_echo_of_the_base_leaves_a_newer_save(sync_world, author):
    """A second session's baseline is older than the machine's file, so it reports
    bytes the platform has long had, over a save made since. The save goes out
    by the machine's lane or its next merge."""
    m = await _in_step(sync_world)
    sync_world.hold("s-2")
    m.begin("s-2")
    m.put(REL, V2, age=0)
    await _report(sync_world, m, "s-1")
    assert sync_world.base(REL) == sha(V2)
    sync_world.write(REL, V3)                     # a save whose push has not left yet
    if author:
        file_author_store.record(AGENT, REL, author)
    else:
        file_author_store.clear(AGENT, REL)
    assert [c["hash"] for c in await _report(sync_world, m, "s-2")] == [sha(V2)]
    assert sync_world.holds(REL) == V3 and sync_world.base(REL) == sha(V2)
    assert sync_world.author(REL) == author and not sync_world.binned() and sync_world.refreshed == [REL]
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V3 and not sync_world.binned()
    assert await m.scan("s-1") == [] and await m.scan("s-2") == []


async def test_an_echo_of_a_large_base_is_not_pulled(sync_world):
    big = b"z" * (1200 * 1024)
    m = await _in_step(sync_world, big)
    sync_world.hold("s-2")
    m.program.sessions["s-2"] = SimpleNamespace(agent_slug=AGENT, _file_snapshot={})
    sync_world.write(REL, V3)
    assert [c["path"] for c in await _report(sync_world, m, "s-2")] == [REL]
    assert sync_world.holds(REL) == V3 and not any(f["type"] == "file_pull" for f in m.frames)


@pytest.mark.parametrize("based", [True, False], ids=["the delete has not landed there", "no base"])
async def test_an_echo_of_a_file_the_platform_deleted(sync_world, based):
    """With the base standing the machine has nothing new, and its copy goes with
    the delete. With none it is a file the machine made."""
    m = await _in_step(sync_world)
    sync_world.hold("s-2")
    m.program.sessions["s-2"] = SimpleNamespace(agent_slug=AGENT, _file_snapshot={})
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    if not based:
        sync_state_store.clear_one(MACHINE, AGENT, REL)
    await _report(sync_world, m, "s-2")
    assert sync_world.holds(REL) == (None if based else V1)
    assert not based or sync_world.tombstone(REL) is not None


async def test_an_echo_before_the_save_changes_nothing(sync_world):
    """The other order of the same two: the save comes last and stands."""
    m = await _in_step(sync_world)
    sync_world.hold("s-2")
    m.begin("s-2")
    m.put(REL, V2)
    await _report(sync_world, m, "s-1")
    await _report(sync_world, m, "s-2")
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V3


async def test_two_reports_of_one_path_are_both_applied_in_order(sync_world):
    m = await _in_step(sync_world)
    m.control_open.clear()                    # both reports wait on the link
    m.put(REL, V2, age=0)
    await m.scan("s-1")
    m.put(REL, V3, age=0)
    await m.scan("s-1")
    assert [f["type"] for f in m.control] == ["file_changed", "file_changed"]
    m.let_out()
    await sync_world.quiet()
    assert sync_world.holds(REL) == V3 and sync_world.base(REL) == sha(V3)
    assert not sync_world.binned()


async def test_an_agents_own_run_leaves_no_author(sync_world):
    """The machine's bytes come from a run with no person. A person's next change
    over them keeps a copy, which nobody is named for: the agent's managers hear of it."""
    m = await _in_step(sync_world)
    sync_world.hold("s-run", username="")
    m.begin("s-run")
    m.put(REL, V2, age=0)
    await _report(sync_world, m, "s-run")
    assert sync_world.holds(REL) == V2 and sync_world.author(REL) is None
    m2 = await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    m2.put(REL, V1)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), 1.0)
    m2.begin("s-2")
    m2.put(REL, V3, age=-UNSEEN_AGE)       # the newer by the clocks
    await _report(sync_world, m2, "s-2")
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    await sync_world.told()
    assert [(n["scope"], n["target"]) for n in sync_world.notices] == [("agent", AGENT)]


async def test_a_refused_save_is_kept_when_the_machines_newer_write_stands(sync_world, monkeypatch, rel=REL):
    """The machine refused a person's save (it was changing the file), and its
    edit is the newer. Its report lands nothing: the compare decides, the edit
    stands, and the save is kept and its author told, though one person is on
    both sides."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    key = (MACHINE, AGENT, rel)
    m = await _in_step(sync_world, rel=rel)
    assert (await remote_file_flow.pull_through("s-1", rel)).read_bytes() == V1   # a record
    # The machine's edit is the newer from before the save: the lane may compare
    # the two as soon as the refusal is read.
    m.put(rel, V3, age=-60)
    await sync_world.save(rel, V2)
    await until(lambda: remote_file_flow._platform_ahead.get(key, {}).get("stale"))
    assert m.holds(rel) == V3
    await _report(sync_world, m)
    # The merge the lane owes, run now in case its own start still waits on the
    # box's load (a merge after it finds the pair in step).
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(rel) == m.holds(rel) == V3 and sync_world.binned(rel) == [(rel, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]


PERSONAL = "users/alice/workspace/notes.md"


def _lane_merge_held(world, monkeypatch) -> asyncio.Event:
    """The merge a left path is owed waits until the event is set."""
    real, go = world.layer.sync_agent_in_background, asyncio.Event()

    async def held(machine_id, agent_slug, **kw):
        await go.wait()
        return await real(machine_id, agent_slug, **kw)

    monkeypatch.setattr(world.layer, "sync_agent_in_background", held)
    return go


def _report_held(world, monkeypatch, rel) -> SimpleNamespace:
    """The machine's reports of ``rel``, received, wait to be applied until ``go``
    is set: ``came`` is set once one waits, ``done`` once one was handled."""
    real = world.cm._apply_in_turn
    report = SimpleNamespace(go=asyncio.Event(), came=asyncio.Event(), done=asyncio.Event())

    async def held(machine_id, frame, **kw):
        if frame.rel_path != rel:
            return await real(machine_id, frame, **kw)
        report.came.set()
        await report.go.wait()
        try:
            return await real(machine_id, frame, **kw)
        finally:
            report.done.set()

    monkeypatch.setattr(world.cm, "_apply_in_turn", held)
    return report


@pytest.mark.parametrize("newer", ["the machine's write", "the save"])
async def test_a_refused_save_in_a_persons_folder_and_the_machines_write_end_as_the_clocks_say(
        sync_world, monkeypatch, newer):
    """Alice's own folder, on a machine with no person: the machine refused her
    save, and its report lands nothing. The lane's compare, made as alice,
    decides by the clocks: the newer copy stands on both sides, the other is
    kept and she is told."""
    _people(monkeypatch)
    rel, key = PERSONAL, (MACHINE, AGENT, PERSONAL)
    go = _lane_merge_held(sync_world, monkeypatch)
    report = _report_held(sync_world, monkeypatch, rel)
    m = await _in_step(sync_world, rel=rel)
    assert (await remote_file_flow.pull_through("s-1", rel)).read_bytes() == V1   # a record
    machine_newer = newer == "the machine's write"
    m.put(rel, V3, age=-60 if machine_newer else 3600)
    await sync_world.save(rel, V2)
    await until(lambda: remote_file_flow._platform_ahead.get(key, {}).get("stale"))
    assert m.holds(rel) == V3
    await m.scan("s-1")
    await asyncio.wait_for(report.came.wait(), 60)
    report.go.set()
    await asyncio.wait_for(report.done.wait(), 60)
    assert sync_world.holds(rel) == V2 and remote_file_cache.left_entry(*key) is not None
    go.set()
    await sync_world.quiet()
    win, lose = (V3, V2) if machine_newer else (V2, V3)
    assert sync_world.holds(rel) == m.holds(rel) == win and sync_world.binned(rel) == [(rel, "conflict", lose)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]
    assert remote_file_cache.left_entry(*key) is None


async def test_a_save_the_machine_held_since_its_refusal_is_not_kept(sync_world):
    """The refused save reached the machine after all: the next write follows it."""
    m = await _in_step(sync_world)
    assert (await remote_file_flow.pull_through("s-1", REL)).read_bytes() == V1   # a record
    m.put(REL, V3, age=0)
    await sync_world.save(REL, V2)
    await until(lambda: remote_file_flow._platform_ahead.get((MACHINE, AGENT, REL), {}).get("stale"))
    sync_state_store.record_one(MACHINE, AGENT, REL, sha(V2), 1.0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V3 and not sync_world.binned() and not sync_world.notices


async def test_a_large_write_records_the_bytes_that_came_not_the_ones_the_scan_saw(sync_world):
    """The file changed between the scan and the pull."""
    m = await _in_step(sync_world)
    scanned, sent = b"s" * (2 * 1024 * 1024), b"t" * (2 * 1024 * 1024)
    m.put(REL, scanned, age=0)
    changes = await m.look("s-1")
    m.put(REL, sent, age=0)
    await m.tell("s-1", changes)
    await sync_world.quiet()
    assert sync_world.holds(REL) == sent and sync_world.base(REL) == sha(sent)


async def test_a_save_while_a_large_writes_pull_streams_stays_and_both_copies_are_kept(sync_world):
    """The report's pull lands only over the copy it was judged against: the save
    stays, the machine's copy is left there, and the merge its lane owes keeps it."""
    m = await _in_step(sync_world)
    big = b"t" * (2 * 1024 * 1024)
    m.put(REL, big, age=60)
    m.bulk_open.clear()
    await m.scan("s-1")
    await until(lambda: m.bulk)
    sync_world.write(REL, V2)
    m.let_out()
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", big)]


async def test_a_large_write_is_followed_by_a_push_that_expects_it(sync_world):
    """The machine's size and time are asked before the pull, so a save right
    after reaches it, and one over a change made since is refused: the merge its
    lane owes keeps the change."""
    m = await _in_step(sync_world)
    m.put(REL, b"t" * (2 * 1024 * 1024), age=0)
    await _report(sync_world, m)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert m.holds(REL) == V2
    m.put(REL, b"u" * (2 * 1024 * 1024), age=0)
    await _report(sync_world, m)
    m.put(REL, b"an edit nobody has seen", age=0)
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V3
    assert (REL, "conflict", b"an edit nobody has seen") in sync_world.binned()


@pytest.mark.parametrize("origin", ["dashboard", file_tombstones_store.HOLD_ORIGIN])
async def test_a_write_ends_the_record_of_a_delete_of_the_file_it_brought_back(sync_world, origin):
    m = await _in_step(sync_world)
    file_tombstones_store.record(AGENT, REL, 1.0, origin=origin)
    m.put(REL, V2, age=0)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V2 and sync_world.tombstone(REL) is None


async def test_an_edit_after_a_write_the_record_names_is_kept(sync_world):
    """The record of the machine's copy moves to the copy its write's report
    names. An edit made there after it is refused by the next push, and the
    merge its lane owes keeps the machine's edit."""
    m = await _in_step(sync_world)
    await remote_file_flow.pull_through("s-1", REL)
    st = os.lstat(m.put(REL, V2, age=0))
    await _report(sync_world, m)
    assert remote_file_flow._pull_stat_records[(MACHINE, AGENT, REL)] == {
        "exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    m.put(REL, b"an edit nobody has seen", age=60)
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V3
    assert (REL, "conflict", b"an edit nobody has seen") in sync_world.binned()


@pytest.mark.parametrize("report", ["inline", "pulled"])
async def test_a_live_write_leaves_the_size_and_time_its_report_names_on_record(sync_world, report):
    """The landing records the machine's copy as its report names it (``size`` and
    ``mtime_ns``), so the next push there expects that very copy. A pulled write
    records what its report names too, and the machine is asked nothing before the
    pull."""
    m = await _in_step(sync_world)
    st = os.lstat(m.put(REL, V2, age=0))
    [change] = await m.look("s-1")
    assert (change.frame["size"], change.frame["mtime_ns"]) == (st.st_size, st.st_mtime_ns)
    if report == "pulled":
        # The report of a file too large to go inline.
        del change.frame["content_b64"]
    await m.tell("s-1", [change])
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert not [f for f in m.frames if f.get("type") == "file_stat" and f.get("path") == REL]
    named = {"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    assert remote_file_cache._pull_stat_records.get((MACHINE, AGENT, REL)) == named
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    expect = m.pushes(REL, action="write")[-1]["expect"]
    assert expect.get("mtime_ns") == st.st_mtime_ns
    assert m.holds(REL) == V3


@pytest.mark.parametrize("report", ["inline", "pulled"])
async def test_a_write_report_that_names_no_stat_lands_nothing_and_the_merge_takes_it(sync_world, report):
    """Every program at the floor names the stat of the copy its report read. A
    report that names none lands nothing: the platform's copy, its base and its
    record stay, and the next merge brings the machine's edit."""
    m = await _in_step(sync_world)
    m.put(REL, V2, age=0)
    [change] = await m.look("s-1")
    if report == "pulled":
        # A file too large to go inline: its report names the size it is pulled by.
        del change.frame["content_b64"], change.frame["mtime_ns"]
    else:
        del change.frame["size"], change.frame["mtime_ns"]
    await m.tell("s-1", [change])
    await sync_world.quiet()
    assert sync_world.holds(REL) == V1 and sync_world.base(REL) == sha(V1)
    assert (MACHINE, AGENT, REL) not in remote_file_cache._pull_stat_records
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


async def test_an_edit_reported_before_a_push_that_expects_nothing_landed_goes_to_the_bin(
        sync_world, monkeypatch):
    """A tool's output moved into the agent's folder is pushed with no
    expectation, and it lands over an edit the machine made just before. The
    edit's report was received before the push landed, so it is older and
    nothing of it is applied. Its bytes, the only copy left of them, go to the
    Recover bin."""
    from pathlib import Path

    from core.remote.sync import push
    from services.infra import safe_fs
    from services.path_policy_v2 import PathRef
    m = await _in_step(sync_world)
    edit = b"an edit made on the machine just before"
    m.put(REL, edit, age=0)
    m.control_open.clear()
    assert [f["path"] for f in await m.scan("s-1")] == [REL]
    real = push.lands_as_itself

    async def once_the_push_landed(*args):
        await until(lambda: landing.push_landed_at(MACHINE, AGENT, REL) > 0)
        return await real(*args)

    monkeypatch.setattr(push, "lands_as_itself", once_the_push_landed)
    sync_world.write(REL, V2)
    # As the relocation pushes: from the copy opened with no link on the way.
    fd, _st = remote_file_cache._open_platform_copy(AGENT, REL)
    try:
        pushed = asyncio.ensure_future(sync_world.cm.push_file(
            MACHINE, PathRef("agent_tree", REL), Path(safe_fs.fd_path(fd)), agent_slug=AGENT))
        await until(lambda: m.holds(REL) == V2)
        m.let_out()
        assert await pushed
    finally:
        os.close(fd)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2
    assert (REL, "conflict", edit) in sync_world.binned()
    assert (REL, "conflict", True) in sync_world.marks(REL)


# -- a delete ----------------------------------------------------------------------------


async def test_a_delete_of_the_common_copy_is_kept_recorded_and_told(sync_world):
    m = await _in_step(sync_world)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]
    assert sync_world.tombstone(REL)["origin"] == "live-delete"
    assert sync_world.base(REL) is None and sync_world.author(REL) is None
    assert sync_world.refreshed == [REL]


@pytest.mark.parametrize("based", [True, False], ids=["the base is older", "no base"])
async def test_a_delete_leaves_a_save_the_machine_never_had(sync_world, based):
    """The save stands and goes to the machine again, as a merge would have it.
    The next delete is of a copy the machine held."""
    m = await _in_step(sync_world)
    sync_world.write(REL, V2)
    if not based:
        sync_state_store.clear_one(MACHINE, AGENT, REL)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert sync_world.tombstone(REL) is None and not sync_world.binned() and sync_world.refreshed == []
    assert await m.scan("s-1") == []
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V2
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V2)]


async def test_a_delete_of_an_empty_file_whose_platform_copy_was_written_since(sync_world):
    m = await _in_step(sync_world, b"")
    sync_world.write(REL, V2)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V2


async def test_a_delete_of_a_large_file_is_kept(sync_world):
    m = await _in_step(sync_world, BIG)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None and sync_world.binned() == [(REL, "deleted", BIG)]


@pytest.mark.parametrize("size, goes", [(10, True), (11, False)], ids=["a small one", "a large one"])
async def test_a_delete_in_a_full_bin_takes_the_place_of_older_copies_only_when_small(
        sync_world, monkeypatch, caplog, size, goes):
    monkeypatch.setattr(keep, "SMALL_BYTES", 10)
    monkeypatch.setattr("storage.files.recover_bin_store.agent_cap", lambda: 40)
    data, older = b"x" * size, "workspace/older.md"
    assert recover_bin_store.capture(AGENT, older, b"o" * 38, "deleted") is not None
    m = await _in_step(sync_world, data)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None and sync_world.tombstone(REL) is not None
    assert sync_world.binned() == ([(REL, "deleted", data)] if goes else [(older, "deleted", b"o" * 38)])
    assert ("with none in the recover bin" in caplog.text) is not goes


async def test_a_delete_past_the_bins_size_goes_on_and_the_log_says_so(sync_world, monkeypatch, caplog):
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    m = await _in_step(sync_world)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None and not sync_world.binned()
    assert REL in caplog.text and "too large" in caplog.text


async def test_a_delete_of_an_empty_file_is_applied(sync_world):
    m = await _in_step(sync_world, b"")
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None and sync_world.tombstone(REL) is not None


async def test_an_owners_delete_of_a_config_file_is_applied(sync_world):
    rel = "config/context/team.md"
    m = await _in_step(sync_world, rel=rel)
    m.remove(rel)
    await _report(sync_world, m)
    assert sync_world.holds(rel) is None and sync_world.tombstone(rel) is not None


async def test_a_delete_of_a_file_the_platform_has_lost_is_recorded_and_sent_on(sync_world):
    """Gone on the platform with no record: the machine's report makes one."""
    m = await _in_step(sync_world)
    m2 = await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    m2.put(REL, V1)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), 1.0)
    sync_world.path(REL).unlink()
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.tombstone(REL)["origin"] == "live-delete" and m2.holds(REL) is None


@pytest.mark.parametrize("clock", [0, 3600], ids=["its clock agrees", "its clock is an hour behind"])
async def test_a_file_made_after_the_machines_own_report_of_a_recorded_delete_is_adopted(sync_world, clock):
    """The platform had deleted it already: the report records nothing new, and says
    all the same that the file was gone there."""
    m = await _in_step(sync_world)
    sync_world.in_step(m, "workspace/other.md", V1)
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")
    m.remove(REL)
    await _report(sync_world, m)
    m.put(REL, V1, age=clock)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V1 and sync_world.tombstone(REL) is None


async def test_a_second_report_of_a_delete_leaves_a_file_restored_since(sync_world, monkeypatch):
    """The push that once gave the machine this copy is no answer any more: the
    machine removed it and has not got it back. Its ack came, and its base row was
    not written yet."""
    m = await _in_step(sync_world)

    async def not_yet(*a, **kw):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(landing, "record_pushed", not_yet)
        await sync_world.save(REL, V2)
        await sync_world.quiet()
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(V2) != sync_world.base(REL)
    sync_world.hold("s-2")
    m.begin("s-2")
    m.remove(REL)
    late = await m.look("s-2")
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None
    m.control_open.clear()                    # what it says is not heard, the push neither
    sync_world.write(REL, V2)
    await m.tell("s-2", late)
    m.control_open.set()
    m.let_out()
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2


async def test_a_late_report_of_a_delete_takes_no_file_made_meanwhile(sync_world):
    """The platform deleted the file, a third machine made one under its name while it
    was away, and then a second session reports the old one gone. The record keeps
    its time, so the new file is not older than it."""
    m, m3 = await _in_step(sync_world), await sync_world.machine("m-3")
    sync_world.in_step(m3, "workspace/other.md", V1)
    sync_world.hold("s-2")
    m.begin("s-2")
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, time.time() - 600, origin="dashboard")
    before = sync_world.tombstone(REL)
    m3.put(REL, V3, age=300)
    m.remove(REL)
    await _report(sync_world, m, "s-2")
    assert sync_world.tombstone(REL) == before and sync_world.base(REL) is None
    await sync_world.merge(m3)
    assert sync_world.holds(REL) == m3.holds(REL) == V3 and not sync_world.binned()


async def test_a_delete_leaves_a_link_the_platform_put_at_the_name(sync_world, tmp_path):
    """It is not the file the machine removed."""
    m = await _in_step(sync_world)
    target = tmp_path / "target.md"
    target.write_bytes(V2)
    sync_world.path(REL).unlink()
    sync_world.path(REL).symlink_to(target)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.path(REL).is_symlink() and target.read_bytes() == V2
    assert sync_world.tombstone(REL) is None


async def test_a_delete_under_a_folder_that_is_gone_is_recorded(sync_world):
    """The report's own folder went with it on the platform too."""
    rel = "workspace/sub/notes.md"
    m = await _in_step(sync_world, rel=rel)
    m2 = await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    m2.put(rel, V1)
    sync_world.path(rel).unlink()
    sync_world.path(rel).parent.rmdir()
    m.remove(rel)
    await _report(sync_world, m)
    assert sync_world.tombstone(rel)["origin"] == "live-delete" and sync_world.base(rel) is None
    assert m2.holds(rel) is None and sync_world.refreshed == [rel]


async def test_a_delete_refused_by_a_folder_at_the_name_records_nothing(sync_world):
    m = await _in_step(sync_world)
    sync_world.path(REL).unlink()
    sync_world.path(REL).mkdir()
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    m.remove(REL)
    await _report(sync_world, m)
    row = sync_world.tombstone(REL)
    assert row["origin"] == "dashboard" and row["deleted_at_mtime"] == 1.0
    assert sync_world.path(REL).is_dir() and sync_world.base(REL) == sha(V1)


async def test_a_stop_before_the_record_leaves_the_file(sync_world, monkeypatch):
    m = await _in_step(sync_world)

    def stopped(*a, **kw):
        raise RuntimeError("the process stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(file_tombstones_store, "record", stopped)
        m.remove(REL)
        await _report(sync_world, m)
    assert sync_world.holds(REL) == V1 and sync_world.tombstone(REL) is None
    assert sync_world.base(REL) == sha(V1) and sync_world.refreshed == []


async def test_a_stop_between_the_record_and_the_removal_is_finished_by_the_next_merge(sync_world, monkeypatch):
    m = await _in_step(sync_world)
    sync_world.in_step(m, "workspace/other.md", V1)

    def stopped(*a, **kw):
        raise RuntimeError("the process stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(landing, "_remove_file", stopped)
        m.remove(REL)
        await _report(sync_world, m)
    assert sync_world.holds(REL) == V1 and sync_world.tombstone(REL) is not None
    await sync_world.merge(m)
    assert sync_world.holds(REL) is None and sync_world.tombstone(REL) is not None
    assert (REL, "deleted", V1) in sync_world.binned()


@pytest.mark.parametrize("stops_at", ["clear_one", "clear"], ids=["before the base", "before the author"])
async def test_a_stop_after_the_removal_is_finished_by_the_next_merge(sync_world, monkeypatch, stops_at):
    """The record and the removal stand. Nothing brings the file back, here or from
    a machine that was away."""
    m, away = await _in_step(sync_world), await sync_world.machine(OTHER, connect=False)
    sync_world.in_step(m, "workspace/other.md", V1)
    away.put(REL, V1)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), sync_world.path(REL).stat().st_mtime)

    def stopped(*a, **kw):
        raise RuntimeError("the process stopped here")

    with monkeypatch.context() as patch:
        if stops_at == "clear_one":
            patch.setattr(sync_state_store, "clear_one", stopped)
        else:
            patch.setattr(file_author_store, "clear", stopped)
        m.remove(REL)
        await _report(sync_world, m)
    assert sync_world.holds(REL) is None and sync_world.tombstone(REL)["origin"] == "live-delete"
    assert (sync_world.base(REL) == sha(V1)) is (stops_at == "clear_one")
    forget_what_a_restart_forgets()
    await sync_world.merge(m)
    assert sync_world.holds(REL) is m.holds(REL) is sync_world.base(REL) is None
    await away.connect()
    await sync_world.merge(away)
    await sync_world.quiet()
    assert sync_world.holds(REL) is away.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]


@pytest.mark.parametrize("saved", [False, True], ids=["nothing else", "a save before the stop"])
@pytest.mark.parametrize("what", ["a write", "a delete"])
async def test_a_report_admitted_and_not_applied_at_a_restart_is_the_next_merges(
        sync_world, monkeypatch, what, saved):
    m = await _in_step(sync_world)
    sync_world.in_step(m, "workspace/other.md", V1)

    async def never(self, *a):
        return

    with monkeypatch.context() as patch:
        patch.setattr(satellite_file_transfer.SatelliteFileTransferMixin, "_apply_admitted", never)
        m.put(REL, V2) if what == "a write" else m.remove(REL)
        assert REL in [c["path"] for c in await m.scan("s-1")]
        await sync_world.quiet()
    if saved:
        sync_world.write(REL, V3)
        file_author_store.record(AGENT, REL, "bob")
    assert sync_world.base(REL) == sha(V1)
    forget_what_a_restart_forgets()
    await sync_world.merge(m, username="alice")
    if saved:
        assert sync_world.holds(REL) == m.holds(REL) == V3 and sync_world.tombstone(REL) is None
        assert sync_world.binned() == ([(REL, "conflict", V2)] if what == "a write" else [])
    elif what == "a write":
        assert sync_world.holds(REL) == m.holds(REL) == V2 and not sync_world.binned()
    else:
        assert sync_world.holds(REL) is m.holds(REL) is sync_world.base(REL) is None
        assert sync_world.binned() == [(REL, "deleted", V1)] and sync_world.tombstone(REL) is not None


@pytest.mark.parametrize("before", [None, "dashboard", file_tombstones_store.HOLD_ORIGIN])
async def test_a_removal_that_is_refused_puts_back_the_record_that_stood(sync_world, monkeypatch, before):
    m = await _in_step(sync_world)
    if before:
        file_tombstones_store.record(AGENT, REL, 1.0, origin=before)
    row = sync_world.tombstone(REL)

    def refused(*a, **kw):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(file_sync, "apply_incoming_file", refused)
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == V1 and sync_world.tombstone(REL) == row
    assert sync_world.base(REL) == sha(V1) and sync_world.author(REL) == "alice"
    assert not sync_world.binned() and sync_world.refreshed == []


@pytest.mark.parametrize("state", ["as the machine held it", "newer than the machine held", "gone"])
async def test_a_delete_in_a_writable_library_mirror_asks_what_the_mirror_holds(sync_world, monkeypatch, state):
    """It goes to the source only for the copy the machine held."""
    from services.knowledge import library_projector
    from storage.knowledge import db_knowledge_libraries
    monkeypatch.setattr(db_knowledge_libraries, "writable_pairs_for",
                        lambda agent: frozenset({("source", "")}))
    asked: list = []

    async def propagate(agent, source, rel):
        asked.append((source, rel))
        return True

    monkeypatch.setattr(library_projector, "propagate_mirror_delete", propagate)
    rel = "knowledge/shared/source/guide.md"
    m = await _in_step(sync_world, rel=rel)
    if state == "newer than the machine held":
        sync_world.write(rel, V2)
    elif state == "gone":
        sync_world.path(rel).unlink()
    m.remove(rel)
    await _report(sync_world, m)
    if state == "newer than the machine held":
        assert asked == [] and sync_world.holds(rel) == m.holds(rel) == V2
    else:
        assert asked == [("source", "guide.md")]


async def test_two_reports_of_a_mirror_path_land_in_their_order_when_the_store_answers_the_second_first(
        sync_world, monkeypatch):
    """A report in a library's mirror asks the store whether the agent may write
    there. The store answers the second of two reports of one file first: the
    bytes still land in the order the computer wrote them."""
    import threading

    from storage.knowledge import db_knowledge_libraries
    first_in, let_first, calls = threading.Event(), threading.Event(), []

    def pairs(agent):
        calls.append(agent)
        if len(calls) == 1:
            first_in.set()
            let_first.wait(10)
        return frozenset({("source", "")})

    monkeypatch.setattr(db_knowledge_libraries, "writable_pairs_for", pairs)
    rel = "knowledge/shared/source/guide.md"
    m = await _in_step(sync_world, rel=rel)
    m.put(rel, V2, age=0)
    await m.scan("s-1")
    await asyncio.to_thread(first_in.wait, 10)
    m.put(rel, V3, age=0)
    await m.scan("s-1")

    def second_waits_or_landed() -> bool:
        lock = remote_file_cache._global_path_locks.get((AGENT, rel))
        return bool(lock is not None and lock._waiters) or sync_world.holds(rel) == V3

    await until(second_waits_or_landed)
    let_first.set()
    await sync_world.quiet()
    assert len(calls) == 2 and sync_world.holds(rel) == m.holds(rel) == V3


# -- a report that waits --------------------------------------------------------------------


async def _busy_appliers(world, m):
    """The machine's four appliers each wait on a large file's pull: the next
    report of the machine waits behind them."""
    m.bulk_open.clear()
    for n in range(config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE):
        m.put(f"workspace/large{n}.bin", bytes([n]) * (1200 * 1024), age=0)
    await m.scan("s-1")
    await until(lambda: len({f["path"] for f in m.bulk}) == config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE)


async def _release(world, m):
    m.let_out()
    await world.quiet()


async def test_a_delete_that_waited_leaves_a_save_that_landed_meanwhile(sync_world):
    """The machine was given the save after it made the report."""
    m = await _in_step(sync_world)
    await _busy_appliers(sync_world, m)
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.save(REL, V2)
    await until(lambda: sync_world.base(REL) == sha(V2))
    assert m.holds(REL) == V2
    await _release(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert sync_world.tombstone(REL) is None and not sync_world.binned(REL)
    # Nothing is left to do: the scan finds nothing and the merge neither.
    assert not [c for c in await m.scan("s-1") if c["path"] == REL]
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V2
    m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) is None


async def test_a_delete_after_the_save_landed_is_the_machines_own_answer_to_it(sync_world):
    """The other order: the save is there when the agent removes the file."""
    m = await _in_step(sync_world)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    await _busy_appliers(sync_world, m)
    m.remove(REL)
    await m.scan("s-1")
    await _release(sync_world, m)
    assert sync_world.holds(REL) is None and m.holds(REL) is None


async def _refused_there(m) -> None:
    await until(lambda: any(f.get("status") == "stale" for f in m.sent))


async def test_a_save_while_a_writes_report_waits_is_refused_there_and_the_write_kept(sync_world):
    """The save's push expects the copy the two last held, so the write the
    machine made, whose report waits behind the appliers, refuses it. The
    compare then puts the newer save on both sides and the write in the bin."""
    m = await _in_step(sync_world)
    await _busy_appliers(sync_world, m)
    m.put(REL, V2)                                 # older than the live window
    await m.scan("s-1")
    await sync_world.save(REL, V3)
    await _refused_there(m)
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V1)
    await _release(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V3 and sync_world.base(REL) == sha(V3)
    assert sync_world.binned(REL) == [(REL, "conflict", V2)] and sync_world.author(REL) == "alice"
    assert not [c for c in await m.scan("s-1") if c["path"] == REL]


async def test_a_save_in_a_persons_folder_while_a_writes_report_waits_is_refused_there_and_the_write_kept(
        sync_world, monkeypatch):
    """The same in alice's own folder, on a machine with no person: the report
    that waited lands nothing, and the lane's compare, made as alice, puts the
    newer save on both sides and the write in the bin, and she is told."""
    _people(monkeypatch)
    key = (MACHINE, AGENT, PERSONAL)
    go = _lane_merge_held(sync_world, monkeypatch)
    m = await _in_step(sync_world, rel=PERSONAL)
    await _busy_appliers(sync_world, m)
    m.put(PERSONAL, V2)                            # older than the live window
    await m.scan("s-1")
    await sync_world.save(PERSONAL, V3)
    await until(lambda: (left := remote_file_cache.left_entry(*key)) is not None
                and left.verdict == remote_file_cache.THIRD)
    assert m.holds(PERSONAL) == V2
    m.let_out()
    await until(lambda: not satellite_file_transfer._IN_FLIGHT)
    assert sync_world.holds(PERSONAL) == V3
    go.set()
    await sync_world.quiet()
    assert sync_world.holds(PERSONAL) == m.holds(PERSONAL) == V3
    assert sync_world.binned(PERSONAL) == [(PERSONAL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]
    assert remote_file_cache.left_entry(MACHINE, AGENT, PERSONAL) is None


FOLDERS = pytest.mark.parametrize("rel", [REL, PERSONAL], ids=["a shared folder", "a person's own"])


def _alices_own_machine(world, monkeypatch) -> None:
    """The machine is alice's own: the lane's merges there are hers."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr(world.layer, "resolve_machine_sync_identity", AsyncMock(return_value=("alice", "manager")))


@FOLDERS
async def test_a_report_that_waited_at_the_pairs_lock_for_a_refused_save_lands_nothing(sync_world, monkeypatch, rel):
    """Alice's own computer. Its write, the newer by the clocks, waits to be
    applied, and her save is refused there. The report gets its turn while that
    refusal is not read yet, and waits at the pair's lock for the push. Asked
    again once it holds the lock, its path is left: it lands nothing, and the
    compare puts the newer write on both sides, keeps the save and tells her."""
    from core.remote.sync import push
    _people(monkeypatch)
    _alices_own_machine(sync_world, monkeypatch)
    key = (MACHINE, AGENT, rel)
    go = _lane_merge_held(sync_world, monkeypatch)
    m = await _in_step(sync_world, rel=rel)
    await _busy_appliers(sync_world, m)
    m.put(rel, V2, age=-60)                        # the newer of the two
    await m.scan("s-1")
    real, judged = sync_world.cm.push_file, []

    async def refusal_read_late(machine_id, ref, *a, **kw):
        ok = await real(machine_id, ref, *a, **kw)
        if not ok and kw.get("stale_out") and ref.value == rel and not judged:
            # The waiting report asks this push to stop before its refusal is read.
            await until(lambda: (held := push.holder(*key)) is not None and held.stop.is_set())
            judged.append(remote_file_cache.left_entry(*key) is None)
        return ok

    monkeypatch.setattr(sync_world.cm, "push_file", refusal_read_late)
    await sync_world.save(rel, V3)
    await _refused_there(m)
    m.let_out()
    await until(lambda: not satellite_file_transfer._IN_FLIGHT)
    assert judged == [True]
    assert sync_world.holds(rel) == V3 and remote_file_cache.left_entry(*key) is not None
    go.set()
    await sync_world.quiet()
    assert sync_world.holds(rel) == m.holds(rel) == V2 and sync_world.binned(rel) == [(rel, "conflict", V3)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]
    assert remote_file_cache.left_entry(*key) is None


@FOLDERS
async def test_a_report_handled_before_the_saves_push_goes_out_lands_nothing_over_a_newer_save(
        sync_world, monkeypatch, rel):
    """One person on both sides: alice's own computer, its older write and her
    newer save. The report gets its turn before the save's push has gone out:
    the clocks put it before the save, so it lands nothing and the path is left
    for the compare, which puts the newer save on both sides, keeps the older
    write and tells her."""
    from core.remote.sync import push
    _people(monkeypatch)
    _alices_own_machine(sync_world, monkeypatch)
    key = (MACHINE, AGENT, rel)
    m = await _in_step(sync_world, rel=rel)
    await _busy_appliers(sync_world, m)
    m.put(rel, V2)                                 # older than the save
    await m.scan("s-1")
    real, out = push.push_platform_copy, []

    async def not_out_yet(cm, machine_id, agent_slug, rel_path, **kw):
        if rel_path == rel and not out:
            await until(lambda: not satellite_file_transfer._IN_FLIGHT)
            out.append(sync_world.holds(rel))
        return await real(cm, machine_id, agent_slug, rel_path, **kw)

    monkeypatch.setattr(push, "push_platform_copy", not_out_yet)
    await sync_world.save(rel, V3)
    await _release(sync_world, m)
    assert out == [V3]
    assert sync_world.holds(rel) == m.holds(rel) == V3 and sync_world.binned(rel) == [(rel, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]
    assert remote_file_cache.left_entry(*key) is None


@FOLDERS
@pytest.mark.parametrize("first", ["the report, before the delete goes out", "the report", "the compare"])
async def test_a_delete_and_an_older_write_there_end_the_same_whichever_comes_first(
        sync_world, monkeypatch, rel, first):
    """Alice's own computer. She deletes a file whose older write there waits to
    be applied. Whether the write's report gets its turn before her delete goes
    out, after the machine refused it or after the lane's compare, it lands
    nothing: the compare decides as a merge does, the delete stands on both sides
    and the write is kept. The two sides are never apart with no left path."""
    from core.remote import machine_push_lane
    from core.remote.sync import push
    _people(monkeypatch)
    _alices_own_machine(sync_world, monkeypatch)
    key = (MACHINE, AGENT, rel)
    merge_go = _lane_merge_held(sync_world, monkeypatch)
    report = _report_held(sync_world, monkeypatch, rel)
    real_delete, delete_go = push.send_delete, asyncio.Event()

    async def held_delete(cm, machine_id, agent_slug, rel_path, **kw):
        if rel_path == rel and kw.get("door") == push.LANE:
            await delete_go.wait()
        return await real_delete(cm, machine_id, agent_slug, rel_path, **kw)

    monkeypatch.setattr(push, "send_delete", held_delete)
    m = await _in_step(sync_world, rel=rel)
    m.put(rel, V2)                                 # older than the delete
    await m.scan("s-1")
    await asyncio.wait_for(report.came.wait(), 60)
    await sync_world.delete(rel)
    if first == "the report, before the delete goes out":
        report.go.set()
        await asyncio.wait_for(report.done.wait(), 60)
        assert sync_world.holds(rel) is None and m.holds(rel) == V2
        assert remote_file_cache.left_entry(*key) is not None
        delete_go.set()
        merge_go.set()
    else:
        delete_go.set()
        await until(lambda: (left := remote_file_cache.left_entry(*key)) is not None
                    and left.verdict == remote_file_cache.THIRD)
        if first == "the report":
            report.go.set()
            await asyncio.wait_for(report.done.wait(), 60)
            assert sync_world.holds(rel) is None and m.holds(rel) == V2
            assert remote_file_cache.left_entry(*key) is not None
            merge_go.set()
        else:
            merge_go.set()
            await until(lambda: m.holds(rel) is None)
            assert await machine_push_lane.drain(60.0)
            assert sync_world.holds(rel) is None and remote_file_cache.left_entry(*key) is None
            report.go.set()
    await sync_world.quiet()
    assert sync_world.holds(rel) is None and m.holds(rel) is None and sync_world.tombstone(rel) is not None
    assert {(reason, data) for _rel, reason, data in sync_world.binned(rel)} >= {("deleted", V1), ("deleted", V2)}
    assert remote_file_cache.left_entry(*key) is None


async def _left_in_a_persons_folder(world, monkeypatch):
    """Alice's save in her own folder refused by the machine's newer edit there:
    the lane's compare finds a third copy, and the merge it owes waits until the
    event returned is set."""
    _people(monkeypatch)
    key = (MACHINE, AGENT, PERSONAL)
    go = _lane_merge_held(world, monkeypatch)
    m = await _in_step(world, rel=PERSONAL)
    assert (await remote_file_flow.pull_through("s-1", PERSONAL)).read_bytes() == V1   # a record
    m.put(PERSONAL, V3, age=-60)
    await world.save(PERSONAL, V2)
    await until(lambda: (left := remote_file_cache.left_entry(*key)) is not None
                and left.verdict == remote_file_cache.THIRD)
    return m, go


async def test_a_merge_with_no_person_leaves_a_persons_left_path_to_the_lane(sync_world, monkeypatch):
    """A merge on a machine with no person compares nothing in alice's folder, so
    the path it could not compare stays left, and the lane's compare, made as
    alice, settles it by the clocks."""
    m, go = await _left_in_a_persons_folder(sync_world, monkeypatch)
    assert await sync_world.merge(m, session_username="")
    assert remote_file_cache.left_entry(MACHINE, AGENT, PERSONAL) is not None
    assert sync_world.holds(PERSONAL) == V2 and m.holds(PERSONAL) == V3
    go.set()
    await sync_world.quiet()
    assert sync_world.holds(PERSONAL) == m.holds(PERSONAL) == V3
    assert sync_world.binned(PERSONAL) == [(PERSONAL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]
    assert remote_file_cache.left_entry(MACHINE, AGENT, PERSONAL) is None


async def test_a_persons_left_path_is_compared_as_its_owner(sync_world, monkeypatch):
    """The machine names nobody, and the lane's compare of a path left in alice's
    folder pulls the machine's newer copy as alice: her refused save is kept."""
    m, go = await _left_in_a_persons_folder(sync_world, monkeypatch)
    go.set()
    await sync_world.quiet()
    assert sync_world.holds(PERSONAL) == m.holds(PERSONAL) == V3
    assert sync_world.binned(PERSONAL) == [(PERSONAL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]


async def test_a_turned_down_save_outlives_a_restart(sync_world, monkeypatch):
    """A restart forgets the left path and the refused save's mark, and the next
    merge with alice compares her folder as any merge: her machine's newer edit
    stands on both sides, and her save is kept and she is told."""
    m, _go = await _left_in_a_persons_folder(sync_world, monkeypatch)
    forget_what_a_restart_forgets()
    assert await sync_world.merge(m, session_username="alice")
    await sync_world.told()
    assert sync_world.holds(PERSONAL) == m.holds(PERSONAL) == V3
    assert sync_world.binned(PERSONAL) == [(PERSONAL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices if n["title"].startswith("Recover")] == ["sub-alice"]


async def test_a_report_that_waits_puts_its_path_back_on_the_lane(sync_world, monkeypatch):
    """A path left for a compare whose copy here changed since the two last held.
    The lane settled it once and could compare nothing (the machine did not
    answer), so it holds no name of it. The machine's report of its own change
    lands nothing and puts the name back on the lane, whose compare then puts the
    newer copy on both sides."""
    from core.remote import machine_push_lane
    from core.remote.sync import push
    key = (MACHINE, AGENT, REL)
    m = await _in_step(sync_world)
    real, unanswered = push._probe, []

    async def first_unanswered(cm, machine_id, agent_slug, rel_path):
        if rel_path == REL and not unanswered:
            unanswered.append(rel_path)
            return None
        return await real(cm, machine_id, agent_slug, rel_path)

    monkeypatch.setattr(push, "_probe", first_unanswered)
    sync_world.write(REL, V2, age=3600)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNJUDGED)
    push.to_lane(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert unanswered == [REL] and not machine_push_lane.owed(MACHINE, AGENT, REL)
    assert remote_file_cache.left_entry(*key) is not None
    m.put(REL, V3, age=0)                          # the newer
    await _report(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V3 and remote_file_cache.left_entry(*key) is None


@pytest.mark.parametrize("newer", ["the machine's", "the platform's"])
async def test_a_path_left_by_a_read_ends_with_the_newer_copy_on_both_sides(sync_world, newer):
    """A read could not compare, so the path is left with no save refused, and
    the platform's copy changed since the two last held. The machine's report of
    its own change lands nothing: the lane's compare and the merge it owes put the
    newer copy on both sides, and the other is kept."""
    key = (MACHINE, AGENT, REL)
    m = await _in_step(sync_world)
    machine_newer = newer == "the machine's"
    sync_world.write(REL, V2, age=3600 if machine_newer else 0)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNJUDGED)
    m.put(REL, V3, age=0 if machine_newer else 3600)
    await _report(sync_world, m)
    win, lose = (V3, V2) if machine_newer else (V2, V3)
    assert sync_world.holds(REL) == m.holds(REL) == win and sync_world.binned(REL) == [(REL, "conflict", lose)]
    assert remote_file_cache.left_entry(*key) is None


async def test_a_delete_reported_of_a_path_left_for_a_compare_lands_nothing(sync_world):
    """The path waits for a compare, and the platform saved it since. The
    machine's delete of it lands nothing here: the lane's compare decides, and
    the newer save goes there."""
    m = await _in_step(sync_world)
    remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    sync_world.write(REL, V3)
    m.remove(REL)
    await _report(sync_world, m)
    await until(lambda: m.holds(REL) == V3)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V3 and sync_world.tombstone(REL) is None


async def test_a_rename_reported_of_a_path_left_for_a_compare_keeps_the_save_there(sync_world):
    """The machine renames a path that waits for a compare, which the platform
    saved since: the new name lands as any new file, the old name's delete lands
    nothing, and the lane's compare puts the newer save under the old name."""
    m = await _in_step(sync_world)
    remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    sync_world.write(REL, V3)
    renamed = "workspace/renamed.md"
    m.remove(REL)
    m.put(renamed, V1)
    await _report(sync_world, m)
    await until(lambda: m.holds(REL) == V3)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V3 and sync_world.tombstone(REL) is None
    assert sync_world.holds(renamed) == m.holds(renamed) == V1


async def test_a_write_that_waited_with_the_platforms_own_bytes_keeps_nothing(sync_world):
    m = await _in_step(sync_world)
    await _busy_appliers(sync_world, m)
    m.put(REL, V2)
    await m.scan("s-1")
    await sync_world.save(REL, V2)
    await until(lambda: sync_world.base(REL) == sha(V2))
    await _release(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V2 and not sync_world.binned(REL)


async def test_a_large_write_whose_report_waits_refuses_a_save_and_is_kept(sync_world):
    """The same with a write too large to ride its report: it is pulled for the
    compare and goes to the bin."""
    m = await _in_step(sync_world)
    await _busy_appliers(sync_world, m)
    large = b"z" * (1200 * 1024)
    m.put(REL, large)
    await m.scan("s-1")
    await sync_world.save(REL, V3)
    await _refused_there(m)
    assert m.holds(REL) == large
    await _release(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V3
    assert sync_world.binned(REL) == [(REL, "conflict", large)]


@pytest.mark.parametrize("action", ["write", "delete"])
async def test_a_report_after_a_reconnect_is_newer_than_a_landing_before_it(sync_world, action):
    """The count is the process's, so a new connection starts behind no ack."""
    m = await _in_step(sync_world)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert m.holds(REL) == V2
    await m.drop()
    await m.connect()
    if action == "write":
        m.put(REL, V3, age=0)
    else:
        m.remove(REL)
    await _report(sync_world, m)
    assert sync_world.holds(REL) == (V3 if action == "write" else None)


@pytest.mark.parametrize("action", ["delete", "write"])
async def test_a_report_received_right_behind_the_ack_is_applied(sync_world, monkeypatch, action):
    """The save landed, the agent changed the file at once, and both answers arrive
    in one read, before the save's base row is written: the report is newer than the
    save, and the save is the copy the machine held."""
    wrote = asyncio.Event()
    loop = asyncio.get_running_loop()
    real = sync_state_store.record_one

    def late(machine, agent, rel, file_hash, mtime):
        if file_hash == sha(V2):
            asyncio.run_coroutine_threadsafe(wrote.wait(), loop).result(10)
        return real(machine, agent, rel, file_hash, mtime)

    m = await _in_step(sync_world)
    monkeypatch.setattr(sync_state_store, "record_one", late)
    file_author_store.record(AGENT, REL, "bob")
    m.control_open.clear()
    await sync_world.save(REL, V2, writer="bob")
    await until(lambda: m.holds(REL) == V2 and len(m.control) == 1)
    if action == "delete":
        m.remove(REL)
    else:
        m.put(REL, V3)
    await m.scan("s-1")
    assert [f["type"] for f in m.control] == ["ack", "file_changed"]
    m.let_out()
    await until(lambda: sync_world.holds(REL) == (None if action == "delete" else V3))
    wrote.set()
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == (None if action == "delete" else V3)
    assert sync_world.binned() == ([(REL, "deleted", V2)] if action == "delete" else [])


async def test_a_report_made_before_the_push_was_applied_is_received_before_its_ack(sync_world):
    """The program's one queue: the order the two arrive in is the order they
    were made in. The delete is judged before the ack came, and the save is one
    the machine had not held."""
    m = await _in_step(sync_world)
    m.control_open.clear()
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.save(REL, V2)
    await until(lambda: m.holds(REL) == V2 and len(m.control) == 2)
    assert [f["type"] for f in m.control] == ["file_changed", "ack"]
    await sync_world.cm.handle_message(MACHINE, m.control.popleft())
    await until(lambda: not satellite_file_transfer._IN_FLIGHT)
    await _release(sync_world, m)
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


async def test_a_scan_never_reports_a_path_a_push_wrote_while_it_looked(sync_world, monkeypatch):
    """The scan saw the file gone, the push landed before its claim."""
    from satellite.transport import file_sync as program_sync
    m = await _in_step(sync_world)
    m.remove(REL)
    looked = asyncio.Event()
    go_on = asyncio.Event()
    real = program_sync.snapshot_agent_dir
    loop = asyncio.get_running_loop()

    def slow(agent_dir):
        out = real(agent_dir)
        loop.call_soon_threadsafe(looked.set)
        asyncio.run_coroutine_threadsafe(go_on.wait(), loop).result(10)
        return out

    monkeypatch.setattr(program_sync, "snapshot_agent_dir", slow)
    scan = asyncio.ensure_future(m.look("s-1"))
    await looked.wait()
    await sync_world.save(REL, V2)
    await until(lambda: m.holds(REL) == V2)
    go_on.set()
    assert await m.tell("s-1", await scan) == []
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2


async def test_a_report_kept_while_the_link_was_down_meets_the_save_made_meanwhile(sync_world):
    """The delete was made first and is applied last: the save stands on both sides."""
    m = await _in_step(sync_world)
    await m.drop()
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.save(REL, V2)
    await m.connect()
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert not sync_world.binned(REL) and await m.scan("s-1") == []


@pytest.mark.parametrize("first", ["the delete", "the save"])
async def test_a_delete_and_a_save_the_machine_has_not_got(sync_world, first):
    """A save before the delete is applied stands. After it, it is a new file."""
    m = await _in_step(sync_world)
    m.remove(REL)
    if first == "the delete":
        await _report(sync_world, m)
        assert sync_world.holds(REL) is None
        await sync_world.save(REL, V2)
    else:
        sync_world.write(REL, V2)
        await _report(sync_world, m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.tombstone(REL) is None


async def test_a_large_copy_a_delete_is_judged_by_holds_no_fleet_slot(sync_world, monkeypatch):
    """Its hash is read with the fleet's slot given back."""
    from core.remote import remote_file_cache as cache
    m = await _in_step(sync_world)
    free: list[int] = []
    real = cache._platform_digest

    def digest(*a):
        free.append(sync_world.cm._fc_global_sem._value)
        return real(*a)

    monkeypatch.setattr(cache, "_platform_digest", digest)
    m.remove(REL)
    await _report(sync_world, m)
    assert free == [config.SAT_FILE_CHANGED_CONCURRENCY_GLOBAL] and sync_world.holds(REL) is None


async def test_a_delete_past_the_bound_of_writes_is_applied(sync_world, monkeypatch):
    """The machine never says it again: its baseline has moved."""
    m = await _in_step(sync_world)
    await _busy_appliers(sync_world, m)
    monkeypatch.setattr(config, "SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE",
                        config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE)
    m.remove(REL)
    assert [c["action"] for c in await m.scan("s-1")] == ["delete"]
    m.put("workspace/a-write.md", V2, age=0)
    await m.scan("s-1")
    await _release(sync_world, m)
    assert sync_world.holds(REL) is None and sync_world.tombstone(REL)["origin"] == "live-delete"
    assert sync_world.holds("workspace/a-write.md") is None      # a write past it is shed, the merge's
    await sync_world.merge(m)
    assert sync_world.holds("workspace/a-write.md") == V2


async def test_waiting_deletes_take_no_place_of_a_write(sync_world, monkeypatch):
    m = await _in_step(sync_world)
    for n in range(6):
        sync_world.in_step(m, f"workspace/d{n}.md", V1)
    m.begin("s-1")
    monkeypatch.setattr(config, "SAT_FILE_CHANGED_MAX_INFLIGHT_PER_MACHINE",
                        config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE + 1)
    await _busy_appliers(sync_world, m)
    for n in range(6):
        m.remove(f"workspace/d{n}.md")
    await m.scan("s-1")
    m.put(REL, V2, age=0)
    await m.scan("s-1")
    await _release(sync_world, m)
    assert sync_world.holds(REL) == V2
    assert all(sync_world.holds(f"workspace/d{n}.md") is None for n in range(6))
    assert sync_world.cm._fc_lane(MACHINE).deletes == sync_world.cm._fc_lane(MACHINE).inflight == 0


async def test_deletes_have_a_bound_of_their_own(sync_world, monkeypatch, caplog):
    m = await _in_step(sync_world)
    sync_world.in_step(m, "workspace/second.md", V1)
    m.begin("s-1")
    await _busy_appliers(sync_world, m)
    monkeypatch.setattr(satellite_file_transfer, "DELETES_MAX_INFLIGHT", 1)
    m.remove(REL)
    m.remove("workspace/second.md")
    await m.scan("s-1")
    await _release(sync_world, m)
    assert [sync_world.holds(rel) for rel in (REL, "workspace/second.md")].count(None) == 1
    assert "shed (the next merge reconciles them)" in caplog.text


# -- a delete against a save ------------------------------------------------------------------


async def _delete_paused(world, m, monkeypatch, where):
    """The live delete of ``REL`` stops at ``where`` until the event is set."""
    reached, go_on = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    real = getattr(where[0], where[1])

    def paused(*a, **kw):
        loop.call_soon_threadsafe(reached.set)
        asyncio.run_coroutine_threadsafe(go_on.wait(), loop).result(10)
        return real(*a, **kw)

    monkeypatch.setattr(where[0], where[1], paused)
    m.remove(REL)
    await m.scan("s-1")
    await asyncio.wait_for(reached.wait(), 10)
    return go_on


@pytest.mark.parametrize("where", [(file_tombstones_store, "record"), (landing, "_remove_file")],
                         ids=["before the record", "before the removal"])
@pytest.mark.parametrize("how", ["a write", "a save", "a write of the same size", "a file of the same size"])
async def test_a_save_between_the_capture_and_the_removal_stands_and_goes_back(
        sync_world, monkeypatch, where, how):
    """The copy is looked at once more. The machine never had this one."""
    m = await _in_step(sync_world)
    go_on = await _delete_paused(sync_world, m, monkeypatch, where)
    saved = V1.upper() if how.endswith("the same size") else V2
    if how == "a save":
        await sync_world.save(REL, saved)
    elif how == "a file of the same size":
        fresh = sync_world.write("workspace/fresh.md", saved)
        os.replace(fresh, sync_world.path(REL))
    else:
        sync_world.write(REL, saved)
    go_on.set()
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == saved and not sync_world.binned()
    assert sync_world.tombstone(REL) is None and sync_world.base(REL) == sha(saved)


@pytest.mark.parametrize("what", ["st_size", "st_ino", "st_ctime_ns"])
async def test_the_second_look_is_the_size_the_inode_and_the_change_time(what):
    """A replaced file's clock may read the same within its tick, and one written in
    place keeps its inode."""
    was = {"st_size": 3, "st_ino": 7, "st_ctime_ns": 11}
    assert landing._seen(SimpleNamespace(**was)) == landing._seen(SimpleNamespace(**was, st_mtime_ns=5))
    assert landing._seen(SimpleNamespace(**was)) != landing._seen(SimpleNamespace(**{**was, what: 0}))


async def test_a_file_made_under_the_name_of_one_that_is_gone_stands(sync_world, monkeypatch):
    """Nothing was there when the report was judged."""
    m = await _in_step(sync_world)
    sync_world.path(REL).unlink()
    go_on = await _delete_paused(sync_world, m, monkeypatch, (file_tombstones_store, "record"))
    sync_world.write(REL, V2)
    go_on.set()
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.tombstone(REL) is None


async def test_a_save_inside_the_removal_itself_goes_with_the_file(sync_world, monkeypatch):
    """Two system calls are left. The bin holds the copy before the save."""
    m = await _in_step(sync_world)
    go_on = await _delete_paused(sync_world, m, monkeypatch, (file_sync, "apply_incoming_file"))
    sync_world.write(REL, V2)
    go_on.set()
    await sync_world.quiet()
    assert sync_world.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]


async def test_a_save_after_the_delete_stands_and_retires_its_record(sync_world):
    m = await _in_step(sync_world)
    m.remove(REL)
    await _report(sync_world, m)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.tombstone(REL) is None


@pytest.mark.parametrize("size", [len(V3), 2 * 1024 * 1024], ids=["inline", "pulled"])
async def test_a_reports_write_leaves_a_save_made_after_its_look(sync_world, monkeypatch, size):
    """A report's write was judged against the copy both held (nothing to keep).
    A save lands before the write: nothing lands over it, and the computer's copy
    is there or in the Recover bin."""
    edit = (V3 * (size // len(V3) + 1))[:size]
    real = landing.machines_person
    done: list[int] = []

    async def person(machine_id, sec):
        if not done:
            sync_world.write(REL, V2)
            done.append(1)
        return await real(machine_id, sec)

    monkeypatch.setattr(landing, "machines_person", person)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.begin("s-1")
    m.put(REL, edit, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert done and sync_world.holds(REL) == V2
    assert m.holds(REL) == edit or any(kept == edit for _p, _r, kept in sync_world.binned())


async def test_a_reports_inline_write_that_did_not_land_leaves_its_path_for_a_merge(sync_world, monkeypatch):
    """As above, inline. The computer's copy is not the one the two last held, so
    the path is left and the lane's merge compares it with the save at once: both
    sides end with one copy, and neither the save nor the edit is lost."""
    real = landing.machines_person
    done: list[int] = []

    async def person(machine_id, sec):
        if not done:
            sync_world.write(REL, V2)
            done.append(1)
        return await real(machine_id, sec)

    monkeypatch.setattr(landing, "machines_person", person)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.begin("s-1")
    m.put(REL, V3, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert done and sync_world.holds(REL) == m.holds(REL)
    assert {V2, V3} <= {sync_world.holds(REL), *(kept for _p, _r, kept in sync_world.binned(REL))}
