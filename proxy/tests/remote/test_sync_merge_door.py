"""What a merge does with the two copies of a path, as it stands: the real
merge over the program's own manifest, and where each copy is after it.

A test whose docstring starts with "Loses a copy" states an answer that loses or
replaces a copy somebody made. It changes with that answer.
"""

import asyncio
import os
import time
from datetime import datetime

import pytest

import config
from core import sync_rules
from core.remote import remote_file_cache, remote_workspace_apply, remote_workspace_sync
from core.remote.remote_workspace_sync import RemoteWorkspaceSyncMixin
from core.remote.sync import keep, told, winner
from core.remote.sync.merge import removed_notice
from storage import remote_store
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


def _at(path, when: float) -> None:
    os.utime(path, (when, when))


def _after_the_manifest(monkeypatch, act) -> None:
    """``act`` runs once, after the first merge's plan and before its first action."""
    real = RemoteWorkspaceSyncMixin._sync_apply
    acts = [act]

    async def apply(self, run):
        while acts:
            acts.pop()()
        return await real(self, run)

    monkeypatch.setattr(RemoteWorkspaceSyncMixin, "_sync_apply", apply)


# -- both there -------------------------------------------------------------------------------


async def test_equal_copies_heal_the_base_and_retire_the_tombstone(sync_world):
    m = await sync_world.machine()
    sync_world.write(REL, V1)
    m.put(REL, V1)
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    await sync_world.merge(m)
    assert sync_world.base(REL) == sha(V1) and sync_world.tombstone(REL) is None
    assert not m.pushes(REL) and not sync_world.binned()


@pytest.mark.parametrize("changed", ["machine", "platform"])
async def test_one_change_since_the_common_copy_travels_and_nothing_is_kept(sync_world, changed):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    if changed == "machine":
        m.put(REL, V2)
    else:
        sync_world.write(REL, V2)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert sync_world.base(REL) == sha(V2) and not sync_world.binned()


@pytest.mark.parametrize(("ahead_s", "offset", "stands"), [
    (60.0, 0.0, V2), (-60.0, 0.0, V3), (1.0, 0.0, V2), (-60.0, None, V2)],
    ids=["platform newer", "machine newer", "a tie", "no clocks yet"])
@pytest.mark.parametrize("author", ["bob", "alice", None])
async def test_two_changes_go_to_the_newer_and_the_loser_by_its_writer(
        sync_world, ahead_s, offset, stands, author):
    """On alice's own machine the loser is kept, whoever wrote it: a stranger's,
    her own, one of nobody known."""
    m = await sync_world.machine(offset=offset)
    sync_world.in_step(m, REL, V1)
    now = time.time() - 600
    _at(sync_world.write(REL, V2), now + ahead_s)
    m.put(REL, V3)
    _at(m.path(REL), now)
    if author:
        file_author_store.record(AGENT, REL, author)
    else:
        file_author_store.clear(AGENT, REL)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(REL) == m.holds(REL) == stands
    loser = V3 if stands == V2 else V2
    assert sync_world.binned() == [(REL, "conflict", loser)]


@pytest.mark.parametrize("large", [False, True], ids=["pulled", "pulled after the start"])
async def test_a_merge_on_a_machine_several_people_share_names_nobody(sync_world, monkeypatch, large):
    """Whose session starts there says nothing of who wrote what it finds."""
    monkeypatch.setattr(remote_workspace_apply, "_DEFER_PULL_MIN_BYTES", 1 if large else 1 << 30)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V2)
    await sync_world.merge(m, username="bob", shared=True)
    assert sync_world.holds(REL) == V2 and sync_world.author(REL) is None


@pytest.mark.parametrize("platform_newer", [False, True])
@pytest.mark.parametrize("author", ["alice", "bob"])
async def test_two_changes_there_keep_the_loser_whoever_wrote_it(sync_world, monkeypatch, author, platform_newer):
    _told(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.write(REL, V2, age=0 if platform_newer else 600)
    file_author_store.record(AGENT, REL, author)
    m.put(REL, V3, age=600 if platform_newer else 0)
    await sync_world.merge(m, username="bob", shared=True)
    assert sync_world.binned() == [(REL, "conflict", V3 if platform_newer else V2)]
    await sync_world.told()
    # The machine's copy names nobody, so its managers hear of it; OtoDock's is its author's.
    assert [n["target"] for n in sync_world.notices] == ([AGENT] if platform_newer else [f"sub-{author}"])


async def test_two_changes_of_a_persons_own_file_keep_the_loser(sync_world):
    rel = "users/alice/workspace/notes.md"
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1, author="bob")
    sync_world.write(rel, V2)
    m.put(rel, V3)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(rel) == m.holds(rel) == V2 and sync_world.binned() == [(rel, "conflict", V3)]


@pytest.mark.parametrize("rel", [REL, "users/alice/workspace/notes.md"], ids=["shared", "a person's own"])
async def test_a_change_there_that_refused_a_newer_save_is_kept_and_its_writer_told(sync_world, monkeypatch, rel):
    """One person on both sides: the machine refused the save because it was
    changing the file, so the two crossed and the change that loses is kept."""
    _told(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, rel, V1)
    st = sync_world.write(rel, V2).stat()
    m.put(rel, V3)
    remote_file_cache.note_platform_ahead(MACHINE, AGENT, rel, st.st_size, st.st_mtime_ns,
                                          machine=None, stale=True)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(rel) == m.holds(rel) == V2
    assert sync_world.binned() == [(rel, "conflict", V3)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]


async def test_a_first_contact_is_two_changes(sync_world):
    m = await sync_world.machine()
    sync_world.write(REL, V2)
    m.put(REL, V3)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert sync_world.binned() == [(REL, "conflict", V3)]


def _keeper_answers(monkeypatch) -> dict:
    """What the keeper answered for each machine copy a merge asked it to keep."""
    real, said = keep.keep_machine_copy, {}

    async def recorded(cm, machine_id, agent_slug, rel_path, *a, **kw):
        copy = await real(cm, machine_id, agent_slug, rel_path, *a, **kw)
        said[rel_path] = copy.kept
        return copy

    monkeypatch.setattr(keep, "keep_machine_copy", recorded)
    return said


def _below_the_floor(monkeypatch) -> None:
    from storage.files import disk_floor
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: False)


async def test_at_the_floor_a_loser_the_bin_holds_is_there_already(sync_world, monkeypatch):
    """Two changes, the platform's newer: the machine's copy loses. An earlier merge
    kept that copy, and the disk is at its floor. The copy the machine lists is in
    the bin already: nothing is pulled, and the platform's copy goes there."""
    _told(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.write(REL, V2, age=0)
    file_author_store.record(AGENT, REL, "alice")
    m.put(REL, V3, age=600)
    assert recover_bin_store.capture(AGENT, REL, V3, "conflict") is not None
    said = _keeper_answers(monkeypatch)
    _below_the_floor(monkeypatch)
    await sync_world.merge(m, username="bob", shared=True)
    assert said == {REL: keep.Kept.ALREADY}
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", V3)]


@pytest.mark.parametrize("why", ["past the bin's size", "the bin did not take it"])
@pytest.mark.parametrize("winner", ["OtoDock's", "the computer's"])
async def test_a_loser_the_bin_cannot_keep_is_not_replaced(sync_world, monkeypatch, why, winner):
    """Neither version replaces the other when the bin cannot keep the one that would
    go: each stays where it is, and the path waits."""
    from core.remote import remote_file_cache
    from core.remote.sync import told
    from storage.files import recover_bin_store
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1, author="bob")
    sync_world.write(REL, V2, age=0 if winner == "OtoDock's" else 600)
    m.put(REL, V3, age=600 if winner == "OtoDock's" else 0)
    if why == "past the bin's size":
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    else:
        monkeypatch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)
    await sync_world.merge(m, username="alice")
    assert m.holds(REL) == V3 and sync_world.holds(REL) == V2 and not sync_world.binned()
    assert REL in told.waiting(MACHINE, AGENT)
    assert remote_file_cache.left_entry(MACHINE, AGENT, REL).why == remote_file_cache.UNKEPT
    await sync_world.merge(m, username="alice")
    assert m.holds(REL) == V3 and sync_world.holds(REL) == V2


async def test_unkeepable_paths_are_replaced_as_before(sync_world, monkeypatch):
    """A path the bin takes nothing of is one the platform writes itself: its
    version that loses is replaced, and nothing waits."""
    from core.remote.sync import told
    from storage.files import recover_bin_store
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1, author="bob")
    sync_world.write(REL, V2)
    m.put(REL, V3)
    monkeypatch.setattr(recover_bin_store, "is_recoverable_path", lambda rel: rel != REL)
    await sync_world.merge(m, username="alice")
    assert m.holds(REL) == V2 and not told.waiting(MACHINE, AGENT)


async def test_the_library_revert_is_replaced_as_before(sync_world, monkeypatch):
    """A read-only library's copy edited on the computer goes back to the library's,
    kept when the bin can: no clash, and it never waits."""
    from core.remote.sync import told
    _reads_a_library(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, GUIDE, V1)
    m.put(GUIDE, V2)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    await sync_world.merge(m)
    assert m.holds(GUIDE) == V1 and not sync_world.binned() and not told.waiting(MACHINE, AGENT)


async def test_an_edit_made_after_the_manifest_is_not_replaced_and_its_capture_goes(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1, author="bob")
    sync_world.write(REL, V2)
    m.put(REL, V3)
    _after_the_manifest(monkeypatch, lambda: m.put(REL, b"the edit after the manifest", age=30))
    await sync_world.merge(m, username="alice")
    assert m.holds(REL) == b"the edit after the manifest" and sync_world.holds(REL) == V2
    assert not sync_world.binned() and not sync_world.notices


# -- one gone -----------------------------------------------------------------------------------


async def test_a_file_gone_from_the_machine_goes_from_the_platform_with_a_copy(sync_world):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    await sync_world.merge(m)
    assert sync_world.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]
    assert sync_world.tombstone(REL)["origin"] == "satellite-idle-delete"
    assert sync_world.base(REL) is None and sync_world.author(REL) is None


async def test_a_save_before_the_manifest_goes_back_to_the_machine_that_deleted_the_file(sync_world):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    sync_world.write(REL, V2)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


@pytest.mark.parametrize("when", ["after the manifest", "after the capture"])
async def test_a_save_after_the_manifest_is_left_to_the_next_merge(sync_world, monkeypatch, when):
    """The plan judged other bytes: the save stands, nothing is in the bin, and the
    next merge gives it to the machine."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    if when == "after the manifest":
        _after_the_manifest(monkeypatch, lambda: sync_world.write(REL, V2))
    else:
        real, saves = keep.keep_platform_copy, [V2]

        async def then_saved(*a, **kw):
            out = await real(*a, **kw)
            if saves:
                sync_world.write(REL, saves.pop())
            return out

        monkeypatch.setattr(keep, "keep_platform_copy", then_saved)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V2 and not sync_world.binned()
    assert sync_world.tombstone(REL) is None and sync_world.base(REL) == sha(V1)
    assert REL in remote_file_cache._merge_left[(MACHINE, AGENT)]
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


@pytest.mark.parametrize("why", ["past the bin's size", "the bin did not take it", "no room"])
async def test_a_file_the_bin_cannot_keep_goes_back_to_the_machine_that_lost_it(
        sync_world, monkeypatch, caplog, why):
    """Nobody asked for the delete, and nothing else holds the file. Other
    machines hear nothing of it."""
    older = ("workspace/older.md", "deleted", b"o" * 30)
    if why == "no room":
        monkeypatch.setattr("storage.files.recover_bin_store.agent_cap", lambda: 40)
        monkeypatch.setattr(keep, "SMALL_BYTES", 4)
        assert recover_bin_store.capture(AGENT, older[0], older[2], older[1]) is not None
    else:
        _cannot_keep(monkeypatch, why)
    m, m2 = await sync_world.machine(), await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V1 and sync_world.base(REL) == sha(V1)
    assert sync_world.tombstone(REL) is None and sync_world.author(REL) == "alice"
    assert sync_world.binned() == ([older] if why == "no room" else [])
    assert REL in caplog.text and "left out" in caplog.text
    assert not m2.pushes(REL) and REL not in sync_world.refreshed
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V1


async def test_a_file_the_bin_cannot_keep_whose_push_back_failed_goes_at_the_next_merge(sync_world, monkeypatch):
    """The base went with the machine's copy, so the next merge reads no delete."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    with monkeypatch.context() as patch:
        patch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)

        async def lost(*a, **kw):
            return False
        patch.setattr(sync_world.cm, "push_file", lost)
        await sync_world.merge(m)
    assert sync_world.holds(REL) == V1 and m.holds(REL) is None and sync_world.base(REL) is None
    forget_what_a_restart_forgets()
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V1 and not sync_world.binned()


async def test_an_idle_delete_makes_room_for_a_small_copy_only(sync_world, monkeypatch):
    monkeypatch.setattr("storage.files.recover_bin_store.agent_cap", lambda: 40)
    assert recover_bin_store.capture(AGENT, "workspace/older.md", b"o" * 30, "deleted") is not None
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    await sync_world.merge(m)
    assert sync_world.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]


@pytest.mark.parametrize("entry", ["its bytes are gone", "its bytes are cut short", "it ends within the hour"])
@pytest.mark.parametrize("door", ["an absence", "a delete"])
async def test_an_entry_of_the_bin_that_is_not_there_for_long_answers_for_no_copy(
        sync_world, monkeypatch, door, entry):
    """A row can outlive its bytes (a restore of the database alone). The only copy is
    kept anew before it goes."""
    data = V1 if door == "an absence" else V2
    kept = recover_bin_store.capture(
        AGENT, REL, data, "deleted", ttl_days=1 / 25 if "hour" in entry else 7)
    blob = config.RECOVER_BIN_DIR / AGENT / kept["entry_id"]
    if "gone" in entry:
        blob.unlink()
    elif "short" in entry:
        blob.write_bytes(data[:4])
    m = await sync_world.machine()
    sync_world.in_step(m, "workspace/other.md", V1)
    if door == "an absence":
        sync_world.in_step(m, REL, V1)
        m.remove(REL)
    else:
        _deleted_here(sync_world, m, V2, held=V1)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) is None and m.holds(REL) is None
    assert (REL, "deleted", data) in sync_world.binned()
    assert len(sync_world.binned(REL)) == 2


async def test_an_empty_file_gone_from_the_machine_comes_back(sync_world):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, b"")
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == b""


async def test_a_machine_with_no_file_left_gets_them_all_again(sync_world):
    m = await sync_world.machine()
    for n in range(3):
        sync_world.in_step(m, f"workspace/f{n}.md", V1)
        m.remove(f"workspace/f{n}.md")
    await sync_world.merge(m)
    assert len(sync_world.tree()) == len(m.tree()) == 3


@pytest.mark.parametrize("files", [6, winner.LOST_FOLDER_FILES + 10])
async def test_a_folder_that_lost_its_files_at_once_is_read_as_its_files_deleted(sync_world, monkeypatch, files):
    """An unmounted disk's folder is there and empty. What remains of the tree
    makes it look alive, and every file goes from the platform, each in the bin.
    The agent's managers are told once, by a row that opens the Recover bin."""
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda machine_id: {"name": "studio-pc"})
    m = await sync_world.machine()
    sync_world.in_step(m, "workspace/other.md", V1)
    for n in range(files):
        sync_world.in_step(m, f"workspace/media/f{n}.jpg", V1 + bytes([n]))
        m.remove(f"workspace/media/f{n}.jpg")
    assert m.path("workspace/media").is_dir()
    await sync_world.merge(m)
    assert set(sync_world.tree()) == {"workspace/other.md"}
    assert len(sync_world.binned()) == files
    assert [(n["title"], n["body"], n["scope"], n["target"], n["audience"], n["source"])
            for n in sync_world.notices] == ([] if files < winner.LOST_FOLDER_FILES else [
                ("Files removed", f"{files} files were removed from the workspace folder because they were gone "
                 "from studio-pc. They are in the Recover bin for up to seven days.",
                 "agent", AGENT, "manager", "file_conflict")])


@pytest.mark.parametrize("left", [0, 1])
async def test_a_folder_emptied_on_a_computer_is_told_to_whom_it_belongs(sync_world, monkeypatch, left):
    """Five files and none left. A personal folder is told to its owner."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await sync_world.machine()
    for n in range(winner.EMPTIED_FOLDER_FILES + left):
        sync_world.in_step(m, f"users/alice/workspace/f{n}.md", V1 + bytes([n]))
    sync_world.in_step(m, REL, V1)
    for n in range(winner.EMPTIED_FOLDER_FILES):
        m.remove(f"users/alice/workspace/f{n}.md")
    await sync_world.merge(m, username="alice")
    assert len(sync_world.binned()) == winner.EMPTIED_FOLDER_FILES
    assert [(n["scope"], n["target"], n["body"]) for n in sync_world.notices] == ([] if left else [
        ("user", "sub-alice", "5 files were removed from your personal folder because they were gone "
         "from a computer. They are in the Recover bin for up to seven days.")])


async def test_a_folder_of_which_one_file_was_removed_says_one_file():
    """A folder emptied on a computer of which one file could be removed is told
    of as one file."""
    assert removed_notice(1, "your personal folder", "studio-pc") == (
        "File removed", "1 file was removed from your personal folder because it was gone from studio-pc. "
        "It is in the Recover bin for up to seven days.")


async def test_a_delete_of_the_platforms_takes_the_machines_copy_with_a_copy_in_the_bin(sync_world):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")
    await sync_world.merge(m)
    assert m.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]
    assert sync_world.base(REL) is None and sync_world.tombstone(REL) is not None


def _deleted_here(world, m, data, *, rel=REL, held=None, origin="dashboard") -> None:
    """Both held ``held`` (default ``data``), the platform deleted it, and the
    machine, which had not heard, holds ``data``."""
    world.in_step(m, rel, data if held is None else held)
    m.put(rel, data)
    world.path(rel).unlink()
    file_tombstones_store.record(AGENT, rel, time.time(), origin=origin)


def _cannot_keep(monkeypatch, why) -> None:
    if why == "past the bin's size":
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    else:
        monkeypatch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)


def _ends(world, rel=REL) -> datetime:
    return datetime.fromisoformat(world.tombstone(rel)["expires_at"])


def _an_hour_later() -> None:
    failed = remote_workspace_apply._capture_failed
    for key, (again, tries) in failed.items():
        failed[key] = (again - remote_workspace_apply._CAPTURE_AGAIN_S, tries)


CANNOT = pytest.mark.parametrize("why", ["past the bin's size", "the bin did not take it"])


@CANNOT
async def test_an_edit_the_bin_cannot_keep_stays_on_the_machine_past_a_delete(
        sync_world, monkeypatch, caplog, why):
    """The only copy of it is there. The delete does not end while it is, and the
    agent's managers are told once, after a restart too."""
    _cannot_keep(monkeypatch, why)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda machine_id: {"name": "studio-pc"})
    before = sync_world.tombstone(REL)
    for told in range(2):
        await sync_world.merge(m)
        if why == "the bin did not take it":
            assert len(sync_world.notices) == told      # the second try tells, not the first
            _an_hour_later()
            await sync_world.merge(m)
        forget_what_a_restart_forgets()
    assert m.holds(REL) == V2 and sync_world.holds(REL) is None and not m.pushes(REL)
    row = sync_world.tombstone(REL)
    assert row["deleted_at_mtime"] == before["deleted_at_mtime"] and row["origin"] == "dashboard"
    assert row["deleted_at"] == before["deleted_at"] and row["expires_at"] > before["expires_at"]
    assert sync_world.base(REL) == sha(V1) and REL in caplog.text
    assert [(n["title"], n["body"], n["scope"], n["target"], n["audience"]) for n in sync_world.notices] == [
        ("Still on a computer",
         "notes.md was deleted, but studio-pc still has a copy the Recover bin does not hold. The copy "
         "was left there. Delete it on that computer, or save it there again to bring it back.",
         "agent", AGENT, "manager")]
    assert why != "past the bin's size" or not any(f["type"] == "file_pull" for f in m.frames)
    # The row opens nothing: the Recover bin holds nothing of the file.
    assert not any(n["source"] == "file_conflict" or n.get("href") or n.get("chat_id")
                   for n in sync_world.notices)


@CANNOT
async def test_the_common_copy_goes_with_an_asked_delete_though_the_bin_cannot_keep_it(
        sync_world, monkeypatch, why):
    _cannot_keep(monkeypatch, why)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V1)
    await sync_world.merge(m)
    await until(lambda: m.holds(REL) is None)
    assert not sync_world.notices and sync_world.base(REL) is None and not sync_world.binned()


@CANNOT
@pytest.mark.parametrize("held", [V1, V2], ids=["an edit there", "the common copy"])
@pytest.mark.parametrize("origin", file_tombstones_store.UNASKED_ORIGINS)
async def test_a_delete_nobody_asked_for_leaves_what_the_bin_cannot_keep(
        sync_world, monkeypatch, why, held, origin):
    """It ends in its own time, and the copy comes back then. Nobody is told."""
    _cannot_keep(monkeypatch, why)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=held, origin=origin)
    ends = _ends(sync_world)
    await sync_world.merge(m)
    assert m.holds(REL) == V2 and _ends(sync_world) == ends and not sync_world.notices


async def test_a_failed_capture_is_tried_again_after_an_hour(sync_world, monkeypatch):
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)

    def pulls() -> int:
        return sum(f["type"] == "file_pull" for f in m.frames)

    with monkeypatch.context() as patch:
        patch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)
        await sync_world.merge(m)
        await sync_world.merge(m)
    await sync_world.merge(m)
    assert pulls() == 1 and m.holds(REL) == V2
    ends = _ends(sync_world)
    _an_hour_later()
    await sync_world.merge(m)
    await until(lambda: m.holds(REL) is None)
    assert pulls() == 2 and sync_world.binned() == [(REL, "deleted", V2)]
    assert not remote_workspace_apply._capture_failed
    # The change that came at the second try is told as kept, once; its record is not.
    await sync_world.told()
    assert [n["title"] for n in sync_world.notices] == ["Recover a file"] and _ends(sync_world) == ends


@pytest.mark.parametrize("days, told", [(6, True), (8, False)])
async def test_a_record_about_to_end_does_not_wait_for_the_second_try(sync_world, monkeypatch, days, told):
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard", ttl_days=days)
    ends = _ends(sync_world)
    monkeypatch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)
    await sync_world.merge(m)
    assert m.holds(REL) == V2
    assert len(sync_world.notices) == told and (_ends(sync_world) > ends) is told


async def test_a_copy_that_may_go_after_all_goes_at_a_later_merge(sync_world, monkeypatch):
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    with monkeypatch.context() as patch:
        patch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
        await sync_world.merge(m)
    assert m.holds(REL) == V2
    await sync_world.merge(m)
    await until(lambda: m.holds(REL) is None)
    assert sync_world.binned() == [(REL, "deleted", V2)]


@pytest.mark.parametrize("bin_takes", [True, False], ids=["kept", "the common copy, not kept"])
@pytest.mark.parametrize("when", ["after the manifest", "after the capture"])
async def test_an_edit_made_after_the_manifest_is_not_deleted_there(sync_world, monkeypatch, bin_takes, when):
    """Asked right before the delete's frame, after a kept copy too."""
    if not bin_takes:
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V1)
    if when == "after the manifest":
        _after_the_manifest(monkeypatch, lambda: m.put(REL, V3, age=0))
    else:
        real, edits = keep.keep_machine_copy, [V3]

        async def then_edited(*a, **kw):
            out = await real(*a, **kw)
            while edits:
                m.put(REL, edits.pop(), age=0)
            return out

        monkeypatch.setattr(keep, "keep_machine_copy", then_edited)
    await sync_world.merge(m)
    assert m.holds(REL) == V3 and not m.pushes(REL) and not sync_world.binned()
    assert not sync_world.notices and sync_world.tombstone(REL) is not None


@pytest.mark.parametrize("answer", [None, {"exists": True}], ids=["no answer", "no numbers"])
async def test_a_copy_the_machine_says_nothing_of_is_not_deleted(sync_world, monkeypatch, answer):
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V1)

    async def probe(*a, **kw):
        return answer

    monkeypatch.setattr(sync_world.cm, "stat_file", probe)
    await sync_world.merge(m)
    assert m.holds(REL) == V1 and not m.pushes(REL) and not sync_world.binned()


def _without_numbers(monkeypatch) -> None:
    """The machines' manifests say no size and no time of ``REL``."""
    real = sync_rules.reply_entries

    def read(reply):
        return real({**reply, "files": [
            {k: v for k, v in entry.items() if k not in ("size", "mtime")} if entry.get("path") == REL else entry
            for entry in reply["files"]]})

    monkeypatch.setattr(remote_workspace_sync, "reply_entries", read)


@CANNOT
@pytest.mark.parametrize("kept", [True, False])
async def test_a_copy_the_machine_listed_with_no_numbers_stays_past_a_delete(sync_world, monkeypatch, why, kept):
    """Nothing says the copy that would go is the one it listed."""
    if not kept:
        _cannot_keep(monkeypatch, why)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V1)
    _without_numbers(monkeypatch)
    await sync_world.merge(m)
    assert m.holds(REL) == V1 and not m.pushes(REL) and not sync_world.binned()
    assert sync_world.tombstone(REL) is not None and not sync_world.notices


async def test_a_loser_the_machine_listed_with_no_numbers_is_pulled_to_be_kept(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1, author="bob")
    sync_world.write(REL, V2)
    m.put(REL, V3)
    _without_numbers(monkeypatch)
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", V3)]


@pytest.mark.parametrize("captured", [True, False], ids=["after the capture", "before it"])
async def test_a_copy_gone_after_the_manifest_is_no_copy_left(sync_world, monkeypatch, captured):
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    real = keep.keep_machine_copy

    async def gone(*a, **kw):
        if captured:
            out = await real(*a, **kw)
            m.remove(REL)
            return out
        m.remove(REL)
        return await real(*a, **kw)

    monkeypatch.setattr(keep, "keep_machine_copy", gone)
    await sync_world.merge(m)
    await sync_world.told()
    assert not m.pushes(REL) and sync_world.base(REL) is None
    assert sync_world.binned() == ([(REL, "deleted", V2)] if captured else [])
    # The copy kept is the computer's change, and it is told: nothing else is.
    assert [n["title"] for n in sync_world.notices] == (["Recover a file"] if captured else [])


@pytest.mark.parametrize("known", [True, False])
async def test_the_owner_of_a_file_still_on_a_computer_is_told_of_it(sync_world, monkeypatch, known):
    """A person's file to that person. One whose name maps to nobody is kept as a
    shared one, which the managers recover: they hear of it."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}" if known else None)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1, rel="users/alice/workspace/mine.md")
    for n in range(5):
        _deleted_here(sync_world, m, V2, held=V1, rel=f"workspace/f{n}.md")
    await sync_world.merge(m)
    heard = {n["scope"]: (n["target"], n["body"]) for n in sync_world.notices}
    assert len(sync_world.notices) == (2 if known else 1)
    assert heard["agent"][0] == AGENT and not (known and "mine.md" in heard["agent"][1])
    assert heard["agent"][1].startswith(
        f"{5 if known else 6} files were deleted, but a computer still has copies the Recover bin does not hold. "
        "The copies were left there. Delete them on that computer, or save one there again to bring it back.")
    assert heard["agent"][1].endswith(f"+{2 if known else 3} more.")
    assert not known or (heard["user"][0] == "sub-alice" and "mine.md" in heard["user"][1])


def _no_answer(*a, **kw):
    raise RuntimeError("the store does not answer")


@pytest.mark.parametrize("what", ["the machine's name", "the owner's account", "a replaced copy's person"])
async def test_a_merge_goes_on_past_a_store_that_does_not_answer_for_a_notice(
        sync_world, monkeypatch, caplog, what):
    from storage import database
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 64)
    monkeypatch.setattr(remote_workspace_apply, "_DEFER_PULL_MIN_BYTES", 256)
    m = await sync_world.machine()
    large = b"a new file there " * 64
    if what == "a replaced copy's person":
        _told(monkeypatch)
        m, _older = await _a_clash(sync_world, platform_newer=False)
    else:
        _deleted_here(sync_world, m, V2 * 8, held=V1,
                      rel=REL if what == "the machine's name" else "users/alice/workspace/mine.md")
    m.put("workspace/new.bin", large)
    if what == "the machine's name":
        monkeypatch.setattr(remote_store, "get_remote_machine", _no_answer)
    else:
        monkeypatch.setattr(database, "get_user_sub_by_username", _no_answer)
    await (sync_world.merge(m, username="bob") if what == "a replaced copy's person" else sync_world.merge(m))
    await until(lambda: sync_world.holds("workspace/new.bin") == large)
    assert not sync_world.notices and "the store does not answer" in caplog.text


DELETED, ADOPTED = "deleted", "adopted"


@pytest.mark.parametrize(("after_s", "based", "offset", "ends"), [
    (60.0, "older", 0.0, ADOPTED),
    (60.0, "same", 0.0, ADOPTED),
    (60.0, None, 0.0, ADOPTED),
    (1.0, "older", 0.0, ADOPTED),
    (1.0, None, 0.0, ADOPTED),
    (-1.0, "older", 0.0, ADOPTED),
    (1.0, "same", 0.0, DELETED),
    (-3.0, "older", 0.0, DELETED),
    (-60.0, "older", 0.0, DELETED),
    (-60.0, None, 0.0, DELETED),
    (-60.0, "same", 0.0, DELETED),
    (60.0, "older", None, DELETED),
    (60.0, None, None, DELETED),
    (60.0, "same", None, DELETED),
])
async def test_a_copy_past_a_delete_is_judged_by_the_clocks(sync_world, after_s, based, offset, ends):
    """A delete is deliberate: an edit made before it goes with it, into the bin. A tie
    is the machine's when the platform never had its copy. ``based``: what the machine's
    base names, the copy it holds (same), an older one (its copy is a change nobody has
    seen) or nothing."""
    m = await sync_world.machine(offset=offset)
    sync_world.in_step(m, "workspace/other.md", V1)
    deleted_at = time.time() - 600
    file_tombstones_store.record(AGENT, REL, deleted_at, origin="dashboard")
    _at(m.put(REL, V2), deleted_at + after_s)
    if based:
        sync_state_store.record_one(MACHINE, AGENT, REL, sha(V2 if based == "same" else V1), 1.0)
    await sync_world.merge(m)
    if ends == ADOPTED:
        assert sync_world.holds(REL) == m.holds(REL) == V2 and not sync_world.binned()
        assert sync_world.tombstone(REL) is None
    else:
        assert sync_world.holds(REL) is None and m.holds(REL) is None
        assert sync_world.binned() == [(REL, "deleted", V2)]


@pytest.mark.parametrize(("made", "offset"), [(-0.5, 0.0), (-60.0, 0.0), (5.0, None)],
                         ids=["a moment before T", "an old time kept", "no clock"])
async def test_a_file_made_under_a_name_that_just_went_stands(sync_world, made, offset):
    """An agent moves a file away and writes a new one under its name, the move's
    delete is applied, and another chat's start merges before the new file is
    reported. The machine made that delete, so the file is a new one."""
    m = await sync_world.machine(offset=offset)
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.begin("s-1")
    m.path(REL).rename(m.path("workspace/moved.md"))
    await m.scan("s-1")
    await sync_world.quiet()
    _at(m.put(REL, V2), sync_world.tombstone(REL)["deleted_at_mtime"] + made)
    await sync_world.merge(m)
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.tombstone(REL) is None
    assert sync_world.holds("workspace/moved.md") == V1


@pytest.mark.parametrize("since", ["another machine's delete", "a restart"])
async def test_an_older_delete_of_the_machines_own_speaks_for_no_other(sync_world, since):
    """The file came back there by a push and was deleted elsewhere: the machine's
    copy is the platform's, and goes."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.begin("s-1")
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.quiet()
    if since == "a restart":
        forget_what_a_restart_forgets()
        _at(m.put(REL, V2), time.time() - 60)
    else:
        _at(m.put(REL, V2), time.time() - 60)
        file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")
    await sync_world.merge(m)
    assert m.holds(REL) is None and sync_world.holds(REL) is None
    assert (REL, "deleted", V2) in sync_world.binned()


async def test_a_push_of_the_path_ends_the_machines_own_delete(sync_world):
    from core.remote.sync import landing
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.begin("s-1")
    m.remove(REL)
    await m.scan("s-1")
    await sync_world.quiet()
    assert landing.removed_there(MACHINE, AGENT, REL) == sync_world.tombstone(REL)["deleted_at_mtime"]
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert m.holds(REL) == V2 and landing.removed_there(MACHINE, AGENT, REL) is None


async def test_the_new_file_reported_before_the_merge_stands(sync_world):
    """The other order of the same two."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.begin("s-1")
    m.path(REL).rename(m.path("workspace/moved.md"))
    await m.scan("s-1")
    await sync_world.quiet()
    _at(m.put(REL, V2), sync_world.tombstone(REL)["deleted_at_mtime"] - 0.5)
    await m.scan("s-1")
    await sync_world.quiet()
    await sync_world.merge(m)
    assert m.holds(REL) == sync_world.holds(REL) == V2


async def test_a_file_made_again_after_the_manifest_stands(sync_world, monkeypatch):
    """A delete a merge read from absence: T is later than the new file, and the
    machine made it."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.remove(REL)
    _after_the_manifest(monkeypatch, lambda: m.put(REL, V2, age=30))
    await sync_world.merge(m)
    assert sync_world.holds(REL) is None and m.holds(REL) == V2
    await sync_world.merge(m)
    assert m.holds(REL) == sync_world.holds(REL) == V2


async def test_a_file_with_no_record_of_a_delete_is_adopted(sync_world):
    m = await sync_world.machine()
    m.put(REL, V1)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V1 and sync_world.base(REL) == sha(V1)


@pytest.mark.parametrize("edited", [False, True])
async def test_a_merges_pull_reaches_the_agents_other_machines_by_content(sync_world, edited):
    """What a merge pulled from one machine goes to the agent's other machines,
    each push expecting that machine's own copy by its hash: an edit made there
    refuses it, and the merge its lane then owes keeps it in the Recover bin (the
    platform's copy is the newer)."""
    m = await sync_world.machine()
    m2 = await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    sync_world.in_step(m, REL, V1)
    m2.put(REL, V1)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), 1.0)
    if edited:
        m2.put(REL, V3)
    m.put(REL, V2)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2
    assert m2.pushes(REL)[-1]["expect"]["hashes"][0] == sha(V1)
    assert m2.holds(REL) == V2
    assert ((REL, "conflict", V3) in sync_world.binned()) is edited


async def test_the_other_machines_copy_goes_with_an_idle_delete(sync_world):
    """With a session of the agent there it goes at once, expecting the copy it
    last held there by its hash: an edit nobody has seen refuses it, and the
    merge it owes keeps that edit in the bin before it removes it."""
    m, m2 = await sync_world.machine(), await sync_world.machine(OTHER)
    sync_world.hold("s-2", OTHER)
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m2.put(REL, b"an edit nobody has seen")
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), 1.0)
    m.remove(REL)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m2.pushes(REL, action="delete")[0]["expect"]["hashes"] == [sha(V1)]
    assert m2.holds(REL) is None and (REL, "deleted", b"an edit nobody has seen") in sync_world.binned()


async def _an_away_machine_with(world, data):
    """Another machine of the agent, not connected, that last held ``data``."""
    away = await world.machine(OTHER, connect=False)
    away.put(REL, data)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(data), world.path(REL).stat().st_mtime)
    return away


async def _stays_deleted(world, away):
    """The delete's record stands, and the away machine's copy does not come back."""
    assert world.holds(REL) is None and world.tombstone(REL) is not None
    await away.connect()
    await world.merge(away)
    await world.quiet()
    assert world.holds(REL) is None and away.holds(REL) is None


@pytest.mark.parametrize("record", ["none before", "an older one"])
async def test_a_delete_while_a_merge_runs_keeps_its_record(sync_world, monkeypatch, record):
    """A person deletes the file while the machine's list travels. Both lists still name
    it, so the plan heals a file that is gone."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    away = await _an_away_machine_with(sync_world, V1)
    if record != "none before":
        file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    real, deletes = sync_world.cm.send_command, [1]

    async def deleted_meanwhile(machine_id, msg, **kw):
        ack = await real(machine_id, msg, **kw)
        if msg.get("type") == "request_manifest" and deletes:
            deletes.pop()
            await sync_world.delete(REL)
        return ack

    monkeypatch.setattr(sync_world.cm, "send_command", deleted_meanwhile)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.base(REL) is None or m.holds(REL) is not None
    await _stays_deleted(sync_world, away)


async def test_a_noop_over_a_file_that_is_gone_records_no_base(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_state_store.clear_one(MACHINE, AGENT, REL)
    _after_the_manifest(monkeypatch, lambda: sync_world.path(REL).unlink())
    await sync_world.merge(m)
    assert sync_world.base(REL) is None


async def test_a_delete_while_a_merges_push_runs_keeps_its_record(sync_world, monkeypatch):
    """The machine holds what was pushed, which is its base, and the record takes it
    there at the next merge."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    away = await _an_away_machine_with(sync_world, V1)
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    sync_world.write(REL, V2)
    real, deletes = sync_world.cm.push_file, [1]

    async def deleted_meanwhile(*a, **kw):
        ok = await real(*a, **kw)
        if deletes:
            deletes.pop()
            sync_world.path(REL).unlink()
            file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")
        return ok

    monkeypatch.setattr(sync_world.cm, "push_file", deleted_meanwhile)
    await sync_world.merge(m)
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    await _stays_deleted(sync_world, away)
    await sync_world.merge(m)
    await until(lambda: m.holds(REL) is None)


async def test_a_delete_recorded_since_the_plan_stands_over_a_file_made_again(sync_world, monkeypatch):
    """The merge read an older record. The file was deleted and is there again, by a
    write that ends no record: the newer one is not this merge's to end."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    _after_the_manifest(monkeypatch, lambda: file_tombstones_store.record(AGENT, REL, 2.0, origin="session-delete"))
    await sync_world.merge(m)
    assert sync_world.tombstone(REL)["deleted_at_mtime"] == 2.0
    await sync_world.merge(m)
    assert sync_world.tombstone(REL) is None


# -- a copy kept for a change that was not made ----------------------------------------------


async def _a_clash(world, *, platform_newer):
    """Both sides changed the file, two people. The newer one wins, and a full bin holds
    one older entry."""
    m = await world.machine()
    world.in_step(m, REL, V1)
    now = time.time()
    _at(world.write(REL, V2), now - (10 if platform_newer else 60))
    _at(m.put(REL, V3), now - (60 if platform_newer else 10))
    file_author_store.record(AGENT, REL, "alice")
    older = ("workspace/older.md", "deleted", b"o" * 64)
    assert recover_bin_store.capture(AGENT, older[0], older[2], older[1]) is not None
    return m, older


def _told(monkeypatch) -> None:
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")


async def test_a_merges_pull_that_fails_leaves_the_bin_as_it_was_and_tells_nobody(sync_world, monkeypatch):
    _told(monkeypatch)
    m, older = await _a_clash(sync_world, platform_newer=False)
    monkeypatch.setattr("storage.files.recover_bin_store.agent_cap", lambda: 64 + len(V2) - 1)

    async def lost(*a, **kw):
        return False

    with monkeypatch.context() as patch:
        patch.setattr(sync_world.cm, "pull_file_to_path", lost)
        await sync_world.merge(m, username="bob")
    assert sync_world.holds(REL) == V2 and sync_world.binned() == [older] and not sync_world.notices
    await sync_world.merge(m, username="bob")
    assert sync_world.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]


@pytest.mark.parametrize("there", ["as it was listed", "replaced", "nobody knows"])
async def test_a_merges_push_that_fails_keeps_the_copy_it_may_have_replaced(sync_world, monkeypatch, there):
    _told(monkeypatch)
    m, older = await _a_clash(sync_world, platform_newer=True)

    async def fails(*a, **kw):
        if there == "replaced":
            m.put(REL, V2, age=0)
        return False

    async def silent(*a, **kw):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(sync_world.cm, "push_file", fails)
        if there == "nobody knows":
            patch.setattr(sync_world.cm, "stat_file", silent)
        await sync_world.merge(m, username="bob")
    stands = there == "as it was listed"
    assert sync_world.binned() == ([older] if stands else [older, (REL, "conflict", V3)])
    assert [n["target"] for n in sync_world.notices] == ([] if stands else ["sub-bob"])


async def test_a_delete_whose_send_raises_keeps_the_copy_and_the_base(sync_world, monkeypatch):
    """Whether its frame went out is not known: the copy stays and the base waits.
    The next merge sends it again, and the bin holds the one copy."""
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)

    async def cut(*a, **kw):
        raise RuntimeError("the link went")

    with monkeypatch.context() as patch:
        patch.setattr(sync_world.cm, "begin_command", cut)
        await sync_world.merge(m)
    assert m.holds(REL) == V2 and sync_world.binned() == [(REL, "deleted", V2)]
    assert sync_world.base(REL) == sha(V1)
    await sync_world.merge(m)
    await until(lambda: m.holds(REL) is None)
    assert sync_world.binned() == [(REL, "deleted", V2)]


# -- what is scrubbed ---------------------------------------------------------------------------


def _reads_a_library(monkeypatch) -> None:
    from storage.knowledge import db_knowledge_libraries
    monkeypatch.setattr(db_knowledge_libraries, "attachments_for_consumer", lambda agent: [
        {"source_agent": "source", "subdir": "", "writable": False}])


GUIDE, MINE = "knowledge/shared/source/guide.md", "knowledge/shared/source/mine.md"


@pytest.mark.parametrize("owner", [None, "alice"], ids=["a shared machine", "a person's own"])
async def test_a_file_left_in_a_read_only_library_folder_is_removed_and_kept(sync_world, monkeypatch, owner):
    _reads_a_library(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, GUIDE, V1)
    m.put(GUIDE, V2)
    m.put(MINE, V3)
    await sync_world.merge(m, username=owner)
    await until(lambda: m.holds(MINE) is None)
    assert m.holds(GUIDE) == V1
    assert sorted(sync_world.binned()) == [(GUIDE, "conflict", V2), (MINE, "deleted", V3)]


async def test_the_platforms_own_older_file_of_a_library_is_removed_with_no_copy(sync_world, monkeypatch):
    """The library dropped the file while the machine was away."""
    _reads_a_library(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, GUIDE, V1)
    sync_world.in_step(m, MINE, V2)
    sync_world.path(MINE).unlink()
    await sync_world.merge(m)
    await until(lambda: m.holds(MINE) is None)
    assert not sync_world.binned()


@pytest.mark.parametrize("why", ["past the bin's size", "no room", "the copy does not come"])
async def test_a_scrub_goes_on_without_its_copy_and_takes_no_others_place(sync_world, monkeypatch, caplog, why):
    _reads_a_library(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, GUIDE, V1)
    m.put(MINE, V3)
    older = ("workspace/older.md", "deleted", b"o" * 8)
    assert recover_bin_store.capture(AGENT, older[0], older[2], older[1]) is not None
    if why == "past the bin's size":
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    elif why == "no room":
        monkeypatch.setattr("storage.files.recover_bin_store.agent_cap", lambda: 16)
    else:
        async def lost(*a, **kw):
            raise RuntimeError("the link went")
        monkeypatch.setattr(sync_world.cm, "pull_file_to_path", lost)
    await sync_world.merge(m)
    await until(lambda: m.holds(MINE) is None)
    assert sync_world.binned() == [older] and MINE in caplog.text


async def test_at_the_floor_a_scrubbed_copy_the_bin_holds_is_there_already(sync_world, monkeypatch, caplog):
    """A file left in a read-only library folder is removed from the computer. An
    earlier merge kept it, and the disk is at its floor: the copy the machine lists
    is in the bin already, so it goes with its copy kept and no warning."""
    _reads_a_library(monkeypatch)
    m = await sync_world.machine()
    sync_world.in_step(m, GUIDE, V1)
    m.put(MINE, V3)
    assert recover_bin_store.capture(AGENT, MINE, V3, "deleted") is not None
    said = _keeper_answers(monkeypatch)
    _below_the_floor(monkeypatch)
    await sync_world.merge(m)
    await until(lambda: m.holds(MINE) is None)
    assert said == {MINE: keep.Kept.ALREADY}
    assert sync_world.binned() == [(MINE, "deleted", V3)] and "with no copy" not in caplog.text


@pytest.mark.parametrize("rel", ["config/context/mine.md", "users/bob/workspace/mine.md"])
async def test_what_a_persons_own_machine_may_not_hold_is_removed_with_no_copy(sync_world, rel):
    m = await sync_world.machine()
    m.put(rel, V1)
    await sync_world.merge(m, username="alice", role="viewer")
    await until(lambda: m.holds(rel) is None)
    assert sync_world.holds(rel) is None and not sync_world.binned()


# -- two orders of a save and a merge's pull -----------------------------------------------------


async def test_a_save_before_a_merges_pull_is_left_to_the_next_merge(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V3)
    _after_the_manifest(monkeypatch, lambda: sync_world.write(REL, V2))
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V2 and m.holds(REL) == V3


async def test_a_save_while_a_merges_pull_streams_stays_and_both_copies_are_kept(sync_world):
    """The pull lands only over the copy the plan saw: the save stays, the
    machine's copy is left there, and the merge the lane owes keeps it."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V3)
    m.bulk_open.clear()
    merge = asyncio.ensure_future(sync_world.merge(m))
    await until(lambda: m.bulk)
    sync_world.write(REL, V2)
    m.let_out()
    await merge
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", V3)]


async def test_a_save_while_a_large_pull_runs_behind_stays_and_both_copies_are_kept(sync_world, monkeypatch):
    """The same for a pull the merge leaves to the background."""
    from core.remote import remote_workspace_apply
    monkeypatch.setattr(remote_workspace_apply, "_DEFER_PULL_MIN_BYTES", 1)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V3)
    m.bulk_open.clear()
    merge = asyncio.ensure_future(sync_world.merge(m))
    await until(lambda: m.bulk)
    sync_world.write(REL, V2)
    m.let_out()
    await merge
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", V3)]


# -- a merge beside the machine's live reports ---------------------------------------------------


async def _edit_offline_and_a_newer_save(world):
    """The machine's edit (V2) is queued while the link is down, the save (V3) is newer."""
    m = await world.machine()
    world.hold("s-1")
    world.in_step(m, REL, V1)
    m.begin("s-1")
    await m.drop()
    m.put(REL, V2, age=300)
    await m.scan("s-1")
    world.write(REL, V3)
    return m


async def test_a_report_replayed_before_the_reconnect_merge_leaves_the_newer_save(sync_world, monkeypatch):
    """One person on both sides, alice's own computer: the replayed report of the
    older edit lands nothing, the newer save stands on both sides, and the edit
    is kept and she is told."""
    from unittest.mock import AsyncMock
    _told(monkeypatch)
    monkeypatch.setattr(sync_world.layer, "resolve_machine_sync_identity",
                        AsyncMock(return_value=("alice", "manager")))
    m = await _edit_offline_and_a_newer_save(sync_world)
    await m.connect()
    await sync_world.quiet()
    await sync_world.merge(m, username="alice")
    assert sync_world.holds(REL) == m.holds(REL) == V3 and sync_world.binned() == [(REL, "conflict", V2)]
    assert [n["target"] for n in sync_world.notices] == ["sub-alice"]


async def test_a_reconnect_merge_before_the_replayed_report_ends_at_the_newer_save(sync_world):
    """The merge gives the machine the save, so the report is older than the copy
    the machine holds: the save stands and the edit is in the bin."""
    m = await _edit_offline_and_a_newer_save(sync_world)
    lane = sync_world.cm._fc_lane(MACHINE)
    sync_world.cm._reset_file_changed_lane = lambda machine_id: None
    for _ in range(config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE):
        await lane.sem.acquire()
    await m.connect()
    await until(lambda: lane.inflight == 1)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V3
    for _ in range(config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE):
        lane.sem.release()
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V3
    assert sync_world.binned(REL) == [(REL, "conflict", V2)]
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == V3


@pytest.mark.parametrize("road", ["a merge", "the machine's report"])
async def test_a_delete_recorded_before_its_file_is_removed_outlives_what_finds_both_equal(sync_world, road):
    """A folder's delete records each file, then removes them. Whatever finds both
    copies equal in between leaves the record, which then takes the machine's copy."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")
    if road == "a merge":
        await sync_world.merge(m)
    else:
        m.begin("s-1")
        m.put(REL, V1, age=0)
        await m.scan("s-1")
        await sync_world.quiet()
    assert sync_world.tombstone(REL) is not None
    sync_world.path(REL).unlink()
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]


async def test_a_merges_push_cancelled_before_its_ack_keeps_the_copy_of_what_it_may_have_replaced(
        sync_world, monkeypatch):
    """Alice saved here, bob's computer changed the file too, and the platform's copy
    is the newer one. The merge keeps bob's copy, sends alice's, and is cancelled
    before the ack: bob's copy may be replaced there, so its copy stays in the bin."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1, author="alice")
    m.put(REL, V3)
    sync_world.write(REL, V2)
    file_author_store.record(AGENT, REL, "alice")
    real = sync_world.cm.push_file

    async def ack_held(*a, **kw):
        m.control_open.clear()                       # the machine's answer does not come
        return await real(*a, **kw)

    monkeypatch.setattr(sync_world.cm, "push_file", ack_held)
    task = asyncio.ensure_future(sync_world.merge(m, username="bob"))
    await until(lambda: m.holds(REL) == V2)
    assert sync_world.binned() == [(REL, "conflict", V3)]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    m.let_out()
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2 and sync_world.binned() == [(REL, "conflict", V3)]


async def test_a_merges_delete_cut_while_its_kept_copy_is_settled_leaves_no_base(sync_world, monkeypatch):
    """The frame went out: the copy the two last held is gone from the machine."""
    import threading
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    entered, go_on = threading.Event(), threading.Event()
    real = keep.Held._end

    def slow(self):
        entered.set()
        go_on.wait(10)
        real(self)

    monkeypatch.setattr(keep.Held, "_end", slow)
    task = asyncio.ensure_future(sync_world.merge(m))
    await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.base(REL) is None
    assert sync_world.binned() == [(REL, "deleted", V2)]


async def test_a_merges_delete_cancelled_once_its_frame_is_out_keeps_the_copy(sync_world, monkeypatch):
    """The frame went out and the send is cancelled before it returns: the machine
    removes its copy all the same, so the bin's copy of it stays."""
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    real, held = sync_world.cm.send_fire_and_forget, asyncio.Event()

    async def out_then_held(machine_id, msg):
        await real(machine_id, msg)
        if msg.get("action") == "delete":
            await held.wait()

    monkeypatch.setattr(sync_world.cm, "send_fire_and_forget", out_then_held)
    task = asyncio.ensure_future(sync_world.merge(m))
    await until(lambda: m.holds(REL) is None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V2)]


async def test_a_merges_delete_whose_link_went_after_its_frame_keeps_the_copy(sync_world, monkeypatch):
    """The frame may be out when the link goes: the machine may remove its copy,
    so the bin's copy of it stays."""
    from core.remote.sync import push
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    real = push.send_delete

    async def out_then_cut(*a, **kw):
        await real(*a, **kw)
        return push.Outcome.CUT

    monkeypatch.setattr(push, "send_delete", out_then_cut)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V2)]


async def test_a_merges_delete_whose_send_raises_once_its_frame_is_out_keeps_the_copy(sync_world, monkeypatch):
    """The cancel's twin: the machine removes its copy all the same, so the bin's
    copy of it stays, and the base waits for the next merge."""
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V2, held=V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    real = sync_world.cm.send_fire_and_forget

    async def out_then_raises(machine_id, msg):
        await real(machine_id, msg)
        if msg.get("action") == "delete":
            raise RuntimeError("raised after the frame was queued")

    monkeypatch.setattr(sync_world.cm, "send_fire_and_forget", out_then_raises)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V2)]


async def test_a_merges_push_cancelled_while_its_failures_probe_is_out_keeps_the_copy(sync_world, monkeypatch):
    """The push failed and the probe that would prove the machine's copy stands
    has not answered: a cancel then keeps the copy of what it may have replaced."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1, author="alice")
    m.put(REL, V3)
    sync_world.write(REL, V2)
    file_author_store.record(AGENT, REL, "alice")
    probing = asyncio.Event()

    async def fails(*a, **kw):
        return False

    real_probe = remote_file_cache._probe_stat
    asked: list = []

    async def held_probe(*a, **kw):
        asked.append(a)
        if len(asked) == 1:
            # The look before the copy is pulled: the machine's copy is as listed.
            return await real_probe(*a, **kw)
        probing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(sync_world.cm, "push_file", fails)
    monkeypatch.setattr(remote_file_cache, "_probe_stat", held_probe)
    task = asyncio.ensure_future(sync_world.merge(m, username="bob"))
    await asyncio.wait_for(probing.wait(), 20)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sync_world.binned() == [(REL, "conflict", V3)]


@pytest.mark.parametrize("left", [False, True], ids=["a name that maps to nobody", "a person who left the agent"])
async def test_a_file_left_whose_owner_cannot_be_told_has_its_record_renewed(sync_world, monkeypatch, left):
    """The record lives on all the same, or the file would come back. A name that
    maps to nobody is a shared copy, told to the managers. A person who left the
    agent is told nothing, and nobody is in their place."""
    from core.remote.sync import told as told_mod
    from storage import database
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: "sub-zed" if left else None)
    if left:
        monkeypatch.setattr(told_mod, "_members", lambda agent: {"sub-bob": "manager"})
    rel = "users/zed/workspace/x.md"
    m = await sync_world.machine()
    sync_world.in_step(m, "workspace/other.md", V1)
    _deleted_here(sync_world, m, V2, rel=rel, held=V1)
    before = sync_world.tombstone(rel)["expires_at"]
    await sync_world.merge(m)
    assert m.holds(rel) == V2
    assert [n["target"] for n in sync_world.notices] == ([] if left else [AGENT])
    assert sync_world.tombstone(rel)["expires_at"] > before and not file_tombstones_store.untold(AGENT, rel)


@pytest.mark.parametrize("left", [False, True], ids=["a name that maps to nobody", "a person who left the agent"])
async def test_a_lost_personal_folder_whose_owner_cannot_be_told_leaves_the_list(sync_world, monkeypatch, left):
    """A name that maps to nobody: the managers hear of the folder by its path. A
    person who left the agent: nobody hears of it."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: "sub-zed" if left else None)
    if left:
        monkeypatch.setattr(told, "_members", lambda agent: {"sub-bob": "manager"})
    told._untold_lost[(MACHINE, AGENT)] = {"users/zed": 60}
    await told.tell_lost_folders(MACHINE, AGENT)
    assert (MACHINE, AGENT) not in told._untold_lost
    assert [(n["target"], n["body"]) for n in sync_world.notices] == ([] if left else [
        (AGENT, "60 files were removed from the users/zed folder because they were gone from a computer. "
                "They are in the Recover bin for up to seven days.")])


async def test_a_second_loss_of_a_folder_adds_to_the_count_that_waits(sync_world):
    from types import SimpleNamespace
    for first in (0, 60):
        removed = [f"workspace/f{n}.md" for n in range(first, first + 60)]
        sync_world.layer._note_lost_folders(SimpleNamespace(
            machine_id=MACHINE, agent_slug=AGENT, removed_here=removed,
            base={rel: ("h", 1.0) for rel in removed}, remote_hash={}))
    assert told._untold_lost[(MACHINE, AGENT)] == {"workspace": 120}
    told._untold_lost.clear()


def _below_the_floor_with_an_older_copy(monkeypatch, size: int) -> None:
    """The disk is below the install's floor, and the agent's bin holds one copy
    kept two hours ago."""
    from datetime import datetime, timedelta

    from storage.files import disk_floor
    from storage.pg import get_conn
    entry = recover_bin_store.capture(AGENT, "workspace/old.md", b"o" * size, "deleted")
    older = (datetime.fromisoformat(entry["binned_at"]) - timedelta(hours=2)).isoformat()
    with get_conn() as conn:
        conn.execute("UPDATE recover_bin SET binned_at=%s WHERE entry_id=%s", (older, entry["entry_id"]))
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: False)


async def test_at_the_floor_a_lost_folders_files_go_only_with_a_copy_each(sync_world, monkeypatch):
    """Six files gone from a computer while no agent ran. The first ones take the
    place of the older copy, the rest are refused and stay: every file removed
    here has its copy in the bin, and no copy pushes out another."""
    m = await sync_world.machine()
    sync_world.in_step(m, "knowledge/keep.md", V1)
    files = {f"workspace/report-{n}.md": b"what somebody wrote in report " + bytes([65 + n]) * 20
             for n in range(6)}
    for rel, data in files.items():
        sync_world.in_step(m, rel, data)
        m.remove(rel)
    _below_the_floor_with_an_older_copy(monkeypatch, 60)
    await sync_world.merge(m)
    await sync_world.quiet()
    kept = {p for p, _r, _b in sync_world.binned()}
    removed = {rel for rel in files if sync_world.holds(rel) is None}
    assert removed and removed <= kept and "workspace/old.md" not in kept
    assert all(sync_world.holds(rel) == data for rel, data in files.items() if rel not in removed)


async def test_at_the_floor_edits_of_deleted_files_go_only_with_a_copy_each(sync_world, monkeypatch):
    """Four files deleted in the dashboard while a computer was away, each edited
    there. An edit is deleted there only when its copy is in the bin, and the
    rest stay on the computer."""
    m = await sync_world.machine()
    sync_world.in_step(m, "knowledge/keep.md", V1)
    edits = {f"workspace/plan-{n}.md": b"an edit made on the computer, plan " + bytes([65 + n]) * 20
             for n in range(4)}
    for rel, data in edits.items():
        sync_world.in_step(m, rel, V1 + rel.encode())
        m.put(rel, data)
        sync_world.path(rel).unlink()
        file_tombstones_store.record(AGENT, rel, time.time(), origin="dashboard")
    _below_the_floor_with_an_older_copy(monkeypatch, 80)
    await sync_world.merge(m)
    await sync_world.quiet()
    kept = {p for p, _r, _b in sync_world.binned()}
    deleted_there = {rel for rel in edits if m.holds(rel) is None}
    assert deleted_there and deleted_there <= kept
    assert all(m.holds(rel) == data for rel, data in edits.items() if rel not in deleted_there)


async def test_a_teller_cancelled_before_its_notice_went_out_tells_at_the_next_merge(sync_world, monkeypatch):
    """The count goes back on the list: told twice is the lesser harm."""
    from storage import remote_store
    reached, go_on = asyncio.Event(), asyncio.Event()

    def machine_row(machine_id):
        return {"name": "studio-pc"}

    async def held_row(machine_id):
        reached.set()
        await go_on.wait()
        return machine_row(machine_id)

    monkeypatch.setattr(remote_store, "get_remote_machine", machine_row)
    told._untold_lost[(MACHINE, AGENT)] = {"workspace": 60}
    from storage import pg
    real_run_db = pg.run_db

    async def run_db(fn, *a, **kw):
        if fn is machine_row:
            return await held_row(*a)
        return await real_run_db(fn, *a, **kw)

    monkeypatch.setattr(pg, "run_db", run_db)
    teller = asyncio.ensure_future(told.tell_lost_folders(MACHINE, AGENT))
    await asyncio.wait_for(reached.wait(), 20)
    teller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await teller
    monkeypatch.setattr(pg, "run_db", real_run_db)
    assert told._untold_lost[(MACHINE, AGENT)] == {"workspace": 60}
    await told.tell_lost_folders(MACHINE, AGENT)
    assert [n["body"][:15] for n in sync_world.notices] == ["60 files were r"]


async def test_a_count_put_back_adds_to_what_was_noted_meanwhile(sync_world, monkeypatch):
    from services.notifications import notification_manager
    in_fire, go_on = asyncio.Event(), asyncio.Event()

    async def fails_later(**kw):
        in_fire.set()
        await go_on.wait()
        raise RuntimeError("the notice did not go out")

    monkeypatch.setattr(notification_manager, "fire_notification", fails_later)
    told._untold_lost[(MACHINE, AGENT)] = {"workspace": 60}
    teller = asyncio.ensure_future(told.tell_lost_folders(MACHINE, AGENT))
    await asyncio.wait_for(in_fire.wait(), 20)
    told._untold_lost[(MACHINE, AGENT)]["workspace"] = 55
    go_on.set()
    await teller
    assert told._untold_lost[(MACHINE, AGENT)] == {"workspace": 115}
    told._untold_lost.clear()


async def test_a_merge_with_nothing_to_do_tells_inside_the_pairs_sync_lock(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    locked: list[bool] = []
    real = told.tell_lost_folders

    async def tell(machine_id, agent_slug):
        locked.append(sync_world.cm.get_sync_lock(machine_id, agent_slug).locked())
        await real(machine_id, agent_slug)

    monkeypatch.setattr(told, "tell_lost_folders", tell)
    await sync_world.merge(m)
    assert locked == [True]


def _fails_once(sync_world, monkeypatch) -> list:
    from services.notifications import notification_manager
    calls: list = []

    async def fire(**kw):
        calls.append(kw["title"])
        if len(calls) == 1:
            raise RuntimeError("the notice did not go out")
        sync_world.notices.append(kw)
        return []

    monkeypatch.setattr(notification_manager, "fire_notification", fire)
    return calls


async def test_a_still_there_notice_that_failed_is_sent_by_the_next_merge(sync_world, monkeypatch):
    """The record is renewed once the notice went out: that is what says somebody was told."""
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 8)
    m = await sync_world.machine()
    _deleted_here(sync_world, m, V3, held=V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    calls = _fails_once(sync_world, monkeypatch)
    for _ in range(3):
        await sync_world.merge(m)
    assert m.holds(REL) == V3 and sync_world.tombstone(REL) is not None
    assert calls == ["Still on a computer"] * 2 and [n["title"] for n in sync_world.notices] == ["Still on a computer"]


async def test_a_loss_noted_while_an_older_one_is_told_is_told_by_itself(sync_world, monkeypatch):
    """The count leaves the list before its notice: what is noted meanwhile waits,
    and is told by the next merge, never twice nor to nobody."""
    from services.notifications import notification_manager
    in_fire, go_on = asyncio.Event(), asyncio.Event()

    async def held_fire(**kw):
        sync_world.notices.append(kw)
        in_fire.set()
        await go_on.wait()
        return []

    monkeypatch.setattr(notification_manager, "fire_notification", held_fire)
    told._untold_lost[(MACHINE, AGENT)] = {"workspace": 60}
    teller = asyncio.ensure_future(told.tell_lost_folders(MACHINE, AGENT))
    await asyncio.wait_for(in_fire.wait(), 20)
    told._untold_lost.setdefault((MACHINE, AGENT), {})["workspace"] = 55
    go_on.set()
    await teller
    await told.tell_lost_folders(MACHINE, AGENT)
    assert [n["body"][:15] for n in sync_world.notices] == ["60 files were r", "55 files were r"]
    assert (MACHINE, AGENT) not in told._untold_lost


async def test_a_files_removed_notice_that_failed_is_sent_by_the_next_merge(sync_world, monkeypatch):
    m = await sync_world.machine()
    sync_world.in_step(m, "workspace/other.md", V1)
    for n in range(winner.LOST_FOLDER_FILES):
        sync_world.in_step(m, f"workspace/media/f{n}.jpg", V1 + bytes([n]))
        m.remove(f"workspace/media/f{n}.jpg")
    calls = _fails_once(sync_world, monkeypatch)
    await sync_world.merge(m)
    await sync_world.merge(m)
    await sync_world.merge(m)
    assert calls == ["Files removed"] * 2 and len(sync_world.notices) == 1
    assert sync_world.notices[0]["body"].startswith(f"{winner.LOST_FOLDER_FILES} files were removed")


# -- a pull lands only over the copy the merge judged ---------------------------------------------


V4 = b"a second save, made while the merge ran"


def _kept_or_there(world, m, data) -> bool:
    return m.holds(REL) == data or any(kept == data for _p, _r, kept in world.binned())


async def test_a_merges_pull_leaves_a_save_made_after_its_look(sync_world, monkeypatch):
    """The plan judged the copy both held and the merge looked once more. A save
    lands as the pull gets the pair's lock: nothing lands over it, and the
    computer's copy is there or in the Recover bin."""
    import contextlib

    from core.remote.sync import push
    real = push.pair
    done: list[str] = []

    @contextlib.asynccontextmanager
    async def pair(machine_id, agent_slug, rel_path, *, wait=None, kind=push.PUSHING):
        async with real(machine_id, agent_slug, rel_path, wait=wait, kind=kind) as got:
            if got is not None and kind == push.PULLING and rel_path == REL and not done:
                sync_world.write(REL, V2)
                done.append(rel_path)
            yield got

    monkeypatch.setattr(push, "pair", pair)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V3, age=0)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert done == [REL] and sync_world.holds(REL) == V2 and _kept_or_there(sync_world, m, V3)


async def test_a_merges_pull_leaves_a_save_made_while_the_loser_was_kept(sync_world, monkeypatch):
    """Both changed and the computer's copy wins: the platform's goes to the
    Recover bin first. A second save while it is copied stays, and the computer's
    copy is there or in the bin."""
    real = keep.keep_platform_copy
    done: list[str] = []

    async def keep_then_a_save(agent_slug, rel_path, reason, **kw):
        copy = await real(agent_slug, rel_path, reason, **kw)
        if rel_path == REL and not done:
            sync_world.write(REL, V4)
            done.append(reason)
        return copy

    monkeypatch.setattr(keep, "keep_platform_copy", keep_then_a_save)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1, author="bob")
    sync_world.write(REL, V2, age=300)
    m.put(REL, V3, age=0)
    await sync_world.merge(m, username="alice")
    await sync_world.quiet()
    assert done and sync_world.holds(REL) == V4 and _kept_or_there(sync_world, m, V3)
