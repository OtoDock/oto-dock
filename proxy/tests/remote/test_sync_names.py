"""Names a machine's filesystem cannot hold, or cannot hold apart: case folding
machines (Windows, macOS), which are asked and never assumed, and Windows' own
names.

A test whose docstring starts with "Loses a file" states an answer that loses or
replaces one. It changes with that answer.
"""

import asyncio
import os
import time

import pytest

from core.remote import machine_push_lane
from core.remote.remote_workspace_sync import RemoteWorkspaceSyncMixin
from core.remote.sync import told
from services.infra import file_bookkeeping
from storage.files import file_author_store, sync_state_store
from tests.remote.sync_rig import (
    AGENT,
    MACHINE,
    OTHER,
    forget_what_a_restart_forgets,
    sha,
    until,
)

pytestmark = pytest.mark.asyncio

UPPER, LOWER = "workspace/Report.md", "workspace/report.md"
V1, V2 = b"the first version", b"the second version"


async def _mac(world, machine_id=MACHINE, **kw):
    return await world.machine(machine_id, os_name="darwin", folds=True, **kw)


def _finds(m, rel: str) -> bytes | None:
    """What the machine's filesystem finds under ``rel``, whatever case it stores it in."""
    return m.holds(m.stored_name(rel))


def _one_at_a_time(monkeypatch, order) -> None:
    """A merge's actions run one after another, sorted by ``order``."""
    real = RemoteWorkspaceSyncMixin._sync_apply_windowed

    async def apply(self, run, action):
        mine = sorted(run.plan.actions, key=order).index(action)
        await until(lambda: run.n["done"] == mine)
        await real(self, run, action)

    monkeypatch.setattr(RemoteWorkspaceSyncMixin, "_sync_apply_windowed", apply)


# -- a rename by case alone, on the platform ---------------------------------------------------


@pytest.mark.parametrize("first", ["the old name's delete", "the new name's write"])
async def test_a_dashboard_rename_by_case_keeps_the_file_whatever_the_order_of_its_two_frames(
        sync_world, monkeypatch, first):
    """The old name's delete is not sent while the platform holds the new name,
    which the machine holds under the old one. The merge reads it so."""
    monkeypatch.setattr(machine_push_lane, "WORKERS", 1)
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, UPPER, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    file_bookkeeping.tombstone_path_sync(AGENT, UPPER)
    sync_world.path(UPPER).rename(sync_world.path(LOWER))
    steps = [lambda: machine_push_lane.mark(MACHINE, AGENT, UPPER, deleted=True),
             lambda: machine_push_lane.mark(MACHINE, AGENT, LOWER)]
    for step in steps if first == "the old name's delete" else reversed(steps):
        step()
    await sync_world.quiet()
    await sync_world.merge(m)
    await sync_world.quiet()
    assert _finds(m, LOWER) == V1 and sync_world.tree() == {LOWER: V1, "workspace/other.md": V1}
    assert not sync_world.binned() and not m.pushes(UPPER, action="delete")


@pytest.mark.parametrize("first", ["delete_satellite", "push"])
async def test_a_rename_by_case_while_the_machine_was_away(sync_world, monkeypatch, first):
    """The merge reads the machine's file under the platform's new name: nothing
    is deleted, whatever the order."""
    _one_at_a_time(monkeypatch, lambda a: a.op != first)
    m = await _mac(sync_world)
    sync_world.in_step(m, UPPER, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    file_bookkeeping.tombstone_path_sync(AGENT, UPPER)
    sync_world.path(UPPER).rename(sync_world.path(LOWER))
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
        assert sync_world.holds(LOWER) == _finds(m, LOWER) == V1 and not sync_world.binned()


# -- a rename by case alone, on a machine --------------------------------------------------------


async def _renamed_on_the_machine(world, m):
    world.hold("s-1")
    world.in_step(m, UPPER, V1)
    world.in_step(m, "workspace/other.md", V1)
    m.begin("s-1")
    m.path(UPPER).rename(m.path("workspace/tmp"))
    m.path("workspace/tmp").rename(m.path(LOWER))


async def test_a_machines_rename_by_case_sends_the_old_names_delete_first(sync_world):
    """The old name still finds the file, which the walk lists under the new one
    alone: the scan reports the old name's delete, then the new name's write, and
    the platform holds the one name at once."""
    m = await _mac(sync_world)
    await _renamed_on_the_machine(sync_world, m)
    changes = await m.scan("s-1")
    assert [(c["path"], c["action"]) for c in changes] == [(UPPER, "delete"), (LOWER, "write")]
    await sync_world.quiet()
    assert sync_world.tree() == m.tree() == {LOWER: V1, "workspace/other.md": V1}
    # A delete a machine reports keeps the platform's copy in the Recover bin.
    assert sync_world.binned() == [(UPPER, "deleted", V1)]
    await sync_world.merge(m)
    assert sync_world.tree() == m.tree() == {LOWER: V1, "workspace/other.md": V1}


async def test_the_other_machines_file_stays_under_the_old_name(sync_world):
    """The second machine holds one file under both names: the old name's delete
    is not sent there, and its next merge reads the file under the new name."""
    m = await _mac(sync_world)
    m2 = await _mac(sync_world, OTHER)
    sync_world.hold("s-2", OTHER)
    await _renamed_on_the_machine(sync_world, m)
    m2.put(UPPER, V1)
    m2.put("workspace/other.md", V1)
    for rel in (UPPER, "workspace/other.md"):
        sync_state_store.record_one(OTHER, AGENT, rel, sha(V1), 1.0)
    await m.scan("s-1")
    await sync_world.quiet()
    await sync_world.merge(m)
    await sync_world.quiet()
    assert _finds(m, LOWER) == sync_world.holds(LOWER) == V1 and _finds(m2, LOWER) == V1
    await sync_world.merge(m2)
    await sync_world.quiet()
    assert sync_world.holds(LOWER) == _finds(m2, LOWER) == V1


# -- two platform files whose names fold together --------------------------------------------------


async def test_a_second_file_whose_name_folds_with_the_first_is_not_sent(sync_world):
    """The machine cannot hold the two apart: the one it holds stays, the other is
    sent at no door, and its person is told once. Both stay on the platform."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, UPPER, V1)
    sync_world.in_step(m, "workspace/other.md", V1)
    await sync_world.save(LOWER, V2)
    await sync_world.quiet()
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
        assert m.holds(UPPER) == V1 and not m.pushes(LOWER)
        assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) == V2
    assert [(n["title"], n["body"]) for n in sync_world.notices] == [
        ("Not on a computer", "report.md cannot be put on a computer because it cannot keep it apart "
                              "from Report.md.")]


async def test_two_new_files_whose_names_fold_never_land_on_each_other(sync_world):
    """The first that reaches the machine is the one it holds. The other is sent at
    no door once the machine has said it holds the two as one."""
    m = await _mac(sync_world)
    sync_world.in_step(m, "workspace/other.md", V1)
    content = {UPPER: V1, LOWER: V2}
    for rel, data in content.items():
        sync_world.write(rel, data)
    await sync_world.merge(m)
    first, second = (UPPER, LOWER) if sync_world.base(UPPER) else (LOWER, UPPER)
    assert sync_world.base(second) is None and m.holds(first) == content[first]
    os.utime(m.path(first), (1, 1))
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
        assert m.holds(first) == content[first] and sync_world.tree() == {**content, "workspace/other.md": V1}


async def test_the_delete_of_the_name_a_machine_holds_puts_the_other_names_file_there(sync_world):
    """The machine holds one file for both names, the one it was sent. Its delete
    is not sent there: the other name's file goes into that one file, expecting
    the copy there, and later merges find both copies equal, its bytes whole."""
    from storage.files import file_author_store
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.hold("s-1")
    sync_world.in_step(m, UPPER, V1, author="alice")
    sync_world.write(LOWER, V2, age=3600)
    file_author_store.record(AGENT, LOWER, "alice")
    sync_world.in_step(m, "workspace/other.md", V1)
    await sync_world.delete(UPPER)
    await sync_world.quiet()
    assert _finds(m, LOWER) == V2 and sync_world.base(LOWER) == sha(V2)
    m.put(m.stored_name(LOWER), V2, age=0)          # opened and saved there again, as it is
    for _ in range(2):
        await sync_world.merge(m, username="alice", session_username="alice")
        await sync_world.quiet()
    assert sync_world.holds(LOWER) == _finds(m, LOWER) == V2 and sync_world.holds(UPPER) is None


async def test_an_edit_made_there_after_a_held_delete_looked_is_not_replaced_by_the_other_name(
        sync_world, monkeypatch):
    """Report.md is deleted while the platform keeps report.md, and the folding
    computer's one file is edited after the delete looked at it: the other name's
    file goes there expecting the copy the delete saw, by content, so the edit
    stays there. It is dated older than the program's 5 s window, so only the
    content rule refuses it."""
    from core.remote.sync import push
    from storage.files import file_author_store
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.hold("s-1")
    sync_world.in_step(m, UPPER, V1, author="alice")
    sync_world.write(LOWER, V2, age=3600)
    file_author_store.record(AGENT, LOWER, "alice")
    sync_world.in_step(m, "workspace/other.md", V1)
    edit, real, edited = b"edited on the computer", push._probe, []

    async def look_then_edit(cm, machine_id, agent_slug, rel_path):
        probe = await real(cm, machine_id, agent_slug, rel_path)
        if rel_path == UPPER and not edited:
            edited.append(1)
            m.put(UPPER, edit, age=60)      # older than the program's live window: only what it expects refuses
        return probe

    monkeypatch.setattr(push, "_probe", look_then_edit)
    await sync_world.delete(UPPER)
    await sync_world.quiet()
    assert edited and _finds(m, LOWER) == edit
    assert V2 in [sync_world.holds(LOWER), *(kept for _p, _r, kept in sync_world.binned(LOWER))]


async def test_a_twin_the_computer_gives_no_answer_for_holds_the_delete_back(sync_world, monkeypatch):
    """The platform holds Report.md and report.md, the computer one file, and
    Report.md is deleted. The computer gives no answer for report.md: its file may
    be report.md's, so the delete is not sent, and report.md's file goes there."""
    from core.remote import remote_file_cache
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, UPPER, V1)
    sync_world.write(LOWER, V2, age=3600)
    sync_world.in_step(m, "workspace/other.md", V1)
    real = remote_file_cache._probe_stat

    async def no_answer_for_the_twin(cm, machine_id, ref, **kw):
        return None if ref.value == LOWER else await real(cm, machine_id, ref, **kw)

    monkeypatch.setattr(remote_file_cache, "_probe_stat", no_answer_for_the_twin)
    await sync_world.delete(UPPER)
    await sync_world.quiet()
    assert m.pushes(UPPER, action="delete") == [] and _finds(m, LOWER) == sync_world.holds(LOWER) == V2


async def test_a_linux_machine_holds_the_two_apart(sync_world):
    m = await sync_world.machine()
    sync_world.write(UPPER, V1)
    sync_world.write(LOWER, V2)
    await sync_world.merge(m)
    await sync_world.merge(m)
    assert m.tree() == sync_world.tree() == {UPPER: V1, LOWER: V2}


# -- names Windows does not hold ----------------------------------------------------------------------


@pytest.mark.parametrize("rel", ["workspace/10:30 call.md", "workspace/why?.md"])
async def test_a_name_windows_refuses_is_never_sent_and_is_told_once(sync_world, rel):
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.in_step(m, "workspace/other.md", V1)
    await sync_world.save(rel, V1)
    for _ in range(3):
        await sync_world.merge(m)
        await sync_world.quiet()
    assert not m.pushes(rel) and sync_world.holds(rel) == V1 and sync_world.base(rel) is None
    name = rel.rsplit("/", 1)[-1]
    assert [n["body"] for n in sync_world.notices] == [
        f"{name} cannot be put on a computer because Windows does not allow that name."]


async def test_a_merge_and_a_push_that_tell_a_name_at_once_tell_it_once(sync_world, monkeypatch):
    import asyncio

    from services.notifications import notification_manager
    m = await sync_world.machine(os_name="windows", folds=True)
    real, go = notification_manager.fire_notification, asyncio.Event()

    async def slow(**kw):
        await go.wait()
        return await real(**kw)

    monkeypatch.setattr(notification_manager, "fire_notification", slow)
    tellers = [asyncio.ensure_future(told.tell_name(sync_world.cm, m.machine_id, AGENT, "workspace/a?.md", "",
                                                    twin="")) for _ in range(2)]
    await asyncio.sleep(0.05)
    go.set()
    await asyncio.gather(*tellers)
    assert len(sync_world.notices) == 1


async def test_a_merge_plans_nothing_for_a_name_the_machine_cannot_hold_even_one_always_sent():
    from core.remote.file_sync import FileEntry, diff_manifests
    rel = "workspace/.claude/skills/one/why?.md"
    plan = diff_manifests([FileEntry(rel, "sha256:p", 4, 1.0)], [], push_only_segments={".claude"},
                          cannot_hold=frozenset({rel}))
    assert [a for a in plan.actions if a.rel_path == rel] == []


async def test_a_merges_push_the_machine_cannot_hold_leaves_no_path(sync_world, monkeypatch):
    """Its own door finds the name cannot be held there: nothing to settle."""
    from core.remote import remote_file_cache
    from core.remote.sync import push
    m = await sync_world.machine()
    sync_world.in_step(m, "workspace/other.md", V1)
    sync_world.write(UPPER, V2, age=600)

    async def refused(cm, machine_id, agent_slug, rel_path):
        return "" if rel_path == UPPER else None

    monkeypatch.setattr(push, "_not_held_there", refused)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(UPPER) is None and remote_file_cache.left_entry(MACHINE, AGENT, UPPER) is None


async def test_a_name_windows_refuses_in_an_engine_folder_is_left_out_and_told_once(sync_world):
    """It is never pushed there, even as a file the platform always sends, and no
    path is left for it: its person hears once, from the merge."""
    from core.remote import remote_file_cache
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.in_step(m, "workspace/other.md", V1)
    rel = "workspace/.claude/skills/one/why?.md"
    sync_world.write(rel, V1, age=600)
    for _ in range(3):
        await sync_world.merge(m)
        await sync_world.quiet()
    assert not m.pushes(rel) and remote_file_cache.left_entry(MACHINE, AGENT, rel) is None
    assert [n["body"] for n in sync_world.notices] == [
        "why?.md cannot be put on a computer because Windows does not allow that name."]


@pytest.mark.parametrize("rel", ["workspace/report.", "workspace/report "])
async def test_a_name_windows_stores_under_another_one_stays_on_the_platform(sync_world, rel):
    """It is never sent, so no shorter name appears there and nothing reads as deleted."""
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.in_step(m, "workspace/other.md", V1)
    sync_world.write(rel, V1)
    for _ in range(2):
        await sync_world.merge(m)
    assert m.holds("workspace/report") is None and sync_world.holds(rel) == V1
    assert sync_world.holds("workspace/report") is None and not sync_world.binned()


async def test_a_delete_under_another_case_leaves_the_file(sync_world):
    """A file stored under another spelling is judged by its content: this one
    is no copy the platform knows, so the delete is refused with the name it
    stands under. The file stays, and the next merge brings it to the platform
    under that spelling, with nothing in the bin."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    m.put(LOWER, V1)
    machine_push_lane.mark(MACHINE, AGENT, UPPER, deleted=True)
    await until(lambda: any(f.get("status") == "stale" for f in m.sent))
    assert [f.get("name") for f in m.sent if f.get("status") == "stale"] == [LOWER]
    await sync_world.quiet()
    assert m.holds(LOWER) == V1
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.tree() == sync_world.tree() == {LOWER: V1} and not sync_world.binned()


async def test_a_file_the_computer_recased_goes_there_with_a_delete_of_its_old_name(sync_world):
    """Its person re-cased the file on the computer, and it is deleted in the
    dashboard under the name the platform holds. The copy there is the
    platform's own by its content, so it goes, and no merge brings it back."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, LOWER, V1)
    m.path(LOWER).rename(m.path(UPPER))
    await sync_world.delete(LOWER)
    await sync_world.quiet()
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
    assert m.tree() == sync_world.tree() == {}
    assert [(rel, reason) for rel, reason, _ in sync_world.binned()] == [(LOWER, "deleted")]


# -- the rules of the names ------------------------------------------------------------------------


@pytest.mark.parametrize(("rel", "holds"), [
    ("workspace/report.md", True), ("workspace/10:30.md", False), ("workspace/why?.md", False),
    ("workspace/a\\b.md", False), ("workspace/tab\there.md", False), ("workspace/report.", False),
    ("workspace/report ", False), ("workspace/CON", False), ("workspace/nul.txt", False),
    ("workspace/com1.log", False), ("workspace/console.md", True), ("folder./x.md", False),
    ("workspace/CONIN$", False), ("workspace/conout$.txt", False), ("workspace/CON .txt", False),
    ("workspace/com\u00b9.log", False), ("workspace/lpt0", False), ("workspace/com10.log", True),
])
async def test_what_a_windows_machine_cannot_hold(rel, holds):
    from core.remote.sync import names
    assert names.unholdable("windows", rel) is not holds
    assert names.unholdable("darwin", rel) is False and names.unholdable("linux", rel) is False


async def test_names_fold_by_case_by_their_unicode_form_and_by_trailing_dots():
    from core.remote.sync import names
    assert names.fold("Workspace/Report.md") == names.fold("workspace/report.md")
    assert names.fold("workspace/café.md") == names.fold("workspace/café.md")
    assert names.fold("workspace/report. ") == names.fold("workspace/report")
    assert names.fold("workspace/a.md") != names.fold("workspace/b.md")


async def test_the_machines_answer_is_kept_while_its_connection_lives(sync_world, monkeypatch):
    from core.remote import remote_file_cache
    from core.remote.sync import names
    m = await _mac(sync_world)
    m.put(UPPER, V1)
    asked: list = []
    real = remote_file_cache._probe_stat

    async def counted(*a, **kw):
        asked.append(a[2].value)
        return await real(*a, **kw)

    monkeypatch.setattr(remote_file_cache, "_probe_stat", counted)
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.ONE
    assert await names.ask(sync_world.cm, MACHINE, AGENT, LOWER, UPPER) == names.ONE
    assert len(asked) == 2
    await m.drop()
    await m.connect()
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.ONE
    assert len(asked) == 4


# -- two folders whose names fold, and the twins 2.0.0 left ---------------------------------------


UP_DIR, LOW_DIR = "workspace/Reports/a.md", "workspace/reports/a.md"
V3 = b"the third version"


async def test_a_save_in_a_folder_whose_name_folds_with_another_is_not_sent_and_is_told(sync_world):
    """The computer holds Reports/a.md, and the platform also has reports/a.md, a
    file of its own. Its save is not sent there, its person is told once, and an
    edit of Reports/a.md there comes back to Reports/a.md alone."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, UP_DIR, V1)
    sync_world.in_step(m, "workspace/other.md", b"another file")
    await sync_world.save(LOW_DIR, V2)
    await sync_world.quiet()
    assert m.pushes(LOW_DIR) == [] and m.holds(UP_DIR) == V1
    assert [n["body"] for n in sync_world.notices] == [
        "reports/a.md cannot be put on a computer because it cannot keep it apart from Reports/a.md."]
    m.begin("s-1")
    m.put(UP_DIR, V3, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(UP_DIR) == V3 and sync_world.holds(LOW_DIR) == V2


async def test_a_delete_in_a_folder_whose_name_folds_with_another_is_not_sent(sync_world):
    """The platform holds Reports/a.md (the computer holds it too) and reports/a.md.
    The second is deleted in the dashboard: the computer's Reports/a.md stays."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, UP_DIR, V1)
    sync_world.in_step(m, "workspace/other.md", b"another file")
    sync_world.write(LOW_DIR, V2)
    await sync_world.delete(LOW_DIR)
    await sync_world.quiet()
    assert m.pushes(LOW_DIR, action="delete") == [] and m.holds(UP_DIR) == V1
    assert sync_world.holds(UP_DIR) == V1


async def _twins_as_2_0_0_left_them(sync_world, *, there=V2):
    """2.0.0 pushed both names to a folding computer: it holds one file, stored as
    Report.md, with ``there`` in it, and each name has its own base."""
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.hold("s-1")
    for rel, data in ((UPPER, V1), (LOWER, V2)):
        path = sync_world.write(rel, data, age=86400)
        sync_state_store.record_one(MACHINE, AGENT, rel, sha(data), path.stat().st_mtime)
    m.put(UPPER, there, age=86400)
    await sync_world.merge(m)
    await sync_world.quiet()
    return m


@pytest.mark.parametrize("door", ["a read", "a report"])
async def test_the_twins_2_0_0_left_are_read_under_the_name_the_computer_holds(sync_world, door):
    """The computer's one file is stored as Report.md and holds report.md's bytes.
    A tool reads Report.md there, or the agent edits the file and its turn ends:
    the platform's Report.md keeps its own copy, and the edit goes to report.md."""
    from core.remote import remote_file_flow
    m = await _twins_as_2_0_0_left_them(sync_world)
    assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) == V2 and m.tree() == {UPPER: V2}
    if door == "a read":
        path = await remote_file_flow.pull_through("s-1", UPPER)
        assert path.read_bytes() == V1
    else:
        m.begin("s-1")
        m.put(UPPER, V3, age=0)
        await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(UPPER) == V1
    assert sync_world.holds(LOWER) == (V2 if door == "a read" else V3)


async def test_a_read_of_a_twin_before_any_merge_serves_the_platforms_own_copy(sync_world):
    """The state 2.0.0 left, read before any merge of this connection said which
    name the computer's one file is: the platform's Report.md is served, and
    nothing lands over it."""
    from core.remote import remote_file_flow
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.hold("s-1")
    for rel, data in ((UPPER, V1), (LOWER, V2)):
        path = sync_world.write(rel, data, age=86400)
        sync_state_store.record_one(MACHINE, AGENT, rel, sha(data), path.stat().st_mtime)
    m.put(UPPER, V2, age=86400)
    path = await remote_file_flow.pull_through("s-1", UPPER)
    await sync_world.quiet()
    assert path.read_bytes() == V1 == sync_world.holds(UPPER) and sync_world.holds(LOWER) == V2


async def test_the_holder_found_once_is_kept_past_a_new_connection(sync_world):
    """The merge that found the computer holds report.md's file ends Report.md's
    base there. After a new connection, an edit there still goes to report.md."""
    m = await _twins_as_2_0_0_left_them(sync_world)
    assert sync_world.base(UPPER) is None and sync_world.base(LOWER) == sha(V2)
    await m.drop()
    m.put(UPPER, V3, age=0)
    await m.connect()
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) == V3


async def test_twins_whose_file_there_is_neither_base_stay_as_they_are(sync_world):
    """Both names have a base, and the computer's one file was edited before any
    merge said which name it holds: which file it is cannot be told. Nothing of
    either name moves, and the computer's edit stays there. Both are told, in one notice."""
    m = await _twins_as_2_0_0_left_them(sync_world, there=V3)
    assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) == V2 and m.tree() == {UPPER: V3}
    assert sync_world.binned() == [] and [n["body"] for n in sync_world.notices] == [
        "Report.md and report.md cannot be put on a computer because it cannot keep each one apart from another "
        "file of the same name."]


async def test_a_folders_names_are_listed_once_while_it_does_not_change(tmp_path, monkeypatch):
    """A folder whose time is two seconds old is listed once for every name in it,
    and again when a name in it changes."""
    import time

    from core.remote.sync import names
    from services.infra import safe_fs
    folder = tmp_path / "workspace"
    folder.mkdir()
    (folder / "Report.md").write_bytes(V1)
    old = time.time() - 60
    os.utime(folder, (old, old))
    real, listed = safe_fs.walk_beneath, []

    def walk(root, rel="", **kw):
        listed.append(rel)
        return real(root, rel, **kw)

    monkeypatch.setattr(safe_fs, "walk_beneath", walk)
    monkeypatch.setattr(names, "_folders", type(names._folders)())
    monkeypatch.setattr(names, "_names_held", [0])
    assert names.platform_twins(tmp_path, LOWER) == [UPPER]
    assert names.platform_twins(tmp_path, LOWER) == [UPPER]
    assert listed.count("workspace") == 1
    (folder / "REport.md").write_bytes(V2)
    assert names.platform_twins(tmp_path, LOWER) == ["workspace/REport.md", UPPER]
    assert listed.count("workspace") == 2


async def test_the_folders_kept_hold_a_bounded_number_of_names(tmp_path, monkeypatch):
    """Past the names the kept folders may hold, the oldest folder goes first."""
    import time

    from core.remote.sync import names
    monkeypatch.setattr(names, "_folders", type(names._folders)())
    monkeypatch.setattr(names, "_names_held", [0])
    monkeypatch.setattr(names, "_NAMES_MAX", 5)
    old = time.time() - 60
    for folder in ("a", "b", "c"):
        (tmp_path / folder).mkdir()
        for n in range(2):
            (tmp_path / folder / f"f{n}.md").write_bytes(V1)
        os.utime(tmp_path / folder, (old, old))
        names.platform_twins(tmp_path, f"{folder}/F0.MD")
    assert [key[1] for key in names._folders] == ["b", "c"] and names._names_held == [4]


async def test_a_kept_folder_is_not_pushed_out_between_its_look_and_its_use(tmp_path, monkeypatch):
    """Every push, delete, read and report asks from a worker thread. Another
    thread that would push a kept folder out while this one finds it waits for
    this one to end, so the names are read, never lost to an error."""
    import threading
    import time
    from collections import OrderedDict

    from core.remote.sync import names
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "F0.txt").write_bytes(V1)
    old = time.time() - 60
    for path in (tmp_path / "a", tmp_path / "b", tmp_path):
        os.utime(path, (old, old))
    tried, started, real_lock = threading.Event(), [], names._folders_lock
    other = threading.Thread(target=names.platform_twins, args=(tmp_path, "b/f0.txt"))

    class Lock:
        def __enter__(self):
            if threading.current_thread() is other:
                tried.set()
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)

    class Kept(OrderedDict):
        def get(self, key, default=None):
            found = super().get(key, default)
            if key[1:] == ("a", True) and found is not None and not started:
                started.append(True)
                other.start()
                tried.wait(5)
            return found

    monkeypatch.setattr(names, "_folders", Kept())
    monkeypatch.setattr(names, "_names_held", [0])
    monkeypatch.setattr(names, "_FOLDERS_MAX", 2)
    monkeypatch.setattr(names, "_folders_lock", Lock())
    assert names.platform_twins(tmp_path, "a/f0.txt") == ["a/F0.txt"]
    assert await asyncio.to_thread(names.platform_twins, tmp_path, "a/f0.txt") == ["a/F0.txt"]
    await asyncio.to_thread(other.join, 10)
    assert started and tried.is_set() and not other.is_alive()


async def test_a_folder_kept_by_two_threads_at_once_counts_its_names_once(tmp_path, monkeypatch):
    """Two threads list one folder at once. The second waits for the first's
    keeping to end and then reads it, so the names held are counted once."""
    import threading
    import time
    from collections import OrderedDict

    from core.remote.sync import names
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "F0.txt").write_bytes(V1)
    old = time.time() - 60
    for path in (tmp_path / "a", tmp_path):
        os.utime(path, (old, old))
    asked, real_lock = threading.Event(), names._folders_lock
    other = threading.Thread(target=names._by_fold, args=(tmp_path, "a", True))

    class Lock:
        def __enter__(self):
            if threading.current_thread() is not other:
                real_lock.acquire()
            elif not real_lock.acquire(blocking=False):
                asked.set()
                real_lock.acquire()
            return self

        def __exit__(self, *exc):
            real_lock.release()

    class Kept(OrderedDict):
        def __setitem__(self, key, value):
            if key[1:] == ("a", True) and threading.current_thread() is not other and not other.is_alive():
                other.start()
                while not asked.is_set() and other.is_alive():
                    other.join(0.01)
            super().__setitem__(key, value)

    monkeypatch.setattr(names, "_folders", Kept())
    monkeypatch.setattr(names, "_names_held", [0])
    monkeypatch.setattr(names, "_folders_lock", Lock())
    assert await asyncio.to_thread(names._by_fold, tmp_path, "a", True) == {"f0.txt": ["F0.txt"]}
    await asyncio.to_thread(other.join, 10)
    assert names._names_held == [sum(count for _seen, _names, count in names._folders.values())] == [1]


@pytest.mark.parametrize("owner", ["alice", None], ids=["the persons own computer", "a shared one"])
@pytest.mark.parametrize("forgets", ["a restart", "an hour away"])
async def test_a_held_names_delete_that_reaches_the_computer_by_a_merge_keeps_the_other_file(
        sync_world, forgets, owner):
    """A folding computer holds Report.md, and report.md (another file) stays in
    OtoDock. Report.md is deleted while the computer is away and its lane forgets
    the delete. The merge that follows reads the computer's file as the deleted
    one, not as report.md: report.md keeps its own content on both sides."""
    import time

    from storage.files import file_author_store
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, UPPER, V1, age=3600)
    sync_world.write(LOWER, V2, age=30 * 86400)
    file_author_store.record(AGENT, LOWER, "alice")
    await sync_world.merge(m, username=owner)
    await sync_world.quiet()
    assert m.tree() == {UPPER: V1} and sync_world.holds(LOWER) == V2
    await m.drop()
    await sync_world.delete(UPPER)
    if forgets == "a restart":
        forget_what_a_restart_forgets()
    else:
        machine_push_lane._lanes[MACHINE].touched = time.monotonic() - machine_push_lane.NAMES_KEEP_S - 1
        machine_push_lane.prune(set())
    await m.connect()
    await sync_world.quiet()
    for _ in range(2):
        await sync_world.merge(m, username=owner)
        await sync_world.quiet()
    assert sync_world.holds(LOWER) == V2 and _finds(m, LOWER) == V2 and sync_world.holds(UPPER) is None


async def test_the_names_windows_refuses_are_told_in_one_notice_for_the_merge(sync_world):
    """Thirty files with a colon in their names and a Windows computer: the first
    merge sends one notice for them all, the next merge none."""
    m = await sync_world.machine(os_name="windows")
    sync_world.in_step(m, "workspace/other.md", V1)
    for n in range(30):
        sync_world.write(f"workspace/log-10:{n:02d}.txt", b"a line %d" % n, age=3600)
    await sync_world.merge(m)
    await sync_world.merge(m)
    assert [n["body"] for n in sync_world.notices] == [
        "log-10:00.txt, log-10:01.txt, log-10:02.txt and 27 more cannot be put on a computer because Windows "
        "does not allow those names."]


async def test_a_merge_tells_each_person_each_reason_once(sync_world, monkeypatch):
    """A personal folder's names go to its owner, the rest to the agent's managers,
    and two names the computer cannot keep apart are told apart from a name
    Windows refuses."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.in_step(m, "workspace/other.md", V1)
    for rel in ("users/alice/workspace/a:1.md", "users/alice/workspace/b:2.md", "workspace/c:3.md"):
        sync_world.write(rel, V1, age=3600)
    sync_world.in_step(m, UPPER, V1)
    sync_world.write(LOWER, V2, age=3600)
    await sync_world.merge(m, username="alice")
    told = sorted((n.get("scope"), n["body"]) for n in sync_world.notices)
    assert len(told) == 3, told
    assert any(body == "Your a:1.md and b:2.md cannot be put on a computer because Windows does not allow "
                       "those names." for _scope, body in told)


def _notices_fail_once(monkeypatch) -> list:
    """The first notice raises. The list is empty once it has."""
    from services.notifications import notification_manager
    real, down = notification_manager.fire_notification, [1]

    async def fire(**kw):
        if down:
            down.clear()
            raise RuntimeError("the notices are down")
        return await real(**kw)

    monkeypatch.setattr(notification_manager, "fire_notification", fire)
    return down


async def test_a_name_whose_notice_failed_is_told_at_its_next_push(sync_world, monkeypatch):
    """The notice of a name Windows refuses does not go out at its first save: the
    next save of the name tells it."""
    m = await sync_world.machine(os_name="windows", folds=True)
    sync_world.hold("s-1")
    sync_world.in_step(m, "workspace/other.md", V1)
    down = _notices_fail_once(monkeypatch)
    rel = "workspace/why?.md"
    await sync_world.save(rel, V1)
    await sync_world.quiet()
    assert not down and sync_world.notices == []
    await sync_world.save(rel, V2)
    await sync_world.quiet()
    assert not m.pushes(rel) and [n["body"] for n in sync_world.notices] == [
        "why?.md cannot be put on a computer because Windows does not allow that name."]


async def test_a_name_whose_notice_was_cut_is_told_at_the_next_merge(sync_world, monkeypatch):
    """The notice of a name a Windows computer cannot hold is cut while it goes
    out (its caller was cancelled): the next merge sends it."""
    from services.notifications import notification_manager
    m = await sync_world.machine(os_name="windows")
    sync_world.in_step(m, "workspace/other.md", V1)
    sync_world.write("workspace/log-10:00.txt", b"a line", age=3600)
    real, entered = notification_manager.fire_notification, asyncio.Event()

    async def hangs(**kw):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(notification_manager, "fire_notification", hangs)
    cut = asyncio.ensure_future(told.tell_names(sync_world.cm, MACHINE, AGENT, {"workspace/log-10:00.txt": ""}))
    await entered.wait()
    cut.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cut
    monkeypatch.setattr(notification_manager, "fire_notification", real)
    await sync_world.merge(m)
    assert [n["body"] for n in sync_world.notices] == [
        "log-10:00.txt cannot be put on a computer because Windows does not allow that name."]


async def test_names_whose_notice_failed_are_told_at_the_next_merge(sync_world, monkeypatch):
    """The merge's notice of the names a Windows computer cannot hold does not go
    out: the next merge sends it."""
    m = await sync_world.machine(os_name="windows")
    sync_world.in_step(m, "workspace/other.md", V1)
    for n in range(3):
        sync_world.write(f"workspace/log-10:{n:02d}.txt", b"a line %d" % n, age=3600)
    down = _notices_fail_once(monkeypatch)
    await sync_world.merge(m)
    assert not down and sync_world.notices == []
    await sync_world.merge(m)
    assert [n["body"] for n in sync_world.notices] == [
        "log-10:00.txt, log-10:01.txt and log-10:02.txt cannot be put on a computer because Windows does not "
        "allow those names."]


# -- a question with no answer, a deleted twin (the careful read's F6, S1 and n4) -----------------


V3 = b"what the computer's agent wrote there"


async def _twins_2_0_0_left(world, m, *, held: bytes, age: float = 86400) -> None:
    """2.0.0 pushed both names, so each has a base and the computer holds one file,
    stored as Report.md, with ``held``."""
    for rel, data in ((UPPER, V1), (LOWER, V2)):
        path = world.write(rel, data, age=age)
        sync_state_store.record_one(MACHINE, AGENT, rel, sha(data), path.stat().st_mtime)
    m.put(UPPER, held, age=86400)


def _no_answer_for(monkeypatch, names: tuple[str, ...], times: int) -> list[str]:
    """The computer's stats of ``names`` get no answer, ``times`` in all."""
    from core.remote import remote_file_cache
    real = remote_file_cache._probe_stat
    unanswered: list[str] = []

    async def no_answer(cm, machine_id, ref, agent_slug=""):
        if ref.value in names and len(unanswered) < times:
            unanswered.append(ref.value)
            return None
        return await real(cm, machine_id, ref, agent_slug=agent_slug)

    monkeypatch.setattr(remote_file_cache, "_probe_stat", no_answer)
    return unanswered


async def test_a_question_that_gets_no_answer_is_told_apart_from_neither_name_there(sync_world, monkeypatch):
    from core.remote.sync import names
    m = await _mac(sync_world)
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.NEITHER
    _no_answer_for(monkeypatch, (UPPER,), 1)
    m.put(UPPER, V1)
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.NO_ANSWER
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.ONE


async def test_the_twins_2_0_0_left_when_the_merges_question_gets_no_answer_move_nothing(sync_world, monkeypatch):
    """The first merge after the upgrade asks the computer whether it holds the two
    names as one file, and its two stats get no answer: nothing of the two moves,
    on either side, and nobody is told. The next merge asks again."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    await _twins_2_0_0_left(sync_world, m, held=V2)
    unanswered = _no_answer_for(monkeypatch, (UPPER, LOWER), 2)
    await sync_world.merge(m, username="alice")
    await sync_world.quiet()
    assert len(unanswered) == 2
    assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) == V2 and m.tree() == {UPPER: V2}
    assert not sync_world.binned() and not sync_world.notices and not m.pushes(UPPER) and not m.pushes(LOWER)
    await sync_world.merge(m, username="alice")
    await sync_world.quiet()
    assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) == V2


async def test_a_read_of_a_twin_whose_question_gets_no_answer_lands_nothing(sync_world, monkeypatch):
    from core.remote.sync import push
    m = await _mac(sync_world)
    await _twins_2_0_0_left(sync_world, m, held=V2)
    _no_answer_for(monkeypatch, (UPPER, LOWER), 2)
    assert await push.lands_as_itself(sync_world.cm, MACHINE, AGENT, LOWER) is False


@pytest.mark.parametrize("owner", ["alice", None])
async def test_the_holders_delete_reaching_a_computer_that_stores_the_other_spelling(sync_world, owner):
    """The computer's one file, stored as Report.md, holds report.md's bytes; the
    first merge read it as report.md. The person deletes report.md, and the delete
    reaches the computer by a merge (the lane forgot it). The file listed as
    Report.md, with no base of its own, holds the deleted name's base: it is that
    deleted file. Nothing is pulled from it, and Report.md's own file goes there,
    though the computer's file is the newer by the clocks."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    await _twins_2_0_0_left(sync_world, m, held=V2)
    os.utime(sync_world.path(UPPER), (time.time() - 30 * 86400,) * 2)
    os.utime(m.path(UPPER), (time.time() - 3600,) * 2)
    await sync_world.merge(m, username=owner)
    await sync_world.quiet()
    assert sync_world.base(UPPER) is None and sync_world.base(LOWER) == sha(V2)
    await m.drop()
    await sync_world.delete(LOWER)
    forget_what_a_restart_forgets()
    await m.connect()
    await sync_world.quiet()
    for _ in range(2):
        await sync_world.merge(m, username=owner)
        await sync_world.quiet()
    assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) is None
    assert m.tree() == {UPPER: V1} and sync_world.base(UPPER) == sha(V1)


@pytest.mark.parametrize("deleted", [UPPER, LOWER])
async def test_stuck_twins_and_a_person_deletes_one_name(sync_world, deleted):
    """Both names had a base, and the computer's one file, an edit, matches neither:
    nothing moved and both were told. The person deletes one name. The computer's
    file lands over the other, as the computer's change, and that name's own
    platform copy is kept in the Recover bin first."""
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    await _twins_2_0_0_left(sync_world, m, held=V2)
    m.put(UPPER, V3, age=600)
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
    assert sync_world.holds(UPPER) == V1 and sync_world.holds(LOWER) == V2 and m.tree() == {UPPER: V3}
    await m.drop()
    await sync_world.delete(deleted)
    forget_what_a_restart_forgets()
    await m.connect()
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
    survivor = LOWER if deleted == UPPER else UPPER
    own = V2 if survivor == LOWER else V1
    assert sync_world.holds(survivor) == V3 and sync_world.holds(deleted) is None
    assert (survivor, "conflict", own) in sync_world.binned()
    assert (survivor, "conflict", True) in sync_world.marks(survivor)


async def test_the_survivor_of_two_names_is_told_as_any_loser(sync_world, monkeypatch):
    """The platform copy of the name that survives is kept before the computer's
    file lands over it, and its own writer is told, as of any copy that loses."""
    from storage import database
    monkeypatch.setattr(database, "get_user_sub_by_username", lambda name: f"sub-{name}")
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    await _twins_2_0_0_left(sync_world, m, held=V2)
    m.put(UPPER, V3, age=600)
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
    await m.drop()
    await sync_world.delete(UPPER)
    file_author_store.record(AGENT, LOWER, "alice")
    forget_what_a_restart_forgets()
    await m.connect()
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
    await sync_world.told()
    assert sync_world.holds(LOWER) == V3 and (LOWER, "conflict", V2) in sync_world.binned()
    assert [(n["scope"], n["target"]) for n in sync_world.notices if n["title"].startswith("Recover")] == [
        ("user", "sub-alice")]


async def test_a_twins_answer_is_asked_again_when_either_copy_moves(sync_world, monkeypatch):
    """The answer is kept with both copies it was asked at: a copy of either name
    seen at another stat (a probe, a list, a landing) asks again, the same copy
    does not."""
    from core.remote import remote_file_cache
    from core.remote.sync import names
    m = await _mac(sync_world)
    m.put(UPPER, V1)
    real = remote_file_cache._probe_stat
    asked: list[str] = []

    async def counted(cm, machine_id, ref, agent_slug=""):
        asked.append(ref.value)
        return await real(cm, machine_id, ref, agent_slug=agent_slug)

    monkeypatch.setattr(remote_file_cache, "_probe_stat", counted)
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.ONE
    st = os.lstat(m.path(UPPER))
    remote_file_cache._record_agent_stat((MACHINE, AGENT, LOWER), {
        "exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns})
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.ONE and len(asked) == 2
    remote_file_cache._record_agent_stat((MACHINE, AGENT, LOWER), {
        "exists": True, "size": st.st_size + 1, "mtime_ns": st.st_mtime_ns})
    assert await names.ask(sync_world.cm, MACHINE, AGENT, UPPER, LOWER) == names.ONE and len(asked) == 4


# -- the names told, over a restart --------------------------------------------------------------


async def test_a_name_told_is_not_told_again_after_a_restart_and_once_more_when_its_file_is_lost(sync_world):
    """The names told are kept in the platform's data folder, by agent and fold, and
    read at a start. Lost, the file costs one notice a name."""
    import json

    from core.remote.sync import names
    m = await sync_world.machine(os_name="windows")
    sync_world.hold("s-1")
    rel = "workspace/10:30 call.md"

    async def told_at_a_save(data: bytes) -> int:
        before = len(sync_world.notices)
        await sync_world.save(rel, data)
        await sync_world.quiet()
        return len(sync_world.notices) - before

    assert await told_at_a_save(V1) == 1 and not m.pushes(rel)
    assert await told._told_files[MACHINE].written(5.0)
    kept = told._told_folder() / f"{MACHINE}.json"
    assert json.loads(kept.read_text()) == {"names": {AGENT: [names.fold(rel)]}, "mounts": {}}
    forget_what_a_restart_forgets()
    assert await told_at_a_save(V2) == 0
    kept.unlink()
    forget_what_a_restart_forgets()
    assert await told_at_a_save(V1) == 1


async def test_the_names_told_touch_no_disk_on_the_loop_and_a_failed_read_goes_on(
        monkeypatch, tmp_path, caplog):
    """A machine's file is named on the loop with no disk call: the start makes
    its folder, off the loop. A start whose read fails says so once and goes on."""
    import logging

    import config
    monkeypatch.setattr(config, "PLATFORM_DATA_DIR", tmp_path / "platform")
    assert told._told_path("m-1.json") == tmp_path / "platform" / "sync-told" / "m-1.json"
    assert not (tmp_path / "platform").exists()
    await told.load_told_at_start()
    assert (tmp_path / "platform" / "sync-told").is_dir()

    def unreadable():
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(told, "load_told", unreadable)
    with caplog.at_level(logging.ERROR, logger="otodock.file-sync"):
        await told.load_told_at_start()
    assert [r.getMessage() for r in caplog.records] == [
        "the names and folders told before this start were not read (each is told once more)"]


async def test_a_machine_keeps_at_most_its_bound_of_names_told(monkeypatch):
    monkeypatch.setattr(told, "_told_names", {})
    for n in range(told.TOLD_MAX + 1):
        told._told_now(MACHINE, AGENT, f"workspace/{n}.md")
    held = told._told_names[MACHINE]
    assert len(held) == told.TOLD_MAX and (AGENT, "workspace/0.md") not in held


# -- a rename by case in the dashboard, then saves (B2) ---------------------------------------------


async def test_a_rename_by_case_in_the_dashboard_then_two_saves_reach_a_folding_root(sync_world):
    """A push of the new spelling renames the file stored under the old one, and the baseline follows it."""
    from core.remote import remote_file_cache
    old, new, third = "workspace/notes.md", "workspace/Notes.md", b"the third version"
    m = await _mac(sync_world)
    sync_world.hold("s-1")
    sync_world.in_step(m, old, V1)
    m.begin("s-1")
    # The dashboard's rename: the file moves, the old name is tombstoned and its
    # delete handed to the lane, then the new name's write.
    file_bookkeeping.tombstone_path_sync(AGENT, old)
    sync_world.path(old).rename(sync_world.path(new))
    machine_push_lane.mark(MACHINE, AGENT, old, deleted=True)
    machine_push_lane.mark(MACHINE, AGENT, new)
    await sync_world.quiet()
    for data in (V2, third):
        await sync_world.save(new, data)
        await sync_world.quiet()
    writes = m.pushes(new, action="write")
    assert len(writes) == 3 and all(
        [f["status"] for f in m.sent if f.get("command_id") == w["command_id"]] == ["ok"] for w in writes)
    assert m.tree() == sync_world.tree() == {new: third} and sync_world.base(new) == sha(third)
    snapshot = m.program.sessions["s-1"]._file_snapshot
    assert snapshot.get(new) == sha(third) and old not in snapshot
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.tree() == sync_world.tree() == {new: third} and not sync_world.binned()
    assert remote_file_cache.left_entry(MACHINE, AGENT, new) is None
    assert remote_file_cache.left_entry(MACHINE, AGENT, old) is None
