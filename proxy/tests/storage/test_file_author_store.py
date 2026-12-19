"""Tests for storage/files/file_author_store.py — persisted platform last-writer.

Run individually (the conftest DB pool exhausts if test files run together):
    proxy/venv/bin/python -m pytest tests/storage/test_file_author_store.py
"""

import pytest

from storage.files import file_author_store as fa

A = "agent-x"


def test_record_and_get():
    assert fa.get(A, "workspace/a.txt") is None
    fa.record(A, "workspace/a.txt", "alice")
    assert fa.get(A, "workspace/a.txt") == "alice"


def test_a_write_with_no_person_ends_the_row():
    fa.record(A, "workspace/a.txt", "alice")
    fa.record(A, "workspace/a.txt", "")
    assert fa.get(A, "workspace/a.txt") is None


def test_record_upserts():
    fa.record(A, "workspace/a.txt", "alice")
    fa.record(A, "workspace/a.txt", "bob")
    assert fa.get(A, "workspace/a.txt") == "bob"


def test_clear():
    fa.record(A, "workspace/a.txt", "alice")
    fa.clear(A, "workspace/a.txt")
    assert fa.get(A, "workspace/a.txt") is None


def test_isolated_per_agent():
    fa.record(A, "p", "alice")
    fa.record("agent-y", "p", "bob")
    assert fa.get(A, "p") == "alice"
    assert fa.get("agent-y", "p") == "bob"


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["a platform write", "a save", "a memory change"])
async def test_each_writer_ends_the_row_for_a_write_with_no_person(door, tmp_path, monkeypatch):
    """An agent's own run or a system write: the file's author row ends, so a copy
    that loses a clash later is nobody's, and never the last person's."""
    import config
    from services.infra import file_bookkeeping
    from services.memory import memory_publish
    from services.memory.memory_file import OpResult
    from services.notifications import notification_manager
    from services.remote import workspace_fanout

    async def nothing(*a, **kw):
        return []

    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    rel = "memories/notes.md" if door == "a memory change" else "workspace/a.txt"
    (tmp_path / A / rel).parent.mkdir(parents=True)
    (tmp_path / A / rel).write_bytes(b"bytes")
    fa.record(A, rel, "alice")
    if door == "a platform write":
        monkeypatch.setattr(file_bookkeeping, "schedule_library_projection", lambda *a, **kw: None)
        await file_bookkeeping.record_platform_write(A, rel, None)
    elif door == "a save":
        monkeypatch.setattr(workspace_fanout, "mark_fan_out_targets", nothing)
        monkeypatch.setattr(workspace_fanout, "_schedule_save_fan_out", lambda *a, **kw: None)
        assert await workspace_fanout.propagate_write(A, rel, b"other bytes", writer=None)
    else:
        monkeypatch.setattr(workspace_fanout, "has_fanout_candidates", lambda *a, **kw: False)
        monkeypatch.setattr(notification_manager, "broadcast_file_updated", nothing)
        await memory_publish.publish_changes(A, tmp_path / A, tmp_path / A / "memories",
                                             OpResult(output="", changed=["notes.md"]), writer_slug=None)
    assert fa.get(A, rel) is None
