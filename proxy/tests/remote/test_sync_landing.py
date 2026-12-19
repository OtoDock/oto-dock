"""What follows a machine's bytes, or its delete, landing on the platform, as it
stands: four roads for bytes and two for a delete, and what each of them brings
up to date. One table, so that a road that gains or loses a step is seen.
"""

import asyncio
import os
import time

import pytest

import config
from core.remote import (
    file_sync,
    machine_push_lane,
    remote_file_cache,
    remote_file_flow,
    remote_workspace_apply,
)
from core.remote.sync import landing
from services.infra import file_bookkeeping
from services.knowledge import library_projector
from storage.files import (
    file_author_store,
    file_tombstones_store,
    recover_bin_store,
    sync_state_store,
)
from tests.remote.sync_rig import AGENT, MACHINE, OTHER, REL, sha, until

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"
LARGE = b"L" * (1200 * 1024)
KNOWLEDGE = "knowledge/guide.md"
STEPS = ("base", "author", "tombstone", "hold", "mark", "left", "record", "hash", "dashboard",
         "projection", "machines")


async def _live(world, m, rel, data):
    m.put(rel, data, age=0)
    await m.scan("s-bob")


async def _merge(world, m, rel, data):
    m.put(rel, data)
    await world.merge(m, username="bob", session_username="bob")


async def _read(world, m, rel, data):
    m.put(rel, data)
    await remote_file_flow.pull_through("s-bob", rel)


ROADS = {"live": _live, "live large": _live, "merge": _merge, "deferred": _merge, "read": _read}


@pytest.fixture
def projected(monkeypatch):
    seen: list = []

    async def wrote(agent, rel, *, deleted):
        seen.append((rel, deleted))

    monkeypatch.setattr(library_projector, "propagate_source_write", wrote)
    return seen


async def _stage(world, *, rel, hold):
    """A path in step, with everything a landing could bring up to date standing
    as it was before: alice's row, a record, a mark of an older copy, a tombstone
    or a hold, a path a merge left, a peer of the agent."""
    m, m2 = await world.machine(), await world.machine(OTHER)
    world.hold("s-bob", username="bob")
    world.hold("s-2", OTHER)
    world.in_step(m, rel, V1)
    m2.put(rel, V1)
    sync_state_store.record_one(OTHER, AGENT, rel, sha(V1), 1.0)
    m.begin("s-bob")
    file_tombstones_store.record(AGENT, rel, 1.0, origin=(
        file_tombstones_store.HOLD_ORIGIN if hold else "dashboard"))
    key = (MACHINE, AGENT, rel)
    remote_file_flow._record_agent_stat(key, {"exists": True, "size": 1, "mtime_ns": 1})
    remote_file_flow._platform_ahead[key] = {
        "size": 1, "mtime_ns": 1, "machine": None, "in_flight_until": 0.0, "retry_at": 0.0,
        "stale": False}
    return m, m2, key


async def _done(world, m, m2, key, rel, data, projected, *, hold) -> set[str]:
    """The steps the road took."""
    await until(lambda: world.holds(rel) == data)
    await world.quiet()
    took = set()
    if world.base(rel) == sha(data):
        took.add("base")
    if world.author(rel) == "bob":
        took.add("author")
    if world.tombstone(rel) is None:
        took.add("hold" if hold else "tombstone")
    if key not in remote_file_flow._platform_ahead:
        took.add("mark")
    if rel not in remote_file_cache._merge_left.get((MACHINE, AGENT), ()):
        took.add("left")
    if remote_file_flow._pull_stat_records.get(key) != {"exists": True, "size": 1, "mtime_ns": 1}:
        took.add("record")
    cached = file_sync.HASHES.entries.get(str(world.path(rel)))
    if cached is not None and "sha256:" + cached[4].hex() == sha(data):
        took.add("hash")
    if rel in world.refreshed:
        took.add("dashboard")
    if projected:
        took.add("projection")
    if m2.holds(rel) == data:
        took.add("machines")
    return took


@pytest.mark.parametrize("hold", [False, True], ids=["a tombstone", "a hold"])
@pytest.mark.parametrize(("road", "expected"), [
    ("live", set(STEPS) - {"hash"}),
    ("live large", set(STEPS)),
    ("merge", set(STEPS)),
    ("deferred", set(STEPS)),
    ("read", set(STEPS) - {"mark", "left"}),
])
async def test_what_a_landed_copy_brings_up_to_date(
        sync_world, monkeypatch, projected, road, expected, hold):
    """The four roads take the same steps, the agent's other machines among them:
    a peer's push expects its own copy by content. An inline report names the
    machine's size and time, and the landing records them as a pull's would."""
    data = LARGE if road == "live large" else V2
    if road == "deferred":
        monkeypatch.setattr(remote_workspace_apply, "_DEFER_PULL_MIN_BYTES", 1)
    m, m2, key = await _stage(sync_world, rel=KNOWLEDGE, hold=hold)
    if road != "read":                       # a read leaves a path a merge left alone
        remote_file_cache.note_merge_left_one(MACHINE, AGENT, KNOWLEDGE)
    if road == "read":                       # what stands before it: no mark, a settled pair
        remote_file_flow._platform_ahead.pop(key)
        remote_file_cache.note_merged(MACHINE, AGENT)
    await ROADS[road](sync_world, m, KNOWLEDGE, data)
    took = await _done(sync_world, m, m2, key, KNOWLEDGE, data, projected, hold=hold)
    expected = expected - ({"tombstone"} if hold else {"hold"})
    if road == "read":                       # they were taken away before it, not by it
        took -= {"mark", "left"}
    assert took == expected and took <= set(STEPS)


async def test_a_merge_on_an_admins_machine_leaves_no_author(sync_world):
    """No person stands for the machine's side there, so nobody is named."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V2)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V2 and sync_world.author(REL) is None


@pytest.mark.parametrize("deferred", [False, True])
async def test_a_merges_pull_records_the_bytes_that_came_not_the_ones_listed(sync_world, monkeypatch, deferred):
    if deferred:
        monkeypatch.setattr(remote_workspace_apply, "_DEFER_PULL_MIN_BYTES", 1)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V2)
    real = sync_world.cm.pull_file_to_path

    async def edited_first(*a, **kw):
        m.put(REL, V3)
        return await real(*a, **kw)

    monkeypatch.setattr(sync_world.cm, "pull_file_to_path", edited_first)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V3 and sync_world.base(REL) == sha(V3)


@pytest.mark.parametrize("road", ["live", "live large", "merge", "read", "in step"])
async def test_a_delete_right_after_a_landing_keeps_its_record(sync_world, monkeypatch, road):
    """A person's delete takes no path lock. One that falls between the bytes and what
    follows them stands: no base, no author, and an away machine's older copy goes."""
    m, away = await sync_world.machine(), await sync_world.machine(OTHER, connect=False)
    sync_world.hold("s-bob", username="bob")
    sync_world.in_step(m, REL, V1)
    away.put(REL, V1)
    sync_state_store.record_one(OTHER, AGENT, REL, sha(V1), sync_world.path(REL).stat().st_mtime)
    await sync_world.merge(m, username="bob")
    m.begin("s-bob")
    data = LARGE if road == "live large" else V2
    if road == "in step":
        sync_world.write(REL, data)
    name = "_landed" if road != "in step" else "note_in_step"
    owner = landing.OnPath if road != "in step" else landing
    real, deletes = getattr(owner, name), [1]

    async def deleted_first(*a, **kw):
        if deletes:
            deletes.pop()
            await sync_world.delete(REL)
        return await real(*a, **kw)

    monkeypatch.setattr(owner, name, deleted_first)
    await ROADS.get(road, _live)(sync_world, m, REL, data)
    await until(lambda: not deletes)
    await sync_world.quiet()
    assert sync_world.holds(REL) is None and sync_world.tombstone(REL) is not None
    assert sync_world.author(REL) is None and sync_world.base(REL) != sha(data)
    await away.connect()
    await sync_world.merge(away)
    await until(lambda: away.holds(REL) is None)
    assert sync_world.holds(REL) is None


async def test_a_delete_recorded_while_a_copy_travels_stands(sync_world, monkeypatch):
    """The landing ends the record it read before the pull, not one made since."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    m.put(REL, V2)
    real = sync_world.cm.pull_file_to_path

    async def deleted_meanwhile(*a, **kw):
        file_tombstones_store.record(AGENT, REL, 5.0, origin="dashboard")
        return await real(*a, **kw)

    monkeypatch.setattr(sync_world.cm, "pull_file_to_path", deleted_meanwhile)
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V2 and sync_world.tombstone(REL)["deleted_at_mtime"] == 5.0
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V2 and sync_world.tombstone(REL) is None


@pytest.mark.parametrize("how", ["another file", "a write in place"])
async def test_a_save_in_the_pulls_clock_tick_keeps_its_own_time(sync_world, monkeypatch, how):
    """The restored file gets its machine's time before it is at the name. A save that
    lands right after, in the same clock tick and the same size, keeps its own time, and
    the next list names the save's bytes, so it travels."""
    from core.remote import satellite_file_verbs
    m = await sync_world.machine(os_name="windows")
    m.put(REL, V1, age=86400)
    file_tombstones_store.record(AGENT, REL, 5.0, origin=file_tombstones_store.HOLD_ORIGIN)
    sync_world.cm.satellite_restores_holds = lambda machine_id: True
    saved, real = V1.upper(), satellite_file_verbs.safe_fs.rename_beneath
    at_the_name: list[float] = []

    def rename_then_save(root, src, dst, **kw):
        real(root, src, dst, **kw)
        if dst != f"{AGENT}/{REL}":
            return
        at_the_name.append(sync_world.path(REL).stat().st_mtime)
        if how == "another file":
            sync_world.path(REL).unlink()
        sync_world.write(REL, saved)

    monkeypatch.setattr(satellite_file_verbs.safe_fs, "rename_beneath", rename_then_save)
    await sync_world.merge(m)
    st = sync_world.path(REL).stat()
    assert at_the_name and abs(at_the_name[0] - m.path(REL).stat().st_mtime) < 1
    assert sync_world.holds(REL) == saved and time.time() - st.st_mtime < 3600
    monkeypatch.setattr(satellite_file_verbs.safe_fs, "rename_beneath", real)
    os.utime(sync_world.path(REL), (st.st_mtime - 60, st.st_mtime - 60))        # past the racy window
    await sync_world.merge(m)
    assert sync_world.holds(REL) == m.holds(REL) == saved


async def test_a_reports_inline_write_looks_and_writes_in_one_step(sync_world, monkeypatch):
    """The report's bytes land only over the copy it was judged by, and the look and
    the write are one step of a worker thread: a save with no path lock that lands
    as that step ends stays over the report's bytes, never under them."""
    import base64
    import threading
    sync_world.write(REL, V1)
    judged = landing._copy_now(AGENT, REL)
    here, saved = threading.local(), []
    real_copy, real_to_thread = landing._copy_now, asyncio.to_thread

    def copy_now(*a):
        here.looked = True
        return real_copy(*a)

    async def to_thread(fn, *a, **kw):
        def step():
            here.looked = False
            return fn(*a, **kw), here.looked
        out, looked = await real_to_thread(step)
        if looked and not saved:
            saved.append(True)
            sync_world.write(REL, V3)
        return out

    monkeypatch.setattr(landing, "_copy_now", copy_now)
    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    async with landing.on_path(AGENT, REL) as road:
        landed = await road.write(MACHINE, sync_world.agents / AGENT, base64.b64encode(V2).decode(),
                                  sha(V2), writer="", stat={"exists": True, "size": len(V2), "mtime_ns": 1},
                                  replaces=judged)
    monkeypatch.setattr(asyncio, "to_thread", real_to_thread)
    assert landed and saved and sync_world.holds(REL) == V3


async def test_a_held_file_that_came_back_has_its_machines_time(sync_world):
    m = await sync_world.machine(os_name="windows")
    m.put(REL, V1, age=86400)
    file_tombstones_store.record(AGENT, REL, 5.0, origin=file_tombstones_store.HOLD_ORIGIN)
    sync_world.cm.satellite_restores_holds = lambda machine_id: True
    await sync_world.merge(m)
    assert sync_world.holds(REL) == V1 and sync_world.tombstone(REL) is None
    assert abs(sync_world.path(REL).stat().st_mtime - m.path(REL).stat().st_mtime) < 1


async def _deleted_at_the_landing(world, monkeypatch, *, edited_since: bytes | None = None):
    """The machine's edit V2 lands, and a person deletes the file in the
    dashboard between its bytes and what follows them (``edited_since``: the
    machine wrote that meanwhile). The machine and the delete frame it got."""
    m = await world.machine()
    world.hold("s-bob", username="bob")
    world.in_step(m, REL, V1)
    await world.merge(m, username="bob")
    m.begin("s-bob")
    real, deletes = landing.OnPath._landed, [1]

    async def deleted_first(*a, **kw):
        if deletes:
            deletes.pop()
            if edited_since is not None:
                m.put(REL, edited_since, age=0)
            await world.delete(REL)
        return await real(*a, **kw)

    monkeypatch.setattr(landing.OnPath, "_landed", deleted_first)
    await _live(world, m, REL, V2)
    await until(lambda: not deletes)
    await world.quiet()
    return m, m.pushes(REL, action="delete")[0]


async def test_a_delete_after_a_landing_never_takes_an_edit_made_there_since(sync_world, monkeypatch):
    """The delete expects the copy it put into the Recover bin, the bytes that
    landed: an edit the computer made after them is another copy, and it stays."""
    m, delete = await _deleted_at_the_landing(sync_world, monkeypatch, edited_since=V3)
    assert set(delete["expect"]["hashes"]) == {sha(V1), sha(V2)}
    assert [f["status"] for f in m.sent if f.get("command_id") == delete["command_id"]] == ["stale"]
    assert V3 in {m.holds(REL), sync_world.holds(REL), *(data for _r, _why, data in sync_world.binned())}


async def test_a_delete_after_a_landing_expects_the_copy_the_bin_held_already(sync_world, monkeypatch):
    """The bin held those bytes of this path before the person deleted the file:
    the delete keeps no second copy of them, and still expects them there, so
    the file goes on both sides."""
    assert recover_bin_store.capture(AGENT, REL, V2, "conflict") is not None
    m, delete = await _deleted_at_the_landing(sync_world, monkeypatch)
    assert set(delete["expect"]["hashes"]) == {sha(V1), sha(V2)}
    assert m.holds(REL) is None and sync_world.holds(REL) is None
    assert sync_world.binned() == [(REL, "conflict", V2)]


@pytest.mark.parametrize("why", ["past the bin's size", "the bin did not take it"])
async def test_a_delete_whose_copy_the_bin_could_not_keep_expects_the_base_alone(sync_world, monkeypatch, why):
    """Only a copy the bin holds may be removed beside the base: nothing else of
    the person's file is anywhere."""
    if why == "past the bin's size":
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    else:
        def refused(agent, rel, content, reason, *a, found=None, **kw):
            # The bin read the bytes for their hash and kept none of them.
            if found is not None:
                found["file_hash"] = sha(V2)
            return None

        monkeypatch.setattr(recover_bin_store, "capture", refused)
    m, delete = await _deleted_at_the_landing(sync_world, monkeypatch)
    assert delete["expect"]["hashes"] == [sha(V1)]
    assert V2 in {m.holds(REL), sync_world.holds(REL)}


async def test_a_store_that_does_not_answer_after_a_landing_stops_nothing(sync_world, monkeypatch, caplog):
    """The bytes are there and are told, to the agent's other machines too. The next
    merge finds both copies equal."""
    import psycopg
    m, m2 = await sync_world.machine(), await sync_world.machine(OTHER)
    sync_world.hold("s-bob", username="bob")
    sync_world.hold("s-2", OTHER)
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m2, REL, V1)
    m.begin("s-bob")
    real = sync_state_store.record_one

    def down(machine_id, *a, **kw):
        if machine_id == MACHINE:
            raise psycopg.OperationalError("the store is away")
        return real(machine_id, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(sync_state_store, "record_one", down)
        await _live(sync_world, m, REL, V2)
        await sync_world.quiet()
    assert sync_world.holds(REL) == m2.holds(REL) == V2 and sync_world.refreshed == [REL]
    assert REL in caplog.text
    await sync_world.merge(m)
    assert sync_world.base(REL) == sha(V2) and not sync_world.binned()


@pytest.mark.parametrize("road", ["live", "merge"])
async def test_what_a_landed_delete_brings_up_to_date(sync_world, projected, road):
    m, m2, key = await _stage(sync_world, rel=KNOWLEDGE, hold=False)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.begin("s-bob")
    m.remove(KNOWLEDGE)
    if road == "live":
        await m.scan("s-bob")
    else:
        file_tombstones_store.drop(AGENT, KNOWLEDGE)
        await sync_world.merge(m, username="bob", session_username="bob")
    await until(lambda: sync_world.holds(KNOWLEDGE) is None)
    await sync_world.quiet()
    assert sync_world.tombstone(KNOWLEDGE)["origin"] == (
        "live-delete" if road == "live" else "satellite-idle-delete")
    assert sync_world.base(KNOWLEDGE) is None and file_author_store.get(AGENT, KNOWLEDGE) is None
    assert m2.holds(KNOWLEDGE) is None and sync_state_store.get_one(OTHER, AGENT, KNOWLEDGE) is None
    assert KNOWLEDGE in sync_world.refreshed and sync_world.binned() == [(KNOWLEDGE, "deleted", V1)]
    assert projected == [("guide.md", True)]
    assert key not in remote_file_flow._platform_ahead and key not in remote_file_flow._pull_stat_records


@pytest.mark.parametrize("road", ["live", "merge"])
async def test_a_landed_delete_takes_the_folders_it_emptied(sync_world, road):
    m = await sync_world.machine()
    sync_world.hold("s-bob", username="bob")
    rel = "workspace/a/b/notes.md"
    sync_world.in_step(m, rel, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.begin("s-bob")
    m.remove(rel)
    if road == "live":
        await m.scan("s-bob")
    else:
        await sync_world.merge(m)
    await until(lambda: sync_world.holds(rel) is None)
    await sync_world.quiet()
    assert not sync_world.path("workspace/a").exists() and sync_world.path("workspace").is_dir()


@pytest.mark.parametrize("road", ["live", "merge"])
async def test_a_delete_in_a_mirror_goes_to_its_source_only_when_it_was_reported(
        sync_world, monkeypatch, road):
    """An absence a merge read never reaches a library's source."""
    from storage.knowledge import db_knowledge_libraries
    monkeypatch.setattr(db_knowledge_libraries, "writable_pairs_for",
                        lambda agent: frozenset({("source", "")}))
    monkeypatch.setattr(db_knowledge_libraries, "attachments_for_consumer", lambda agent: [
        {"source_agent": "source", "subdir": "", "writable": True}])
    asked: list = []

    async def propagate(agent, source, rel):
        asked.append(rel)
        return True

    monkeypatch.setattr(library_projector, "propagate_mirror_delete", propagate)
    rel = "knowledge/shared/source/guide.md"
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, rel, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    m.begin("s-1")
    m.remove(rel)
    if road == "live":
        await m.scan("s-1")
    else:
        await sync_world.merge(m)
    await sync_world.quiet()
    assert asked == (["guide.md"] if road == "live" else [])
    assert sync_world.holds(rel) == (V1 if road == "live" else None)


async def test_a_fan_out_that_fails_leaves_its_lock_free(sync_world, monkeypatch):
    from services.remote import workspace_fanout
    m = await sync_world.machine()
    await sync_world.machine(OTHER)
    sync_world.hold("s-1")
    sync_world.hold("s-2", OTHER)
    sync_world.in_step(m, REL, V1)
    m.begin("s-1")

    async def broken(*a, **kw):
        raise RuntimeError("the fan-out broke")

    monkeypatch.setattr(workspace_fanout, "fan_out_write", broken)
    m.put(REL, V2, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    lock = await remote_file_cache.acquire_fanout_lock(AGENT, REL)
    async with asyncio.timeout(5):
        async with lock:
            assert sync_world.holds(REL) == V2


@pytest.mark.parametrize("rel", ["workspace/a.md", "knowledge/a.md", "knowledge/shared/src/a.md"])
async def test_the_bookkeepings_projection_names_the_same_roads(sync_world, monkeypatch, rel):
    """The one function the dashboard's writes use: what it starts per kind of path."""
    started: list = []

    def record(name):
        async def run(*a, **kw):
            started.append(name)
        return run

    for name in ("propagate_source_write", "propagate_mirror_write", "propagate_mirror_delete"):
        monkeypatch.setattr(library_projector, name, record(name))
    file_bookkeeping.schedule_library_projection(AGENT, rel, deleted=False)
    file_bookkeeping.schedule_library_projection(AGENT, rel, deleted=True)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert started == {
        "workspace/a.md": [],
        "knowledge/a.md": ["propagate_source_write"] * 2,
        "knowledge/shared/src/a.md": ["propagate_mirror_write", "propagate_mirror_delete"]}[rel]


# -- which of two frames came first ---------------------------------------------------------------


async def test_every_receipt_is_later_than_the_one_before():
    first, second = landing.receipt(), landing.receipt()
    assert second > first


async def test_a_landing_is_one_machines_one_agents_one_path(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(landing, "_landed", OrderedDict())
    landing.note_push_landed(MACHINE, AGENT, REL, 7, "h1")
    assert landing.push_landed_at(MACHINE, AGENT, REL) == 7
    for other in ((OTHER, AGENT, REL), (MACHINE, "another", REL), (MACHINE, AGENT, "workspace/b.md")):
        assert landing.push_landed_at(*other) == 0
    landing.note_push_landed(MACHINE, AGENT, REL, 9, "h2")
    assert landing.push_landed_at(MACHINE, AGENT, REL) == 9


async def test_the_oldest_landing_goes_past_the_bound(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(landing, "_landed", OrderedDict())
    monkeypatch.setattr(landing, "_LANDED_MAX", 2)
    for n, rel in enumerate(("a", "b", "c"), 1):
        landing.note_push_landed(MACHINE, AGENT, rel, n, "h")
    assert [landing.push_landed_at(MACHINE, AGENT, rel) for rel in ("a", "b", "c")] == [0, 2, 3]


@pytest.mark.parametrize("answer", ["ok", "stale", "a name it cannot hold"])
async def test_only_a_push_that_wrote_its_file_is_a_landing(sync_world, monkeypatch, answer):
    """The push's own answer. A refused path goes to its lane to be settled,
    which is not held here."""
    from core.remote.sync import push
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    if answer == "stale":
        m.put(REL, V3, age=0)
    elif answer == "a name it cannot hold":
        m.capabilities["os"] = "windows"
    rel = "workspace/10:30.md" if answer == "a name it cannot hold" else REL
    sync_world.write(rel, V2)
    machine_push_lane.mark(MACHINE, AGENT, rel)
    await sync_world.quiet()
    assert (landing.push_landed_at(MACHINE, AGENT, rel) > 0) is (answer == "ok")


async def test_what_the_machine_last_held_is_the_push_then_its_base(sync_world):
    """An ack can come before its base row is written."""
    m = await sync_world.machine()
    sync_world.in_step(m, REL, V1)
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(V1)
    landing.note_push_landed(MACHINE, AGENT, REL, landing.receipt(), sha(V2))
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(V2)
    await landing.clear_base(MACHINE, AGENT, REL)
    sync_state_store.record_one(MACHINE, AGENT, REL, sha(V1), 1.0)
    assert await landing.last_held(MACHINE, AGENT, REL) == sha(V1)
    assert landing.push_landed_at(MACHINE, AGENT, REL) > 0       # still orders a report that waits
    assert await landing.last_held(MACHINE, AGENT, "workspace/never.md") is None


async def test_a_cancel_while_the_kept_copies_are_settled_still_tells_what_landed(sync_world, monkeypatch):
    """The other machines, the dashboard and the libraries hear of it, and the
    path's fan-out lock is free for the next landing."""
    import threading

    from core.remote.sync import keep
    from services.remote import workspace_fanout
    told: list = []

    async def fanned(*a, **kw):
        told.append("fan-out")

    monkeypatch.setattr(workspace_fanout, "fan_out_write", fanned)
    entered, go_on = threading.Event(), threading.Event()

    def slow(self):
        entered.set()
        go_on.wait(10)

    monkeypatch.setattr(keep.Held, "_end", slow)

    async def land():
        async with landing.on_path(AGENT, REL) as road:
            road.kept.copies.append((AGENT, keep.Copy(keep.Kept.KEPT, {"entry_id": "e-1", "rel_path": REL})))
            road._changed = "write"
            await road.fan_out(b"bytes", exclude_machine_id=MACHINE)

    task = asyncio.ensure_future(land())
    await asyncio.to_thread(entered.wait, 10)
    task.cancel()
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert told == ["fan-out"] and sync_world.refreshed == [REL]
    lock = await remote_file_cache.acquire_fanout_lock(AGENT, REL)
    assert not lock.locked()

