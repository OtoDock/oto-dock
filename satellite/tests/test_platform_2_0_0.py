"""This program against what a 2.0.0 platform sends and expects.

A paired computer's program keeps working with the release before it, and no
code reads a version: the frames below are 2.0.0's own (tag ``v2.0.0``,
``proxy/core/remote/remote_workspace_sync.manifest_request``), answered as
today. The one frame 2.0.0 shapes differently is the file list's request: it
says no ``listing`` and no ``lost_read``, so its lists name their lost
folders at their making. ``sync_mcps`` with and without
``remove_any_category`` is held in ``test_session_manager.py``
(``TestSyncMcpsRemovals``), both as 2.0.0 sends it.
"""

import pytest

from satellite.tests.test_sync_mounts import (  # noqa: F401  (``disk`` is a fixture)
    _WS,
    AGENT,
    MNT,
    disk,
)
from satellite.transport import sync_mounts

#: ``manifest_request(slug, report_skipped=True)`` of 2.0.0, with the
#: command id every request frame carries.
REQUEST_2_0_0 = {"type": "request_manifest", "agent_slug": AGENT, "page_size": 4096, "report_skipped": True}


async def _listed_by_2_0_0(disk, command_id: str) -> tuple[dict, list[dict]]:  # noqa: F811
    """The file list a 2.0.0 platform reads: every page of the answer to its
    own request, by path, and the frames as sent."""
    ws = _WS()
    await disk.manager().request_manifest({**REQUEST_2_0_0, "command_id": command_id}, ws)
    files = {e["path"]: e.get("skipped") for frame in ws.sent for e in frame["files"]}
    return files, ws.sent


@pytest.mark.asyncio
async def test_a_removed_mount_point_is_named_once_to_a_2_0_0_platform(disk):  # noqa: F811
    """The person removed a mount point: 2.0.0's first list after it reads
    the folder lost, which names it at the list's making; once a file lands
    there, its next list reads the folder as any folder. The answer is paged
    as 2.0.0 asked and says nothing 2.0.0 did not ask for."""
    disk.mount()
    disk.unmount()
    (disk.agent / MNT).rmdir()
    files, frames = await _listed_by_2_0_0(disk, "list-1")
    assert files[MNT] == sync_mounts.LOST
    assert all(f["type"] == "file_manifest" and f["command_id"] == "list-1" and "page" in f for f in frames)
    assert all("lost_waiting" not in f for f in frames)
    (disk.agent / MNT).mkdir()
    (disk.agent / MNT / "one.md").write_bytes(b"came again")
    files, _frames = await _listed_by_2_0_0(disk, "list-2")
    assert MNT not in files and files[f"{MNT}/one.md"] is None


#: The sign-in answer of 2.0.0 (``ws/satellite.py`` at the release commit
#: ``3f8e088bc``) to an admin-paired computer, every key it sends.
AUTH_RESULT_2_0_0 = {
    "type": "auth_result", "status": "ok", "report_id": "r-2-0-0",
    "replays_turns_of": ["claude-code-cli", "codex-cli"], "transcript_acks": True,
    "memory_policy": {"share": 0.25, "floor_mb": 1024, "cap_mb": 8192, "credit_mb": 0, "min_stop_mb": 512,
                      "start_mb": 700, "session_max_mb": 0},
    "policy": {"allow_full_fs": False, "device_grants": ["browser"], "sync_max_file_bytes": 52428800,
               "sync_ignore_rules": []},
    "cli_pins": {"claude_code": "2.1.300", "codex": "0.160.0"},
}


@pytest.fixture
def _policy_put_back():
    """The sign-in keeps the platform's policy for the whole process: the
    next test reads the policy it found."""
    from satellite.host import satellite_policy
    orig = dict(satellite_policy._state)
    yield
    with satellite_policy._lock:
        satellite_policy._state.clear()
        satellite_policy._state.update(orig)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_policy_put_back")
async def test_the_program_signs_in_to_a_2_0_0_platform(tmp_path, monkeypatch):
    """2.0.0's sign-in answer is taken whole: the link is up, the policy and
    the engines' pins are the platform's."""
    import json

    from satellite.config import SatelliteConfig
    from satellite.host import cli_versions, satellite_policy
    from satellite.sessions.session_manager import SessionManager
    from satellite.transport import ws_client
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ws_client, "_finalize_post_update_state", lambda *a: None)
    pins: list = []
    monkeypatch.setattr(cli_versions, "set_pins", lambda got, bins: pins.append(dict(got)))
    monkeypatch.setattr(cli_versions, "reconcile_cli_versions", lambda *a, **k: None)
    cfg = SatelliteConfig(machine_id="m", machine_secret="s", platform_url="ws://localhost:8400/v1/satellite",
                          agents_dir=tmp_path / "agents", mcps_dir=tmp_path / "mcps")
    sent: list = []

    class _Socket:
        async def send(self, text):
            sent.append(json.loads(text))

        async def recv(self):
            return json.dumps(AUTH_RESULT_2_0_0)
    client = ws_client.SatelliteWSClient(cfg, SessionManager(cfg))
    client._ws = _Socket()
    await client._authenticate()
    assert client._authenticated and client._report_id == "r-2-0-0" and sent[0]["type"] == "auth"
    policy = satellite_policy.get_policy()
    assert (policy["allow_full_fs"], policy["device_grants"], policy["sync_max_file_bytes"]) == (
        False, ["browser"], 52428800)
    assert pins == [AUTH_RESULT_2_0_0["cli_pins"]]


@pytest.mark.asyncio
async def test_a_2_0_0_platforms_start_terminal_and_close_are_answered(tmp_path, monkeypatch):
    """A headless start, a terminal's open and a close, each as 2.0.0 sends
    it (``remote_session_start``, ``remote_pty``, ``remote_execution``
    at ``3f8e088bc``), on the stand-in engine: each is acknowledged and does
    what it says."""
    from satellite.config import SatelliteConfig
    from satellite.sessions.session_manager import SessionManager
    from satellite.tests.test_session_manager import (
        TestACloseInFlightHoldsTheNextStart as _Held,
        _CapturingWS,
    )
    _Held()._engine(monkeypatch)
    sm = SessionManager(SatelliteConfig(
        machine_id="m", machine_secret="s", platform_url="ws://localhost:8400/v1/satellite",
        agents_dir=tmp_path / "agents", mcps_dir=tmp_path / "mcps"))
    ws = _CapturingWS()
    head, term = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0", "1f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    await sm.start_session({"type": "start_session", "command_id": "c-1", "session_id": head, "agent_slug": "pa",
                            "execution_path": "claude-code-cli", "config": {}}, ws)
    await sm.pty_open({"type": "pty_open", "command_id": "c-2", "session_id": term, "agent_slug": "pa",
                       "execution_path": "claude-code-cli", "config": {}, "rows": 24, "cols": 80,
                       "open_token": "tok-2-0-0"}, ws)
    acks = {m["command_id"]: m for m in ws.sent if m.get("type") == "ack"}
    assert acks["c-1"]["status"] == "ok" and head in sm.sessions
    assert acks["c-2"]["status"] == "ok" and acks["c-2"]["open_token"] == "tok-2-0-0" and term in sm.pty_sessions
    await sm.close_session({"type": "close_session", "command_id": "c-3", "session_id": head}, ws)
    acks = {m["command_id"]: m for m in ws.sent if m.get("type") == "ack"}
    assert acks["c-3"]["status"] == "ok" and head not in sm.sessions
