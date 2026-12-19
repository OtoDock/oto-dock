"""``core.remote.sync.keep``: a copy that is about to go is in the recover bin, or
the answer says why it is not."""

import asyncio

import pytest

import config
from core.remote.sync import keep
from core.remote.sync.keep import Kept, Room
from storage.files import recover_bin_store
from tests.remote.sync_rig import AGENT, REL, sha, until

pytestmark = pytest.mark.asyncio

V1, V2 = b"the first version", b"the second version"


async def _machine_copy(world, m, data, *, rel=REL, size=None, **kw):
    return await keep.keep_machine_copy(
        world.cm, m.machine_id, AGENT, rel, "conflict", size=len(data) if size is None else size, **kw)


def _pulls(m) -> int:
    return sum(f["type"] == "file_pull" for f in m.frames)


@pytest.fixture
def small_bin(monkeypatch):
    """A bin of 100 bytes an agent, 40 bytes an entry, and 10 for a small delete."""
    monkeypatch.setattr("storage.files.recover_bin_store.agent_cap", lambda: 100)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 40)
    monkeypatch.setattr(keep, "SMALL_BYTES", 10)


async def _kept(world, of, data, *, rel=REL, room=Room.EVICT, held=None):
    if of == "platform":
        world.write(rel, data)
        return await keep.keep_platform_copy(AGENT, rel, "conflict", room=room, held=held)
    if of == "bytes":
        return await keep.keep_bytes(AGENT, rel, data, "conflict")
    m = world.machines[0] if world.machines else await world.machine()
    m.put(rel, data)
    return await _machine_copy(world, m, data, rel=rel, room=room, held=held)


OF = pytest.mark.parametrize("of", ["platform", "machine", "bytes"])


@OF
async def test_a_copy_is_kept_once(sync_world, of):
    first = await _kept(sync_world, of, V1)
    assert first.kept is Kept.KEPT and first.safe and first.entry["size"] == len(V1)
    again = await _kept(sync_world, of, V1)
    assert again.kept is Kept.ALREADY and again.safe and again.entry is None
    assert sync_world.binned() == [(REL, "conflict", V1)]


@OF
async def test_an_empty_copy_is_nothing_to_lose(sync_world, of):
    copy = await _kept(sync_world, of, b"")
    assert copy.kept is Kept.NOTHING and copy.safe and not sync_world.binned()


@OF
async def test_past_the_bins_size_nothing_is_read_or_pulled(sync_world, small_bin, of, monkeypatch):
    if of == "platform":
        monkeypatch.setattr(recover_bin_store, "_chunks", lambda fd: pytest.fail("read past the bin's size"))
    copy = await _kept(sync_world, of, b"x" * 41)
    assert copy.kept is Kept.TOO_LARGE and not copy.safe and not sync_world.binned()
    assert of != "machine" or not _pulls(sync_world.machines[0])


@OF
async def test_a_path_the_bin_takes_nothing_of(sync_world, of):
    rel = "workspace/.config/x.json"
    copy = await _kept(sync_world, of, V1, rel=rel)
    assert copy.kept is Kept.UNKEEPABLE and not copy.safe and not sync_world.binned()
    assert of != "machine" or not _pulls(sync_world.machines[0])


def _full_bin():
    for n in range(3):
        assert recover_bin_store.capture(AGENT, f"workspace/older{n}.txt", bytes([n + 1]) * 32, "deleted")


def _total(world) -> int:
    return sum(len(data) for _p, _r, data in world.binned())


SIDES = pytest.mark.parametrize("of", ["platform", "machine"])
ROOMS = pytest.mark.parametrize("room, size, kept, older_goes", [
    (Room.EVICT, 30, Kept.KEPT, True),
    (Room.DELETE, 10, Kept.KEPT, True),
    (Room.DELETE, 11, Kept.NO_ROOM, False),
    (Room.NONE, 10, Kept.NO_ROOM, False),
], ids=["a conflict's loser", "a small delete", "a large delete", "nothing gives way"])


@SIDES
@ROOMS
async def test_what_gives_way_in_a_full_bin_once_the_file_has_gone(
        sync_world, small_bin, of, room, size, kept, older_goes):
    _full_bin()
    before = sync_world.binned()
    async with keep.Held() as held:
        copy = await _kept(sync_world, of, b"x" * size, room=room, held=held)
        assert copy.kept is kept
        assert sync_world.binned()[:3] == before            # nothing gave way yet
        held.gone()
    assert bool(sync_world.binned("workspace/older0.txt")) is not older_goes
    assert bool(sync_world.binned(REL)) is (kept is Kept.KEPT) and _total(sync_world) <= 100


@SIDES
@ROOMS
@pytest.mark.parametrize("ends", ["the file stood", "a raise", "a cancel"])
async def test_a_bin_whose_file_did_not_go_is_as_it_was(
        sync_world, small_bin, of, room, size, kept, older_goes, ends):
    _full_bin()
    before = sync_world.binned()

    async def change():
        async with keep.Held() as held:
            await _kept(sync_world, of, b"x" * size, room=room, held=held)
            if ends == "a raise":
                raise RuntimeError("the change broke")
            if ends == "a cancel":
                await asyncio.Event().wait()

    task = asyncio.ensure_future(change())
    if ends == "a cancel":
        await until(lambda: len(sync_world.binned()) == 3 + (kept is Kept.KEPT))
        for _ in range(20):
            await asyncio.sleep(0.005)
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert sync_world.binned() == before


async def test_a_cancel_inside_a_capture_takes_the_entry_back(sync_world, monkeypatch):
    reached, go_on, loop = asyncio.Event(), asyncio.Event(), asyncio.get_running_loop()
    real = recover_bin_store.capture

    def paused(*a, **kw):
        entry = real(*a, **kw)
        loop.call_soon_threadsafe(reached.set)
        asyncio.run_coroutine_threadsafe(go_on.wait(), loop).result(10)
        return entry

    monkeypatch.setattr(recover_bin_store, "capture", paused)

    async def change():
        async with keep.Held() as held:
            await _kept(sync_world, "platform", V1, held=held)

    task = asyncio.ensure_future(change())
    await asyncio.wait_for(reached.wait(), 10)
    task.cancel()
    await asyncio.sleep(0.02)
    assert not task.done()
    go_on.set()
    assert isinstance((await asyncio.gather(task, return_exceptions=True))[0], asyncio.CancelledError)
    assert not sync_world.binned()


async def test_an_entry_another_copy_rests_on_is_not_taken_back(sync_world):
    """The same bytes of the path, from two doors: the second found them there, and its
    file went."""
    async with keep.Held() as first:
        assert (await _kept(sync_world, "platform", V1, held=first)).kept is Kept.KEPT
        async with keep.Held() as second:
            assert (await _kept(sync_world, "platform", V1, held=second)).kept is Kept.ALREADY
            second.gone()
    assert sync_world.binned() == [(REL, "conflict", V1)]


async def test_bytes_in_hand_take_no_other_entrys_place(sync_world, small_bin):
    _full_bin()
    before = sync_world.binned()
    assert (await keep.keep_bytes(AGENT, REL, b"x" * 10, "conflict")).kept is Kept.NO_ROOM
    assert sync_world.binned() == before


async def test_a_large_delete_takes_up_to_half_the_bin(sync_world, small_bin):
    async def delete(rel, data):
        sync_world.write(rel, data)
        return (await keep.keep_platform_copy(AGENT, rel, "deleted", room=Room.DELETE)).kept

    assert await delete(REL, b"x" * 30) is Kept.KEPT
    assert await delete("workspace/b.txt", b"y" * 21) is Kept.NO_ROOM
    assert await delete(REL, b"x" * 30) is Kept.ALREADY


@OF
async def test_a_bin_that_did_not_take_it(sync_world, of, monkeypatch):
    monkeypatch.setattr(recover_bin_store, "capture", lambda *a, **kw: None)
    copy = await _kept(sync_world, of, V1)
    assert copy.kept is Kept.FAILED and not copy.safe


@OF
async def test_a_bin_that_raises_stops_nobody(sync_world, of, monkeypatch):
    def full(*a, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(recover_bin_store, "capture", full)
    assert (await _kept(sync_world, of, V1)).kept is Kept.FAILED


async def test_the_platforms_copy_is_never_read_through_a_link(sync_world, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(V2)
    sync_world.write("workspace/plain.md", V1)
    sync_world.path("workspace/link.md").symlink_to(outside)
    sync_world.path("workspace/alias").symlink_to(sync_world.path("workspace"))
    sync_world.path("workspace/folder").mkdir()
    for rel in ("workspace/link.md", "workspace/alias/plain.md", "workspace/folder", "workspace/../../outside.txt"):
        assert (await keep.keep_platform_copy(AGENT, rel, "conflict")).kept is Kept.FAILED, rel
    assert (await keep.keep_platform_copy(AGENT, "workspace/none.md", "conflict")).kept is Kept.NOTHING
    assert (await keep.keep_platform_copy("../agents", REL, "conflict")).kept is Kept.FAILED
    assert not sync_world.binned()


@pytest.mark.parametrize("why", ["gone", "grown past the bin", "the link is down"])
async def test_a_machines_copy_that_does_not_come(sync_world, small_bin, why):
    m = await sync_world.machine()
    m.put(REL, b"x" * (41 if why == "grown past the bin" else 20))
    if why == "gone":
        m.remove(REL)
    if why == "the link is down":
        await m.drop()
    assert (await _machine_copy(sync_world, m, b"", size=20)).kept is Kept.FAILED
    assert not sync_world.binned()


@pytest.mark.parametrize("comes", [True, False], ids=["kept", "the pull fails"])
async def test_a_pulled_copy_leaves_nothing_behind(sync_world, tmp_path, monkeypatch, comes):
    """It is pulled once, into the agent's bin folder and never the system's
    temporary folder, and its entry takes it by rename."""
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    m = await sync_world.machine()
    m.put(REL, V1)
    if not comes:
        m.remove(REL)
    copy = await _machine_copy(sync_world, m, V1)
    folder = config.RECOVER_BIN_DIR / AGENT
    on_disk = sorted(p.name for p in folder.iterdir()) if folder.exists() else []
    assert copy.kept is (Kept.KEPT if comes else Kept.FAILED)
    assert on_disk == ([copy.entry["entry_id"]] if comes else [])
    assert list((tmp_path / "t").iterdir()) == []


async def test_a_pulled_copy_the_bin_has_no_room_for_leaves_nothing_behind(sync_world, small_bin):
    _full_bin()
    m = await sync_world.machine()
    m.put(REL, b"x" * 30)
    assert (await _machine_copy(sync_world, m, b"x" * 30, room=Room.DELETE)).kept is Kept.NO_ROOM
    assert not [p for p in (config.RECOVER_BIN_DIR / AGENT).iterdir() if p.name.endswith(".partial")]


async def test_a_machines_copy_the_floor_refuses_is_never_pulled(sync_world, monkeypatch):
    """At the disk's floor with nothing older to give way, the copy is refused
    before a byte of it comes onto the bin's disk."""
    _below_the_floor(monkeypatch)
    m = await sync_world.machine()
    m.put(REL, V1)
    assert (await _machine_copy(sync_world, m, V1)).kept is Kept.NO_ROOM
    assert not _pulls(m)


async def test_at_the_floor_a_copy_the_bin_holds_is_there_already(sync_world, monkeypatch):
    """An earlier merge kept the machine's copy. At the disk's floor the same
    copy, as the machine lists it, is in the bin already: nothing is pulled, and
    the delete it waits for may go on."""
    m = await sync_world.machine()
    m.put(REL, V1)
    assert (await _machine_copy(sync_world, m, V1)).kept is Kept.KEPT
    pulled = _pulls(m)
    _below_the_floor(monkeypatch)
    assert (await _machine_copy(sync_world, m, V1, listed_hash=sha(V1))).kept is Kept.ALREADY
    assert (await _machine_copy(sync_world, m, V2, listed_hash=sha(V2))).kept is Kept.NO_ROOM
    assert _pulls(m) == pulled


async def test_at_the_floor_a_merges_delete_whose_copy_the_bin_holds_goes_on(sync_world, monkeypatch):
    """The computer was away with an edit made before a person deleted the file,
    and an earlier merge kept that edit in the bin. It comes back at the disk's
    floor: the copy it lists is in the bin already, so its copy goes, as the
    person asked, with nothing pulled."""
    edit = b"an edit made on the computer before the delete"
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V2)
    await m.drop()
    m.put(REL, edit, age=3600)
    await sync_world.delete(REL)
    assert recover_bin_store.capture(AGENT, REL, edit, "deleted") is not None
    _below_the_floor(monkeypatch)
    await m.connect()
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) is None and not _pulls(m)


async def test_the_cap_pass_never_pushes_out_copies_for_a_held_copy_taken_back(sync_world, monkeypatch):
    """Three older copies at the cap, and a change holds one more past it when the
    cap pass runs. The pass leaves that agent alone. The change then does not
    happen and its copy is taken back: the bin is as it was."""
    for n in range(3):
        assert recover_bin_store.capture(AGENT, f"workspace/old{n}.md", b"o" * 100 + bytes([n]), "deleted")
    monkeypatch.setattr(recover_bin_store, "agent_cap", lambda: 303)
    held = keep.Held()
    copy = keep._keep(AGENT, "workspace/new.md", b"n" * 101, 101, "conflict", Room.EVICT, held)
    assert copy.kept is Kept.KEPT and copy.over
    assert recover_bin_store.enforce_caps() == 0
    await held.end()
    assert _names(sync_world) == [f"workspace/old{n}.md" for n in range(3)]


async def test_at_the_floor_the_entry_a_copy_rests_on_is_not_taken_back(sync_world, monkeypatch):
    """A change holds a copy of the file when, at the disk's floor, a merge finds
    the machine listing those very bytes: they are there already, and its delete
    goes on because of that entry. The change then does not happen, and the entry
    stays: a copy went because of it."""
    m = await sync_world.machine()
    m.put(REL, V1)
    held = keep.Held()
    assert keep._keep(AGENT, REL, V1, len(V1), "deleted", Room.EVICT, held).kept is Kept.KEPT
    _below_the_floor(monkeypatch)
    assert (await _machine_copy(sync_world, m, V1, listed_hash=sha(V1))).kept is Kept.ALREADY
    await held.end()
    assert _names(sync_world) == [REL]


async def test_two_captures_copy_at_once(sync_world, monkeypatch):
    running, most, go = 0, 0, asyncio.Event()
    real = asyncio.to_thread

    async def counted(fn, *a, **kw):
        nonlocal running, most
        if fn is not keep._keep:
            return await real(fn, *a, **kw)
        running += 1
        most = max(most, running)
        await go.wait()
        running -= 1
        return await real(fn, *a, **kw)

    monkeypatch.setattr(keep.asyncio, "to_thread", counted)
    tasks = [asyncio.ensure_future(_kept(sync_world, "bytes", b"%d" % n, rel=f"workspace/{n}")) for n in range(5)]
    for _ in range(20):
        await asyncio.sleep(0)
    assert running == 2
    go.set()
    assert all(c.kept is Kept.KEPT for c in await asyncio.gather(*tasks)) and most == 2



def _old(rel: str, size: int, hours: float = 3) -> None:
    """An entry of ``size`` bytes, kept ``hours`` ago."""
    assert recover_bin_store.capture(AGENT, rel, b"o" * size, "deleted") is not None
    _kept_ago(rel, hours)


def _kept_ago(rel: str, hours: float) -> None:
    from datetime import UTC, datetime, timedelta

    from storage.pg import get_conn
    at = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    with get_conn() as conn:
        conn.execute("UPDATE recover_bin SET binned_at=%s WHERE agent_slug=%s AND rel_path=%s", (at, AGENT, rel))


def _below_the_floor(monkeypatch) -> None:
    from storage.files import disk_floor
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: False)


def _names(world) -> list[str]:
    return sorted(p for p, _r, _b in world.binned())


async def test_a_held_copy_another_copy_rests_on_ends_its_claim(sync_world, monkeypatch):
    """It stays as an entry, since another copy found these bytes in the bin, and
    owes nothing more: the next copy at the floor counts the older bytes."""
    _old("workspace/old.md", 60)
    _below_the_floor(monkeypatch)
    sync_world.write(REL, b"a" * 40)
    held = keep.Held()
    first = await keep.keep_platform_copy(AGENT, REL, "conflict", held=held)
    second = await keep.keep_platform_copy(AGENT, REL, "conflict")
    await held.end()                                                     # its file did not go
    assert first.entry is not None and second.kept is Kept.ALREADY and not recover_bin_store._promised
    assert recover_bin_store.capture(AGENT, "workspace/later.md", b"l" * 30, "deleted") is not None


async def test_a_settling_that_raises_ends_its_claim_first(sync_world, monkeypatch):
    """The copy stands past the floor for that change, and owes nothing after it."""
    _old("workspace/old.md", 60)
    _below_the_floor(monkeypatch)
    sync_world.write(REL, b"a" * 40)

    def raises(*a, **kw):
        raise RuntimeError("the store does not answer")

    held = keep.Held()
    assert (await keep.keep_platform_copy(AGENT, REL, "conflict", held=held)).entry is not None
    monkeypatch.setattr(recover_bin_store, "_enforce_agent_cap", raises)
    held.gone()
    await held.end()
    assert not recover_bin_store._promised and _names(sync_world) == [REL, "workspace/old.md"]


@pytest.mark.parametrize("taken", ["at the floor", "with room on the disk"])
async def test_a_copy_held_past_the_hour_stays_and_an_older_one_gives_way(sync_world, monkeypatch, taken):
    """A change that lasts past the hour (a large file on a slow link): its copy is
    no older entry while the change lasts, wherever the disk stood when it was
    kept. A new delete takes the places of copies kept before it and after it."""
    from storage.files import disk_floor
    _old("workspace/old.md", 60, 8)
    _old("workspace/other.md", 70, 4)                                    # kept while the change went on
    floor = [taken == "at the floor"]
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: not floor[0])
    sync_world.write(REL, b"a" * 40)
    held = keep.Held()
    assert (await keep.keep_platform_copy(AGENT, REL, "conflict", held=held)).entry is not None
    floor[0] = True
    _kept_ago(REL, 5)
    assert recover_bin_store.capture(AGENT, "workspace/new.md", b"n" * 70, "deleted") is not None
    assert _names(sync_world) == ["workspace/new.md", REL]
    held.gone()
    await held.end()
    assert _names(sync_world) == ["workspace/new.md", REL]


async def test_a_keep_whose_caller_leaves_during_the_open_leaves_no_descriptor_open(sync_world, monkeypatch):
    """The caller is cancelled while the open runs in its thread: the copy is kept
    to its end, the cancel is raised after, and the file's descriptor is closed."""
    import asyncio
    import os
    import threading
    sync_world.write(REL, V1)
    real, opened, go_on = keep.safe_fs.open_regular_for_read, [], threading.Event()

    def open_slowly(root, rel, **kw):
        got = real(root, rel, **kw)
        opened.append(got[0])
        go_on.wait(10)
        return got

    monkeypatch.setattr(keep.safe_fs, "open_regular_for_read", open_slowly)
    task = asyncio.ensure_future(keep.keep_platform_copy(AGENT, REL, "deleted"))
    await until(lambda: opened)
    task.cancel()
    await asyncio.sleep(0.05)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(OSError):
        os.fstat(opened[0])
    assert sync_world.binned() == [(REL, "deleted", V1)]

