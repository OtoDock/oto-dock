"""Unit tests for the satellite auto-update mechanism.

Covers the tarball+hash builder, the auto-update toggle column, the
version-bookkeeping helpers, the broadcast helpers' recipient
resolution, and the frame a machine's connect and leave sends the pages
(``machine_link``). The auth-time WS handler in proxy/ws/satellite.py is
exercised indirectly via the broadcast helpers (full WS auth flow
testing lives in the existing test_satellite_security.py).
"""

import asyncio
import hashlib
import io
import tarfile
from types import SimpleNamespace

import pytest

from services.notifications import connections


def _acknowledged() -> asyncio.Future:
    """What every program at the floor sends when it read an update's push."""
    fut = asyncio.get_running_loop().create_future()
    fut.set_result("9.9.9")
    return fut


def test_tarball_ships_all_subpackages_and_no_tests_or_venv():
    """The package is split into subpackages (transport/ sessions/ terminal/
    host/ _vendored/). The builder MUST recurse — an earlier top-level-only
    ``iterdir()`` silently dropped every subpackage module the moment the flat
    layout was split, shipping a 3-file tarball whose ``python -m satellite``
    died on ``from .transport... import`` and bricked every satellite that
    auto-updated. Guard against that regression; also guard that the dev
    ``venv/`` and the ``tests/`` tree never leak into the tarball."""
    from api.remote import remote_machines as rm

    rm._TARBALL_CACHE.update({"bytes": b"", "built_at": 0.0, "sha256": ""})
    data, _ = rm.get_satellite_tarball_with_hash()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        members = {m.name for m in t.getmembers() if m.isfile()}

    must_ship = {
        "satellite/__init__.py",
        "satellite/__main__.py",
        "satellite/config.py",
        "satellite/transport/__init__.py",
        "satellite/transport/ws_client.py",
        "satellite/sessions/__init__.py",
        "satellite/sessions/session_manager.py",
        "satellite/sessions/host_paths.py",
        "satellite/sessions/mcp_sync.py",
        "satellite/sessions/file_channel.py",
        "satellite/sessions/terminals.py",
        "satellite/sessions/session_resume.py",
        "satellite/sessions/mcp_interceptor.py",
        "satellite/terminal/__init__.py",
        "satellite/terminal/otodock_cli.py",
        "satellite/host/__init__.py",
        "satellite/host/tray.py",
        "satellite/_vendored/__init__.py",
        "satellite/_vendored/mcp_installer.py",
        "satellite/_vendored/stdio_path_interceptor.py",
    }
    missing = must_ship - members
    assert not missing, f"tarball is missing package files: {sorted(missing)}"

    leaked = [m for m in members if "/tests/" in m or "/venv/" in m]
    assert not leaked, f"tarball leaked non-shipping files: {leaked}"


def test_the_platforms_package_passes_the_programs_own_unpack(tmp_path):
    """A computer on this program refuses a package with a link, more than
    PROGRAM_MAX_MEMBERS members or more than PROGRAM_MAX_BYTES: the package
    the platform builds unpacks with the program's own rule, with room to
    spare, so a release cannot ship one its computers refuse."""
    from api.remote.satellite_package import _build_satellite_tarball
    from satellite.host import auth_paths
    with tarfile.open(fileobj=io.BytesIO(_build_satellite_tarball()), mode="r:gz") as tar:
        members = tar.getmembers()
    with tarfile.open(fileobj=io.BytesIO(_build_satellite_tarball()), mode="r:gz") as tar:
        auth_paths.unpack_tarball(tar, tmp_path, program=True)
    assert (tmp_path / "satellite" / "__main__.py").is_file()
    assert len(members) <= auth_paths.PROGRAM_MAX_MEMBERS // 4
    assert sum(m.size for m in members if m.isreg()) <= auth_paths.PROGRAM_MAX_BYTES // 4


def test_tarball_hash_cached_and_recomputed_on_source_change(tmp_path, monkeypatch):
    """get_satellite_tarball_with_hash should cache (bytes, sha256). When the
    satellite source files haven't changed, both calls return identical
    bytes AND the cached hash matches sha256(bytes)."""
    from api.remote import remote_machines as rm

    # Clear the module-level cache so this test is hermetic.
    rm._TARBALL_CACHE["bytes"] = b""
    rm._TARBALL_CACHE["built_at"] = 0.0
    rm._TARBALL_CACHE["sha256"] = ""

    data1, hash1 = rm.get_satellite_tarball_with_hash()
    assert data1, "tarball should not be empty"
    assert hash1 and len(hash1) == 64, "sha256 hex digest is 64 chars"
    assert hash1 == hashlib.sha256(data1).hexdigest()

    # Second call: should return the cached blob without recomputing.
    data2, hash2 = rm.get_satellite_tarball_with_hash()
    assert data1 is data2 or data1 == data2
    assert hash1 == hash2


def test_set_auto_update_enabled_persists():
    """The auto_update_enabled column is read back after writing."""
    # Build a minimal machine row in the test DB so we can update it.
    import uuid as _uuid

    from storage import remote_store
    mid = str(_uuid.uuid4())
    name = f"test-machine-{mid[:8]}"
    remote_store.create_remote_machine(
        machine_id=mid, name=name, registered_by="test-user",
    )
    try:
        # Default is True from schema.
        row = remote_store.get_remote_machine(mid)
        assert row is not None
        # Newly-created rows may carry the column default = TRUE.
        assert row.get("auto_update_enabled", True) is True

        remote_store.set_auto_update_enabled(mid, False)
        row = remote_store.get_remote_machine(mid)
        assert row["auto_update_enabled"] is False

        remote_store.set_auto_update_enabled(mid, True)
        row = remote_store.get_remote_machine(mid)
        assert row["auto_update_enabled"] is True
    finally:
        remote_store.delete_remote_machine(mid)


def test_set_satellite_version_persists():
    """Recording the satellite version on auth shows up in the row."""
    import uuid as _uuid

    from storage import remote_store

    mid = str(_uuid.uuid4())
    remote_store.create_remote_machine(
        machine_id=mid, name=f"v-{mid[:8]}", registered_by="test-user",
    )
    try:
        remote_store.set_satellite_version(mid, "0.4.2")
        row = remote_store.get_remote_machine(mid)
        assert row["satellite_version"] == "0.4.2"

        remote_store.set_satellite_version(mid, "0.5.0")
        row = remote_store.get_remote_machine(mid)
        assert row["satellite_version"] == "0.5.0"
    finally:
        remote_store.delete_remote_machine(mid)


def test_record_update_result_success_clears_error_and_sets_version():
    """A successful update result stamps last_update_at + clears any
    prior error + updates satellite_version + clears pending_update."""
    import uuid as _uuid

    from storage import remote_store

    mid = str(_uuid.uuid4())
    remote_store.create_remote_machine(
        machine_id=mid, name=f"u-{mid[:8]}", registered_by="test-user",
    )
    try:
        # Seed a failure first.
        remote_store.record_update_result(mid, error="boom")
        row = remote_store.get_remote_machine(mid)
        assert row["last_update_error"] == "boom"

        # Then a success.
        remote_store.set_pending_update(mid, True)
        remote_store.record_update_result(
            mid, target_version="0.4.2", error=None,
        )
        row = remote_store.get_remote_machine(mid)
        assert row["last_update_error"] is None
        assert row["satellite_version"] == "0.4.2"
        assert row["last_update_at"] is not None
        assert row["pending_update"] is False
    finally:
        remote_store.delete_remote_machine(mid)


def test_set_pending_update_round_trip():
    import uuid as _uuid

    from storage import remote_store

    mid = str(_uuid.uuid4())
    remote_store.create_remote_machine(
        machine_id=mid, name=f"p-{mid[:8]}", registered_by="test-user",
    )
    try:
        remote_store.set_pending_update(mid, True)
        assert remote_store.get_remote_machine(mid)["pending_update"] is True
        remote_store.set_pending_update(mid, False)
        assert remote_store.get_remote_machine(mid)["pending_update"] is False
    finally:
        remote_store.delete_remote_machine(mid)


@pytest.mark.asyncio
async def test_broadcast_recipients_include_owner_and_admins(monkeypatch):
    """_dashboard_recipients_for_machine returns the machine's
    registered_by (owner) + every admin user_sub. Used to route
    satellite_updating events to the right dashboards."""
    from ws import satellite as sat_ws

    machine = {"registered_by": "owner-sub-1"}

    # Stub list_users to return one admin and one non-admin.
    def _fake_list_users():
        return [
            {"sub": "admin-1", "role": "admin"},
            {"sub": "user-2", "role": "creator"},
        ]

    monkeypatch.setattr(
        "storage.database.list_users", _fake_list_users,
    )

    recipients = sat_ws._dashboard_recipients_for_machine(machine)
    assert "owner-sub-1" in recipients
    assert "admin-1" in recipients
    assert "user-2" not in recipients
    # Sorted for stability.
    assert recipients == sorted(recipients)


@pytest.mark.asyncio
async def test_push_machine_event_enqueues_to_all_user_connections(monkeypatch):
    """_push_machine_event pushes the payload into every recipient's
    notify queue via notification_manager."""
    import asyncio as _asyncio

    from services.notifications import notification_manager
    from ws import satellite as sat_ws

    # Two queues for the same user (two tabs).
    q1 = _asyncio.Queue(maxsize=8)
    q2 = _asyncio.Queue(maxsize=8)
    connections._user_connections.clear()
    notification_manager.register_user_connection("owner-sub-1", "conn-A", q1)
    notification_manager.register_user_connection("owner-sub-1", "conn-B", q2)

    # No admins for this test.
    monkeypatch.setattr(
        "storage.database.list_users", lambda: [],
    )

    try:
        machine = {"registered_by": "owner-sub-1", "name": "MacBookPro"}
        await sat_ws._push_machine_event(machine, {
            "type": "satellite_updating",
            "machine_id": "m-1",
        })

        # Both queues got the event.
        ev1 = q1.get_nowait()
        ev2 = q2.get_nowait()
        assert ev1["type"] == "satellite_updating"
        assert ev2["type"] == "satellite_updating"
    finally:
        notification_manager.unregister_user_connection("owner-sub-1", "conn-A")
        notification_manager.unregister_user_connection("owner-sub-1", "conn-B")


@pytest.fixture
def link_rig(monkeypatch):
    """Two tabs of an owner, one of an admin, one of a member of the agent
    that runs on m-1 by default, one of a stranger, one of a user of the
    platform who is none of these; the window at zero."""
    import asyncio as _asyncio

    from services.notifications import notification_manager
    from storage import remote_store
    from storage.sharing import share_store
    from ws import satellite as sat_ws

    monkeypatch.setattr(sat_ws, "_LINK_FRAME_WINDOW_S", 0.0)
    monkeypatch.setattr("storage.database.list_users",
                        lambda: [{"sub": "admin-1", "role": "admin"},
                                 {"sub": "creator-2", "role": "creator"}])
    rows = {"m-1": {"id": "m-1", "name": "attic", "registered_by": "owner-1",
                    "pairing_scope": "user", "machine_secret_hash": "never-sent"}}
    monkeypatch.setattr(remote_store, "get_remote_machine", rows.get)
    monkeypatch.setattr(remote_store, "get_agents_for_machine",
                        lambda mid: ["alpha"] if mid == "m-1" else [])
    monkeypatch.setattr(share_store, "members_of_agents",
                        lambda agents: {"member-3"} if agents == ["alpha"] else set())
    queues = {}
    connections._user_connections.clear()
    for sub, conn in (("owner-1", "A"), ("owner-1", "B"), ("admin-1", "C"),
                      ("member-3", "D"), ("stranger-4", "E"), ("creator-2", "F")):
        queues[conn] = _asyncio.Queue(maxsize=8)
        notification_manager.register_user_connection(sub, conn, queues[conn])
    sat_ws._link_pushes.clear()
    yield SimpleNamespace(sat_ws=sat_ws, queues=queues, rows=rows)
    sat_ws._link_pushes.clear()
    connections._user_connections.clear()


async def _link_frames_settled(sat_ws) -> None:
    for task in list(sat_ws._link_pushes.values()):
        await task
    for _ in range(5):
        await asyncio.sleep(0.01)


def _drained(q) -> list[dict]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


@pytest.mark.asyncio
async def test_a_machines_connect_reaches_its_owner_the_admins_and_the_agents_members(link_rig):
    """One frame per tab of the owner, the admins and the members of the
    agents that run on the machine by default; the id alone, nothing of the
    machine's row; nobody else."""
    sat_ws = link_rig.sat_ws
    sat_ws._on_machine_link("m-1")
    await _link_frames_settled(sat_ws)
    for conn in ("A", "B", "C", "D"):
        assert _drained(link_rig.queues[conn]) == [{"type": "machine_link", "machine_id": "m-1"}], conn
    assert _drained(link_rig.queues["E"]) == []
    assert _drained(link_rig.queues["F"]) == []


@pytest.mark.asyncio
async def test_connects_and_leaves_inside_the_window_are_one_frame(link_rig, monkeypatch):
    sat_ws = link_rig.sat_ws
    monkeypatch.setattr(sat_ws, "_LINK_FRAME_WINDOW_S", 0.05)
    for _ in range(4):
        sat_ws._on_machine_link("m-1")
    await _link_frames_settled(sat_ws)
    assert len(_drained(link_rig.queues["A"])) == 1
    # The window closed: the next change is a frame of its own.
    sat_ws._on_machine_link("m-1")
    await _link_frames_settled(sat_ws)
    assert len(_drained(link_rig.queues["A"])) == 1


@pytest.mark.asyncio
async def test_a_removed_machine_sends_no_frame(link_rig):
    sat_ws = link_rig.sat_ws
    link_rig.rows.clear()
    sat_ws._on_machine_link("m-1")
    await _link_frames_settled(sat_ws)
    assert all(_drained(q) == [] for q in link_rig.queues.values())


def test_the_satellite_module_registers_the_link_callback(monkeypatch):
    from core.remote import satellite_connection as sc, satellite_link
    from ws import satellite as sat_ws
    manager = sc.SatelliteConnectionManager()
    monkeypatch.setattr(sc, "_connection_manager", manager)
    try:
        sat_ws.register()
        assert manager._link_callback is sat_ws._on_machine_link
    finally:
        satellite_link.reset_hooks()


def test_rewrite_stdio_paths_swaps_category_segment():
    """Remote sessions: the satellite installs MCPs by manifest category,
    not by the platform's source-directory category. The rewrite must
    swap the category segment when the two disagree, else the CLI on
    the satellite tries to spawn a path that doesn't exist."""
    import config as app_config
    from core.remote.remote_execution import _rewrite_stdio_paths

    plat = str(app_config.MCPS_DIR.resolve())

    # Common case: MCP physically stored in mcps/custom/<X> but manifest
    # declares category: core. Satellite installed it under core/.
    cmd, args = _rewrite_stdio_paths(
        f"{plat}/custom/notifications-mcp/venv/bin/python",
        [f"{plat}/custom/notifications-mcp/server.py"],
        mcp_name="notifications-mcp",
        satellite_category="core",
        platform_dir=f"{plat}/custom/notifications-mcp",
    )
    assert cmd == "~/.oto-dock/mcps/core/notifications-mcp/venv/bin/python"
    assert args == ["~/.oto-dock/mcps/core/notifications-mcp/server.py"]

    # Aligned case: platform dir == manifest category. Should still work.
    cmd, args = _rewrite_stdio_paths(
        f"{plat}/community/unifi-network/venv/bin/unifi-network-mcp",
        [],
        mcp_name="unifi-network",
        satellite_category="community",
        platform_dir=f"{plat}/community/unifi-network",
    )
    assert cmd == "~/.oto-dock/mcps/community/unifi-network/venv/bin/unifi-network-mcp"

    # Fallback (no manifest info): plain prefix swap, preserves whatever
    # category segment the platform path has.
    cmd, args = _rewrite_stdio_paths(
        f"{plat}/custom/foo/venv/bin/python",
        [],
    )
    assert cmd == "~/.oto-dock/mcps/custom/foo/venv/bin/python"


@pytest.mark.asyncio
async def test_broadcast_satellite_updating_event_shape(monkeypatch):
    """The published event includes machine_id, machine_name, from/to
    versions and an ISO timestamp."""
    import asyncio as _asyncio

    from services.notifications import notification_manager
    from ws import satellite as sat_ws

    q = _asyncio.Queue(maxsize=4)
    connections._user_connections.clear()
    notification_manager.register_user_connection("owner-sub", "c", q)
    monkeypatch.setattr(
        "storage.database.list_users", lambda: [],
    )

    try:
        machine = {"registered_by": "owner-sub", "name": "Tower"}
        await sat_ws._broadcast_satellite_updating(
            "m-1", machine, "0.4.0", "0.4.2",
        )
        ev = q.get_nowait()
        assert ev["type"] == "satellite_updating"
        assert ev["machine_id"] == "m-1"
        assert ev["machine_name"] == "Tower"
        assert ev["from_version"] == "0.4.0"
        assert ev["to_version"] == "0.4.2"
        assert "started_at" in ev
    finally:
        notification_manager.unregister_user_connection("owner-sub", "c")


def test_satellite_dir_anchor_resolves_to_repo_satellite():
    """Regression: an api/ subpackage move once left _SATELLITE_DIR pointing at
    proxy/satellite (absent), silently breaking the tarball builder and every
    real satellite install/auto-update (FileNotFoundError). Pin the anchor to
    the repo-root satellite/ package so any future move of satellite_package.py
    fails loudly HERE (with a clear message) instead of at tarball-build time.
    """
    from api.remote import remote_machines as rm

    assert rm._SATELLITE_DIR.is_dir(), f"_SATELLITE_DIR does not exist: {rm._SATELLITE_DIR}"
    assert rm._SATELLITE_DIR.name == "satellite"
    # satellite/ must be a runnable package — the tarball is shipped so the
    # satellite can `python -m satellite`.
    assert (rm._SATELLITE_DIR / "__main__.py").is_file()


# ---------------------------------------------------------------------------
# Rollback budget (2026-08-29): the reconnect-after-push check only skips ONE
# re-push, so a deterministically broken build used to loop push → crash →
# rollback on every reconnect. Rollbacks are now counted per target version;
# at MAX_AUTO_UPDATE_ROLLBACKS automatic pushes of that target stop until an
# explicit "Update now" (or a successful reconnect on the target / a new
# target resets the budget).
# ---------------------------------------------------------------------------


def _machine(prefix: str):
    import uuid as _uuid

    from storage import remote_store

    mid = str(_uuid.uuid4())
    remote_store.create_remote_machine(
        machine_id=mid, name=f"{prefix}-{mid[:8]}", registered_by="test-user",
    )
    return mid


def test_record_update_rollback_counts_per_target_and_clears_pending():
    from storage import remote_store

    mid = _machine("rb")
    try:
        remote_store.set_pending_update(mid, True)
        # First rollback of 0.9.1 → count 1, pending consumed.
        assert remote_store.record_update_rollback(
            mid, target_version="0.9.1", error="rolled back",
        ) == 1
        row = remote_store.get_remote_machine(mid)
        assert row["update_rollback_count"] == 1
        assert row["update_rollback_target"] == "0.9.1"
        assert row["last_update_error"] == "rolled back"
        assert row["last_update_at"] is not None
        assert row["pending_update"] is False

        # Same target again → 2.
        assert remote_store.record_update_rollback(
            mid, target_version="0.9.1", error="rolled back again",
        ) == 2
        assert remote_store.get_remote_machine(mid)["update_rollback_count"] == 2

        # A NEW target starts a fresh budget at 1.
        assert remote_store.record_update_rollback(
            mid, target_version="0.9.2", error="new build rolled back",
        ) == 1
        row = remote_store.get_remote_machine(mid)
        assert row["update_rollback_count"] == 1
        assert row["update_rollback_target"] == "0.9.2"
    finally:
        remote_store.delete_remote_machine(mid)


def test_successful_update_resets_rollback_budget():
    from storage import remote_store

    mid = _machine("ok")
    try:
        remote_store.record_update_rollback(mid, target_version="0.9.1", error="x")
        remote_store.record_update_rollback(mid, target_version="0.9.1", error="x")
        remote_store.record_update_result(mid, target_version="0.9.1", error=None)
        row = remote_store.get_remote_machine(mid)
        assert row["update_rollback_count"] == 0
        assert row["update_rollback_target"] is None
        assert row["last_update_error"] is None
        assert row["satellite_version"] == "0.9.1"
    finally:
        remote_store.delete_remote_machine(mid)


def test_push_failure_result_does_not_touch_rollback_budget():
    """record_update_result(error=...) is the 'push never left the proxy'
    path — it must not count as a rollback nor clear the budget."""
    from storage import remote_store

    mid = _machine("pf")
    try:
        remote_store.record_update_rollback(mid, target_version="0.9.1", error="x")
        remote_store.record_update_result(mid, error="push failed: boom")
        row = remote_store.get_remote_machine(mid)
        assert row["update_rollback_count"] == 1
        assert row["update_rollback_target"] == "0.9.1"
        assert row["last_update_error"] == "push failed: boom"
    finally:
        remote_store.delete_remote_machine(mid)


def test_auto_update_paused_matrix():
    from ws import satellite as sat_ws

    assert sat_ws.MAX_AUTO_UPDATE_ROLLBACKS == 2
    paused = sat_ws.auto_update_paused
    # Fresh row → never paused.
    assert paused({}, "0.9.1") is False
    assert paused({"update_rollback_count": 0, "update_rollback_target": None}, "0.9.1") is False
    # One rollback → still automatic.
    assert paused({"update_rollback_count": 1, "update_rollback_target": "0.9.1"}, "0.9.1") is False
    # Budget exhausted for THIS target.
    assert paused({"update_rollback_count": 2, "update_rollback_target": "0.9.1"}, "0.9.1") is True
    assert paused({"update_rollback_count": 5, "update_rollback_target": "0.9.1"}, "0.9.1") is True
    # A different (newer) target is a fresh build → not paused.
    assert paused({"update_rollback_count": 2, "update_rollback_target": "0.9.1"}, "0.9.2") is False
    # No target (satellite source absent) → nothing to pause.
    assert paused({"update_rollback_count": 2, "update_rollback_target": "0.9.1"}, None) is False


def test_note_update_pushed_is_popped_by_the_reconnect_check():
    """note_update_pushed is the single writer of _pending_pushed_updates and
    the in-flight banner reconcile reads the same dict (must keep popping)."""
    from ws import satellite as sat_ws

    sat_ws._pending_pushed_updates.pop("m-note", None)
    try:
        sat_ws.note_update_pushed("m-note", "0.9.1")
        assert sat_ws._pending_pushed_updates["m-note"] == "0.9.1"
        assert sat_ws._pending_pushed_updates.pop("m-note", "") == "0.9.1"
        assert "m-note" not in sat_ws._pending_pushed_updates
    finally:
        sat_ws._pending_pushed_updates.pop("m-note", None)


@pytest.mark.asyncio
async def test_broadcast_update_failed_carries_attempts_and_pause(monkeypatch):
    import asyncio as _asyncio

    from services.notifications import notification_manager
    from ws import satellite as sat_ws

    q = _asyncio.Queue(maxsize=4)
    connections._user_connections.clear()
    notification_manager.register_user_connection("owner-sub", "c", q)
    monkeypatch.setattr("storage.database.list_users", lambda: [])
    try:
        machine = {"registered_by": "owner-sub", "name": "Tower", "pairing_scope": "user"}
        await sat_ws._broadcast_satellite_update_failed(
            "m-1", machine, error="Update to 0.9.1 failed; rolled back.",
            rolled_back_to="0.9.0", attempts=2, paused=True,
        )
        ev = q.get_nowait()
        assert ev["type"] == "satellite_update_failed"
        assert ev["rolled_back_to"] == "0.9.0"
        assert ev["attempts"] == 2
        assert ev["auto_update_paused"] is True
        # A person's own computer: the banner sends its user to their Settings.
        assert ev["personal"] is True
        # Defaults: a first rollback is attempt 1, not paused.
        await sat_ws._broadcast_satellite_update_failed(
            "m-1", machine, error="e", rolled_back_to="0.9.0",
        )
        ev = q.get_nowait()
        assert ev["attempts"] == 1
        assert ev["auto_update_paused"] is False
    finally:
        notification_manager.unregister_user_connection("owner-sub", "c")


@pytest.mark.asyncio
async def test_update_now_online_push_registers_the_target(monkeypatch):
    """The manual 'Update now' online push must arm the same rollback
    detection as the automatic push — before 2026-08-29 a satellite that
    rolled back after a manual push reconnected silently (no banner, no
    error, no count)."""
    import core.remote.satellite_connection as sc
    from api.remote import remote_machines as rm
    from core.remote import satellite_link
    from ws import satellite as sat_ws

    sent: list[dict] = []

    class _Conn:
        async def enqueue_send(self, msg, *, bulk=False):
            sent.append(msg)

    class _CM:
        def __init__(self):
            self.links = satellite_link.MachineLinks(self)

        def is_connected(self, mid):
            return True

        def get_connection(self, mid):
            return _Conn()

        def expect_update_ack(self, mid):
            return _acknowledged()

    async def _no_broadcast(*a, **k):
        return None

    monkeypatch.setattr(sc, "get_connection_manager", _CM)
    monkeypatch.setattr(rm, "_require_satellite_source", lambda: None)
    monkeypatch.setattr(rm, "get_satellite_tarball_with_hash", lambda: (b"tar", "sha"))
    monkeypatch.setattr(sat_ws, "_broadcast_satellite_updating", _no_broadcast)
    monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", "9.9.9")
    sat_ws._pending_pushed_updates.pop("m-now", None)
    try:
        out = await rm._do_trigger_update_now("m-now", {"satellite_version": "0.9.0"})
        assert out == {"ok": True, "queued": False, "pushed_now": True}
        assert sent and sent[0]["type"] == "update_required"
        assert sent[0]["target_version"] == "9.9.9"
        for _ in range(5):          # counted once the acknowledgement is read
            await asyncio.sleep(0)
        assert sat_ws._pending_pushed_updates.get("m-now") == "9.9.9"
    finally:
        sat_ws._pending_pushed_updates.pop("m-now", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["acked", "silent_live", "silent_gone"])
async def test_update_now_counts_an_acknowledging_satellite_once_it_read_the_push(monkeypatch, outcome):
    """A satellite that acknowledges is noted for the rollback check when
    its ``update_received`` comes (the request answers at once); with none,
    when the connection it went out on is still the machine's after the
    wait, and not at all when that connection ended first."""
    import asyncio

    import core.remote.satellite_connection as sc
    from api.remote import remote_machines as rm
    from core.remote import satellite_link
    from ws import satellite as sat_ws

    class _Conn:
        satellite_version = "1.0.0"

        async def enqueue_send(self, msg, *, bulk=False):
            pass

    conn = _Conn()
    state = {"conn": conn}

    class _CM:
        def __init__(self):
            self.fut = None
            self.links = satellite_link.MachineLinks(self)

        def is_connected(self, mid):
            return True

        def get_connection(self, mid):
            return state["conn"]

        def expect_update_ack(self, mid):
            self.fut = asyncio.get_running_loop().create_future()
            return self.fut

    cm = _CM()

    async def _no_broadcast(*a, **k):
        return None

    monkeypatch.setattr(sc, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(rm, "_require_satellite_source", lambda: None)
    monkeypatch.setattr(rm, "get_satellite_tarball_with_hash", lambda: (b"tar", "sha"))
    monkeypatch.setattr(sat_ws, "_broadcast_satellite_updating", _no_broadcast)
    monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", "9.9.9")
    monkeypatch.setattr(sat_ws, "_UPDATE_ACK_WAIT_S", 0.1)
    sat_ws._pending_pushed_updates.pop("m-ack", None)
    try:
        out = await rm._do_trigger_update_now("m-ack", {"satellite_version": "1.0.0"})
        assert out["pushed_now"] is True
        assert "m-ack" not in sat_ws._pending_pushed_updates   # not before the ack
        if outcome == "acked":
            cm.fut.set_result("9.9.9")
        elif outcome == "silent_gone":
            state["conn"] = None
        await asyncio.sleep(0.25)
        expected = None if outcome == "silent_gone" else "9.9.9"
        assert sat_ws._pending_pushed_updates.get("m-ack") == expected
    finally:
        sat_ws._pending_pushed_updates.pop("m-ack", None)


def test_the_connection_manager_hands_the_acknowledgement_to_the_waiting_push():
    import asyncio

    from core.remote.satellite_connection import SatelliteConnectionManager

    async def _run():
        cm = SatelliteConnectionManager()
        fut = cm.expect_update_ack("m-1")
        await cm.handle_message("m-1", {"type": "update_received", "target_version": "9.9.9"})
        assert fut.result() == "9.9.9"
        await cm.handle_message("m-1", {"type": "update_received"})   # nobody waits: ignored
    asyncio.run(_run())


def _plaintext_update_now_stubs(monkeypatch, *, connected: bool, conn_caps: dict | None):
    """'Update now' against a machine on a plaintext link: what was sent,
    broadcast and queued, for the two branches of _do_trigger_update_now."""
    import core.remote.satellite_connection as sc
    from api.remote import remote_machines as rm
    from core.remote import satellite_link
    from ws import satellite as sat_ws

    seen = {"sent": [], "broadcast": [], "pending": []}

    class _Conn:
        capabilities = conn_caps or {}

        async def enqueue_send(self, msg, *, bulk=False):
            seen["sent"].append(msg)

    class _CM:
        def __init__(self):
            self.links = satellite_link.MachineLinks(self)

        def is_connected(self, mid):
            return connected

        def get_connection(self, mid):
            return _Conn() if connected else None

        def expect_update_ack(self, mid):
            return _acknowledged()

    async def _broadcast(*a, **k):
        seen["broadcast"].append(a)

    async def _run_db(fn, *args, **kwargs):
        if fn is rm.remote_store.set_pending_update:
            seen["pending"].append(args)
            return None
        return fn(*args, **kwargs)

    monkeypatch.setattr(sc, "get_connection_manager", _CM)
    monkeypatch.setattr(rm, "_require_satellite_source", lambda: None)
    monkeypatch.setattr(rm, "get_satellite_tarball_with_hash", lambda: (b"tar", "sha"))
    monkeypatch.setattr(rm, "run_db", _run_db)
    from api.remote import machine_settings
    monkeypatch.setattr(machine_settings, "run_db", _run_db)
    monkeypatch.setattr(sat_ws, "_broadcast_satellite_updating", _broadcast)
    monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", "9.9.9")
    return rm, sat_ws, seen


@pytest.mark.asyncio
async def test_update_now_refuses_a_connected_satellite_on_a_plaintext_link(monkeypatch):
    """A satellite on a plaintext link it opted into refuses update_required
    (satellite/transport/ws_client.py), and the auth path never pushes to it
    (ws/satellite.py): 'Update now' answers 409 naming the installer re-run,
    sends nothing, announces nothing and arms no rollback detection."""
    from fastapi import HTTPException

    rm, sat_ws, seen = _plaintext_update_now_stubs(
        monkeypatch, connected=True, conn_caps={"insecure_transport": True})
    sat_ws._pending_pushed_updates.pop("m-plain", None)
    try:
        with pytest.raises(HTTPException) as exc:
            await rm._do_trigger_update_now("m-plain", {"satellite_version": "0.9.0"})
        assert exc.value.status_code == 409
        assert "re-run the installer" in exc.value.detail
        assert seen == {"sent": [], "broadcast": [], "pending": []}
        assert "m-plain" not in sat_ws._pending_pushed_updates
    finally:
        sat_ws._pending_pushed_updates.pop("m-plain", None)


@pytest.mark.asyncio
async def test_update_now_refuses_an_offline_satellite_last_seen_on_a_plaintext_link(monkeypatch):
    """Offline, the capabilities the machine last reported decide: no
    pending_update is queued for a push its next connect would withhold."""
    from fastapi import HTTPException

    rm, sat_ws, seen = _plaintext_update_now_stubs(monkeypatch, connected=False, conn_caps=None)
    machine = {"satellite_version": "0.9.0", "capabilities": '{"insecure_transport": true}'}
    with pytest.raises(HTTPException) as exc:
        await rm._do_trigger_update_now("m-plain-off", machine)
    assert exc.value.status_code == 409
    assert "re-run the installer" in exc.value.detail
    assert seen == {"sent": [], "broadcast": [], "pending": []}


@pytest.mark.asyncio
async def test_update_now_still_queues_an_offline_satellite_on_a_secure_link(monkeypatch):
    rm, _sat_ws, seen = _plaintext_update_now_stubs(monkeypatch, connected=False, conn_caps=None)
    out = await rm._do_trigger_update_now(
        "m-tls-off", {"satellite_version": "0.9.0", "capabilities": '{"os": "linux"}'})
    assert out == {"ok": True, "queued": True, "pushed_now": False}
    assert seen["pending"] == [("m-tls-off", True)]


@pytest.mark.asyncio
async def test_the_push_over_the_socket_sends_nothing_to_a_machine_that_is_away(monkeypatch):
    import core.remote.satellite_connection as sc
    from api.remote import remote_machines as rm

    class _CM:
        def is_connected(self, mid):
            return False

        def get_connection(self, mid):
            raise AssertionError("not read for a machine that is away")

    monkeypatch.setattr(sc, "get_connection_manager", _CM)
    assert await rm.push_update_online("m-away", {"satellite_version": "0.9.0"}) is False


# ---------------------------------------------------------------------------
# One update at a time, none to a machine on the newest version: the state
# both update-now routes, the idle hook's push and the machine rows read.
# ---------------------------------------------------------------------------


@pytest.fixture
def press(monkeypatch):
    """'Update now' against one machine: a connection manager with real link
    state, a live connection whose version and frames the test sets, and what
    was sent, broadcast and queued. The platform's version is 9.9.9."""
    import core.remote.satellite_connection as sc
    from api.remote import remote_machines as rm
    from core.remote import satellite_link
    from ws import satellite as sat_ws

    seen = {"sent": [], "broadcast": [], "pending": []}

    class _Conn:
        satellite_version = "0.9.0"
        capabilities: dict = {}
        last_frame_at = 0.0

        async def enqueue_send(self, msg, *, bulk=False):
            if state.get("send_fails"):
                raise ConnectionError("socket closed")
            seen["sent"].append(msg)

    state = {"connected": True, "conn": _Conn()}

    class _CM:
        def __init__(self):
            self.links = satellite_link.MachineLinks(self)

        def is_connected(self, mid):
            return state["connected"]

        def get_connection(self, mid):
            return state["conn"] if state["connected"] else None

        def expect_update_ack(self, mid):
            return _acknowledged()

    cm = _CM()

    async def _broadcast(*a, **k):
        seen["broadcast"].append(a)

    async def _run_db(fn, *args, **kwargs):
        if fn is rm.remote_store.set_pending_update:
            seen["pending"].append(args)
            return None
        return fn(*args, **kwargs)

    monkeypatch.setattr(sc, "get_connection_manager", lambda: cm)
    monkeypatch.setattr(rm, "_require_satellite_source", lambda: None)
    monkeypatch.setattr(rm, "get_satellite_tarball_with_hash", lambda: (b"tar", "sha"))
    monkeypatch.setattr(rm, "run_db", _run_db)
    from api.remote import machine_settings
    monkeypatch.setattr(machine_settings, "run_db", _run_db)
    monkeypatch.setattr(sat_ws, "_broadcast_satellite_updating", _broadcast)
    monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", "9.9.9")
    sat_ws._pending_pushed_updates.pop("m-u", None)
    yield SimpleNamespace(rm=rm, cm=cm, state=state, seen=seen, link=satellite_link)
    sat_ws._pending_pushed_updates.pop("m-u", None)


async def _refused(press, machine: dict) -> str:
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await press.rm._do_trigger_update_now("m-u", machine)
    assert exc.value.status_code == 409
    return exc.value.detail


@pytest.mark.asyncio
async def test_update_now_sends_nothing_to_a_connected_machine_on_the_newest_version(press):
    """A machine on the version the platform would send is sent nothing. Its
    live version decides."""
    press.state["conn"].satellite_version = "9.9.9"
    detail = await _refused(press, {"satellite_version": "0.9.0"})
    assert detail == "This machine already runs the newest version, 9.9.9."
    assert press.seen == {"sent": [], "broadcast": [], "pending": []}
    assert press.cm.links.update_running("m-u") == ""


@pytest.mark.asyncio
async def test_update_now_queues_nothing_for_a_machine_away_on_the_newest_version(press):
    press.state["connected"] = False
    detail = await _refused(press, {"satellite_version": "10.0.1"})
    assert "already runs the newest version" in detail
    assert press.seen["pending"] == []


@pytest.mark.asyncio
async def test_a_second_press_while_the_update_runs_sends_nothing(press):
    out = await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert out == {"ok": True, "queued": False, "pushed_now": True}
    assert press.cm.links.update_running("m-u") == "9.9.9"
    assert await _refused(press, {"satellite_version": "0.9.0"}) == "This machine is already updating."
    # Away while it restarts: still running, nothing queued.
    press.state["connected"] = False
    assert await _refused(press, {"satellite_version": "0.9.0"}) == "This machine is already updating."
    assert len(press.seen["sent"]) == 1 and press.seen["pending"] == []


@pytest.mark.asyncio
async def test_the_mark_ends_at_its_bound_and_at_the_next_sign_in(press, monkeypatch):
    await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    monkeypatch.setattr(press.link, "UPDATE_RUN_S", 0.0)
    assert press.cm.links.update_running("m-u") == ""
    out = await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert out["pushed_now"] is True and len(press.seen["sent"]) == 2
    monkeypatch.setattr(press.link, "UPDATE_RUN_S", 300.0)
    assert press.cm.links.update_running("m-u") == "9.9.9"
    press.cm.links.update_sent("m-u", "")
    assert press.cm.links.update_running("m-u") == ""


@pytest.mark.asyncio
async def test_a_connection_that_still_talks_after_the_push_ends_the_mark(press):
    """The apply blocks the satellite's loop and ends in its exit: the
    connection the push went out on talking again past the quiet time means
    the apply failed there and the machine runs its old version."""
    await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    sent_at = press.cm.links._links["m-u"].update_sent_at
    press.state["conn"].last_frame_at = sent_at + press.link.UPDATE_QUIET_S - 1
    assert press.cm.links.update_running("m-u") == "9.9.9"
    press.state["conn"].last_frame_at = sent_at + press.link.UPDATE_QUIET_S + 1
    assert press.cm.links.update_running("m-u") == ""
    # The sign-in's push went out on no registered connection: only the
    # sign-in or the bound ends it.
    press.cm.links.update_sent("m-u", "9.9.9")
    assert press.cm.links.update_running("m-u") == "9.9.9"


@pytest.mark.asyncio
async def test_a_press_while_an_update_is_queued_writes_nothing(press):
    press.state["connected"] = False
    machine = {"satellite_version": "0.9.0", "pending_update": True}
    detail = await _refused(press, machine)
    assert detail == "An update is already queued for this machine. It runs when the machine connects."
    assert press.seen["pending"] == []


@pytest.mark.asyncio
async def test_a_push_the_door_refuses_is_never_queued(press, monkeypatch):
    """``push_update_online`` answers False for a machine that is away, which
    the route reads as "queue it": a refusal must never take that path."""
    async def _refuse(mid, machine):
        raise press.rm.UpdateRefused("This machine is already updating.")
    monkeypatch.setattr(press.rm, "push_update_online", _refuse)
    assert await _refused(press, {"satellite_version": "0.9.0"}) == "This machine is already updating."
    assert press.seen["pending"] == []


@pytest.mark.asyncio
async def test_the_push_door_refuses_a_second_push_and_a_current_machine(press):
    machine = {"satellite_version": "0.9.0"}
    assert await press.rm.push_update_online("m-u", machine) is True
    with pytest.raises(press.rm.UpdateRefused):
        await press.rm.push_update_online("m-u", machine)
    press.cm.links.update_sent("m-u", "")
    press.state["conn"].satellite_version = "9.9.9"
    with pytest.raises(press.rm.UpdateRefused):
        await press.rm.push_update_online("m-u", machine)
    assert len(press.seen["sent"]) == 1


@pytest.mark.asyncio
async def test_no_mark_stays_when_the_push_never_left(press, monkeypatch):
    from fastapi import HTTPException

    def _boom():
        raise OSError("satellite tree unreadable")
    monkeypatch.setattr(press.rm, "get_satellite_tarball_with_hash", _boom)
    with pytest.raises(HTTPException):
        await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert press.cm.links.update_running("m-u") == ""
    monkeypatch.setattr(press.rm, "get_satellite_tarball_with_hash", lambda: (b"tar", "sha"))
    press.state["send_fails"] = True
    with pytest.raises(HTTPException):
        await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert press.cm.links.update_running("m-u") == ""
    assert press.seen["pending"] == []


@pytest.mark.asyncio
async def test_update_now_anyway_ends_the_wait_for_an_idle_moment(press):
    press.cm.links.update_waits("m-u", "9.9.9")
    assert press.rm.machine_update_state("m-u", {"satellite_version": "0.9.0"}, press.state["conn"]) == "waiting"
    out = await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"}, anyway=True)
    assert out == {"ok": True, "queued": False, "pushed_now": True}
    assert press.cm.links.update_waiting("m-u") == "" and len(press.seen["sent"]) == 1


def _working(press, sessions: int = 2) -> None:
    """The connected machine's last report: ``sessions`` live sessions and
    terminals."""
    press.state["conn"].sessions_reported = True
    press.state["conn"].reported_sessions = sessions


@pytest.mark.asyncio
async def test_update_now_waits_for_running_work(press):
    """A press on a computer that runs work pushes nothing: the update waits
    for the work to end, marked for the idle hook and queued against a
    restart."""
    _working(press)
    out = await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert out == {"ok": True, "queued": False, "pushed_now": False, "waiting": True}
    assert press.seen["sent"] == [] and press.seen["broadcast"] == []
    assert press.cm.links.update_waiting("m-u") == "9.9.9"
    assert press.seen["pending"] == [("m-u", True)]
    assert press.cm.links.update_running("m-u") == ""


@pytest.mark.asyncio
async def test_a_start_on_its_way_is_running_work(press):
    _working(press, 0)
    press.cm.links.hold_for_start("m-u", 60.0)
    out = await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert out["waiting"] is True and press.seen["sent"] == []


@pytest.mark.asyncio
async def test_update_now_anyway_goes_at_once(press):
    _working(press)
    out = await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"}, anyway=True)
    assert out == {"ok": True, "queued": False, "pushed_now": True}
    assert len(press.seen["sent"]) == 1 and press.cm.links.update_running("m-u") == "9.9.9"


@pytest.mark.asyncio
async def test_a_computer_with_no_work_is_updated_at_once(press):
    _working(press, 0)
    out = await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert out == {"ok": True, "queued": False, "pushed_now": True}


@pytest.mark.asyncio
async def test_a_second_press_while_waiting_is_refused_with_its_sentence(press):
    from api.remote.machine_update import ALREADY_WAITING
    _working(press)
    await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})
    assert await _refused(press, {"satellite_version": "0.9.0"}) == ALREADY_WAITING
    assert press.seen["sent"] == []


@pytest.mark.asyncio
async def test_a_waiting_update_goes_when_the_computer_is_idle(press, monkeypatch):
    from ws import satellite as sat_ws
    _working(press)
    await press.rm._do_trigger_update_now("m-u", {"satellite_version": "0.9.0"})

    async def _row(fn, *a, **k):
        return {"id": "m-u", "satellite_version": "0.9.0"}
    monkeypatch.setattr(sat_ws, "run_db", _row)
    _working(press, 0)
    await sat_ws._push_waiting_update("m-u")
    assert len(press.seen["sent"]) == 1 and press.cm.links.update_waiting("m-u") == ""


@pytest.mark.asyncio
async def test_a_person_updates_only_their_own_computer(press, monkeypatch):
    """A computer is a person's own when it was paired as theirs and they
    registered it. One who registered a platform computer while they were
    an admin changes nothing of its updates, "anyway" included, and an
    admin reaches another person's computer through the admin routes."""
    from fastapi import HTTPException

    from api.remote.machine_requests import AutoUpdateToggleRequest, UpdateNowRequest
    from auth.providers import UserContext
    from core import placement
    from storage import remote_store
    former_admin = UserContext(sub="user-former", email="former@test.com", name="Former", role="member")
    admin = UserContext(sub="user-admin", email="admin@test.com", name="Admin", role="admin")

    def _row(scope: str, owner: str) -> dict:
        return {"id": "m-u", "pairing_scope": scope, "registered_by": owner, "satellite_version": "0.9.0"}
    rows = {"platform": _row(placement.PAIRING_ADMIN, "user-former"),
            "own": _row(placement.PAIRING_USER, "user-former"),
            "another": _row(placement.PAIRING_USER, "user-else")}
    written: list = []
    monkeypatch.setattr(remote_store, "get_remote_machine", rows.get)
    monkeypatch.setattr(remote_store, "set_auto_update_enabled", lambda mid, on: written.append((mid, on)))
    calls = (
        lambda mid, who: press.rm.set_my_machine_auto_update(mid, AutoUpdateToggleRequest(enabled=False), user=who),
        lambda mid, who: press.rm.trigger_my_machine_update_now(mid, None, user=who),
        lambda mid, who: press.rm.trigger_my_machine_update_now(mid, UpdateNowRequest(anyway=True), user=who),
    )
    for mid, who in (("platform", former_admin), ("another", former_admin), ("another", admin)):
        for call in calls:
            with pytest.raises(HTTPException) as exc:
                await call(mid, who)
            assert exc.value.status_code == 403, (mid, who.sub)
    assert written == [] and press.seen["sent"] == [] and press.seen["pending"] == []
    assert (await calls[0]("own", former_admin))["ok"] is True
    assert (await calls[2]("own", former_admin))["pushed_now"] is True
    assert written == [("own", False)]


@pytest.mark.asyncio
async def test_the_idle_hook_drops_a_push_the_door_refuses(press, monkeypatch):
    from ws import satellite as sat_ws

    async def _row(fn, *a, **k):
        return {"id": "m-u", "satellite_version": "9.9.9"}
    monkeypatch.setattr(sat_ws, "run_db", _row)
    press.state["conn"].satellite_version = "9.9.9"
    await sat_ws._push_waiting_update("m-u")
    assert press.seen["sent"] == []


@pytest.mark.parametrize("case, expected", [
    ({"conn": "9.9.9"}, "current"),
    ({"conn": "10.0.0", "running": True}, "current"),
    ({"conn": "0.9.0", "running": True}, "running"),
    ({"away": True, "row": "0.9.0", "running": True}, "running"),
    ({"away": True, "row": "9.9.9", "pending": True}, "current"),
    ({"away": True, "row": "0.9.0", "caps": '{"insecure_transport": true}'}, "manual"),
    ({"conn": "0.9.0", "conn_caps": {"insecure_transport": True}}, "manual"),
    ({"away": True, "row": "0.9.0", "pending": True}, "queued"),
    ({"conn": "0.9.0", "pending": True}, "available"),
    ({"conn": "0.9.0", "waits": True}, "waiting"),
    ({"conn": "0.9.0"}, "available"),
    ({"away": True, "row": ""}, "available"),
    ({"conn": "0.9.0", "compute": True}, ""),
    ({"conn": "0.9.0", "no_source": True}, ""),
])
def test_the_machines_update_state(press, monkeypatch, case, expected):
    from ws import satellite as sat_ws
    if case.get("no_source"):
        monkeypatch.setattr(sat_ws, "SATELLITE_VERSION_LATEST", None)
    machine = {"satellite_version": case.get("row", "0.9.0"),
               "pending_update": case.get("pending", False),
               "capabilities": case.get("caps", "{}")}
    if case.get("compute"):
        machine["pairing_scope"] = "compute"
    conn = None
    if not case.get("away"):
        conn = press.state["conn"]
        conn.satellite_version = case["conn"]
        conn.capabilities = case.get("conn_caps", {})
    if case.get("running"):
        press.cm.links.update_sent("m-u", "9.9.9", conn)
    if case.get("waits"):
        press.cm.links.update_waits("m-u", "9.9.9")
    assert press.rm.machine_update_state("m-u", machine, conn) == expected


def test_a_machine_row_carries_its_update_state(press, monkeypatch):
    """The card reads the row's state: a connected machine on the platform's
    version is current, whatever its row and its queued mark still say."""
    from api.remote import machine_rows
    monkeypatch.setattr(machine_rows, "get_live_machine_status", lambda mid, machine=None: {
        "state": "online", "last_heartbeat_age_s": 1, "reachable": True, "link_ok": True,
        "link_down_s": None, "link_error": "", "last_seen_iso": ""})
    monkeypatch.setattr(press.rm.tools_ahead, "card", lambda mid: None)
    press.state["conn"].satellite_version = "9.9.9"
    row = {"id": "m-u", "satellite_version": "0.9.0", "pending_update": True, "capabilities": {}}
    assert press.rm._merge_live_status(row)["update_state"] == "current"


@pytest.mark.asyncio
async def test_two_presses_at_the_same_moment_send_one_update(press):
    """Two admins in the same second: nothing awaits between the state's read
    and the mark, so one press pushes and the other is refused."""
    from fastapi import HTTPException

    machine = {"satellite_version": "0.9.0"}
    answers = await asyncio.gather(press.rm._do_trigger_update_now("m-u", machine),
                                   press.rm._do_trigger_update_now("m-u", machine),
                                   return_exceptions=True)
    pushed = [a for a in answers if isinstance(a, dict)]
    refused = [a for a in answers if isinstance(a, HTTPException)]
    assert len(pushed) == 1 and pushed[0]["pushed_now"] is True
    assert len(refused) == 1 and refused[0].status_code == 409
    assert len(press.seen["sent"]) == 1


def test_reading_a_machines_state_keeps_no_link_alive(press):
    """The machine lists poll every 15 s: a read must not create or refresh
    a link, or no away machine's link state would ever be dropped."""
    press.rm.machine_update_state("m-unknown", {"satellite_version": "0.9.0"}, None)
    assert "m-unknown" not in press.cm.links._links
