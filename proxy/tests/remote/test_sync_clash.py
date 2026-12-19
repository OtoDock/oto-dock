"""A clash keeps the copy that loses, whoever wrote either copy and in whatever folder,
at the merge, at a first contact and at a read, and across a restart of the platform
(``winner.loser_to_keep`` at every door). Its reader is told: the writer named, else the
folder's owner, else the agent's managers."""

import asyncio
import os
import time

import pytest

from core.remote import remote_file_cache, remote_file_flow
from core.remote.remote_workspace_sync import RemoteWorkspaceSyncMixin
from core.remote.sync import keep, push
from storage.files import file_author_store, file_tombstones_store, recover_bin_store
from tests.remote.sync_rig import (
    AGENT,
    MACHINE,
    REL,
    forget_what_a_restart_forgets,
    sha,
)

pytestmark = pytest.mark.asyncio

V1, V2, V3, V4 = b"the first version", b"the second version", b"the third version", b"the fourth version"
PERSONAL = "users/alice/workspace/notes.md"


def _people(monkeypatch) -> None:
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")


def _heard(world) -> list[tuple[str, str]]:
    return [(n["scope"], n["target"]) for n in world.notices]


async def _two_changes(world, rel: str, *, machine_newer: bool, author: str | None = "alice"):
    """Both sides changed ``rel`` since the copy the two last held, by ``author`` here."""
    m = await world.machine()
    world.in_step(m, rel, V1)
    world.write(rel, V2, age=600 if machine_newer else 0)
    if author:
        file_author_store.record(AGENT, rel, author)
    else:
        file_author_store.clear(AGENT, rel)
    m.put(rel, V3, age=0 if machine_newer else 600)
    return m


# -- one person, two copies ---------------------------------------------------------------------


@pytest.mark.parametrize("rel", [REL, PERSONAL], ids=["shared", "a person's own"])
@pytest.mark.parametrize("machine_newer", [True, False], ids=["the computer's is newer", "OtoDock's is newer"])
async def test_one_persons_older_version_is_kept_and_she_is_told(sync_world, monkeypatch, rel, machine_newer):
    _people(monkeypatch)
    m = await _two_changes(sync_world, rel, machine_newer=machine_newer)
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    win, lose = (V3, V2) if machine_newer else (V2, V3)
    assert sync_world.holds(rel) == m.holds(rel) == win
    assert sync_world.binned(rel) == [(rel, "conflict", lose)]
    assert _heard(sync_world) == [("user", "sub-alice")]


@pytest.mark.parametrize("restart", [False, True], ids=["before a restart", "after a restart"])
async def test_one_persons_failed_save_replaced_by_her_own_change_is_told(sync_world, monkeypatch, restart):
    """Alice's save never reached her laptop (its push failed), and her own later
    change there wins at the merge: the save is kept and she is told, before a
    restart as after one."""
    _people(monkeypatch)
    m = await _two_changes(sync_world, REL, machine_newer=True)
    pst, st = sync_world.path(REL).stat(), m.path(REL).stat()
    remote_file_flow.note_platform_ahead(
        MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns, failed=True,
        machine={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    if restart:
        forget_what_a_restart_forgets()
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    assert sync_world.holds(REL) == V3 and sync_world.binned(REL) == [(REL, "conflict", V2)]
    assert _heard(sync_world) == [("user", "sub-alice")]


async def test_a_first_contact_keeps_the_version_that_loses(sync_world, monkeypatch):
    """No copy the two last held: the newer stands, the other is kept and told."""
    _people(monkeypatch)
    m = await sync_world.machine()
    sync_world.write(REL, V2, age=600)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=0)
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    assert sync_world.holds(REL) == V3 and sync_world.binned(REL) == [(REL, "conflict", V2)]
    assert _heard(sync_world) == [("user", "sub-alice")]


def _full(monkeypatch) -> None:
    """A bin with one older entry and no free room for one more copy."""
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: len(V1) + len(V2) - 1)
    assert recover_bin_store.capture(AGENT, "workspace/older.md", V1, "deleted") is not None


@pytest.mark.parametrize("scene", ["no author known", "two people", "an admin's computer"])
async def test_a_first_contact_at_a_full_bin_makes_room_for_a_copy_always_kept(sync_world, monkeypatch, scene):
    """A full bin, no common copy known: a loser the bin always kept still makes
    room for itself, and the older entry gives way."""
    _people(monkeypatch)
    _full(monkeypatch)
    m = await sync_world.machine()
    sync_world.write(REL, V2, age=600)
    if scene != "no author known":
        file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=0)
    if scene == "an admin's computer":
        await sync_world.merge(m, username=None, session_username="alice")
    else:
        await sync_world.merge(m, username="bob" if scene == "two people" else "alice")
    assert sync_world.holds(REL) == V3
    assert sync_world.binned() == [(REL, "conflict", V2)]


@pytest.mark.parametrize("rel", [REL, PERSONAL], ids=["one person's own two versions", "a person's folder"])
async def test_a_first_contacts_copy_no_keep_took_before_waits_at_a_full_bin(sync_world, monkeypatch, rel):
    """The copies no keep took before take free room alone, so a first contact's
    many copies push no older copy out: at a full bin this one is not kept, and
    neither version replaces the other."""
    _people(monkeypatch)
    _full(monkeypatch)
    m = await sync_world.machine()
    sync_world.write(rel, V2, age=600)
    if rel == REL:
        file_author_store.record(AGENT, rel, "alice")
    m.put(rel, V3, age=0)
    await sync_world.merge(m, username="alice")
    assert [entry for entry, _reason, _data in sync_world.binned()] == ["workspace/older.md"]
    assert sync_world.holds(rel) == V2 and m.holds(rel) == V3


async def test_a_live_write_over_a_copy_the_computer_never_held_makes_room_for_it(sync_world, monkeypatch):
    """A full bin: the computer's report lands over a save it never held, with no
    common copy known. The save makes room for itself, as it always did."""
    _people(monkeypatch)
    _full(monkeypatch)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    m.begin("s-1")
    sync_world.write(REL, V2, age=60)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) == V3
    assert sync_world.binned() == [(REL, "conflict", V2)]


@pytest.mark.parametrize("mark", ["refused", "failed"])
async def test_a_read_over_a_save_that_missed_the_computer_makes_room_for_it(sync_world, monkeypatch, mark):
    """A full bin: the read takes the computer's later copy over a save that never
    reached it, with no common copy known. The save makes room for itself."""
    _people(monkeypatch)
    _full(monkeypatch)
    m = await sync_world.machine()
    sync_world.hold("s-1", username="bob")
    await sync_world.merge(m, username="bob")
    m.put(REL, V1)
    st = m.path(REL).stat()
    sync_world.write(REL, V2)
    file_author_store.record(AGENT, REL, "alice")
    pst = sync_world.path(REL).stat()
    remote_file_flow.note_platform_ahead(
        MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns, stale=mark == "refused", failed=mark == "failed",
        machine={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    m.put(REL, V3)
    os.utime(m.path(REL), (st.st_mtime + 5, st.st_mtime + 5))
    path = await remote_file_flow.pull_through("s-1", REL)
    assert path.read_bytes() == V3
    assert sync_world.binned() == [(REL, "conflict", V2)]


def _pulls(world, monkeypatch) -> list[str]:
    """Every pull from the computer, by where it lands."""
    pulled: list[str] = []
    real = world.cm.pull_file_to_path

    async def counted(machine_id, ref, dest, **kw):
        pulled.append(str(dest))
        return await real(machine_id, ref, dest, **kw)

    monkeypatch.setattr(world.cm, "pull_file_to_path", counted)
    return pulled


async def test_a_copy_that_finds_no_room_is_never_pulled(sync_world, monkeypatch):
    """A copy that takes free room alone, at a full bin: the bin is asked before a
    byte of the computer's copy moves."""
    _people(monkeypatch)
    _full(monkeypatch)
    m = await sync_world.machine()
    sync_world.write(REL, V3, age=0)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V2, age=600)
    pulled = _pulls(sync_world, monkeypatch)
    await sync_world.merge(m, username="alice")
    assert not pulled and sync_world.holds(REL) == V3 and m.holds(REL) == V2
    assert [entry for entry, _reason, _data in sync_world.binned()] == ["workspace/older.md"]


@pytest.mark.parametrize("scene", ["a clash", "a delete"])
async def test_a_copy_larger_than_the_whole_bin_is_never_pulled(sync_world, monkeypatch, scene):
    """Whatever room the copy may take, one larger than the agent's whole bin is
    not pulled, at this merge or the next."""
    _people(monkeypatch)
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: len(V3) - 1)
    m = await sync_world.machine()
    if scene == "a clash":
        sync_world.write(REL, V2, age=0)
        m.put(REL, V3, age=600)
    else:
        _deleted_here(sync_world, m, V3)
    pulled = _pulls(sync_world, monkeypatch)
    await sync_world.merge(m, username="bob")
    await sync_world.merge(m, username="bob")
    assert not pulled and not sync_world.binned()


async def test_a_read_over_ones_own_save_still_on_its_way_waits_at_a_full_bin(sync_world, monkeypatch):
    """A full bin: the read would take the computer's later copy over alice's own
    save, still on its way there, with no common copy known. That copy takes free
    room alone, so it is not kept: the read serves the save, and the path waits."""
    from core.remote.sync import told
    _people(monkeypatch)
    _full(monkeypatch)
    m = await sync_world.machine()
    sync_world.hold("s-1", username="alice")
    await sync_world.merge(m, username="alice")
    m.put(REL, V1)
    st = m.path(REL).stat()
    sync_world.write(REL, V2)
    file_author_store.record(AGENT, REL, "alice")
    pst = sync_world.path(REL).stat()
    remote_file_flow.note_platform_ahead(
        MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns,
        machine={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    m.put(REL, V3)
    os.utime(m.path(REL), (st.st_mtime + 5, st.st_mtime + 5))
    path = await remote_file_flow.pull_through("s-1", REL)
    assert path.read_bytes() == V2 and m.holds(REL) == V3 and REL in told.waiting(MACHINE, AGENT)
    assert [entry for entry, _reason, _data in sync_world.binned()] == ["workspace/older.md"]
    path = await remote_file_flow.pull_through("s-1", REL)
    assert path.read_bytes() == V2


async def test_a_copy_with_a_common_copy_known_takes_room_as_before(sync_world, monkeypatch):
    """With a base row the copy makes room as it did: the older entry gives way."""
    _people(monkeypatch)
    _full(monkeypatch)
    m = await _two_changes(sync_world, REL, machine_newer=True)
    await sync_world.merge(m, username="alice")
    assert sync_world.binned() == [(REL, "conflict", V2)]


async def test_a_computers_copy_that_moved_since_its_list_is_not_pulled_to_be_kept(sync_world, monkeypatch):
    """An agent still writing the computer's copy: it is not pulled into the bin
    for a push that would be refused, and the path waits for the next merge."""
    _people(monkeypatch)
    m = await _two_changes(sync_world, REL, machine_newer=False)
    real, pulled = RemoteWorkspaceSyncMixin._sync_apply, []

    async def apply(self, run):
        m.put(REL, V4, age=30)
        return await real(self, run)

    real_keep = keep.keep_machine_copy

    async def counted(*a, **kw):
        pulled.append(a[3])
        return await real_keep(*a, **kw)

    monkeypatch.setattr(RemoteWorkspaceSyncMixin, "_sync_apply", apply)
    monkeypatch.setattr(keep, "keep_machine_copy", counted)
    await sync_world.merge(m, username="bob")
    assert not pulled and m.holds(REL) == V4 and sync_world.holds(REL) == V2
    assert not sync_world.binned() and remote_file_cache.left_entry(MACHINE, AGENT, REL) is not None


# -- nobody named --------------------------------------------------------------------------------


@pytest.mark.parametrize("shared", [True, False], ids=["a compute machine many share", "an admin's computer"])
async def test_a_copy_nobody_is_named_for_is_told_to_the_managers_once(sync_world, monkeypatch, shared):
    _people(monkeypatch)
    m = await _two_changes(sync_world, REL, machine_newer=False)
    await sync_world.merge(m, username="bob" if shared else None, shared=shared)
    await sync_world.told()
    assert sync_world.binned(REL) == [(REL, "conflict", V3)]
    assert _heard(sync_world) == [("agent", AGENT)] and sync_world.notices[0]["audience"] == "manager"
    await sync_world.merge(m, username="bob" if shared else None, shared=shared)
    await push.sweep(sync_world.cm)
    assert len(sync_world.notices) == 1


async def test_a_persons_folder_on_a_shared_computer_is_told_to_its_owner(sync_world, monkeypatch):
    _people(monkeypatch)
    m = await _two_changes(sync_world, PERSONAL, machine_newer=False)
    await sync_world.merge(m, username=None, session_username="alice")
    await sync_world.told()
    assert sync_world.binned(PERSONAL) == [(PERSONAL, "conflict", V3)]
    assert _heard(sync_world) == [("user", "sub-alice")]


# -- after a restart of the platform (row 2) ------------------------------------------------------


@pytest.mark.parametrize("offset", [0.0, None], ids=["clocks known", "no clock offset yet"])
@pytest.mark.parametrize("rel", [REL, PERSONAL], ids=["shared", "a person's own"])
async def test_after_a_restart_a_shared_computer_with_nobody_named_tells_the_right_people(
        sync_world, monkeypatch, rel, offset):
    """The merge after a restart keeps the copy that loses and tells the managers of
    a shared file, its owner of a person's."""
    _people(monkeypatch)
    m = await _two_changes(sync_world, rel, machine_newer=False)
    forget_what_a_restart_forgets()
    monkeypatch.setattr(sync_world.cm, "get_clock_offset", lambda machine_id: offset)
    await sync_world.merge(m, username=None, session_username="alice")
    await sync_world.told()
    assert sync_world.binned(rel) == [(rel, "conflict", V3)]
    assert _heard(sync_world) == ([("agent", AGENT)] if rel == REL else [("user", "sub-alice")])


@pytest.mark.parametrize("rel", [REL, PERSONAL], ids=["shared", "a person's own"])
async def test_a_turned_down_save_outlives_a_restart_when_the_computers_report_comes_first(
        sync_world, monkeypatch, rel):
    """The save never reached the computer, the platform restarts, and the
    computer's newer change is reported before any merge: the save is kept first
    and its person told. Fails when the live write's keep over a copy the computer
    never held is taken out."""
    _people(monkeypatch)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, rel, V1)
    m.begin("s-1")
    sync_world.write(rel, V2, age=60)
    file_author_store.record(AGENT, rel, "alice")
    forget_what_a_restart_forgets()
    m.put(rel, V3, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(rel) == V3 and sync_world.binned(rel) == [(rel, "conflict", V2)]
    assert _heard(sync_world) == [("user", "sub-alice")]


async def test_a_read_after_a_restart_serves_the_save(sync_world, monkeypatch):
    """Before the pair's first merge after a restart a read pulls nothing over a
    platform copy the computer never held. Fails when the read's compare first
    is taken out."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.write(REL, V2)
    m.put(REL, V3, age=0)
    forget_what_a_restart_forgets()
    path = await remote_file_flow.pull_through("s-1", REL)
    assert path.read_bytes() == V2 and m.holds(REL) == V3 and not sync_world.binned()


async def test_a_save_after_a_restart_is_compared_not_pushed_over_the_change(sync_world, monkeypatch):
    """A new save after a restart: its push expects the copy the two last held, so
    the computer's change refuses it, and the merge it is owed keeps whichever
    copy loses. Fails when the push expects nothing."""
    _people(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V3, age=600)
    forget_what_a_restart_forgets()
    await sync_world.save(REL, V4)
    await sync_world.quiet()
    assert m.holds(REL) in (V3, V4) and sync_world.holds(REL) == V4
    if m.holds(REL) == V4:
        assert sync_world.binned(REL) == [(REL, "conflict", V3)]
    else:
        assert remote_file_cache.left_entry(MACHINE, AGENT, REL) is not None


# -- the read ------------------------------------------------------------------------------------


@pytest.mark.parametrize("mark", ["refused", "failed", "on its way"])
async def test_a_read_that_takes_the_machines_later_copy_keeps_the_save_and_tells(sync_world, monkeypatch, mark):
    """The computer changed the file after a save that never reached it: the read
    takes the computer's copy, and the save is kept whatever the mark says. Its
    person is told."""
    _people(monkeypatch)
    m = await sync_world.machine()
    sync_world.hold("s-1", username="bob")
    sync_world.in_step(m, REL, V1, author="alice")
    await sync_world.merge(m, username="bob")
    st = m.path(REL).stat()
    sync_world.write(REL, V2)
    file_author_store.record(AGENT, REL, "alice")
    pst = sync_world.path(REL).stat()
    remote_file_flow.note_platform_ahead(
        MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns, stale=mark == "refused", failed=mark == "failed",
        machine={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    m.put(REL, V3)
    os.utime(m.path(REL), (st.st_mtime + 5, st.st_mtime + 5))
    path = await remote_file_flow.pull_through("s-1", REL)
    await sync_world.told()
    assert path.read_bytes() == V3 and sync_world.binned(REL) == [(REL, "conflict", V2)]
    assert _heard(sync_world) == [("user", "sub-alice")]


async def test_a_read_never_pulls_over_a_copy_it_could_not_hash(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    await sync_world.merge(m, username="alice")
    sync_world.write(REL, V2)
    m.put(REL, V3)
    monkeypatch.setattr(remote_file_flow, "_platform_digest", lambda *a: "")
    path = await remote_file_flow.pull_through("s-1", REL)
    assert path.read_bytes() == V2 and m.holds(REL) == V3 and sync_world.base(REL) == sha(V1)
    assert remote_file_cache.left_entry(MACHINE, AGENT, REL).why == remote_file_cache.UNREAD


# -- a copy on a computer that a delete removes (row 5) ----------------------------------------


def _deleted_here(world, m, data, *, held=V1, based=True) -> None:
    """Both held ``held``, the platform deleted it, and the computer, which had not
    heard, holds ``data``."""
    if based:
        world.in_step(m, REL, held)
    m.put(REL, data)
    if world.path(REL).exists():
        world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")


def _removed_words(world) -> bool:
    body = world.notices[0]["body"]
    return (body.startswith("The version of “notes.md” on ")
            and body.endswith(" is kept in the Recover bin, because the file was deleted or moved."))


@pytest.mark.parametrize("shared", [False, True], ids=["her own computer", "an admin's computer"])
async def test_a_change_a_delete_removes_is_kept_and_told(sync_world, monkeypatch, shared):
    _people(monkeypatch)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V3)
    await sync_world.merge(m, username=None if shared else "alice", session_username="alice")
    await sync_world.told()
    assert m.holds(REL) is None and sync_world.binned(REL) == [(REL, "deleted", V3)]
    assert _heard(sync_world) == ([("agent", AGENT)] if shared else [("user", "sub-alice")])
    assert _removed_words(sync_world)


async def test_a_delete_of_the_platforms_own_copy_tells_nobody(sync_world, monkeypatch):
    _people(monkeypatch)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V1)
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    assert m.holds(REL) is None and not sync_world.notices


async def test_an_old_copy_a_delete_removes_is_told_in_true_words(sync_world, monkeypatch):
    """No copy the two last held: an old copy nobody changed there. The words say it
    is kept because the file was deleted, which is true of it."""
    _people(monkeypatch)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V3, based=False)
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    assert m.holds(REL) is None and sync_world.binned(REL) == [(REL, "deleted", V3)]
    assert _heard(sync_world) == [("user", "sub-alice")] and _removed_words(sync_world)


async def test_a_delete_in_the_dashboard_after_a_restart_tells_the_change_it_removed(sync_world, monkeypatch):
    _people(monkeypatch)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V3)
    forget_what_a_restart_forgets()
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    assert sync_world.binned(REL) == [(REL, "deleted", V3)] and _heard(sync_world) == [("user", "sub-alice")]


async def test_a_delete_whose_answer_was_lost_is_told(sync_world, monkeypatch):
    """The link went with the delete's frame out: the computer may have removed the
    copy. It stands in the bin, and its reader is told."""
    from unittest.mock import AsyncMock
    _people(monkeypatch)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V3)
    monkeypatch.setattr(push, "send_delete", AsyncMock(return_value=push.Outcome.CUT))
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    assert sync_world.binned(REL) == [(REL, "deleted", V3)] and _heard(sync_world) == [("user", "sub-alice")]


# -- the bin's mark of a base row --------------------------------------------------------------


@pytest.mark.parametrize("based", [True, False], ids=["a common copy known", "no common copy known"])
@pytest.mark.parametrize("door", ["the merge's push", "the merge's pull", "the live write", "the read",
                                  "a delete of a change made there"])
async def test_a_kept_copys_row_says_whether_a_base_row_was_known(sync_world, monkeypatch, door, based):
    """Every door that keeps a version that lost marks its row with whether a copy
    the two sides last held was known: the full bin protects only such a copy."""
    _people(monkeypatch)
    m = await sync_world.machine()
    if door == "a delete of a change made there":
        _deleted_here(sync_world, m, V3, based=based)
        await sync_world.merge(m, username="alice")
        assert sync_world.marks(REL) == [(REL, "deleted", based)]
        return
    if based:
        sync_world.in_step(m, REL, V1)
    if door == "the live write":
        sync_world.hold("s-1")
        m.begin("s-1")
        sync_world.write(REL, V2, age=60)
        m.put(REL, V3, age=0)
        await m.scan("s-1")
        await sync_world.quiet()
    elif door == "the read":
        sync_world.hold("s-1", username="bob")
        await sync_world.merge(m, username="bob")
        m.put(REL, V1)
        st = m.path(REL).stat()
        sync_world.write(REL, V2)
        pst = sync_world.path(REL).stat()
        remote_file_flow.note_platform_ahead(
            MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns, failed=True,
            machine={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
        m.put(REL, V3)
        os.utime(m.path(REL), (st.st_mtime + 5, st.st_mtime + 5))
        assert (await remote_file_flow.pull_through("s-1", REL)).read_bytes() == V3
    else:
        machine_newer = door == "the merge's pull"
        sync_world.write(REL, V2, age=600 if machine_newer else 0)
        m.put(REL, V3, age=0 if machine_newer else 600)
        await sync_world.merge(m, username="alice")
    assert sync_world.marks(REL) == [(REL, "conflict", based)]


async def test_a_deletes_keep_of_the_platforms_own_copy_writes_no_mark(sync_world, monkeypatch):
    """A person deletes a file in the dashboard while a computer that holds that very
    copy is away past its lane's keep. At its reconnect the delete's keep finds the
    copy in the bin already, on the person's own delete row: the row stays no
    version that lost, so it is never protected."""
    from core.remote import machine_push_lane
    _people(monkeypatch)
    m = await sync_world.machine(connect=False)
    sync_world.in_step(m, REL, V1)
    await sync_world.delete(REL)
    machine_push_lane.reset()
    await m.connect()
    before = sync_world.marks(REL)
    assert before == [(REL, "deleted", None)]
    await sync_world.merge(m, username="alice")
    await sync_world.told()
    assert m.holds(REL) is None and sync_world.marks(REL) == before and not sync_world.notices


async def test_a_resting_entry_takes_the_later_copys_base_mark(sync_world, monkeypatch):
    """A version that lost rests on an entry holding its very bytes: the entry takes
    the later copy's mark and its days, so the newest loser's bytes are kept their
    seven days and are never counted as an older copy of the path."""
    from storage.pg import get_conn
    _people(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    assert recover_bin_store.capture(AGENT, REL, V3, "conflict", based=False) is not None
    from datetime import UTC, datetime, timedelta
    then = datetime.now(UTC) - timedelta(days=6)
    with get_conn() as conn:
        conn.execute("UPDATE recover_bin SET binned_at=%s, expires_at=%s WHERE agent_slug=%s",
                     (then.isoformat(), (then + timedelta(days=7)).isoformat(), AGENT))
        old = conn.execute("SELECT binned_at, expires_at FROM recover_bin WHERE agent_slug=%s", (AGENT,)).fetchone()
    sync_world.write(REL, V2, age=0)
    m.put(REL, V3, age=600)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(REL) == V2 and sync_world.marks(REL) == [(REL, "conflict", True)]
    with get_conn() as conn:
        row = conn.execute("SELECT binned_at, expires_at FROM recover_bin WHERE agent_slug=%s",
                           (AGENT,)).fetchone()
    assert row["binned_at"] > old["binned_at"] and row["expires_at"] > old["expires_at"]


# -- a copy the bin cannot keep replaces nothing -------------------------------------------------


async def test_a_waiting_path_takes_its_reason_over_every_other(sync_world):
    """A wait takes the place of any reason a path was left for, and keeps it when
    the path is left again for another, but for a disk that goes away."""
    from core.remote.sync import told
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    told.wait(MACHINE, AGENT, REL, stat={"exists": True, "size": 3, "mtime_ns": 1}, people=("alice", ""),
              kept="no room", writes_back=True, size=3, free_only=False)
    entry = remote_file_cache.left_entry(MACHINE, AGENT, REL)
    assert (entry.why, entry.verdict) == (remote_file_cache.UNKEPT, remote_file_cache.THIRD)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNJUDGED)
    assert entry.why == remote_file_cache.UNKEPT
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNMOUNTED)
    assert entry.why == remote_file_cache.UNMOUNTED


async def test_a_waiting_path_takes_none_of_the_sweeps_probes(sync_world, monkeypatch):
    """The sweep spends no probe on a path that waits: its merge reads the machine's list."""
    from core.remote.sync import told
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.write(REL, V2)
    m.put(REL, V3)
    told.wait(MACHINE, AGENT, REL, stat=None, people=("alice", ""), kept="no room", writes_back=True, size=3, free_only=False)
    probed: list[str] = []

    async def probe(cm, machine_id, agent_slug, rel_path, **kw):
        probed.append(rel_path)
        return None

    monkeypatch.setattr(push, "_probe", probe)
    await push._left_round(sync_world.cm)
    assert probed == [] and m.holds(REL) == V3


async def test_an_open_file_that_waits_owes_no_merge_at_each_read(sync_world, monkeypatch):
    """A read of a waiting file at the copy it waits at serves the platform's copy,
    pulls nothing and owes the pair no merge."""
    from core.remote import machine_push_lane
    from core.remote.sync import told
    _people(monkeypatch)
    m = await sync_world.machine()
    sync_world.hold("s-1", username="alice")
    sync_world.in_step(m, REL, V1)
    sync_world.write(REL, V2)
    m.put(REL, V3)
    st = m.path(REL).stat()
    told.wait(MACHINE, AGENT, REL, stat={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns},
              people=("alice", ""), kept="no room", writes_back=True, size=3, free_only=False)
    owed: list = []
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda *a, **kw: owed.append(a))
    for _ in range(3):
        assert (await remote_file_flow.pull_through("s-1", REL)).read_bytes() == V2
    assert m.holds(REL) == V3 and owed == []


async def test_a_waits_entry_outlives_a_restart(sync_world, monkeypatch):
    """The told file keeps a wait: a start reads it again, with its people."""
    from core.remote.sync import told
    told.wait(MACHINE, AGENT, REL, stat=None, people=("alice", "bob"), kept="no room", writes_back=True, size=3, free_only=False)
    assert await told._told_files[MACHINE].written(5.0)
    told._waits.clear()
    told.load_told()
    assert told.waiting(MACHINE, AGENT)[REL]["people"] == ["alice", "bob"]


# -- when a wait ends, and who chooses ----------------------------------------------------------


async def _waiting(world, monkeypatch, rel: str = REL, *, username: str | None = "alice", **merge):
    """Both versions of ``rel`` changed, and the bin can keep neither: the path waits."""
    import config
    from core.remote.sync import told
    m = await world.machine()
    world.in_step(m, rel, V1)
    world.write(rel, V2, age=0)
    m.put(rel, V3, age=600)
    with monkeypatch.context() as patch:
        patch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
        await world.merge(m, username=username, **merge)
    assert rel in told.waiting(MACHINE, AGENT) and world.holds(rel) == V2 and m.holds(rel) == V3
    return m


def _deleted_in_otodock(world, rel: str = REL) -> None:
    world.path(rel).unlink()
    file_tombstones_store.record(AGENT, rel, time.time(), origin="dashboard")


@pytest.mark.parametrize("away", ["a restart", "a night away"])
async def test_a_wait_ends_when_a_merge_leaves_the_copies_the_same_or_gone(sync_world, monkeypatch, away):
    """No left path is needed for a wait's end: after a restart or a computer away
    past its lane's keep, the merge that finds both copies the same ends it. Then a
    delete in OtoDock is a delete again."""
    from core.remote.sync import told
    _people(monkeypatch)
    m = await _waiting(sync_world, monkeypatch)
    if away == "a restart":
        assert await told._told_files[MACHINE].written(5.0)
        forget_what_a_restart_forgets()
    else:
        remote_file_cache.forget_left(MACHINE)
    assert REL in told.waiting(MACHINE, AGENT)
    m.put(REL, V2, age=600)
    await sync_world.merge(m, username="alice")
    assert REL not in told.waiting(MACHINE, AGENT)
    await sync_world.delete(REL)
    await sync_world.merge(m, username="alice")
    await sync_world.quiet()
    assert sync_world.holds(REL) is None and m.holds(REL) is None


async def test_a_wait_ends_when_both_copies_are_gone(sync_world, monkeypatch):
    from core.remote.sync import told
    _people(monkeypatch)
    m = await _waiting(sync_world, monkeypatch)
    assert await told._told_files[MACHINE].written(5.0)
    forget_what_a_restart_forgets()
    assert REL in told.waiting(MACHINE, AGENT)
    m.remove(REL)
    sync_world.path(REL).unlink()
    await sync_world.merge(m, username="alice")
    assert REL not in told.waiting(MACHINE, AGENT)


async def test_a_wait_ends_where_a_landing_ends_its_left_path(sync_world, monkeypatch):
    """The computer deletes its version: OtoDock's goes back there and lands, which
    ends the wait with no merge. A wait on that file made after is told again."""
    from core.remote.sync import told
    _people(monkeypatch)
    m = await _waiting(sync_world, monkeypatch)
    await push._left_round(sync_world.cm)
    assert told.waiting(MACHINE, AGENT)[REL]["told"] is True
    sync_world.hold("s-1")
    m.begin("s-1")
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.quiet()
    assert m.holds(REL) == V2 and REL not in told.waiting(MACHINE, AGENT)
    told.wait(MACHINE, AGENT, REL, stat=None, people=("alice", ""), kept="no room", writes_back=True, size=3,
              free_only=False)
    assert told.waiting(MACHINE, AGENT)[REL]["told"] is False


async def test_a_wait_ends_when_a_merge_with_no_action_finds_it_gone_from_both(sync_world, monkeypatch):
    """No copy the two last held and no delete record: when both copies are gone the
    merge has nothing to do, and the wait ends by the lists it read."""
    import config
    from core.remote.sync import told
    _people(monkeypatch)
    m = await sync_world.machine()
    sync_world.write(REL, V2, age=0)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=600)
    with monkeypatch.context() as patch:
        patch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
        await sync_world.merge(m, username="alice")
    assert REL in told.waiting(MACHINE, AGENT) and sync_world.base(REL) is None
    sync_world.path(REL).unlink()
    m.remove(REL)
    await sync_world.merge(m, username="alice")
    assert REL not in told.waiting(MACHINE, AGENT) and sync_world.tombstone(REL) is None


async def test_a_wait_under_a_folder_whose_disk_is_away_stands_until_it_is_back(sync_world, monkeypatch):
    """OtoDock's version is deleted to choose the computer's, and the computer's disk
    for that folder goes away before the merge: its list names nothing there, so the
    wait stands, and once the disk is back the chosen version comes to OtoDock."""
    import config
    from core.remote.sync import told
    from tests.remote.test_sync_unmounted import ARCHIVE, _away
    _people(monkeypatch)
    away = f"{ARCHIVE}/notes.md"
    m = await sync_world.machine()
    sync_world.in_step(m, away, V1)
    sync_world.write(away, V2, age=0)
    file_author_store.record(AGENT, away, "alice")
    m.put(away, V3, age=600)
    with monkeypatch.context() as patch:
        patch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
        await sync_world.merge(m, username="alice")
    assert away in told.waiting(MACHINE, AGENT)
    _deleted_in_otodock(sync_world, away)
    back = _away(m, monkeypatch)
    await sync_world.merge(m, username="alice")
    assert away in told.waiting(MACHINE, AGENT)
    back()
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(away) == m.holds(away) == V3 and away not in told.waiting(MACHINE, AGENT)


async def test_a_delete_in_otodock_of_a_waiting_path_takes_the_computers_version(sync_world, monkeypatch):
    from core.remote.sync import told
    _people(monkeypatch)
    m = await _waiting(sync_world, monkeypatch)
    _deleted_in_otodock(sync_world)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(REL) == m.holds(REL) == V3 and sync_world.tombstone(REL) is None
    assert REL not in told.waiting(MACHINE, AGENT)


async def test_a_waiting_pull_never_takes_the_platforms_own_copy(sync_world, monkeypatch):
    """The computer's copy turned back to the one the two last held: it is OtoDock's
    own, so a delete in OtoDock is a delete there."""
    _people(monkeypatch)
    m = await _waiting(sync_world, monkeypatch)
    m.put(REL, V1, age=600)
    _deleted_in_otodock(sync_world)
    await sync_world.merge(m, username="alice")
    await sync_world.quiet()
    assert sync_world.holds(REL) is None and m.holds(REL) is None


async def test_a_delete_on_the_computer_of_a_waiting_path_takes_otodocks(sync_world, monkeypatch):
    from core.remote.sync import told
    _people(monkeypatch)
    m = await _waiting(sync_world, monkeypatch)
    sync_world.hold("s-1")
    m.begin("s-1")
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.quiet()
    await sync_world.merge(m, username="alice")
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and REL not in told.waiting(MACHINE, AGENT)


async def test_a_merge_that_may_not_write_a_waiting_path_back_never_deletes_the_computers_copy(
        sync_world, monkeypatch):
    """OtoDock's version was deleted to choose the computer's. A viewer's chat start
    may not write the path back: it leaves the chosen version where it is, and the
    next merge that may pulls it."""
    _people(monkeypatch)
    m = await _waiting(sync_world, monkeypatch, username=None, session_username="")
    _deleted_in_otodock(sync_world)
    await sync_world.merge(m, username=None, role="viewer", session_username="vic")
    assert m.holds(REL) == V3 and sync_world.holds(REL) is None and not sync_world.binned()
    await sync_world.merge(m, username=None, session_username="")
    assert sync_world.holds(REL) == m.holds(REL) == V3


@pytest.mark.parametrize("scene, writes_back", [
    ("the shared workspace on a computer several people share", True),
    ("a person's folder on a computer several people share", False),
    ("a person's folder on her own computer", True),
    ("a compute machine on another host", True),
])
async def test_who_may_write_a_waiting_path_back_is_the_pairings(sync_world, monkeypatch, scene, writes_back):
    """The pairing decides, by the merges that run there with no person, never the
    merge that left the wait."""
    from core.remote.sync import told
    _people(monkeypatch)
    rel = REL if scene.startswith("the shared") else PERSONAL
    identity = {"a person's folder on her own computer": ("alice", "manager"),
                "a compute machine on another host": None}.get(scene, (None, "manager"))
    sync_world.layer.resolve_machine_sync_identity.return_value = identity
    m = await _waiting(sync_world, monkeypatch, rel, username="alice", session_username="alice")
    assert told.waiting(MACHINE, AGENT)[rel]["writes_back"] is writes_back
    await push._left_round(sync_world.cm)
    last = ("If they still differ, delete the version you do not want." if writes_back
            else "OtoDock will sync it once it can keep a copy.")
    bodies = [n["body"] for n in sync_world.notices if n["title"] == "Two versions of a file"]
    assert bodies and all(body.endswith(last) for body in bodies)
    _deleted_in_otodock(sync_world, rel)
    await sync_world.merge(m, username="alice", session_username="alice")
    await sync_world.quiet()
    assert sync_world.holds(rel) == (V3 if writes_back else None)


@pytest.mark.parametrize("scene, waits", [
    ("a computer several people share", False),
    ("a compute machine on another host", False),
    ("a manager's own computer", True),
])
async def test_a_config_file_never_waits_where_the_pairing_pushes_it(sync_world, monkeypatch, scene, waits):
    """A merge with no manager puts OtoDock's config over the computer's within a
    minute, so a config file waits only on a manager's own computer: elsewhere the
    sync does as it always did when the bin cannot keep the copy."""
    from core.remote.sync import told
    _people(monkeypatch)
    rel = "config/agent.md"
    sync_world.layer.resolve_machine_sync_identity.return_value = {
        "a computer several people share": (None, "manager"),
        "a compute machine on another host": None}.get(scene, ("alice", "manager"))
    import config
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1)
    sync_world.write(rel, V2, age=0)
    m.put(rel, V3, age=600)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    await sync_world.merge(m, username="alice", session_username="alice")
    assert (rel in told.waiting(MACHINE, AGENT)) is waits
    assert m.holds(rel) == (V3 if waits else V2)


# -- who is told of a wait, and when it is tried again ----------------------------------------


def _two_writers(world, monkeypatch, *, failed: bool = False):
    """alice saved in OtoDock, bob's computer changed it too, and the bin can keep
    neither (or, ``failed``, the capture fails)."""
    import config
    if failed:
        monkeypatch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)
    else:
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)


async def _a_wait_of_two(world, monkeypatch, **kw):
    _people(monkeypatch)
    _two_writers(world, monkeypatch, **kw)
    m = await world.machine()
    world.in_step(m, REL, V1)
    world.write(REL, V2, age=0)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=600)
    await world.merge(m, username="bob")
    return m


def _two_versions(world) -> list[tuple[str, str, str]]:
    return [(n["target"], n["title"], n["body"]) for n in world.notices if n["title"].startswith("Two versions")]


async def test_a_waiting_path_is_told_once_across_a_restart_and_a_night_away(sync_world, monkeypatch):
    """Both writers are told once, by the wait, whatever forgets the left path."""
    from core.remote.sync import told
    m = await _a_wait_of_two(sync_world, monkeypatch)
    await push._left_round(sync_world.cm)
    words = ("“notes.md” is different in OtoDock and on a computer. OtoDock could not keep a copy, so it replaced "
             "neither. If they still differ, delete the version you do not want.")
    assert sorted(_two_versions(sync_world)) == [("sub-alice", "Two versions of a file", words),
                                                 ("sub-bob", "Two versions of a file", words)]
    assert await told._told_files[MACHINE].written(5.0)
    forget_what_a_restart_forgets()
    await sync_world.merge(m, username="bob")
    await push._left_round(sync_world.cm)
    remote_file_cache.forget_left(MACHINE)
    await push._left_round(sync_world.cm)
    assert len(_two_versions(sync_world)) == 2


async def test_a_waiting_path_is_told_by_one_teller_and_never_as_not_on_a_computer(sync_world, monkeypatch):
    from core.remote.sync import told
    m = await _a_wait_of_two(sync_world, monkeypatch)
    for entry in remote_file_cache._merge_left.get((MACHINE, AGENT), {}).values():
        entry.made -= 3600
    await push._left_round(sync_world.cm)
    assert await told._told_files[MACHINE].written(5.0)
    forget_what_a_restart_forgets()
    await sync_world.merge(m, username="bob")
    for entry in remote_file_cache._merge_left.get((MACHINE, AGENT), {}).values():
        entry.made -= 3600
    await push._left_round(sync_world.cm)
    assert [n["title"] for n in sync_world.notices] == ["Two versions of a file"] * 2


async def test_a_copy_that_did_not_come_is_tried_once_an_hour_and_told_at_its_second_failure(
        sync_world, monkeypatch):
    from core.remote import machine_push_lane
    from core.remote.sync import told
    m = await _a_wait_of_two(sync_world, monkeypatch, failed=True)
    owed: list = []
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda *a, **kw: owed.append(a))
    await push._left_round(sync_world.cm)
    assert not _two_versions(sync_world) and not owed
    told.waiting(MACHINE, AGENT)[REL]["tried_at"] -= push.WAIT_RETRY_S
    await push._left_round(sync_world.cm)
    assert owed == [(MACHINE, AGENT)]
    await sync_world.merge(m, username="bob")
    await push._left_round(sync_world.cm)
    assert len(_two_versions(sync_world)) == 2 and told.waiting(MACHINE, AGENT)[REL]["failed"] == 2


@pytest.mark.parametrize("kind", ["a person's computer", "a compute machine on another host"])
async def test_a_waiting_pair_is_merged_when_the_bin_can_keep_the_copy(sync_world, monkeypatch, kind):
    """Nothing changed in the folder: the sweep asks the bin, and a pair whose wait
    it can now keep is owed a merge, which keeps the copy and ends the wait. With no
    merge of its own (a compute machine), the next chat's start does."""
    import config
    from core.remote import machine_push_lane
    from core.remote.sync import told
    if kind != "a person's computer":
        sync_world.layer.resolve_machine_sync_identity.return_value = None
    m = await _a_wait_of_two(sync_world, monkeypatch)
    owed: list = []
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda *a, **kw: owed.append(a))
    await push._left_round(sync_world.cm)
    assert not owed
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 1024)
    await push._left_round(sync_world.cm)
    assert owed == [(MACHINE, AGENT)]
    await sync_world.merge(m, username="bob")
    assert sync_world.holds(REL) == m.holds(REL) and REL not in told.waiting(MACHINE, AGENT)
    assert [(rel, reason) for rel, reason, _data in sync_world.binned()] == [(REL, "conflict")]


async def _rounds_owed(world, m, monkeypatch, *, rounds: int = 3, **merge) -> int:
    """``rounds`` rounds of the sweep, each followed by the merge it owed: how many owed one."""
    from core.remote import machine_push_lane
    owed: list = []
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda *a, **kw: owed.append(a))
    count = 0
    for _ in range(rounds):
        owed.clear()
        await push._left_round(world.cm)
        if owed:
            count += 1
            await world.merge(m, **merge)
    return count


@pytest.mark.parametrize("state", ["free room alone beside copies that may go", "the disk at its floor",
                                   "a bin full of protected copies"])
async def test_a_wait_owes_no_merge_its_keep_would_refuse_again(sync_world, monkeypatch, state):
    """The sweep owes a waiting pair a merge only when the keep that refused would
    now answer yes: it asks with the wait's own room and asks the disk's floor."""
    from core.remote.sync import told
    from storage.files import disk_floor
    _people(monkeypatch)
    m = await sync_world.machine()
    if state.startswith("free room"):
        monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: len(V1) + len(V2) - 1)
        assert recover_bin_store.capture(AGENT, "workspace/older.md", V1, "deleted") is not None
        sync_world.write(REL, V2, age=600)
        file_author_store.record(AGENT, REL, "alice")
        m.put(REL, V3, age=0)
        merge = {"username": "alice"}
    else:
        if state.startswith("the disk"):
            monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: False)
        else:
            monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: 2 * len(V1) + 1)
            for rel in ("workspace/one.md", "workspace/two.md"):
                assert recover_bin_store.capture(AGENT, rel, V1, "conflict", based=True) is not None
        sync_world.in_step(m, REL, V1)
        sync_world.write(REL, V2, age=0)
        file_author_store.record(AGENT, REL, "alice")
        m.put(REL, V3, age=600)
        merge = {"username": "bob"}
    await sync_world.merge(m, **merge)
    assert REL in told.waiting(MACHINE, AGENT)
    assert await _rounds_owed(sync_world, m, monkeypatch, **merge) == 0
    assert sync_world.holds(REL) == V2 and m.holds(REL) == V3


async def test_many_waits_of_one_merge_are_one_write_of_the_told_file(sync_world, monkeypatch):
    """Each write encodes the whole told file on the loop: a merge's many waits are
    one write."""
    from core.remote.sync import told
    encoded: list[str] = []
    real = told._encode_told

    def counted(machine_id):
        encoded.append(machine_id)
        return real(machine_id)

    monkeypatch.setattr(told, "_encode_told", counted)
    told._told_files.pop(MACHINE, None)
    for n in range(300):
        told.wait(MACHINE, AGENT, f"workspace/tree/file-{n}.md", stat=None, people=("alice", "bob"),
                  kept="no room", writes_back=True, size=100, free_only=False)
    assert await told._told_files[MACHINE].written(5.0)
    assert encoded == [MACHINE]
    told._waits.clear()
    told.load_told()
    assert len(told.waiting(MACHINE, AGENT)) == 300


@pytest.mark.parametrize("away", ["", "a restart", "a night away"])
async def test_a_waiting_file_is_refused_and_listed_in_true_words(sync_world, monkeypatch, away):
    """A tool's write to a file that waits, and a save's row for it, say that both
    versions stay: by the wait's own entry, which a restart and a night away keep."""
    from core.remote import machine_push_lane
    from core.remote.sync import told
    await _a_wait_of_two(sync_world, monkeypatch)
    if away == "a restart":
        assert await told._told_files[MACHINE].written(5.0)
        forget_what_a_restart_forgets()
    elif away:
        remote_file_cache.forget_left(MACHINE)
    sync_world.hold("s-1", username="alice")
    clash: list = []
    assert (await remote_file_flow.pull_through("s-1", REL, clash=clash)).read_bytes() == V2
    assert remote_file_flow.clash_reason("/w/notes.md", clash[0][1]) == (
        "notes.md has two versions, here and on the computer. It can be written after one of them is deleted.")
    assert machine_push_lane._refused_text(MACHINE, AGENT, REL) == (
        "This file has two versions, here and on this computer. Nothing was sent.")
    assert machine_push_lane._refused_text(MACHINE, AGENT, "workspace/other.md") == machine_push_lane._STALE_TEXT


async def test_a_failed_save_of_a_waiting_file_is_never_told_as_on_its_way(sync_world, monkeypatch):
    """After a restart a save of a waiting file whose push failed is not told as
    going to the computer at its next sync: it waits, and its wait was told."""
    from core.remote.sync import told
    m = await _a_wait_of_two(sync_world, monkeypatch)
    await push._left_round(sync_world.cm)
    assert await told._told_files[MACHINE].written(5.0)
    forget_what_a_restart_forgets()
    sync_world.write(REL, V4)
    pst, st = sync_world.path(REL).stat(), m.path(REL).stat()
    remote_file_flow.note_platform_ahead(
        MACHINE, AGENT, REL, pst.st_size, pst.st_mtime_ns, failed=True, person="sub-alice",
        machine={"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    remote_file_cache._platform_ahead[(MACHINE, AGENT, REL)]["failed_at"] -= 2 * told.TELL_AFTER_S
    await push._left_round(sync_world.cm)
    assert [n["title"] for n in sync_world.notices] == ["Two versions of a file"] * 2


# -- a full bin of clash copies ----------------------------------------------------------------


def _full_of_clashes(monkeypatch) -> None:
    """A bin whose copies are each the newest of a clash with a base row known."""
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: 2 * len(V1) + 1)
    for rel in ("workspace/one.md", "workspace/two.md"):
        assert recover_bin_store.capture(AGENT, rel, V1, "conflict", based=True) is not None


async def test_a_copy_master_made_room_for_waits_when_only_protected_copies_fill_the_bin(sync_world, monkeypatch):
    """A clash with a base row known made room on master, pushing out an older
    clash's newest copy. Now neither is lost: the bin's copies stay, and the new
    clash waits."""
    from core.remote.sync import told
    _people(monkeypatch)
    _full_of_clashes(monkeypatch)
    m = await _two_changes(sync_world, REL, machine_newer=True)
    pulled = _pulls(sync_world, monkeypatch)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(REL) == V2 and m.holds(REL) == V3 and REL in told.waiting(MACHINE, AGENT)
    assert [rel for rel, _reason, _data in sync_world.binned()] == ["workspace/one.md", "workspace/two.md"]
    assert not pulled


async def test_a_computers_copy_is_never_pulled_for_room_the_bin_cannot_make(sync_world, monkeypatch):
    from core.remote.sync import told
    _people(monkeypatch)
    _full_of_clashes(monkeypatch)
    m = await _two_changes(sync_world, REL, machine_newer=False)
    pulled = _pulls(sync_world, monkeypatch)
    await sync_world.merge(m, username="alice")
    assert not pulled and m.holds(REL) == V3 and REL in told.waiting(MACHINE, AGENT)


async def test_a_claim_ends_with_its_change_for_every_held_copy(sync_world, monkeypatch):
    """A copy that takes free room alone is held for its change too: once the change
    ends, its claim ends, and it may give way like any copy of its kind."""
    _people(monkeypatch)
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: len(V2) + len(V3) - 1)
    m = await sync_world.machine()
    sync_world.write(REL, V2, age=600)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=0)
    await sync_world.merge(m, username="alice")
    assert sync_world.marks(REL) == [(REL, "conflict", False)]
    assert not recover_bin_store._promised
    assert recover_bin_store.capture(AGENT, "workspace/new.md", V3, "deleted") is not None
    assert [rel for rel, _reason, _data in sync_world.binned()] == ["workspace/new.md"]


# -- row 6: a config edit a merge with no manager pushes over -----------------------------------


async def test_a_config_edit_a_merge_pushes_over_is_kept_and_the_managers_told(sync_world, monkeypatch):
    """A merge with no manager on a computer several people share puts OtoDock's
    config over the computer's. An edit made there is kept first, and the agent's
    managers are told."""
    _people(monkeypatch)
    rel = "config/agent.md"
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1)
    m.put(rel, V3)
    await sync_world.merge(m, username=None, session_username="")
    await sync_world.told()
    assert m.holds(rel) == V1 and sync_world.binned(rel) == [(rel, "conflict", V3)]
    assert _heard(sync_world) == [("agent", AGENT)]


async def test_a_members_chat_start_on_a_compute_machine_pushes_no_config_over_an_edit(sync_world, monkeypatch):
    """A member's merge lists no config file of OtoDock's: an edit there is not
    pushed over, so there is nothing to keep."""
    _people(monkeypatch)
    rel = "config/agent.md"
    sync_world.layer.resolve_machine_sync_identity.return_value = None
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1)
    m.put(rel, V3)
    await sync_world.merge(m, username="bob", role="member", session_username="bob", shared=True)
    assert m.holds(rel) == V3 and sync_world.holds(rel) == V1 and not sync_world.binned()


async def test_a_config_edit_at_a_full_bin_is_replaced_as_before(sync_world, monkeypatch):
    """A config file never waits where the pairing pushes it: with no room for the
    edit, OtoDock's copy goes there, and nothing waits."""
    import config
    from core.remote.sync import told
    _people(monkeypatch)
    rel = "config/agent.md"
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1)
    m.put(rel, V3)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    await sync_world.merge(m, username=None, session_username="")
    assert m.holds(rel) == V1 and not sync_world.binned() and not told.waiting(MACHINE, AGENT)


async def test_a_config_copy_with_no_base_row_takes_free_room_alone(sync_world, monkeypatch):
    """A computer paired again holds config files no keep took before: at a full bin
    they push no older copy out. The edit is not kept, and OtoDock's copy goes there
    as before."""
    from core.remote.sync import told
    _people(monkeypatch)
    rel = "config/context/notes.md"
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: len(V1) + len(V3) - 1)
    assert recover_bin_store.capture(AGENT, "workspace/older.md", V1, "deleted") is not None
    m = await sync_world.machine()
    sync_world.write(rel, V2)
    m.put(rel, V3)
    await sync_world.merge(m, username=None, session_username="")
    assert [entry for entry, _reason, _data in sync_world.binned()] == ["workspace/older.md"]
    assert m.holds(rel) == V2 and not told.waiting(MACHINE, AGENT)


async def test_past_the_bound_a_new_wait_is_not_entered_and_none_is_told_again(sync_world, monkeypatch):
    """Past the bound of a computer's waits a new wait has no entry: it still waits
    at every door, and the waits already entered keep their told mark."""
    from core.remote.sync import told
    monkeypatch.setattr(told, "TOLD_WAITS_MAX", 2)
    for n in range(2):
        told.wait(MACHINE, AGENT, f"workspace/w{n}.md", stat=None, people=("alice", ""), kept="no room",
                  writes_back=True, size=3, free_only=False)
        told.waiting(MACHINE, AGENT)[f"workspace/w{n}.md"]["told"] = True
    told.wait(MACHINE, AGENT, "workspace/w2.md", stat=None, people=("alice", ""), kept="no room",
              writes_back=True, size=3, free_only=False)
    entries = told.waiting(MACHINE, AGENT)
    assert sorted(entries) == ["workspace/w0.md", "workspace/w1.md"] and all(e["told"] for e in entries.values())
    left = remote_file_cache.left_entry(MACHINE, AGENT, "workspace/w2.md")
    assert left is not None and left.why == remote_file_cache.UNKEPT


async def _sweep(world, monkeypatch, rounds: int = 3) -> list[bool]:
    """``rounds`` rounds of the sweep, each followed by the merge it owed, run as the
    push lane runs one (``settles_left``): which rounds owed one."""
    from core.remote import machine_push_lane
    owed: list = []
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda *a, **kw: owed.append(a))
    seen = []
    for _ in range(rounds):
        owed.clear()
        await push._left_round(world.cm)
        seen.append(bool(owed))
        if owed:
            await world.layer.sync_agent_in_background(MACHINE, AGENT, settles_left=True)
    await world.told()
    return seen


@pytest.mark.parametrize("state", ["a folder whose disk is away", "a person's folder after a restart"])
async def test_a_copy_that_did_not_come_is_owed_one_merge_an_hour_not_one_a_round(sync_world, monkeypatch, state):
    """The hour of a copy that did not come is counted from its last try, or from the
    last merge the sweep owed for it: a merge that cannot try the keep again (the
    folder's disk is away) leaves the last try, and the pair is owed one merge an
    hour, not one at every round. In a person's folder that merge compares the file
    as her, after a restart too, and the newer version comes."""
    from core.remote.sync import told
    from tests.remote.test_sync_unmounted import ARCHIVE, _away
    _people(monkeypatch)
    real_capture = recover_bin_store.capture
    rel = f"{ARCHIVE}/notes.md" if state.startswith("a folder") else PERSONAL
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1)
    sync_world.write(rel, V2, age=0)
    file_author_store.record(AGENT, rel, "alice")
    m.put(rel, V3, age=600)
    monkeypatch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)
    await sync_world.merge(m, username=None, session_username="")
    assert told.waiting(MACHINE, AGENT)[rel]["kept"] == "failed"
    monkeypatch.setattr(recover_bin_store, "capture", real_capture)
    if state.startswith("a folder"):
        _away(m, monkeypatch)
    else:
        m.put(rel, V4, age=-300)
        assert await told._told_files[MACHINE].written(5.0)
        forget_what_a_restart_forgets()
    assert await _sweep(sync_world, monkeypatch) == [False, False, False]
    told.waiting(MACHINE, AGENT)[rel]["tried_at"] -= push.WAIT_RETRY_S + 1
    tried = told.waiting(MACHINE, AGENT)[rel]["tried_at"]
    assert await _sweep(sync_world, monkeypatch) == [True, False, False]
    if state.startswith("a person"):
        assert sync_world.holds(rel) == m.holds(rel) == V4 and rel not in told.waiting(MACHINE, AGENT)
        return
    assert told.waiting(MACHINE, AGENT)[rel]["tried_at"] == tried and sync_world.holds(rel) == V2
    mark, at = push._waits_owed[(MACHINE, AGENT, rel)]
    push._waits_owed[(MACHINE, AGENT, rel)] = (mark, at - push.WAIT_RETRY_S - 1)
    assert await _sweep(sync_world, monkeypatch) == [True, False, False]


@pytest.mark.parametrize("later", [True, False],
                         ids=["room for the large copy later", "room for it right after the small one's merge"])
async def test_a_wait_that_stood_through_its_merge_answers_for_no_larger_one(sync_world, monkeypatch, later):
    """Each room is asked with the smallest copy among the waits that have not had a
    merge the sweep owed for them. The small file's merge cannot act on it (its
    folder's disk is away): once the bin has room for the large copy, the large file
    is owed its own merge and syncs, also when the answer for it is yes at the round
    right after the small one's."""
    from core.remote.sync import told
    from tests.remote.test_sync_unmounted import ARCHIVE, _away
    _people(monkeypatch)
    small, big, held = f"{ARCHIVE}/notes.md", "workspace/big.md", b"p" * 1500
    cap = [2 * len(held) + 1]
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: cap[0])
    for other in ("workspace/one.md", "workspace/two.md"):
        assert recover_bin_store.capture(AGENT, other, held, "conflict", based=True) is not None
    m = await sync_world.machine()
    for rel, first, here, there in ((small, V1, V2, V3), (big, b"1" * 2000, b"2" * 2000, b"3" * 2000)):
        sync_world.in_step(m, rel, first)
        sync_world.write(rel, here, age=0)
        file_author_store.record(AGENT, rel, "alice")
        m.put(rel, there, age=600)
    await sync_world.merge(m, username=None, session_username="")
    assert {small, big} <= set(told.waiting(MACHINE, AGENT))
    _away(m, monkeypatch)
    assert await _sweep(sync_world, monkeypatch) == [False, False, False]
    cap[0] = 2 * len(held) + len(V3) + 5
    assert await _sweep(sync_world, monkeypatch, rounds=3 if later else 1) == [True, False, False][:3 if later else 1]
    assert {small, big} <= set(told.waiting(MACHINE, AGENT))
    cap[0] = 2 * len(held) + len(V3) + 2000 + 100
    assert await _sweep(sync_world, monkeypatch, rounds=2) == [True, False]
    assert big not in told.waiting(MACHINE, AGENT) and sync_world.holds(big) == m.holds(big) == b"2" * 2000
    assert small in told.waiting(MACHINE, AGENT) and sync_world.holds(small) == V2


async def test_a_wait_made_again_after_its_merge_is_asked_again(sync_world, monkeypatch):
    """A wait that stood through the merge the sweep owed for it is asked again once
    a door makes it again: here a person's merge, once the folder's disk is back and
    the bin is full again. Room then owes the pair a merge, which syncs the file."""
    from core.remote.sync import told
    from tests.remote.test_sync_unmounted import ARCHIVE, _away
    _people(monkeypatch)
    rel, held = f"{ARCHIVE}/notes.md", b"p" * 1500
    cap = [2 * len(held) + 1]
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: cap[0])
    for other in ("workspace/one.md", "workspace/two.md"):
        assert recover_bin_store.capture(AGENT, other, held, "conflict", based=True) is not None
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1)
    sync_world.write(rel, V2, age=0)
    file_author_store.record(AGENT, rel, "alice")
    m.put(rel, V3, age=600)
    await sync_world.merge(m, username=None, session_username="")
    back = _away(m, monkeypatch)
    cap[0] = 2 * len(held) + len(V3) + 5
    assert await _sweep(sync_world, monkeypatch) == [True, False, False]
    tried = told.waiting(MACHINE, AGENT)[rel]["tried_at"]
    back()
    cap[0] = 2 * len(held) + 1
    await sync_world.merge(m, username=None, session_username="alice")
    assert told.waiting(MACHINE, AGENT)[rel]["tried_at"] != tried
    cap[0] = 2 * len(held) + len(V3) + 5
    assert await _sweep(sync_world, monkeypatch) == [True, False, False]
    assert rel not in told.waiting(MACHINE, AGENT) and sync_world.holds(rel) == m.holds(rel) == V2


async def test_a_wait_whose_keep_refuses_where_the_bin_answers_yes_owes_one_merge_not_one_a_minute(
        sync_world, monkeypatch):
    """Where the bin's answer and the keep disagree, the merge the sweep owes makes
    the wait again: the pair is owed that one merge, when the answer turned to yes,
    not one every minute."""
    from core.remote.sync import told
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: 2 * len(V1) + 1)
    for other in ("workspace/one.md", "workspace/two.md"):
        assert recover_bin_store.capture(AGENT, other, V1, "conflict", based=True) is not None
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.write(REL, V2, age=0)
    m.put(REL, V3, age=600)
    await sync_world.merge(m, username="bob")
    tried = told.waiting(MACHINE, AGENT)[REL]["tried_at"]
    monkeypatch.setattr(push, "_keep_would_take", lambda *a: True)
    assert await _sweep(sync_world, monkeypatch) == [True, False, False]
    assert told.waiting(MACHINE, AGENT)[REL]["tried_at"] != tried
    assert sync_world.holds(REL) == V2 and m.holds(REL) == V3


@pytest.mark.parametrize("since", ["no restart", "a restart", "a night away"])
async def test_a_version_newer_on_a_shared_computer_syncs_at_the_first_merge_the_sweep_owes(
        sync_world, monkeypatch, since):
    """A person changed a file of her folder again on a computer several people
    share while it waited. Once the bin has room, the merge the sweep owes compares
    the waiting path as her, by the wait's own entry, before a restart as after it:
    the newer version comes, OtoDock's is kept first, the wait ends and she is told
    once. No other file is compared as a person: her other file and another
    person's file changed there stay as they were."""
    from core.remote.sync import told
    _people(monkeypatch)
    rel, mine, theirs = PERSONAL, "users/alice/workspace/other.md", "users/bob/workspace/notes.md"
    full = [True]
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: 2 * len(V1) + 1 if full[0] else 0)
    for other in ("workspace/one.md", "workspace/two.md"):
        assert recover_bin_store.capture(AGENT, other, V1, "conflict", based=True) is not None
    m = await sync_world.machine()
    for path in (rel, mine, theirs):
        sync_world.in_step(m, path, V1)
    sync_world.write(rel, V2, age=0)
    file_author_store.record(AGENT, rel, "alice")
    m.put(rel, V3, age=600)
    await sync_world.merge(m, username=None, session_username="")
    assert told.waiting(MACHINE, AGENT)[rel]["writes_back"] is False
    m.put(rel, V4, age=-300)
    for path in (mine, theirs):
        m.put(path, V4, age=-300)
    if since == "a restart":
        assert await told._told_files[MACHINE].written(5.0)
        forget_what_a_restart_forgets()
    elif since == "a night away":
        remote_file_cache.forget_left(MACHINE)
    full[0] = False
    assert await _sweep(sync_world, monkeypatch) == [True, False, False]
    assert sync_world.holds(rel) == m.holds(rel) == V4 and rel not in told.waiting(MACHINE, AGENT)
    assert sync_world.binned(rel) == [(rel, "conflict", V2)]
    assert [n["title"] for n in sync_world.notices] == ["Two versions of a file", "Recover a file"]
    for path in (mine, theirs):
        assert sync_world.holds(path) == V1 and m.holds(path) == V4


# -- the computer's clock at a reconnect ---------------------------------------------------------


async def _reconnect_walk(world, monkeypatch, m) -> None:
    from core.remote import remote_workspace_sync as rws
    monkeypatch.setattr(rws, "_reconnect_jitter_s", lambda: 0.0)
    monkeypatch.setattr(rws, "_reconnect_hold_s", lambda machine_id: 0.0)

    async def ident(machine_id, agent_slug):
        return ("alice", "manager")

    monkeypatch.setattr(world.layer, "resolve_machine_sync_identity", ident)
    await world.layer.sync_all_agents_on_reconnect(m.machine_id)
    await asyncio.gather(*list(world.layer._deferred_sync_tasks), return_exceptions=True)


async def _behind(world, skew: float):
    """The computer signed in again and sent no heartbeat yet. Its clock is
    ``skew`` seconds behind, and its copy is the newer one."""
    m = await world.machine(offset=None)
    world.in_step(m, REL, V1)
    world.write(REL, V2, age=600)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=skew)
    return m


async def test_the_reconnect_walk_orders_two_copies_by_the_computers_clock(sync_world, monkeypatch):
    """The reconnect walk waits for the link's first heartbeat, which measures
    the computer's clock: the computer's newer copy wins, though its clock says
    it is two hours old."""
    from core.remote.connection.machines import note_clock
    _people(monkeypatch)
    m = await _behind(sync_world, 7200.0)
    walk = asyncio.ensure_future(_reconnect_walk(sync_world, monkeypatch, m))
    await asyncio.sleep(0.2)
    assert not walk.done()
    note_clock(sync_world.cm.get_connection(m.machine_id), 7200.0)
    await walk
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V3
    assert sync_world.binned(REL) == [(REL, "conflict", V2)]


async def test_the_reconnect_walk_with_no_heartbeat_runs_at_its_bound(sync_world, monkeypatch):
    """No heartbeat comes: the walk runs once its wait is over, and orders the
    two copies as with no clock (the platform's copy wins, the other is kept)."""
    from core.remote import remote_workspace_sync as rws
    _people(monkeypatch)
    monkeypatch.setattr(rws, "CLOCK_WAIT_S", 0.3)
    m = await _behind(sync_world, 7200.0)
    started = time.monotonic()
    await _reconnect_walk(sync_world, monkeypatch, m)
    await sync_world.quiet()
    assert 0.25 <= time.monotonic() - started < 5.0
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert sync_world.binned(REL) == [(REL, "conflict", V3)]
