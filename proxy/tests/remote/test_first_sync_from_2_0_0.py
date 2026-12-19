"""The state a 2.0.0 install left behind, written as rows and files (none of the
code that wrote it runs here), against the code of today: a machine's first sync
deletes nothing, clashes over nothing and pushes nothing twice.

The asserts count what reached the machine, not what a log says.
"""

import asyncio
import hashlib
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import config
from core.remote import machine_push_lane, remote_file_flow
from storage.pg import get_conn
from tests.remote.sync_rig import AGENT, MACHINE, OTHER, sha

pytestmark = pytest.mark.asyncio

V1, V2, V3 = b"the first version", b"the second version", b"the third version"
LONG_AGO = datetime.now(timezone.utc) - timedelta(days=3)
EMPTY = "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

# The origins 2.0.0 gave a tombstone, its Windows hold among them.
ORIGINS = ("dashboard", "live-delete", "satellite-idle-delete", "session-delete", "retention",
           "complete-setup", "persona-migration", "windows-hash-hold")


def _row(sql: str, *params) -> None:
    with get_conn() as conn:
        conn.execute(sql, params)


def base(rel: str, data: bytes, *, mtime: float = 0.0, machine: str = MACHINE) -> None:
    _row("INSERT INTO sync_state (machine_id, agent_slug, rel_path, base_hash, base_mtime, updated_at)"
         " VALUES (%s,%s,%s,%s,%s,%s)", machine, AGENT, rel,
         "sha256:" + hashlib.sha256(data).hexdigest(), mtime, LONG_AGO.isoformat())


def tombstone(rel: str, origin: str = "dashboard", *, at: float | None = None) -> None:
    at = at if at is not None else LONG_AGO.timestamp()
    _row("INSERT INTO file_tombstones (agent_slug, rel_path, deleted_at_mtime, deleted_at, origin, expires_at)"
         " VALUES (%s,%s,%s,%s,%s,%s)", AGENT, rel, at,
         datetime.fromtimestamp(at, timezone.utc).isoformat(), origin,
         (datetime.now(timezone.utc) + timedelta(days=27)).isoformat())


def author(rel: str, who: str) -> None:
    _row("INSERT INTO file_author (agent_slug, rel_path, last_writer, updated_at) VALUES (%s,%s,%s,%s)",
         AGENT, rel, who, LONG_AGO.isoformat())


def binned(rel: str, data: bytes, *, there: bool = True, ends_in: timedelta = timedelta(days=5)) -> None:
    """An entry 2.0.0's Recover bin made, its bytes on disk or not."""
    entry_id = uuid.uuid4().hex
    if there:
        (config.RECOVER_BIN_DIR / AGENT).mkdir(parents=True, exist_ok=True)
        (config.RECOVER_BIN_DIR / AGENT / entry_id).write_bytes(data)
    _row("INSERT INTO recover_bin (entry_id, agent_slug, rel_path, original_name, reason, scope, owner_sub,"
         " binned_at, file_hash, size, expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
         entry_id, AGENT, rel, rel.rsplit("/", 1)[-1], "deleted", "shared", "", LONG_AGO.isoformat(),
         sha(data), len(data), (datetime.now(timezone.utc) + ends_in).isoformat())


def _bases() -> dict[str, str]:
    with get_conn() as conn:
        return {r["rel_path"]: r["base_hash"] for r in conn.execute(
            "SELECT rel_path, base_hash FROM sync_state WHERE machine_id=%s", (MACHINE,))}


def _tombstones() -> set[str]:
    with get_conn() as conn:
        return {r["rel_path"] for r in conn.execute("SELECT rel_path FROM file_tombstones")}


async def _installed(world):
    """A pair in step as 2.0.0 left it: what each of its writers recorded, and
    what some of them did not."""
    m = await world.machine()
    world.hold("s-1")
    files = {
        "workspace/by-a-merge.md": V1, "workspace/by-the-lane.md": V1,
        "workspace/by-a-report.md": V1, "workspace/by-a-read.md": V1,
        "workspace/empty.txt": b"", "workspace/Ünïcødé.md": V1,
        "knowledge/guide.md": V1, "config/agent.md": V1, "users/alice/workspace/mine.md": V1,
        "workspace/.claude/skills/one/SKILL.md": V1,
        # A read or a tool's push of a file past the bin's size recorded no base.
        "workspace/no-base-large.bin": b"L" * 4096,
        # A delete sent blind cleared the base of a file the machine kept, which the
        # platform has had again since.
        "workspace/no-base-kept.md": V1,
        # Files that came back by a live or a tool's write under a tombstone.
        **{f"workspace/back-{origin}.md": V1 for origin in ORIGINS},
    }
    for rel, data in files.items():
        path = world.write(rel, data, age=86400)
        m.put(rel, data, age=86400)
        if "no-base" in rel:
            continue
        # A base whose stat failed was written with mtime 0.
        base(rel, data, mtime=0.0 if rel.endswith("by-a-read.md") else path.stat().st_mtime)
        author(rel, "alice")
    for origin in ORIGINS:
        tombstone(f"workspace/back-{origin}.md", origin)
    # Deletes long settled on the machine, with their tombstones.
    for n in range(3):
        tombstone(f"workspace/gone{n}.md")
    # What a cut push of 2.0.0 left beside the name, and a person's own such file.
    m.put("workspace/by-the-lane.md.partial", b"half of something")
    m.put("workspace/film.mkv.partial", b"a person's own")
    return m, files


def _moved(m) -> list[dict]:
    return [f for f in m.frames if f.get("type") in ("file_push", "file_pull")]


async def test_a_pair_in_step_moves_nothing_and_only_heals(sync_world):
    m, files = await _installed(sync_world)
    before = m.tree()
    assert await sync_world.merge(m) is True
    await sync_world.quiet()
    assert _moved(m) == [] and not sync_world.binned() and not sync_world.notices
    assert m.tree() == before and sync_world.tree() == files
    assert _bases() == {rel: sha(data) for rel, data in files.items()}
    # The tombstones over files that came back are retired, the settled ones stay.
    assert _tombstones() == {f"workspace/gone{n}.md" for n in range(3)}


async def test_the_second_merge_finds_nothing_to_heal(sync_world, monkeypatch):
    m, _files = await _installed(sync_world)
    await sync_world.merge(m)
    plans: list = []
    real = sync_world.layer._sync_apply

    async def apply(run):
        plans.append(run.plan)
        return await real(run)

    monkeypatch.setattr(sync_world.layer, "_sync_apply", apply)
    await sync_world.merge(m)
    assert plans == [] and _moved(m) == []


async def test_one_save_and_one_machine_edit_are_one_push_and_one_pull(sync_world):
    m, _files = await _installed(sync_world)
    sync_world.write("workspace/by-a-merge.md", V2)
    m.put("workspace/by-the-lane.md", V3)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert [(f["type"], f["path"]) for f in sorted(_moved(m), key=lambda f: f["type"])] == [
        ("file_pull", "workspace/by-the-lane.md"), ("file_push", "workspace/by-a-merge.md")]
    assert m.holds("workspace/by-a-merge.md") == V2
    assert sync_world.holds("workspace/by-the-lane.md") == V3
    assert not sync_world.binned() and not sync_world.notices


async def test_a_machine_that_was_away_for_a_delete_and_an_edit(sync_world):
    """The delete takes the machine's copy with one in the bin, the edit travels."""
    m, _files = await _installed(sync_world)
    sync_world.path("workspace/by-a-report.md").unlink()
    tombstone("workspace/by-a-report.md", at=time.time() - 600)
    m.put("workspace/by-a-merge.md", V2)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds("workspace/by-a-report.md") is None
    assert sync_world.binned() == [("workspace/by-a-report.md", "deleted", V1)]
    assert sync_world.holds("workspace/by-a-merge.md") == V2


@pytest.mark.parametrize("entry", ["its bytes there", "its bytes gone", "ending within the hour"])
async def test_an_entry_2_0_0_made_answers_for_its_bytes_only_while_they_are_there(sync_world, entry):
    """The machine's copy of a file deleted here goes once these bytes are kept."""
    rel = "workspace/by-a-report.md"
    m, _files = await _installed(sync_world)
    binned(rel, V1, there=entry != "its bytes gone",
           ends_in=timedelta(minutes=30) if entry == "ending within the hour" else timedelta(days=5))
    sync_world.path(rel).unlink()
    tombstone(rel, at=time.time() - 600)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(rel) is None
    kept = [data for path, _why, data in sync_world.binned() if path == rel]
    assert kept == ([V1] if entry == "its bytes there" else [None, V1] if entry == "its bytes gone" else [V1, V1])


async def test_a_name_windows_refuses_is_never_sent_and_nothing_is_read_as_deleted(sync_world):
    """2.0.0 read the ok that names no file as a refusal too, so it left no base. The
    name is never sent there now: the platform's copy and the rest of the pair stay as
    they were."""
    m = await sync_world.machine(os_name="windows", folds=True)
    files = {"workspace/by-a-merge.md": V1, "workspace/other.md": V2}
    for rel, data in files.items():
        path = sync_world.write(rel, data, age=86400)
        m.put(rel, data, age=86400)
        base(rel, data, mtime=path.stat().st_mtime)
    refused = "workspace/10:30 call.md"
    sync_world.write(refused, V3, age=86400)
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
    assert [f["path"] for f in _moved(m)] == []
    assert sync_world.holds(refused) == V3 and refused not in _bases() and refused not in _tombstones()
    assert _bases() == {rel: sha(data) for rel, data in files.items()} and not sync_world.binned()


async def test_two_names_one_folding_machine_holds_as_one_file_both_stay(sync_world):
    """2.0.0 pushed both names, and the second push landed in the first one's file:
    the machine lists that file under the first name with the second one's bytes,
    and both pushes left a base. Nothing moves and nothing is read as deleted. The
    first name's base ends: the machine holds the second one's file. The merge
    tells the name it cannot put there once, and a save of the name it holds goes
    there: the file takes that name's spelling first, and the save replaces it."""
    m = await sync_world.machine(os_name="windows", folds=True)
    first, second = "workspace/Report.md", "workspace/report.md"
    for rel, data in ((first, V1), (second, V2)):
        path = sync_world.write(rel, data, age=86400)
        base(rel, data, mtime=path.stat().st_mtime)
    m.put(first, V2, age=86400)
    for _ in range(2):
        await sync_world.merge(m)
        await sync_world.quiet()
    assert _moved(m) == [] and m.tree() == {first: V2}
    assert sync_world.holds(first) == V1 and sync_world.holds(second) == V2
    told = ["Report.md cannot be put on a computer because it cannot keep it apart from report.md."]
    assert _bases() == {second: sha(V2)} and not sync_world.binned()
    assert [n["body"] for n in sync_world.notices] == told           # by the merge, once
    for rel in (second, first, first):
        await sync_world.save(rel, V3 + rel.encode())
        await sync_world.quiet()
    assert m.tree() == {second: V3 + second.encode()} and not m.pushes(first)
    assert [n["body"] for n in sync_world.notices] == told


async def test_a_read_after_the_upgrade_serves_what_both_hold_and_pushes_nothing(sync_world):
    m, files = await _installed(sync_world)
    machine_push_lane.machine_connected(MACHINE)
    for rel in ("workspace/by-a-merge.md", "workspace/by-a-read.md", "workspace/no-base-large.bin"):
        path = await remote_file_flow.pull_through("s-1", rel)
        assert path.read_bytes() == files[rel]
    assert not [f for f in _moved(m) if f["type"] == "file_push"] and not sync_world.binned()


async def test_a_read_of_a_file_both_sides_changed_since_2_0_0_moves_nothing(sync_world):
    """2.0.0 left a base that neither side holds any more (a save whose push it
    lost, an edit on the machine): the read serves the platform's copy, pulls
    nothing over it and pushes nothing, and the merge judges the two."""
    m, files = await _installed(sync_world)
    machine_push_lane.machine_connected(MACHINE)
    rel = "workspace/by-a-merge.md"
    sync_world.write(rel, V2, age=86400)
    m.put(rel, V3, age=30)
    path = await remote_file_flow.pull_through("s-1", rel)
    await sync_world.quiet()
    assert path.read_bytes() == sync_world.holds(rel) == V2 and m.holds(rel) == V3
    assert not [f for f in _moved(m) if f["type"] == "file_push"] and not sync_world.binned()
    assert _bases()[rel] == sha(V1)


async def test_a_live_report_after_the_upgrade_lands_as_it_did(sync_world):
    m, files = await _installed(sync_world)
    m.begin("s-1")
    m.put("workspace/by-a-report.md", V2, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds("workspace/by-a-report.md") == V2 and not sync_world.binned()
    assert _bases()["workspace/by-a-report.md"] == sha(V2)


@pytest.mark.parametrize("rel", ["workspace/back-dashboard.md", "workspace/back-live-delete.md",
                                 "workspace/by-a-merge.md", "workspace/empty.txt"])
async def test_an_agents_delete_after_the_upgrade_is_applied(sync_world, rel):
    """A stale tombstone over the file changes nothing."""
    m, _files = await _installed(sync_world)
    m.begin("s-1")
    m.remove(rel)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(rel) is None and rel in _tombstones()
    await sync_world.merge(m)
    assert sync_world.holds(rel) is None and m.holds(rel) is None


async def test_an_agents_delete_of_a_file_with_no_base_comes_back_once(sync_world):
    """No base names the copy the machine held, so it goes there again, and the
    push is the base. The next delete is applied."""
    rel = "workspace/no-base-kept.md"
    m, _files = await _installed(sync_world)
    m.begin("s-1")
    m.remove(rel)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(rel) == m.holds(rel) == V1 and _bases()[rel] == sha(V1)
    m.remove(rel)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(rel) is None and sync_world.binned() == [(rel, "deleted", V1)]


async def test_a_file_with_no_base_gone_from_the_machine_comes_back_at_a_merge(sync_world):
    rel = "workspace/no-base-kept.md"
    m, _files = await _installed(sync_world)
    m.remove(rel)
    await sync_world.merge(m)
    assert sync_world.holds(rel) == m.holds(rel) == V1 and _bases()[rel] == sha(V1)


async def test_a_large_file_with_no_base_gets_one_and_its_absence_removes_nothing(sync_world, monkeypatch):
    """2.0.0 recorded none, so it pushed such a file back. It has its base from the
    first merge, and is pushed back all the same."""
    rel = "workspace/no-base-large.bin"
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 1024)
    m, files = await _installed(sync_world)
    await sync_world.merge(m)
    assert _bases()[rel] == sha(files[rel]) and _moved(m) == []
    m.remove(rel)
    await sync_world.merge(m)
    await sync_world.quiet()
    assert sync_world.holds(rel) == m.holds(rel) == files[rel] and rel not in _tombstones()


@pytest.mark.parametrize("edited", [True, False])
async def test_a_delete_recorded_before_the_upgrade_and_a_copy_the_bin_cannot_keep(
        sync_world, monkeypatch, edited):
    """The machine's own edit stays and the record with it. The copy both last held
    goes."""
    rel = "workspace/by-a-report.md"
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    m, _files = await _installed(sync_world)
    sync_world.path(rel).unlink()
    tombstone(rel, at=time.time() - 600)
    if edited:
        m.put(rel, V2, age=86400)
    ends = sync_world.tombstone(rel)["expires_at"]
    await sync_world.merge(m)
    await sync_world.quiet()
    assert m.holds(rel) == (V2 if edited else None) and not sync_world.binned()
    assert (sync_world.tombstone(rel)["expires_at"] > ends) is edited
    assert len(sync_world.notices) == edited


async def test_a_hold_over_a_path_the_machine_reports_deleted_stands(sync_world):
    rel = "workspace/back-windows-hash-hold.md"
    m, _files = await _installed(sync_world)
    sync_world.path(rel).unlink()
    before = sync_world.tombstone(rel)
    m.begin("s-1")
    m.remove(rel)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.tombstone(rel) == before and rel not in _bases()


async def test_a_write_over_a_stale_record_ends_it(sync_world):
    """2.0.0 left it standing until a merge found both copies equal."""
    rel = "workspace/back-dashboard.md"
    m, _files = await _installed(sync_world)
    m.begin("s-1")
    m.put(rel, V2, age=0)
    await m.scan("s-1")
    await sync_world.quiet()
    assert sync_world.holds(rel) == V2 and rel not in _tombstones() and _bases()[rel] == sha(V2)


async def test_a_machine_with_no_rows_meets_the_agents_tombstones(sync_world):
    """A machine paired again keeps its folder and has a new name: what it holds
    equal is recorded, and an old copy of a deleted file goes with one in the bin."""
    _m, files = await _installed(sync_world)
    m2 = await sync_world.machine(OTHER)
    for rel, data in files.items():
        m2.put(rel, data, age=86400)
    m2.put("workspace/gone0.md", V1, age=86400 * 30)
    await sync_world.merge(m2)
    await sync_world.quiet()
    pushed = [f for f in _moved(m2) if f["type"] == "file_push" and f.get("action") != "delete"]
    assert pushed == [] and sync_world.tree() == files
    assert m2.holds("workspace/gone0.md") is None
    assert sync_world.binned() == [("workspace/gone0.md", "deleted", V1)]


async def test_a_library_row_in_bare_hex_is_read_as_the_base_it_is(sync_world, monkeypatch):
    """The mirror, the source and the row agree: nothing is projected, and the
    row is still bare hex when the two have been compared by content."""
    import os

    from services.knowledge import library_projector
    from storage.knowledge import db_knowledge_libraries, db_library_mirror_state
    monkeypatch.setattr(db_knowledge_libraries, "consumers_of", lambda source: [
        {"consumer_agent": AGENT, "subdir": "", "writable": True}])
    fanned: list = []

    async def fan_out(*a):
        fanned.append(a)

    monkeypatch.setattr(library_projector, "_fan_out", fan_out)
    source = sync_world.agents / "source" / "knowledge" / "guide.md"
    source.parent.mkdir(parents=True)
    source.write_bytes(V1)
    mirror = sync_world.write("knowledge/shared/source/guide.md", V1)
    at = time.time() - 86400
    os.utime(source, (at, at))
    os.utime(mirror, (at + 60, at + 60))                    # so the two are read, not only compared by time
    _row("INSERT INTO library_mirror_state (consumer_agent, source_agent, sub_rel, base_hash, base_size,"
         " base_mtime, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s)", AGENT, "source", "guide.md",
         hashlib.sha256(V1).hexdigest(), len(V1), at, LONG_AGO.isoformat())
    await library_projector.reconcile_source("source")
    assert fanned == [] and source.read_bytes() == mirror.read_bytes() == V1
    row = db_library_mirror_state.get_map(AGENT, "source")["guide.md"]
    assert row["base_hash"] == hashlib.sha256(V1).hexdigest()
    # And the row still says what a deliberate delete in the mirror is.
    mirror.unlink()
    await library_projector.reconcile_source("source")
    assert not source.exists()
    await asyncio.sleep(0)


async def test_the_stored_word_for_an_empty_file_is_the_one_the_code_knows(sync_world):
    from core.remote.sync.merge import _EMPTY_CONTENT_HASH
    assert _EMPTY_CONTENT_HASH == EMPTY == sha(b"")
