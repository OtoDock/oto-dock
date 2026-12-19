"""A folder whose disk is not mounted on a computer, as the platform reads what the
computer's program says of it: a save or a delete it refuses there (``rejected``
``unmounted``), and a manifest that names the folder alone (``skipped``
``unmounted``). Nothing under such a folder syncs, in either direction, until it
is back, and nothing is deleted on either side.

Most cases play the program's answers here, frame by frame, so each order is the
test's own. The last one runs the program's own unmounted set on the rig.
"""

import asyncio
import json
import os
import time
from types import SimpleNamespace

import pytest

from core import file_hash
from core.remote import machine_push_lane, remote_file_cache, remote_file_flow
from core.remote.sync import merge, push, told, winner
from storage import remote_store
from storage.files import file_tombstones_store, sync_state_store
from tests.remote.sync_rig import (
    AGENT,
    MACHINE,
    forget_what_a_restart_forgets,
    sha,
    until,
)

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"
ARCHIVE = "workspace/archive"
FILES = [f"{ARCHIVE}/n{n}.md" for n in range(3)]
REL = FILES[0]
OUTSIDE = "workspace/notes.md"


def _under(rel: str, folder: str) -> bool:
    return not folder or rel == folder or rel.startswith(folder + "/")


async def _paired(world, files=FILES, *, data=V1):
    m = await world.machine()
    world.hold("s-1")
    for rel in files:
        world.in_step(m, rel, data)
    return m


def _away(m, monkeypatch, folder: str = ARCHIVE):
    """The disk of ``folder`` leaves the machine: its mount point stands empty, a
    push or a delete under it is refused ``unmounted``, a stat or a pull under it
    is answered ``unmounted``, and the machine's list names the folder alone.
    Returns what brings the disk back with its files: what was written into the
    empty mount point meanwhile is under the disk then."""
    held = {rel: data for rel, data in m.tree().items() if _under(rel, folder)}
    for rel in held:
        m.remove(rel)
    heard, send = m._heard, m.enqueue_send

    def refusing(msg) -> bool:
        if msg.get("type") == "file_push" and _under(msg.get("path", ""), folder):
            m.frames.append(msg)
            if msg.get("command_id"):
                m._track(m.enqueue_send({"type": "ack", "command_id": msg["command_id"], "status": "rejected",
                                         "reason": "unmounted", "error": "its folder is not mounted"}))
            return True
        if msg.get("type") in ("file_stat", "file_pull") and _under(msg.get("path", ""), folder):
            m.frames.append(msg)
            answer = {"error": "its folder is not mounted", "reason": "unmounted", "folder": folder}
            if msg["type"] == "file_stat":
                answer.update(type="ack", command_id=msg.get("command_id"), status="error")
            else:
                answer.update(type="file_content", request_id=msg.get("request_id"), path=msg["path"])
            m._track(m.enqueue_send(answer))
            return True
        return heard(msg)

    async def listing(msg):
        if msg.get("type") == "file_manifest":
            files = [e for e in msg["files"] if not _under(e.get("path", ""), folder)]
            if msg.get("page") == 0:
                files.insert(0, {"path": folder, "skipped": "unmounted", "dir": True})
            msg = {**msg, "files": files}
        await send(msg)

    monkeypatch.setattr(m, "_heard", refusing)
    monkeypatch.setattr(m, "enqueue_send", listing)

    def back() -> None:
        monkeypatch.setattr(m, "_heard", heard)
        monkeypatch.setattr(m, "enqueue_send", send)
        for rel in m.tree():
            if _under(rel, folder):
                m.remove(rel)
        for rel, data in held.items():
            m.put(rel, data)

    return back


#: ``renameat2``'s flag that trades two names in one step (Linux).
_RENAME_EXCHANGE = 2


def _exchange(a, b) -> None:
    """``a`` and ``b`` trade places in one step."""
    from services.infra import safe_fs
    fa, fb = os.open(a.parent, os.O_RDONLY | os.O_DIRECTORY), os.open(b.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert safe_fs._libc_renameat2(fa, a.name, fb, b.name, _RENAME_EXCHANGE), "renameat2 cannot trade two names"
    finally:
        os.close(fa)
        os.close(fb)


def _disk(m, monkeypatch, tmp_path, folder: str = ARCHIVE):
    """The program's own unmounted set, its devices played as the program's tests
    play them (``satellite/tests/test_sync_mounts.py``): ``folder`` stands on a disk
    of its own, which holds files alone. Returns what takes the disk away and what
    brings it back with its files.

    The disk is the folder itself, and its device goes with it. Taking it away
    trades it for the empty folder beneath in one step, as an unmount is one step
    for the walk on the program's own thread: a walk reads the disk with its files,
    or the empty folder with none, never one's device with the other's names. What
    was written into the empty mount point meanwhile lies beneath the disk, hidden,
    once it is back."""
    from satellite.transport import sync_mounts
    point = m.path(folder)
    point.mkdir(parents=True, exist_ok=True)
    disk = os.stat(point)
    beneath = tmp_path / "beneath-the-disk"
    beneath.mkdir()

    def device(path, st):
        return 99 if (st.st_dev, st.st_ino) == (disk.st_dev, disk.st_ino) else st.st_dev

    monkeypatch.setattr(sync_mounts, "_device", device)
    monkeypatch.setattr(sync_mounts, "_bind_mounts", frozenset)
    sync_mounts.keep_notes_in(tmp_path / "sync-mounts")
    sync_mounts.forget()
    return SimpleNamespace(away=lambda: _exchange(point, beneath), back=lambda: _exchange(point, beneath))


def _removed(m, monkeypatch, folder: str = ARCHIVE) -> None:
    """The person removed the mount point of ``folder`` there: its files are gone,
    and the machine's list names the folder ``lost`` until a file lands under it again."""
    for rel in [r for r in m.tree() if _under(r, folder)]:
        m.remove(rel)
    send = m.enqueue_send

    async def listing(msg):
        if (msg.get("type") == "file_manifest" and msg.get("page") == 0
                and not any(_under(rel, folder) for rel in m.tree())):
            msg = {**msg, "files": [{"path": folder, "skipped": "lost", "dir": True}, *msg["files"]]}
        await send(msg)

    monkeypatch.setattr(m, "enqueue_send", listing)


def _left(rel: str = REL):
    return remote_file_cache.left_entry(MACHINE, AGENT, rel)


def _pulls(m, rel: str = REL) -> list[dict]:
    return [f for f in m.frames if f.get("type") == "file_pull" and f.get("path") == rel]


# -- a save and a delete the computer refuses ------------------------------------------------------


async def test_a_save_under_a_folder_that_is_not_mounted_waits_for_it_and_tells_nobody(sync_world, monkeypatch):
    """The save is left for the merge after the folder is back: a later save sends
    nothing meanwhile, no notice of a save goes out (the folder's own says it), and
    the save is kept should the copy there win then. The folder back, the merge
    pushes it and pulls nothing over it."""
    m = await _paired(sync_world)
    back = _away(m, monkeypatch)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert len(m.pushes(REL)) == 1 and m.holds(REL) is None
    assert _left() is not None and _left().why == remote_file_cache.UNMOUNTED
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert len(m.pushes(REL)) == 1
    assert remote_file_flow.missed_save(MACHINE, AGENT, REL, platform_hash=sha(V3),
                                        base_hash=sha(V1)) == winner.REFUSED
    monkeypatch.setattr(told, "TELL_AFTER_S", 0.0)
    await push.sweep(sync_world.cm)
    await sync_world.quiet()
    assert len(sync_world.notices) == len(_mount_notices(sync_world)) == 1 and len(m.pushes(REL)) == 1
    back()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V3 and sync_world.base(REL) == sha(V3)
    assert _left() is None and not _pulls(m)


@pytest.mark.parametrize("first", ["the delete alone", "a save, then the delete"])
async def test_a_delete_under_a_folder_that_is_not_mounted_keeps_its_base(sync_world, monkeypatch, first):
    """Nothing is removed there and nothing is asked of the copy there: the base
    stays, and the merge after the folder is back takes the copy by the delete."""
    m = await _paired(sync_world)
    back = _away(m, monkeypatch)
    if first == "a save, then the delete":
        await sync_world.save(REL, V2)
        await sync_world.quiet()
        assert _left().why == remote_file_cache.UNMOUNTED
    outcomes = []
    send_delete = push.send_delete

    async def recorded(*args, **kwargs):
        outcomes.append(await send_delete(*args, **kwargs))
        return outcomes[-1]

    monkeypatch.setattr(push, "send_delete", recorded)
    await sync_world.delete(REL)
    await sync_world.quiet()
    assert outcomes == [push.Outcome.UNMOUNTED] and sync_world.base(REL) == sha(V1)
    assert not [f for f in m.frames if f.get("type") == "file_stat" and f.get("path") == REL]
    back()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.holds(REL) is None and sync_world.base(REL) is None


@pytest.mark.parametrize("why", [remote_file_cache.REFUSED, remote_file_cache.THIRD, remote_file_cache.UNREAD,
                                 remote_file_cache.UNJUDGED])
async def test_a_path_left_for_another_reason_is_not_mounted_once_its_folder_is_away(sync_world, monkeypatch, why):
    """Whatever it was left for, and whatever its last compare said: its folder
    away, a dashboard delete asks nothing of the empty mount point and keeps its
    base for the merge after the folder is back."""
    m = await _paired(sync_world)
    sync_world.write(REL, V2)
    entry = remote_file_cache.leave(MACHINE, AGENT, REL, why, person="sub-alice")
    entry.verdict, entry.stat = remote_file_cache.THIRD, {"exists": True, "size": len(V1), "mtime_ns": 1}
    _away(m, monkeypatch)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    await sync_world.delete(REL)
    await sync_world.quiet()
    assert sync_world.base(REL) == sha(V1)
    assert not [f for f in m.frames if f.get("type") == "file_stat" and f.get("path") == REL]
    assert (_left().why, _left().verdict) == (remote_file_cache.UNMOUNTED, "")



async def test_a_path_left_there_stays_left_while_its_folder_is_away_and_is_compared_once_it_is_back(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """Left for a copy there that nobody compared yet, with nothing new here: the
    merge while the disk is away keeps it left, as not mounted, and the round
    brings the computer's copy here once the disk is back."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.put(REL, V3)
    m.begin("s-1")
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED, person="sub-alice")
    disk.away()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert _left().why == remote_file_cache.UNMOUNTED
    disk.back()
    await m.scan("s-1")
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    await _round(sync_world)
    assert sync_world.holds(REL) == m.holds(REL) == V3 and _left() is None


async def test_a_path_left_as_not_mounted_and_left_again_takes_that_reason_and_its_age(sync_world):
    """Its folder is back: the copy there refused the save (or could not be read),
    and it is told by that reason, from then."""
    entry = remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNMOUNTED)
    entry.made -= told.TELL_AFTER_S
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    assert _left().why == remote_file_cache.REFUSED and time.monotonic() - _left().made < told.TELL_AFTER_S
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNREAD)
    assert _left().why == remote_file_cache.REFUSED


async def _round(world) -> None:
    """The idle round of left paths, run once, its pauses passed."""
    for left in remote_file_cache._merge_left.values():
        for entry in left.values():
            entry.retry_at = 0.0
    await push.sweep(world.cm)
    await world.quiet()


@pytest.mark.parametrize("first", ["a save", "a delete"])
async def test_a_path_left_as_not_mounted_is_asked_at_each_round_and_goes_once_the_disk_is_back(
        sync_world, monkeypatch, tmp_path, program_mounts, first):
    """A session open there, and no merge run by hand: the round asks the computer,
    which answers that the folder is away, and nothing goes. The disk back, the
    next round finds it there, and the merge the pair is owed then brings the
    save or the delete there. Nothing is pulled over the save."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    await m.scan("s-1")
    if first == "a save":
        await sync_world.save(REL, V2)
    else:
        await sync_world.delete(REL)
    await sync_world.quiet()
    sent = [f for f in m.frames if f.get("type") == "file_push" and f.get("path") == REL]
    for _ in range(2):
        await _round(sync_world)
    # As below: the refusal is recorded once the computer's answer is read.
    await until(lambda: _left() is not None)
    assert _left().why == remote_file_cache.UNMOUNTED and m.pushes(REL) == sent
    assert [f for f in m.frames if f.get("type") == "file_stat" and f.get("path") == REL]
    disk.back()
    await m.scan("s-1")
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)    # the pair's minute has passed
    await _round(sync_world)
    want = V2 if first == "a save" else None
    assert m.holds(REL) == sync_world.holds(REL) == want and sync_world.base(REL) == (want and sha(want))
    assert _left() is None and [m.holds(rel) for rel in FILES[1:]] == [V1] * 2
    assert not _pulls(m) or first == "a delete"


async def test_a_delete_refused_after_the_folders_notice_is_left_for_the_round(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The folder told already, a refused delete owes no merge: it is left there
    itself, so the round asks for it and brings it there once the disk is back."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    assert await sync_world.merge(m)
    assert len(_mount_notices(sync_world)) == 1
    await sync_world.delete(REL)
    await sync_world.quiet()
    assert _left().why == remote_file_cache.UNMOUNTED
    disk.back()
    await m.scan("s-1")
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    await _round(sync_world)
    assert m.holds(REL) is None and sync_world.base(REL) is None and _left() is None


@pytest.mark.parametrize("platform", ["up", "restarted"])
async def test_an_emptied_disk_filled_by_saves_and_replugged_mid_walk_keeps_every_copy(
        sync_world, monkeypatch, tmp_path, program_mounts, platform):
    """The person emptied a disk the computer knew, so its note holds no names.
    Saves fill it with no walk between, an hour later it is pulled and plugged
    in again while the next list's walk stands between its listing of the empty
    mount point and its look. No copy goes to the Recover bin, and the next
    merge, after a restart of the platform too, deletes nothing on the disk."""
    from core.remote.sync import landing
    from satellite.transport import file_sync
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    for _ in range(2):
        assert await sync_world.merge(m)
        await sync_world.quiet()
    for rel in FILES:
        m.remove(rel)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    for rel in FILES:
        await sync_world.save(rel, V2)
        await sync_world.quiet()
        an_hour_ago = time.time() - 3600
        os.utime(m.path(rel), (an_hour_ago, an_hour_ago))
    # The first versions the person's emptying deleted are in the bin already.
    binned = sync_world.binned()
    disk.away()
    real, replugged = file_sync._folder_refused, []

    def refused(root, rel):
        if rel == ARCHIVE and not replugged:
            replugged.append(rel)
            disk.back()
        return real(root, rel)

    monkeypatch.setattr(file_sync, "_folder_refused", refused)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert replugged == [ARCHIVE]
    assert [sync_world.holds(rel) for rel in FILES] == [V2] * 3 and sync_world.binned() == binned
    if platform == "restarted":
        landing._removed.clear()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [m.holds(rel) for rel in FILES] == [V2] * 3 and [sync_world.holds(rel) for rel in FILES] == [V2] * 3


async def test_the_agents_whole_folder_away_tells_and_settles_with_no_fingerprint(sync_world, monkeypatch):
    """The agent's whole folder is away: the program reports no fingerprint, and
    the idle round merges nothing by one. A save refused there brings the folder's
    notice at once, and the round's question brings the save there once the disk
    is back."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    back = _away(m, monkeypatch, "")
    assert not m.conn.agent_fingerprints
    await sync_world.save(OUTSIDE, V2)
    await sync_world.quiet()
    assert _mount_notices(sync_world) == [merge.mount_notice("", 4, "studio-pc")[1]]
    await sync_world.layer.run_idle_fingerprint_sweep()
    await sync_world.quiet()
    assert m.holds(OUTSIDE) is None and _left(OUTSIDE).why == remote_file_cache.UNMOUNTED
    back()
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    await sync_world.layer.run_idle_fingerprint_sweep()
    await sync_world.quiet()
    assert m.holds(OUTSIDE) == sync_world.holds(OUTSIDE) == V2 and _left(OUTSIDE) is None
    assert [m.holds(rel) for rel in FILES] == [V1] * 3 and not sync_world.binned()


async def test_a_later_save_of_a_path_left_as_not_mounted_asks_the_computer_first(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """Never answered from the platform's memory of the refusal: the computer is
    asked, before the copy is hashed. The disk away, nothing is hashed or sent.
    The disk back, the next save goes at once, before any round or merge, and lands."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    await m.scan("s-1")
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    # The computer's refusal is recorded once its answer is read: on a loaded
    # box that can be a moment after the lanes are quiet.
    await until(lambda: _left() is not None)
    assert len(m.pushes(REL)) == 1 and _left().why == remote_file_cache.UNMOUNTED
    hashed: list[int] = []

    def hash_fd(fd):
        hashed.append(fd)
        return file_hash.hash_fd(fd)

    monkeypatch.setattr(push, "file_hash", SimpleNamespace(hash_fd=hash_fd))
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert len(m.pushes(REL)) == 1 and not hashed and m.holds(REL) is None
    assert remote_file_flow.missed_save(MACHINE, AGENT, REL, platform_hash=sha(V3), base_hash=sha(V1))
    disk.back()
    await m.scan("s-1")
    await sync_world.save(REL, b"the fourth version")
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == b"the fourth version" and len(m.pushes(REL)) == 2
    assert sync_world.base(REL) == sha(b"the fourth version") and _left() is None and not _pulls(m)


async def test_a_save_refused_as_not_mounted_that_loses_once_the_disk_is_back_is_kept_and_told(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """Kept as a save the computer refused, its author told, though one person is on
    both sides: the disk comes back holding a later edit, made where it was mounted
    meanwhile, and the clocks give it the file."""
    from storage import database
    _named(monkeypatch)
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    await m.scan("s-1")
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    await until(lambda: _left() is not None)
    disk.back()
    m.put(REL, V3, age=-60)
    await asyncio.to_thread(m.program.compute_agent_fingerprints)    # the program's next walk
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    await _round(sync_world)
    assert m.holds(REL) == sync_world.holds(REL) == V3 and _left() is None
    assert sync_world.binned(REL) == [(REL, "conflict", V2)]
    assert [(n["title"], n["target"]) for n in sync_world.notices if n["title"].startswith("Recover")] == [
        ("Recover a file", "sub-alice")]


async def _rounds(world, n: int = 6) -> None:
    """The idle round of left paths, played ``n`` times with its pauses passed, and
    the notices of saves not on a computer read a day on."""
    for _ in range(n):
        for mark in remote_file_cache._platform_ahead.values():
            mark["retry_at"] = 0.0
        await _round(world)
    await told._tell(world.cm, set(world.cm.get_connected_machines()), time.monotonic() + 86_400)
    await world.quiet()


async def test_with_a_session_open_a_folder_away_needs_no_merge_by_hand(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """A session open there and its turns ending, the lane's own steps and no merge
    run by hand: the refused save brings the folder's notice, the disk's return
    brings the save there within a round, a later save is sent, and an edit made
    there afterwards lands here."""
    from storage import database
    _named(monkeypatch)
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    await m.scan("s-1")
    await sync_world.quiet()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    await until(lambda: _left() is not None)
    [frame] = m.pushes(REL)
    assert [(f["status"], f.get("reason")) for f in m.sent
            if f.get("type") == "ack" and f.get("command_id") == frame["command_id"]] == [("rejected", "unmounted")]
    await _rounds(sync_world)
    assert _mount_notices(sync_world) == [merge.mount_notice(ARCHIVE, 3, "studio-pc")[1]]
    assert [n["audience"] for n in sync_world.notices] == ["manager"]
    assert _left().why == remote_file_cache.UNMOUNTED and m.holds(REL) is None
    disk.back()
    await m.scan("s-1")
    await _round(sync_world)
    await until(lambda: m.holds(REL) == V2 and _left() is None)
    assert m.holds(REL) == sync_world.holds(REL) == V2 and _left() is None and not _pulls(m)
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    await until(lambda: m.holds(REL) == V3)
    assert m.holds(REL) == V3 and len(m.pushes(REL)) == 3
    m.put(REL, b"the agent's edit there", age=-60)
    await m.scan("s-1")
    await sync_world.quiet()
    await _rounds(sync_world)
    await until(lambda: sync_world.holds(REL) == b"the agent's edit there")
    assert m.holds(REL) == sync_world.holds(REL) == b"the agent's edit there" and _left() is None
    assert len(sync_world.notices) == len(_mount_notices(sync_world)) == 1 and not sync_world.binned()


@pytest.mark.parametrize(("first", "words"), [
    ("a save", "This file's folder is on a disk that is not connected. It syncs again when the disk is connected."),
    ("a delete", "This file's folder is on a disk that is not connected. The delete goes there when the disk is "
                 "connected."),
], ids=["a save", "a delete"])
async def test_a_transfer_row_under_a_folder_that_is_away_says_what_waits(sync_world, monkeypatch, first, words):
    from core.remote import transfer_registry
    m = await _paired(sync_world)
    _away(m, monkeypatch)
    if first == "a save":
        sync_world.write(REL, V2)
    else:
        sync_world.path(REL).unlink()
    tid = await transfer_registry.begin(AGENT, REL, kind="sync", bytes_total=len(V2), machine_ids=[MACHINE])
    assert tid
    machine_push_lane.mark(MACHINE, AGENT, REL, deleted=first == "a delete", transfer=(tid, len(V2)))
    await sync_world.quiet()
    row = transfer_registry.get(tid).machines[MACHINE]
    assert (row.state, row.error) == ("failed", words)


async def test_a_delete_under_a_folder_that_is_away_waits_for_it_across_a_restart(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The platform restarts while the disk is away: the merge after it leaves the
    delete there again, so the round asks for it, and the delete goes once the disk
    is back, with no merge run by hand."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    await m.scan("s-1")
    await sync_world.delete(REL)
    await sync_world.quiet()
    forget_what_a_restart_forgets()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert _left().why == remote_file_cache.UNMOUNTED and sync_world.base(REL) == sha(V1)
    disk.back()
    await m.scan("s-1")
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    await _round(sync_world)
    assert m.holds(REL) is None and sync_world.base(REL) is None and _left() is None
    assert [m.holds(rel) for rel in FILES[1:]] == [V1] * 2


# -- a manifest that names the folder alone -------------------------------------------------------


@pytest.mark.parametrize("folder", [ARCHIVE, ""], ids=["a folder", "the whole tree"])
async def test_nothing_under_a_folder_that_is_not_mounted_syncs(sync_world, monkeypatch, folder):
    """Every path under it is unknown: nothing is deleted on either side, nothing is
    pushed or pulled. A copy changed here meanwhile waits for the merge after the
    folder is back, its people told by the folder's notice alone. Back, that merge
    sends what changed here, and pulls nothing over it."""
    m = await _paired(sync_world)
    new = f"{ARCHIVE}/new.md"
    sync_world.write(FILES[1], V2)
    sync_world.write(new, V3)
    file_tombstones_store.record(AGENT, FILES[2], time.time(), origin="dashboard")
    sync_world.path(FILES[2]).unlink()
    back = _away(m, monkeypatch, folder)
    m.put(f"{ARCHIVE}/written-there.md", b"the agent wrote this into the empty folder")
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert not [f for f in m.frames if f.get("type") in ("file_push", "file_pull")]
    assert sync_world.holds(FILES[0]) == V1 and sync_world.holds(FILES[1]) == V2
    assert sync_world.holds(new) == V3 and sync_world.holds(FILES[2]) is None
    assert sync_world.holds(f"{ARCHIVE}/written-there.md") is None
    assert [sync_world.base(rel) for rel in FILES] == [sha(V1)] * 3
    assert {rel: _left(rel).why for rel in (FILES[1], new)} == {
        FILES[1]: remote_file_cache.UNMOUNTED, new: remote_file_cache.UNMOUNTED}
    await told._tell(sync_world.cm, {MACHINE}, time.monotonic() + told.TELL_AFTER_S)
    await push.sweep(sync_world.cm)
    await sync_world.quiet()
    assert [n["title"] for n in sync_world.notices] == ["Disk not connected"]
    # The round asked one path of the folder, which the computer answered as away.
    assert not [f for f in m.frames if f.get("type") == "file_push"]
    assert len([f for f in m.frames if f.get("type") == "file_stat"]) == 1
    assert _left(FILES[1]).why == _left(new).why == remote_file_cache.UNMOUNTED
    back()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(FILES[1]) == sync_world.holds(FILES[1]) == V2 and m.holds(new) == V3
    assert m.holds(FILES[2]) is None and m.holds(FILES[0]) == V1
    assert not _pulls(m, FILES[1]) and _left(FILES[1]) is None and _left(new) is None


# -- a mount point the person removed there --------------------------------------------------------


async def test_a_mount_point_removed_there_brings_its_files_there_again(sync_world, monkeypatch):
    """The copies there count as lost: nothing is removed here, their base rows
    end, and the platform's files go there again. One
    whose push fails goes at the next merge, which lists the folder as any other
    once a file landed under it: it is never read as deleted there."""
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    _removed(m, monkeypatch)
    failing, heard, failed = FILES[1], m._heard, []

    def once(msg) -> bool:
        if msg.get("type") == "file_push" and msg.get("path") == failing and not failed:
            failed.append(msg)
            m.frames.append(msg)
            m._track(m.enqueue_send({"type": "ack", "command_id": msg["command_id"], "status": "error",
                                     "error": "no room"}))
            return True
        return heard(msg)

    monkeypatch.setattr(m, "_heard", once)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [sync_world.holds(rel) for rel in FILES] == [V1] * 3 and not sync_world.binned()
    assert [m.holds(rel) for rel in FILES] == [V1, None, V1] and sync_world.base(failing) is None
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [m.holds(rel) for rel in FILES] == [sync_world.holds(rel) for rel in FILES] == [V1] * 3
    assert [sync_world.base(rel) for rel in FILES] == [sha(V1)] * 3 and not sync_world.binned()



@pytest.mark.parametrize("skipped", ["unmounted", "lost"])
async def test_a_folder_skipped_on_a_mac_covers_the_platform_files_of_its_fold(sync_world, monkeypatch, skipped):
    """The Mac holds ``workspace/Archive`` where the platform holds
    ``workspace/archive``: its unmounted or lost entry covers the platform's files
    there. Nothing is read as deleted, and no tombstone is written."""
    _named(monkeypatch)
    m = await sync_world.machine(os_name="darwin", folds=True)
    sync_world.hold("s-1")
    sync_world.in_step(m, OUTSIDE, V1)
    for rel in FILES:
        path = sync_world.write(rel, V1, age=600)
        m.put(rel.replace("/archive/", "/Archive/"), V1)
        sync_state_store.record_one(MACHINE, AGENT, rel, sha(V1), path.stat().st_mtime)
    if skipped == "unmounted":
        _away(m, monkeypatch, "workspace/Archive")
    else:
        _removed(m, monkeypatch, "workspace/Archive")
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [sync_world.holds(rel) for rel in FILES] == [V1] * 3 and not sync_world.binned()
    assert [sync_world.tombstone(rel) for rel in FILES] == [None] * 3
    if skipped == "unmounted":
        assert [sync_world.base(rel) for rel in FILES] == [sha(V1)] * 3
        assert _mount_notices(sync_world) == [merge.mount_notice("workspace/Archive", 3, "studio-pc")[1]]


@pytest.mark.parametrize("top", ["", "/"], ids=["empty", "a slash"])
async def test_a_list_that_names_the_trees_top_lost_ends_no_base_row(sync_world, monkeypatch, top):
    """Read as a folder the computer could not read: every path unknown, nothing
    pushed or deleted, and every base row kept, so a file deleted there is not
    sent there again."""
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    m.remove(OUTSIDE)
    send = m.enqueue_send

    async def listing(msg):
        if msg.get("type") == "file_manifest" and msg.get("page") == 0:
            msg = {**msg, "files": [{"path": top, "skipped": "lost", "dir": True}, *msg["files"]]}
        await send(msg)

    monkeypatch.setattr(m, "enqueue_send", listing)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [sync_world.base(rel) for rel in [*FILES, OUTSIDE]] == [sha(V1)] * 4
    assert m.holds(OUTSIDE) is None and sync_world.holds(OUTSIDE) == V1
    assert not [f for f in m.frames if f.get("type") == "file_push"] and not sync_world.binned()


# -- the folder's notice ------------------------------------------------------------------------------


def _named(monkeypatch, name: str = "studio-pc") -> None:
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda machine_id: {"name": name})


def _mount_notices(world) -> list[str]:
    return [n["body"] for n in world.notices if n["title"] == "Disk not connected"]


@pytest.mark.parametrize(("folder", "words"), [
    (ARCHIVE, "The folder archive on studio-pc is on a disk that is not connected. OtoDock keeps its 3 files. "
              "Sync starts again when the disk is connected."),
    ("", "The agent's folder on studio-pc is on a disk that is not connected. OtoDock keeps its 4 files. "
         "Sync starts again when the disk is connected."),
], ids=["a folder", "the whole tree"])
async def test_the_managers_hear_once_that_a_folder_is_not_mounted(sync_world, monkeypatch, folder, words):
    """Once a folder and a computer, in the notice's sentence, to the agent's managers: not
    again at the next merge, nor after a restart. Told again only after the folder
    was back and left again."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    back = _away(m, monkeypatch, folder)
    assert await sync_world.merge(m)
    assert _mount_notices(sync_world) == [words]
    notice = sync_world.notices[-1]
    assert (notice["scope"], notice["target"], notice["audience"]) == ("agent", AGENT, "manager")
    assert await sync_world.merge(m)
    assert await told._told_files[MACHINE].written(5.0)
    kept = json.loads((told._told_folder() / f"{MACHINE}.json").read_text())
    assert kept == {"names": {}, "mounts": {AGENT: [folder]}}
    forget_what_a_restart_forgets()
    assert await sync_world.merge(m)
    assert _mount_notices(sync_world) == [words]
    back()
    assert await sync_world.merge(m)
    assert _mount_notices(sync_world) == [words]
    _away(m, monkeypatch, folder)
    assert await sync_world.merge(m)
    assert _mount_notices(sync_world) == [words, words]



@pytest.mark.parametrize("first", ["a save", "a delete", "a read"])
async def test_the_first_save_delete_or_read_there_brings_the_folders_notice_at_once(
        sync_world, monkeypatch, tmp_path, program_mounts, first):
    """A session open there, and no merge run by hand: the computer refuses the
    save or the delete, or answers the read, as not mounted, and the pair is
    owed its merge at once. That merge's list names the folder, so its notice goes."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    m.begin("s-1")
    disk.away()
    await m.scan("s-1")
    await sync_world.quiet()
    assert _mount_notices(sync_world) == []
    if first == "a save":
        await sync_world.save(REL, V2)
    elif first == "a delete":
        await sync_world.delete(REL)
    else:
        assert await _read(REL) == V1
    await sync_world.quiet()
    kept = 2 if first == "a delete" else 3
    assert _mount_notices(sync_world) == [merge.mount_notice(ARCHIVE, kept, "studio-pc")[1]]
    assert [sync_world.base(rel) for rel in FILES] == [sha(V1)] * 3
    assert [why for _rel, why, _data in sync_world.binned()] == (["deleted"] if first == "a delete" else [])


@pytest.mark.parametrize("managers", [[], ["sub-bob"]], ids=["bob is no manager", "bob is a manager"])
async def test_the_notice_of_a_folder_in_a_persons_own_tree_reaches_that_person_too(sync_world, monkeypatch,
                                                                                     managers):
    """Bob's folder is told to the agent's managers and to bob, once each."""
    from services.notifications import notification_manager
    from storage import database
    _named(monkeypatch)
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    monkeypatch.setattr(notification_manager, "resolve_targets", lambda *a: list(managers))
    photos = "users/bob/workspace/photos"
    m = await _paired(sync_world, [f"{photos}/a.jpg", f"{photos}/b.jpg", OUTSIDE])
    _away(m, monkeypatch, photos)
    assert await sync_world.merge(m)
    told = [(n["scope"], n["target"], n.get("audience")) for n in sync_world.notices]
    assert told == [("agent", AGENT, "manager")] + ([] if managers else [("user", "sub-bob", None)])
    assert set(_mount_notices(sync_world)) == {merge.mount_notice(photos, 2, "studio-pc")[1]}


async def test_a_folder_told_is_not_told_again_after_the_whole_tree_left_and_came_back(sync_world, monkeypatch):
    """The folder away first, then the agent's whole folder: each is told once. The
    tree back with the folder still away, nothing is told again."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    back = _away(m, monkeypatch)
    assert await sync_world.merge(m)
    back()
    back = _away(m, monkeypatch, "")
    assert await sync_world.merge(m)
    back()
    _away(m, monkeypatch)
    assert await sync_world.merge(m)
    assert _mount_notices(sync_world) == [merge.mount_notice(ARCHIVE, 3, "studio-pc")[1],
                                          merge.mount_notice("", 4, "studio-pc")[1]]


async def test_folders_past_the_bound_of_those_told_are_never_told_at_each_merge(sync_world, monkeypatch):
    """At the bound the next folder is not told, and the folders told are not told
    again at the next merges in its place."""
    _named(monkeypatch)
    monkeypatch.setattr(told, "TOLD_MOUNTS_MAX", 2)
    folders = [f"workspace/disk{n}" for n in range(3)]
    m = await _paired(sync_world, [*(f"{folder}/a.md" for folder in folders), OUTSIDE])
    for folder in folders:
        _away(m, monkeypatch, folder)
    for _ in range(3):
        assert await sync_world.merge(m)
    assert _mount_notices(sync_world) == [merge.mount_notice(folder, 1, "studio-pc")[1] for folder in folders[:2]]


@pytest.mark.parametrize(("count", "words"), [
    (0, "The folder archive on studio-pc is on a disk that is not connected. "
        "Sync starts again when the disk is connected."),
    (1, "The folder archive on studio-pc is on a disk that is not connected. OtoDock keeps its 1 file. "
        "Sync starts again when the disk is connected."),
])
async def test_the_folders_notice_says_what_it_keeps(sync_world, monkeypatch, count, words):
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES[:count], OUTSIDE])
    m.put(f"{ARCHIVE}/there-alone.md", V1)
    _away(m, monkeypatch)
    assert await sync_world.merge(m)
    assert _mount_notices(sync_world) == [words]


# -- the program's own answer --------------------------------------------------------------------


@pytest.fixture
def program_mounts():
    from satellite.transport import sync_mounts
    yield
    sync_mounts.keep_notes_in(None)
    sync_mounts.forget()


async def test_a_save_while_the_disk_is_away_waits_and_stands_after_it_is_back(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The program on the rig knows the folder's disk left: its list names the
    folder alone, the managers hear of it once, and the save is refused there
    (``rejected`` ``unmounted``) and left. Nothing is deleted on either side. The
    disk back, the merge pushes the save and pulls nothing over it."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    disk.away()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert _mount_notices(sync_world) == [
        "The folder archive on studio-pc is on a disk that is not connected. OtoDock keeps its 3 files. "
        "Sync starts again when the disk is connected."]
    assert [sync_world.holds(rel) for rel in FILES] == [V1] * 3
    assert [sync_world.base(rel) for rel in FILES] == [sha(V1)] * 3 and not sync_world.binned()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    [frame] = m.pushes(REL)
    assert [(f["status"], f.get("reason")) for f in m.sent
            if f.get("type") == "ack" and f.get("command_id") == frame["command_id"]] == [("rejected", "unmounted")]
    assert m.holds(REL) is None and _left() is not None and _left().why == remote_file_cache.UNMOUNTED
    disk.back()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert [m.holds(rel) for rel in FILES[1:]] == [V1] * 2 and not _pulls(m)
    assert _left() is None and not sync_world.binned()


async def test_a_restart_while_the_disk_is_away_deletes_nothing_here(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The folder was noted while empty, and the platform's files reached it
    since with no walk between. The disk leaves and the program restarts: its
    list still names the folder alone, so nothing of it is deleted here, and
    the disk back, both sides are in step again."""
    from satellite.transport import sync_mounts
    _named(monkeypatch)
    m = await _paired(sync_world, [OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    for rel in FILES:
        await sync_world.save(rel, V1)
    await sync_world.quiet()
    assert [m.holds(rel) for rel in FILES] == [V1] * 3
    disk.away()
    sync_mounts.forget()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [sync_world.holds(rel) for rel in FILES] == [V1] * 3 and not sync_world.binned()
    assert _mount_notices(sync_world) == [
        "The folder archive on studio-pc is on a disk that is not connected. OtoDock keeps its 3 files. "
        "Sync starts again when the disk is connected."]
    disk.back()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [m.holds(rel) for rel in FILES] == [sync_world.holds(rel) for rel in FILES] == [V1] * 3
    assert not sync_world.binned()


# -- a read under it ---------------------------------------------------------------------------------


async def _read(rel: str = REL) -> bytes | None:
    path = await remote_file_flow.pull_through("s-1", rel)
    return path.read_bytes() if path is not None else None


async def test_a_read_under_a_folder_whose_disk_is_away_pulls_nothing(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The program says the folder is away: the platform's copy is the file, and
    what was written into the empty mount point is never pulled."""
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    written = m.put(f"{ARCHIVE}/written-there.md", b"the agent wrote this into the empty folder")
    await m.scan("s-1")
    await sync_world.quiet()
    assert await _read(REL) == V1
    assert await _read(f"{ARCHIVE}/written-there.md") is None
    assert not _pulls(m, REL) and not _pulls(m, f"{ARCHIVE}/written-there.md") and written.exists()
    assert sync_world.base(REL) == sha(V1) and _left() is None


async def test_a_read_under_a_folder_the_last_merge_listed_as_away_pulls_nothing(sync_world, monkeypatch):
    """The computer does not answer the read's look: the last merge's list says
    the folder is away, and the platform's copy is the file."""
    m = await _paired(sync_world)
    _away(m, monkeypatch)
    assert await sync_world.merge(m)

    async def no_answer(*a, **kw):
        return None

    monkeypatch.setattr(sync_world.cm, "stat_file", no_answer)
    assert await _read(REL) == V1 and not _pulls(m)


async def test_a_read_under_a_folder_told_away_that_is_back_owes_the_merge_that_ends_it(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The disk back and no merge since: the read serves the platform's copy, and
    the merge the pair is owed then ends the folder's mark, so the next read pulls
    the computer's change."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    disk.away()
    assert await sync_world.merge(m)
    disk.back()
    m.put(REL, V2)
    await asyncio.to_thread(m.program.compute_agent_fingerprints)    # the program's next walk
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    assert await _read(REL) == V1 and not _pulls(m)
    await sync_world.quiet()
    assert not told._told_mounts.get(MACHINE)
    m.put(REL, V3)
    assert await _read(REL) == V3


async def test_a_save_under_a_removed_mount_point_before_a_merge_removes_nothing_here(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The person removed the mount point there, a turn's end noted it lost, and a
    save under it lands before any merge read the computer's list. The list still
    names the folder lost once: its other copies are lost there, never deleted,
    and the platform's files go there again."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk.away()
    m.path(ARCHIVE).rmdir()
    await m.scan("s-1")
    await sync_world.quiet()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert m.holds(REL) == V2
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [sync_world.holds(rel) for rel in FILES] == [V2, V1, V1] and not sync_world.binned()
    assert [m.holds(rel) for rel in FILES] == [V2, V1, V1]


async def _removed_mount_point(world, monkeypatch, tmp_path, *, walk_first: bool):
    """The disk is away and the person removed its mount point. ``walk_first``: a
    turn's end there read it lost before anything else."""
    from storage import database
    _named(monkeypatch)
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _paired(world, [*FILES, OUTSIDE])
    disk = _disk(m, monkeypatch, tmp_path)
    assert await world.merge(m)
    await world.quiet()
    m.begin("s-1")
    disk.away()
    m.path(ARCHIVE).rmdir()
    if walk_first:
        await m.scan("s-1")
        await world.quiet()
    return m, disk


async def _connected_again(world, m, disk, username: str | None = None) -> None:
    """The disk connected again at the same place, with the copies it held."""
    disk.back()
    await m.scan("s-1")
    await world.quiet()
    assert await world.merge(m, username=username)
    await world.quiet()


@pytest.mark.parametrize("whose", ["alice's own computer", "a computer many share"])
@pytest.mark.parametrize("walk_first", [False, True], ids=["no walk before the save", "a walk before the save"])
async def test_a_save_after_a_mount_point_was_removed_stands_when_its_disk_is_connected_again(
        sync_world, monkeypatch, tmp_path, program_mounts, walk_first, whose):
    """The disk away, its mount point removed, a save, then the disk connected
    again at that place: the save is the newer and stands on both sides, and
    the disk's older copy is kept in the Recover bin. Its person is told when
    the computer says who it is: on a computer many share nobody is, and the
    agent's managers hear of it."""
    m, disk = await _removed_mount_point(sync_world, monkeypatch, tmp_path, walk_first=walk_first)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    own = whose == "alice's own computer"
    await _connected_again(sync_world, m, disk, username="alice" if own else None)
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert (REL, "conflict", V1) in sync_world.binned(REL)
    assert [sync_world.holds(rel) for rel in FILES[1:]] == [m.holds(rel) for rel in FILES[1:]] == [V1, V1]
    await sync_world.told()
    heard = [n["target"] for n in sync_world.notices if n["title"] != "Disk not connected"]
    assert heard == (["sub-alice"] if own else [AGENT])


async def test_a_file_made_after_a_mount_point_was_removed_stays_when_its_disk_is_connected_again(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """A file made in OtoDock as the first push after the removal, before any
    walk: it is on both sides once the disk is connected again, and nothing of
    it is in the Recover bin."""
    new = f"{ARCHIVE}/made-since.md"
    m, disk = await _removed_mount_point(sync_world, monkeypatch, tmp_path, walk_first=False)
    await sync_world.save(new, V3)
    await sync_world.quiet()
    await _connected_again(sync_world, m, disk)
    assert sync_world.holds(new) == m.holds(new) == V3 and not sync_world.binned(new)


async def test_an_empty_disk_connected_over_a_synced_folder_removes_nothing_here(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """A new disk with nothing on it, mounted over a folder whose files synced:
    nothing is removed here, and the files go to the new disk."""
    _named(monkeypatch)
    m = await _paired(sync_world, [*FILES, OUTSIDE])
    assert await sync_world.merge(m)
    m.begin("s-1")
    disk = _disk(m, monkeypatch, tmp_path)
    for rel in FILES:
        m.remove(rel)
    await m.scan("s-1")
    await sync_world.quiet()
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert [sync_world.holds(rel) for rel in FILES] == [m.holds(rel) for rel in FILES] == [V1] * 3
    assert not sync_world.binned()
    assert disk is not None


@pytest.mark.parametrize("walk", [True, False], ids=["a turn's end before the read", "no walk before the read"])
async def test_a_read_after_the_disk_is_back_and_before_any_merge_serves_the_save(
        sync_world, monkeypatch, tmp_path, program_mounts, walk):
    """The mount point removed, a turn's end, a save into the folder made again,
    and the disk connected again with a session open. A read of the saved file
    before any merge serves the save and pulls nothing. The merge it owes
    compares the two with no base: the save stands on both sides, and the
    disk's older copy is kept."""
    m, disk = await _removed_mount_point(sync_world, monkeypatch, tmp_path, walk_first=True)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    disk.back()
    if walk:
        await m.scan("s-1")
        await sync_world.quiet()
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    assert await _read(REL) == V2 and not _pulls(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert (REL, "conflict", V1) in sync_world.binned(REL)


@pytest.mark.parametrize("walk", [True, False], ids=["a turn's end before the read", "no walk before the read"])
async def test_a_read_whose_stat_got_no_answer_serves_the_save_and_owes_the_merge(
        sync_world, monkeypatch, tmp_path, program_mounts, walk):
    """The order above, and the read's look at the computer gets no answer
    while its pull is answered. The pull says it is a read, so the program
    answers it as it answers the look: the read serves the save and pulls no
    byte, and the merge it owes keeps the save on both sides and the disk's
    older copy in the Recover bin."""
    m, disk = await _removed_mount_point(sync_world, monkeypatch, tmp_path, walk_first=True)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    disk.back()
    if walk:
        await m.scan("s-1")
        await sync_world.quiet()
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)

    async def no_answer(*a, **kw):
        return None

    with monkeypatch.context() as looked:
        looked.setattr(sync_world.cm, "stat_file", no_answer)
        assert await _read(REL) == V2
    assert [f.get("read") for f in _pulls(m)] == [True]
    assert sync_world.base(REL) == sha(V2)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert (REL, "conflict", V1) in sync_world.binned(REL)


async def test_a_read_under_a_mount_point_no_walk_noted_serves_the_save(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The removal read by a list and named, the save seen by a walk so the
    folder's lost mark ends, then the disk connected again and a read before
    any walk: the computer answers the read's look as for a disk away, for a
    mount point no walk has noted. The read serves the save and pulls no byte,
    and the merge it owes keeps the save on both sides and the disk's older
    copy in the Recover bin."""
    from satellite.transport import sync_mounts
    m, disk = await _removed_mount_point(sync_world, monkeypatch, tmp_path, walk_first=True)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_mounts.tree_of(m.path("")).lost == set()
    disk.back()
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    assert await _read(REL) == V2 and not _pulls(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert (REL, "conflict", V1) in sync_world.binned(REL)


async def test_a_disk_connected_again_between_the_reads_look_and_its_pull_replaces_nothing(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The order above, the agent there writes the file into the folder made
    again, and the disk is connected again after the computer answered the
    read's look with that copy and before the read's pull. The pull says it
    is a read, so the program judges it as it judges a look: it sends no byte
    of the disk's older copy. The read serves the save, and the merge it owes
    keeps the save on both sides and the disk's older copy in the Recover
    bin."""
    m, disk = await _removed_mount_point(sync_world, monkeypatch, tmp_path, walk_first=True)
    assert await sync_world.merge(m)
    await sync_world.quiet()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    await m.scan("s-1")
    await sync_world.quiet()
    m.put(REL, V3)
    monkeypatch.setattr(machine_push_lane, "SETTLE_EVERY_S", 0.0)
    looked = sync_world.cm.stat_file

    async def answered_then_back(*a, **kw):
        said = await looked(*a, **kw)
        disk.back()
        return said

    with monkeypatch.context() as patched:
        patched.setattr(sync_world.cm, "stat_file", answered_then_back)
        assert await _read(REL) == V2
    assert [f.get("read") for f in _pulls(m)] == [True]
    assert sync_world.base(REL) == sha(V2)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert (REL, "conflict", V1) in sync_world.binned(REL)


async def test_a_list_that_did_not_arrive_ends_nothing_and_the_merge_keeps_the_older_copy(
        sync_world, monkeypatch, tmp_path, program_mounts):
    """The mount point removed, a save into the folder made again, the disk
    connected again with a session open, and a turn's end there. A list is
    made and never reaches the platform, and the next turn's end reports
    nothing under the folder. The merge compares the two with no base: the
    save stands on both sides and the disk's older copy is kept. It owes one
    more merge at once, whose request says the platform acted on the folder,
    and the folder's lost mark ends with it."""
    from satellite.transport import file_sync as program_sync
    m, disk = await _removed_mount_point(sync_world, monkeypatch, tmp_path, walk_first=True)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    disk.back()
    await m.scan("s-1")
    await sync_world.quiet()
    made = await asyncio.to_thread(program_sync.compute_manifest, m.path(""), report_skipped=True,
                                   listing="never-arrived")
    assert [e["path"] for e in made if e.get("skipped") == "lost"] == [ARCHIVE]
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == m.holds(REL) == V2
    assert (REL, "conflict", V1) in sync_world.binned(REL)
    asked = [f["lost_read"] for f in m.frames if f.get("type") == "request_manifest"]
    assert asked[-1]["folders"] == [ARCHIVE] and asked[-1]["list"] != "never-arrived"
    after = await asyncio.to_thread(program_sync.compute_manifest, m.path(""), report_skipped=True, listing="after")
    assert not [e for e in after if e.get("skipped") == "lost"]

