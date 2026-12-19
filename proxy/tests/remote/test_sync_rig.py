"""The rig answers as the program does: what the sync tests rest on."""

import asyncio

import pytest

from core.remote import remote_file_flow
from tests.remote.sync_rig import AGENT, MACHINE, REL, sha, until

pytestmark = pytest.mark.asyncio


async def test_a_save_reaches_the_machine_and_the_base_names_it(sync_world):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    await sync_world.save(REL, b"hello")
    await sync_world.quiet()
    assert m.holds(REL) == b"hello" and sync_world.base(REL) == sha(b"hello")


async def test_a_scan_reports_once_and_the_platform_holds_it(sync_world):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    m.begin("s-1")
    m.put(REL, b"made on the machine")
    assert [c["path"] for c in await m.scan("s-1")] == [REL]
    await sync_world.quiet()
    assert sync_world.holds(REL) == b"made on the machine"
    assert sync_world.base(REL) == sha(b"made on the machine")
    assert await m.scan("s-1") == []


async def test_a_push_is_never_reported_back(sync_world):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    m.begin("s-1")
    await sync_world.save(REL, b"hello")
    await sync_world.quiet()
    assert await m.scan("s-1") == []


async def test_a_large_write_is_pulled_in_chunks(sync_world):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    m.begin("s-1")
    data = b"x" * (3 * 1024 * 1024)
    m.put(REL, data)
    changes = await m.scan("s-1")
    assert "content_b64" not in changes[0] and changes[0]["size"] == len(data)
    await sync_world.quiet()
    assert sync_world.holds(REL) == data
    assert sum(1 for f in m.sent if f.get("type") == "file_content") == 6


async def test_what_the_machine_says_keeps_its_order_while_the_link_is_down(sync_world):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    m.begin("s-1")
    m.put(REL, b"offline")
    await m.drop()
    await m.scan("s-1")
    assert sync_world.holds(REL) is None and len(m.control) == 1
    await m.connect()
    await sync_world.quiet()
    assert sync_world.holds(REL) == b"offline"


async def test_a_held_pull_lands_when_its_lane_opens(sync_world):
    m = await sync_world.machine()
    sync_world.hold("s-1")
    m.put(REL, b"on the machine")
    m.bulk_open.clear()
    read = asyncio.ensure_future(remote_file_flow.pull_through("s-1", REL))
    await until(lambda: len(m.bulk) == 1)
    assert not read.done() and sync_world.holds(REL) is None
    m.let_out()
    assert (await read).read_bytes() == b"on the machine"


async def test_a_merge_runs_over_the_programs_own_manifest(sync_world):
    m = await sync_world.machine()
    m.put("workspace/a.md", b"from the machine")
    sync_world.write("workspace/b.md", b"from the platform")
    assert await sync_world.merge() is True
    assert m.tree() == sync_world.tree() == {
        "workspace/a.md": b"from the machine", "workspace/b.md": b"from the platform"}


async def test_the_programs_own_refusals_are_what_the_platform_hears(sync_world):
    from services.path_policy_v2 import PathRef
    m = await sync_world.machine()
    m.put(REL, b"old")
    stale: dict = {}
    assert await sync_world.cm.push_file(
        MACHINE, PathRef("agent_tree", REL), b"new", agent_slug=AGENT,
        expect={"size": 99, "mtime_ns": 1}, stale_out=stale) is False
    assert stale["reason"] == "changed" and m.holds(REL) == b"old"
    # No record: a file older than the live window is replaced blind.
    assert await sync_world.cm.push_file(
        MACHINE, PathRef("agent_tree", REL), b"new", agent_slug=AGENT, expect="live") is True
    m.put(REL, b"just written", age=0)
    assert await sync_world.cm.push_file(
        MACHINE, PathRef("agent_tree", REL), b"newer", agent_slug=AGENT, expect="live",
        stale_out=stale) is False
    assert stale["reason"] == "live" and m.holds(REL) == b"just written"


async def test_a_folding_folder_finds_a_file_by_another_case(sync_world):
    """A push that expects nothing over the file stored under another case: the
    stored name takes the frame's spelling, and the write replaces it."""
    from services.path_policy_v2 import PathRef
    m = await sync_world.machine(os_name="darwin", folds=True)
    m.put("workspace/Notes.md", b"one")
    assert await sync_world.cm.push_file(
        MACHINE, PathRef("agent_tree", "workspace/notes.md"), b"two", agent_slug=AGENT) is True
    assert m.tree() == {"workspace/notes.md": b"two"}
