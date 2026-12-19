"""A file on the paired computer outside the agent's folder, read by a tool of a
remote session and saved back, against the program's own writer: the save
expects the copy it was pulled from by its hash, a copy changed there refuses
it, and the refused bytes are kept before a read pulls the computer's copy over
the cache.

The machine is paired with access to its whole disk (``allow_full_fs``), so the
program's own host policy admits a path beneath the test's folder. The
platform's write rule for the session (``_may_write_host_path``) is taken as
given: the rig's session carries no host policy of its own.
"""

import pytest

from core.remote import remote_file_flow
from tests.remote.sync_rig import sha

pytestmark = pytest.mark.asyncio

PULLED = b"the document as the tool read it"
EDIT = b"the agent's edit on the computer"
SAVE = b"the tool's save"


async def _a_document(world, monkeypatch, tmp_path):
    """A document on the computer, outside the agent's folder, read by a tool of
    the session: the machine, its path there and the platform's cache of it."""
    import config
    from satellite.host import satellite_policy
    monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
    config.SESSIONS_DIR.mkdir()
    monkeypatch.setattr(satellite_policy, "is_full_fs_allowed", lambda: True)
    monkeypatch.setattr(remote_file_flow, "_may_write_host_path", lambda session_id, abs_path: True)
    m = await world.machine()
    world.hold("s-1")
    doc = tmp_path / "desktop" / "report.docx"
    doc.parent.mkdir()
    doc.write_bytes(PULLED)
    cache = await remote_file_flow.pull_through_host_path("s-1", str(doc))
    assert cache is not None and cache.read_bytes() == PULLED
    return m, doc, cache


async def _written(monkeypatch, cache) -> dict:
    """The tool's save: the file-written hook, as a Docker tool calls it."""
    from api.hooks import lifecycle

    async def _matches(*a, **kw):
        return None

    monkeypatch.setattr(lifecycle, "verify_session_match_async", _matches)
    return await lifecycle.hook_file_written(
        lifecycle.HookFileWrittenRequest(session_id="s-1", path=str(cache)), authorization="Bearer test")


async def test_a_host_save_over_an_edit_is_refused_with_its_sentence_on_the_rig(sync_world, monkeypatch, tmp_path):
    """A host save expects the pulled hash: over an edit the program refuses it, and the hook says why."""
    m, doc, cache = await _a_document(sync_world, monkeypatch, tmp_path)
    doc.write_bytes(EDIT)
    cache.write_bytes(SAVE)
    answer = await _written(monkeypatch, cache)
    assert answer == {"ok": False, "kind": "satellite_host", "error": remote_file_flow.HOST_SAVE_REFUSED}
    assert doc.read_bytes() == EDIT and [p.name for p in doc.parent.iterdir()] == ["report.docx"]
    save = [f for f in m.frames if f.get("type") == "file_push" and f.get("path") == str(doc)]
    assert len(save) == 1 and save[0]["expect"]["hashes"] == [sha(PULLED)]
    assert [f["status"] for f in m.sent if f.get("command_id") == save[0]["command_id"]] == ["stale"]


async def test_a_tools_refused_save_is_kept_before_the_next_read(sync_world, monkeypatch, tmp_path):
    """A tool's refused host save is in the person's Recover bin before the next read pulls over the cache."""
    _m, doc, cache = await _a_document(sync_world, monkeypatch, tmp_path)
    doc.write_bytes(EDIT)
    cache.write_bytes(SAVE)
    assert (await _written(monkeypatch, cache))["ok"] is False
    kept = [("users/alice/workspace/Not saved/report.docx", "conflict", SAVE)]
    assert sync_world.binned() == kept
    assert await remote_file_flow.pull_through_host_path("s-1", str(doc)) == cache
    assert cache.read_bytes() == doc.read_bytes() == EDIT and sync_world.binned() == kept
