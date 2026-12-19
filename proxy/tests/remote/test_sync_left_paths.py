"""How the platform's copy travels to a machine when a path is left: a left path,
what a push that did not land expected and carried, who holds the pair's lock
and a report that comes, and both halves of a held pair. The shared world and
its helpers are those of ``test_sync_push_doors``."""

import asyncio
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import config
from core.remote import (
    machine_push_lane,
    remote_file_cache,
    remote_file_flow,
)
from core.remote.sync import told
from services.path_policy_v2 import PathRef
from storage.files import file_tombstones_store, sync_state_store
from tests.remote.sync_rig import (
    AGENT,
    MACHINE,
    REL,
    forget_what_a_restart_forgets,
    settle,
    sha,
    until,
)
from tests.remote.test_sync_push_doors import (
    BIG,
    EDIT,
    KEY,
    V1,
    V2,
    V3,
    _by_a_read,
    _by_a_tool,
    _by_the_lane,
    _gates,  # noqa: F401  (a fixture of this module's tests)
    _left,
    _lost_ack,
    _mark,
    _nothing_left,
    _pair,
    _record,
    _stat,
)

pytestmark = pytest.mark.asyncio

# -- a left path ---------------------------------------------------------------------------------


def _subs(monkeypatch) -> None:
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")


async def test_a_save_after_the_machines_own_report_lands(sync_world):
    """The record of the machine's copy is older than its report: the save may be
    refused by it once, and the lane finds the report's own bytes there and sends
    the save, expecting the copy it compared."""
    m = await _pair(sync_world)
    m.begin("s-1")
    m.put(REL, EDIT)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(REL) == EDIT
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert len(m.pushes(REL, action="write")) <= 2 and sync_world.base(REL) == sha(V2)
    _nothing_left(sync_world, m, V2)


@pytest.mark.parametrize("platform", ["changed", "the copy both held"])
async def test_a_left_path_the_machine_no_longer_holds(sync_world, platform):
    """A changed platform copy goes there with nothing to expect. The copy both
    held is an absence the merge it owes judges: removed here, kept in the bin."""
    m = await _pair(sync_world)
    sync_world.in_step(m, "workspace/other.md", V3)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    m.remove(REL)
    if platform == "changed":
        sync_world.write(REL, V2)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    if platform == "changed":
        _nothing_left(sync_world, m, V2)
    else:
        assert m.holds(REL) is None and sync_world.holds(REL) is None and _left() is None
        assert sync_world.binned() == [(REL, "deleted", V1)]


async def test_a_left_path_whose_copy_cannot_be_compared_waits_for_the_sweep(sync_world, monkeypatch):
    """No hash of the machine's copy (the program refuses one past its limit
    unhashed, and none comes by a pull): the path stays left. The sweep puts its
    name back a few times, the pause doubling, and then tells the person of the
    save once, the notice being written told only once it went out."""
    from core.remote.sync import push
    from satellite.transport import file_sync as program_sync
    _subs(monkeypatch)
    monkeypatch.setattr(push, "_machine_hash", AsyncMock(return_value=None))
    monkeypatch.setattr(program_sync, "max_file_size", lambda: len(V2))
    m = await _pair(sync_world)
    _record(m)
    m.put(REL, EDIT)
    await sync_world.save(REL, V2, writer="bob")
    await sync_world.quiet()
    entry = _left()
    assert m.holds(REL) == EDIT and entry is not None and entry.person == "sub-bob"
    for tries in range(1, push.SWEEP_TRIES + 1):
        entry.retry_at = 0.0
        await push.sweep(sync_world.cm)
        await sync_world.quiet()
        assert entry.tries == tries and m.holds(REL) == EDIT and not sync_world.notices
    await push.sweep(sync_world.cm)
    assert entry.tries == push.SWEEP_TRIES
    entry.made -= told.TELL_AFTER_S
    from services.notifications import notification_manager
    real = notification_manager.fire_notification
    monkeypatch.setattr(notification_manager, "fire_notification", AsyncMock(side_effect=RuntimeError))
    await push.sweep(sync_world.cm)
    assert not entry.told and not sync_world.notices
    monkeypatch.setattr(notification_manager, "fire_notification", real)
    await push.sweep(sync_world.cm)
    await push.sweep(sync_world.cm)
    assert entry.told and [(n["title"], n["body"], n["scope"], n["target"], n["source"])
                            for n in sync_world.notices] == [
        ("Not on a computer yet", "Your notes.md was not put on a computer because the file there was changed "
         "too. It waits until the two copies are compared.", "user", "sub-bob", "platform")]


async def test_a_third_copy_that_lasts_is_told_once_to_the_agents_managers(sync_world, monkeypatch):
    """The merge it owes cannot run: tried a few times, then its path is told."""
    from core.remote import machine_push_lane as lane_mod
    from core.remote.sync import push
    monkeypatch.setattr(lane_mod, "MERGE_RETRY_S", 0.0)
    monkeypatch.setattr(sync_world.layer, "sync_agent_in_background", AsyncMock(return_value=False))
    m = await _pair(sync_world)
    _record(m)
    m.put(REL, EDIT)
    sync_world.write(REL, V2)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    await until(lambda: _left() is not None and _left().tell_now)
    assert sync_world.layer.sync_agent_in_background.await_count == lane_mod.SETTLE_TRIES
    await push.sweep(sync_world.cm)
    await push.sweep(sync_world.cm)
    assert m.holds(REL) == EDIT and sync_world.holds(REL) == V2
    assert [(n["title"], n["body"], n["scope"], n["target"], n.get("audience")) for n in sync_world.notices] == [
        ("Not on a computer yet", "notes.md was not put on a computer because the file there was changed "
         "too. It waits until the two copies are compared.", "agent", AGENT, "manager")]


async def test_a_save_whose_push_failed_is_told_after_five_minutes_whatever_its_tries(sync_world, monkeypatch):
    from core.remote.sync import push
    _subs(monkeypatch)
    m = await _pair(sync_world)
    monkeypatch.setattr(sync_world.cm, "push_file", AsyncMock(return_value=False))
    await sync_world.save(REL, V2, writer="bob")
    await sync_world.quiet()
    mark = remote_file_flow._platform_ahead[KEY]
    await push.sweep(sync_world.cm)
    assert mark["tries"] < push.SWEEP_TRIES and not sync_world.notices
    mark["failed_at"] -= told.TELL_AFTER_S
    await push.sweep(sync_world.cm)
    assert m.holds(REL) == V1 and [(n["title"], n["body"]) for n in sync_world.notices] == [
        ("Not on a computer yet", "Your notes.md did not reach a computer and goes there at its next sync.")]


async def test_a_path_left_unread_is_told_as_one_that_could_not_be_read(sync_world, monkeypatch):
    from core.remote.sync import push
    _subs(monkeypatch)
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    entry = remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNREAD, person="sub-bob")
    entry.made -= told.TELL_AFTER_S
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    await push.sweep(sync_world.cm)
    assert m.holds(REL) == V1 and [(n["title"], n["body"]) for n in sync_world.notices] == [
        ("Not on a computer yet", "Your notes.md was not put on a computer because its copy there could not be "
                                  "read. It waits until the two copies can be compared.")]


async def test_a_failed_save_is_told_five_minutes_from_its_first_failure(sync_world, monkeypatch):
    """The sweep's tries fail the same save again: the notice still comes five
    minutes after the first failure, not after the last try."""
    from core.remote.sync import push
    _subs(monkeypatch)
    m = await _pair(sync_world)
    st = os.lstat(sync_world.write(REL, V2))
    fail = dict(machine={"exists": True, **_stat(m)}, failed=True)
    remote_file_cache.note_platform_ahead(MACHINE, AGENT, REL, st.st_size, st.st_mtime_ns, **fail)
    remote_file_flow._platform_ahead[KEY]["failed_at"] -= told.TELL_AFTER_S
    remote_file_cache.note_platform_ahead(MACHINE, AGENT, REL, st.st_size, st.st_mtime_ns, **fail)
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    await push.sweep(sync_world.cm)
    assert [n["body"] for n in sync_world.notices] == [
        "notes.md did not reach a computer and goes there at its next sync."]


async def test_a_failed_save_its_computer_may_no_longer_hold_is_not_told_as_on_its_way(sync_world, monkeypatch):
    """A save's push failed with the link up, a merge left the path, and the
    computer's person then loses the file. The lane does not send it again, and
    nobody is told the save goes there: its mark ends, and its left path stays,
    marked told, through the sweep's later rounds."""
    from core.remote.sync import push
    from services.remote import workspace_fanout
    _subs(monkeypatch)
    m = await _pair(sync_world)
    st = os.lstat(sync_world.write(REL, V2))
    remote_file_cache.note_platform_ahead(MACHINE, AGENT, REL, st.st_size, st.st_mtime_ns,
                                          machine={"exists": True, **_stat(m)}, failed=True)
    remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    asked: list[str] = []

    async def may_hold(machine_id, agent_slug, rel_path):
        asked.append(rel_path)
        return False

    monkeypatch.setattr(workspace_fanout, "machine_may_hold", may_hold)
    monkeypatch.setattr(machine_push_lane, "REJUDGE_AFTER_S", 0.0)
    await push.sweep(sync_world.cm)
    await sync_world.quiet()
    assert asked and m.holds(REL) == V1
    assert KEY not in remote_file_flow._platform_ahead and _left() is not None and _left().told
    monkeypatch.setattr(told, "TELL_AFTER_S", 0.0)
    for _ in range(3):
        await push.sweep(sync_world.cm)
        await sync_world.quiet()
    assert sync_world.notices == [] and m.holds(REL) == V1 and not m.pushes(REL)


async def test_a_save_after_a_dropped_name_and_its_role_given_back_leaves_the_edit_there(
        sync_world, monkeypatch):
    """A save is refused by an edit made on the computer, and the path is left. The
    computer's person loses the file, so the lane drops the name, and the role then
    comes back. A new save before the pair's next merge compares first: the edit
    stays there, for that merge to judge."""
    from core.remote.sync import push
    from services.remote import workspace_fanout
    _subs(monkeypatch)
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await _pair(sync_world)
    remote_file_flow._record_agent_stat(KEY, {"exists": True, **_stat(m)})
    m.put(REL, EDIT, age=60)
    sync_world.write(REL, V2)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert _left() is not None and told._changed_there(_left()) and m.holds(REL) == EDIT
    may = [False]

    async def may_hold(machine_id, agent_slug, rel_path):
        return may[0]

    monkeypatch.setattr(workspace_fanout, "machine_may_hold", may_hold)
    monkeypatch.setattr(machine_push_lane, "REJUDGE_AFTER_S", 0.0)
    push.to_lane(MACHINE, AGENT, REL)
    await sync_world.quiet()
    may[0] = True
    sync_world.write(REL, V3)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert m.holds(REL) == EDIT and _left() is not None
    assert not [f for f in m.pushes(REL) if f.get("expect") == "live"]


async def test_a_restart_after_a_dropped_name_leaves_what_is_there_not_known(sync_world, monkeypatch):
    """The path left there is memory: a restart forgets it with the drop. What the
    computer holds is not known for it: once the role is back, the next save
    expects the copy both held by its hash, and the edit refuses it and stays."""
    from core.remote.sync import push
    from services.remote import workspace_fanout
    _subs(monkeypatch)
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.put(REL, EDIT, age=60)
    sync_world.write(REL, V2)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert _left() is not None and m.holds(REL) == EDIT
    may = [False]

    async def may_hold(machine_id, agent_slug, rel_path):
        return may[0]

    monkeypatch.setattr(workspace_fanout, "machine_may_hold", may_hold)
    monkeypatch.setattr(machine_push_lane, "REJUDGE_AFTER_S", 0.0)
    push.to_lane(MACHINE, AGENT, REL)
    await sync_world.quiet()
    forget_what_a_restart_forgets()
    assert _left() is None
    may[0] = True
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert m.holds(REL) == EDIT and _left() is not None and _left().verdict == remote_file_cache.THIRD


async def test_a_refused_save_with_an_older_failed_mark_is_told_by_its_own_words(sync_world, monkeypatch):
    """A save's push failed once with the link up. The computer's agent then edits
    the file and the retry is refused: the path is left, changed on both sides. Its
    person reads that once, and never that the save goes there at its next sync."""
    from core.remote.sync import push
    _subs(monkeypatch)
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await _pair(sync_world)
    st = os.lstat(sync_world.write(REL, V2))
    remote_file_cache.note_platform_ahead(MACHINE, AGENT, REL, st.st_size, st.st_mtime_ns,
                                          machine={"exists": True, **_stat(m)}, failed=True)
    m.put(REL, EDIT, age=60)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    entry, mark = _left(), remote_file_flow._platform_ahead.get(KEY)
    assert entry is not None and entry.why == remote_file_cache.REFUSED and mark["failed"]
    monkeypatch.setattr(told, "TELL_AFTER_S", 0.0)
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    for _ in range(2):
        await push.sweep(sync_world.cm)
    assert [n["body"] for n in sync_world.notices] == [
        "notes.md was not put on a computer because the file there was changed too. "
        "It waits until the two copies are compared."]


async def _dropped_after_a_refusal(sync_world, monkeypatch):
    """A save refused by an edit nobody reported, the path left, and the computer's
    person then loses the file: the lane drops the name. The pair's merge has not run."""
    from core.remote.sync import push
    from services.remote import workspace_fanout
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await _pair(sync_world)
    remote_file_flow._record_agent_stat(KEY, {"exists": True, **_stat(m)})
    m.put(REL, EDIT, age=60)
    sync_world.write(REL, V2)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    may = [False]

    async def may_hold(machine_id, agent_slug, rel_path):
        return may[0]

    monkeypatch.setattr(workspace_fanout, "machine_may_hold", may_hold)
    monkeypatch.setattr(machine_push_lane, "REJUDGE_AFTER_S", 0.0)
    push.to_lane(MACHINE, AGENT, REL)
    await sync_world.quiet()
    return m, may


@pytest.mark.parametrize("dropped", [True, False], ids=["after a drop", "with no drop"])
async def test_a_later_save_that_waits_on_a_left_path_is_told_once(sync_world, monkeypatch, dropped):
    """The role comes back and a person saves again. The lane compares, finds the
    third copy and leaves the path for a merge that cannot run: its person is told
    once that the save waits, whether or not the path was dropped before."""
    from core.remote.sync import push
    _subs(monkeypatch)
    if dropped:
        m, may = await _dropped_after_a_refusal(sync_world, monkeypatch)
        assert _left().told
        may[0] = True
    else:
        monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
        m = await _pair(sync_world)
        remote_file_flow._record_agent_stat(KEY, {"exists": True, **_stat(m)})
        m.put(REL, EDIT, age=60)
        sync_world.write(REL, V2)
        machine_push_lane.mark(MACHINE, AGENT, REL)
        await sync_world.quiet()
    sync_world.write(REL, V3)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    entry = _left()
    assert entry is not None and not entry.told and m.holds(REL) == EDIT
    entry.tell_now = True                               # the merge's last try said it cannot settle it
    monkeypatch.setattr(told, "TELL_AFTER_S", 0.0)
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    for _ in range(2):
        await push.sweep(sync_world.cm)
    assert [n["body"] for n in sync_world.notices] == [
        "notes.md was not put on a computer because the file there was changed too. "
        "It waits until the two copies are compared."]


async def test_a_mark_told_with_its_entry_is_not_told_again_when_the_entry_ends(sync_world, monkeypatch):
    """A refused save with an older failed mark is told once, by its entry. When
    the left path then ends while the mark still says the push failed, nothing
    tells the save again."""
    from core.remote.sync import push
    _subs(monkeypatch)
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await _pair(sync_world)
    st = os.lstat(sync_world.write(REL, V2))
    remote_file_cache.note_platform_ahead(MACHINE, AGENT, REL, st.st_size, st.st_mtime_ns,
                                          machine={"exists": True, **_stat(m)}, failed=True)
    m.put(REL, EDIT, age=60)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert _left() is not None and remote_file_flow._platform_ahead[KEY]["failed"]
    monkeypatch.setattr(told, "TELL_AFTER_S", 0.0)
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    await push.sweep(sync_world.cm)
    remote_file_cache.drop_merge_left(MACHINE, AGENT, REL)
    await push.sweep(sync_world.cm)
    assert len(sync_world.notices) == 1


async def test_a_third_copy_the_compare_found_is_told_as_changed_there(sync_world, monkeypatch):
    """A merge left the path, and the lane's compare then found a third copy
    there: its person reads that the file there was changed too."""
    from core.remote.sync import push
    _subs(monkeypatch)
    await _pair(sync_world)
    sync_world.write(REL, V2)
    remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    entry = _left()
    entry.verdict = remote_file_cache.THIRD
    entry.made -= told.TELL_AFTER_S
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    await push.sweep(sync_world.cm)
    assert [n["body"] for n in sync_world.notices] == [
        "notes.md was not put on a computer because the file there was changed too. "
        "It waits until the two copies are compared."]


async def test_a_merges_push_that_keeps_failing_is_told_once_in_true_words(sync_world, monkeypatch):
    """A computer takes no push with its link up: the merge's push of a save fails
    and leaves its path, beside the save's failed mark. Its person gets one notice,
    and it says the save did not reach the computer."""
    from core.remote.sync import push
    _subs(monkeypatch)
    await _pair(sync_world)
    sync_world.write(REL, V2)
    m = sync_world.machines[0]
    monkeypatch.setattr(sync_world.cm, "push_file", AsyncMock(return_value=False))
    await sync_world.merge(m)
    assert _left() is not None and remote_file_flow._platform_ahead[KEY]["failed"]
    monkeypatch.setattr(told, "TELL_AFTER_S", 0.0)
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    for _ in range(2):
        await push.sweep(sync_world.cm)
    assert [n["body"] for n in sync_world.notices] == [
        "notes.md did not reach a computer and goes there at its next sync."]


@pytest.mark.parametrize(("why", "words"), [
    ("left by the merge", "notes.md did not reach a computer and goes there at its next sync."),
    ("unreadable there", "notes.md was not put on a computer because its copy there could not be read. "
                         "It waits until the two copies can be compared."),
])
async def test_a_path_a_merge_left_is_told_why_it_was_left(sync_world, monkeypatch, why, words):
    """A merge leaves a path it could not settle (a push it met, a pull that did
    not land), or one the computer could not read: each is told in its own words."""
    from core.remote.sync import push
    _subs(monkeypatch)
    await _pair(sync_world)
    sync_world.write(REL, V2)
    if why == "left by the merge":
        remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    else:
        remote_file_cache.note_merge_left(MACHINE, AGENT, [REL])
    _left().made -= told.TELL_AFTER_S
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    await push.sweep(sync_world.cm)
    assert [n["body"] for n in sync_world.notices] == [words]


async def test_a_left_path_whose_platform_copy_is_the_one_both_held_is_not_told(sync_world, monkeypatch):
    """Nothing of the platform waits there while its copy is the one the two last
    held: no notice. A save made since is told."""
    from core.remote.sync import push
    _subs(monkeypatch)
    await _pair(sync_world)
    entry = remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED, person="sub-bob")
    entry.made -= told.TELL_AFTER_S
    monkeypatch.setattr(push, "to_lane", lambda *key, person="", **_kw: None)
    await push.sweep(sync_world.cm)
    assert sync_world.notices == [] and not entry.told
    sync_world.write(REL, V2)
    await push.sweep(sync_world.cm)
    assert len(sync_world.notices) == 1 and entry.told


async def test_the_machines_list_counts_only_for_the_copy_the_probe_saw(sync_world, monkeypatch):
    """A large copy is compared by the machine's list. A list made before an edit
    there names the older bytes: it says nothing of the copy probed now."""
    from core.remote.sync import push
    m = await _pair(sync_world)
    listed = {"exists": True, **_stat(m)}
    monkeypatch.setattr(push, "_lists", {(MACHINE, AGENT): (time.monotonic(), {
        REL: {"path": REL, "hash": sha(V1), "stat": {k: listed[k] for k in ("size", "mtime_ns")}}})})
    assert await push._listed_hash(sync_world.cm, MACHINE, AGENT, REL, listed) == sha(V1)
    m.put(REL, EDIT, age=0)
    assert await push._listed_hash(sync_world.cm, MACHINE, AGENT, REL, {"exists": True, **_stat(m)}) is None


async def test_a_compare_whose_copy_moves_while_it_is_hashed_judges_the_copy_after(sync_world, monkeypatch):
    """The compare is bracketed by a second probe: a copy that moved while it was
    hashed is hashed once more, and the verdict holds for the probe after."""
    from core.remote.sync import push
    m = await _pair(sync_world)
    real, hashed = push._machine_hash, []

    async def then_an_edit(cm, machine_id, agent_slug, rel_path, probe):
        got = await real(cm, machine_id, agent_slug, rel_path, probe)
        if not hashed:
            m.put(REL, EDIT, age=0)
        hashed.append(got)
        return got

    monkeypatch.setattr(push, "_machine_hash", then_an_edit)
    first = {"exists": True, **_stat(m)}
    verdict, probe = await push.compare_for_read(sync_world.cm, MACHINE, AGENT, REL, first, sha(V2), sha(V1))
    assert hashed == [sha(V1), sha(EDIT)] and verdict == push.THIRD_COPY and probe == {"exists": True, **_stat(m)}


async def test_a_landed_push_ends_what_an_unlanded_one_expected_and_carried(sync_world):
    m = await _pair(sync_world)
    remote_file_cache.note_unlanded(MACHINE, AGENT, REL, _stat(m), "sha256:the bytes of a push with no answer")
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert m.holds(REL) == V2 and remote_file_cache._unlanded.get(KEY) is None


async def test_a_left_path_of_a_machine_away_for_an_hour_goes_and_costs_a_compare(sync_world, monkeypatch):
    """The lane's keep bounds the paths left on a machine that is away. What its
    copy is is known no better after: the next save there expects the copy both
    held by content, an edit there refuses it, and the path is left and compared
    again. Nothing is replaced."""
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await sync_world.machine()
    sync_world.hold("s-1")
    sync_world.in_step(m, REL, V1)
    m.put(REL, EDIT)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    machine_push_lane.mark(MACHINE, AGENT, "workspace/gone.md")
    await sync_world.quiet()
    await m.drop()
    monkeypatch.setattr(machine_push_lane, "NAMES_KEEP_S", 0.0)
    machine_push_lane.prune(set())
    assert _left() is None
    await m.connect()
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert m.holds(REL) == EDIT and _left() is not None and _left().verdict == remote_file_cache.THIRD


async def test_the_sweep_tries_a_left_path_five_times(sync_world, monkeypatch):
    from core.remote.sync import push
    await _pair(sync_world)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.UNJUDGED)
    tries: list[str] = []
    monkeypatch.setattr(push, "to_lane", lambda machine_id, agent_slug, rel_path, person="", **_kw: tries.append(rel_path))
    monkeypatch.setattr(push, "SWEEP_PAUSE_S", 0.0)
    for _ in range(push.SWEEP_TRIES + 2):
        await push.sweep(sync_world.cm)
    assert tries == [REL] * push.SWEEP_TRIES


async def test_the_sweep_sends_again_a_save_whose_push_failed_and_no_refused_one(sync_world, monkeypatch):
    """A refused save waits for its left path's settling. Sent again by the sweep,
    it would expect the very copy the refusal answered with."""
    from core.remote.sync import push
    m = await _pair(sync_world)
    other = "workspace/other.md"
    sync_world.in_step(m, other, V1)
    for rel, failed in ((REL, True), (other, False)):
        st = os.lstat(sync_world.write(rel, V2))
        remote_file_cache.note_platform_ahead(MACHINE, AGENT, rel, st.st_size, st.st_mtime_ns,
                                              machine={"exists": True, **_stat(m, rel)}, failed=failed,
                                              stale=not failed)
    sent: list[str] = []
    monkeypatch.setattr(push, "to_lane", lambda machine_id, agent_slug, rel_path, person="", **_kw: sent.append(rel_path))
    await push.sweep(sync_world.cm)
    assert sent == [REL]


async def test_a_save_whose_push_failed_with_the_link_up_is_sent_again_by_the_sweep(sync_world, monkeypatch):
    from core.remote.sync import push
    m = await _pair(sync_world)
    real = sync_world.cm.push_file
    monkeypatch.setattr(sync_world.cm, "push_file", AsyncMock(return_value=False))
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    assert remote_file_flow._platform_ahead[KEY]["failed"] is True and m.holds(REL) == V1
    monkeypatch.setattr(sync_world.cm, "push_file", real)
    await push.sweep(sync_world.cm)
    await sync_world.quiet()
    _nothing_left(sync_world, m, V2)


async def test_the_sweep_asks_again_whether_the_machine_may_hold_a_failed_save(sync_world, monkeypatch):
    """A save's push failed with the link up. Its person then loses the file there
    (a role change): the sweep's push of it asks first, and nothing goes."""
    from core.remote.sync import push
    from services.remote import workspace_fanout
    m = await _pair(sync_world)
    path = sync_world.write(REL, V2)
    st = os.lstat(path)
    remote_file_cache.note_platform_ahead(MACHINE, AGENT, REL, st.st_size, st.st_mtime_ns,
                                          machine={"exists": True, **_stat(m)}, failed=True)
    asked: list[str] = []

    async def may_hold(machine_id, agent_slug, rel_path):
        asked.append(rel_path)
        return False

    monkeypatch.setattr(workspace_fanout, "machine_may_hold", may_hold)
    await push.sweep(sync_world.cm)
    await sync_world.quiet()
    assert asked == [REL] and m.holds(REL) == V1 and m.pushes(REL) == []


async def test_a_newer_saves_person_and_mark_take_over_a_left_path(sync_world, monkeypatch):
    """The notice goes to whoever saved last, and the refusal stays known."""
    _subs(monkeypatch)
    monkeypatch.setattr(machine_push_lane, "_ensure_workers", lambda lane: None)      # nothing settles
    m = await _pair(sync_world)
    _record(m)
    m.put(REL, EDIT)
    stat = _stat(m)
    sync_world.write(REL, V2)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED, person="sub-alice")
    _mark(sync_world, m, machine={"exists": True, **stat}, stale=True)
    sync_world.write(REL, V3)
    _mark(sync_world, m)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED, person="sub-bob")
    mark = remote_file_flow._platform_ahead[KEY]
    assert mark["stale"] is True and mark["machine"] == {"exists": True, **stat}
    assert _left().person == "sub-bob"


async def test_a_report_of_the_machine_ends_a_left_path_only_when_it_says_what_it_holds(sync_world):
    from core.remote.sync import landing, push
    entry = remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    push.report_came(MACHINE, AGENT, REL, entry.at, ends=True)          # received before: nothing
    assert _left() is entry
    push.report_came(MACHINE, AGENT, REL, landing.receipt(), ends=False)
    assert _left() is entry and machine_push_lane.owed(MACHINE, AGENT, REL)
    push.report_came(MACHINE, AGENT, REL, landing.receipt(), ends=True)
    assert _left() is None


async def test_a_merge_ends_what_was_left_before_it_asked_and_in_its_scope_alone():
    from core.remote.sync import landing
    old = remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    other = remote_file_cache.leave(MACHINE, AGENT, "users/bob/workspace/b.md", remote_file_cache.REFUSED)
    asked = landing.receipt()
    young = remote_file_cache.leave(MACHINE, AGENT, "workspace/young.md", remote_file_cache.REFUSED)
    remote_file_cache.end_merged(MACHINE, AGENT, asked, lambda rel: not rel.startswith("users/"))
    left = remote_file_cache._merge_left[(MACHINE, AGENT)]
    assert old not in left.values() and left == {"users/bob/workspace/b.md": other, "workspace/young.md": young}


async def test_a_path_a_merge_leaves_again_outlives_that_merge():
    """A path left before a merge and left again by it (refused once more, not
    judged, met by another push) is younger than that merge: its end keeps it."""
    from core.remote.sync import landing
    entry = remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    asked = landing.receipt()
    remote_file_cache.note_merge_left(MACHINE, AGENT, [REL])
    remote_file_cache.note_merge_left_one(MACHINE, AGENT, REL)
    remote_file_cache.end_merged(MACHINE, AGENT, asked, lambda rel: True)
    assert _left() is entry and entry.why == remote_file_cache.REFUSED


EDIT2 = b"the agent's next edit, made while the merge ran"


def _the_merge_pushes(monkeypatch, then) -> list[str]:
    """``then()`` runs once, as a merge starts its push of REL."""
    from core.remote.sync import push
    real = push.push_platform_copy
    done: list[str] = []

    async def first(cm, machine_id, agent_slug, rel_path, *, door, **kw):
        if door == push.MERGE and rel_path == REL and not done:
            done.append(door)
            await then()
        return await real(cm, machine_id, agent_slug, rel_path, door=door, **kw)

    monkeypatch.setattr(push, "push_platform_copy", first)
    return done


def _kept_or_there(world, m, data) -> bool:
    return m.holds(REL) == data or any(kept == data for _p, _r, kept in world.binned())


@pytest.mark.parametrize("held_back", [True, False], ids=["the test's merge", "the merge the lane owes"])
async def test_a_merge_whose_push_is_refused_again_leaves_the_path_and_the_edit(
        sync_world, monkeypatch, held_back):
    """A save was refused and its path left. The merge pushes the save, the agent
    on the computer has edited once more, and the computer refuses again. The path
    stays left past that merge, so a read's push compares first, and the newest
    edit is still on the computer or in the Recover bin."""
    from core.remote.sync import push
    box: dict = {}

    async def the_agent_edits_again():
        box["m"].put(REL, EDIT2, age=0)

    done = _the_merge_pushes(monkeypatch, the_agent_edits_again)
    m = box["m"] = await _pair(sync_world)
    _record(m)
    m.put(REL, EDIT, age=0)
    if held_back:
        monkeypatch.setattr(push, "SETTLE_AT_ONCE", 0)
        monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
        sync_world.write(REL, V2)
        machine_push_lane.mark(MACHINE, AGENT, REL)
        await sync_world.quiet()
        assert _left() is not None and not done
        await sync_world.merge(m)
    else:
        await sync_world.save(REL, V2)
        await sync_world.quiet()
    assert done and sync_world.holds(REL) == V2
    assert _left() is not None or m.holds(REL) == V2
    await _by_a_read(sync_world, m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == V2 and _kept_or_there(sync_world, m, EDIT2)


@pytest.mark.parametrize("again", [_by_the_lane, _by_a_read], ids=["the sweep", "a read"])
async def test_a_merges_push_that_did_not_land_leaves_its_path_with_the_loser_kept(
        sync_world, monkeypatch, again):
    """Both changed and the platform's copy wins: the merge keeps the computer's
    copy, then pushes. A second save while the merge runs makes that push fail with
    the link up, and the kept copy is taken back. The path is left, so the push that
    follows compares first and keeps the computer's copy before it replaces it."""
    from core.remote.sync import push
    from storage.files import file_author_store

    async def a_second_save():
        sync_world.write(REL, V3)

    done = _the_merge_pushes(monkeypatch, a_second_save)
    m = await _pair(sync_world)
    m.put(REL, EDIT, age=300)
    sync_world.write(REL, V2)
    file_author_store.record(AGENT, REL, "bob")
    await sync_world.merge(m, username="alice")
    assert done and m.holds(REL) == EDIT and sync_world.binned() == []
    assert _left() is not None
    if again is _by_the_lane:
        await push.sweep(sync_world.cm)
    else:
        await again(sync_world, m)
    await sync_world.quiet()
    assert sync_world.holds(REL) == V3 and _kept_or_there(sync_world, m, EDIT)


async def _a_refused_save_older_than_the_edit(world):
    """The computer's agent edited the file after a person's save was made: the
    save is refused there, and the merge that settles the path pulls the
    computer's copy and keeps the save."""
    m = await _pair(world)
    _record(m)
    m.put(REL, EDIT, age=60)
    world.write(REL, V2, age=3600)
    return m


def _pulls_of_rel(world, monkeypatch, then) -> list[str]:
    """``then()`` runs once, as a pull of REL onto the platform starts, and its
    answer is the pull's when it is not None."""
    real = world.cm.pull_file_to_path
    done: list[str] = []

    async def pull(machine_id, ref, dest, **kw):
        if str(dest) == str(world.path(REL)) and not done:
            done.append("pull")
            answer = await then()
            if answer is not None:
                return answer
        return await real(machine_id, ref, dest, **kw)

    monkeypatch.setattr(world.cm, "pull_file_to_path", pull)
    return done


@pytest.mark.parametrize("again", [_by_the_lane, _by_a_read], ids=["a second save", "a read"])
async def test_a_merges_pull_that_did_not_land_leaves_the_path_and_the_edit(sync_world, monkeypatch, again):
    """A refused save's path is left. The merge judges the computer's copy the
    newer and pulls it, and the pull does not land. The path stays left, so the
    push that follows compares first: the computer's edit is there or kept."""
    from core.remote.sync import push
    monkeypatch.setattr(push, "SETTLE_AT_ONCE", 0)
    monkeypatch.setattr(machine_push_lane, "owe_settle", lambda machine_id, agent_slug: None)
    m = await _a_refused_save_older_than_the_edit(sync_world)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await sync_world.quiet()
    assert _left() is not None and m.holds(REL) == EDIT

    async def no_pull():
        return False

    done = _pulls_of_rel(sync_world, monkeypatch, no_pull)
    await sync_world.merge(m)
    assert done and _left() is not None and m.holds(REL) == EDIT and sync_world.holds(REL) == V2
    if again is _by_the_lane:
        sync_world.write(REL, V3)
    await again(sync_world, m)
    await sync_world.quiet()
    assert _kept_or_there(sync_world, m, EDIT)


async def test_a_link_that_drops_in_the_owed_merges_pull_keeps_the_computers_edit(sync_world, monkeypatch):
    """Nothing held back: the save is refused, the lane owes a merge, the merge
    pulls the computer's copy and the link drops in that pull. A save while the
    computer is away, then the computer is back: the edit is there or kept."""
    box: dict = {}

    async def the_link_drops():
        await box["m"].drop()

    done = _pulls_of_rel(sync_world, monkeypatch, the_link_drops)
    m = box["m"] = await _a_refused_save_older_than_the_edit(sync_world)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await until(lambda: done, 30)
    await until(lambda: not machine_push_lane._lanes[MACHINE].settling and not machine_push_lane._lanes[MACHINE].merging)
    assert m.holds(REL) == EDIT and _left() is not None
    await sync_world.save(REL, V3)
    await m.connect()
    await sync_world.quiet()
    assert _kept_or_there(sync_world, m, EDIT)


async def test_a_second_save_while_the_owed_merge_runs_keeps_the_computers_edit(sync_world, monkeypatch):
    """Nothing held back: the save is refused, the lane finds a third copy and owes
    a merge, and the person saves once more while that merge runs. Its push fails,
    and the path stays left: the computer's edit is still there or in the bin."""
    from core.remote.sync import push

    async def a_second_save():
        await sync_world.save(REL, V3)

    done = _the_merge_pushes(monkeypatch, a_second_save)
    m = await _pair(sync_world)
    _record(m)
    m.put(REL, EDIT, age=0)
    await sync_world.save(REL, V2)
    await sync_world.quiet()
    for _ in range(3):
        await push.sweep(sync_world.cm)
        await sync_world.quiet()
    assert done and sync_world.holds(REL) == V3 and _kept_or_there(sync_world, m, EDIT)


@pytest.mark.parametrize("machine", ["the copy both held", "a third copy"])
async def test_a_delete_of_a_left_path_goes_only_over_the_copy_both_held(sync_world, machine):
    """The lane compares first. Over a third copy nothing is sent, and the merge it
    owes keeps the machine's edit, which outlives a delete made before it."""
    m = await _pair(sync_world)
    sync_world.in_step(m, "workspace/other.md", V3)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    if machine == "a third copy":
        m.put(REL, EDIT, age=0)
    await sync_world.delete(REL)
    await sync_world.quiet()
    sent = m.pushes(REL, action="delete")
    assert (not sent) if machine == "a third copy" else sent
    assert _left() is None
    if machine == "a third copy":
        assert m.holds(REL) == sync_world.holds(REL) == EDIT
    else:
        assert m.holds(REL) is None and sync_world.holds(REL) is None


# -- what a push that did not land expected and carried -------------------------------------------


async def test_what_a_push_that_did_not_land_expected_and_carried_lasts_until_it_is_known():
    """A landed push ends both. A landed machine copy ends the stat alone: its
    report and a push's ack can be lost apart. A merge ends the stat of what it read."""
    from core.remote.sync import landing
    stat = {"size": 3, "mtime_ns": 9}
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, {"hashes": [], **stat}, "h1")
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, {"hashes": ["h1"]}, "h2")
    assert remote_file_flow.unlanded_expect(MACHINE, AGENT, REL) == {"exists": True, **stat}
    assert remote_file_flow.unlanded_hashes(MACHINE, AGENT, REL) == ("h1", "h2")
    remote_file_flow.end_unlanded(MACHINE, AGENT, REL, hashes=False)
    assert remote_file_flow.unlanded_expect(MACHINE, AGENT, REL) is None
    assert remote_file_flow.unlanded_hashes(MACHINE, AGENT, REL) == ("h1", "h2")
    remote_file_flow.note_unlanded(MACHINE, AGENT, "workspace/b.md", stat, "h3", link=3)
    asked = landing.receipt()
    remote_file_flow.note_unlanded(MACHINE, AGENT, "workspace/young.md", stat, "h4")
    remote_file_flow.end_unlanded_merged(MACHINE, AGENT, asked, lambda rel: True, link=3)
    assert remote_file_flow.unlanded_expect(MACHINE, AGENT, "workspace/b.md") is None
    assert remote_file_flow.unlanded_expect(MACHINE, AGENT, "workspace/young.md") == {"exists": True, **stat}
    remote_file_flow.end_unlanded(MACHINE, AGENT, "workspace/young.md", hashes=True)
    assert "workspace/young.md" not in remote_file_flow.unlanded_of(MACHINE, AGENT)
    remote_file_cache._unlanded.clear()


async def test_a_merge_ends_a_pushs_hashes_by_its_link_and_what_it_listed():
    """In its scope, noted before it asked: the hashes of a push on an earlier link
    end (that link's frames were dropped there). On the merge's own link they end
    only when it listed one of them or the platform's copy: a push still queued
    there may land after the list was made."""
    from core.remote.sync import landing
    for rel, h, link in (("workspace/old.md", "h1", 1), ("workspace/queued.md", "h2", 2),
                         ("workspace/listed.md", "h3", 2), ("workspace/same.md", "h4", 2),
                         ("users/bob/workspace/b.md", "h5", 1)):
        remote_file_flow.note_unlanded(MACHINE, AGENT, rel, None, h, link=link)
    asked = landing.receipt()
    remote_file_flow.note_unlanded(MACHINE, AGENT, "workspace/young.md", None, "h6", link=1)
    remote_file_flow.end_unlanded_merged(
        MACHINE, AGENT, asked, lambda rel: not rel.startswith("users/"), link=2,
        listed={"workspace/queued.md": "theirs", "workspace/listed.md": "h3", "workspace/same.md": "p"},
        platform={"workspace/queued.md": "p", "workspace/same.md": "p"})
    assert remote_file_flow.unlanded_of(MACHINE, AGENT) == {
        "workspace/queued.md": ("h2",), "users/bob/workspace/b.md": ("h5",), "workspace/young.md": ("h6",)}
    remote_file_cache._unlanded.clear()


async def _unanswered(world, m, data) -> None:
    """The machine holds ``data``, the bytes of a push of the platform's that got no answer."""
    m.put(REL, data)
    remote_file_flow.note_unlanded(MACHINE, AGENT, REL, None, sha(data))


async def test_a_merge_pushes_over_the_platforms_own_older_bytes(sync_world):
    """The push landed and its ack went with the link, and the machine's report of
    an edit it had made was applied here. The bytes there are the platform's own,
    so the edit goes there, and nothing is kept."""
    m = await _pair(sync_world)
    await _unanswered(sync_world, m, V2)
    sync_world.write(REL, EDIT)
    sync_state_store.record_one(MACHINE, AGENT, REL, sha(EDIT), time.time())
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == EDIT and not sync_world.binned()
    assert remote_file_flow.unlanded_hashes(MACHINE, AGENT, REL) == ()


@pytest.mark.parametrize("origin", ["dashboard", file_tombstones_store.SESSION_DELETE_ORIGIN])
async def test_a_delete_of_the_platforms_own_bytes_goes_only_with_a_copy_unless_asked(
        sync_world, monkeypatch, origin):
    """Newer by their clock than the delete, they are still the platform's own: an
    asked delete removes them with no copy needed. One nobody asked for keeps the
    file there when the bin cannot."""
    m = await _pair(sync_world)
    sync_world.in_step(m, "workspace/other.md", V3)
    await _unanswered(sync_world, m, V2)
    m.put(REL, V2, age=0)
    sync_world.path(REL).unlink()
    file_tombstones_store.record(AGENT, REL, time.time() - 60, origin=origin)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(REL) is None and not sync_world.binned()
    assert m.holds(REL) == (None if origin == "dashboard" else V2)


async def test_the_lane_sends_the_save_over_the_platforms_own_unanswered_bytes(sync_world):
    """The save expects the bytes a push carried that got no answer, so the
    program takes it at once, with nothing compared."""
    m = await _pair(sync_world)
    _record(m)
    await _unanswered(sync_world, m, V2)
    await sync_world.save(REL, V3)
    await sync_world.quiet()
    assert len(m.pushes(REL, action="write")) == 1
    assert sha(V2) in m.pushes(REL, action="write")[0]["expect"]["hashes"]
    _nothing_left(sync_world, m, V3)


# -- who holds the pair's lock, and a report that comes ---------------------------------------------


def _held_push(world, *, gone: bool):
    """The lane's push of REL held until let go. ``gone``: its last frame has gone,
    so a stop does not end it and it lands when let go. Else a stop ends it with
    nothing written there."""
    real = world.cm.push_file
    started, let_go = asyncio.Event(), asyncio.Event()

    async def push(machine_id, ref, source, *, stop=None, **kw):
        if ref.value != REL:
            return await real(machine_id, ref, source, stop=stop, **kw)
        started.set()
        waits = [asyncio.ensure_future(let_go.wait())]
        if stop is not None and not gone:
            waits.append(asyncio.ensure_future(stop.wait()))
        _done, pending = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        for waiting in pending:
            waiting.cancel()
        if not let_go.is_set():
            return False
        return await real(machine_id, ref, source, **kw)

    return push, started, let_go


@pytest.mark.parametrize("last_frame", ["not gone", "gone"])
async def test_a_report_that_comes_while_a_push_of_the_path_runs(sync_world, monkeypatch, last_frame):
    """The machine's edit is the newer. Its last frame not gone, the push stops
    with nothing written and the report lands, the save kept. Gone, the report
    waits for the push's ack: the push finds the edit it never expected and is
    refused, the report then lands nothing, and the compare puts the newer edit
    on both sides, the save kept."""
    m = await _pair(sync_world)
    m.begin("s-1")
    m.put(REL, EDIT, age=-60)
    changes = await m.look("s-1")
    push, started, let_go = _held_push(sync_world, gone=last_frame == "gone")
    monkeypatch.setattr(sync_world.cm, "push_file", push)
    await sync_world.save(REL, V2)
    await asyncio.wait_for(started.wait(), 10)
    await m.tell("s-1", changes)
    if last_frame == "gone":
        await settle()
        assert sync_world.holds(REL) == V2 and m.holds(REL) == EDIT
        let_go.set()
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == EDIT and sync_world.binned() == [(REL, "conflict", V2)]
    assert _left() is None


async def test_a_read_meets_a_push_of_the_path_with_the_platforms_copy(sync_world, monkeypatch):
    """It pulls nothing and never waits: the push lands the platform's copy there."""
    m = await _pair(sync_world)
    m.put(REL, EDIT)
    push, started, let_go = _held_push(sync_world, gone=True)
    monkeypatch.setattr(sync_world.cm, "push_file", push)
    await sync_world.save(REL, V2)
    await asyncio.wait_for(started.wait(), 10)
    pulls = [f for f in m.frames if f.get("type") == "file_pull"]
    assert await remote_file_flow.pull_through("s-1", REL) is not None
    assert [f for f in m.frames if f.get("type") == "file_pull"] == pulls
    let_go.set()
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2


async def test_a_merges_pull_waits_for_a_push_of_the_path_then_leaves_it(sync_world, monkeypatch):
    from core.remote.sync import push
    monkeypatch.setattr(push, "PAIR_WAIT_S", 0.05)
    m = await _pair(sync_world)
    sync_world.in_step(m, "workspace/other.md", V3)
    m.put(REL, EDIT)
    async with push.pair(MACHINE, AGENT, REL):
        await sync_world.merge(m)
        assert sync_world.holds(REL) == V1 and REL in remote_file_cache._merge_left.get((MACHINE, AGENT), {})
    await sync_world.merge(m)
    assert sync_world.holds(REL) == EDIT


async def test_a_report_of_a_path_the_lane_settles_waits_for_its_compare(sync_world, monkeypatch):
    """The machine's older edit of a path left for a compare, whose platform copy
    is a newer save: its report lands nothing and does not stop the settling.
    The compare decides by the clocks: the newer save stands on both sides, and
    the edit is kept in the Recover bin."""
    from core.remote.sync import push
    real, comparing, let_go = push._machine_hash, asyncio.Event(), asyncio.Event()

    async def held_compare(*a, **kw):
        comparing.set()
        await let_go.wait()
        return await real(*a, **kw)

    monkeypatch.setattr(push, "_machine_hash", held_compare)
    m = await _pair(sync_world)
    _record(m)
    m.begin("s-1")
    m.put(REL, EDIT)
    changes = await m.look("s-1")
    sync_world.write(REL, V2)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await asyncio.wait_for(comparing.wait(), 10)
    await m.tell("s-1", changes)
    await settle()
    assert not push.holder(MACHINE, AGENT, REL).stop.is_set() and sync_world.holds(REL) == V2
    let_go.set()
    await sync_world.quiet()
    # The merge the lane owes, run now in case its own start still waits.
    assert await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == V2 and _left() is None
    assert (REL, "conflict", EDIT) in sync_world.binned()


async def test_a_report_over_the_copy_the_two_last_held_stops_the_settling_of_its_path(sync_world, monkeypatch):
    """The machine's edit of a path left for a compare, whose platform copy is the
    one the two last held: its report tells the lane's settling to stop between
    two steps, lands, and settles the path. No write goes to the machine."""
    from core.remote.sync import push
    real, comparing, let_go = push._machine_hash, asyncio.Event(), asyncio.Event()

    async def held_compare(*a, **kw):
        comparing.set()
        await let_go.wait()
        return await real(*a, **kw)

    monkeypatch.setattr(push, "_machine_hash", held_compare)
    m = await _pair(sync_world)
    _record(m)
    m.begin("s-1")
    m.put(REL, EDIT)
    changes = await m.look("s-1")
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    machine_push_lane.mark(MACHINE, AGENT, REL)
    await asyncio.wait_for(comparing.wait(), 10)
    settling = push.holder(MACHINE, AGENT, REL)
    assert settling is not None and settling.kind == push.SETTLING
    await m.tell("s-1", changes)
    await until(settling.stop.is_set)
    let_go.set()
    await sync_world.quiet()
    assert m.holds(REL) == sync_world.holds(REL) == EDIT and _left() is None
    assert not m.pushes(REL, action="write") and not sync_world.binned()


async def test_reports_behind_one_push_of_their_path_never_hold_every_slot(sync_world, monkeypatch):
    """More of them than a machine's slots wait for one push, and all are judged
    once it is answered: none takes a slot again after its wait. The push finds
    the edits it never expected and is refused, and the compare puts the last,
    the newest, on both sides."""
    import config
    m = await _pair(sync_world)
    m.begin("s-1")
    push, started, let_go = _held_push(sync_world, gone=True)
    monkeypatch.setattr(sync_world.cm, "push_file", push)
    await sync_world.save(REL, V2)
    await asyncio.wait_for(started.wait(), 10)
    last = config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE
    for n in range(last + 1):
        m.put(REL, EDIT + bytes([n]), age=-60 - n)
        await m.tell("s-1", await m.look("s-1"))
    await settle()
    let_go.set()
    await asyncio.wait_for(sync_world.quiet(), 30)
    assert m.holds(REL) == sync_world.holds(REL) == EDIT + bytes([last])
    assert (REL, "conflict", V2) in sync_world.binned()


async def test_a_report_of_another_path_lands_while_reports_wait_for_every_slots_push(sync_world, monkeypatch):
    """As many reports as a machine has slots wait, each for a push of its own path:
    they gave their slots back, so a report of a fifth path lands meanwhile."""
    from core.remote.sync import push as push_owner
    slots = config.SAT_FILE_CHANGED_CONCURRENCY_PER_MACHINE
    monkeypatch.setattr(machine_push_lane, "WORKERS", slots)
    paths = [f"workspace/w{n}.md" for n in range(slots)]
    other = "workspace/other.md"
    m = await _pair(sync_world)
    for rel in [*paths, other]:
        sync_world.in_step(m, rel, V1)
    m.begin("s-1")
    real, held, let_go = sync_world.cm.push_file, set(), asyncio.Event()

    async def push(machine_id, ref, source, *, stop=None, **kw):
        if ref.value in paths:
            held.add(ref.value)
            await let_go.wait()
        return await real(machine_id, ref, source, **kw)

    monkeypatch.setattr(sync_world.cm, "push_file", push)
    met: list[str] = []
    real_stop = push_owner.stop_for_report
    monkeypatch.setattr(push_owner, "stop_for_report", lambda *a: met.append(a[2]) or real_stop(*a))
    for rel in paths:
        await sync_world.save(rel, V2)
    await until(lambda: held == set(paths))
    for rel in paths:
        m.put(rel, EDIT, age=-60)                  # each the newer of its two
    await m.tell("s-1", await m.look("s-1"))
    await until(lambda: sorted(met) == paths)
    m.put(other, EDIT)
    await m.tell("s-1", await m.look("s-1"))
    await until(lambda: sync_world.holds(other) == EDIT, timeout=10)
    assert all(sync_world.holds(rel) == V2 for rel in paths)
    let_go.set()
    await asyncio.wait_for(sync_world.quiet(), 30)


@pytest.mark.parametrize("last_frame", ["not gone", "gone"])
async def test_a_stopped_push_writes_nothing_before_its_last_frame(sync_world, last_frame):
    """A stop before the last frame ends the push, and the machine never puts the
    file in place. After it, the push waits for its ack and lands."""
    from services.infra import safe_fs
    m = await _pair(sync_world)
    data = b"x" * BIG if last_frame == "not gone" else V2
    sync_world.write(REL, data)
    stop = asyncio.Event()
    if last_frame == "not gone":
        m.freeze()
    else:
        m.control_open.clear()
    fd = os.open(sync_world.path(REL), os.O_RDONLY)
    try:
        sending = asyncio.ensure_future(sync_world.cm.push_file(
            MACHINE, PathRef("agent_tree", REL), Path(safe_fs.fd_path(fd)), agent_slug=AGENT, stop=stop))
        if last_frame == "not gone":
            await until(lambda: m._buffered > 0)            # its first frame is on the wire
        else:
            await until(lambda: m.holds(REL) == V2)
        stop.set()
        await settle()
        if last_frame == "gone":
            assert not sending.done()
            m.let_out()
        assert await sending is (last_frame == "gone")
    finally:
        os.close(fd)
    m.thaw()
    await sync_world.quiet()
    assert m.holds(REL) == (V1 if last_frame == "not gone" else V2)


@pytest.mark.parametrize("compared", [True, False], ids=["compared", "too large to compare here"])
async def test_a_read_of_a_left_path_says_the_clash_to_its_caller(sync_world, monkeypatch, compared):
    """Proven when the read's compare found a third copy there, else being compared."""
    from core.remote.sync import push
    monkeypatch.setattr(machine_push_lane, "_ensure_workers", lambda lane: None)       # nothing settles
    if not compared:
        monkeypatch.setattr(push, "COMPARE_PULL_MAX", 4)
    m = await _pair(sync_world)
    m.put(REL, EDIT)
    sync_world.write(REL, V2)
    remote_file_cache.leave(MACHINE, AGENT, REL, remote_file_cache.REFUSED)
    clash: list = []
    assert await remote_file_flow.pull_through("s-1", REL, clash=clash) is not None
    assert clash == [(REL, compared)] and sync_world.holds(REL) == V2


# -- H2b, both halves ---------------------------------------------------------------------------


@pytest.fixture
def held_hash(monkeypatch):
    """The program's hash of the copy a push would replace, held in its writer's
    thread until the test lets it go: ``(reached, go_on)``."""
    import threading

    from satellite.transport import file_sync as program_sync
    reached, go_on = threading.Event(), threading.Event()
    real = program_sync.hash_for_gate

    def held(*a, **kw):
        reached.set()
        go_on.wait(60)
        return real(*a, **kw)

    monkeypatch.setattr(program_sync, "hash_for_gate", held)
    yield reached, go_on
    go_on.set()


def _answers_to(m, frame: dict) -> list[str]:
    """What the machine answered the frame's command id, in order."""
    return [f["status"] for f in m.sent if f.get("type") == "ack" and f.get("command_id") == frame["command_id"]]


async def test_a_push_given_up_while_its_hash_runs_never_lands_after_an_undo_and_a_merge(
        sync_world, monkeypatch, held_hash):
    """A push given up with the link up is dropped at its commit: the undo and the merge in step stand."""
    reached, go_on = held_hash
    monkeypatch.setattr(config, "PUSH_STALL_S", 0.2)
    m = await _pair(sync_world)
    _record(m)
    sync_world.write(REL, V2)
    assert await _by_a_tool(sync_world, m) is False
    await until(reached.is_set)
    write = m.pushes(REL, action="write")[-1]
    await sync_world.save(REL, V1)
    await machine_push_lane.drain(60.0)
    assert await sync_world.merge(m)
    go_on.set()
    await sync_world.quiet()
    assert m.holds(REL) == V1 and sync_world.base(REL) == sha(V1)
    assert {"type": "file_push_cancel", "transfer": write["transfer"], "command_id": write["command_id"]} in m.frames
    assert _answers_to(m, write) == ["dropped"]
    await sync_world.merge(m)
    await sync_world.quiet()
    _nothing_left(sync_world, m, V1)
    assert not [f for f in m.frames if f.get("type") == "file_pull" and f.get("path") == REL]


async def test_a_push_queued_over_a_restart_never_lands_over_the_newer_save(sync_world, held_hash):
    """The link's end voids the push queued on it, so the save made after the restart lands and stays."""
    reached, go_on = held_hash
    m = await _pair(sync_world)
    sync_world.write(REL, V2)
    first = asyncio.ensure_future(_by_a_tool(sync_world, m))
    await until(reached.is_set)
    await m.drop()
    assert await first is False
    forget_what_a_restart_forgets()
    await m.connect()
    await sync_world.save(REL, V3)
    await until(lambda: len(m.pushes(REL, action="write")) == 2)
    lost, newer = m.pushes(REL, action="write")
    go_on.set()
    await sync_world.quiet()
    assert m.holds(REL) == V3 and sync_world.base(REL) == sha(V3)
    assert _answers_to(m, lost) == [] and _answers_to(m, newer) == ["ok"]
    await sync_world.merge(m)
    await sync_world.quiet()
    _nothing_left(sync_world, m, V3)


@pytest.mark.parametrize("edited", [False, True])
async def test_saves_after_a_lost_ack_expect_its_bytes_and_never_replace_an_edit(sync_world, edited):
    """The next save expects the lost push's bytes and lands over them; an edit there refuses it and is kept."""
    m = await _pair(sync_world)
    await _lost_ack(sync_world, m)
    if edited:
        m.put(REL, EDIT)
    await sync_world.save(REL, V3)
    await m.connect()
    await sync_world.quiet()
    await sync_world.save(REL, b"the fourth version")
    await sync_world.quiet()
    lost, second, *rest = m.pushes(REL, action="write")
    assert sha(V2) in second["expect"]["hashes"]
    if edited:
        assert _answers_to(m, second) == ["stale"] and m.holds(REL) != EDIT
        _nothing_left(sync_world, m, b"the fourth version", kept=[(REL, "conflict", EDIT)])
    else:
        assert [_answers_to(m, p) for p in (lost, second, *rest)] == [["ok"], ["ok"], ["ok"]]
        _nothing_left(sync_world, m, b"the fourth version")


@pytest.mark.parametrize("first", ["the upload", "the delete"])
async def test_an_upload_and_a_delete_in_either_order_lose_no_copy(sync_world, first):
    """The delete expects the copy last held. Heard after the upload landed, it
    removes it, and the upload is in the bin. Sent while the upload's report is
    on its way, it is refused there, and the upload's report lands nothing: the
    compare decides as a merge does, the delete made after the upload stands on
    both sides, and both copies are in the bin. The crossing is held by the
    machine's answers: the report and the delete's refusal stay on it until
    both are there, and leave in the order the program queued them."""
    m = await _pair(sync_world)
    m.begin("s-1")
    m.put(REL, V2)
    m.control_open.clear()
    reported = await m.scan("s-1")
    if first == "the upload":
        m.let_out()
        await sync_world.quiet()
        assert sync_world.holds(REL) == V2
        await sync_world.delete(REL)
    else:
        await sync_world.delete(REL)
        await until(lambda: m.pushes(REL, action="delete"))
        delete = m.pushes(REL, action="delete")[0]
        await until(lambda: any(f.get("command_id") == delete["command_id"] for f in m.control))
        assert [f.get("type") for f in m.control] == ["file_changed", "ack"]
        m.let_out()
    await sync_world.quiet()
    kept = [(REL, "deleted", V2)] if first == "the upload" else [(REL, "deleted", V1), (REL, "deleted", V2)]
    # A crossing can leave the path for a merge to compare: each round is read after one.
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
        _nothing_left(sync_world, m, None, kept=kept)
        assert sync_world.base(REL) is None and sync_world.tombstone(REL) is not None
    delete = m.pushes(REL, action="delete")[0]
    # After the landing, the record holds the size and time the report named.
    landed = {"size": len(V2), "mtime_ns": reported[0]["mtime_ns"]} if first == "the upload" else {}
    assert delete.get("expect") == {"hashes": [sha(V2 if first == "the upload" else V1)], **landed}
    assert _answers_to(m, delete) == (["ok"] if first == "the upload" else ["stale"])
