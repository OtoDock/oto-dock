"""Tests for the Workspace Recover Bin.

Covers ``storage/files/recover_bin_store.py`` (capture scope/owner resolution, size
cap, ``list_for`` per-user/manager/admin scoping with NO cross-user leak,
``delete_expired`` removing rows AND on-disk bytes) and the ``api/agents/agents.py``
recover-bin endpoints (restore → original path; collision → "(recovered)"
suffix that NEVER overrides; satellite re-sync fan-out; server-side scope
re-check denial; entry consumed only on a successful restore).

Run individually (the conftest DB pool exhausts if test files run together):
    proxy/venv/bin/python -m pytest tests/storage/test_recover_bin.py
"""

from pathlib import Path

import pytest

import config
from storage.files import recover_bin_store as rb

AGENT = "test-agent"


@pytest.fixture(autouse=True)
def _recover_bin_dir(tmp_path, monkeypatch):
    """Redirect the on-disk recover-bin root to a per-test temp dir so tests
    never touch the real platform data dir. The bytes promised to held copies
    are the process's memory."""
    monkeypatch.setattr(config, "RECOVER_BIN_DIR", tmp_path / "recover-bin")
    monkeypatch.setattr(rb, "_promised", {})
    return tmp_path


def _bytes_path(agent, entry_id):
    return config.RECOVER_BIN_DIR / agent / entry_id


# ---------------------------------------------------------------------------
# capture(): scope + owner resolution
# ---------------------------------------------------------------------------

def test_capture_user_scope_resolves_owner(monkeypatch):
    monkeypatch.setattr(
        "storage.database.get_user_sub_by_username",
        lambda slug: "user-viewer" if slug == "alice" else None,
    )
    entry = rb.capture(AGENT, "users/alice/notes.txt", b"hello", "deleted")
    assert entry is not None
    assert entry["scope"] == "user"
    assert entry["owner_sub"] == "user-viewer"
    assert entry["original_name"] == "notes.txt"
    assert entry["reason"] == "deleted"
    assert entry["size"] == 5
    # Bytes captured on disk.
    assert _bytes_path(AGENT, entry["entry_id"]).read_bytes() == b"hello"


def test_capture_shared_scope_for_workspace():
    entry = rb.capture(AGENT, "workspace/sub/doc.txt", b"x", "deleted")
    assert entry is not None
    assert entry["scope"] == "shared"
    assert entry["owner_sub"] == ""


def test_capture_unknown_user_falls_back_to_shared(monkeypatch):
    # A users/<slug>/ whose slug no longer maps to a user is never orphaned —
    # it becomes shared (manager/admin recoverable) rather than lost.
    monkeypatch.setattr(
        "storage.database.get_user_sub_by_username", lambda slug: None,
    )
    entry = rb.capture(AGENT, "users/ghost/x.txt", b"x", "conflict")
    assert entry is not None
    assert entry["scope"] == "shared"
    assert entry["owner_sub"] == ""


def test_capture_invalid_reason_raises():
    with pytest.raises(ValueError):
        rb.capture(AGENT, "workspace/x.txt", b"x", "bogus")


# ---------------------------------------------------------------------------
# capture(): size cap + empty
# ---------------------------------------------------------------------------

def test_capture_over_cap_returns_none(monkeypatch):
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
    entry = rb.capture(AGENT, "workspace/big.bin", b"12345", "deleted")
    assert entry is None
    # No row persisted (and no bytes).
    assert rb.list_for(AGENT, "user-admin", True, True, True) == []


def test_capture_empty_returns_none():
    assert rb.capture(AGENT, "workspace/empty.txt", b"", "deleted") is None


def test_capture_at_cap_boundary_is_binned(monkeypatch):
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 5)
    entry = rb.capture(AGENT, "workspace/exact.bin", b"12345", "deleted")
    assert entry is not None


# ---------------------------------------------------------------------------
# capture(): exclude session-state / config / secret paths; idempotency
# ---------------------------------------------------------------------------

def test_capture_excludes_session_and_secret_paths():
    # Session state + secrets are NEVER binned — they're rewritten every sync
    # and would flood the bin + leak credentials.
    assert rb.capture(AGENT, "users/dave/.claude/settings.json", b"x", "conflict") is None
    assert rb.capture(AGENT, "users/dave/.credentials/google-tokens/a.json", b"x", "conflict") is None
    assert rb.capture(AGENT, ".codex/sessions/s.jsonl", b"x", "deleted") is None
    # The agent config/ folder (prompt + context) IS recoverable — manager-
    # curated, like knowledge/. Real workspace content too, including a dotfile
    # deep in a repo (only the platform dot-DIRS are excluded, not every dotfile).
    assert rb.capture(AGENT, "config/prompt.md", b"x", "conflict") is not None
    assert rb.capture(AGENT, "knowledge/ref.md", b"x", "conflict") is not None
    assert rb.capture(AGENT, "users/dave/workspace/repo/.gitignore", b"x", "deleted") is not None
    assert rb.capture(AGENT, "workspace/doc.txt", b"x", "deleted") is not None


def test_capture_is_idempotent():
    e1 = rb.capture(AGENT, "workspace/dup.txt", b"same", "deleted")
    assert e1 is not None
    # Same path + same bytes → not re-binned (collapses the dashboard-delete +
    # reconnect-reconcile double-capture, and stops per-sync re-binning).
    assert rb.capture(AGENT, "workspace/dup.txt", b"same", "deleted") is None
    # A genuinely different version IS binned.
    assert rb.capture(AGENT, "workspace/dup.txt", b"changed", "conflict") is not None
    out = rb.list_for(AGENT, "user-admin", True, True, True)
    assert len([x for x in out if x["rel_path"] == "workspace/dup.txt"]) == 2


# ---------------------------------------------------------------------------
# list_for(): scoping — no cross-user leak
# ---------------------------------------------------------------------------

def _seed_three(monkeypatch):
    """alice (user-viewer) + bob (user-viewer2) user files + one shared file."""
    monkeypatch.setattr(
        "storage.database.get_user_sub_by_username",
        {"alice": "user-viewer", "bob": "user-viewer2"}.get,
    )
    rb.capture(AGENT, "users/alice/a.txt", b"a", "deleted")
    rb.capture(AGENT, "users/bob/b.txt", b"b", "deleted")
    rb.capture(AGENT, "workspace/shared.txt", b"s", "deleted")


def test_list_member_sees_only_own(monkeypatch):
    _seed_three(monkeypatch)
    # A viewer (no shared write) sees ONLY their own personal file.
    out = rb.list_for(AGENT, "user-viewer", can_edit=False, can_manage=False, is_admin=False)
    assert {e["rel_path"] for e in out} == {"users/alice/a.txt"}


def test_list_other_member_sees_only_own(monkeypatch):
    _seed_three(monkeypatch)
    out = rb.list_for(AGENT, "user-viewer2", can_edit=False, can_manage=False, is_admin=False)
    assert {e["rel_path"] for e in out} == {"users/bob/b.txt"}


def test_list_admin_sees_shared_but_not_others_personal(monkeypatch):
    # Personal files are owner-only — the admin bypass is gone. An admin sees
    # every SHARED entry plus their own users/ files, never someone else's.
    _seed_three(monkeypatch)
    out = rb.list_for(AGENT, "user-admin", can_edit=True, can_manage=True, is_admin=True)
    assert {e["rel_path"] for e in out} == {"workspace/shared.txt"}


def test_list_admin_sees_own_personal(monkeypatch):
    monkeypatch.setattr(
        "storage.database.get_user_sub_by_username",
        {"boss": "user-admin"}.get,
    )
    rb.capture(AGENT, "users/boss/mine.txt", b"m", "deleted")
    out = rb.list_for(AGENT, "user-admin", can_edit=True, can_manage=True, is_admin=True)
    assert {e["rel_path"] for e in out} == {"users/boss/mine.txt"}


def test_list_orphaned_personal_falls_back_to_manager_tier(monkeypatch):
    # Slug no longer maps to a user → no owner_sub → manager-tier fallback so
    # the entry is never left unrecoverable (admins included via can_manage).
    monkeypatch.setattr(
        "storage.database.get_user_sub_by_username", lambda slug: None,
    )
    rb.capture(AGENT, "users/ghost/lost.txt", b"g", "deleted")
    admin = rb.list_for(AGENT, "user-admin", can_edit=True, can_manage=True, is_admin=True)
    assert {e["rel_path"] for e in admin} == {"users/ghost/lost.txt"}
    viewer = rb.list_for(AGENT, "user-viewer", can_edit=False, can_manage=False, is_admin=False)
    assert viewer == []


def _seed_tiers():
    """One file in each shared tier area: workspace, knowledge, config."""
    rb.capture(AGENT, "workspace/w.txt", b"w", "conflict")
    rb.capture(AGENT, "knowledge/k.md", b"k", "conflict")
    rb.capture(AGENT, "config/prompt.md", b"c", "conflict")


def test_list_viewer_sees_no_shared_tiers():
    _seed_tiers()
    out = rb.list_for(AGENT, "user-viewer", can_edit=False, can_manage=False, is_admin=False)
    assert out == []


def test_list_editor_sees_workspace_only():
    _seed_tiers()
    # Editor writes the shared workspace but NOT knowledge/config.
    out = rb.list_for(AGENT, "user-viewer", can_edit=True, can_manage=False, is_admin=False)
    assert {e["rel_path"] for e in out} == {"workspace/w.txt"}


def test_list_manager_sees_workspace_knowledge_config():
    _seed_tiers()
    out = rb.list_for(AGENT, "user-manager", can_edit=True, can_manage=True, is_admin=False)
    assert {e["rel_path"] for e in out} == {
        "workspace/w.txt", "knowledge/k.md", "config/prompt.md",
    }


def test_list_excludes_expired(monkeypatch):
    rb.capture(AGENT, "workspace/old.txt", b"x", "deleted", ttl_days=-1)
    rb.capture(AGENT, "workspace/new.txt", b"y", "deleted")
    out = rb.list_for(AGENT, "user-admin", can_edit=True, can_manage=True, is_admin=True)
    assert {e["rel_path"] for e in out} == {"workspace/new.txt"}


# ---------------------------------------------------------------------------
# delete() + delete_expired(): rows AND bytes
# ---------------------------------------------------------------------------

def test_delete_expired_removes_rows_and_bytes():
    expired = rb.capture(AGENT, "workspace/old.txt", b"x", "deleted", ttl_days=-1)
    alive = rb.capture(AGENT, "workspace/new.txt", b"y", "deleted")
    assert _bytes_path(AGENT, expired["entry_id"]).exists()

    removed = rb.delete_expired()
    assert removed == 1
    assert rb.get(expired["entry_id"]) is None
    assert not _bytes_path(AGENT, expired["entry_id"]).exists()
    # The non-expired entry survives (row + bytes).
    assert rb.get(alive["entry_id"]) is not None
    assert _bytes_path(AGENT, alive["entry_id"]).exists()


def test_delete_removes_row_and_bytes():
    e = rb.capture(AGENT, "workspace/x.txt", b"x", "deleted")
    p = _bytes_path(AGENT, e["entry_id"])
    assert p.exists()
    rb.delete(e["entry_id"])
    assert rb.get(e["entry_id"]) is None
    assert not p.exists()


# ---------------------------------------------------------------------------
# prune_missing_blobs() + prune_orphan_blobs(): rows and bytes agree
# ---------------------------------------------------------------------------

def test_prune_drops_rows_whose_bytes_are_gone_or_short():
    kept = rb.capture(AGENT, "workspace/kept.txt", b"kept", "deleted")
    gone = rb.capture(AGENT, "workspace/gone.txt", b"gone", "deleted")
    short = rb.capture(AGENT, "workspace/short.txt", b"0123456789", "deleted")
    _bytes_path(AGENT, gone["entry_id"]).unlink()
    _bytes_path(AGENT, short["entry_id"]).write_bytes(b"0123")
    # A short file is never restored as the file, even before the sweep.
    assert rb.read_bytes(rb.get(short["entry_id"])) is None

    assert rb.prune_missing_blobs() == 2
    assert rb.get(gone["entry_id"]) is None and rb.get(short["entry_id"]) is None
    assert rb.read_bytes(rb.get(kept["entry_id"])) == b"kept"


def test_prune_dry_run_counts_and_keeps():
    e = rb.capture(AGENT, "workspace/gone.txt", b"gone", "deleted")
    _bytes_path(AGENT, e["entry_id"]).unlink()
    assert rb.prune_missing_blobs(dry_run=True) == 1
    assert rb.get(e["entry_id"]) is not None


def test_prune_never_empties_the_bin_when_its_root_is_missing_or_a_file(tmp_path, monkeypatch):
    e = rb.capture(AGENT, "workspace/a.txt", b"a", "deleted")
    monkeypatch.setattr(config, "RECOVER_BIN_DIR", tmp_path / "moved-away")
    assert rb.prune_missing_blobs() == 0
    (tmp_path / "a-file").write_text("x")
    monkeypatch.setattr(config, "RECOVER_BIN_DIR", tmp_path / "a-file")
    assert rb.prune_missing_blobs() == 0
    assert rb.get(e["entry_id"]) is not None


def test_prune_keeps_a_row_it_cannot_check(monkeypatch):
    import errno
    e = rb.capture(AGENT, "workspace/a.txt", b"a", "deleted")
    real_lstat = rb.os.lstat

    def denied(path, *a, **kw):
        if str(path).endswith(e["entry_id"]):
            raise PermissionError(errno.EACCES, "denied")
        return real_lstat(path, *a, **kw)
    monkeypatch.setattr(rb.os, "lstat", denied)
    assert rb.prune_missing_blobs() == 0
    assert rb.get(e["entry_id"]) is not None


def test_prune_pages_and_counts_only_what_it_deleted(monkeypatch):
    monkeypatch.setattr(rb, "_PRUNE_PAGE", 2)
    entries = [rb.capture(AGENT, f"workspace/f{i}.txt", f"body {i}".encode(), "deleted") for i in range(5)]
    for e in entries:
        _bytes_path(AGENT, e["entry_id"]).unlink()
    # A restore or a discard takes one row between the page read and the
    # DELETE: the count is what the DELETE removed.
    taken = entries[0]["entry_id"]
    real_state = rb._blob_state

    def racing(path, size):
        if str(path).endswith(taken):
            with rb.get_conn() as conn:
                conn.execute("DELETE FROM recover_bin WHERE entry_id=%s", (taken,))
        return real_state(path, size)
    monkeypatch.setattr(rb, "_blob_state", racing)
    assert rb.prune_missing_blobs() == 4
    assert all(rb.get(e["entry_id"]) is None for e in entries)


@pytest.mark.asyncio
async def test_a_start_drops_the_bins_rows_without_files_and_deletes_no_file():
    import os
    import time

    import startup
    kept = rb.capture(AGENT, "workspace/kept.txt", b"kept", "deleted")
    gone = rb.capture(AGENT, "workspace/gone.txt", b"gone", "deleted")
    _bytes_path(AGENT, gone["entry_id"]).unlink()
    # A file no row names, older than the sweep's day of grace.
    rowless = config.RECOVER_BIN_DIR / AGENT / ("e" * 32)
    rowless.write_bytes(b"from another database")
    os.utime(rowless, (time.time() - 3 * 86400,) * 2)
    await startup._boot_recover_bin()
    assert rb.get(gone["entry_id"]) is None
    assert rb.read_bytes(rb.get(kept["entry_id"])) == b"kept"
    assert rowless.read_bytes() == b"from another database"


def test_orphan_pass_deletes_old_rowless_bytes_only():
    import os
    import time
    e = rb.capture(AGENT, "workspace/a.txt", b"a", "deleted")
    d = config.RECOVER_BIN_DIR / AGENT
    old = d / ("f" * 32)
    young = d / ("e" * 32)
    old.write_bytes(b"old")
    young.write_bytes(b"young")
    past = time.time() - 2 * 86400
    os.utime(old, (past, past))
    os.utime(_bytes_path(AGENT, e["entry_id"]), (past, past))
    leftover = config.RECOVER_BIN_DIR / "gone-agent"
    leftover.mkdir()
    (leftover / ("d" * 32)).write_bytes(b"x")
    os.utime(leftover / ("d" * 32), (past, past))

    assert rb.prune_orphan_blobs(dry_run=True) == 2
    assert old.exists()
    assert rb.prune_orphan_blobs() == 2
    assert not old.exists() and young.exists()
    assert rb.read_bytes(rb.get(e["entry_id"])) == b"a"   # a row's bytes are never touched
    assert not leftover.exists()                           # an emptied agent dir goes


# ---------------------------------------------------------------------------
# Restore endpoint: collision, re-sync, scope re-check, consume-on-success
# ---------------------------------------------------------------------------

def _admin():
    from auth.providers import UserContext
    return UserContext(sub="user-admin", email="a@t", name="Admin", role="admin")


def _member_with_agent():
    from auth.providers import UserContext
    return UserContext(
        sub="user-viewer", email="v@t", name="Viewer", role="member",
        agents=[AGENT], agent_roles={AGENT: "viewer"},
    )


def _editor_with_agent():
    from auth.providers import UserContext
    return UserContext(
        sub="user-viewer", email="e@t", name="Editor", role="member",
        agents=[AGENT], agent_roles={AGENT: "editor"},
    )


def _manager_with_agent():
    from auth.providers import UserContext
    return UserContext(
        sub="user-manager", email="m@t", name="Manager", role="member",
        agents=[AGENT], agent_roles={AGENT: "manager"},
    )


def _make_agent():
    from storage.agents import agent_store
    agent_store.create_agent(AGENT, "Test Agent")
    agent_store._invalidate_cache()


@pytest.fixture
def _fanout_calls(monkeypatch):
    """Capture workspace_fanout.fan_out_write calls instead of hitting satellites.

    Restore publishes through ``file_bookkeeping.push_file_write`` (the same helper
    every other platform write uses), which skips the network push when the
    agent has no fan-out candidates — so the gate is forced open here to keep
    exercising the push. The bookkeeping half of that helper (tombstone
    retire / author / library projection) runs BEFORE the gate and is
    unconditional.
    """
    calls = []

    async def _fake(agent_slug, rel_path, source, **kw):
        # The publish hands the fan-out the platform copy's Path (read beneath
        # the root there); the recorder reads it so the assertions see bytes.
        content = source if isinstance(source, bytes) else Path(source).read_bytes()  # noqa: ASYNC240  # a test's own temporary files
        calls.append((agent_slug, rel_path, content))

    monkeypatch.setattr("services.remote.workspace_fanout.fan_out_write", _fake)
    monkeypatch.setattr(
        "services.remote.workspace_fanout.has_fanout_candidates",
        lambda *a, **kw: True)
    return calls


@pytest.mark.asyncio
async def test_restore_no_collision_writes_original_path(_fanout_calls):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "workspace/new.txt", b"data", "deleted")

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    assert [r["rel_path"] for r in res["restored"]] == ["workspace/new.txt"]
    assert res["renamed"] == []
    dest = config.get_agent_dir(AGENT) / "workspace/new.txt"
    assert dest.read_bytes() == b"data"
    assert _fanout_calls == [(AGENT, "workspace/new.txt", b"data")]
    # Entry consumed on success.
    assert rb.get(e["entry_id"]) is None


@pytest.mark.asyncio
async def test_a_restore_whose_caller_leaves_writes_to_its_end_and_closes_its_entry(_fanout_calls, monkeypatch):
    """The caller leaves while the entry is written out: the write goes on with
    its descriptor open, and the descriptor is closed after it, by its thread."""
    import asyncio
    import os
    import threading

    from api.agents import file_io
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    _make_agent()
    e = rb.capture(AGENT, "workspace/new.txt", b"data" * 1024, "deleted")
    real, started, go_on, seen = file_io._restore_write_sync, threading.Event(), threading.Event(), {}

    def slow_write(name, sub, content):
        started.set()
        go_on.wait(10)
        seen["fd"] = content.fd
        try:
            os.fstat(content.fd)
            seen["open"] = True
        except OSError:
            seen["open"] = False
        return real(name, sub, content)

    monkeypatch.setattr(file_io, "_restore_write_sync", slow_write)
    task = asyncio.ensure_future(restore_recover_bin(AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]),
                                                     _admin()))
    await asyncio.to_thread(started.wait, 10)
    task.cancel()
    await asyncio.sleep(0.05)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen["open"] is True
    with pytest.raises(OSError):
        os.fstat(seen["fd"])
    assert (config.get_agent_dir(AGENT) / "workspace/new.txt").read_bytes() == b"data" * 1024


@pytest.mark.asyncio
async def test_restore_collision_uses_suffix_never_overrides(_fanout_calls):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    # A current file already occupies the original path.
    dest = config.get_agent_dir(AGENT) / "workspace/doc.txt"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"current")
    e = rb.capture(AGENT, "workspace/doc.txt", b"old", "conflict")

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    # Original is NEVER overridden.
    assert dest.read_bytes() == b"current"
    # Recovered alongside with the "(recovered)" suffix.
    recovered = config.get_agent_dir(AGENT) / "workspace/doc (recovered).txt"
    assert recovered.read_bytes() == b"old"
    assert [r["rel_path"] for r in res["restored"]] == [
        "workspace/doc (recovered).txt",
    ]
    assert res["renamed"][0]["original"] == "workspace/doc.txt"
    assert res["renamed"][0]["restored_as"] == "workspace/doc (recovered).txt"
    assert _fanout_calls == [(AGENT, "workspace/doc (recovered).txt", b"old")]


@pytest.mark.asyncio
async def test_restore_denies_member_on_shared(_fanout_calls):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "workspace/shared.txt", b"x", "deleted")  # scope=shared

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]),
        _member_with_agent(),
    )
    assert res["denied"] == [e["entry_id"]]
    assert res["restored"] == []
    # NOT consumed — a manager can still recover it.
    assert rb.get(e["entry_id"]) is not None
    assert _fanout_calls == []


@pytest.mark.asyncio
async def test_restore_allows_member_on_own_user_file(_fanout_calls, monkeypatch):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    monkeypatch.setattr(
        "storage.database.get_user_sub_by_username",
        lambda slug: "user-viewer" if slug == "viewer" else None,
    )
    e = rb.capture(AGENT, "users/viewer/note.txt", b"mine", "deleted")
    assert e["scope"] == "user" and e["owner_sub"] == "user-viewer"

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]),
        _member_with_agent(),
    )
    assert [r["rel_path"] for r in res["restored"]] == ["users/viewer/note.txt"]
    assert rb.get(e["entry_id"]) is None


@pytest.mark.asyncio
async def test_restore_denies_admin_on_other_users_personal(_fanout_calls, monkeypatch):
    # Personal entries are owner-only: the blanket admin bypass is gone. The
    # entry is NOT consumed — the owner can still recover it themselves.
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    monkeypatch.setattr(
        "storage.database.get_user_sub_by_username",
        lambda slug: "user-viewer" if slug == "viewer" else None,
    )
    e = rb.capture(AGENT, "users/viewer/note.txt", b"mine", "deleted")
    assert e["owner_sub"] == "user-viewer"

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    assert res["denied"] == [e["entry_id"]]
    assert res["restored"] == []
    assert rb.get(e["entry_id"]) is not None
    assert _fanout_calls == []


@pytest.mark.asyncio
async def test_restore_admin_keeps_manager_tier_on_config(_fanout_calls):
    # Admins stay manager-equivalent for the SHARED scopes — config restores work.
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "config/prompt.md", b"prompt", "deleted")

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    # Pre-1.4 persona entries restore under the current filename.
    assert [r["rel_path"] for r in res["restored"]] == ["config/agent.md"]
    assert rb.get(e["entry_id"]) is None


@pytest.mark.asyncio
async def test_discard_removes_without_restoring(_fanout_calls):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, discard_recover_bin
    e = rb.capture(AGENT, "workspace/junk.txt", b"x", "deleted")
    res = await discard_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    assert res["discarded"] == [e["entry_id"]]
    assert res["denied"] == []
    assert rb.get(e["entry_id"]) is None  # gone for good
    assert _fanout_calls == []  # no restore, no re-sync


@pytest.mark.asyncio
async def test_discard_denies_member_on_shared():
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, discard_recover_bin
    e = rb.capture(AGENT, "workspace/shared.txt", b"x", "deleted")  # scope=shared
    res = await discard_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]),
        _member_with_agent(),
    )
    assert res["denied"] == [e["entry_id"]]
    assert res["discarded"] == []
    assert rb.get(e["entry_id"]) is not None  # manager-only — NOT removed


@pytest.mark.asyncio
async def test_restore_editor_can_restore_shared_workspace(_fanout_calls):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "workspace/team.txt", b"data", "conflict")
    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]),
        _editor_with_agent(),
    )
    assert [r["rel_path"] for r in res["restored"]] == ["workspace/team.txt"]
    assert rb.get(e["entry_id"]) is None


@pytest.mark.asyncio
async def test_restore_editor_denied_on_knowledge(_fanout_calls):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "knowledge/ref.md", b"data", "conflict")
    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]),
        _editor_with_agent(),
    )
    assert res["denied"] == [e["entry_id"]]
    assert rb.get(e["entry_id"]) is not None  # manager-tier — editor cannot


@pytest.mark.asyncio
async def test_restore_manager_can_restore_config(_fanout_calls):
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "config/prompt.md", b"data", "conflict")
    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]),
        _manager_with_agent(),
    )
    # Pre-1.4 persona entries restore under the current filename.
    assert [r["rel_path"] for r in res["restored"]] == ["config/agent.md"]


# ---------------------------------------------------------------------------
# Knowledge-library mirrors — restore is a platform write and must obey the
# same gate. Restore used to reach the filesystem directly, so a manager could
# put a file back INSIDE a read-only mirror: content the projector owns, which
# its next reconcile would capture as a conflict and heal away. Worse, the
# restore also skipped tombstone retirement (an idle satellite would re-apply
# the delete and undo it) and the mirror→source projection (an RW restore
# never reached the library source).
# ---------------------------------------------------------------------------


def _attach_library(source: str, consumer: str, *, writable: bool):
    from storage.agents import agent_store
    from storage.knowledge import db_knowledge_libraries
    agent_store.create_agent(source, "Lib Source")
    agent_store._invalidate_cache()
    db_knowledge_libraries.promote(source, created_by="u-admin", name="Lib")
    db_knowledge_libraries.attach(
        source, consumer, writable=writable, created_by="u-admin")


@pytest.mark.asyncio
async def test_restore_into_read_only_mirror_is_denied(_fanout_calls):
    _make_agent()
    _attach_library("lib-src", AGENT, writable=False)
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    rel = "knowledge/shared/lib-src/doc.md"
    e = rb.capture(AGENT, rel, b"stray", "conflict")

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    assert res["restored"] == []
    assert res["denied"] == [e["entry_id"]]
    # Nothing written into the projector-owned mirror…
    assert not (config.get_agent_dir(AGENT) / rel).exists()
    # …and the entry survives, so the bytes are not lost on a denial.
    assert rb.get(e["entry_id"]) is not None


@pytest.mark.asyncio
async def test_restore_into_writable_mirror_is_allowed(_fanout_calls):
    _make_agent()
    _attach_library("lib-rw", AGENT, writable=True)
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    rel = "knowledge/shared/lib-rw/doc.md"
    e = rb.capture(AGENT, rel, b"data", "conflict")

    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    assert [r["rel_path"] for r in res["restored"]] == [rel]
    assert (config.get_agent_dir(AGENT) / rel).read_bytes() == b"data"


@pytest.mark.asyncio
async def test_denied_mirror_entry_does_not_sink_the_batch(_fanout_calls):
    """One ineligible file must not abort the rest of the selection."""
    _make_agent()
    _attach_library("lib-ro", AGENT, writable=False)
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    bad = rb.capture(AGENT, "knowledge/shared/lib-ro/x.md", b"no", "conflict")
    good = rb.capture(AGENT, "workspace/ok.txt", b"yes", "deleted")

    res = await restore_recover_bin(
        AGENT,
        RecoverRestoreRequest(entry_ids=[bad["entry_id"], good["entry_id"]]),
        _admin(),
    )
    assert res["denied"] == [bad["entry_id"]]
    assert [r["rel_path"] for r in res["restored"]] == ["workspace/ok.txt"]


@pytest.mark.asyncio
async def test_restore_publishes_like_every_other_write(_fanout_calls, monkeypatch):
    """A restore must retire the delete tombstone (else an idle satellite
    re-applies the delete and undoes it) and record the author — the
    bookkeeping the bare fan-out call skipped."""
    _make_agent()
    seen: list = []

    async def _rec(agent_slug, rel_path, writer):
        seen.append((agent_slug, rel_path, writer))

    monkeypatch.setattr("services.infra.file_bookkeeping.record_platform_write", _rec)
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "workspace/back.txt", b"data", "deleted")
    await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    assert [(a, r) for a, r, _ in seen] == [(AGENT, "workspace/back.txt")]


@pytest.mark.asyncio
async def test_bare_shared_namespace_restore_is_denied(_fanout_calls):
    """`knowledge/shared/<file>` is the reserved mirror namespace itself."""
    _make_agent()
    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    e = rb.capture(AGENT, "knowledge/shared/loose.md", b"x", "conflict")
    res = await restore_recover_bin(
        AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin(),
    )
    assert res["restored"] == []
    assert res["denied"] == [e["entry_id"]]


@pytest.mark.parametrize("free_mb", [0, 10 ** 9], ids=["no floor", "below the floor"])
def test_a_copy_never_takes_the_disk_the_install_keeps_free(monkeypatch, free_mb):
    """The bin reads that it did not take the copy, and writes nothing."""
    monkeypatch.setattr(config, "MIN_FREE_DISK_MB", free_mb)
    monkeypatch.setattr(config, "MIN_FREE_DISK_PCT", 0)
    entry = rb.capture("agent-x", "workspace/a.md", b"some bytes", "deleted")
    assert (entry is None) is bool(free_mb)
    assert len(list((config.RECOVER_BIN_DIR / "agent-x").iterdir())) == (0 if free_mb else 1)


@pytest.mark.parametrize(("setting", "cap"), [("", config.QUOTA_SHARED_FOLDER_MB_DEFAULT), ("3", 3), ("0", 0)])
def test_an_agents_bin_holds_as_much_as_its_shared_folder_may(setting, cap):
    from storage import database
    database.set_platform_setting("quota_shared_folder_mb", setting)
    assert rb.agent_cap() == cap * 1024 * 1024


def _aged(agent, hours=2):
    """The agent's entries were kept that long ago: past the floor's guard."""
    from datetime import datetime, timedelta

    from storage.pg import get_conn
    with get_conn() as conn:
        for r in conn.execute("SELECT entry_id, binned_at FROM recover_bin WHERE agent_slug=%s", (agent,)).fetchall():
            older = (datetime.fromisoformat(r["binned_at"]) - timedelta(hours=hours)).isoformat()
            conn.execute("UPDATE recover_bin SET binned_at=%s WHERE entry_id=%s", (older, r["entry_id"]))


def _entry_id(agent, rel):
    from storage.pg import get_conn
    with get_conn() as conn:
        return conn.execute("SELECT entry_id FROM recover_bin WHERE agent_slug=%s AND rel_path=%s",
                            (agent, rel)).fetchone()["entry_id"]


def _entries(agent):
    from storage.pg import get_conn
    with get_conn() as conn:
        return [r["rel_path"] for r in conn.execute(
            "SELECT rel_path FROM recover_bin WHERE agent_slug=%s ORDER BY binned_at", (agent,))]


@pytest.mark.parametrize(("old", "how", "kept"), [
    (b"o" * 40, "evict", ["workspace/new.md"]),
    (b"o" * 4, "evict", ["workspace/old.md"]),
    (b"o" * 40, "no room", ["workspace/old.md"]),
    (b"o" * 40, "past the cap", ["workspace/old.md", "workspace/new.md"]),
])
def test_at_the_disks_floor_the_bin_does_not_grow(monkeypatch, old, how, kept):
    """This agent's oldest entries give way for a copy that may make room, and the
    copy is taken only when as much went. Nothing goes before the floor is asked."""
    from storage.files import disk_floor
    assert rb.capture("agent-x", "workspace/old.md", old, "deleted") is not None
    _aged("agent-x")
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: False)
    entry = rb.capture("agent-x", "workspace/new.md", b"n" * 20, "deleted",
                       evict=how != "no room", over_cap=how == "past the cap")
    assert (entry is not None) is ("workspace/new.md" in kept) and _entries("agent-x") == kept
    if how == "past the cap":
        rb.make_room("agent-x", entry["entry_id"])        # its file has gone
        assert _entries("agent-x") == ["workspace/new.md"]


def _bytes_held() -> int:
    return sum(p.stat().st_size for p in Path(config.RECOVER_BIN_DIR).rglob("*") if p.is_file())


@pytest.mark.parametrize("behind", [False, True], ids=["alone", "an older copy behind it"])
def test_at_the_disks_floor_a_row_whose_bytes_are_gone_frees_nothing(monkeypatch, behind):
    """Only what leaves the disk makes room there: a row that outlived its bytes
    (a restore from a backup) makes none. Alone, the copy is not taken. With a
    copy behind it, that one goes, and the bin holds no more than before."""
    from storage.files import disk_floor
    entry = rb.capture("agent-x", "workspace/gone.md", b"g" * 40, "deleted")
    rb._entry_path("agent-x", entry["entry_id"]).unlink()
    if behind:
        assert rb.capture("agent-x", "workspace/old.md", b"o" * 40, "deleted") is not None
    _aged("agent-x")
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: False)
    taken = rb.capture("agent-x", "workspace/new.md", b"n" * 20, "deleted")
    assert (taken is not None) is behind
    assert _bytes_held() == (20 if behind else 0)


@pytest.mark.parametrize("floor", [True, False], ids=["at the floor", "with room"])
def test_a_copy_taken_past_the_cap_makes_room_once_for_its_size(monkeypatch, floor):
    """At its cap and at the disk's floor, what the cap took counts for the floor:
    one older copy goes for one. With room on the disk, the cap alone is asked."""
    from storage.files import disk_floor
    for n in range(3):
        assert rb.capture("agent-x", f"workspace/old{n}.md", b"o" * 100 + bytes([n]), "deleted") is not None
    monkeypatch.setattr(rb, "agent_cap", lambda: 303 if floor else 10_000)
    _aged("agent-x")
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: not floor)
    entry = rb.capture("agent-x", "workspace/new.md", b"n" * 101, "deleted", evict=True, over_cap=True)
    rb.make_room("agent-x", entry["entry_id"])        # its file has gone
    assert _entries("agent-x") == (["workspace/old1.md", "workspace/old2.md", "workspace/new.md"] if floor
                                   else ["workspace/old0.md", "workspace/old1.md", "workspace/old2.md",
                                         "workspace/new.md"])


def test_a_copy_past_the_cap_that_a_restart_left_is_put_under_it_once(monkeypatch):
    """A copy is taken past the cap for a change, and the platform restarts
    before the change makes room. At a start no change holds a copy: each
    agent's bin is put under its cap, oldest first, the other agent's untouched."""
    for n in range(3):
        assert rb.capture("agent-x", f"workspace/old{n}.md", b"o" * 100 + bytes([n]), "deleted") is not None
    assert rb.capture("agent-y", "workspace/y.md", b"y" * 50, "deleted") is not None
    monkeypatch.setattr(rb, "agent_cap", lambda: 303)
    entry = rb.capture("agent-x", "workspace/new.md", b"n" * 101, "deleted", evict=True, over_cap=True)
    assert entry is not None and len(_entries("agent-x")) == 4
    rb._promised.clear()                                # the restart
    assert rb.enforce_caps() == 101
    assert _entries("agent-x") == ["workspace/old1.md", "workspace/old2.md", "workspace/new.md"]
    assert _entries("agent-y") == ["workspace/y.md"]


@pytest.mark.parametrize("held_size", [101, 250], ids=["one older copy at stake", "every older copy at stake"])
def test_a_copy_held_for_a_change_is_never_pushed_out_by_the_cap_pass(monkeypatch, held_size):
    """A change holds a copy taken past the cap when the pass runs. Nothing gives
    way to it, the held copy included: the change then does not happen, its copy
    is taken back, and the bin is as it was."""
    for n in range(3):
        assert rb.capture("agent-x", f"workspace/old{n}.md", b"o" * 100 + bytes([n]), "deleted") is not None
    monkeypatch.setattr(rb, "agent_cap", lambda: 303)
    held = rb.capture("agent-x", "workspace/new.md", b"n" * held_size, "conflict", evict=True, over_cap=True)
    assert held is not None and held["entry_id"] in rb._promised
    assert rb.enforce_caps() == 0
    assert rb._entry_path("agent-x", held["entry_id"]).exists()
    rb.delete(held["entry_id"])                         # the change did not happen
    assert _entries("agent-x") == [f"workspace/old{n}.md" for n in range(3)]


def _floor(monkeypatch):
    from storage.files import disk_floor
    monkeypatch.setattr(disk_floor, "leaves_floor", lambda path, incoming: False)


@pytest.mark.parametrize("kept_ago", [0, 2], ids=["within the hour", "two hours ago"])
def test_at_the_disks_floor_a_copy_of_the_last_hour_neither_counts_nor_gives_way(monkeypatch, kept_ago):
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 40, "deleted") is not None
    _aged("agent-x", kept_ago)
    _floor(monkeypatch)
    taken = rb.capture("agent-x", "workspace/new.md", b"n" * 20, "deleted")
    assert (taken is not None) is bool(kept_ago)
    assert _entries("agent-x") == (["workspace/new.md"] if kept_ago else ["workspace/old.md"])


def test_at_the_disks_floor_a_persons_run_of_deletes_keeps_the_first_copies(monkeypatch):
    """The first takes the place of an older copy, the next ones are refused: no
    copy of the run pushes out another."""
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    taken = [rb.capture("agent-x", f"workspace/d{n}.md", b"d" * 25 + bytes([n]), "deleted") is not None
             for n in range(3)]
    assert taken == [True, False, False] and _entries("agent-x") == ["workspace/d0.md"]


def test_at_the_disks_floor_a_bin_folder_that_cannot_be_written_keeps_its_rows(monkeypatch):
    """The give-way ends at the first copy that does not leave the disk."""
    import os
    for n in range(5):
        assert rb.capture("agent-x", f"workspace/old{n}.md", b"o" * 50 + bytes([n]), "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    folder = Path(config.RECOVER_BIN_DIR) / "agent-x"
    os.chmod(folder, 0o555)
    try:
        assert rb.capture("agent-x", "workspace/new.md", b"what a person deletes now", "deleted") is None
        assert rb.delete(_entry_id("agent-x", "workspace/old4.md")) == 0      # a failed unlink frees nothing
    finally:
        os.chmod(folder, 0o755)
    assert len(_entries("agent-x")) == 4 and len([p for p in folder.iterdir() if p.is_file()]) == 5


def test_at_the_disks_floor_held_copies_never_count_the_same_older_bytes(monkeypatch):
    """A copy held for a change is taken on older bytes no other held copy counts,
    and makes room from them alone once its file has gone: a later held copy that
    finds none is refused, and no copy of the last hour goes."""
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    first = rb.capture("agent-x", "workspace/a.md", b"a" * 40, "conflict", over_cap=True)
    assert first is not None
    assert rb.capture("agent-x", "workspace/b.md", b"b" * 40, "conflict", over_cap=True) is None
    rb.make_room("agent-x", first["entry_id"])        # its file has gone
    assert _entries("agent-x") == ["workspace/a.md"]


def test_at_the_disks_floor_a_held_copy_with_nothing_older_left_stays(monkeypatch):
    """Its older bytes went meanwhile: it gives nothing of the last hour way, and
    the copy that makes room is never the one that goes, whatever its age."""
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    young = rb.capture("agent-x", "workspace/young.md", b"y" * 30, "deleted")
    _aged("agent-x")
    _floor(monkeypatch)
    held = rb.capture("agent-x", "workspace/a.md", b"a" * 40, "conflict", over_cap=True)
    assert held is not None and young is not None
    rb.delete(_entry_id("agent-x", "workspace/old.md"))      # the oldest went (the day's sweep)
    _aged("agent-x")                                           # and the change lasted past the hour
    rb.make_room("agent-x", held["entry_id"])
    assert "workspace/a.md" in _entries("agent-x")


def test_at_the_disks_floor_a_copy_as_large_as_what_the_bin_holds_is_taken(monkeypatch):
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 25, "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    assert rb.capture("agent-x", "workspace/new.md", b"n" * 25, "deleted") is not None


def test_at_the_disks_floor_a_capture_reads_the_bin_only_as_far_as_it_needs(monkeypatch):
    import os
    for n in range(120):
        assert rb.capture("agent-x", f"workspace/small{n}.md", b"s" * 40 + bytes([n]), "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    asked, real = [], os.lstat

    def counting(path, *a, **kw):
        if str(path).startswith(str(config.RECOVER_BIN_DIR)):
            asked.append(path)
        return real(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", counting)
    assert rb.capture("agent-x", "workspace/new.md", b"what a person deletes now", "deleted") is not None
    monkeypatch.setattr(os, "lstat", real)
    assert len(asked) < 10


@pytest.mark.parametrize("end", ["taken back", "made room"])
def test_a_held_copys_claim_on_older_bytes_ends_with_it(monkeypatch, end):
    """Taken back, it owes nothing and the next copy counts those bytes. Made room,
    it has used them."""
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    held = rb.capture("agent-x", "workspace/a.md", b"a" * 40, "conflict", over_cap=True)
    assert held is not None and rb._promised
    if end == "taken back":
        rb.delete(held["entry_id"])
        assert rb.capture("agent-x", "workspace/b.md", b"b" * 40, "conflict", over_cap=True) is not None
    else:
        rb.make_room("agent-x", held["entry_id"])
        assert not rb._promised



def _kept_ago(agent, rel, hours):
    from datetime import UTC, datetime, timedelta

    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE recover_bin SET binned_at=%s WHERE agent_slug=%s AND rel_path=%s",
                     ((datetime.now(UTC) - timedelta(hours=hours)).isoformat(), agent, rel))


def test_at_the_disks_floor_a_copy_that_is_not_held_counts_the_bytes_owed_to_held_ones(monkeypatch):
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    assert rb.capture("agent-x", "workspace/held.md", b"h" * 40, "conflict", over_cap=True) is not None
    assert rb.capture("agent-x", "workspace/new.md", b"n" * 30, "deleted") is None


def test_at_the_disks_floor_a_held_copy_whose_write_failed_owes_nothing(monkeypatch):
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    _aged("agent-x")
    _floor(monkeypatch)
    real, calls = rb._write_entry, []

    def fails_once(*a, **kw):
        calls.append(a)
        return None if len(calls) == 1 else real(*a, **kw)

    monkeypatch.setattr(rb, "_write_entry", fails_once)
    assert rb.capture("agent-x", "workspace/held.md", b"h" * 40, "conflict", over_cap=True) is None
    assert not rb._promised
    assert rb.capture("agent-x", "workspace/new.md", b"n" * 50, "deleted") is not None


def test_at_the_disks_floor_a_copy_is_refused_when_an_older_one_does_not_leave(monkeypatch):
    """The older bytes were counted, but one copy of them cannot be removed: what
    left is less than what comes."""
    for rel, hours in (("workspace/old0.md", 3), ("workspace/old1.md", 2)):
        assert rb.capture("agent-x", rel, b"o" * 20 + rel.encode()[-4:-3], "deleted") is not None
        _kept_ago("agent-x", rel, hours)
    stuck, real = _entry_id("agent-x", "workspace/old1.md"), Path.unlink

    def unlink(self, *a, **kw):
        if self.name == stuck:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    _floor(monkeypatch)
    assert rb.capture("agent-x", "workspace/new.md", b"n" * 30, "deleted") is None
    assert _entries("agent-x") == ["workspace/old1.md"]


def test_at_the_disks_floor_the_oldest_copy_goes_first(monkeypatch):
    for rel, hours in (("workspace/older.md", 3), ("workspace/old.md", 2)):
        assert rb.capture("agent-x", rel, b"o" * 40 + rel.encode(), "deleted") is not None
        _kept_ago("agent-x", rel, hours)
    _floor(monkeypatch)
    assert rb.capture("agent-x", "workspace/new.md", b"n" * 30, "deleted") is not None
    assert _entries("agent-x") == ["workspace/old.md", "workspace/new.md"]


def test_at_the_disks_floor_a_copy_of_half_an_hour_ago_is_of_the_last_hour(monkeypatch):
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    _kept_ago("agent-x", "workspace/old.md", 0.5)
    _floor(monkeypatch)
    assert rb.capture("agent-x", "workspace/new.md", b"n" * 30, "deleted") is None


def test_the_claims_are_summed_while_another_thread_ends_one(monkeypatch):
    """A claim may end outside the floor's lock (a delete, a failed write)."""
    class EndsOneMidway(dict):
        def values(self):
            for n, value in enumerate(super().values()):
                if n == 0:
                    self.pop("b", None)
                yield value

    monkeypatch.setattr(rb, "_promised", EndsOneMidway(a=("agent-x", 40), b=("agent-x", 30), c=("agent-y", 9)))
    assert rb._promised_bytes("agent-x") == 70


def test_at_the_disks_floor_a_held_copy_makes_room_from_copies_kept_an_hour_before_it(monkeypatch):
    """Its older bytes went meanwhile (the day's sweep), and its change outlasted
    the hour: a copy kept half an hour before it stays all the same."""
    assert rb.capture("agent-x", "workspace/old.md", b"o" * 60, "deleted") is not None
    _kept_ago("agent-x", "workspace/old.md", 4)
    assert rb.capture("agent-x", "workspace/before.md", b"b" * 30, "deleted") is not None
    _kept_ago("agent-x", "workspace/before.md", 0.5)
    _floor(monkeypatch)
    held = rb.capture("agent-x", "workspace/a.md", b"a" * 40, "conflict", over_cap=True)
    assert held is not None
    rb.delete(_entry_id("agent-x", "workspace/old.md"))
    _aged("agent-x")
    rb.make_room("agent-x", held["entry_id"])
    assert _entries("agent-x") == ["workspace/before.md", "workspace/a.md"]


def test_the_bins_limit_is_the_syncs_unless_an_install_set_its_own(monkeypatch):
    import importlib

    import config_limits
    try:
        with monkeypatch.context() as env:
            env.delenv("RECOVER_BIN_MAX_MB", raising=False)
            assert importlib.reload(config_limits).RECOVER_BIN_MAX_BYTES == config.MAX_FILE_MB * 1024 * 1024
            env.setenv("RECOVER_BIN_MAX_MB", "3")
            assert importlib.reload(config_limits).RECOVER_BIN_MAX_BYTES == 3 * 1024 * 1024
    finally:
        importlib.reload(config_limits)


def _a_file(tmp_path, size: int) -> Path:
    path = tmp_path / "big.bin"
    with open(path, "wb") as fh:
        for n in range(size // 4096):
            fh.write(bytes([n % 251]) * 4096)
    return path


def test_a_file_far_larger_than_a_chunk_is_read_a_chunk_at_a_time(monkeypatch, tmp_path):
    """The door holds one chunk of the file at a time, however large it is."""
    import os
    monkeypatch.setattr(rb, "CHUNK", 4096)
    source = _a_file(tmp_path, 1024 * 1024)
    asked, real_pread, real_write = [], os.pread, os.write

    def pread(fd, n, offset):
        asked.append(n)
        return real_pread(fd, n, offset)

    def write(fd, data):
        asked.append(len(data))
        return real_write(fd, data)

    fd = os.open(source, os.O_RDONLY)
    try:
        with monkeypatch.context() as during:
            during.setattr(os, "pread", pread)
            during.setattr(os, "write", write)
            entry = rb.capture("agent-x", "workspace/big.bin", fd, "deleted", size=1024 * 1024)
    finally:
        os.close(fd)
    assert entry is not None and entry["size"] == 1024 * 1024 and len(asked) > 256 and max(asked) <= 4096
    assert rb._entry_path("agent-x", entry["entry_id"]).read_bytes() == source.read_bytes()


@pytest.mark.parametrize("taken", [True, False], ids=["kept", "past the limit"])
def test_a_staged_copy_is_taken_by_rename_and_never_outlives_its_capture(monkeypatch, taken):
    import os
    staged = rb.staging_path("agent-x")
    staged.write_bytes(b"s" * 50)
    inode = os.lstat(staged).st_ino
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 50 if taken else 49)
    entry = rb.capture("agent-x", "workspace/s.md", staged, "conflict", size=50)
    assert not staged.exists()
    assert (entry is not None) is taken
    if taken:
        assert os.lstat(rb._entry_path("agent-x", entry["entry_id"])).st_ino == inode
    assert sorted(p.name for p in staged.parent.iterdir()) == ([entry["entry_id"]] if taken else [])


@pytest.mark.parametrize("there", [False, True], ids=["new bytes", "bytes the bin holds"])
def test_at_the_disks_floor_a_copy_is_refused_before_a_byte_is_copied(monkeypatch, tmp_path, there):
    """The bytes are read for their hash alone: those the bin holds already are
    found, so the file may go."""
    import os
    source = _a_file(tmp_path, 8192)
    kept = rb.capture("agent-x", "workspace/big.bin", source.read_bytes(), "deleted") if there else None
    _floor(monkeypatch)
    monkeypatch.setattr(rb, "staging_path", lambda agent: pytest.fail("nothing is copied"))
    fd = os.open(source, os.O_RDONLY)
    try:
        found: dict = {}
        assert rb.capture("agent-x", "workspace/big.bin", fd, "deleted", size=8192, found=found) is None
    finally:
        os.close(fd)
    assert found.get("entry_id") == (kept["entry_id"] if there else None)
    folder = Path(config.RECOVER_BIN_DIR) / "agent-x"
    assert sorted(p.name for p in folder.iterdir()) == ([kept["entry_id"]] if there else [])


@pytest.mark.parametrize("source", ["a descriptor", "a staged copy"])
def test_a_copy_the_disk_fails_keeps_nothing_and_raises_nothing(monkeypatch, tmp_path, source):
    """A bin folder that cannot be made, or a staged copy that cannot be read,
    answers None as a disk failure always did: a person's own delete goes on."""
    import os
    data = _a_file(tmp_path, 8192)
    if source == "a staged copy":
        staged = rb.staging_path("agent-x")
        staged.write_bytes(data.read_bytes())
        staged.chmod(0)
        assert rb.capture("agent-x", "workspace/big.bin", staged, "deleted", size=8192) is None
        assert not staged.exists()
        return
    bad = tmp_path / "not-a-folder"
    bad.write_text("a file where the bin's folder should be")
    monkeypatch.setattr(config, "RECOVER_BIN_DIR", bad)
    fd = os.open(data, os.O_RDONLY)
    try:
        assert rb.capture("agent-x", "workspace/big.bin", fd, "deleted", size=8192) is None
    finally:
        os.close(fd)


def test_a_copy_on_the_bins_own_disk_is_counted_once_at_the_floor(monkeypatch, tmp_path):
    """Between one and two of its sizes above the floor, a copy fits: once copied
    in, its bytes are on the disk already and are not asked for again."""
    import os
    from collections import namedtuple

    from storage.files import disk_floor
    usage_of = namedtuple("usage_of", "total used free")
    monkeypatch.setattr(config, "MIN_FREE_DISK_MB", 1)
    monkeypatch.setattr(config, "MIN_FREE_DISK_PCT", 0)
    size = 3 * 1024 * 1024
    start = 1024 * 1024 + int(1.5 * size)                    # the floor and one and a half copies
    bin_dir = Path(config.RECOVER_BIN_DIR)

    def usage(path):
        used = sum(f.stat().st_size for f in bin_dir.rglob("*") if f.is_file())
        return usage_of(10 ** 12, used, start - used)

    monkeypatch.setattr(disk_floor.shutil, "disk_usage", usage)
    source = tmp_path / "src.bin"
    source.write_bytes(b"x" * size)
    fd = os.open(source, os.O_RDONLY)
    try:
        assert rb.capture("agent-x", "workspace/a.md", fd, "deleted", size=size) is not None
    finally:
        os.close(fd)


def test_a_copy_larger_than_the_agents_whole_bin_is_not_kept_and_removes_nothing(monkeypatch):
    for n in range(3):
        assert rb.capture("agent-x", f"workspace/old{n}.md", b"o" * 30 + bytes([n]), "deleted") is not None
    monkeypatch.setattr(rb, "agent_cap", lambda: 100)
    assert rb.capture("agent-x", "workspace/big.md", b"b" * 150, "deleted") is None
    assert len(_entries("agent-x")) == 3


def test_an_entrys_bytes_are_written_out_a_chunk_at_a_time_and_again(monkeypatch):
    """A restore reads the entry from its descriptor, a chunk at a time, and can
    read it again for another name. One cut short is not restored."""
    import os
    monkeypatch.setattr(rb, "CHUNK", 4096)
    data = bytes(range(256)) * 160
    entry = rb.capture("agent-x", "workspace/a.bin", data, "deleted")
    asked, real = [], os.pread

    def pread(fd, n, offset):
        asked.append(n)
        return real(fd, n, offset)

    source = rb.open_bytes(entry)
    try:
        with monkeypatch.context() as during:
            during.setattr(os, "pread", pread)
            assert b"".join(source) == data and b"".join(source) == data
    finally:
        source.close()
    assert max(asked) <= 4096 and len(asked) >= 2 * len(data) // 4096
    with open(rb._entry_path("agent-x", entry["entry_id"]), "ab") as fh:
        fh.write(b"more")
    assert rb.open_bytes(entry) is None


@pytest.mark.asyncio
async def test_an_entry_cut_short_while_it_is_written_out_is_not_restored(_fanout_calls, monkeypatch):
    """The entry's bytes are cut short on the disk after its first chunk is
    written out: nothing is restored at the name, and the entry stays in the bin."""
    import os

    from api.agents.agents import RecoverRestoreRequest, restore_recover_bin
    _make_agent()
    monkeypatch.setattr(rb, "CHUNK", 4096)
    e = rb.capture(AGENT, "workspace/new.bin", bytes(range(256)) * 64, "deleted")
    real = rb.EntryBytes.__iter__

    def cut_after_the_first_chunk(self):
        for n, chunk in enumerate(real(self)):
            yield chunk
            if n == 0:
                os.truncate(rb._entry_path(AGENT, e["entry_id"]), len(chunk))

    monkeypatch.setattr(rb.EntryBytes, "__iter__", cut_after_the_first_chunk)
    res = await restore_recover_bin(AGENT, RecoverRestoreRequest(entry_ids=[e["entry_id"]]), _admin())
    assert res["restored"] == [] and res["denied"] == [e["entry_id"]]
    assert not any((config.get_agent_dir(AGENT) / "workspace").glob("*")) and rb.get(e["entry_id"]) is not None


@pytest.mark.parametrize("writes", [1, 2], ids=["once", "twice"])
def test_a_file_written_in_place_while_it_is_copied_is_never_kept_as_a_blend(monkeypatch, tmp_path, writes):
    """Written in place during its copy, the file is copied once more: kept whole
    as it is then, or not kept at all when it is written again."""
    import os
    monkeypatch.setattr(rb, "CHUNK", 8)
    source = tmp_path / "a.md"
    source.write_bytes(b"A" * 32)
    real, done = rb._chunks, []

    def chunks(fd):
        for n, chunk in enumerate(real(fd)):
            yield chunk
            if n == 0 and len(done) < writes:
                done.append(1)
                with open(source, "r+b") as fh:
                    fh.write((b"B" if len(done) == 1 else b"C") * 32)
                at = os.fstat(fd).st_mtime_ns + len(done) * 1_000_000_000    # later than one clock tick
                os.utime(source, ns=(at, at))

    monkeypatch.setattr(rb, "_chunks", chunks)
    fd = os.open(source, os.O_RDONLY)
    try:
        entry = rb.capture("agent-x", "workspace/a.md", fd, "deleted", size=32)
    finally:
        os.close(fd)
    folder = Path(config.RECOVER_BIN_DIR) / "agent-x"
    if writes == 1:
        assert rb._entry_path("agent-x", entry["entry_id"]).read_bytes() == b"B" * 32
    else:
        assert entry is None and sorted(p.name for p in folder.iterdir()) == []


def test_a_file_that_shrinks_while_it_is_copied_is_kept_as_it_is_then(monkeypatch, tmp_path):
    """Written shorter in place after its first copy, the file is copied once more
    into an emptied copy: the entry is the shorter file, with no tail of the first."""
    import os
    monkeypatch.setattr(rb, "CHUNK", 8)
    source = tmp_path / "a.md"
    source.write_bytes(b"A" * 32)
    real, done = rb._chunks, []

    def chunks(fd):
        yield from real(fd)
        if not done:
            done.append(1)
            source.write_bytes(b"B" * 8)

    monkeypatch.setattr(rb, "_chunks", chunks)
    fd = os.open(source, os.O_RDONLY)
    try:
        entry = rb.capture("agent-x", "workspace/a.md", fd, "deleted", size=32)
    finally:
        os.close(fd)
    assert done and entry is not None and entry["size"] == 8
    assert rb._entry_path("agent-x", entry["entry_id"]).read_bytes() == b"B" * 8 == rb.read_bytes(entry)


def test_a_file_that_grows_past_the_limit_while_it_is_copied_is_not_kept(monkeypatch, tmp_path):
    """The size the caller gave is within the bin's limit, the file read is past
    it: nothing is kept, and no part of it."""
    import os
    monkeypatch.setattr(rb, "CHUNK", 16)
    monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 64)
    source = tmp_path / "grows.bin"
    source.write_bytes(b"g" * 100)
    fd = os.open(source, os.O_RDONLY)
    try:
        assert rb.capture("agent-x", "workspace/grows.bin", fd, "deleted", size=40) is None
    finally:
        os.close(fd)
    folder = Path(config.RECOVER_BIN_DIR) / "agent-x"
    assert not folder.exists() or sorted(p.name for p in folder.iterdir()) == []


@pytest.mark.parametrize("caller", ["a person's delete", "a folder's delete", "the retention sweep", "a library"])
def test_every_caller_outside_the_sync_hands_the_door_a_descriptor(monkeypatch, tmp_path, caller):
    """The bin's door reads a descriptor a chunk at a time: no caller reads the
    whole file into memory first."""
    import os
    import time

    from api.agents import file_io
    from services.infra import file_bookkeeping
    from services.knowledge import library_projector
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
    agent_dir = tmp_path / "agents" / "agent-x"
    (agent_dir / "workspace" / "folder").mkdir(parents=True)
    path = agent_dir / "workspace" / "folder" / "a.md"
    path.write_bytes(b"the bytes of a.md")
    old = time.time() - 86400
    os.utime(path, (old, old))
    handed: list[object] = []
    monkeypatch.setattr(rb, "capture", lambda agent, rel, content, reason, **kw: handed.append(content) or None)
    monkeypatch.setattr(file_bookkeeping, "tombstone_path_sync", lambda *a, **kw: None)
    if caller == "a person's delete":
        file_bookkeeping._delete_file_sync("agent-x", agent_dir, "workspace/folder/a.md")
    elif caller == "a folder's delete":
        file_io._delete_tree_sync("agent-x", "agent-x/workspace/folder", "workspace/folder")
    elif caller == "the retention sweep":
        file_bookkeeping.retire_aged_file_sync("agent-x", agent_dir, "workspace/folder/a.md", cutoff=time.time())
    else:
        library_projector._capture_and_log("agent-x", "workspace/folder/a.md", path, "deleted")
    assert len(handed) == 1 and isinstance(handed[0], int)


def test_bytes_the_bin_holds_already_are_hashed_and_never_copied_again(monkeypatch, tmp_path):
    """A divergence that lasts brings the same copy at every merge: it is found by
    its hash, read once, and copies nothing."""
    import os
    source = tmp_path / "a.md"
    source.write_bytes(b"the same bytes at every merge")
    kept = rb.capture("agent-x", "workspace/a.md", source.read_bytes(), "conflict")
    monkeypatch.setattr(rb, "staging_path", lambda agent: pytest.fail("copied again"))
    fd = os.open(source, os.O_RDONLY)
    try:
        found: dict = {}
        assert rb.capture("agent-x", "workspace/a.md", fd, "conflict", size=29, found=found) is None
    finally:
        os.close(fd)
    assert found["entry_id"] == kept["entry_id"]


# -- what a full bin may drop -------------------------------------------------------------------


def _row(rel: str, reason: str, based, *, size: int = 100, held: bool = False) -> str:
    entry = rb.capture("a", rel, bytes([len(rel) % 250]) * size, reason, based=based, held=held, evict=False)
    assert entry is not None
    return entry["entry_id"]


def _kept(found: dict | None = None) -> list[str]:
    from storage.pg import get_conn
    with get_conn() as conn:
        return [r["rel_path"] for r in conn.execute(
            "SELECT rel_path FROM recover_bin WHERE agent_slug='a' ORDER BY binned_at")]


@pytest.mark.parametrize("reason", ["deleted", "conflict"], ids=["a person's delete", "a clash"])
def test_a_full_bin_never_drops_the_newest_copy_of_a_clash(monkeypatch, reason):
    """Every caller that makes room: a copy of a clash that lost with a base row
    known stays its days. A copy that would need it is refused before a byte is
    copied."""
    monkeypatch.setattr(rb, "agent_cap", lambda: 250)
    _row("workspace/a.md", "conflict", True)
    _row("workspace/b.md", "conflict", True)
    found: dict = {}
    assert rb.capture("a", "workspace/new.md", b"n" * 100, reason, found=found) is None
    assert found.get("no_room") and _kept() == ["workspace/a.md", "workspace/b.md"]
    assert rb.room_refuses("a", "workspace/new.md", 100) == ("no room", None)


def test_a_full_bin_drops_deleted_copies_first_then_older_clash_copies(monkeypatch):
    monkeypatch.setattr(rb, "agent_cap", lambda: 400)
    _row("workspace/x.md", "conflict", True)          # an older copy of x
    _row("workspace/x.md", "conflict", True, size=101)  # x's newest: protected
    _row("workspace/gone.md", "deleted", None)         # a person's delete, the newest row
    assert rb.capture("a", "workspace/y.md", b"y" * 100, "conflict", based=True) is not None
    assert _kept() == ["workspace/x.md", "workspace/x.md", "workspace/y.md"]
    assert rb.capture("a", "workspace/z.md", b"z" * 100, "conflict", based=True) is not None
    assert _kept() == ["workspace/x.md", "workspace/y.md", "workspace/z.md"]
    assert rb.capture("a", "workspace/w.md", b"w" * 100, "conflict", based=True) is None


@pytest.mark.parametrize("based", [False, None], ids=["no base row", "a row from before the mark"])
def test_a_copy_kept_with_no_base_row_is_never_protected(monkeypatch, based):
    monkeypatch.setattr(rb, "agent_cap", lambda: 250)
    _row("workspace/a.md", "conflict", based)
    _row("workspace/b.md", "conflict", True)
    assert rb.capture("a", "workspace/new.md", b"n" * 100, "deleted") is not None
    assert _kept() == ["workspace/b.md", "workspace/new.md"]


def test_a_copy_held_for_a_change_is_never_pushed_out_nor_counts_as_newer(monkeypatch):
    """A copy still held may be taken back: it never gives way, and it never makes
    an older copy of its path an older one."""
    monkeypatch.setattr(rb, "agent_cap", lambda: 250)
    _row("workspace/x.md", "conflict", True)
    held = _row("workspace/x.md", "conflict", True, size=101, held=True)
    assert rb.capture("a", "workspace/new.md", b"n" * 100, "deleted") is None
    assert _kept() == ["workspace/x.md", "workspace/x.md"]
    rb.end_claim(held)
    assert rb.capture("a", "workspace/new.md", b"n" * 100, "deleted") is not None
    assert len(_kept()) == 2


def test_the_bins_door_refuses_what_cannot_get_room_counting_held_copies(monkeypatch):
    monkeypatch.setattr(rb, "agent_cap", lambda: 250)
    _row("workspace/a.md", "deleted", None, held=True)
    _row("workspace/b.md", "deleted", None, held=True)
    found: dict = {}
    assert rb.capture("a", "workspace/new.md", b"n" * 100, "deleted", found=found) is None and found["no_room"]


def test_a_full_bin_never_drops_a_change_a_delete_removed(monkeypatch):
    """A person's change on a computer that a delete removed, kept with its mark, is
    protected like a clash's newest copy: she was told it is in the bin."""
    monkeypatch.setattr(rb, "agent_cap", lambda: 250)
    _row("workspace/hers.md", "deleted", True)
    _row("workspace/b.md", "conflict", True)
    assert rb.capture("a", "workspace/new.md", b"n" * 100, "deleted") is None
    assert _kept() == ["workspace/hers.md", "workspace/b.md"]

