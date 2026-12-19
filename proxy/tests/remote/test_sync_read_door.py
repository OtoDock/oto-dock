"""What a read of a machine's file (``pull_through``) does with the two copies,
as it stands, and what a tool's write after it does.

A test whose docstring starts with "Loses a copy" states an answer that loses or
replaces a copy somebody made. It changes with that answer.
"""

import asyncio
import os
import time

import pytest

import config
from core import placement
from core.remote import machine_push_lane, remote_file_cache, remote_file_flow
from core.remote.satellite_file_verbs import SatelliteFileVerbsMixin
from storage.files import file_tombstones_store, sync_state_store
from tests.remote.sync_rig import (
    AGENT,
    MACHINE,
    OLD_S,
    OTHER,
    REL,
    forget_what_a_restart_forgets,
    settle,
    sha,
    until,
)

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"
KEY = (MACHINE, AGENT, REL)


async def _pair(world, *, settled=True, sid="s-1", username="alice"):
    """One machine in step at V1. ``settled``: a merge of the pair has finished."""
    m = await world.machine()
    world.hold(sid, username=username)
    world.in_step(m, REL, V1)
    if settled:
        await world.merge(m)
        m.frames.clear()
    return m


async def _read(sid="s-1", rel=REL, **kw):
    path = await remote_file_flow.pull_through(sid, rel, **kw)
    return path.read_bytes() if path is not None else None


# -- which copy the read answers ------------------------------------------------------------


async def test_the_machines_change_is_taken_when_the_platform_has_none(sync_world):
    m = await _pair(sync_world)
    m.put(REL, V2)
    assert await _read() == V2
    assert sync_world.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert not sync_world.binned()


@pytest.mark.parametrize("left", [False, True], ids=["nobody marked it", "a refused save left there"])
async def test_a_read_whose_probe_gets_no_answer_never_pulls_over_a_copy_nobody_shared(
        sync_world, monkeypatch, left):
    """It serves the platform's copy and leaves the path to the machine's lane,
    which settles it once the machine answers."""
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    if left:
        remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED, person="sub-alice")
    m.put(REL, V3)

    async def no_answer(*a, **kw):
        return None

    monkeypatch.setattr(sync_world.cm, "stat_file", no_answer)
    clash: list = []
    assert await _read(clash=clash) == V2
    assert sync_world.holds(REL) == V2 and m.holds(REL) == V3
    assert not [f for f in m.frames if f.get("type") == "file_pull"]
    assert remote_file_cache.left_entry(MACHINE, AGENT, REL) is not None
    # A tool that would write is told of the clash, and refused.
    assert clash == [(REL, False)]


@pytest.mark.parametrize("machine", [V1, V3], ids=["the machine is as it was", "the machine changed too"])
@pytest.mark.parametrize("based", [True, False], ids=["based", "no base"])
async def test_a_platform_edit_nobody_marked_is_compared_before_any_pull(sync_world, machine, based):
    """A session on the platform's own folder changed the file. The read compares
    the machine's copy first and serves the platform's. The copy the two last held
    there takes the platform's. Anything else is left for the merge its lane owes."""
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    m.put(REL, machine)
    if not based:
        sync_state_store.clear_one(MACHINE, AGENT, REL)
    assert await _read() == V2 and sync_world.holds(REL) == V2
    await sync_world.quiet()
    ours = based and machine == V1
    assert m.holds(REL) == sync_world.holds(REL) == V2
    assert sync_world.binned() == ([] if ours else [(REL, "conflict", machine)])


async def test_a_platform_edit_made_after_the_read_stands(sync_world):
    """The other order: the next read asks the machine, whose copy has not moved."""
    m = await _pair(sync_world)
    assert await _read() == V1
    sync_world.write(REL, V2)
    assert await _read() == V2 and m.holds(REL) == V1
    assert sync_world.holds(REL) == V2


async def test_before_the_pairs_first_merge_a_platform_edit_is_served_and_nothing_moves(sync_world):
    m = await _pair(sync_world, settled=False)
    sync_world.write(REL, V2)
    m.put(REL, V3)
    fallback: list[str] = []
    assert await _read(fallback=fallback) == V2
    assert m.holds(REL) == V3 and sync_world.base(REL) == sha(V1) and not m.pushes(REL)
    # The caller is not told that it got the platform's copy.
    assert fallback == []


async def test_a_file_the_machine_lacks_is_served_from_the_platform_and_said(sync_world):
    m = await _pair(sync_world)
    m.remove(REL)
    fallback: list[str] = []
    assert await _read(fallback=fallback) == V1 and fallback == [REL]


async def test_a_platform_copy_on_its_way_is_served(sync_world):
    m = await _pair(sync_world)
    m.freeze()
    await sync_world.save(REL, V2)
    await until(lambda: machine_push_lane.owed(MACHINE, AGENT, REL) == machine_push_lane.WRITE)
    assert await _read() == V2
    m.thaw()
    await sync_world.quiet()
    assert m.holds(REL) == V2


async def test_a_delete_on_its_way_is_no_file(sync_world):
    m = await _pair(sync_world)
    m.freeze()
    for n in range(machine_push_lane.WORKERS):        # the workers wait on frozen pushes
        sync_world.write(f"workspace/large{n}.bin", b"x" * (3 * 1024 * 1024))
        machine_push_lane.mark(MACHINE, AGENT, f"workspace/large{n}.bin")
    await sync_world.delete(REL)
    assert await _read() is None and m.holds(REL) == V1
    m.thaw()
    await sync_world.quiet()
    assert m.holds(REL) is None


@pytest.mark.parametrize(("after_s", "offset", "found"), [
    (60.0, 0.0, True), (1.0, 0.0, False), (-60.0, 0.0, False), (60.0, None, False)])
async def test_a_copy_past_a_delete_is_judged_by_the_clocks(sync_world, after_s, offset, found):
    """The merge's own rule, for a read, which knows no content to break a tie with."""
    m = await _pair(sync_world)
    m.conn.clock_offset = offset
    deleted_at = time.time() - 600
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, deleted_at, origin="dashboard")
    path = m.put(REL, V2)
    os.utime(path, (deleted_at + after_s, deleted_at + after_s))
    assert await _read() == (V2 if found else None)
    assert m.holds(REL) == V2 and not sync_world.binned()


async def test_a_file_the_machine_made_after_its_own_delete_is_read(sync_world):
    m = await _pair(sync_world)
    m.begin("s-1")
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) is None
    path = m.put(REL, V2)
    os.utime(path, (1.0, 1.0))
    assert await _read() == V2 and m.holds(REL) == V2


# -- a failed push's mark ------------------------------------------------------------------------


async def _marked(world, m, *, stale):
    """A save (V2) the machine does not hold, marked ahead with the stat it had."""
    st = m.path(REL).stat()
    world.write(REL, V2)
    pst = world.path(REL).stat()
    remote_file_flow.note_platform_ahead(
        MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns, stale=stale, failed=not stale,
        machine={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})


@pytest.mark.parametrize("stale", [True, False], ids=["refused as stale", "failed"])
async def test_a_later_machine_copy_is_taken_and_the_save_that_missed_it_kept(sync_world, stale):
    """The save is in the bin whether the computer refused it or its push failed,
    and its reader is told either way, one person's own failed save included:
    alice maps to no account here, so the managers."""
    m = await _pair(sync_world)
    await _marked(sync_world, m, stale=stale)
    m.put(REL, V3)
    assert await _read() == V3
    await sync_world.told()
    assert sync_world.binned() == [(REL, "conflict", V2)]
    assert [(n["scope"], n["target"], n.get("audience")) for n in sync_world.notices] == [("agent", AGENT, "manager")]


async def test_a_mark_whose_machine_has_not_moved_is_served_and_pushed_again(sync_world):
    m = await _pair(sync_world)
    await _marked(sync_world, m, stale=False)
    assert await _read() == V2
    await until(lambda: m.holds(REL) == V2)
    await settle()
    assert sync_world.base(REL) == sha(V2) and KEY not in remote_file_flow._platform_ahead


async def test_a_mark_with_no_record_of_the_machines_copy_is_served_said_and_pushed_again(sync_world, caplog):
    """A save marked ahead with no record of what the computer held (a mark made
    before any pull of the path): the platform copy is served, the log says it
    goes there again, and it does."""
    import logging
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    pst = sync_world.path(REL).stat()
    remote_file_flow.note_platform_ahead(MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns, failed=True)
    with caplog.at_level(logging.WARNING, logger="otodock.remote-file-flow"):
        assert await _read() == V2
    assert (f"pull_through: no record of {REL} on machine {MACHINE[:8]}, the platform copy is served "
            "and pushed there again") in caplog.text
    await until(lambda: m.holds(REL) == V2)
    await settle()
    assert sync_world.base(REL) == sha(V2) and KEY not in remote_file_flow._platform_ahead


async def test_a_read_never_pushes_a_refused_save_over_the_change_that_made_it_refuse(sync_world):
    """The refused save is left on the machine: a read serves it and sends nothing.
    The lane finds a third copy, and the merge it owes keeps the machine's change."""
    m = await _pair(sync_world)
    assert await _read() == V1
    m.put(REL, V3)
    await sync_world.save(REL, V2)
    assert await _read() == V2
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", V3)]
    assert remote_file_cache.left_entry(MACHINE, AGENT, REL) is None and KEY not in remote_file_flow._platform_ahead


# -- a save while the read's pull streams -----------------------------------------------------------


@pytest.mark.parametrize("same", [False, True], ids=["a save", "its size and time put back"])
async def test_a_save_while_the_pull_streams_stays_and_both_copies_are_kept(sync_world, same):
    """The pull lands only over the copy it was judged against: the save stays,
    the machine's copy is left there, and the merge the lane owes keeps it. A
    rewrite that puts the size and the time back is a save too."""
    m = await _pair(sync_world)
    m.put(REL, V3)
    m.bulk_open.clear()
    read = asyncio.ensure_future(_read())
    await until(lambda: m.bulk)
    saved = V1.upper() if same else V2
    before = os.lstat(sync_world.path(REL))
    sync_world.write(REL, saved)
    if same:
        os.utime(sync_world.path(REL), ns=(before.st_atime_ns, before.st_mtime_ns))
    m.let_out()
    assert await read == saved and sync_world.holds(REL) == saved
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == saved and sync_world.binned() == [(REL, "conflict", V3)]


def _commit_waits(monkeypatch):
    """A pull's commit has every byte and waits: ``(reached, go_on)``."""
    reached, go_on = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    real = SatelliteFileVerbsMixin._commit_pull_sync

    def paused(self, st):
        loop.call_soon_threadsafe(reached.set)
        asyncio.run_coroutine_threadsafe(go_on.wait(), loop).result(10)
        return real(self, st)

    monkeypatch.setattr(SatelliteFileVerbsMixin, "_commit_pull_sync", paused)
    return reached, go_on


async def test_a_saves_push_and_a_reads_pull_cross(sync_world, monkeypatch):
    """The save's push waits for the read's pull, so the two copies never change
    places, and the pull lands nothing over the save. The machine's copy is left
    there, and the merge the lane owes keeps it."""
    m = await _pair(sync_world)
    m.put(REL, V3)
    reached, go_on = _commit_waits(monkeypatch)
    read = asyncio.ensure_future(_read())
    await asyncio.wait_for(reached.wait(), 10)
    await sync_world.save(REL, V2)
    await settle()
    assert not m.pushes(REL, action="write") and m.holds(REL) == V3
    go_on.set()
    assert await read == V2
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", V3)]


async def test_a_pull_that_brought_the_copy_both_held_while_a_save_landed_leaves_nothing(sync_world):
    """Nothing of a person is there: the path is not left, and the save goes there
    expecting the copy the read probed."""
    m = await _pair(sync_world)
    m.put(REL, V1, age=30)                         # the same bytes, a new time: the read pulls
    m.bulk_open.clear()
    read = asyncio.ensure_future(_read())
    await until(lambda: m.bulk)
    sync_world.write(REL, V2)
    m.let_out()
    assert await read == V2
    assert remote_file_cache.left_entry(MACHINE, AGENT, REL) is None
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and not sync_world.binned()
    assert m.pushes(REL, action="write")[-1]["expect"] != "live"


async def test_a_read_cancelled_in_the_commit_of_a_pull_whose_copy_moved_lands_nothing(sync_world, monkeypatch):
    """What came and did not land is never handed back as landed: the base stays."""
    m = await _pair(sync_world)
    m.put(REL, V3)
    reached, go_on = _commit_waits(monkeypatch)
    read = asyncio.ensure_future(_read())
    await asyncio.wait_for(reached.wait(), 10)
    sync_world.write(REL, V2)
    read.cancel()
    await settle()
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await read
    assert sync_world.holds(REL) == V2 and sync_world.base(REL) == sha(V1)


# -- what a read leaves behind ------------------------------------------------------------------------


async def test_a_read_brings_the_author_the_tombstone_and_the_dashboard_up_to_date(sync_world):
    m = await _pair(sync_world, sid="s-bob", username="bob")
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    m.put(REL, V2)
    assert await _read("s-bob") == V2
    assert sync_world.author(REL) == "bob"
    assert sync_world.tombstone(REL) is None and sync_world.refreshed == [REL]


async def test_a_read_of_a_file_nobody_changed_there_leaves_its_author(sync_world, monkeypatch):
    """Bob reads alice's file from his own computer. Alice's next change, by a door that
    writes no author, is then kept when his computer's replaces it, and she is told."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _pair(sync_world, sid="s-bob", username="bob")
    assert await _read("s-bob") == V1 and any(f["type"] == "file_pull" for f in m.frames)
    assert sync_world.author(REL) == "alice"
    m.begin("s-bob")
    sync_world.write(REL, V2, age=60)              # before his change, by the clocks
    m.put(REL, V3, age=0)
    await m.scan("s-bob")
    await sync_world.quiet()
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]


async def test_a_read_that_finds_both_equal_records_them_and_moves_nothing(sync_world):
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    m.put(REL, V2)
    assert await _read() == V2
    await sync_world.quiet()
    assert sync_world.base(REL) == sha(V2) and not m.pushes(REL, action="write")


async def test_a_read_compares_a_third_copy_once(sync_world, monkeypatch):
    """The entry keeps the copy it was compared at: a second read pulls nothing."""
    monkeypatch.setattr(machine_push_lane, "_ensure_workers", lambda lane: None)       # nothing settles
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    m.put(REL, V3)
    assert await _read() == V2
    pulls = [f for f in m.frames if f.get("type") == "file_pull"]
    assert pulls and await _read() == V2
    assert [f for f in m.frames if f.get("type") == "file_pull"] == pulls


async def test_a_read_never_brings_the_older_copy_back_over_a_newer_platform_copy(sync_world):
    """The machine's copy is the one both last held, and the platform's is newer:
    the read serves the platform's, which goes there."""
    m = await _pair(sync_world, sid="s-bob", username="bob")
    sync_world.write(REL, V2)
    assert await _read("s-bob") == V2 and sync_world.holds(REL) == V2
    await sync_world.quiet()
    assert m.holds(REL) == V2 and not sync_world.binned()


@pytest.mark.parametrize("kind, scope", [
    (placement.KIND_ADMIN_REMOTE, "admin"), (placement.KIND_COMPUTE, "compute"),
    (placement.KIND_USER_REMOTE, "admin")])     # an admin's, attached by the admin
async def test_a_read_on_a_machine_several_people_share_names_nobody(sync_world, monkeypatch, kind, scope):
    """Whose session found the file there says nothing of who wrote it. The next
    change over it keeps a copy then, whoever makes it."""
    from storage import remote_store
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda machine_id: {"pairing_scope": scope})
    m = await sync_world.machine()
    sync_world.hold("s-bob", username="bob", kind=kind)
    sync_world.in_step(m, REL, V1)
    await sync_world.merge(m)
    m.put(REL, V2)
    assert await _read("s-bob") == V2 and sync_world.author(REL) is None


async def test_after_a_read_the_next_change_of_somebody_else_keeps_it(sync_world, monkeypatch):
    """Bob's work arrives by a read, and alice's machine replaces it."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _pair(sync_world, sid="s-bob", username="bob")
    m.put(REL, V2)
    assert await _read("s-bob") == V2
    m2 = await sync_world.machine(OTHER)
    sync_world.hold("s-alice", OTHER)
    m2.put(REL, V1)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), 1.0)
    m2.begin("s-alice")
    m2.put(REL, V3, age=-60)                       # after the read, by the clocks
    await m2.scan("s-alice")
    await sync_world.quiet()
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-bob"]


@pytest.mark.parametrize("edited", [False, True])
async def test_a_reads_pull_reaches_the_agents_other_machines_by_content(sync_world, edited):
    """The bytes a read brought go to the agent's other machines, each push
    expecting that machine's own copy by its hash: an edit made there refuses it,
    and the merge its lane then owes keeps it in the Recover bin (the platform's
    copy is the newer)."""
    m = await _pair(sync_world)
    m2 = await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    m2.put(REL, V1)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), 1.0)
    if edited:
        m2.put(REL, V3)
    m.put(REL, V2)
    assert await _read() == V2
    await sync_world.quiet()
    assert m2.pushes(REL)[-1]["expect"]["hashes"][0] == sha(V1)
    assert m2.holds(REL) == V2
    assert ((REL, "conflict", V3) in sync_world.binned()) is edited


async def test_a_read_past_the_bins_size_records_its_base(sync_world, monkeypatch):
    m = await _pair(sync_world)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    m.put(REL, V2)
    assert await _read() == V2 and sync_world.base(REL) == sha(V2)


# -- a tool's write after a read ------------------------------------------------------------------------


async def _tool_writes(world, data):
    world.write(REL, data)
    return await remote_file_flow.push_back("s-1", REL)


async def test_a_tools_write_after_a_read_of_the_machines_copy_reaches_it(sync_world):
    m = await _pair(sync_world)
    m.put(REL, V2)
    assert await _read() == V2
    assert await _tool_writes(sync_world, V3) is True
    assert m.holds(REL) == V3 and sync_world.base(REL) == sha(V3)


async def test_a_machine_edit_between_the_read_and_the_tools_write_is_not_replaced(sync_world):
    m = await _pair(sync_world)
    assert await _read() == V1
    m.put(REL, V2)
    assert await _tool_writes(sync_world, V3) is False
    assert m.holds(REL) == V2 and sync_world.holds(REL) == V3


@pytest.mark.parametrize("age", [OLD_S, 0.0], ids=["older than 5 s", "of this moment"])
async def test_a_tools_write_after_a_read_that_served_the_platform_leaves_the_machines_edit(sync_world, age):
    """The read served the platform's because both sides had changed. The write
    that follows has no record of the machine's copy and expects the one it last
    held by its hash, whatever the edit's age, so it is refused."""
    m = await _pair(sync_world, settled=False)
    sync_world.write(REL, V2)
    m.put(REL, b"the machine's own edit", age=age)
    assert await _read() == V2
    assert await _tool_writes(sync_world, V3) is False
    assert m.holds(REL) == b"the machine's own edit" and sync_world.holds(REL) == V3


# -- a caller that leaves --------------------------------------------------------------------------------


async def _path_lock_is_free():
    lock = await remote_file_cache._acquire_global_path_lock(AGENT, REL)
    async with asyncio.timeout(5):
        async with lock:
            return True


async def test_a_read_whose_pull_fails_leaves_the_save_and_the_bin_as_they_were(sync_world, monkeypatch):
    """The machine refused the save and its copy changed since. Nothing replaced it."""
    m = await _pair(sync_world)
    assert await _read() == V1
    await _marked(sync_world, m, stale=True)
    m.put(REL, V3)

    async def lost(*a, **kw):
        return False

    monkeypatch.setattr(sync_world.cm, "pull_file_to_path", lost)
    assert await _read() == V2 and sync_world.holds(REL) == V2 and not sync_world.binned()


async def test_a_read_cancelled_before_the_bytes_came_changes_nothing(sync_world):
    m = await _pair(sync_world)
    m.put(REL, V2)
    m.bulk_open.clear()
    read = asyncio.ensure_future(_read())
    await until(lambda: m.bulk)
    read.cancel()
    await asyncio.gather(read, return_exceptions=True)
    m.let_out()
    await settle()
    assert sync_world.holds(REL) == V1 and sync_world.base(REL) == sha(V1)
    assert list(sync_world.path("workspace").glob(".*partial")) == []
    assert await _path_lock_is_free()


async def test_a_read_cancelled_inside_the_commit_never_lands_its_bytes_after_it(sync_world, monkeypatch):
    """The job waits for a worker: it finds its caller gone and cleans up."""
    m = await _pair(sync_world)
    m.put(REL, V2)
    reached, go_on = _commit_waits(monkeypatch)
    read = asyncio.ensure_future(_read())
    await asyncio.wait_for(reached.wait(), 10)
    read.cancel()
    await settle()
    go_on.set()
    assert isinstance((await asyncio.gather(read, return_exceptions=True))[0], asyncio.CancelledError)
    assert sync_world.holds(REL) == V1 and sync_world.base(REL) == sha(V1)
    assert await _path_lock_is_free()


@pytest.mark.parametrize("where", ["in the commit", "in the steps after it"])
async def test_a_read_cancelled_once_its_bytes_landed_leaves_them_with_their_base(sync_world, monkeypatch, where):
    """Nothing of what follows is left out, and the path lock stands until then."""
    m = await _pair(sync_world, sid="s-bob", username="bob")
    m.put(REL, V2)
    reached, go_on, loop = asyncio.Event(), asyncio.Event(), asyncio.get_running_loop()
    owner, name = ((SatelliteFileVerbsMixin, "_commit_pull_sync") if where == "in the commit"
                   else (sync_state_store, "record_one"))
    real = getattr(owner, name)

    def paused(*a, **kw):
        landed = real(*a, **kw)
        loop.call_soon_threadsafe(reached.set)
        asyncio.run_coroutine_threadsafe(go_on.wait(), loop).result(10)
        return landed

    monkeypatch.setattr(owner, name, paused)
    read = asyncio.ensure_future(_read("s-bob"))
    await asyncio.wait_for(reached.wait(), 10)
    for _ in range(2):
        read.cancel()
        await settle(2)
    lock = await remote_file_cache._acquire_global_path_lock(AGENT, REL)
    assert not read.done() and lock.locked()
    go_on.set()
    assert isinstance((await asyncio.gather(read, return_exceptions=True))[0], asyncio.CancelledError)
    assert sync_world.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert sync_world.author(REL) == "bob" and sync_world.refreshed == [REL]
    assert await _path_lock_is_free()


async def test_a_restart_forgets_the_mark_and_the_record_and_the_next_read_serves_the_save(sync_world):
    m = await _pair(sync_world)
    assert await _read() == V1
    await _marked(sync_world, m, stale=True)
    forget_what_a_restart_forgets()
    machine_push_lane.machine_connected(MACHINE)
    assert await _read() == V2 and m.holds(REL) == V1


async def test_a_reads_pull_leaves_a_save_made_after_its_look(sync_world, monkeypatch):
    """The read judged the platform's copy the one both held, so the computer's
    may replace it. A save lands right after that look: the pull lands nothing
    over it, and the computer's copy is there or in the Recover bin."""
    from core.remote.sync import landing
    real = landing.last_held
    calls: list[str] = []

    async def last_held(machine_id, agent_slug, rel_path):
        got = await real(machine_id, agent_slug, rel_path)
        if rel_path == REL and not calls:
            sync_world.write(REL, V2)
        calls.append(rel_path)
        return got

    monkeypatch.setattr(landing, "last_held", last_held)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.put(REL, V3, age=0)
    path = await remote_file_flow.pull_through("s-1", REL)
    await sync_world.quiet()
    assert calls and path.read_bytes() == V2 == sync_world.holds(REL)
    assert m.holds(REL) == V3 or any(kept == V3 for _p, _r, kept in sync_world.binned())


async def test_a_read_of_a_left_path_compares_though_the_platform_holds_the_copy_both_held(
        sync_world, monkeypatch):
    """Nothing is pulled over a left path before it is compared, whatever the
    platform holds: the read serves the platform's copy, and the machine's edit
    is the merge's to judge."""
    monkeypatch.setattr(machine_push_lane, "_ensure_workers", lambda lane: None)
    m = await _pair(sync_world)
    m.put(REL, V3, age=0)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    assert await _read() == V1 and sync_world.holds(REL) == V1 and m.holds(REL) == V3

