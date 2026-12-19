"""How the platform's copy travels to a machine, as it stands: what each of the
four pushes expects on the machine, what a refusal, a drop and a lost ack leave
behind, and what a delete frame removes.

A test whose docstring starts with "Loses a copy" states an answer that loses or
replaces a copy somebody made. It changes with that answer.
"""

import asyncio
import os
import time
from collections import deque

import pytest

import config
from core import background
from core.remote import (
    machine_push_lane,
    remote_file_cache,
    remote_file_flow,
    transfer_gate,
)
from core.remote.remote_workspace_sync import RemoteWorkspaceSyncMixin
from services.infra import file_bookkeeping
from services.path_policy_v2 import PathRef
from storage.files import file_tombstones_store, sync_state_store
from tests.remote.sync_rig import (
    AGENT,
    MACHINE,
    OLD_S,
    REL,
    forget_what_a_restart_forgets,
    settle,
    sha,
    until,
)

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"
EDIT = b"an edit made on the machine"
KEY = (MACHINE, AGENT, REL)
BIG = 6 * 1024 * 1024


@pytest.fixture(autouse=True)
def _gates():
    transfer_gate.reset_for_tests()
    yield
    transfer_gate.reset_for_tests()


async def _pair(world, *, data=V1):
    m = await world.machine()
    world.hold("s-1")
    world.in_step(m, REL, data)
    return m


def _stat(m, rel=REL) -> dict:
    st = os.lstat(m.path(rel))
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _record(m) -> None:
    remote_file_flow._record_agent_stat(KEY, {"exists": True, **_stat(m)})


def _left():
    return remote_file_cache.left_entry(MACHINE, AGENT, REL)


def _nothing_left(world, m, data, *, kept=()) -> None:
    """Both hold ``data``, the bin holds ``kept``, and no mark or left path stands."""
    assert m.holds(REL) == world.holds(REL) == data and world.binned() == list(kept)
    assert _left() is None and KEY not in remote_file_flow._platform_ahead


def _mark(world, m, *, machine=None, stale=False) -> None:
    st = os.lstat(world.path(REL))
    remote_file_flow.note_platform_ahead(MACHINE, AGENT, REL, st.st_size, st.st_mtime_ns,
                                         machine=machine, stale=stale)


async def _by_the_lane(world, m):
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await world.quiet()


async def _by_a_tool(world, m):
    return await remote_file_flow.push_back("s-1", REL)


async def _by_a_read(world, m):
    """A read that finds the mark standing pushes again. The machine's answer to
    its probe is the mark's baseline."""
    await remote_file_flow.pull_through("s-1", REL)
    await asyncio.gather(*background.running(remote_file_flow.REPUSH_OWNER))


async def _by_a_merge(world, m):
    await world.merge(m)


DOORS = {"lane": _by_the_lane, "tool": _by_a_tool, "read": _by_a_read, "merge": _by_a_merge}


# -- what each door expects ---------------------------------------------------------------------


@pytest.mark.parametrize(("door", "knows", "expects"), [
    ("lane", "a record", "stat"), ("lane", "a mark", "stat"), ("lane", "nothing", "content"),
    ("tool", "a record", "stat"), ("tool", "a mark", "content"), ("tool", "nothing", "content"),
    ("read", "a record and a mark", "stat"), ("read", "a mark", "stat"),
    ("merge", "a manifest", "stat"), ("merge", "a record", "stat"),
])
async def test_what_a_push_expects_of_the_machines_copy(sync_world, door, knows, expects):
    """Every push expects the copy the two last held by its hash, and the stat of
    the machine's copy where one is known: a record, a mark's baseline (the tool's
    goes by its record alone), the manifest. Loses a copy where no stat is known
    and the program reads no hashes: this tree's program takes it by its 5 s window."""
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    if "record" in knows:
        _record(m)
    if "mark" in knows:
        _mark(sync_world, m, machine={"exists": True, **_stat(m)})
    known = _stat(m)
    await DOORS[door](sync_world, m)
    sent = m.pushes(REL)[-1]["expect"]
    assert sha(V1) in sent["hashes"]
    if expects == "content":
        assert "size" not in sent and "mtime_ns" not in sent
    else:
        assert sent["size"] == known["size"] and abs(sent["mtime_ns"] - known["mtime_ns"]) <= 1_000
    assert m.holds(REL) == V2


async def test_a_merge_expects_nothing_at_a_path_the_machine_did_not_list(sync_world):
    """An empty list: nothing known is there, so any copy there refuses it."""
    m = await _pair(sync_world)
    sync_world.write("workspace/new.md", V2)
    await sync_world.merge(m)
    assert m.pushes("workspace/new.md")[-1]["expect"] == {"hashes": []}


async def test_a_settling_that_finds_no_copy_there_expects_the_platforms_own_copies(sync_world, monkeypatch):
    """A left path whose copy is gone from the machine, the platform's copy not the
    one both held: the lane's push expects the copies the platform knows by their
    hashes (18.4, "What the platform builds"), so a file made there meanwhile
    refuses it."""
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await _pair(sync_world)
    m.remove(REL)
    sync_world.write(REL, V2)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    await _by_the_lane(sync_world, m)
    assert m.pushes(REL)[-1]["expect"] == {"hashes": [sha(V1)]} and m.holds(REL) == V2


async def test_a_delete_the_machine_could_not_carry_out_is_taken_as_done(sync_world):
    """A folder at the name stays on the machine. The delete is acked ``removed:
    false`` (18.3, W34): no file is there, so the path ends with its base, and no
    removal there is noted, so a file that comes there with its disk is judged by
    the clocks."""
    from core.remote.sync import landing
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.path(REL).unlink()
    m.path(REL).mkdir()
    await sync_world.delete(REL)
    await sync_world.quiet()
    frames = m.pushes(REL, action="delete")
    assert len(frames) == 1 and frames[0]["command_id"] and frames[0]["expect"]["hashes"] == [sha(V1)]
    assert m.path(REL).is_dir() and sync_world.base(REL) is None
    assert landing.removed_there(MACHINE, AGENT, REL) is None


async def test_a_push_the_program_acks_with_nothing_written_fails_here(sync_world, monkeypatch):
    """A name the program's path split refuses (Windows' ``:``) is answered
    ``rejected`` ``name`` by H2b's program (18.3, W12), played here: nothing goes
    there, no failed save is marked, and its person is told once, also at a second
    save."""
    m = await _pair(sync_world)
    rel = "workspace/10:30 call.md"
    _answers(m, monkeypatch, "write", {"status": "rejected", "reason": "name", "error": "a name it cannot hold"})
    for data in (V2, V3):
        await sync_world.save(rel, data)
        await sync_world.quiet()
    assert len(m.pushes(rel)) == 2 and m.holds(rel) is None
    assert (MACHINE, AGENT, rel) not in remote_file_flow._platform_ahead
    assert [n["title"] for n in sync_world.notices] and len(sync_world.notices) == 1


UNANSWERED = "sha256:" + "0" * 64


async def _by_a_settling(world, m):
    """The lane settles a left path whose copy there is the one both held."""
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    await _by_the_lane(world, m)


@pytest.mark.parametrize("door", ["lane", "tool", "read", "merge", "settling"])
async def test_every_door_sends_b_and_the_unlanded_hashes(sync_world, door):
    """The copy the two last held and the bytes of a push that got no answer are
    the platform's own: every door says so by their hashes."""
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    if door == "read":
        _mark(sync_world, m, machine={"exists": True, **_stat(m)})
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, None, UNANSWERED)
    await {**DOORS, "settling": _by_a_settling}[door](sync_world, m)
    sent = m.pushes(REL, action="write")[-1]["expect"]
    assert sha(V1) in sent["hashes"] and UNANSWERED in sent["hashes"]
    assert m.holds(REL) == V2


@pytest.mark.parametrize("edited", [True, False])
async def test_a_push_after_a_restart_never_replaces_an_unseen_edit(sync_world, edited):
    """The base row outlives a restart, so a save's push expects it by its hash: an
    edit there that nobody saw refuses it and is kept by the merge the lane owes,
    and the copy the two last held takes it at once."""
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    _record(m)
    if edited:
        m.put(REL, EDIT)
    forget_what_a_restart_forgets()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    if edited:
        _nothing_left(sync_world, m, V2, kept=[(REL, "conflict", EDIT)])
    else:
        _nothing_left(sync_world, m, V2)
        assert len(m.pushes(REL, action="write")) == 1


async def test_a_name_with_no_base_expects_the_base_of_its_other_case(sync_world):
    """A rename by case in the dashboard, toward a computer whose system folds
    names: the file there is this one under its older spelling, so the new
    name's push expects that name's base, and the file takes the new spelling."""
    m = await sync_world.machine(os_name="darwin", folds=True)
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.path(REL).unlink()
    renamed = "workspace/Notes.md"
    sync_world.write(renamed, V1)
    machine_push_lane.mark(MACHINE, AGENT, renamed)
    await sync_world.quiet()
    assert m.pushes(renamed)[-1]["expect"]["hashes"] == [sha(V1)]
    assert m.tree() == {renamed: V1}


@pytest.mark.parametrize(("os_name", "folds", "case"), [
    ("darwin", True, "a computer that folds"),
    ("linux", False, "a system that does not"),
    ("darwin", False, "a Mac volume that does not"),
    ("darwin", True, "a twin on the platform"),
])
async def test_a_base_is_borrowed_by_fold_only_where_the_computer_holds_both_names_as_one(
        sync_world, os_name, folds, case):
    """A rename by case here, toward a computer that holds the old spelling. The
    new name borrows the old one's base unless the computer, asked, holds the two
    names as two files, and only while the platform holds no other file of that
    fold. A system that never folds is not asked, and no row of the pair is read."""
    from core.remote.sync import push
    from storage.files import sync_state_store
    m = await sync_world.machine(os_name=os_name, folds=folds)
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    renamed = "workspace/Notes.md"
    sync_world.write(renamed, V1)
    if case == "a twin on the platform":
        sync_world.write(REL, V2)
    else:
        sync_world.path(REL).unlink()
    asked: list[str] = []
    real = sync_state_store.bases_of_other_cases

    def counted(machine_id, agent_slug, rel_path):
        asked.append(rel_path)
        return real(machine_id, agent_slug, rel_path)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sync_state_store, "bases_of_other_cases", counted)
        got = await push.expectation(MACHINE, AGENT, renamed, cm=sync_world.cm)
    stats = [f["path"] for f in m.frames if f.get("type") == "file_stat"]
    if case == "a computer that folds":
        assert got["hashes"] == [sha(V1)] and asked == [renamed] and sorted(stats) == sorted([REL, renamed])
    elif case == "a Mac volume that does not":
        assert got["hashes"] == [] and asked == [renamed] and sorted(stats) == sorted([REL, renamed])
    else:
        assert got["hashes"] == [] and asked == [] and stats == []


async def test_every_frame_of_one_push_carries_its_own_word(sync_world):
    import re
    m = await _pair(sync_world)
    for data in (b"c" * BIG, V2):
        sync_world.write(REL, data)
        machine_push_lane.mark(MACHINE, AGENT, REL)
        await sync_world.quiet()
    words = [f["transfer"] for f in m.pushes(REL)]
    assert all(re.fullmatch("[0-9a-f]{12}", w) for w in words)
    assert len(words) > 2 and set(words[:-1]) == {words[0]} and words[-1] != words[0]


async def _given_up(world, monkeypatch, m) -> dict:
    """A tool's push the machine takes and does not answer in time, the link up:
    the frame it gave up on."""
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    _record(m)
    m.freeze()
    world.write(REL, V2)
    assert await _by_a_tool(world, m) is False
    return [msg for _ws, msg in m._held if msg.get("type") == "file_push"][-1]


def _cancel_heard_once(m, monkeypatch, done) -> None:
    """The machine hears the platform's cancel only once ``done()`` holds on its
    disk: the cancel comes after the commit, however long the write takes. It
    is held where the program's read loop hears it."""
    real = m._heard

    def after_the_commit(msg):
        if msg.get("type") != "file_push_cancel":
            return real(msg)

        async def later():
            await until(done)
            real(msg)

        m._track(later())
        return True

    monkeypatch.setattr(m, "_heard", after_the_commit)


async def _given_up_after_its_commit(world, monkeypatch, m) -> dict:
    """A tool's push the machine writes and whose answer it holds, the link up:
    the frame the platform gave up on, once the machine heard its cancel."""
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    _record(m)
    _cancel_heard_once(m, monkeypatch, lambda: m.holds(REL) == V2)
    m.control_open.clear()
    world.write(REL, V2)
    assert await _by_a_tool(world, m) is False
    await until(lambda: m.holds(REL) == V2 and any(f.get("type") == "file_push_cancel" for f in m.frames))
    return [f for f in m.frames if f.get("type") == "file_push" and f.get("action") == "write"][-1]


@pytest.mark.parametrize("cancel", ["before its commit", "after its commit"])
async def test_a_push_given_up_with_the_link_up_is_cancelled_and_an_ok_that_still_comes_lands(
        sync_world, monkeypatch, cancel):
    """The platform tells the machine to drop the push it gave up on. Heard
    before its commit, the push writes nothing and is answered dropped: what it
    carried ends. Heard after, the program answers the push's own ok, read as
    the landing."""
    m = await _pair(sync_world)
    if cancel == "before its commit":
        write = await _given_up(sync_world, monkeypatch, m)
        cancels = [msg for _ws, msg in m._held if msg.get("type") == "file_push_cancel"]
        assert cancels == [{"type": "file_push_cancel", "transfer": write["transfer"],
                            "command_id": write["command_id"]}]
        assert remote_file_flow._platform_ahead[KEY]["failed"] is True
        m.thaw()
        await sync_world.quiet()
        assert {"command_id": write["command_id"], "status": "dropped"}.items() <= next(
            f for f in m.sent if f.get("command_id") == write["command_id"]).items()
        assert m.holds(REL) == V1 and sync_world.base(REL) == sha(V1)
        assert remote_file_flow.unlanded_hashes(*KEY) == ()
        return
    write = await _given_up_after_its_commit(sync_world, monkeypatch, m)
    assert remote_file_flow._platform_ahead[KEY]["failed"] is True
    m.let_out()
    await sync_world.quiet()
    await until(lambda: sync_world.base(REL) == sha(V2))
    assert m.holds(REL) == V2 and KEY not in remote_file_flow._platform_ahead
    assert remote_file_flow.unlanded_hashes(*KEY) == ()
    assert [f["status"] for f in m.sent if f.get("command_id") == write["command_id"]] == ["ok", "ok"]
    # Its base row has the platform file's time, never a clock's now.
    assert sync_state_store.get_one(MACHINE, AGENT, REL)[1] == sync_world.path(REL).stat().st_mtime


async def test_a_push_the_machine_dropped_ends_what_it_carried(sync_world, monkeypatch):
    """The answer to a cancel when nothing was written: the machine cannot hold
    those bytes from that push."""
    m = await _pair(sync_world)
    write = await _given_up(sync_world, monkeypatch, m)
    assert sha(V2) in remote_file_flow.unlanded_hashes(*KEY)
    m._held.clear()
    m.thaw()
    await m.say({"type": "ack", "command_id": write["command_id"], "status": "dropped"})
    assert remote_file_flow.unlanded_hashes(*KEY) == ()
    assert m.holds(REL) == V1 and sync_world.base(REL) == sha(V1)


async def test_an_ok_after_a_dropped_is_the_landing_and_a_later_answer_changes_nothing(
        sync_world, monkeypatch, caplog):
    """The answers of a frame given up on are read in order: an ok that follows
    a dropped is the landing, so the platform knows those bytes there as its
    own. An answer after that changes nothing, said in one line."""
    import logging
    m = await _pair(sync_world)
    write = await _given_up(sync_world, monkeypatch, m)
    m._held.clear()
    m.thaw()
    cid = write["command_id"]
    await m.say({"type": "ack", "command_id": cid, "status": "dropped"})
    assert remote_file_flow.unlanded_hashes(*KEY) == () and sync_world.base(REL) == sha(V1)
    m.put(REL, V2)
    landed = {"type": "ack", "command_id": cid, "status": "ok", **_stat(m)}
    await m.say(landed)
    await until(lambda: sync_world.base(REL) == sha(V2))
    assert KEY not in remote_file_flow._platform_ahead
    with caplog.at_level(logging.INFO, logger="otodock.file-sync"):
        await m.say({"type": "ack", "command_id": cid, "status": "dropped"})
    assert [r.getMessage() for r in caplog.records if "given up on" in r.getMessage()] == [
        "the write of workspace/notes.md on m-1, given up on, answered dropped after ok: nothing changes"]
    assert sync_world.base(REL) == sha(V2)


async def test_a_settling_compares_the_copy_a_refusal_named_by_its_hash(sync_world, monkeypatch):
    """The program hashed the copy it refused for: a probe of that very copy is
    compared by that hash, and nothing is pulled."""
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.put(REL, EDIT)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert _left().verdict == remote_file_cache.THIRD and m.holds(REL) == EDIT
    assert not [f for f in m.frames if f.get("type") == "file_pull" and f.get("path") == REL]


@pytest.mark.parametrize("age", [OLD_S, 0.0], ids=["older than 5 s", "of this moment"])
@pytest.mark.parametrize("door", ["lane", "tool"])
async def test_a_blind_push_leaves_an_edit_nobody_has_seen(sync_world, door, age):
    """No record of the machine's copy: the push expects the copy it last held by
    its hash, whatever the edit's age, so it is refused and the path is left there.
    Its lane finds a third copy, and the merge it owes keeps the loser."""
    m = await _pair(sync_world)
    m.put(REL, EDIT, age=age)
    sync_world.write(REL, V2)
    await DOORS[door](sync_world, m)
    if door == "tool":
        assert m.holds(REL) == EDIT and _left() is not None
    await sync_world.quiet()
    _nothing_left(sync_world, m, V2, kept=[(REL, "conflict", EDIT)])


@pytest.mark.parametrize("edited", ["before the restart's save", "after the push"])
async def test_a_restart_between_a_save_and_its_push(sync_world, edited):
    """The save after the restart expects the copy last held there by its hash, so
    an edit made before it refuses it and is kept by the merge the lane owes. In
    the other order the edit comes last and stands."""
    m = await _pair(sync_world)
    _record(m)
    if edited == "before the restart's save":
        m.put(REL, EDIT)
    forget_what_a_restart_forgets()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    if edited == "after the push":
        assert m.holds(REL) == V2
        m.begin("s-1")
        m.put(REL, EDIT)
        await m.scan("s-1")
        await sync_world.quiet()
        assert sync_world.holds(REL) == EDIT
    else:
        _nothing_left(sync_world, m, V2, kept=[(REL, "conflict", EDIT)])


# -- a push the link cut --------------------------------------------------------------------------


async def _cut_push(world, m, door):
    """A push that left and never landed: the machine is frozen and its link drops."""
    _record(m)
    m.freeze()
    world.write(REL, V2)
    push = asyncio.ensure_future(_by_a_tool(world, m)) if door == "tool" else None
    if door == "lane":
        machine_push_lane.mark(MACHINE, AGENT, REL)
    await until(lambda: m._held)
    await m.drop()
    m._held.clear()
    if push is not None:
        assert await push is False
    await settle()
    m.thaw()


async def test_a_lanes_cut_push_waits_for_the_machine_and_then_finds_its_edit(sync_world):
    """The push again expects what the cut one did, so the edit refuses it. A
    merge of the two keeps the edit."""
    m = await _pair(sync_world)
    await _cut_push(sync_world, m, "lane")
    assert machine_push_lane.owed(MACHINE, AGENT, REL) == machine_push_lane.WRITE
    m.put(REL, EDIT)
    await m.connect()
    await sync_world.quiet()
    assert all(p["expect"] != "live" for p in m.pushes(REL))
    _nothing_left(sync_world, m, V2, kept=[(REL, "conflict", EDIT)])


async def test_a_tools_cut_push_is_owed_to_nobody(sync_world):
    """The mark knows what the machine held, and no name waits for its return."""
    m = await _pair(sync_world)
    was = _stat(m)
    await _cut_push(sync_world, m, "tool")
    mark = remote_file_flow._platform_ahead[KEY]
    assert (mark["machine"]["size"], mark["machine"]["mtime_ns"]) == (was["size"], was["mtime_ns"])
    assert machine_push_lane.owed(MACHINE, AGENT, REL) == ""
    await m.connect()
    await sync_world.quiet()
    assert m.holds(REL) == V1


async def test_a_tools_save_after_a_cut_push_keeps_the_machines_edit(sync_world):
    """The save expects what the cut push expected, so the edit refuses it, and the
    merge the lane owes keeps the edit."""
    m = await _pair(sync_world)
    await _cut_push(sync_world, m, "tool")
    m.put(REL, EDIT)
    await m.connect()
    sync_world.write(REL, V3)
    assert await _by_a_tool(sync_world, m) is False
    assert m.holds(REL) == EDIT
    await sync_world.quiet()
    _nothing_left(sync_world, m, V3, kept=[(REL, "conflict", EDIT)])


# -- what a failure leaves ----------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["lane", "tool", "merge"])
async def test_a_failed_push_marks_the_save_to_keep_at_every_door(sync_world, monkeypatch, door):
    """``failed`` keeps the save in the bin when the machine's copy changes later.
    ``stale`` stays for a save the machine refused."""
    m = await _pair(sync_world)
    sync_world.write(REL, V2)

    async def refused(*a, **kw):
        return False

    monkeypatch.setattr(sync_world.cm, "push_file", refused)
    await DOORS[door](sync_world, m)
    mark = remote_file_flow._platform_ahead[KEY]
    assert mark["failed"] is True and mark["stale"] is False and mark["machine"]["size"] == len(V1)


@pytest.mark.parametrize("door", ["lane", "merge", "tool"])
async def test_a_push_that_raises_is_a_failure_at_every_door(sync_world, monkeypatch, door):
    m = await _pair(sync_world)
    sync_world.write(REL, V2)

    async def broken(*a, **kw):
        raise RuntimeError("the push broke")

    monkeypatch.setattr(sync_world.cm, "push_file", broken)
    await DOORS[door](sync_world, m)
    assert KEY in remote_file_flow._platform_ahead


async def test_a_failed_re_push_leaves_the_mark_as_it_stood(sync_world, monkeypatch):
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    _mark(sync_world, m, machine={"exists": True, **_stat(m)})
    before = dict(remote_file_flow._platform_ahead[KEY])

    async def refused(*a, **kw):
        return False

    monkeypatch.setattr(sync_world.cm, "push_file", refused)
    await _by_a_read(sync_world, m)
    mark = remote_file_flow._platform_ahead[KEY]
    assert mark["machine"] == before["machine"] and mark["stale"] is False
    assert mark["retry_at"] > before["retry_at"]


async def test_a_failures_baseline_is_what_the_failed_push_expected(sync_world, monkeypatch):
    """The probe after the failure sees an edit made meanwhile. The read that pushes
    again expects what the failed push expected, so the edit refuses it, and the
    merge the lane owes keeps the edit."""
    m = await _pair(sync_world)
    _record(m)
    sync_world.write(REL, V2)
    real = sync_world.cm.push_file

    async def refused(*a, **kw):
        m.put(REL, EDIT)
        return False

    monkeypatch.setattr(sync_world.cm, "push_file", refused)
    assert await _by_a_tool(sync_world, m) is False
    assert remote_file_flow._platform_ahead[KEY]["machine"]["size"] == len(EDIT)
    monkeypatch.setattr(sync_world.cm, "push_file", real)
    await _by_a_read(sync_world, m)
    assert m.holds(REL) == EDIT
    await sync_world.quiet()
    _nothing_left(sync_world, m, V2, kept=[(REL, "conflict", EDIT)])


@pytest.mark.parametrize("door", ["lane", "merge", "tool", "read"])
async def test_a_landed_push_past_the_bins_size_is_a_base(sync_world, monkeypatch, door):
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    if door == "read":
        _mark(sync_world, m, machine={"exists": True, **_stat(m)})
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    await DOORS[door](sync_world, m)
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


async def test_a_push_whose_file_went_meanwhile_is_a_base_all_the_same(sync_world):
    m = await _pair(sync_world)
    m.freeze()
    sync_world.write(REL, V2)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await until(lambda: m._held)
    sync_world.path(REL).unlink()
    m.thaw()
    await sync_world.quiet()
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


# -- an ack that never came ----------------------------------------------------------------------------


async def _lost_ack(world, m):
    """The save (V2) landed on the machine, its ack went with the link."""
    _record(m)
    m.control_open.clear()
    await world.save(REL, V2)
    await until(lambda: m.holds(REL) == V2)
    await m.drop()
    m.let_out()
    await settle()


async def test_a_lost_ack_is_settled_by_the_lane_as_both_holding_the_save(sync_world):
    """The lane pushes again expecting the copy before, is refused by its own,
    compares the two and records them as equal at once. A merge then has nothing
    to do."""
    m = await _pair(sync_world)
    await _lost_ack(sync_world, m)
    assert sync_world.base(REL) == sha(V1)
    await m.connect()
    await sync_world.quiet()
    assert len(m.pushes(REL)) == 2 and sync_world.base(REL) == sha(V2)
    _nothing_left(sync_world, m, V2)
    await sync_world.merge(m)
    assert sync_world.base(REL) == sha(V2) and len(m.pushes(REL)) == 2
    _nothing_left(sync_world, m, V2)


@pytest.mark.parametrize("machine_edits", [False, True])
async def test_a_second_save_after_a_lost_ack(sync_world, machine_edits):
    """The lane settled the lost ack as both equal, so the second save's push
    expects the very copy it compared. It lands there, and an edit made since
    refuses it and is kept by the merge that follows."""
    m = await _pair(sync_world)
    await _lost_ack(sync_world, m)
    await m.connect()
    await sync_world.quiet()
    if machine_edits:
        m.put(REL, EDIT)
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert all(p["expect"] != "live" for p in m.pushes(REL))
    _nothing_left(sync_world, m, V3, kept=[(REL, "conflict", EDIT)] if machine_edits else [])


async def test_a_second_save_keeps_the_edit_the_first_was_refused_for(sync_world):
    """The first save found the edit and left the path. The lane finds a third
    copy and the merge it owes keeps the edit. The second save lands over the
    merge's copy, expecting it."""
    m = await _pair(sync_world)
    _record(m)
    m.put(REL, EDIT)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    _nothing_left(sync_world, m, V2, kept=[(REL, "conflict", EDIT)])
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert all(p["expect"] != "live" for p in m.pushes(REL))
    _nothing_left(sync_world, m, V3, kept=[(REL, "conflict", EDIT)])


@pytest.mark.parametrize("between", ["a merge", "the machine's report"])
async def test_a_second_save_after_the_refused_edit_was_settled(sync_world, between):
    """The other order: the edit is on the platform when the second save is made."""
    m = await _pair(sync_world)
    _record(m)
    m.begin("s-1")
    m.put(REL, EDIT, age=0)
    sync_world.write(REL, V2, age=3600)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert m.holds(REL) == EDIT
    if between == "a merge":
        await sync_world.merge(m)
    else:
        await m.scan("s-1")
        await sync_world.quiet()
    assert sync_world.holds(REL) == EDIT
    os.utime(m.path(REL), (1, 1))
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert sync_world.holds(REL) == V3


# -- two pushes of one path ------------------------------------------------------------------------------


async def test_two_chunked_pushes_of_one_path_never_both_land(sync_world):
    """They share the staging name. The hash check keeps a mix out of the
    file, and at least one of the two fails for nothing."""
    m = await _pair(sync_world)
    one, two = b"1" * BIG, b"2" * BIG
    ref = PathRef("agent_tree", REL)
    ok = await asyncio.gather(*(
        sync_world.cm.push_file(MACHINE, ref, data, agent_slug=AGENT) for data in (one, two)))
    assert not all(ok)
    assert m.holds(REL) in (V1, one, two)


async def test_the_lane_waits_for_a_tools_push_of_the_path(sync_world):
    """One after the other: the lane finds the machine holding the copy already."""
    m = await _pair(sync_world)
    m.freeze()
    sync_world.write(REL, V2)
    tool = asyncio.ensure_future(_by_a_tool(sync_world, m))
    await until(lambda: len(m._held) == 1)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await settle()
    assert len(m._held) == 1
    m.thaw()
    assert await tool
    await sync_world.quiet()
    assert m.holds(REL) == V2 and len(m.pushes(REL)) == 1


async def test_a_tools_save_that_meets_a_held_pair_lock_goes_by_the_lane(sync_world, monkeypatch):
    """It waits a while, then the machine's lane sends the copy as it is then."""
    from core.remote.sync import push
    monkeypatch.setattr(push, "PAIR_WAIT_S", 0.05)
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    async with push.pair(MACHINE, AGENT, REL):
        assert not await _by_a_tool(sync_world, m)
        assert machine_push_lane.owed(MACHINE, AGENT, REL) == machine_push_lane.WRITE
        assert not m.pushes(REL)
    await sync_world.quiet()
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


async def test_a_merge_waits_for_the_path_lock_a_tools_push_holds(sync_world, monkeypatch):
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    held = asyncio.Event()
    real = RemoteWorkspaceSyncMixin._sync_apply

    async def apply(self, run):
        held.set()
        return await real(self, run)

    monkeypatch.setattr(RemoteWorkspaceSyncMixin, "_sync_apply", apply)
    lock = await remote_file_cache._acquire_global_path_lock(AGENT, REL)
    async with lock:
        merge = asyncio.ensure_future(sync_world.merge(m))
        await asyncio.wait_for(held.wait(), 10)
        await settle()
        assert not m.pushes(REL)
    await merge
    assert len(m.pushes(REL)) == 1 and m.holds(REL) == V2


async def test_a_tools_push_takes_no_slot_of_the_gate_and_a_lanes_does(sync_world, monkeypatch):
    m = await _pair(sync_world)
    slots = [transfer_gate.slot(MACHINE, AGENT, f"workspace/{n}", BIG) for n in range(3)]
    for slot in slots:
        await slot.__aenter__()
    sync_world.write(REL, b"t" * BIG)
    assert await _by_a_tool(sync_world, m) is True
    sync_world.write("workspace/lane.bin", b"l" * BIG)
    machine_push_lane.mark(MACHINE, AGENT, "workspace/lane.bin")
    await settle()
    assert m.holds("workspace/lane.bin") is None
    for slot in slots:
        await slot.__aexit__(None, None, None)
    await sync_world.quiet()
    assert m.holds("workspace/lane.bin") == b"l" * BIG


# -- a delete -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["lane", "merge"])
async def test_a_delete_frame_names_the_path_and_what_it_expects(sync_world, door):
    """It is acked, and expects the copy the two last held (the lane's) or the copy
    the bin kept (the merge's): both are V1 here."""
    m = await _pair(sync_world)
    if door == "lane":
        await sync_world.delete(REL)
        await sync_world.quiet()
    else:
        sync_world.path(REL).unlink()
        file_bookkeeping.tombstone_path_sync(AGENT, REL)
        sync_world.in_step(m, "workspace/other.md", V1)
        await sync_world.merge(m)
        await until(lambda: m.pushes(REL, action="delete"))
    frame = m.pushes(REL, action="delete")[-1]
    assert set(frame) == {"type", "agent_slug", "action", "path", "path_kind", "expect", "command_id"}
    assert frame["path_kind"] == "agent_tree" and frame["expect"]["hashes"] == [sha(V1)]
    await until(lambda: m.holds(REL) is None)
    assert sync_world.base(REL) is None


async def test_a_dashboard_delete_keeps_an_edit_the_platform_has_not_seen(sync_world):
    """The delete expects the copy last held there by its hash, so the edit refuses
    it. The merge the lane owes then keeps the edit in the bin beside the
    platform's copy before it removes it, as a delete a person asked for does."""
    m = await _pair(sync_world)
    m.put(REL, EDIT)
    await sync_world.delete(REL)
    await sync_world.quiet()
    first = m.pushes(REL, action="delete")[0]
    assert first["expect"]["hashes"] == [sha(V1)]
    assert m.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1), (REL, "deleted", EDIT)]


async def test_a_file_written_after_the_delete_landed_stands(sync_world):
    m = await _pair(sync_world)
    m.begin("s-1")
    await sync_world.delete(REL)
    await sync_world.quiet()
    m.put(REL, EDIT, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == EDIT


async def test_a_delete_on_its_way_leaves_the_file_written_meanwhile(sync_world):
    """The frame was made before the file and expects the copy last held there, so
    the file refuses it and stays, and the scan reports it."""
    m = await _pair(sync_world)
    m.begin("s-1")
    m.freeze()
    await sync_world.delete(REL)
    await until(lambda: m._held)
    m.put(REL, EDIT, age=0)
    m.thaw()
    await sync_world.quiet()
    assert m.holds(REL) == EDIT
    await m.scan("s-1")
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == EDIT


def _answers(m, monkeypatch, action: str, fields: dict) -> None:
    """The machine answers every ``file_push`` of ``action`` with ``fields`` and
    writes nothing: an answer of H2b's program, played."""
    real = m._heard

    def answer(msg):
        if msg.get("type") == "file_push" and msg.get("action") == action:
            m.frames.append(msg)
            m._track(m.enqueue_send({"type": "ack", "command_id": msg.get("command_id"), **fields}))
            return True
        return real(msg)

    monkeypatch.setattr(m, "_heard", answer)


def _deleted_here() -> None:
    from storage.files import file_tombstones_store as tombstones
    tombstones.record(AGENT, REL, time.time(), origin="dashboard")


@pytest.mark.parametrize("there", [
    "the copy both held", "no file", "a folder", "an edit", "a name it cannot hold", "an engine home",
    "an error", "the link goes"])
async def test_a_deletes_ack_is_its_outcome(sync_world, monkeypatch, there):
    """Each row of 3.3's table. GONE ends the base, and notes a removal there when
    a file was removed. STALE leaves the copy, its base and the record, and the path
    left. A refusal and an error are FAILED: both stay, the merge decides. The link
    that goes is CUT: the name waits."""
    from core.remote.sync import landing, push
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    if there == "no file":
        m.remove(REL)
    elif there == "a folder":
        m.remove(REL)
        m.path(REL).mkdir()
    elif there == "an edit":
        m.put(REL, EDIT)
    elif there in ("a name it cannot hold", "an engine home"):
        _answers(m, monkeypatch, "delete", {"status": "rejected", "reason": "name" if "name" in there
                                            else "engine_home", "error": "refused"})
    elif there == "an error":
        _answers(m, monkeypatch, "delete", {"status": "error", "error": "OSError: [Errno 13] denied"})
    elif there == "the link goes":
        m.freeze()
    sync_world.path(REL).unlink()
    _deleted_here()
    sent = asyncio.ensure_future(push.send_delete(sync_world.cm, MACHINE, AGENT, REL, door=push.LANE))
    if there == "the link goes":
        await until(lambda: m._held)
        await m.drop()
    outcome = await sent
    want = {"the copy both held": push.Outcome.GONE, "no file": push.Outcome.GONE, "a folder": push.Outcome.GONE,
            "an edit": push.Outcome.STALE, "a name it cannot hold": push.Outcome.UNHOLDABLE,
            "an engine home": push.Outcome.FAILED, "an error": push.Outcome.FAILED,
            "the link goes": push.Outcome.CUT}[there]
    assert outcome is want
    gone = outcome is push.Outcome.GONE
    assert sync_world.base(REL) == (None if gone else sha(V1)) and sync_world.tombstone(REL) is not None
    removed = landing.removed_there(MACHINE, AGENT, REL)
    assert removed == (sync_world.tombstone(REL)["deleted_at_mtime"] if there == "the copy both held" else None)
    if there == "an edit":
        assert m.holds(REL) == EDIT and _left() is not None and _left().why == remote_file_cache.REFUSED
        assert machine_push_lane.owed(MACHINE, AGENT, REL) == machine_push_lane.DELETE
    elif there == "a folder":
        assert m.path(REL).is_dir()


async def test_a_lane_drains_deletes_as_independent_steps(sync_world):
    """Each delete holds its own pair's lock while it waits for its answer, apart
    from the lane's workers: deletes held up on as many paths as there are workers
    hold no other delete back."""
    import contextlib

    from core.remote.sync import push
    m = await _pair(sync_world)
    held = [f"workspace/held{n}.md" for n in range(machine_push_lane.WORKERS)]
    free = [f"workspace/free{n}.md" for n in range(3)]
    for rel in held + free:
        sync_world.in_step(m, rel, V1)
    async with contextlib.AsyncExitStack() as stack:
        for rel in held:
            await stack.enter_async_context(push.pair(MACHINE, AGENT, rel))
        for rel in held + free:
            sync_world.path(rel).unlink()
            machine_push_lane.mark(MACHINE, AGENT, rel, deleted=True)
        await until(lambda: all(m.holds(rel) is None for rel in free), timeout=10.0)
        assert all(m.holds(rel) == V1 for rel in held)
    await sync_world.quiet()
    assert all(m.holds(rel) is None and sync_world.base(rel) is None for rel in held + free)


@pytest.mark.parametrize("cancel", ["before its commit", "after its commit"])
async def test_a_delete_given_up_on_is_cancelled_and_an_ok_that_still_comes_is_its_outcome(
        sync_world, monkeypatch, cancel):
    """No answer in time with the link up: FAILED, and the machine is told to drop
    it (by its command id: a delete has no transfer). Heard before its commit,
    the delete removes nothing and is answered dropped. Heard after, the program
    answers the delete's own ok, read as GONE."""
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    m = await _pair(sync_world)
    if cancel == "before its commit":
        m.freeze()
    else:
        _cancel_heard_once(m, monkeypatch, lambda: m.holds(REL) is None)
        m.control_open.clear()
    await sync_world.delete(REL)
    if cancel == "before its commit":
        await until(lambda: any(msg.get("type") == "file_push_cancel" for _ws, msg in m._held))
        await sync_world.quiet()
        frames = [msg for _ws, msg in m._held]
    else:
        await until(lambda: m.holds(REL) is None and any(f.get("type") == "file_push_cancel" for f in m.frames))
        frames = m.frames
    delete = next(msg for msg in frames if msg.get("action") == "delete")
    cancel_frame = next(msg for msg in frames if msg.get("type") == "file_push_cancel")
    assert cancel_frame == {"type": "file_push_cancel", "command_id": delete["command_id"]}
    assert sync_world.base(REL) == sha(V1) and machine_push_lane.owed(MACHINE, AGENT, REL) == ""
    if cancel == "before its commit":
        m.thaw()
        await sync_world.quiet()
        assert [f["status"] for f in m.sent if f.get("command_id") == delete["command_id"]] == ["dropped"]
        assert sync_world.base(REL) == sha(V1) and m.holds(REL) == V1
    else:
        m.let_out()
        await sync_world.quiet()
        await until(lambda: sync_world.base(REL) is None)
        assert m.holds(REL) is None
        assert [f["status"] for f in m.sent if f.get("command_id") == delete["command_id"]] == ["ok", "ok"]


async def test_a_late_deletes_ok_leaves_the_base_of_a_push_that_landed_after_it(sync_world, monkeypatch):
    """A person deletes the file and restores it at once, while the machine's
    answers wait. The delete was given up on, so its ok comes late, after the
    restore's push went out: that push stands on the machine and keeps its base,
    however long the delete's own bookkeeping takes."""
    from core.remote.sync import landing
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    m = await _pair(sync_world)
    _cancel_heard_once(m, monkeypatch, lambda: m.holds(REL) is None)
    m.control_open.clear()
    await sync_world.delete(REL)
    await until(lambda: m.holds(REL) is None and any(f.get("type") == "file_push_cancel" for f in m.frames))
    assert sync_world.base(REL) == sha(V1)
    monkeypatch.setattr(config, "PUSH_STALL_S", 60.0)
    real = landing.record_read

    async def read_once_restored(agent_slug, rel_path):
        await until(lambda: sync_world.base(REL) == sha(V2))
        return await real(agent_slug, rel_path)

    monkeypatch.setattr(landing, "record_read", read_once_restored)
    await sync_world.save(REL, V2)
    await until(lambda: m.holds(REL) == V2)
    m.let_out()
    await sync_world.quiet()
    await settle()
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)
    assert landing.removed_there(*KEY) is None


async def test_a_late_deletes_ok_leaves_what_a_push_that_landed_after_it_noted(sync_world, monkeypatch):
    """The restore's push landed before the delete's late ok is read: the ok's
    bookkeeping leaves the push's record of the copy there and a path a merge left
    after it as they were. Other roads may settle the path later: what is judged
    is the bookkeeping alone, from its start to its end."""
    from core.remote.sync import push
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    m = await _pair(sync_world)
    _cancel_heard_once(m, monkeypatch, lambda: m.holds(REL) is None)
    m.control_open.clear()
    await sync_world.delete(REL)
    await until(lambda: m.holds(REL) is None and any(f.get("type") == "file_push_cancel" for f in m.frames))
    monkeypatch.setattr(config, "PUSH_STALL_S", 60.0)
    deleted = m.pushes(REL, action="delete")[0]["command_id"]
    await sync_world.save(REL, V2)
    await until(lambda: m.holds(REL) == V2 and any(
        f.get("type") == "ack" and f.get("command_id") != deleted for f in m.control))
    # The delete's answers wait on the link: the restore's ack is read first.
    late = [f for f in m.control if f.get("command_id") == deleted]
    m.control = deque(f for f in m.control if f.get("command_id") != deleted)
    m.let_out()
    await until(lambda: sync_world.base(REL) == sha(V2))
    record = remote_file_flow._pull_stat_records.get(KEY)
    assert record is not None and late
    remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    real, judged = push._gone, []

    def held():
        return (remote_file_flow._pull_stat_records.get(KEY),
                REL in remote_file_cache._merge_left.get((MACHINE, AGENT), ()))

    async def watched(*args, **kwargs):
        before = held()
        await real(*args, **kwargs)
        judged.append((before, held()))

    monkeypatch.setattr(push, "_gone", watched)
    for msg in late:
        await m.enqueue_send(msg)
    await sync_world.quiet()
    await settle()
    assert len(judged) == 1 and judged[0][0][0] == record and judged[0][1] == judged[0][0]
    assert sync_world.base(REL) == sha(V2)


async def test_a_file_made_there_after_a_late_delete_keeps_its_base(sync_world, monkeypatch):
    """The computer makes a file at the name after the delete, and its report
    comes behind the delete's late ok. It lands after the ok's bookkeeping, never
    inside it, so its base stays: both sides hold it in step."""
    from core.remote.sync import landing, push
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    m = await _pair(sync_world)
    m.begin("s-1")
    _cancel_heard_once(m, monkeypatch, lambda: m.holds(REL) is None)
    m.control_open.clear()
    await sync_world.delete(REL)
    await until(lambda: m.holds(REL) is None and any(f.get("type") == "file_push_cancel" for f in m.frames))
    m.put(REL, V3, age=0)
    assert [f["path"] for f in await m.scan("s-1")] == [REL]
    met: list = []
    stop = push.stop_for_report

    def stopping(*key):
        met.append(key)
        return stop(*key)

    monkeypatch.setattr(push, "stop_for_report", stopping)
    real, cleared = landing.clear_base, []

    async def clear_once_the_report_came(*key):
        # The ok's bookkeeping, before it ends the base: the report lands
        # meanwhile, or meets the bookkeeping's hold of the pair.
        if not cleared:
            cleared.append(key)
            await until(lambda: sync_world.base(REL) == sha(V3) or met)
        return await real(*key)

    monkeypatch.setattr(landing, "clear_base", clear_once_the_report_came)
    m.let_out()
    await sync_world.quiet()
    await settle()
    assert m.holds(REL) == sync_world.holds(REL) == V3 and sync_world.base(REL) == sha(V3)


async def test_a_late_deletes_ok_ends_only_the_pushes_noted_before_it(sync_world, monkeypatch):
    """The bound of a delete answered late is its own place, at its give-up: a
    push of the path noted after that is behind it on the machine too, so its
    hash stays the platform's own when the delete's ok is read."""
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    m = await _pair(sync_world)
    _cancel_heard_once(m, monkeypatch, lambda: m.holds(REL) is None)
    m.control_open.clear()
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, None, sha(V3))
    await sync_world.delete(REL)
    await until(lambda: m.holds(REL) is None and any(f.get("type") == "file_push_cancel" for f in m.frames))
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, None, UNANSWERED)
    m.let_out()
    await sync_world.quiet()
    await until(lambda: sync_world.base(REL) is None)
    assert remote_file_flow.unlanded_hashes(*KEY) == (UNANSWERED,)


@pytest.mark.parametrize("reason", ["name", "engine_home", "path", "action", "transfer"])
async def test_a_refusal_is_read_by_its_reason(sync_world, monkeypatch, reason):
    """A name the machine cannot hold is UNHOLDABLE and told once: nothing is sent
    again as a failure. Every other reason is a failed push: the save is marked to
    go again and kept should the machine's copy win."""
    m = await _pair(sync_world)
    _answers(m, monkeypatch, "write", {"status": "rejected", "reason": reason, "error": "refused"})
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    mark = remote_file_flow._platform_ahead.get(KEY)
    if reason == "name":
        assert mark is None and len(sync_world.notices) == 1
    else:
        assert mark is not None and mark["failed"] is True and not sync_world.notices
    assert m.holds(REL) == V1


@pytest.mark.parametrize("last", ["delete", "save"])
async def test_a_write_and_a_delete_of_one_path_end_as_the_last_one_said(sync_world, last):
    """The write's ack comes after the delete was asked for."""
    m = await _pair(sync_world)
    m.freeze()
    await sync_world.save(REL, V2)
    await until(lambda: m._held)
    await sync_world.delete(REL)
    if last == "save":
        await sync_world.save(REL, V3)
    m.thaw()
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == (V3 if last == "save" else None)


@pytest.mark.parametrize("order", ["deleted while it travels", "deleted before it left"])
async def test_an_upload_deleted_again(sync_world, order):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    m.freeze()
    if order == "deleted before it left":
        for n in range(machine_push_lane.WORKERS):
            sync_world.write(f"workspace/busy{n}.bin", b"x")
            machine_push_lane.mark(MACHINE, AGENT, f"workspace/busy{n}.bin")
        await until(lambda: len(m._held) == machine_push_lane.WORKERS)
    await sync_world.save(REL, V1)
    if order == "deleted while it travels":
        await until(lambda: m._held)
    await sync_world.delete(REL)
    m.thaw()
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.holds(REL) is None
    assert sync_world.base(REL) is None and sync_world.tombstone(REL) is not None
    await sync_world.merge(m)
    assert m.holds(REL) is None and sync_world.holds(REL) is None


def _dashboard(monkeypatch):
    """The files API's routes, called as a manager of the agent calls them."""
    from api.agents import files
    from auth.providers import UserContext
    from storage import database
    from storage.agents import agent_store
    monkeypatch.setattr(agent_store, "agent_exists", lambda name: name == AGENT)
    monkeypatch.setattr(database, "get_username_by_sub", lambda sub: "alice" if sub == "alice-sub" else None)
    return files, UserContext(sub="alice-sub", email="alice@test.com", name="Alice", role="creator",
                              agents=[AGENT], agent_roles={AGENT: "manager"})


FOLDER = "workspace/report"
FILES = [f"{FOLDER}/f{n}.md" for n in range(3)]


async def _a_folder(world, *, edited: bool = False):
    m = await world.machine()
    world.hold("s-1")
    for rel in FILES:
        world.in_step(m, rel, V1)
    if edited:
        m.put(FILES[1], EDIT)
    return m


def _deleted_paths(m) -> set[str]:
    return {f["path"] for f in m.frames if f.get("type") == "file_push" and f.get("action") == "delete"}


@pytest.mark.parametrize("edited", [False, True])
async def test_a_folder_deleted_in_the_dashboard_leaves_the_computers_at_once(sync_world, monkeypatch, edited):
    """One delete for each file it held, never the folder's path. One edited there
    is not the copy the two last held: its delete is refused, and the merge the lane
    then owes keeps the edit in the Recover bin (the delete is the later change)."""
    files, user = _dashboard(monkeypatch)
    m = await _a_folder(sync_world, edited=edited)
    await files.delete_agent_path(AGENT, files.DeleteRequest(path=FOLDER, recursive=True), user=user)
    await sync_world.quiet()
    assert _deleted_paths(m) == set(FILES) and all(m.holds(rel) is None for rel in FILES)
    kept = [(rel, data) for rel, _why, data in sync_world.binned()]
    assert ((FILES[1], EDIT) in kept) is edited


async def test_a_folder_deleted_in_the_dashboard_expects_each_files_own_kept_copy(sync_world, monkeypatch):
    """Each file's delete expects the copy that delete put into the Recover bin,
    never another file's."""
    files, user = _dashboard(monkeypatch)
    m = await _a_folder(sync_world)
    edits = {rel: f"the platform's own edit of {rel}".encode() for rel in FILES}
    for rel, data in edits.items():
        sync_world.write(rel, data)
    await files.delete_agent_path(AGENT, files.DeleteRequest(path=FOLDER, recursive=True), user=user)
    await sync_world.quiet()
    for rel in FILES:
        assert set(m.pushes(rel, action="delete")[0]["expect"]["hashes"]) == {sha(V1), sha(edits[rel])}
    assert all(m.holds(rel) is None for rel in FILES)


async def test_a_left_path_whose_copy_is_the_one_a_persons_delete_kept_goes_with_it(sync_world, monkeypatch):
    """The path was left, and the computer holds the very copy the person then
    deleted, which the Recover bin keeps: the lane's compare reads it as the
    platform's own, and the delete goes with no merge."""
    owed: list[str] = []
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: owed.append(agent_slug))
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    m.put(REL, V2)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    await sync_world.delete(REL)
    await sync_world.quiet()
    assert sha(V2) in m.pushes(REL, action="delete")[-1]["expect"]["hashes"]
    assert m.holds(REL) is None and not owed and _left() is None
    assert (REL, "deleted", V2) in sync_world.binned()


async def test_a_folder_renamed_in_the_dashboard_leaves_its_old_files_at_once(sync_world, monkeypatch):
    files, user = _dashboard(monkeypatch)
    m = await _a_folder(sync_world)
    await files.rename_agent_path(AGENT, files.RenameRequest(old_path=FOLDER, new_path="workspace/notes"),
                                  user=user)
    await sync_world.quiet()
    assert _deleted_paths(m) == set(FILES) and all(m.holds(rel) is None for rel in FILES)
    assert all(m.holds(rel.replace("report", "notes")) == V1 for rel in FILES)


async def test_a_folder_moved_in_the_dashboard_leaves_its_old_files_at_once(sync_world, monkeypatch):
    files, user = _dashboard(monkeypatch)
    m = await _a_folder(sync_world)
    sync_world.path("workspace/archive").mkdir()
    await files.move_agent_paths(AGENT, files.MovePathsRequest(src_paths=[FOLDER], dest_dir="workspace/archive"),
                                 user=user)
    await sync_world.quiet()
    assert _deleted_paths(m) == set(FILES) and all(m.holds(rel) is None for rel in FILES)
    assert all(m.holds(rel.replace("workspace/", "workspace/archive/")) == V1 for rel in FILES)


async def test_an_edit_inside_a_folder_deleted_in_the_dashboard_stands_when_it_is_reported(sync_world, monkeypatch):
    """The edit, made after the delete by the clocks, refuses its delete, so the
    files are still there at the turn's end. The compare decides as a merge does,
    and the edit stands on both sides."""
    files, user = _dashboard(monkeypatch)
    m = await _a_folder(sync_world)
    m.begin("s-1")
    m.put(FILES[1], EDIT, age=-60)
    await files.delete_agent_path(AGENT, files.DeleteRequest(path=FOLDER, recursive=True), user=user)
    await sync_world.quiet()
    assert m.holds(FILES[1]) == EDIT
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(FILES[1]) == m.holds(FILES[1]) == EDIT


async def test_a_name_held_by_its_base_is_not_pushed_though_the_machine_lost_the_file(sync_world):
    """The lane goes by the base alone. The next merge reads the machine's absence."""
    m = await _pair(sync_world)
    m.remove(REL)
    await sync_world.save(REL, V1)
    await sync_world.quiet()
    assert not m.pushes(REL) and m.holds(REL) is None


async def test_a_machine_that_holds_no_base_for_a_path_gets_the_push(sync_world):
    m = await _pair(sync_world)
    sync_state_store.clear_one(MACHINE, AGENT, REL)
    m.remove(REL)
    await sync_world.save(REL, V1)
    await sync_world.quiet()
    assert m.holds(REL) == V1 and sync_world.base(REL) == sha(V1)


async def test_a_tombstone_of_the_persons_delete_outlives_the_push_that_crossed_it(sync_world):
    """The remainder's (8): the push that was on its way leaves a base row newer
    than the delete's record."""
    m = await _pair(sync_world)
    m.freeze()
    sync_world.write(REL, V2)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await until(lambda: m._held)
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, 1.0, origin="dashboard")
    deleted_at = sync_world.tombstone(REL)["deleted_at"]
    m.thaw()
    await sync_world.quiet()
    assert sync_state_store.paths_for_agent(AGENT) == {}            # no such machine is paired here
    from storage.pg import get_conn
    with get_conn() as conn:
        row = conn.execute("SELECT updated_at FROM sync_state WHERE rel_path=%s", (REL,)).fetchone()
    assert row["updated_at"] > deleted_at


async def test_a_save_whose_push_the_link_cut_is_kept_when_the_machines_copy_wins(sync_world):
    """The machine was away long enough for its lane to forget the name: a read
    there takes the machine's changed copy, the save first in the bin."""
    m = await _pair(sync_world)
    await _cut_push(sync_world, m, "lane")
    assert remote_file_flow._platform_ahead[KEY]["failed"] is True
    machine_push_lane.reset()
    m.put(REL, EDIT)
    await m.connect()
    remote_file_flow.note_merged(MACHINE, AGENT)        # no restart: the pair had merged
    await _by_a_read(sync_world, m)
    assert sync_world.holds(REL) == EDIT and sync_world.binned() == [(REL, "conflict", V2)]


# -- the pair's lock ---------------------------------------------------------------------------------------


async def test_a_pair_asked_with_no_wait_is_not_taken_while_it_passes_to_a_waiter():
    """Released to a waiter, the lock reads as free until that waiter runs: a door
    that takes it only when it is free gets nothing, and does not wait."""
    from core.remote.sync import push
    async with push.pair(MACHINE, AGENT, REL) as first:
        assert first is not None
        waiter = asyncio.ensure_future(_hold_a_while(push))
        await asyncio.sleep(0)
    async with push.pair(MACHINE, AGENT, REL, wait=0, kind=push.PULLING) as none:
        assert none is None and not waiter.done()
    await waiter
    async with push.pair(MACHINE, AGENT, REL, wait=0) as free:
        assert free is not None


async def _hold_a_while(push) -> None:
    async with push.pair(MACHINE, AGENT, REL):
        await asyncio.sleep(0.5)


async def test_the_lanes_push_waits_for_the_pairs_lock_and_sends_the_copy_as_it_is_then(sync_world):
    """Two pushes of one path to one machine never run at once, and one that
    waited never sends bytes older than the platform's copy."""
    from core.remote.sync import push
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    async with push.pair(MACHINE, AGENT, REL) as got:
        assert got
        machine_push_lane.mark(MACHINE, AGENT, REL)
        await settle()
        assert not m.pushes(REL) and m.holds(REL) == V1
        sync_world.write(REL, V3)
    await sync_world.quiet()
    assert m.holds(REL) == V3 and len(m.pushes(REL)) == 1 and sync_world.base(REL) == sha(V3)


async def test_a_reads_re_push_that_finds_a_push_under_way_sends_nothing(sync_world):
    from core.remote.sync import push
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    _mark(sync_world, m, machine={"exists": True, **_stat(m)})
    async with push.pair(MACHINE, AGENT, REL):
        await _by_a_read(sync_world, m)
        assert not m.pushes(REL) and KEY in remote_file_flow._platform_ahead
        assert remote_file_flow._platform_ahead[KEY]["retry_at"] == 0.0


async def test_a_merges_push_that_meets_a_push_under_way_leaves_the_path_to_it(sync_world, monkeypatch):
    """The merge waits a while, then the path is the push's and the next merge's.
    A read meanwhile serves the platform's copy."""
    from core.remote.sync import push
    monkeypatch.setattr(push, "PAIR_WAIT_S", 0.05)
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    async with push.pair(MACHINE, AGENT, REL):
        await sync_world.merge(m)
        assert not m.pushes(REL) and m.holds(REL) == V1
        assert REL in remote_file_cache._merge_left.get((MACHINE, AGENT), ())
    await sync_world.merge(m)
    assert m.holds(REL) == V2 and sync_world.base(REL) == sha(V2)


async def test_a_delete_waits_for_a_push_of_the_path_to_the_machine(sync_world):
    from core.remote.sync import push
    m = await _pair(sync_world)
    async with push.pair(MACHINE, AGENT, REL):
        await sync_world.delete(REL)
        await settle()
        assert m.holds(REL) == V1 and not m.pushes(REL, action="delete")
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.base(REL) is None


async def test_a_merges_delete_leaves_a_file_a_save_brought_back_while_it_waited(sync_world, monkeypatch):
    """The merge planned the delete, and a dashboard save brought the file back
    before the delete took the pair's lock: the delete is not sent, and the
    save stands on the machine."""
    from core.remote.sync import push as push_owner
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")
    real = push_owner.send_delete

    async def save_first(cm, machine_id, agent_slug, rel_path, **kw):
        if kw.get("door") == push_owner.MERGE:
            await sync_world.save(REL, V2)
            await until(lambda: m.holds(REL) == V2)
        return await real(cm, machine_id, agent_slug, rel_path, **kw)

    monkeypatch.setattr(push_owner, "send_delete", save_first)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2


async def test_a_merges_delete_that_meets_a_push_under_way_is_left_to_the_next_merge(sync_world, monkeypatch):
    from core.remote.sync import push
    monkeypatch.setattr(push, "PAIR_WAIT_S", 0.05)
    m = await _pair(sync_world)
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, time.time(), origin="dashboard")
    async with push.pair(MACHINE, AGENT, REL):
        await sync_world.merge(m)
        assert m.holds(REL) == V1 and not sync_world.binned()
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) is None and sync_world.binned() == [(REL, "deleted", V1)]
