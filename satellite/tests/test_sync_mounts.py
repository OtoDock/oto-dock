"""A folder whose disk is not mounted: nothing under it syncs, in either
direction, and nothing is read as deleted. Devices are played: a folder the
test names stands on the device it gives, with everything under it, its
mount point holds the file system identity it gives (none: none tells), and
a restart of the program is its memory forgotten (``sync_mounts.forget``)."""

import asyncio
import base64
import hashlib
import json
import os
import shutil
import threading
from types import SimpleNamespace

import pytest

from satellite.config import SatelliteConfig
from satellite.sessions.session_manager import SessionManager
from satellite.transport import file_sync, sync_mounts

AGENT = "a1"
MNT = "workspace/archive"
# The reading of ``/proc/self/mountinfo``, which the fixture plays as empty.
_READ_MOUNTINFO = sync_mounts._bind_mounts
FILES = ("one.md", "two.md", "three.md", "four.md")


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _WS:
    def __init__(self):
        self.sent = []

    async def enqueue_send(self, msg):
        self.sent.append(msg)


@pytest.fixture
def disk(tmp_path, monkeypatch):
    agents = tmp_path / "agents"
    agent = agents / AGENT
    (agent / "workspace").mkdir(parents=True)
    (agent / "workspace" / "notes.md").write_bytes(b"notes")
    devs: dict[str, int] = {}
    ids: dict[str, str] = {}

    def device(path, st):
        path = os.path.abspath(path)
        at = max((k for k in devs if path == k or path.startswith(k + "/")), key=len, default=None)
        return st.st_dev if at is None else devs[at]

    monkeypatch.setattr(sync_mounts, "_device", device)
    monkeypatch.setattr(sync_mounts, "_identity", lambda path, binds: ids.get(os.path.abspath(path)))
    monkeypatch.setattr(sync_mounts, "_bind_mounts", dict)
    sync_mounts.keep_notes_in(tmp_path / "notes")
    sync_mounts.forget()

    def mount(rel=MNT, dev=99, names=FILES, ident=None, listed=True):
        path = agent / rel
        path.mkdir(parents=True, exist_ok=True)
        for name in names:
            (path / name).write_bytes(name.encode())
        devs[str(path)] = dev
        if ident:
            ids[str(path)] = ident
        if listed:
            # A mount point seen for the first time is listed lost once: a list
            # names it, and the next walk with its files knows it as any mount.
            file_sync.compute_manifest(agent, report_skipped=True)

    def unmount(rel=MNT):
        # The disk leaves: the folder is there on the disk above, empty.
        path = agent / rel
        del devs[str(path)]
        ids.pop(str(path), None)
        shutil.rmtree(path)
        path.mkdir()

    def manager():
        config = SatelliteConfig(machine_id="m", machine_secret="s", platform_url="ws://localhost:1/v1/satellite",
                                 agents_dir=agents, mcps_dir=tmp_path / "mcps")
        return SessionManager(config)

    yield SimpleNamespace(agent=agent, agents=agents, devs=devs, mount=mount, unmount=unmount,
                          notes=tmp_path / "notes", manager=manager)
    sync_mounts.keep_notes_in(None)
    sync_mounts.forget()


def _listed(agent, **asked) -> dict:
    return {e["path"]: e.get("skipped") for e in file_sync.compute_manifest(agent, report_skipped=True, **asked)}


async def _pushed(disk, frame) -> dict:
    ws = _WS()
    await disk.manager().file_push({"type": "file_push", "agent_slug": AGENT, "command_id": "c", **frame}, ws)
    return ws.sent[-1]


def _write(rel, data=b"new") -> dict:
    return {"path": rel, "action": "write", "content_b64": base64.b64encode(data).decode(), "hash": _sha(data)}


# -- the set ------------------------------------------------------------------------------------


def test_the_note_holds_the_agent_folder_always_and_each_mount_point(disk):
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    note = json.loads((disk.notes / f"{AGENT}.json").read_text())
    assert note["agent"]["names"] == ["workspace"] and not note["agent"]["mount"]
    assert note["mounts"] == {MNT: {"dev": 99, "names": sorted(FILES)}}
    assert note["above"]["path"]


def test_no_note_is_written_until_the_program_says_where(disk):
    sync_mounts.keep_notes_in(None)
    sync_mounts.forget()
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    assert not disk.notes.exists()


def test_a_tree_walked_before_the_notes_folder_is_named_reads_the_note_once_it_is(disk):
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    note = disk.notes / f"{AGENT}.json"
    kept = note.read_text()
    disk.unmount()
    sync_mounts.keep_notes_in(None)
    file_sync.snapshot_agent_dir(disk.agent)
    walked_before = sync_mounts.tree_of(disk.agent)
    sync_mounts.keep_notes_in(disk.notes)
    walked_before.mounts["workspace/other"] = {"dev": 1, "names": []}
    walked_before.save()
    assert note.read_text() == kept
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    assert MNT in json.loads(note.read_text())["mounts"]


def _lose(path, loss):
    """What a crash or a hand leaves of a note."""
    text = path.read_text()
    if loss == "removed":
        path.unlink()
    else:
        path.write_text({"empty": "", "cut short": text[: len(text) // 2], "not json": "{"}[loss])


@pytest.mark.parametrize("loss", ["empty", "cut short", "not json", "removed"])
def test_a_note_lost_while_a_disk_is_away_is_read_from_its_kept_copy(disk, loss):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    assert f"{MNT}/one.md" in baseline
    _lose(disk.notes / f"{AGENT}.json", loss)
    sync_mounts.forget()
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    listed = _listed(disk.agent)
    assert listed[MNT] == sync_mounts.UNMOUNTED and not [p for p in listed if p.startswith(MNT + "/")]
    assert MNT in json.loads((disk.notes / f"{AGENT}.json").read_text())["mounts"]


@pytest.mark.parametrize("version", [0, 2])
def test_a_note_of_another_version_is_read_by_the_keys_it_shares(disk, version):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    for name in (f"{AGENT}.json", f"{AGENT}.json.kept"):
        note = disk.notes / name
        note.write_text(json.dumps({**json.loads(note.read_text()), "version": version}))
    sync_mounts.forget()
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED


@pytest.mark.parametrize("left", ["missing", "empty"])
def test_the_agents_folders_disk_away_after_a_note_left_unreadable_reports_no_delete(disk, left):
    disk.devs[str(disk.agents)] = 55
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    assert baseline
    (disk.notes / f"{AGENT}.json").write_text("")
    sync_mounts.forget()
    del disk.devs[str(disk.agents)]
    shutil.rmtree(disk.agent)
    if left == "empty":
        disk.agent.mkdir()
    assert file_sync.detect_changes(disk.agent, baseline) == [] and baseline
    assert file_sync.compute_manifest(disk.agent, report_skipped=True) == [
        {"path": "", "skipped": sync_mounts.UNMOUNTED, "dir": True}]


def test_a_note_neither_copy_of_which_can_be_read_reports_no_delete_and_is_kept(disk):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    for name in (f"{AGENT}.json", f"{AGENT}.json.kept"):
        (disk.notes / name).write_text("{")
    sync_mounts.forget()
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == [] and f"{MNT}/one.md" in baseline
    assert _listed(disk.agent) == {"": sync_mounts.UNMOUNTED}
    assert sorted(p.read_text() for p in disk.notes.iterdir()) == ["{", "{"]


def test_the_note_is_fsynced_before_its_rename_and_its_folder_after(disk, monkeypatch):
    calls = []
    real_fsync, real_rename = os.fsync, os.rename

    def fsync(fd):
        calls.append(("fsync", os.path.basename(os.readlink(f"/proc/self/fd/{fd}"))))
        return real_fsync(fd)

    def rename(src, dst, **kw):
        calls.append(("rename", os.path.basename(dst)))
        return real_rename(src, dst, **kw)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "rename", rename)
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    named = [(what, name if what == "rename" or name == "notes" else "the temp") for what, name in calls]
    one_save = [("fsync", "the temp"), ("rename", f"{AGENT}.json"), ("fsync", "notes"),
                ("fsync", "the temp"), ("rename", f"{AGENT}.json.kept"), ("fsync", "notes")]
    assert named and named == one_save * (len(named) // len(one_save))


@pytest.mark.parametrize("when", ["between two walks", "before the start"])
def test_a_mount_taken_away_is_unmounted_and_its_files_are_never_deleted(disk, when):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    assert f"{MNT}/one.md" in baseline
    if when == "before the start":
        sync_mounts.forget()
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert f"{MNT}/one.md" in baseline
    listed = _listed(disk.agent)
    assert listed[MNT] == sync_mounts.UNMOUNTED and not [p for p in listed if p.startswith(MNT + "/")]
    assert sync_mounts.unmounted_above(disk.agent, f"{MNT}/one.md") == MNT


@pytest.mark.parametrize("when", ["between two walks", "before the start"])
def test_a_mount_noted_empty_and_filled_since_is_known_by_its_mount_alone(disk, when):
    """Noted while empty, then filled by the platform's pushes with no walk
    between: its note holds no names. Taken away, it is unmounted and none of
    its files is reported deleted, also after a restart. Back on its device, it
    is there again."""
    disk.mount(names=())
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    for name in FILES:
        (disk.agent / MNT / name).write_bytes(name.encode())
        baseline[f"{MNT}/{name}"] = _sha(name.encode())
    if when == "before the start":
        sync_mounts.forget()
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    listed = _listed(disk.agent)
    assert listed[MNT] == sync_mounts.UNMOUNTED and not [p for p in listed if p.startswith(MNT + "/")]
    disk.mount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert sorted(p for p in _listed(disk.agent) if p.startswith(MNT + "/")) == sorted(f"{MNT}/{n}" for n in FILES)


def test_a_file_written_into_the_empty_mount_point_stays_and_is_not_reported(disk):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    (disk.agent / MNT / "agents-own.md").write_bytes(b"written while away")
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    assert (disk.agent / MNT / "agents-own.md").read_bytes() == b"written while away"


@pytest.mark.parametrize(("back", "returns"), [(FILES[:2], True), (FILES[:1], False)])
def test_a_folder_returns_with_half_the_names_it_had(disk, back, returns):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    disk.mount(names=back)
    changes = file_sync.detect_changes(disk.agent, baseline)
    if returns:
        assert sorted(c["path"] for c in changes) == sorted(f"{MNT}/{n}" for n in FILES if n not in back)
        assert all(c["action"] == "delete" for c in changes) and MNT not in _listed(disk.agent)
    else:
        assert changes == [] and _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED


def test_another_disk_at_the_mount_point_is_no_return(disk):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    file_sync.snapshot_agent_dir(disk.agent)
    disk.mount(dev=77, names=("another.md", "disk.md"))
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED


@pytest.mark.parametrize("when", ["in one run", "after a restart"])
def test_another_disk_on_the_same_device_number_is_no_return(disk, when):
    """Another disk mounted on the same device node takes the same device
    number. Its file system is another one: none of the first disk's files
    is reported deleted, between two walks too."""
    disk.mount(ident="fs:a1:/")
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    if when == "after a restart":
        sync_mounts.forget()
    disk.mount(dev=99, names=("b1.md", "b2.md"), ident="fs:b2:/", listed=False)
    assert sync_mounts.away_now(disk.agent, f"{MNT}/b1.md") == MNT
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    assert MNT in sync_mounts.tree_of(disk.agent).away


@pytest.mark.parametrize("filled", [True, False], ids=["filled by pushes since", "still empty"])
def test_a_share_noted_empty_is_back_by_its_name_under_another_device_number(disk, filled):
    """A network share takes a new device number at each mount: one noted
    while empty is known by its source, also after a restart."""
    share = "source:nfs server:/export"
    disk.mount(names=(), ident=share)
    file_sync.snapshot_agent_dir(disk.agent)
    names = FILES if filled else ()
    for name in names:
        (disk.agent / MNT / name).write_bytes(name.encode())
    sync_mounts.forget()
    disk.unmount()
    disk.mount(dev=77, names=names, ident=share)
    listed = _listed(disk.agent)
    # Back, not away: a share that stayed empty since it was first seen is
    # still listed lost, until a file is under it.
    assert listed.get(MNT) == (None if filled else sync_mounts.LOST)
    assert sorted(p for p in listed if p.startswith(MNT + "/")) == sorted(f"{MNT}/{n}" for n in names)
    assert sync_mounts.unmounted_above(disk.agent, f"{MNT}/x.md") is None


@pytest.mark.parametrize(("ident", "what", "back"), [
    ("fs:a1:/", "emptied", True), ("fs:a1:/", "its names moved into two folders", True),
    ("source:nfs server:/export", "emptied", False),
    ("source:nfs server:/export", "its names moved into two folders", True),
])
def test_a_mount_changed_while_the_program_was_off_is_back_by_its_file_system(disk, ident, what, back):
    """The disk never left; while the program was not running the person
    deleted its files or moved them into folders. A file system known as
    the one noted is back whatever its names. A share known by its name
    alone that lists nothing is no return (an empty export)."""
    disk.mount(ident=ident)
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    sync_mounts.forget()
    if what == "emptied":
        for name in FILES:
            (disk.agent / MNT / name).unlink()
    else:
        for i, name in enumerate(FILES):
            (disk.agent / MNT / f"part{i % 2}").mkdir(exist_ok=True)
            (disk.agent / MNT / name).rename(disk.agent / MNT / f"part{i % 2}" / name)
    deletes = sorted(c["path"] for c in file_sync.detect_changes(disk.agent, baseline) if c["action"] == "delete")
    if back:
        assert deletes == sorted(f"{MNT}/{n}" for n in FILES) and MNT not in _listed(disk.agent)
    else:
        assert deletes == [] and _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED


def test_a_folder_of_many_names_keeps_names_spread_over_its_list(disk):
    """Past ``NAMES`` names a folder keeps names spread over its sorted list:
    one whose oldest half went while the program was down is still known."""
    names = tuple(f"f{i:03}.md" for i in range(2 * sync_mounts.NAMES))
    disk.mount(names=names)
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    assert len(json.loads((disk.notes / f"{AGENT}.json").read_text())["mounts"][MNT]["names"]) == sync_mounts.NAMES
    sync_mounts.forget()
    for name in names[: sync_mounts.NAMES]:
        (disk.agent / MNT / name).unlink()
    deletes = [c["path"] for c in file_sync.detect_changes(disk.agent, baseline) if c["action"] == "delete"]
    assert sorted(deletes) == sorted(f"{MNT}/{n}" for n in names[: sync_mounts.NAMES])


@pytest.mark.parametrize(("fsid", "source", "ident"), [
    (0x8283096E, ("/", "ext4", "/dev/sdb1"), "fs:8283096e:/"),
    (0x8283096E, ("/projects", "ext4", "/dev/sdb1"), "fs:8283096e:/projects"),
    (2049, ("/", "vfat", "/dev/sdb1"), None),
    (0, ("/", "nfs4", "server:/export"), "source:nfs4 server:/export"),
    (0, ("/", "fuse.sshfs", "me@host:/data"), "source:fuse.sshfs me@host:/data"),
    (0, None, None),
], ids=["a file system's id", "a bind of a folder of it", "the device number", "a share", "a FUSE mount",
        "nothing tells"])
def test_a_mount_points_identity_is_its_file_systems_id_else_a_shares_source(monkeypatch, tmp_path, fsid, source,
                                                                             ident):
    binds = {} if source is None else {os.path.realpath(tmp_path): source}
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_fsid=fsid))
    monkeypatch.setattr(os, "stat", lambda path, **kw: SimpleNamespace(st_dev=2049))
    assert sync_mounts._identity(str(tmp_path), binds) == ident


@pytest.mark.parametrize("then", ["no mount point", "another disk's mount point"])
def test_a_mount_gone_inside_one_walk_reports_nothing(disk, monkeypatch, then):
    """The walk saw the disk and none of its files; it left before the scan
    reported a delete, and the folder is no mount point now or one of
    another device: the scan's second look finds it away."""
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    for name in FILES:
        (disk.agent / MNT / name).unlink()
    real = file_sync.snapshot_agent_dir

    def leaves_after_the_walk(agent_dir):
        out = real(agent_dir)
        if then == "no mount point":
            del disk.devs[str(disk.agent / MNT)]
        else:
            disk.devs[str(disk.agent / MNT)] = 77
        return out

    monkeypatch.setattr(file_sync, "snapshot_agent_dir", leaves_after_the_walk)
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert f"{MNT}/one.md" in baseline


def _between_listing_and_look(monkeypatch, then) -> list[str]:
    """``then`` runs when the walk has listed the mount point and is about to
    look at the folder itself: the order of a disk that leaves or comes back
    while a busy program walks. Returns what the walk listed there."""
    real, listed = file_sync._folder_refused, []

    def refused(root, rel):
        if rel == MNT and not listed:
            listed.append(rel)
            then()
        return real(root, rel)

    monkeypatch.setattr(file_sync, "_folder_refused", refused)
    return listed


@pytest.mark.parametrize("walk", ["the scan", "the list"])
def test_a_disk_that_leaves_between_the_walks_listing_and_its_look_stays_a_disk_away(disk, monkeypatch, walk):
    """The walk listed the mount point's files, then the disk left before it
    looked at the folder: the folder is judged by what it holds after that
    look, so it is away, its note stays, and none of its files is reported
    deleted, at that walk or the next."""
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    seen = _between_listing_and_look(monkeypatch, disk.unmount)
    if walk == "the scan":
        assert file_sync.detect_changes(disk.agent, baseline) == []
    else:
        listed = _listed(disk.agent)
        assert listed[MNT] == sync_mounts.UNMOUNTED and not [p for p in listed if p.startswith(MNT + "/")]
    assert seen == [MNT] and MNT in sync_mounts.tree_of(disk.agent).mounts
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    assert f"{MNT}/one.md" in baseline


def test_a_disk_that_leaves_between_the_walks_listing_and_its_look_over_half_its_names_lists_none_of_them(
        disk, monkeypatch):
    """The mount point beneath the disk holds copies of half its names. The walk
    listed the disk, then the disk left before the look: the folder passes the
    names rule, but it does not hold what the walk listed, so that list names
    it away and none of the disk's files it can no longer read."""
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)

    def leaves_over_copies():
        disk.unmount()
        for name in FILES[:2]:
            (disk.agent / MNT / name).write_bytes(b"a copy beneath the disk")

    seen = _between_listing_and_look(monkeypatch, leaves_over_copies)
    listed = _listed(disk.agent)
    assert seen == [MNT] and listed[MNT] == sync_mounts.UNMOUNTED
    assert not [p for p in listed if p.startswith(MNT + "/")]


_SHARE = "source:nfs srv:/archive"


@pytest.mark.parametrize(("order", "ident", "dev"), [
    ("seen away", None, 99), ("seen away", "fs:7", 99),
    ("a restart", None, 99), ("a restart", "fs:7", 99), ("a restart", _SHARE, 99),
    ("a replug", None, 98), ("a replug", None, 99), ("a replug", "fs:7", 98), ("a replug", "fs:7", 99),
])
def test_a_disk_that_comes_back_between_the_walks_listing_and_its_look_is_back_at_the_next_walk(
        disk, monkeypatch, order, ident, dev):
    """The walk listed the empty mount point, then the disk came back before
    it looked at the folder: that list names the folder away, never empty, and
    the next walk lists the disk's files. It holds whether the program saw the
    disk away, forgot that in a restart, or never saw it go (pulled and plugged
    in again between two walks, on the same device number or a new one), and
    whatever the disk's file system id or a share's source says."""
    disk.mount(ident=ident)
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    if order == "seen away":
        assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    elif order == "a restart":
        sync_mounts.forget()
    seen = _between_listing_and_look(monkeypatch, lambda: disk.mount(dev=dev, ident=ident, listed=False))
    listed = _listed(disk.agent)
    assert seen == [MNT] and listed[MNT] == sync_mounts.UNMOUNTED
    assert not [p for p in listed if p.startswith(MNT + "/")]
    listed = _listed(disk.agent)
    assert MNT not in listed and sorted(p for p in listed if p.startswith(MNT + "/")) == sorted(
        f"{MNT}/{n}" for n in FILES)
    assert file_sync.detect_changes(disk.agent, baseline) == []


def test_a_disk_that_stays_is_listed_once_a_walk(disk, monkeypatch):
    """A disk that stays is judged by the walk's own listing: no walk lists it
    a second time. An empty disk noted with no names is listed a second time
    at each walk, and one seen away once more at each walk until it is back."""
    disk.mount()
    disk.mount("workspace/empty", dev=98, names=())
    file_sync.snapshot_agent_dir(disk.agent)
    real, again = sync_mounts._names, []

    def names(path):
        again.append(os.path.relpath(path, disk.agent))
        return real(path)

    monkeypatch.setattr(sync_mounts, "_names", names)
    for _ in range(2):
        assert MNT not in _listed(disk.agent)
    assert again == ["workspace/empty", "workspace/empty"]
    again.clear()
    disk.unmount()
    for _ in range(2):
        assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    assert again.count(MNT) == 2


@pytest.mark.parametrize("ident", [None, "fs:7"])
def test_a_name_landing_between_the_two_listings_of_the_first_walk_after_a_start_keeps_the_disk_away_for_that_walk(
        disk, monkeypatch, ident):
    """At the first walk after a start the program knows the disk from its note
    alone, so the walk lists it twice. A name that lands between the two keeps
    it away for that walk, and the next walk reads it there with that name."""
    disk.mount(ident=ident)
    file_sync.snapshot_agent_dir(disk.agent)
    sync_mounts.forget()
    seen = _between_listing_and_look(monkeypatch, lambda: (disk.agent / MNT / "late.md").write_bytes(b"late"))
    listed = _listed(disk.agent)
    assert seen == [MNT] and listed[MNT] == sync_mounts.UNMOUNTED
    assert not [p for p in listed if p.startswith(MNT + "/")]
    listed = _listed(disk.agent)
    assert MNT not in listed and sorted(p for p in listed if p.startswith(MNT + "/")) == sorted(
        f"{MNT}/{n}" for n in (*FILES, "late.md"))


def test_a_listing_with_names_of_a_disk_noted_with_no_names_is_not_doubted(disk, monkeypatch):
    """A disk noted with no names doubts an empty listing alone: filled since,
    its listing with names is read once and taken, and the disk is there."""
    disk.mount(names=())
    file_sync.snapshot_agent_dir(disk.agent)
    for name in FILES:
        (disk.agent / MNT / name).write_bytes(name.encode())
    real, again = sync_mounts._names, []

    def names(path):
        again.append(os.path.relpath(path, disk.agent))
        return real(path)

    monkeypatch.setattr(sync_mounts, "_names", names)
    listed = _listed(disk.agent)
    assert MNT not in listed and sorted(p for p in listed if p.startswith(MNT + "/")) == sorted(
        f"{MNT}/{n}" for n in FILES)
    assert MNT not in again


_REGENERATED = ("new0.md", "new1.md", "new2.md", "new3.md")
_AFTER = {"quiet": FILES, "names changed under half": (*FILES[:3], "five.md"),
          "names regenerated": _REGENERATED, "empty, noted with no names": (),
          "filled since noted with no names": FILES}


def _as_before(state, ident, content):
    """How the code before 2.1's change of this rule (4dcb2a20d) read each
    stable disk, at two walks: what its list says of the folder, and the names
    under it. A mount point seen while empty is listed lost until a file lands
    under it. A disk with no file system id whose names were all replaced reads
    as another disk, so after a restart, or once it was seen away, it is no
    return: away, though connected."""
    if content == "empty, noted with no names":
        return [("lost", [])] * 2
    if state != "known" and ident is None and content == "names regenerated":
        return [(sync_mounts.UNMOUNTED, [])] * 2
    return [(None, sorted(_AFTER[content]))] * 2


@pytest.mark.parametrize("content", list(_AFTER))
@pytest.mark.parametrize("ident", [None, "fs:7", _SHARE])
@pytest.mark.parametrize("state", ["known", "after a restart", "seen away then back"])
def test_a_disk_that_stays_connected_reads_as_it_did_before_the_walks_listing_was_doubted(disk, state, ident, content):
    """A disk that stays connected, quiet or changed between two walks, known,
    after a restart, or seen away and back for a whole walk: two walks read it
    as the code before the doubt of a walk's listing did (``_as_before``)."""
    noted_empty = content in ("empty, noted with no names", "filled since noted with no names")
    disk.mount(ident=ident, names=() if noted_empty else FILES)
    file_sync.snapshot_agent_dir(disk.agent)
    path = disk.agent / MNT
    if state == "seen away then back":
        disk.unmount()
        assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
        disk.mount(ident=ident, names=_AFTER[content], listed=False)
    else:
        for old in path.iterdir():
            old.unlink()
        for name in _AFTER[content]:
            (path / name).write_bytes(name.encode())
        if state == "after a restart":
            sync_mounts.forget()
    walks = []
    for _ in range(2):
        listed = _listed(disk.agent)
        walks.append((listed.get(MNT), sorted(p.rsplit("/", 1)[1] for p in listed if p.startswith(MNT + "/"))))
    assert walks == _as_before(state, ident, content)


@pytest.mark.parametrize("ident", [None, "fs:7"])
def test_a_busy_disk_whose_names_were_all_replaced_is_there_at_every_walk(disk, monkeypatch, ident):
    """The disk never left. Every name of its folder was replaced since the
    last walk (a clean build, an extract), and a file landed between the next
    walk's listing and its look: that walk and five quiet ones read it there."""
    disk.mount(ident=ident)
    file_sync.snapshot_agent_dir(disk.agent)
    path = disk.agent / MNT
    for old in path.iterdir():
        old.unlink()
    for name in _REGENERATED:
        (path / name).write_bytes(b"built")
    seen = _between_listing_and_look(monkeypatch, lambda: (path / "late.md").write_bytes(b"late"))
    for walk in range(6):
        listed = _listed(disk.agent)
        assert MNT not in listed, walk
        under = sorted(p.rsplit("/", 1)[1] for p in listed if p.startswith(MNT + "/"))
        # The first walk listed the folder before the file landed.
        assert under == sorted(_REGENERATED if walk == 0 else (*_REGENERATED, "late.md")), walk
    assert seen == [MNT]


@pytest.mark.parametrize("dev", [99, 98])
@pytest.mark.parametrize("seen_away", [False, True], ids=["a replug no walk saw", "seen away"])
@pytest.mark.parametrize("noted_empty", ["emptied after it was known", "empty at first sight"])
def test_a_disk_noted_with_no_names_and_filled_since_is_away_when_replugged_mid_walk(
        disk, monkeypatch, noted_empty, seen_away, dev):
    """A disk whose note holds no names (emptied by the person after it was
    known, or noted while empty), then filled by pushes with no walk between.
    It is pulled and plugged in again while a walk stands between its listing
    of the empty mount point and its look: that list names it away, never empty.
    The next one lists its files on the device it was noted on. On another
    device it stays away: a disk with no names to go by comes back only as a
    mount point of the device it was noted on, as before."""
    if noted_empty == "empty at first sight":
        disk.mount(names=())
    else:
        disk.mount()
        file_sync.snapshot_agent_dir(disk.agent)
        for name in FILES:
            (disk.agent / MNT / name).unlink()
        _listed(disk.agent)
    assert sync_mounts.tree_of(disk.agent).mounts[MNT]["names"] == []
    for name in FILES:
        (disk.agent / MNT / name).write_bytes(name.encode())
    disk.unmount()
    if seen_away:
        assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    seen = _between_listing_and_look(monkeypatch, lambda: disk.mount(dev=dev, listed=False))
    listed = _listed(disk.agent)
    assert seen == [MNT] and listed[MNT] == sync_mounts.UNMOUNTED
    assert not [p for p in listed if p.startswith(MNT + "/")]
    listed = _listed(disk.agent)
    if dev == 99:
        assert sorted(p for p in listed if p.startswith(MNT + "/")) == sorted(f"{MNT}/{n}" for n in FILES)
    else:
        assert listed[MNT] == sync_mounts.UNMOUNTED


def test_a_disk_noted_with_no_names_seen_away_over_a_file_made_meanwhile_is_away_when_replugged_mid_walk(
        disk, monkeypatch):
    """Seen away, its empty mount point took a file of the agent's own. The
    disk, noted with no names and filled since, comes back while a walk stands
    between its listing of that file and its look: the listing is not empty,
    but the folder was seen away, so that list names it away and none of the
    files it no longer holds."""
    disk.mount(names=())
    for name in FILES:
        (disk.agent / MNT / name).write_bytes(name.encode())
    disk.unmount()
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    (disk.agent / MNT / "agents-own.md").write_bytes(b"written while away")
    seen = _between_listing_and_look(monkeypatch, lambda: disk.mount(listed=False))
    listed = _listed(disk.agent)
    assert seen == [MNT] and listed[MNT] == sync_mounts.UNMOUNTED
    assert not [p for p in listed if p.startswith(MNT + "/")]


@pytest.mark.asyncio
async def test_a_dead_mount_that_cannot_be_looked_at_takes_no_push_and_is_listed_away(disk, monkeypatch):
    """A network or FUSE mount whose server went answers every look with
    ``ENOTCONN``: it is away, never a folder to write into or list empty."""
    import errno
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    dead, real = str(disk.agent / MNT), os.lstat

    def lstat(path, *a, **kw):
        if os.fspath(path) == dead:
            raise OSError(errno.ENOTCONN, "Transport endpoint is not connected", dead)
        return real(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    assert sync_mounts.away_now(disk.agent, f"{MNT}/one.md") == MNT
    ack = await _pushed(disk, _write(f"{MNT}/one.md", b"the save"))
    assert (ack["status"], ack.get("reason")) == ("rejected", sync_mounts.UNMOUNTED)
    assert file_sync.detect_changes(disk.agent, baseline) == [] and f"{MNT}/one.md" in baseline
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED


def test_a_mount_noted_empty_and_filled_since_is_no_return_as_another_disk(disk):
    """Noted while empty, filled by pushes with no walk between, taken away:
    another disk mounted there, on another device, is no return."""
    disk.mount(names=())
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    for name in ("one.md", "two.md"):
        (disk.agent / MNT / name).write_bytes(name.encode())
        baseline[f"{MNT}/{name}"] = _sha(name.encode())
    disk.unmount()
    file_sync.snapshot_agent_dir(disk.agent)
    disk.mount(dev=77, names=("other.md",))
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED


def test_an_agent_folder_that_is_its_own_mount_point_away_and_empty_is_unmounted_whole(disk):
    disk.devs[str(disk.agent)] = 55
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    assert baseline and json.loads((disk.notes / f"{AGENT}.json").read_text())["agent"]["mount"]
    sync_mounts.forget()
    del disk.devs[str(disk.agent)]
    shutil.rmtree(disk.agent)
    disk.agent.mkdir()
    assert file_sync.detect_changes(disk.agent, baseline) == [] and baseline
    assert _listed(disk.agent) == {"": sync_mounts.UNMOUNTED}


@pytest.mark.parametrize("left", ["missing", "empty", "the program wrote users/alice there",
                                  "the program wrote workspace there"])
def test_the_agents_folders_disk_away_is_unmounted_whole(disk, left):
    disk.devs[str(disk.agents)] = 55
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    assert baseline
    del disk.devs[str(disk.agents)]
    shutil.rmtree(disk.agent)
    if left != "missing":
        disk.agent.mkdir()
    if left.startswith("the program wrote"):
        made = disk.agent / left.split()[3] / "started.txt"
        made.parent.mkdir(parents=True)
        made.write_text("x")
    assert file_sync.detect_changes(disk.agent, baseline) == [] and baseline
    assert file_sync.compute_manifest(disk.agent, report_skipped=True) == [
        {"path": "", "skipped": sync_mounts.UNMOUNTED, "dir": True}]
    assert sync_mounts.unmounted_above(disk.agent, "workspace/anything.md") == ""
    sync_mounts.forget()
    assert file_sync.detect_changes(disk.agent, baseline) == [] and baseline
    assert json.loads((disk.notes / f"{AGENT}.json").read_text())["above"]["path"] == os.path.realpath(disk.agents)


def test_a_bind_mounted_agents_folder_away_and_made_again_with_other_names_is_unmounted(disk, monkeypatch):
    """The agents folder is a bind mount of the device it stands on: its
    device tells nothing, and the folder made again on the disk above lists
    other names than were noted."""
    monkeypatch.setattr(sync_mounts, "_bind_mounts", lambda: {os.path.realpath(disk.agents): ("/", "ext4", "x")})
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    monkeypatch.setattr(sync_mounts, "_bind_mounts", dict)
    shutil.rmtree(disk.agent)
    (disk.agent / "users" / "alice").mkdir(parents=True)
    (disk.agent / "users" / "alice" / "started.txt").write_text("x")
    assert file_sync.detect_changes(disk.agent, baseline) == [] and baseline
    assert _listed(disk.agent) == {"": sync_mounts.UNMOUNTED}


def test_a_mass_delete_on_a_disk_that_stayed_is_followed(disk):
    disk.devs[str(disk.agents)] = 55
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    for name in FILES:
        (disk.agent / MNT / name).unlink()
    (disk.agent / "workspace" / "notes.md").unlink()
    changes = file_sync.detect_changes(disk.agent, baseline)
    assert sorted(c["path"] for c in changes) == sorted([*(f"{MNT}/{n}" for n in FILES), "workspace/notes.md"])
    assert all(c["action"] == "delete" for c in changes)
    shutil.rmtree(disk.agent / "workspace")
    assert file_sync.detect_changes(disk.agent, baseline) == [] and baseline == {}


def test_a_mount_point_the_person_removed_is_lost_until_a_file_lands(disk):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    (disk.agent / MNT).rmdir()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert not [p for p in baseline if p.startswith(MNT + "/")]
    assert _listed(disk.agent)[MNT] == sync_mounts.LOST
    assert sync_mounts.unmounted_above(disk.agent, f"{MNT}/one.md") is None
    (disk.agent / MNT).mkdir()
    (disk.agent / MNT / "one.md").write_bytes(b"came again")
    listed = _listed(disk.agent)
    assert listed[f"{MNT}/one.md"] is None and MNT not in listed


@pytest.mark.parametrize("when", ["in one run", "after a restart"])
@pytest.mark.asyncio
async def test_a_push_under_a_removed_mount_point_before_a_list_named_it_keeps_it_lost(disk, when):
    """The person removed the mount point and a scan noted it lost. A save
    under it lands before any list told the platform: the next list still
    names the folder lost, so the platform ends its copies there by that
    list, and only the list after it names the folder as any folder."""
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    (disk.agent / MNT).rmdir()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    ack = await _pushed(disk, _write(f"{MNT}/n1.md"))
    assert ack["status"] == "ok", ack
    if when == "after a restart":
        sync_mounts.forget()
    file_sync.snapshot_agent_dir(disk.agent)
    listed = _listed(disk.agent)
    assert listed[MNT] == sync_mounts.LOST and listed[f"{MNT}/n1.md"] is None
    if when == "after a restart":
        sync_mounts.forget()
    listed = _listed(disk.agent)
    assert MNT not in listed and listed[f"{MNT}/n1.md"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True], ids=["in one run", "after a restart"])
async def test_a_push_after_a_mount_point_was_removed_and_before_any_walk_is_refused(disk, restart):
    """The disk is away and the person removed its mount point, with no walk
    since: a push under it is refused and makes nothing on the disk above,
    and the next walk reads the folder lost."""
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    (disk.agent / MNT).rmdir()
    if restart:
        sync_mounts.forget()
    ack = await _pushed(disk, _write(f"{MNT}/one.md", b"a newer save"))
    assert (ack["status"], ack["reason"]) == ("rejected", sync_mounts.UNMOUNTED)
    assert not (disk.agent / MNT).exists()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent).get(MNT) == sync_mounts.LOST


def test_a_mount_point_seen_for_the_first_time_is_listed_lost_once_with_its_files(disk):
    """A disk connected at a folder the agent already used: what it holds is
    no change of the copies the platform has there. The scan reports nothing
    under it, the next list names the folder lost beside its files, and the
    list after it knows the folder as any mount."""
    folder = disk.agent / MNT
    folder.mkdir()
    for name in FILES:
        (folder / name).write_bytes(b"the copy before the disk")
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    shutil.rmtree(folder)
    disk.mount(listed=False)
    assert file_sync.detect_changes(disk.agent, baseline) == []
    listed = _listed(disk.agent)
    assert listed[MNT] == sync_mounts.LOST
    assert sorted(p for p in listed if p.startswith(MNT + "/")) == sorted(f"{MNT}/{n}" for n in FILES)
    listed = _listed(disk.agent)
    assert MNT not in listed and sorted(p for p in listed if p.startswith(MNT + "/")) == sorted(
        f"{MNT}/{n}" for n in FILES)


def test_a_mount_point_seen_for_the_first_time_whose_disk_leaves_is_listed_away_until_back(disk):
    """Seen once, then its disk left before any list: it is listed as a disk
    not connected, never lost, and lost once it is back."""
    disk.mount(listed=False)
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent)[MNT] == sync_mounts.UNMOUNTED
    disk.mount(listed=False)
    assert _listed(disk.agent)[MNT] == sync_mounts.LOST


@pytest.mark.parametrize("names", [("one.md",), ("one.md", "two.md"), ("one.md", "two.md", "three.md")],
                         ids=["one name", "two names", "three names"])
def test_a_name_made_again_in_the_empty_mount_point_keeps_the_folder_away(disk, names):
    """The disk is away and the agent writes a file of a noted name into the
    empty mount point: the folder stays away, whatever few names it had, and
    nothing of it is reported."""
    disk.mount(names=names)
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    (disk.agent / MNT / "one.md").write_bytes(b"written while away")
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert {p: s for p, s in _listed(disk.agent).items() if p.startswith(MNT)} == {MNT: sync_mounts.UNMOUNTED}


@pytest.mark.asyncio
async def test_a_push_while_the_note_is_in_doubt_and_the_disk_is_away_is_refused(disk):
    """Neither copy of the note can be read, and the disk of a mount is away:
    the list names the whole tree away, and a push under the mount is
    refused, with nothing written into the empty mount point."""
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    sync_mounts.forget()
    for name in (f"{AGENT}.json", f"{AGENT}.json.kept"):
        (disk.notes / name).write_text("{")
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent) == {"": sync_mounts.UNMOUNTED}
    ack = await _pushed(disk, _write(f"{MNT}/one.md", b"a newer save"))
    assert (ack["status"], ack["reason"]) == ("rejected", sync_mounts.UNMOUNTED)
    assert not (disk.agent / MNT / "one.md").exists()


def test_an_empty_disk_connected_over_a_synced_folder_deletes_nothing(disk):
    """A new disk with nothing on it, mounted over a folder whose files synced:
    the files are hidden, not gone. No delete is reported, and the list names
    the folder lost, so the platform's files go there again."""
    folder = disk.agent / MNT
    folder.mkdir()
    for name in FILES:
        (folder / name).write_bytes(name.encode())
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    shutil.rmtree(folder)
    disk.mount(names=(), listed=False)
    assert file_sync.detect_changes(disk.agent, baseline) == []
    listed = _listed(disk.agent)
    assert listed[MNT] == sync_mounts.LOST and not [p for p in listed if p.startswith(MNT + "/")]


def _returned(disk) -> dict[str, str]:
    """A mount point removed and read lost, its folder made again with one file
    that a list named, and then the disk connected again at that place with
    its older copies. Returns the session's baseline."""
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    (disk.agent / MNT).rmdir()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    (disk.agent / MNT).mkdir()
    (disk.agent / MNT / "one.md").write_bytes(b"a newer save")
    baseline[f"{MNT}/one.md"] = _sha(b"a newer save")
    assert _listed(disk.agent)[MNT] == sync_mounts.LOST
    file_sync.snapshot_agent_dir(disk.agent)
    assert MNT not in _listed(disk.agent)
    shutil.rmtree(disk.agent / MNT)
    disk.mount(listed=False)
    return baseline


def test_a_stat_under_a_mount_point_seen_first_answers_as_for_a_disk_away(disk):
    """The disk connected again where the platform holds the folder's copies:
    before any walk, and after one that listed the folder lost, a stat there
    answers as for a disk away, so a read through the platform serves its own
    copy. A write is no read, and takes the folder as it is."""
    _returned(disk)
    assert sync_mounts.away_now(disk.agent, f"{MNT}/one.md", read=True) == MNT
    file_sync.snapshot_agent_dir(disk.agent)
    assert sync_mounts.lost_under(disk.agent, f"{MNT}/one.md", unnamed=True)
    assert sync_mounts.away_now(disk.agent, f"{MNT}/one.md", read=True) == MNT
    assert sync_mounts.away_now(disk.agent, f"{MNT}/one.md") is None
    assert sync_mounts.away_now(disk.agent, "workspace/notes.md", read=True) is None


@pytest.mark.parametrize("restart", [False, True], ids=["in one run", "after a restart"])
def test_a_list_that_did_not_arrive_ends_no_lost_mark(disk, restart):
    """The disk connected again where the platform holds the folder's copies,
    and the platform says which list it acted on. A list is made and never
    reaches it, and the program may restart before the next: the scan still
    reports nothing under the folder, a read there still waits, and every
    list names it lost again. The word of a list that named it ends the
    mark: the list made with it knows the folder as any, and a read there is
    answered."""
    baseline = _returned(disk)
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert _listed(disk.agent, listing="first")[MNT] == sync_mounts.LOST
    if restart:
        sync_mounts.forget()
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert sync_mounts.away_now(disk.agent, f"{MNT}/one.md", read=True) == MNT
    assert _listed(disk.agent, listing="second")[MNT] == sync_mounts.LOST
    listed = _listed(disk.agent, listing="third", lost_read=("second", [MNT]))
    assert MNT not in listed and f"{MNT}/one.md" in listed
    assert sync_mounts.away_now(disk.agent, f"{MNT}/one.md", read=True) is None


def test_a_word_of_the_list_before_the_folder_was_lost_again_names_nothing(disk):
    """The platform acted on a list that named a mount point seen for the first
    time. Its disk leaves and the mount point is removed before the word
    comes: the word is of another disk and names nothing, and lists name the
    folder lost until the word of one made since."""
    disk.mount(listed=False)
    assert _listed(disk.agent, listing="first")[MNT] == sync_mounts.LOST
    disk.unmount()
    (disk.agent / MNT).rmdir()
    file_sync.snapshot_agent_dir(disk.agent)
    assert _listed(disk.agent, listing="second", lost_read=("first", [MNT]))[MNT] == sync_mounts.LOST
    (disk.agent / MNT).mkdir()
    (disk.agent / MNT / "one.md").write_bytes(b"pushed there")
    file_sync.snapshot_agent_dir(disk.agent)
    assert _listed(disk.agent, listing="third")[MNT] == sync_mounts.LOST
    assert MNT not in _listed(disk.agent, listing="fourth", lost_read=("third", [MNT]))


@pytest.mark.asyncio
async def test_a_list_asked_with_the_word_names_the_folders_that_wait_for_it(disk):
    """A platform that says which list it acted on gets, in the list's frames,
    the lost folders that still wait for that word. One that says no such
    word gets no such line, and its list names its lost folders at once."""
    disk.mount(listed=False)

    async def asked(command_id, **word):
        ws = _WS()
        await disk.manager().request_manifest({"type": "request_manifest", "agent_slug": AGENT,
                                               "command_id": command_id, "report_skipped": True, **word}, ws)
        return ws.sent[-1]

    assert (await asked("c-1", lost_read={"list": "", "folders": []}))["lost_waiting"] == [MNT]
    assert (await asked("c-2", lost_read={"list": "c-1", "folders": [MNT]}))["lost_waiting"] == []
    disk.unmount()
    disk.mount(dev=98, listed=False)
    older = await asked("c-3")
    assert "lost_waiting" not in older and sync_mounts.waiting(disk.agent) == []


def test_the_platforms_word_is_kept_across_a_restart(disk):
    """The word comes for a folder still lost with no file under it: the note
    keeps it, so after a restart the first file under the folder ends it."""
    disk.mount(names=(), listed=False)
    assert _listed(disk.agent, listing="first")[MNT] == sync_mounts.LOST
    assert sync_mounts.waiting(disk.agent) == [MNT]
    assert _listed(disk.agent, listing="second", lost_read=("first", [MNT]))[MNT] == sync_mounts.LOST
    assert sync_mounts.waiting(disk.agent) == []
    sync_mounts.forget()
    (disk.agent / MNT / "one.md").write_bytes(b"pushed there")
    file_sync.snapshot_agent_dir(disk.agent)
    assert MNT not in sync_mounts.tree_of(disk.agent).lost


@pytest.mark.parametrize("leaves", ["a mount point", "the agents folder"])
def test_a_disk_that_leaves_while_the_manifest_hashes_drops_nothing_of_it_from_the_list(disk, monkeypatch, leaves):
    """The walk listed the mount's folder and its files, then the disk left
    while it hashed them: a file it cannot open then is no file gone, and
    the files it hashed before are not listed beside the folder."""
    if leaves == "the agents folder":
        disk.devs[str(disk.agents)] = 55
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    real, hashed = file_sync._hash_listed, []

    def leaves_at_the_third(root, rel, path, st, cap):
        if rel.startswith(MNT + "/"):
            hashed.append(rel)
            if len(hashed) == 3:
                if leaves == "a mount point":
                    disk.unmount()
                else:
                    del disk.devs[str(disk.agents)]
                    shutil.rmtree(disk.agent)
        return real(root, rel, path, st, cap)

    monkeypatch.setattr(file_sync, "_hash_listed", leaves_at_the_third)
    listed = _listed(disk.agent)
    assert len(hashed) >= 3
    if leaves == "a mount point":
        assert listed[MNT] == sync_mounts.UNMOUNTED and not [p for p in listed if p.startswith(MNT + "/")]
        assert "workspace/notes.md" in listed
    else:
        assert listed == {"": sync_mounts.UNMOUNTED}


def test_a_lost_folder_is_always_one_below_the_trees_top(disk):
    """A note a hand changed names the top, the root or a path that climbs
    out as lost or as a mount point: none of them is ever listed lost."""
    file_sync.snapshot_agent_dir(disk.agent)
    note = disk.notes / f"{AGENT}.json"
    bad = ["", "/", ".", "..", "../a2", "workspace/../..", "workspace//x", "/etc"]
    text = json.loads(note.read_text())
    text["mounts"] = {**{b: {"dev": 1, "names": ["x"]} for b in bad}, **text["mounts"]}
    text["lost"], text["named"] = [*bad, MNT], [*bad, MNT]
    for name in (f"{AGENT}.json", f"{AGENT}.json.kept"):
        (disk.notes / name).write_text(json.dumps(text))
    sync_mounts.forget()
    file_sync.snapshot_agent_dir(disk.agent)
    lost = [path for path, why in _listed(disk.agent).items() if why == sync_mounts.LOST]
    assert lost == [MNT]
    tree = sync_mounts.tree_of(disk.agent)
    assert tree.lost == {MNT} and not set(bad) & set(tree.mounts)


def test_a_bind_mount_of_the_same_device_is_a_mount_point(disk, monkeypatch):
    disk.mount()
    del disk.devs[str(disk.agent / MNT)]
    monkeypatch.setattr(sync_mounts, "_bind_mounts",
                        lambda: {os.path.realpath(disk.agent / MNT): ("/x", "ext4", "/dev/sdb1")})
    file_sync.snapshot_agent_dir(disk.agent)
    assert MNT in json.loads((disk.notes / f"{AGENT}.json").read_text())["mounts"]


def test_mountinfo_paths_are_read_with_their_escapes():
    assert sync_mounts._unescape(r"/mnt/my\040disk\134x") == "/mnt/my disk\\x"


_MOUNTINFO = "\n".join([
    "22 1 253:0 / / rw,relatime shared:1 - ext4 /dev/mapper/vg-root rw",
    "41 22 8:17 / /mnt/my\\040disk rw,relatime shared:9 - ext4 /dev/sdb1 rw",
    "42 22 253:0 /srv/archive /home/me/agents/a1/workspace/archive rw shared:1 - ext4 /dev/mapper/vg-root rw",
    "43 22 0:52 / /mnt/share rw,relatime - nfs4 server:/export rw,vers=4.2",
    "44 43 0:53 / /mnt/share rw,relatime - nfs4 server:/other rw,vers=4.2",
])


def test_mountinfo_is_read_by_mount_point_with_its_root_type_and_source(monkeypatch):
    monkeypatch.setattr(sync_mounts, "_mountinfo", lambda: _MOUNTINFO)
    assert sync_mounts._bind_mounts() == {
        "/": ("/", "ext4", "/dev/mapper/vg-root"),
        "/mnt/my disk": ("/", "ext4", "/dev/sdb1"),
        "/home/me/agents/a1/workspace/archive": ("/srv/archive", "ext4", "/dev/mapper/vg-root"),
        "/mnt/share": ("/", "nfs4", "server:/other"),
    }


def test_a_bind_mount_mountinfo_names_is_a_mount_point(disk, monkeypatch):
    disk.mount()
    del disk.devs[str(disk.agent / MNT)]
    point = os.path.realpath(disk.agent / MNT)
    monkeypatch.setattr(sync_mounts, "_bind_mounts", _READ_MOUNTINFO)
    monkeypatch.setattr(sync_mounts, "_mountinfo", lambda: f"42 22 253:0 /srv/archive {point} rw - ext4 /dev/sda1 rw")
    file_sync.snapshot_agent_dir(disk.agent)
    assert MNT in json.loads((disk.notes / f"{AGENT}.json").read_text())["mounts"]


def test_a_pushs_judge_never_waits_for_a_walk_at_the_disk(disk):
    """A push's first judge reads the set from memory on the loop: a walk that
    holds the tree's lock across its disk calls never holds it."""
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    file_sync.snapshot_agent_dir(disk.agent)
    tree, judged, said = sync_mounts.tree_of(disk.agent), threading.Event(), []

    def judge():
        said.append(sync_mounts.unmounted_above(disk.agent, f"{MNT}/one.md"))
        judged.set()

    with tree.lock:
        thread = threading.Thread(target=judge)
        thread.start()
        assert judged.wait(10)
    thread.join()
    assert said == [MNT]


# -- the program's own writers --------------------------------------------------------------------

_START = {"claude_dir_relative": "users/alice/.claude", "cwd_relative": "users/alice"}


async def _started(disk, how) -> dict:
    ws = _WS()
    msg = {"command_id": "c", "session_id": "s-1", "agent_slug": AGENT, "execution_path": "claude-code-cli",
           "config": dict(_START)}
    manager = disk.manager()
    await (manager.start_session(msg, ws) if how == "a chat" else manager.pty_open(msg, ws))
    return [m for m in ws.sent if m.get("type") == "ack"][-1]


@pytest.mark.parametrize("how", ["a chat", "a terminal"])
@pytest.mark.asyncio
async def test_a_start_while_the_agents_folders_disk_is_away_is_refused_and_makes_nothing(disk, how):
    disk.devs[str(disk.agents)] = 55
    file_sync.snapshot_agent_dir(disk.agent)
    del disk.devs[str(disk.agents)]
    shutil.rmtree(disk.agent)
    ack = await _started(disk, how)
    assert (ack["status"], ack.get("reason"), ack.get("folder"), ack["error"]) == (
        "error", sync_mounts.UNMOUNTED, "", sync_mounts.FOLDER_AWAY)
    assert not disk.agent.exists()


@pytest.mark.asyncio
async def test_a_start_for_one_of_two_people_while_their_users_folders_disk_is_away_keeps_both(disk):
    """``users`` is a mount point holding two people's folders. One person's
    start would make one of its two noted names again, which passes the
    names rule: it is refused, and the other person's files are never read
    as deleted."""
    for name in ("alice", "bob"):
        (disk.agent / "users" / name).mkdir(parents=True)
        (disk.agent / "users" / name / "notes.md").write_text(name)
    disk.devs[str(disk.agent / "users")] = 99
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount("users")
    ack = await _started(disk, "a chat")
    assert (ack["status"], ack.get("reason"), ack.get("folder")) == ("error", sync_mounts.UNMOUNTED, "users")
    assert os.listdir(disk.agent / "users") == []
    assert file_sync.detect_changes(disk.agent, baseline) == [] and "users/bob/notes.md" in baseline
    assert _listed(disk.agent)["users"] == sync_mounts.UNMOUNTED


@pytest.mark.asyncio
async def test_a_sign_in_while_the_agents_folders_disk_is_away_writes_nothing(disk):
    disk.devs[str(disk.agents)] = 55
    file_sync.snapshot_agent_dir(disk.agent)
    del disk.devs[str(disk.agents)]
    shutil.rmtree(disk.agent)
    ws = _WS()
    await disk.manager().credentials_update({
        "command_id": "c", "agent_slug": AGENT, "dir_relative": "users/alice/.claude", "kind": "claude",
        "content": {"claudeAiOauth": {"accessToken": "new"}}}, ws)
    assert (ws.sent[-1]["status"], ws.sent[-1]["error"]) == ("error", sync_mounts.FOLDER_AWAY)
    assert not disk.agent.exists()


def test_a_session_move_while_the_agents_folders_disk_is_away_places_and_removes_nothing(disk):
    from satellite.sessions import session_move as mv
    scope = mv.parse_scope({"engine": "claude-code-cli", "agent_slug": AGENT, "username": "alice",
                            "refs": ["00000000-0000-4000-8000-000000000001"],
                            "move_id": "00000000-0000-4000-8000-000000000002"}, need_move=True)
    disk.devs[str(disk.agents)] = 55
    file_sync.snapshot_agent_dir(disk.agent)
    del disk.devs[str(disk.agents)]
    shutil.rmtree(disk.agent)
    for op in (mv.commit, mv.delete):
        with pytest.raises(mv.MoveRefused, match="not connected"):
            op(disk.agents, scope)
    file_sync.snapshot_agent_dir(disk.agent)
    with pytest.raises(mv.MoveRefused, match="not connected"):
        mv.write_chunk(disk.agents, scope, f".claude/projects/p/{sorted(scope.refs)[0]}.jsonl", b"x",
                       index=0, total=1, digest="", max_file=1024)
    assert not disk.agent.exists()


# -- nothing under it, either way ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nothing_under_an_unmounted_folder_is_listed_or_reported(disk):
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    before = file_sync.compute_fingerprint(disk.agent)
    disk.unmount()
    (disk.agent / MNT / "new.md").write_bytes(b"new")
    snap = file_sync.snapshot_agent_dir(disk.agent)
    assert not [p for p in snap if p.startswith(MNT + "/")] and "workspace/notes.md" in snap
    assert file_sync.compute_fingerprint(disk.agent) != before
    assert file_sync.detect_changes(disk.agent, baseline) == []
    assert [p for p, why in _listed(disk.agent).items() if p.startswith(MNT)] == [MNT]
    for frame in (_write(f"{MNT}/one.md"), _write(f"{MNT}/deeper/new.md"),
                  {"path": f"{MNT}/two.md", "action": "delete"}, {"path": f"{MNT}/sub", "action": "mkdir"}):
        ack = await _pushed(disk, frame)
        assert (ack["status"], ack["reason"], ack["error"]) == (
            "rejected", sync_mounts.UNMOUNTED, sync_mounts.FILE_AWAY), frame
    assert sorted(os.listdir(disk.agent / MNT)) == ["new.md"]
    ack = await _pushed(disk, _write("workspace/notes.md"))
    assert ack["status"] == "ok"
    await asyncio.sleep(0)


def _chunk0(rel, data=b"a chunked save") -> dict:
    return {"path": rel, "action": "write_chunk", "transfer": "0123456789ab", "chunk_index": 0,
            "total_chunks": 2, "content_b64": base64.b64encode(data).decode(), "hash": ""}


@pytest.mark.parametrize("frame", [
    _write(f"{MNT}/one.md", b"the save"), _write(f"{MNT}/deeper/new.md"), _chunk0(f"{MNT}/one.md"),
    {"path": f"{MNT}/two.md", "action": "delete"}, {"path": f"{MNT}/sub", "action": "mkdir"},
], ids=["a write", "a write deeper", "a chunked push", "a delete", "a folder"])
@pytest.mark.asyncio
async def test_a_push_after_the_disk_left_and_before_any_walk_is_refused(disk, frame):
    """The disk left a while ago and no walk ran since (an idle agent): the
    judge's memory says nothing yet, the writer asks the disk again in its
    thread before it makes, stages or removes anything."""
    disk.mount()
    baseline = file_sync.snapshot_agent_dir(disk.agent)
    disk.unmount()
    ack = await _pushed(disk, frame)
    assert (ack["status"], ack.get("reason"), ack["error"]) == (
        "rejected", sync_mounts.UNMOUNTED, sync_mounts.FILE_AWAY), ack
    assert os.listdir(disk.agent / MNT) == []
    assert file_sync.detect_changes(disk.agent, baseline) == [] and f"{MNT}/two.md" in baseline


@pytest.mark.asyncio
async def test_a_disk_that_leaves_after_a_pushs_judge_takes_no_write(disk, monkeypatch):
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    real = sync_mounts.unmounted_above

    def judged_then_gone(agent_dir, rel):
        out = real(agent_dir, rel)
        disk.unmount()
        return out

    monkeypatch.setattr(sync_mounts, "unmounted_above", judged_then_gone)
    ack = await _pushed(disk, _write(f"{MNT}/one.md", b"the save"))
    assert (ack["status"], ack.get("reason")) == ("rejected", sync_mounts.UNMOUNTED)
    assert os.listdir(disk.agent / MNT) == []


@pytest.mark.asyncio
async def test_a_push_after_the_agents_folders_disk_left_and_before_any_walk_makes_nothing(disk):
    disk.devs[str(disk.agents)] = 55
    file_sync.snapshot_agent_dir(disk.agent)
    del disk.devs[str(disk.agents)]
    shutil.rmtree(disk.agent)
    ack = await _pushed(disk, _write("workspace/notes.md"))
    assert (ack["status"], ack["reason"]) == ("rejected", sync_mounts.UNMOUNTED)
    assert not disk.agent.exists()


@pytest.mark.asyncio
async def test_a_push_into_a_tree_whose_disk_is_away_makes_nothing(disk):
    disk.devs[str(disk.agents)] = 55
    file_sync.snapshot_agent_dir(disk.agent)
    del disk.devs[str(disk.agents)]
    shutil.rmtree(disk.agent)
    file_sync.compute_fingerprint(disk.agent)
    ack = await _pushed(disk, _write("workspace/notes.md"))
    assert (ack["status"], ack["reason"]) == ("rejected", sync_mounts.UNMOUNTED)
    assert not disk.agent.exists()


# -- a read under it -----------------------------------------------------------------------------


class _Reads(_WS):
    async def enqueue_bulk(self, msg):
        self.sent.append(msg)
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", [MNT, ""], ids=["a folder", "the whole tree"])
async def test_a_stat_and_a_pull_under_a_folder_that_is_away_answer_unmounted(disk, folder):
    """Neither reads the empty mount point: a stat never says the file is gone,
    and a pull sends no byte of a file written into it. Each answer is a failed
    read to a platform that knows no such reason."""
    rel = f"{MNT}/one.md"
    if folder:
        disk.mount()
        file_sync.snapshot_agent_dir(disk.agent)
        disk.unmount()
        (disk.agent / rel).write_bytes(b"written into the empty mount point")
    else:
        disk.devs[str(disk.agents)] = 55
        file_sync.snapshot_agent_dir(disk.agent)
        del disk.devs[str(disk.agents)]
        shutil.rmtree(disk.agent)
    file_sync.compute_fingerprint(disk.agent)
    manager, ws = disk.manager(), _Reads()
    await manager.file_stat({"type": "file_stat", "command_id": "c", "agent_slug": AGENT, "path": rel}, ws)
    await manager.file_pull({"type": "file_pull", "request_id": "r", "agent_slug": AGENT, "path": rel}, ws)
    stat, pulled = ws.sent
    assert (stat["status"], stat["reason"], stat["folder"]) == ("error", sync_mounts.UNMOUNTED, folder)
    assert "exists" not in stat
    assert pulled["error"] and (pulled["reason"], pulled["folder"]) == (sync_mounts.UNMOUNTED, folder)
    assert "content_b64" not in pulled
    assert stat["error"] == pulled["error"] == sync_mounts.FILE_AWAY
    if folder:
        await manager.file_stat({"type": "file_stat", "command_id": "d", "agent_slug": AGENT,
                                 "path": "workspace/notes.md"}, ws)
        assert (ws.sent[-1]["status"], ws.sent[-1]["exists"]) == ("ok", True)


@pytest.mark.asyncio
async def test_a_stat_and_a_pull_after_the_disk_left_and_before_any_walk_answer_unmounted(disk):
    """The disk leaves after the last walk: a read asks the disk itself, so
    the file written into the empty mount point since is neither stated nor
    sent."""
    rel = f"{MNT}/one.md"
    disk.mount()
    file_sync.snapshot_agent_dir(disk.agent)
    file_sync.compute_fingerprint(disk.agent)
    disk.unmount()
    (disk.agent / rel).write_bytes(b"written into the empty mount point")
    manager, ws = disk.manager(), _Reads()
    await manager.file_stat({"type": "file_stat", "command_id": "c", "agent_slug": AGENT, "path": rel}, ws)
    await manager.file_pull({"type": "file_pull", "request_id": "r", "agent_slug": AGENT, "path": rel}, ws)
    stat, pulled = ws.sent
    assert (stat["status"], stat["reason"], stat["folder"]) == ("error", sync_mounts.UNMOUNTED, MNT)
    assert (pulled["reason"], pulled["folder"]) == (sync_mounts.UNMOUNTED, MNT) and "content_b64" not in pulled


def _pull(rel, **said) -> dict:
    return {"type": "file_pull", "request_id": "r", "agent_slug": AGENT, "path": rel, **said}


@pytest.mark.asyncio
@pytest.mark.parametrize("walked", [False, True], ids=["a mount point no walk noted", "a lost folder not named"])
async def test_a_reads_pull_is_answered_as_its_stat(disk, walked):
    """The disk connected again where the platform holds the folder's copies,
    before the pair's merge: a pull that says it is a read is refused as the
    read's stat is, so the platform serves its own copy and nothing of the
    disk's older copy is sent."""
    rel = f"{MNT}/one.md"
    _returned(disk)
    if walked:
        file_sync.snapshot_agent_dir(disk.agent)
        assert sync_mounts.lost_under(disk.agent, rel, unnamed=True)
    manager, ws = disk.manager(), _Reads()
    await manager.file_stat({"type": "file_stat", "command_id": "c", "agent_slug": AGENT, "path": rel}, ws)
    await manager.file_pull(_pull(rel, read=True), ws)
    stat, pulled = ws.sent
    assert (stat["reason"], stat["folder"]) == (sync_mounts.UNMOUNTED, MNT)
    assert (pulled["reason"], pulled["folder"]) == (sync_mounts.UNMOUNTED, MNT)
    assert "content_b64" not in pulled and pulled["error"] == sync_mounts.FILE_AWAY


@pytest.mark.asyncio
async def test_a_pull_that_says_nothing_is_answered_as_before(disk):
    """The merge that compares the copies of a disk connected again pulls
    there: a pull that does not say it is a read is sent, and a read's pull
    elsewhere in the tree is sent too."""
    rel = f"{MNT}/one.md"
    _returned(disk)
    manager, ws = disk.manager(), _Reads()
    await manager.file_pull(_pull(rel), ws)
    assert any(f.get("content_b64") is not None for f in ws.sent) and not any(f.get("reason") for f in ws.sent)
    ws.sent.clear()
    await manager.file_pull(_pull("workspace/notes.md", read=True), ws)
    assert any(f.get("content_b64") is not None for f in ws.sent) and not any(f.get("reason") for f in ws.sent)
