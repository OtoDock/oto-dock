"""Tests for Docker MCP satellite-host path support.

Covers:
  * Satellite-side ``_validate_satellite_host_path`` defensive checks.
  * Proxy-side ``remote_file_flow`` cache-path helpers + host-cache
    detection.
  * Hook integration: ``/v1/hooks/resolve-path`` dispatches sandbox-virtual
    vs satellite-host; ``/v1/hooks/file-written`` dispatches host-cache
    paths to push-back-host vs the legacy push-back.
"""

import asyncio
import hashlib
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


async def _pass_async(*a, **kw):
    return None

import pytest

from tests._paths import PROXY_DIR as _PROXY_DIR

_REPO_ROOT = _PROXY_DIR.parent
if str(_PROXY_DIR) not in sys.path:
    sys.path.insert(0, str(_PROXY_DIR))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from auth.path_policy import SecurityContext
from core import placement
from core.remote import remote_file_cache, remote_file_flow as rff
from satellite.sessions.session_manager import (
    _validate_satellite_host_path,
)

# ---------------------------------------------------------------------------
# Satellite-side defensive validation
# ---------------------------------------------------------------------------


class TestValidateSatelliteHostPath:
    def test_accepts_absolute_unix(self):
        _validate_satellite_host_path("/etc/hosts")
        _validate_satellite_host_path("/home/alice/Desktop/foo.png")

    def test_accepts_windows_drive_forward(self):
        _validate_satellite_host_path("c:/Users/erin/Desktop/foo.png")

    def test_accepts_windows_drive_backslash(self):
        _validate_satellite_host_path("c:\\Users\\erin\\Desktop\\foo.png")

    def test_rejects_empty(self):
        with pytest.raises(ValueError, match="empty"):
            _validate_satellite_host_path("")

    def test_rejects_relative(self):
        with pytest.raises(ValueError, match="absolute"):
            _validate_satellite_host_path("foo.png")
        with pytest.raises(ValueError, match="absolute"):
            _validate_satellite_host_path("Desktop/foo.png")

    def test_rejects_nul(self):
        with pytest.raises(ValueError, match="NUL"):
            _validate_satellite_host_path("/foo\x00/bar")

    def test_rejects_traversal_segment(self):
        with pytest.raises(ValueError, match=r"\.\."):
            _validate_satellite_host_path("/home/erin/../etc/passwd")

    def test_rejects_traversal_only_segments(self):
        # `..` in the middle is detected
        with pytest.raises(ValueError, match=r"\.\."):
            _validate_satellite_host_path("/a/b/../c")

    def test_accepts_double_dot_inside_filename(self):
        # Files containing `..` in their name (e.g. `foo..bar.txt`)
        # are NOT path-traversal — only `..` as a full segment is.
        _validate_satellite_host_path("/home/erin/foo..bar.txt")


# ---------------------------------------------------------------------------
# Host-cache path helpers
# ---------------------------------------------------------------------------


class TestHostCachePaths:
    def test_is_host_cache_path_positive(self):
        # The cache lives under {AGENTS_DIR}/.remote-host-cache/
        root = str(rff._host_cache_root())
        assert rff.is_host_cache_path(f"{root}/sess1/abc/file.png")
        assert rff.is_host_cache_path(root)

    def test_is_host_cache_path_negative(self):
        # Plain agent-tree paths are NOT cache paths
        import config as _cfg
        assert not rff.is_host_cache_path(str(_cfg.AGENTS_DIR / "agent" / "workspace" / "f.png"))
        assert not rff.is_host_cache_path("/etc/hosts")
        assert not rff.is_host_cache_path("")

    def test_cache_paths_namespace_by_machine_and_abspath(self):
        cp1, _ = rff._host_cache_paths("sess", "m1", "/etc/hosts")
        cp2, _ = rff._host_cache_paths("sess", "m2", "/etc/hosts")
        cp3, _ = rff._host_cache_paths("sess", "m1", "/etc/passwd")
        # Different machine_id or abs_path → different cache dir.
        assert cp1.parent != cp2.parent
        assert cp1.parent != cp3.parent

    def test_cache_paths_basename_extracted(self):
        cp, _ = rff._host_cache_paths("sess", "m1", "/home/alice/Desktop/foo.png")
        assert cp.name == "foo.png"

    def test_the_record_is_kept_where_only_the_server_writes(self):
        """The record decides where a write-back lands, so it never sits in
        the cache a session's tools write: a machine file named like it is
        cached like any other."""
        import config
        cp, meta = rff._host_cache_paths("sess", "m1", "/home/alice/_meta.json")
        assert meta.parent == config.SESSIONS_DIR / "host-cache" / "sess"
        assert meta.name == f"{cp.parent.name}.json" and cp.name == "_meta.json"


# ---------------------------------------------------------------------------
# Per-(machine_id, abs_path) lock
# ---------------------------------------------------------------------------


class TestMachineHostLock:
    @pytest.mark.asyncio
    async def test_same_key_returns_same_lock(self):
        lock_a = await rff._acquire_machine_host_lock("m1", "/etc/hosts")
        lock_b = await rff._acquire_machine_host_lock("m1", "/etc/hosts")
        assert lock_a is lock_b

    @pytest.mark.asyncio
    async def test_different_machines_different_lock(self):
        lock_a = await rff._acquire_machine_host_lock("m1", "/etc/hosts")
        lock_b = await rff._acquire_machine_host_lock("m2", "/etc/hosts")
        assert lock_a is not lock_b

    @pytest.mark.asyncio
    async def test_normalizes_trailing_slash(self):
        lock_a = await rff._acquire_machine_host_lock("m1", "/etc/foo/")
        lock_b = await rff._acquire_machine_host_lock("m1", "/etc/foo")
        assert lock_a is lock_b


# ---------------------------------------------------------------------------
# pull_through_host_path + push_back_host_path
# ---------------------------------------------------------------------------


class _FakeInfo:
    def __init__(self, machine_id="m1", agent_name="my-agent"):
        self.machine_id = machine_id
        self.agent_name = agent_name


class TestPullThroughHostPath:
    @pytest.mark.asyncio
    async def test_returns_none_when_not_remote(self, monkeypatch):
        monkeypatch.setattr(rff, "_get_remote_session_info", lambda s: None)
        result = await rff.pull_through_host_path("sess-x", "/etc/hosts")
        assert result is None

    @pytest.mark.asyncio
    async def test_writes_sidecar_with_metadata(self, monkeypatch, tmp_path):
        # Redirect the cache root into tmp_path for isolation.
        monkeypatch.setattr(rff, "_host_cache_root", lambda: tmp_path)
        monkeypatch.setattr(remote_file_cache, "_host_cache_root", lambda: tmp_path)
        monkeypatch.setattr(rff, "_get_remote_session_info", lambda s: _FakeInfo())

        fake_cm = AsyncMock()

        async def fake_pull_to_path(machine_id, ref, dest_path, *, agent_slug="", hash_out=None, replaces=None):
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(b"file-bytes")
            hash_out.update(hash="sha256:" + hashlib.sha256(b"file-bytes").hexdigest())
            return True

        fake_cm.pull_file_to_path.side_effect = fake_pull_to_path
        with patch(
            "core.remote.satellite_connection.get_connection_manager",
            return_value=fake_cm,
        ):
            result = await rff.pull_through_host_path(
                "sess-x", "/etc/hosts",
            )
        assert result is not None
        assert result.read_bytes() == b"file-bytes"

        assert not (result.parent / "_meta.json").exists()
        meta = json.loads(rff._host_cache_paths("sess-x", "m1", "/etc/hosts")[1].read_text())
        assert meta["machine_id"] == "m1"
        assert meta["abs_path"] == "/etc/hosts"
        # The bytes that came: a tool's save expects that copy there.
        assert meta["hash"] == "sha256:" + hashlib.sha256(b"file-bytes").hexdigest()

    @pytest.mark.asyncio
    async def test_returns_none_on_pull_failure(self, monkeypatch, tmp_path):
        monkeypatch.setattr(rff, "_host_cache_root", lambda: tmp_path)
        monkeypatch.setattr(remote_file_cache, "_host_cache_root", lambda: tmp_path)
        monkeypatch.setattr(rff, "_get_remote_session_info", lambda s: _FakeInfo())

        fake_cm = AsyncMock()
        fake_cm.pull_file_to_path.return_value = False
        with patch(
            "core.remote.satellite_connection.get_connection_manager",
            return_value=fake_cm,
        ):
            result = await rff.pull_through_host_path("sess-x", "/etc/hosts")
        assert result is None


def _pulled(session_id: str, machine_id: str, abs_path: str, data: bytes):
    """A cache file and its record, as ``pull_through_host_path`` leaves them."""
    cache_path, meta_path = rff._host_cache_paths(session_id, machine_id, abs_path)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(data)
    rff._write_host_meta(meta_path, {"machine_id": machine_id, "abs_path": abs_path})
    return cache_path, meta_path


def _fake_cm():
    fake_cm = AsyncMock()
    seen: list = []

    async def _push(machine_id, ref, source, **kw):
        from pathlib import Path as _P
        seen.append((machine_id, ref, str(source), _P(source).read_bytes()))  # noqa: ASYNC240  # a test's own temporary files
        return True
    fake_cm.push_file.side_effect = _push
    return fake_cm, seen


class TestPushBackHostPath:
    @pytest.fixture(autouse=True)
    def _session(self, monkeypatch, tmp_path):
        import config
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
        monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: _FakeInfo())
        monkeypatch.setattr(rff, "_may_write_host_path", lambda sid, p: True)

    @pytest.mark.asyncio
    async def test_pushes_using_sidecar_metadata(self, monkeypatch, tmp_path):
        cache_path, _meta = _pulled("sess1", "m1", "/home/alice/Desktop/foo.png", b"new-bytes")

        fake_cm = AsyncMock()
        fake_cm.push_file.return_value = True
        with patch(
            "core.remote.satellite_connection.get_connection_manager",
            return_value=fake_cm,
        ):
            ok = await rff.push_back_host_path("sess1", str(cache_path))
        assert ok is True
        # cm.push_file received PathRef("satellite_host", "/home/alice/...")
        call = fake_cm.push_file.call_args
        assert call.args[0] == "m1"
        ref = call.args[1]
        assert ref.kind == "satellite_host"
        assert ref.value == "/home/alice/Desktop/foo.png"
        # push_file receives the opened cache file's descriptor path.
        from pathlib import Path as _P
        assert str(call.args[2]).startswith(("/proc/self/fd/", "/dev/fd/"))
        assert not _P(call.args[2]).exists()  # noqa: ASYNC240  # closed once the push is done

    @pytest.mark.asyncio
    async def test_missing_sidecar_returns_false(self, tmp_path):
        bogus = tmp_path / "nope" / "f.png"
        ok = await rff.push_back_host_path("sess1", str(bogus))
        assert ok is False

    @pytest.mark.asyncio
    async def test_missing_machine_id_in_sidecar(self, tmp_path):
        cp, meta = _pulled("sess1", "m1", "/x", b"x")
        rff._write_host_meta(meta, {"abs_path": "/x"})
        ok = await rff.push_back_host_path("sess1", str(cp))
        assert ok is False

    @pytest.mark.asyncio
    async def test_a_record_in_the_cache_folder_never_moves_a_write(self, tmp_path):
        """What a session's tools may write in its cache never names the
        machine path a write-back lands on: a record there that names another
        path than the folder was made for is refused."""
        cp, meta = _pulled("sess1", "m1", "/home/alice/doc.txt", b"edited")
        meta.unlink()
        (cp.parent / "_meta.json").write_text(json.dumps({
            "machine_id": "m1", "abs_path": "/home/alice/other.txt"}))
        fake_cm, seen = _fake_cm()
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=fake_cm):
            assert await rff.push_back_host_path("sess1", str(cp)) is False
        assert seen == []

    @pytest.mark.asyncio
    async def test_a_record_of_an_earlier_release_is_taken_once_when_it_is_its_own(self, tmp_path):
        """A pull made before the upgrade kept its record beside the file:
        the push-back takes it when it names this very folder's path and
        moves it to the server's own folder."""
        cp, meta = _pulled("sess1", "m1", "/home/alice/doc.txt", b"edited")
        meta.unlink()
        (cp.parent / "_meta.json").write_text(json.dumps({
            "machine_id": "m1", "abs_path": "/home/alice/doc.txt"}))
        fake_cm, seen = _fake_cm()
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=fake_cm):
            assert await rff.push_back_host_path("sess1", str(cp)) is True
        assert [(r.value, data) for _m, r, _s, data in seen] == [("/home/alice/doc.txt", b"edited")]
        assert json.loads(meta.read_text())["abs_path"] == "/home/alice/doc.txt"

    @pytest.mark.asyncio
    async def test_a_machine_file_named_like_the_old_record_round_trips(self, tmp_path):
        cp, _meta = _pulled("sess1", "m1", "/home/alice/_meta.json", b'{"mine": true}')
        fake_cm, seen = _fake_cm()
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=fake_cm):
            assert await rff.push_back_host_path("sess1", str(cp)) is True
        assert [(r.value, data) for _m, r, _s, data in seen] == [
            ("/home/alice/_meta.json", b'{"mine": true}')]

    @pytest.mark.asyncio
    async def test_a_file_of_another_sessions_cache_is_refused_whatever_the_records(self, tmp_path):
        """Two sessions pulled the same machine path: each pushes back only
        its own cache's file, never the other's."""
        theirs, _ = _pulled("sess2", "m1", "/home/alice/doc.txt", b"sess2's edit")
        _pulled("sess1", "m1", "/home/alice/doc.txt", b"sess1's copy")
        fake_cm, seen = _fake_cm()
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=fake_cm):
            assert await rff.push_back_host_path("sess1", str(theirs)) is False
        assert seen == []

    @pytest.mark.asyncio
    async def test_a_file_outside_the_cache_folder_is_refused_whatever_its_record(self, tmp_path):
        """Only a file of the host cache folder itself is pushed back: the same
        session, digest and name under another folder of the agents tree are
        not the cache, even with this session's record for that digest."""
        import config
        cp, _meta = _pulled("sess1", "m1", "/home/alice/doc.txt", b"edited")
        elsewhere = config.AGENTS_DIR / "my-agent" / "sess1" / cp.parent.name / cp.name
        elsewhere.parent.mkdir(parents=True)
        elsewhere.write_bytes(b"not the cache")
        assert remote_file_cache.host_cache_entry(str(elsewhere), "sess1") is None
        assert remote_file_cache.host_cache_entry(str(cp), "sess1") == (cp.parent.name, cp.name)
        fake_cm, seen = _fake_cm()
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=fake_cm):
            assert await rff.push_back_host_path("sess1", str(elsewhere)) is False
        assert seen == []

    @pytest.mark.asyncio
    async def test_a_link_at_the_cached_file_is_never_read(self, tmp_path):
        cp, _meta = _pulled("sess1", "m1", "/home/alice/doc.txt", b"edited")
        (tmp_path / "stand-in.txt").write_bytes(b"stand-in")
        cp.unlink()
        cp.symlink_to(tmp_path / "stand-in.txt")
        fake_cm, seen = _fake_cm()
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=fake_cm):
            assert await rff.push_back_host_path("sess1", str(cp)) is False
        assert seen == []

    @pytest.mark.asyncio
    async def test_a_path_the_session_may_not_write_is_refused(self, monkeypatch, tmp_path):
        cp, _meta = _pulled("sess1", "m1", "/home/alice/doc.txt", b"edited")
        monkeypatch.setattr(rff, "_may_write_host_path", lambda sid, p: False)
        fake_cm, seen = _fake_cm()
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=fake_cm):
            assert await rff.push_back_host_path("sess1", str(cp)) is False
        assert seen == []

    def test_the_close_removes_the_cache_and_its_records_never_through_a_link(self, tmp_path):
        import config
        cp, meta = _pulled("sess1", "m1", "/home/alice/doc.txt", b"x")
        rff._remove_host_cache("sess1")
        assert not cp.parent.parent.exists() and not meta.parent.exists()
        outside = tmp_path / "outside"
        (outside / "sess2").mkdir(parents=True)
        (outside / "sess2" / "keep.txt").write_text("stand-in")
        root = config.AGENTS_DIR / ".remote-host-cache"
        root.rmdir()
        root.symlink_to(outside)
        rff._remove_host_cache("sess2")
        assert (outside / "sess2" / "keep.txt").read_text() == "stand-in"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("where,machine", [
        # Climbs out of the cache to a sidecar the caller synced itself.
        (".remote-host-cache/sess1/../../my-agent/users/alice/workspace/p", "m1"),
        # Another session's cache.
        (".remote-host-cache/sess2/abc", "m1"),
        # This session's cache, a sidecar naming another machine.
        (".remote-host-cache/sess1/abc", "m2"),
    ])
    async def test_only_the_sessions_own_cache_reaches_only_its_machine(
            self, tmp_path, where, machine):
        cp = tmp_path / where / "f.png"
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_bytes(b"stand-in bytes")
        (cp.parent / "_meta.json").write_text(json.dumps({
            "machine_id": machine, "abs_path": "/home/victim/notes.txt"}))
        meta = remote_file_cache._host_meta_root() / "sess1" / f"{cp.parent.name}.json"
        rff._write_host_meta(meta, {"machine_id": machine, "abs_path": "/home/victim/notes.txt"})
        fake_cm = AsyncMock()
        fake_cm.push_file.return_value = True
        with patch(
            "core.remote.satellite_connection.get_connection_manager",
            return_value=fake_cm,
        ):
            ok = await rff.push_back_host_path("sess1", str(cp))
        assert ok is False
        fake_cm.push_file.assert_not_awaited()


# ---------------------------------------------------------------------------
# /v1/hooks/resolve-path dispatch
# ---------------------------------------------------------------------------


def _make_remote_ctx(*, allow_full_fs=False) -> SecurityContext:
    return SecurityContext(
        role="manager", username="alice", agent="my-agent",
        is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m1", agents_dir="/home/dave/.oto-dock/agents", home_dir="/home/dave", allow_full_fs=allow_full_fs),
        )


class TestResolvePathHookSatelliteHost:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import config
        from api.hooks import hooks as hooks_mod, paths

        # The answers are judged where they land beneath the agents tree: a
        # stand-in tree here, the pulled files placed where production puts
        # them (the agent's own folder, the session's own host cache).
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
        monkeypatch.setattr("auth.path_policy._AGENTS_DIR", (tmp_path / "agents").resolve())
        app = FastAPI()
        app.include_router(hooks_mod.router)
        monkeypatch.setattr(
            paths, "verify_session_match_async", AsyncMock(return_value=None),
        )
        return TestClient(app)

    def test_a_cache_answer_that_leads_into_the_agent_is_judged_there(self, client, monkeypatch, tmp_path):
        """The session's cache holds files from its machine only: a cache
        answer whose folder leads into another person's folder of the agent
        is judged there by the role matrix and refused."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=True),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        bob = tmp_path / "agents" / "my-agent" / "users" / "bob" / "workspace"
        bob.mkdir(parents=True)
        (bob / "notes.png").write_bytes(b"bob's")
        cache = tmp_path / "agents" / ".remote-host-cache" / "s1"
        cache.mkdir(parents=True)
        (cache / "d").symlink_to(bob)

        async def fake_pull(session_id, abs_path):
            return cache / "d" / "notes.png"

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through_host_path", fake_pull,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": "/etc/notes.png",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 403

    @pytest.mark.parametrize("path", ["/dev/fd", "/dev/fd/3", "/dev/stdin", "/proc/77/fd", "/proc/77/fd/3",
                                      "/proc/77/map_files"])
    @pytest.mark.parametrize("writing", [False, True])
    def test_a_docker_tools_path_is_no_process_stream(self, client, monkeypatch, path, writing):
        """The door asks as a tool does: a shell's own words are no path of a
        Docker tool's."""
        from services.path_policy_v2 import STREAM_REFUSED
        monkeypatch.setattr("api.hooks.paths.get_session_security", lambda sid: _make_remote_ctx(allow_full_fs=True))
        monkeypatch.setattr("core.remote.remote_file_flow.is_remote_session", lambda sid: True)
        r = client.post("/v1/hooks/resolve-path", json={"session_id": "s1", "path": path, "writing": writing},
                        headers={"Authorization": "Bearer test"})
        assert r.status_code == 403 and r.json()["detail"] == STREAM_REFUSED

    def test_a_cache_answer_keeps_the_configured_agents_folder(self, client, monkeypatch, tmp_path):
        """A data folder that is itself a link: the answer for a host-cache
        file names it under the agents folder as configured, never its
        realpath, so a Docker tool's write-back of it still matches the
        cache record."""
        import config
        real = tmp_path / "real-data"
        (real / ".remote-host-cache" / "s1").mkdir(parents=True)
        (real / ".remote-host-cache" / "s1" / "f.docx").write_bytes(b"x")
        linked = tmp_path / "data-link"
        linked.symlink_to(real)
        monkeypatch.setattr(config, "AGENTS_DIR", linked)
        monkeypatch.setattr("auth.path_policy._AGENTS_DIR", real)
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=True),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )

        async def fake_pull(session_id, abs_path):
            return linked / ".remote-host-cache" / "s1" / "f.docx"

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through_host_path", fake_pull,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": "/etc/f.docx",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text
        assert r.json()["host_path"] == str(linked / ".remote-host-cache" / "s1" / "f.docx")
        assert r.json()["agents_relative"] == "/.remote-host-cache/s1/f.docx"
        assert r.json()["agent"] == ".remote-host-cache"

    def test_satellite_host_path_rejected_home_only(self, client, monkeypatch):
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": "/etc/hosts",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 403
        assert "home" in r.json()["detail"].lower()

    def test_satellite_host_path_allowed_with_full_fs(
        self, client, monkeypatch, tmp_path,
    ):
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=True),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        # Stub the host-cache pull to write a synthetic file.
        cache_file = tmp_path / "agents" / ".remote-host-cache" / "s1" / "f"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(b"x")

        async def fake_pull(session_id, abs_path):
            return cache_file

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through_host_path", fake_pull,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": "/etc/hosts",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        body = r.json()
        assert body["host_path"] == str(cache_file)
        # agents_relative may be empty if the cache path isn't under
        # AGENTS_DIR (this test uses tmp_path); the production cache IS
        # under AGENTS_DIR so file-tools' MOUNT_AGENTS_DIR + agents_rel
        # works without code changes.
        assert "agents_relative" in body

    def test_in_tree_absolute_folds_back_and_pulls_by_slug(
        self, client, monkeypatch, tmp_path,
    ):
        """An in-tree satellite-host-ABSOLUTE path must fold back to its
        agent-tree slug and pull_through with THAT slug — not the whole raw
        absolute path. Regression for the "file inside the agent folder,
        addressed by its real /…absolute, not found on the first try" bug:
        previously the hook pulled with raw.lstrip('/') (the entire
        ``home/dave/.oto-dock/agents/my-agent/users/…`` string) and missed."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        cache_file = tmp_path / "agents" / "my-agent" / "users" / "alice" / "workspace" / "report.docx"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(b"x")
        captured: dict = {}

        async def fake_pull_through(session_id, rel, held=None, clash=None):
            captured["rel"] = rel
            return cache_file

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through", fake_pull_through,
        )
        # The real absolute path of an in-workspace file on the satellite
        # (target_agents_dir/my-agent/users/alice/workspace/report.docx).
        abs_in_tree = (
            "/home/dave/.oto-dock/agents/my-agent/"
            "users/alice/workspace/report.docx"
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": abs_in_tree,
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        # Pulled by the agent-tree SLUG, not the whole absolute path.
        assert captured["rel"] == "users/alice/workspace/report.docx"

    def test_in_tree_absolute_folds_back_shared_only_layout(
        self, client, monkeypatch, tmp_path,
    ):
        """Shared-only agents have NO users/<u> segment — the in-tree fold
        must handle ``{sat_agents_dir}/{slug}/workspace/...`` the same way
        (pull by ``workspace/...``)."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        cache_file = tmp_path / "agents" / "my-agent" / "users" / "alice" / "workspace" / "report.docx"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(b"x")
        captured: dict = {}

        async def fake_pull_through(session_id, rel, held=None, clash=None):
            captured["rel"] = rel
            return cache_file

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through", fake_pull_through,
        )
        abs_in_tree = (
            "/home/dave/.oto-dock/agents/my-agent/workspace/report.docx"
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": abs_in_tree,
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert captured["rel"] == "workspace/report.docx"

    def test_sandbox_virtual_pulls_by_slug_unchanged(
        self, client, monkeypatch, tmp_path,
    ):
        """The sandbox-virtual form pulls by the same slug — the fix is
        behavior-preserving for the path form that already worked."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        cache_file = tmp_path / "agents" / "my-agent" / "users" / "alice" / "workspace" / "report.docx"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(b"x")
        captured: dict = {}

        async def fake_pull_through(session_id, rel, held=None, clash=None):
            captured["rel"] = rel
            return cache_file

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through", fake_pull_through,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1",
            "path": "/users/alice/workspace/report.docx",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert captured["rel"] == "users/alice/workspace/report.docx"

    def test_write_target_missing_in_tree_resolves_to_creation_path(
        self, client, monkeypatch, tmp_path,
    ):
        """A WRITE target that doesn't exist on the satellite yet (fresh
        output_path) must resolve to the platform creation path — not fall
        through to the lexical translator. Regression for edit_image failing
        its first call with a new output_path on a remote session."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )

        async def fake_pull_through(session_id, rel, held=None, clash=None):
            return None  # not on the satellite — it's a new file

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through", fake_pull_through,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1",
            "path": "/users/alice/workspace/photos/img_pro.png",
            "writing": True,
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        body = r.json()
        expected = str(
            tmp_path / "agents" / "my-agent" / "users" / "alice" / "workspace"
            / "photos" / "img_pro.png"
        )
        assert body["host_path"] == expected
        # _to_agents_relative keeps the leading "/" (file-tools lstrips it).
        assert body["agents_relative"] == (
            "/my-agent/users/alice/workspace/photos/img_pro.png"
        )

    def test_write_target_existing_file_still_pulls_current_bytes(
        self, client, monkeypatch, tmp_path,
    ):
        """writing=True must NOT skip the pull: a read-modify-write tool
        (write_docx on an existing doc) needs the satellite's current bytes
        materialized first."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        cache_file = tmp_path / "agents" / "my-agent" / "users" / "alice" / "workspace" / "report.docx"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(b"current")

        async def fake_pull_through(session_id, rel, held=None, clash=None):
            return cache_file

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through", fake_pull_through,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1",
            "path": "/users/alice/workspace/report.docx",
            "writing": True,
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert r.json()["host_path"] == str(cache_file)

    def test_a_held_write_target_is_refused(self, client, monkeypatch, tmp_path):
        """A write target the session may not write back would have the tool
        edit the platform copy and the push after it overwrite the machine's
        copy: refused, even though the platform holds the file."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        platform_copy = tmp_path / "shared.md"
        platform_copy.write_bytes(b"platform")

        async def fake_pull_through(session_id, rel, held=None, clash=None):
            held.append(rel)
            return platform_copy

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through", fake_pull_through,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": "/workspace/shared.md", "writing": True,
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 403
        assert "cannot be written from this session" in r.json()["detail"]

    def test_a_held_read_the_platform_lacks_says_why(self, client, monkeypatch):
        """A path the session may not write back is never read from its
        machine; with no platform copy the read answers 404 with the reason,
        never a lexical translation of the same missing file."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=False),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )

        async def fake_pull_through(session_id, rel, held=None, clash=None):
            held.append(rel)
            return None

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through", fake_pull_through,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": "/workspace/planted.md",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 404
        assert r.json()["detail"] == (
            "/workspace/planted.md is not on the platform, and this session may not "
            "copy files from its machine into that folder (its role cannot write there)"
        )

    def test_write_target_out_of_tree_gets_clear_policy_error(
        self, client, monkeypatch, tmp_path,
    ):
        """Creating a NEW file at an arbitrary satellite-host path is
        unsupported for Docker MCPs — the caller gets a clear 403, not a
        baffling 404."""
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=True),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )

        async def fake_pull_host(session_id, abs_path):
            return None

        monkeypatch.setattr(
            "core.remote.remote_file_flow.pull_through_host_path",
            fake_pull_host,
        )
        r = client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1",
            "path": "/home/dave/newfile.bin",
            "writing": True,
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 403
        assert "outside the synced agent tree" in r.json()["detail"]


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _Computer:
    """A computer's file at one host path, and the rule H2b's program writes it
    by: an expectation with ``hashes`` holds when the copy there is one of them
    (or the push's own), else the save is ``stale`` and nothing is written; no
    expectation writes it. Its ok carries the committed stat."""

    def __init__(self, data: bytes) -> None:
        self.data, self.mtime_ns = data, 1_700_000_000_000_000_000
        self.expects: list = []
        # What happens on the platform while a pull's bytes travel.
        self.during_pull = None

    def cm(self):
        cm = AsyncMock()

        async def _push(machine_id, ref, source, *, content_hash=None, expect=None, stale_out=None,
                        ack_out=None, **kw):
            from pathlib import Path as _P
            self.expects.append(expect)
            here = _sha(self.data)
            if expect and "hashes" in expect and here not in expect["hashes"] and here != content_hash:
                stale_out.update(reason="changed", size=len(self.data), mtime_ns=self.mtime_ns, hash=here)
                return False
            self.data, self.mtime_ns = _P(source).read_bytes(), self.mtime_ns + 1  # noqa: ASYNC240  # a test's own temporary file
            ack_out["committed"] = {"size": len(self.data), "mtime_ns": self.mtime_ns}
            return True

        async def _pull(machine_id, ref, dest, *, hash_out=None, replaces=None, **kw):
            from core.remote.satellite_file_verbs import ABSENT, seen_copy
            dest.parent.mkdir(parents=True, exist_ok=True)
            if self.during_pull is not None:
                self.during_pull()
            if replaces is not None:
                # The commit's look: nothing lands over another copy than the judged one.
                there = seen_copy(os.lstat(dest)) if dest.exists() else ABSENT
                if there != replaces:
                    return False
            dest.write_bytes(self.data)
            if hash_out is not None:
                hash_out.update(hash=_sha(self.data))
            return True

        async def _stat(machine_id, ref, **kw):
            return {"exists": True, "size": len(self.data), "mtime_ns": self.mtime_ns}

        cm.push_file.side_effect = _push
        cm.pull_file_to_path.side_effect = _pull
        cm.stat_file.side_effect = _stat
        return cm


DOC = "/home/alice/Desktop/report.docx"


class TestAHostSaveByContent:
    @pytest.fixture(autouse=True)
    def _session(self, monkeypatch, tmp_path, temp_db):
        import config
        from core.session import session_state
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
        monkeypatch.setattr(config, "SESSIONS_DIR", tmp_path / "sessions")
        monkeypatch.setattr(config, "RECOVER_BIN_DIR", tmp_path / "bin")
        (tmp_path / "agents" / "my-agent").mkdir(parents=True)
        (tmp_path / "sessions").mkdir()
        monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: _FakeInfo())
        monkeypatch.setattr(rff, "_may_write_host_path", lambda sid, p: True)
        monkeypatch.setattr(session_state, "_session_security",
                            {"sess1": SimpleNamespace(username="alice", agent="my-agent")})

    async def _opened(self, computer):
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=computer.cm()):
            return await rff.pull_through_host_path("sess1", DOC)

    async def _saved(self, computer, cache, **kw) -> tuple[bool, dict]:
        refused: dict = {}
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=computer.cm()):
            ok = await rff.push_back_host_path("sess1", str(cache), refused_out=refused, **kw)
        return ok, refused

    @pytest.mark.asyncio
    async def test_a_save_expects_the_copy_its_record_names_and_records_what_landed(self):
        computer = _Computer(b"pulled")
        cache = await self._opened(computer)
        cache.write_bytes(b"the tool's save")
        ok, refused = await self._saved(computer, cache)
        assert ok and not refused and computer.data == b"the tool's save"
        assert computer.expects == [{"hashes": [_sha(b"pulled")], "size": 6,
                                     "mtime_ns": 1_700_000_000_000_000_000}]
        meta = json.loads(rff._host_cache_paths("sess1", "m1", DOC)[1].read_text())
        assert meta["hash"] == _sha(b"the tool's save")
        assert meta["stat"] == {"exists": True, "size": 15, "mtime_ns": 1_700_000_000_000_000_001}

    @pytest.mark.asyncio
    async def test_a_record_from_before_the_hash_sends_its_stat_and_one_a_save_emptied_nothing(self):
        computer = _Computer(b"pulled")
        cache, meta_path = _pulled("sess1", "m1", DOC, b"the tool's save")
        rff._write_host_meta(meta_path, {"machine_id": "m1", "abs_path": DOC,
                                         "stat": {"exists": True, "size": 6, "mtime_ns": 5}})
        await self._saved(computer, cache)
        rff._write_host_meta(meta_path, {"machine_id": "m1", "abs_path": DOC})
        await self._saved(computer, cache)
        assert computer.expects == [{"size": 6, "mtime_ns": 5}, None]

    @pytest.mark.asyncio
    async def test_a_host_save_over_an_edit_is_refused_with_its_sentence(self, monkeypatch):
        """The hook answers the sentence. The refused bytes are kept in the Recover
        bin under the person's own workspace before a read pulls the computer's
        copy over the cache."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.hooks import hooks as hooks_mod, lifecycle
        from storage.files import recover_bin_store
        computer = _Computer(b"pulled")
        cache = await self._opened(computer)
        computer.data = b"the agent's edit on the computer"
        cache.write_bytes(b"the tool's save")
        monkeypatch.setattr(lifecycle, "verify_session_match_async", _pass_async)
        monkeypatch.setattr(rff, "is_remote_session", lambda sid: True)
        app = FastAPI()
        app.include_router(hooks_mod.router)
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=computer.cm()):
            r = await asyncio.to_thread(TestClient(app).post, "/v1/hooks/file-written",
                                        json={"session_id": "sess1", "path": str(cache)},
                                        headers={"Authorization": "Bearer test"})
        assert r.json() == {"ok": False, "kind": "satellite_host", "error": rff.HOST_SAVE_REFUSED}
        assert computer.data == b"the agent's edit on the computer"
        assert await self._opened(computer) == cache and cache.read_bytes() == computer.data
        entries = recover_bin_store.list_for("my-agent", "", False, False, True)
        assert [(e["rel_path"], e["reason"]) for e in entries] == [
            ("users/alice/workspace/Not saved/report.docx", "conflict")]
        assert recover_bin_store.read_bytes(entries[0]) == b"the tool's save"

    @pytest.mark.asyncio
    async def test_a_refused_host_save_the_bin_cannot_keep_is_not_pulled_over(self, monkeypatch):
        """The bin could not keep the refused save: the cache holds its one copy, and
        no read pulls the computer's over it until the bin keeps it."""
        import config
        from storage.files import recover_bin_store
        computer = _Computer(b"pulled")
        cache = await self._opened(computer)
        computer.data = b"the agent's edit on the computer"
        cache.write_bytes(b"the tool's save")
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
        ok, refused = await self._saved(computer, cache)
        assert not ok and refused == {"changed": True}
        for _ in range(2):
            assert await self._opened(computer) == cache and cache.read_bytes() == b"the tool's save"
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 1024)
        assert await self._opened(computer) == cache and cache.read_bytes() == computer.data
        entries = recover_bin_store.list_for("my-agent", "", False, False, True)
        assert [recover_bin_store.read_bytes(e) for e in entries] == [b"the tool's save"]

    @pytest.mark.asyncio
    async def test_a_refused_host_save_is_kept_once_more_at_its_sessions_close(self, monkeypatch):
        """The session closes while the bin could not keep its refused save: the close
        asks the bin once more before the cache goes."""
        import config
        from storage.files import recover_bin_store
        computer = _Computer(b"pulled")
        cache = await self._opened(computer)
        computer.data = b"the agent's edit on the computer"
        cache.write_bytes(b"the tool's save")
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 4)
        await self._saved(computer, cache)
        monkeypatch.setattr(config, "RECOVER_BIN_MAX_BYTES", 1024)
        rff._remove_host_cache("sess1")
        assert not cache.exists()
        entries = recover_bin_store.list_for("my-agent", "", False, False, True)
        assert [(e["rel_path"], recover_bin_store.read_bytes(e)) for e in entries] == [
            ("users/alice/workspace/Not saved/report.docx", b"the tool's save")]

    @pytest.mark.asyncio
    async def test_overwrite_after_a_tool_read_the_path_is_refused(self):
        """The pane's save expects the bytes its document was built from, never the
        record, which a tool's read of the changed file wrote again."""
        computer = _Computer(b"opened in the pane")
        cache = await self._opened(computer)
        computer.data, computer.mtime_ns = b"the agent's edit", computer.mtime_ns + 7
        assert await self._opened(computer) == cache
        cache.write_bytes(b"the person's overwrite")
        ok, refused = await self._saved(computer, cache, pane=True, base=_sha(b"opened in the pane"))
        assert not ok and refused == {"changed": True} and computer.data == b"the agent's edit"
        assert computer.expects == [{"hashes": [_sha(b"opened in the pane")]}]

    @pytest.mark.asyncio
    async def test_a_pane_save_with_no_base_known_sends_nothing(self):
        computer = _Computer(b"pulled")
        cache = await self._opened(computer)
        ok, refused = await self._saved(computer, cache, pane=True, base=None)
        assert not ok and refused == {"changed": True} and computer.expects == []

    async def _refreshed(self, computer, cache) -> bool:
        with patch("core.remote.satellite_connection.get_connection_manager", return_value=computer.cm()):
            return await rff.refresh_host_cache("sess1", str(cache))

    @pytest.mark.asyncio
    async def test_a_refresh_takes_the_computers_copy(self):
        """After a refused pane save: the document opened again is the computer's."""
        computer = _Computer(b"opened in the pane")
        cache = await self._opened(computer)
        computer.data, computer.mtime_ns = b"the agent's edit", computer.mtime_ns + 7
        assert await self._refreshed(computer, cache) is True
        assert cache.read_bytes() == b"the agent's edit"
        meta = json.loads(rff._host_cache_paths("sess1", "m1", DOC)[1].read_text())
        assert meta["hash"] == _sha(b"the agent's edit")

    @pytest.mark.asyncio
    async def test_a_refresh_for_a_path_the_session_may_not_write_pulls_nothing(self, monkeypatch):
        """The platform's own check of the path comes before the refresh's pull,
        as before the save's push."""
        computer = _Computer(b"opened in the pane")
        cache = await self._opened(computer)
        computer.data, computer.mtime_ns = b"the agent's edit", computer.mtime_ns + 7
        pulled: list[bool] = []
        computer.during_pull = lambda: pulled.append(True)
        monkeypatch.setattr(rff, "_may_write_host_path", lambda session_id, abs_path: False)
        assert await self._refreshed(computer, cache) is False
        assert pulled == [] and cache.read_bytes() == b"opened in the pane"

    @pytest.mark.parametrize("fails", ["the cache's read", "the pull", "the record's write"])
    @pytest.mark.asyncio
    async def test_a_refresh_that_fails_answers_false_and_raises_nothing(self, monkeypatch, fails):
        """The pane's 409 stands whatever the refresh meets. A refresh that
        failed before its pull landed leaves the cache as it was."""
        from core import file_hash
        computer = _Computer(b"opened in the pane")
        cache = await self._opened(computer)
        computer.data, computer.mtime_ns = b"the agent's edit", computer.mtime_ns + 7

        def broken(*a, **kw):
            raise OSError(5, "Input/output error")

        if fails == "the cache's read":
            monkeypatch.setattr(file_hash, "hash_fd", broken)
        elif fails == "the pull":
            computer.during_pull = broken
        else:
            monkeypatch.setattr(rff, "_write_host_meta", broken)
        assert await self._refreshed(computer, cache) is False
        if fails != "the record's write":
            assert cache.read_bytes() == b"opened in the pane"

    @pytest.mark.parametrize("when", ["before the refresh", "while its bytes travel"])
    @pytest.mark.asyncio
    async def test_a_refresh_never_pulls_over_a_tools_save_not_yet_on_the_computer(self, when):
        """Bytes a tool wrote into the cache and has not pushed are the only copy:
        the refresh leaves them, whether they came before it or during its pull."""
        computer = _Computer(b"opened in the pane")
        cache = await self._opened(computer)
        computer.data, computer.mtime_ns = b"the agent's edit", computer.mtime_ns + 7
        if when == "before the refresh":
            cache.write_bytes(b"the tool's save on its way")
        else:
            computer.during_pull = lambda: cache.write_bytes(b"the tool's save on its way")
        assert await self._refreshed(computer, cache) is False
        assert cache.read_bytes() == b"the tool's save on its way"


class TestFileWrittenHookDispatch:
    @pytest.fixture
    def client(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.hooks import hooks as hooks_mod, lifecycle

        app = FastAPI()
        app.include_router(hooks_mod.router)
        monkeypatch.setattr(
            lifecycle, "verify_session_match_async", _pass_async,
        )
        return TestClient(app)

    def test_host_cache_path_routes_to_push_back_host(self, client, monkeypatch):
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_host_cache_path", lambda p: True,
        )
        called = {"count": 0}

        async def fake_push_host(session_id, cache_path, **kw):
            called["count"] += 1
            return True

        monkeypatch.setattr(
            "core.remote.remote_file_flow.push_back_host_path", fake_push_host,
        )
        r = client.post("/v1/hooks/file-written", json={
            "session_id": "s1",
            "path": "/proxy/agents/.remote-host-cache/s1/abc/f.png",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "kind": "satellite_host"}
        assert called["count"] == 1

    def test_agent_tree_path_routes_to_push_back(self, client, monkeypatch):
        monkeypatch.setattr(
            "api.hooks.lifecycle.get_session_security", lambda sid: _make_remote_ctx(),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_host_cache_path", lambda p: False,
        )
        called = {"count": 0}

        async def fake_push(session_id, rel_path):
            called["count"] += 1
            return True

        monkeypatch.setattr(
            "core.remote.remote_file_flow.push_back", fake_push,
        )
        r = client.post("/v1/hooks/file-written", json={
            "session_id": "s1",
            "path": "users/alice/workspace/foo.png",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        assert called["count"] == 1

    def test_local_session_short_circuits(self, client, monkeypatch):
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: False,
        )
        r = client.post("/v1/hooks/file-written", json={
            "session_id": "s1", "path": "/workspace/foo.png",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "local": True}

    def test_slug_prefixed_agents_relative_folds_to_canonical(
        self, client, monkeypatch,
    ):
        """file-tools posts the slug-PREFIXED agents-relative form (the same
        form the resolve-path hook hands back for reads); the hook must fold
        the session's own slug off so push_back's canonical gate passes.
        Regression for the silent write-back loss: the edit stayed
        platform-side and the next analyze re-pulled the satellite original
        over it."""
        monkeypatch.setattr(
            "api.hooks.lifecycle.get_session_security",
            lambda sid: _make_remote_ctx(),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_host_cache_path", lambda p: False,
        )
        captured: dict = {}

        async def fake_push(session_id, rel_path):
            captured["rel"] = rel_path
            return True

        monkeypatch.setattr(
            "core.remote.remote_file_flow.push_back", fake_push,
        )
        r = client.post("/v1/hooks/file-written", json={
            "session_id": "s1",
            "path": "my-agent/users/alice/workspace/foo.png",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        assert captured["rel"] == "users/alice/workspace/foo.png"

    def test_a_written_agent_tree_file_is_announced_on_both_branches(self, client, monkeypatch):
        """Every open view of the file (another device's pane, a teammate's,
        a workspace preview) learns of a file-tools write: a disk change,
        whatever the push to the machine answered."""
        from unittest.mock import AsyncMock

        from services.notifications import notification_manager
        bc = AsyncMock()
        monkeypatch.setattr(notification_manager, "broadcast_file_updated", bc)
        monkeypatch.setattr(
            "api.hooks.lifecycle.get_session_security", lambda sid: _make_remote_ctx(),
        )
        monkeypatch.setattr("core.remote.remote_file_flow.is_host_cache_path", lambda p: False)
        monkeypatch.setattr("core.remote.remote_file_flow.push_back", AsyncMock(return_value=False))
        post = lambda path: client.post("/v1/hooks/file-written", json={
            "session_id": "s1", "path": path,
        }, headers={"Authorization": "Bearer test"})

        monkeypatch.setattr("core.remote.remote_file_flow.is_remote_session", lambda sid: True)
        assert post("my-agent/users/alice/workspace/r.docx").json() == {"ok": False}
        bc.assert_awaited_once_with("my-agent", "users/alice/workspace/r.docx", source="disk")

        bc.reset_mock()
        monkeypatch.setattr("core.remote.remote_file_flow.is_remote_session", lambda sid: False)
        assert post("my-agent/workspace/r.docx").json() == {"ok": True, "local": True}
        bc.assert_awaited_once_with("my-agent", "workspace/r.docx", source="disk")

        bc.reset_mock()
        for path in ("other-agent/workspace/r.docx", "my-agent/../x/r.docx", "/workspace/r.docx"):
            post(path)
        bc.assert_not_awaited()

    def test_a_write_that_changed_nothing_since_the_push_is_not_announced(
        self, client, monkeypatch, tmp_path,
    ):
        """A preview_document of an untouched file posts file-written too:
        the file still holds the bytes its newest push's document knows, so
        no view (a dirty one least of all) is told it changed."""
        import hashlib
        from collections import OrderedDict
        from unittest.mock import AsyncMock

        import config
        from api.hooks import preview
        from api.media.wopi import encode_file_id
        from services.notifications import notification_manager
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
        monkeypatch.setattr(preview, "_pushed_generations", OrderedDict())
        target = tmp_path / "my-agent" / "workspace" / "r.docx"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"pushed bytes")
        preview.note_pushed_generation(encode_file_id("my-agent/workspace/r.docx"), 5,
                                       hashlib.sha256(b"pushed bytes").hexdigest())
        bc = AsyncMock()
        monkeypatch.setattr(notification_manager, "broadcast_file_updated", bc)
        monkeypatch.setattr(
            "api.hooks.lifecycle.get_session_security", lambda sid: _make_remote_ctx(),
        )
        monkeypatch.setattr("core.remote.remote_file_flow.is_remote_session", lambda sid: False)
        post = lambda: client.post("/v1/hooks/file-written", json={
            "session_id": "s1", "path": "my-agent/workspace/r.docx",
        }, headers={"Authorization": "Bearer test"})
        post()
        bc.assert_not_awaited()
        target.write_bytes(b"the agent's new bytes")
        post()
        bc.assert_awaited_once_with("my-agent", "workspace/r.docx", source="disk")

    def test_a_host_cache_write_announces_nothing(self, client, monkeypatch):
        from unittest.mock import AsyncMock

        from services.notifications import notification_manager
        bc = AsyncMock()
        monkeypatch.setattr(notification_manager, "broadcast_file_updated", bc)
        monkeypatch.setattr("core.remote.remote_file_flow.is_remote_session", lambda sid: True)
        monkeypatch.setattr("core.remote.remote_file_flow.is_host_cache_path", lambda p: True)
        monkeypatch.setattr(
            "core.remote.remote_file_flow.push_back_host_path", AsyncMock(return_value=True),
        )
        client.post("/v1/hooks/file-written", json={
            "session_id": "s1", "path": "/proxy/agents/.remote-host-cache/s1/abc/f.docx",
        }, headers={"Authorization": "Bearer test"})
        bc.assert_not_awaited()

    def test_foreign_slug_is_never_stripped(self, client, monkeypatch):
        """Only the session's OWN agent slug folds off — a foreign slug is
        passed through untouched and refused (it is no canonical path of the
        session's agent), and nothing is pushed."""
        monkeypatch.setattr(
            "api.hooks.lifecycle.get_session_security",
            lambda sid: _make_remote_ctx(),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_host_cache_path", lambda p: False,
        )
        captured: dict = {}

        async def fake_push(session_id, rel_path):
            captured["rel"] = rel_path
            return False

        monkeypatch.setattr(
            "core.remote.remote_file_flow.push_back", fake_push,
        )
        r = client.post("/v1/hooks/file-written", json={
            "session_id": "s1",
            "path": "other-agent/users/alice/workspace/foo.png",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200 and r.json()["ok"] is False
        assert captured == {}

    @pytest.mark.parametrize("role,path", [
        ("manager", "users/bob/workspace/secret.md"),
        ("manager", "my-agent/users/bob/workspace/secret.md"),
        ("admin", "users/alice/.codex/auth.json"),
        ("admin", "users/alice/.credentials/github.json"),
        ("viewer", "workspace/shared.md"),
        ("editor", "config/agent.md"),
        ("editor", "knowledge/notes.md"),
    ])
    def test_a_push_names_only_what_the_session_may_write(self, client, monkeypatch, role, path):
        """The push hands the platform's bytes to the caller's machine: a
        token alone must not fetch another user's file, an engine credential
        or a folder the session may not write."""
        from unittest.mock import AsyncMock
        ctx = SecurityContext(role=role, username="alice", agent="my-agent",
                              is_admin_agent=False,
                              placement=_make_remote_ctx().placement)
        monkeypatch.setattr("api.hooks.lifecycle.get_session_security", lambda sid: ctx)
        monkeypatch.setattr("core.remote.remote_file_flow.is_remote_session", lambda sid: True)
        monkeypatch.setattr("core.remote.remote_file_flow.is_host_cache_path", lambda p: False)
        push = AsyncMock(return_value=True)
        monkeypatch.setattr("core.remote.remote_file_flow.push_back", push)
        r = client.post("/v1/hooks/file-written", json={
            "session_id": "s1", "path": path,
        }, headers={"Authorization": "Bearer test"})
        # A calm answer (file-tools posts this on every preview), nothing pushed.
        assert r.status_code == 200 and r.json()["ok"] is False
        push.assert_not_awaited()

    def test_slug_prefixed_write_back_reaches_satellite(
        self, client, monkeypatch, tmp_path,
    ):
        """End-to-end through the REAL push_back (no mock): the slug-prefixed
        post passes the canonical gate after the fold and the satellite push
        goes out with the canonical rel. This is the path the old mocked test
        never exercised."""
        from unittest.mock import MagicMock

        import config

        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
        monkeypatch.setattr("auth.path_policy._AGENTS_DIR", tmp_path.resolve())
        monkeypatch.setattr(
            "api.hooks.lifecycle.get_session_security",
            lambda sid: _make_remote_ctx(),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: True,
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_host_cache_path", lambda p: False,
        )

        class _Info:
            machine_id = "m1"
            agent_name = "my-agent"

        monkeypatch.setattr(
            "core.remote.remote_file_flow._get_remote_session_info",
            lambda sid: _Info(),
        )
        edited = tmp_path / "my-agent" / "users" / "alice" / "workspace" / "foo.png"
        edited.parent.mkdir(parents=True)
        edited.write_bytes(b"edited-bytes")

        pushed: dict = {}

        async def fake_push_file(machine_id, ref, content, *, agent_slug="", **kw):
            from pathlib import Path
            pushed["machine_id"] = machine_id
            pushed["rel"] = ref.value
            # A path push_file streams from (push_back's open descriptor).
            pushed["content"] = Path(content).read_bytes()  # noqa: ASYNC240  # a test's own temporary files
            return True

        mock_cm = MagicMock()
        mock_cm.push_file.side_effect = fake_push_file
        monkeypatch.setattr(
            "core.remote.satellite_connection.get_connection_manager",
            lambda: mock_cm,
        )

        async def fake_fan_out(*a, **kw):
            return None

        monkeypatch.setattr(
            "services.remote.workspace_fanout.fan_out_write", fake_fan_out,
        )
        r = client.post("/v1/hooks/file-written", json={
            "session_id": "s1",
            "path": "my-agent/users/alice/workspace/foo.png",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200
        assert r.json() == {"ok": True}
        assert pushed["machine_id"] == "m1"
        assert pushed["rel"] == "users/alice/workspace/foo.png"
        assert pushed["content"] == b"edited-bytes"


# ---------------------------------------------------------------------------
# Write-RBAC through the endpoint (LOCAL sandbox-virtual paths)
#
# The role rules themselves are unit-covered in test_path_policy.py; this
# pins that a Docker MCP's resolve-path call with writing=True actually hits
# them — the container writes with its own I/O outside the bwrap hook gate,
# so this 403 is the ONLY thing between an editor and an owner-only
# /knowledge write.
# ---------------------------------------------------------------------------


def _make_local_ctx(role: str) -> SecurityContext:
    return SecurityContext(
        role=role, username="bob", agent="my-agent", is_admin_agent=False,
    )


class TestResolvePathWriteRbac:
    @pytest.fixture
    def client(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.hooks import hooks as hooks_mod, paths

        app = FastAPI()
        app.include_router(hooks_mod.router)
        monkeypatch.setattr(
            paths, "verify_session_match_async", AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: False,
        )
        return TestClient(app)

    def _post(self, client, monkeypatch, role, *, writing):
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_local_ctx(role),
        )
        return client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": "/knowledge/notes.md",
            "writing": writing,
        }, headers={"Authorization": "Bearer test"})

    def test_editor_knowledge_write_403(self, client, monkeypatch):
        r = self._post(client, monkeypatch, "editor", writing=True)
        assert r.status_code == 403
        assert "knowledge" in r.json()["detail"].lower()

    def test_viewer_knowledge_write_403(self, client, monkeypatch):
        r = self._post(client, monkeypatch, "viewer", writing=True)
        assert r.status_code == 403

    def test_manager_knowledge_write_not_role_blocked(self, client, monkeypatch):
        # Managers own /knowledge — whatever else the resolver does with a
        # nonexistent file, it must NOT be a role denial.
        r = self._post(client, monkeypatch, "manager", writing=True)
        assert r.status_code != 403

    def test_editor_knowledge_read_not_role_blocked(self, client, monkeypatch):
        # Same path as a READ stays open to editors (owner-only is write-only).
        r = self._post(client, monkeypatch, "editor", writing=False)
        assert r.status_code != 403


# ---------------------------------------------------------------------------
# Preview/display classify gate — host-cache carve-out (without it the
# agent-tree confinement answers 400 to EVERY satellite-host preview, because
# the lazy-pull cache lives beside, not inside, the agent trees)
# ---------------------------------------------------------------------------


class TestClassifyGateHostCache:
    def _ctx(self):
        return SecurityContext(role="manager", username="alice", agent="pa",
                               is_admin_agent=False)

    def _setup(self, tmp_path, monkeypatch, sid="sess-hc1"):
        import config
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
        from core.session import session_state
        monkeypatch.setitem(session_state._session_security, sid, self._ctx())
        monkeypatch.setattr(rff, "is_remote_session", lambda s: True)
        return sid

    def test_own_session_cache_path_serves(self, tmp_path, monkeypatch):
        import asyncio

        from api.hooks import paths
        sid = self._setup(tmp_path, monkeypatch)
        cache = rff.host_cache_session_root(sid) / "abcd1234"
        cache.mkdir(parents=True)
        f = cache / "doc.xlsx"
        f.write_bytes(b"x")
        rel = str(f.relative_to(tmp_path))
        host, _res = asyncio.run(paths._classify_and_pull(sid, rel))
        assert host is not None and host.resolve() == f.resolve()

    def test_other_sessions_cache_denied(self, tmp_path, monkeypatch):
        import asyncio

        from api.hooks import paths
        sid = self._setup(tmp_path, monkeypatch)
        other = rff.host_cache_session_root("sess-OTHER") / "abcd1234"
        other.mkdir(parents=True)
        f = other / "doc.xlsx"
        f.write_bytes(b"x")
        rel = str(f.relative_to(tmp_path))
        host, _res = asyncio.run(paths._classify_and_pull(sid, rel))
        assert host is None

    def test_cache_rel_never_mints_write_capability(self):
        # The preview token's edit gate runs can_write_back on the agent-tree
        # rel; a host-cache rel is not a workspace path → always view-only.
        from core.remote.file_sync import can_write_back
        assert not can_write_back(
            "sess-hc1/abcd1234/doc.xlsx", "manager", "alice",
        )


class TestClassifyHeldPath:
    """The display, preview, media and temp-image routes share
    ``_classify_and_pull``: a path the session may read but not write back is
    never read from its machine, the platform copy is served, and with none
    the resolution carries the reason the routes show."""

    def _setup(self, tmp_path, monkeypatch, role="viewer", sid="sess-held"):
        from types import SimpleNamespace

        import config
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
        monkeypatch.setattr("auth.path_policy._AGENTS_DIR", tmp_path.resolve())
        from core.session import session_state
        monkeypatch.setitem(session_state._session_security, sid, SecurityContext(
            role=role, username="alice", agent="pa", is_admin_agent=False))
        monkeypatch.setattr(rff, "is_remote_session", lambda s: True)
        monkeypatch.setattr(rff, "_get_remote_session_info",
                            lambda s: SimpleNamespace(machine_id="mach-1", agent_name="pa"))

        class _CM:
            async def pull_file_to_path(self, *a, **kw):
                raise AssertionError("a held path never reaches the machine")

        from core.remote import satellite_connection
        monkeypatch.setattr(satellite_connection, "get_connection_manager", _CM)
        return sid

    def test_the_platform_copy_is_served(self, tmp_path, monkeypatch):
        import asyncio

        from api.hooks import paths
        sid = self._setup(tmp_path, monkeypatch)
        f = tmp_path / "pa" / "knowledge" / "notes.md"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"platform")
        host, res = asyncio.run(paths._classify_and_pull(sid, "/knowledge/notes.md"))
        assert host is not None and host.resolve() == f.resolve()
        assert f.read_bytes() == b"platform"

    def test_none_with_the_reason_when_the_platform_lacks_it(self, tmp_path, monkeypatch):
        import asyncio

        from api.hooks import paths
        sid = self._setup(tmp_path, monkeypatch)
        (tmp_path / "pa").mkdir()
        host, res = asyncio.run(paths._classify_and_pull(sid, "/knowledge/planted.md"))
        assert host is None and res is not None and not res.allowed
        assert res.error == rff.held_reason("/knowledge/planted.md")
        assert not (tmp_path / "pa" / "knowledge").exists()


class TestPullThroughMirrorFallback:
    @pytest.fixture(autouse=True)
    def _may_write_back(self, monkeypatch):
        async def allowed(session_id, agent, rel_path):
            return True
        monkeypatch.setattr(rff, "write_back_allowed", allowed)

    def test_failed_satellite_pull_serves_platform_mirror(self, tmp_path, monkeypatch):
        import asyncio
        from types import SimpleNamespace

        import config
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)

        mirror = tmp_path / "pa" / "users" / "alice" / "workspace" / "out.pdf"
        mirror.parent.mkdir(parents=True)
        mirror.write_bytes(b"fresh platform bytes")

        info = SimpleNamespace(machine_id="mach-1", agent_name="pa")
        monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: info)

        class _St:
            pending_push: dict = {}

        async def _state(sid):
            return _St()

        monkeypatch.setattr(rff, "_state", _state)

        async def _probe(cm, mid, ref, agent_slug="", away=None):
            return None

        monkeypatch.setattr(rff, "_probe_stat", _probe)

        class _CM:
            async def pull_file_to_path(self, mid, ref, dest, agent_slug="", hash_out=None, replaces=None, came_out=None,
                                        mtime=None, read=False):
                return False  # satellite can't serve it (flush not landed)

            def is_connected(self, mid):
                return False  # the lane the unanswered probe hands the path to starts no worker

        from core.remote import satellite_connection
        monkeypatch.setattr(satellite_connection, "get_connection_manager", _CM)

        got = asyncio.run(rff.pull_through(
            "sess-pt1", "users/alice/workspace/out.pdf",
        ))
        assert got is not None and got.resolve() == mirror.resolve()

    def test_failed_pull_no_mirror_still_none(self, tmp_path, monkeypatch):
        import asyncio
        from types import SimpleNamespace

        import config
        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
        (tmp_path / "pa").mkdir()
        info = SimpleNamespace(machine_id="mach-1", agent_name="pa")
        monkeypatch.setattr(rff, "_get_remote_session_info", lambda sid: info)

        class _St:
            pending_push: dict = {}

        async def _state(sid):
            return _St()

        monkeypatch.setattr(rff, "_state", _state)

        async def _probe(cm, mid, ref, agent_slug="", away=None):
            return None

        monkeypatch.setattr(rff, "_probe_stat", _probe)

        class _CM:
            async def pull_file_to_path(self, mid, ref, dest, agent_slug="", hash_out=None, replaces=None, came_out=None,
                                        mtime=None, read=False):
                return False

        from core.remote import satellite_connection
        monkeypatch.setattr(satellite_connection, "get_connection_manager", _CM)

        got = asyncio.run(rff.pull_through(
            "sess-pt2", "users/alice/workspace/never-existed.pdf",
        ))
        assert got is None


class TestHostCachePreviewEditMint:
    """A host-cache doc (Desktop/Downloads pulled through THIS session's
    cache) mints an EDIT token for the turn's person when they are the
    session's own person with a write-capable role — PutFile then pushes back
    to the real file. Anyone else views: a teammate's turn, another
    session's cache, a viewer. A run with no person mints nothing."""

    @pytest.fixture
    def client(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.hooks import hooks as hooks_mod, preview

        app = FastAPI()
        app.include_router(hooks_mod.router)
        monkeypatch.setattr(
            preview, "verify_session_match_async", _pass_async,
        )
        return TestClient(app)

    def _mint(self, client, monkeypatch, tmp_path, *, role,
              cache_session="sess-1", req_session="sess-1", person=None):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import config
        from api.hooks import paths, preview, routing
        from core.events import stream_pump

        monkeypatch.setattr(config, "AGENTS_DIR", tmp_path, raising=False)
        monkeypatch.setattr(config, "COLLABORA_URL", "https://c.example", raising=False)
        monkeypatch.setattr(config, "WOPI_BASE_URL", "https://w.example", raising=False)
        monkeypatch.setattr(config, "WOPI_SECRET", "test-secret", raising=False)

        cache = tmp_path / ".remote-host-cache" / cache_session / "digest" / "x.docx"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"doc")

        async def _cap(session_id, path):
            return (cache, None)

        monkeypatch.setattr(paths, "_classify_and_pull", _cap)
        monkeypatch.setattr(
            "api.hooks.preview.get_session_security",
            lambda sid: SimpleNamespace(
                role=role, username="u", mount_username="", agent="test-agent",
            ),
        )
        if person is None:
            monkeypatch.setattr(
                routing, "resolve_hook_chat_id", AsyncMock(return_value=None),
            )
        else:
            # The chat's turn runs as ``person`` (a sub; "sub-<username>").
            from storage import database as task_store
            if task_store.get_chat("chat-1") is None:
                task_store.create_chat("chat-1", "sub-u", "test-agent")
            monkeypatch.setattr(
                routing, "resolve_hook_chat_id", AsyncMock(return_value="chat-1"),
            )
            monkeypatch.setattr(
                routing, "resolve_hook_route",
                lambda sid: SimpleNamespace(queue_session_id=req_session),
            )
            monkeypatch.setitem(stream_pump._active_pumps, "chat-1", SimpleNamespace(
                is_done=False, session_id=req_session, wake_person=person,
            ))
            monkeypatch.setattr("storage.database.get_user", lambda sub: {"name": sub})
            monkeypatch.setattr("storage.database.get_username_by_sub",
                                lambda sub: sub.removeprefix("sub-"))
            monkeypatch.setattr("auth.providers.acting_role_of", lambda sub, agent: role)
        from collections import OrderedDict
        monkeypatch.setattr(preview, "_pushed_generations", OrderedDict())
        minted = {}

        def _fake_mint(rel, sub, name, permissions, agent, chat_id="", generation=0, ttl=None):
            minted["permissions"] = permissions
            return "tok", 3600

        monkeypatch.setattr("api.media.wopi.create_wopi_token", _fake_mint)
        r = client.post("/v1/hooks/document-preview", json={
            "session_id": req_session, "file_path": "C:/Users/u/Desktop/x.docx",
        }, headers={"Authorization": "Bearer test"})
        assert r.status_code == 200, r.text
        assert "tok" not in r.text
        return minted.get("permissions")

    def test_the_token_never_rides_the_url(self, client, monkeypatch, tmp_path, temp_db):
        """F57: the live event carries the token beside a tokenless URL and
        the hook's own answer carries none."""
        from api.hooks import preview
        pushed = []

        class _Q:
            def put_nowait(self, item):
                pushed.append(item)

        monkeypatch.setattr(preview, "get_permission_queue", lambda sid: _Q())
        self._mint(client, monkeypatch, tmp_path, role="editor", person="sub-u")
        evt = pushed[-1]
        assert evt["access_token"] == "tok" and evt["access_token_ttl"] == 3600
        assert "access_token" not in evt["wopi_url"]

    def test_editor_gets_edit_on_own_session_cache(
        self, client, monkeypatch, tmp_path, temp_db,
    ):
        assert self._mint(client, monkeypatch, tmp_path, role="editor", person="sub-u") == "edit"

    def test_a_teammates_turn_views_a_file_on_another_persons_machine(
        self, client, monkeypatch, tmp_path, temp_db,
    ):
        assert self._mint(client, monkeypatch, tmp_path, role="manager", person="sub-v") == "view"

    def test_a_run_with_no_person_mints_nothing(self, client, monkeypatch, tmp_path, temp_db):
        # Whoever opens the chat (an agent-scope run's chat opens to every
        # user of the agent) mints their own at the pane.
        assert self._mint(client, monkeypatch, tmp_path, role="manager") is None

    def test_viewer_stays_view(self, client, monkeypatch, tmp_path, temp_db):
        assert self._mint(client, monkeypatch, tmp_path, role="viewer", person="sub-u") == "view"

    def test_other_sessions_cache_stays_view(
        self, client, monkeypatch, tmp_path, temp_db,
    ):
        # The file lives in ANOTHER session's cache → the session-scoped
        # carve-out doesn't apply, and the agent-tree matrix rejects cache
        # rels → view-only even for a manager.
        assert self._mint(
            client, monkeypatch, tmp_path, role="manager",
            cache_session="sess-OTHER", req_session="sess-1", person="sub-u",
        ) == "view"

    def test_download_token_is_minted_off_the_loop(
        self, client, monkeypatch, tmp_path, temp_db,
    ):
        import asyncio

        from storage import database as task_store
        real = task_store.create_media_token

        def _guarded(*a, **kw):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return real(*a, **kw)
            raise AssertionError("create_media_token ran on the event loop")

        monkeypatch.setattr(task_store, "create_media_token", _guarded)
        assert self._mint(client, monkeypatch, tmp_path, role="editor", person="sub-u") == "edit"


# ---------------------------------------------------------------------------
# Model-echoed display-path carve-out (/v1/hooks/resolve-path, reads only)
# ---------------------------------------------------------------------------


def _make_display_ctx(**over) -> SecurityContext:
    kw = dict(role="manager", username="alice", agent="my-agent",
              is_admin_agent=False)
    kw.update(over)
    return SecurityContext(**kw)


class TestResolvePathDisplayPathCarveOut:
    """Tool results print agents-relative DISPLAY paths
    ("<slug>/users/<u>/workspace/x.png") and models echo them back as
    inputs. Reads of an existing file in the session's OWN tree resolve;
    every widening variant falls through or 403s, and writes never take
    the carve-out (a write would create an agents/<slug>/<slug>/ tree)."""

    @pytest.fixture
    def client(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from api.hooks import hooks as hooks_mod, paths

        app = FastAPI()
        app.include_router(hooks_mod.router)
        monkeypatch.setattr(
            paths, "verify_session_match_async", AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_display_ctx(),
        )
        monkeypatch.setattr(
            "core.remote.remote_file_flow.is_remote_session", lambda sid: False,
        )
        return TestClient(app)

    @pytest.fixture
    def tree(self):
        import config as _cfg
        own = _cfg.AGENTS_DIR / "my-agent" / "users" / "alice" / "workspace" / "shots"
        own.mkdir(parents=True, exist_ok=True)
        (own / "page_001.png").write_bytes(b"png")
        other_user = _cfg.AGENTS_DIR / "my-agent" / "users" / "bob" / "workspace"
        other_user.mkdir(parents=True, exist_ok=True)
        (other_user / "secret.png").write_bytes(b"x")
        other_agent = _cfg.AGENTS_DIR / "other-agent" / "users" / "alice" / "workspace"
        other_agent.mkdir(parents=True, exist_ok=True)
        (other_agent / "file.png").write_bytes(b"x")
        return _cfg.AGENTS_DIR

    def _resolve(self, client, path, writing=False):
        return client.post("/v1/hooks/resolve-path", json={
            "session_id": "s1", "path": path, "writing": writing,
        }, headers={"Authorization": "Bearer test"})

    def test_own_display_path_resolves_for_read(self, client, tree):
        r = self._resolve(
            client, "my-agent/users/alice/workspace/shots/page_001.png")
        assert r.status_code == 200, r.text
        expected = tree / "my-agent" / "users" / "alice" / "workspace" / "shots" / "page_001.png"
        assert r.json()["host_path"] == str(expected)
        assert r.json()["agents_relative"].lstrip("/") == \
            "my-agent/users/alice/workspace/shots/page_001.png"

    def test_other_agent_display_path_gains_no_cross_agent_reach(self, client, tree):
        r = self._resolve(client, "other-agent/users/alice/workspace/file.png")
        if r.status_code == 200:
            assert str(tree / "other-agent") not in r.json()["host_path"]

    def test_dotdot_to_other_agent_gains_no_cross_agent_reach(self, client, tree):
        r = self._resolve(
            client, "my-agent/../other-agent/users/alice/workspace/file.png")
        if r.status_code == 200:
            assert str(tree / "other-agent") not in r.json()["host_path"]

    def test_dotdot_escape_denied(self, client, tree):
        r = self._resolve(client, "my-agent/../../etc/passwd")
        assert r.status_code == 403

    def test_other_users_dir_denied(self, client, tree):
        r = self._resolve(client, "my-agent/users/bob/workspace/secret.png")
        assert r.status_code == 403

    def test_write_target_skips_the_carve_out(self, client, tree):
        direct = tree / "my-agent" / "users" / "alice" / "workspace" / "shots" / "page_001.png"
        r = self._resolve(
            client, "my-agent/users/alice/workspace/shots/page_001.png",
            writing=True)
        # Fall-through behavior for writes (today's): whatever happens, the
        # carve-out must not hand back the direct file as a WRITE target.
        assert r.status_code != 200 or r.json()["host_path"] != str(direct)

    def test_the_answer_names_the_session_agent(self, client, tree):
        """Every answer carries the agent whose tree the host path sits in,
        from the session, never from the caller's string: the consumer
        confines its writes to that folder."""
        r = self._resolve(client, "my-agent/users/alice/workspace/shots/page_001.png")
        assert r.status_code == 200, r.text
        assert r.json()["agent"] == "my-agent"
        r = self._resolve(client, "/workspace/out.txt", writing=True)
        assert r.status_code == 200, r.text
        assert r.json()["agent"] == "my-agent"

    def test_the_answer_names_the_host_cache_for_a_satellite_host_path(
        self, client, tree, monkeypatch,
    ):
        import config as _cfg
        cache_file = _cfg.AGENTS_DIR / ".remote-host-cache" / "s1" / "etc" / "hosts"
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_bytes(b"x")

        async def fake_pull(session_id, abs_path):
            return cache_file
        monkeypatch.setattr(
            "api.hooks.paths.get_session_security",
            lambda sid: _make_remote_ctx(allow_full_fs=True),
        )
        monkeypatch.setattr("core.remote.remote_file_flow.is_remote_session", lambda sid: True)
        monkeypatch.setattr("core.remote.remote_file_flow.pull_through_host_path", fake_pull)
        r = self._resolve(client, "/etc/hosts")
        assert r.status_code == 200, r.text
        assert r.json()["host_path"] == str(cache_file)
        assert r.json()["agent"] == ".remote-host-cache"


@pytest.mark.parametrize("abs_path,allowed", [
    ("/home/dave/Desktop/doc.txt", True),
    ("/etc/hosts", False),
])
def test_the_push_back_asks_the_write_rule_for_the_machine_path(monkeypatch, abs_path, allowed):
    """The pull admits a path the session may read; the write-back asks the
    path policy again for a write, the policy's own answer for that path."""
    from core.session import session_state
    monkeypatch.setattr(session_state, "_session_security", {"sess-w": _make_remote_ctx()})
    assert rff._may_write_host_path("sess-w", abs_path) is allowed
    assert rff._may_write_host_path("sess-unknown", abs_path) is False


def test_the_push_back_reads_the_write_rules_answer_not_only_its_path(monkeypatch):
    """A refusal that still names the path is a refusal."""
    import dataclasses

    from core.session import session_state
    from services import path_policy_v2
    monkeypatch.setattr(session_state, "_session_security", {"sess-w": _make_remote_ctx()})
    real = path_policy_v2.resolve_path_for_session

    def _refused_with_its_path(ctx, raw, **kw):
        return dataclasses.replace(real(ctx, raw, **kw), allowed=False, error="refused")
    monkeypatch.setattr(path_policy_v2, "resolve_path_for_session", _refused_with_its_path)
    assert rff._may_write_host_path("sess-w", "/home/dave/Desktop/doc.txt") is False
